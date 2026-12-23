#!/bin/bash
# Production deploy gate (PLAT-936). In the production account only, stop the deploy before "CDK Deploy" when prod is
# frozen, or when quicksilver is held by someone other than the actor or whoever re-ran the workflow. Writes
# outcome=skipped|allowed|held|error to $GITHUB_OUTPUT before exiting, so a later always() step can read
# steps.prod-gate.outputs.outcome.
#
# Unlike dev-lock-gate.sh this one fails the job, and it fails CLOSED: if the state cannot be read, prod deploys stop
# unless the break-glass SSM parameter is exactly "on". So does a failed account lookup, in every account. Once another
# account has been read it does nothing.
#
# Reads from the environment: PROD_ACCOUNT_ID, PROD_GATE_TABLE_NAME, STACK_NAME, and GitHub's GITHUB_ACTOR,
# GITHUB_TRIGGERING_ACTOR, GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GITHUB_JOB, GITHUB_SHA, GITHUB_REF,
# GITHUB_SERVER_URL.
set -uo pipefail

TABLE="${PROD_GATE_TABLE_NAME:-}"
BREAK_GLASS_PARAMETER="/platform/prod-gate/break-glass"
HELD_TTL_SECONDS=$((30 * 24 * 3600))

# Bound every call so a slow table fails closed in well under a minute (2 attempts x 3 s connect / 5 s read).
export AWS_MAX_ATTEMPTS=2
export AWS_RETRY_MODE=standard
AWS_TIMEOUTS=(--cli-connect-timeout 3 --cli-read-timeout 5)

emit_output() {
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "outcome=$1" >> "$GITHUB_OUTPUT"
  else
    echo "outcome=$1"
  fi
}

finish() { # outcome, exit code
  emit_output "$1"
  exit "$2"
}

# stderr goes here, only for error messages: a CLI warning on a successful call must not end up in the parsed output.
if ERR_FILE="$(mktemp 2>/dev/null)"; then
  trap 'rm -f "$ERR_FILE"' EXIT
else
  ERR_FILE=/dev/null
fi

# Any state we cannot read or understand ends here: the break-glass "on" lets the deploy through with a loud warning,
# anything else (off, missing, unreadable, other values) stops it.
unreadable() { # error text, what could not be read (default: the table)
  local err="$1" what="${2:-the prod deploy state in table '$TABLE'}"
  # Compared as JSON: $(...) would strip trailing newlines and accept "on\n". pipefail makes a failed call count as off.
  if aws "${AWS_TIMEOUTS[@]}" ssm get-parameter --name "$BREAK_GLASS_PARAMETER" \
    --query Parameter.Value --output json 2>/dev/null | jq -e '. == "on"' > /dev/null 2>&1; then
    echo "::warning::PROD GATE BREAK-GLASS IS ON: could not read $what ($err). Deploying without the freeze/quicksilver check. Turn $BREAK_GLASS_PARAMETER off when done."
    finish allowed 0
  fi
  echo "::error::prod gate could not read $what: $err. Failing closed. To deploy anyway, an admin sets SSM parameter $BREAK_GLASS_PARAMETER to 'on' in the production account, then re-run; set it back to 'off' afterwards."
  finish error 1
}

# Skip only when a different account was actually read; a failed lookup could be production.
if ! account="$(aws "${AWS_TIMEOUTS[@]}" sts get-caller-identity --query Account --output text 2>"$ERR_FILE")"; then
  unreadable "get-caller-identity failed: $(tr '\n' ' ' < "$ERR_FILE")" "the AWS account"
fi
account="${account//[[:space:]]/}"
[ -n "$account" ] || unreadable "get-caller-identity returned no account" "the AWS account"
if [ "$account" != "${PROD_ACCOUNT_ID//[[:space:]]/}" ]; then
  echo "prod gate: skipped (not the production account)"
  finish skipped 0
fi

ITEM=""
READ_ERROR=""
read_item() { # pk, sk ; sets ITEM to the get-item JSON, or returns 1 with READ_ERROR set
  local out
  if ! out="$(aws "${AWS_TIMEOUTS[@]}" dynamodb get-item --table-name "$TABLE" --consistent-read \
    --key "$(jq -nc --arg pk "$1" --arg sk "$2" '{pk: {S: $pk}, sk: {S: $sk}}')" --output json 2>"$ERR_FILE")"; then
    READ_ERROR="get-item $1 failed: $(tr '\n' ' ' < "$ERR_FILE")"
    return 1
  fi
  # The real CLI prints nothing at all when the key has no item; that is "not found", not an error.
  [ -z "${out//[[:space:]]/}" ] && out='{}'
  if ! echo "$out" | jq -e 'type == "object" and ((has("Item") | not) or (.Item | type == "object"))' > /dev/null 2>&1; then
    READ_ERROR="unexpected get-item answer for $1"
    return 1
  fi
  ITEM="$out"
}

field() { echo "$ITEM" | jq -r --arg name "$1" '.Item[$name].S // empty'; }

# Record the held run once per run/attempt/job/stack: a marker item with a deterministic key and a condition is written
# in the same transaction as the HELD entry (whose sort key starts with the time), so a repeat cannot add a second one.
record_held() { # reason
  local reason="$1" now_ms now_s items err
  now_ms="$(jq -n 'now * 1000 | floor')"  # real milliseconds, so runs held in the same second keep their order
  now_s=$((now_ms / 1000))
  items="$(jq -nc \
    --arg ms "$(printf '%013d' "$now_ms")" --arg repo "$GITHUB_REPOSITORY" --arg run "$GITHUB_RUN_ID" \
    --arg attempt "$GITHUB_RUN_ATTEMPT" --arg job "$GITHUB_JOB" --arg stack "$STACK_NAME" \
    --arg actor "${GITHUB_ACTOR:-}" --arg sha "${GITHUB_SHA:-}" --arg ref "${GITHUB_REF:-}" \
    --arg url "${GITHUB_SERVER_URL:-https://github.com}/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/attempts/$GITHUB_RUN_ATTEMPT" \
    --arg held_at "$now_s" --arg ttl "$((now_s + HELD_TTL_SECONDS))" --arg reason "$reason" '
    ("\($repo)#\($run)#\($attempt)#\($job)#\($stack)") as $id
    | [
        {Put: {TableName: env.PROD_GATE_TABLE_NAME,
               Item: {pk: {S: "HELDKEY#prod"}, sk: {S: $id}, ttl: {N: $ttl}},
               ConditionExpression: "attribute_not_exists(pk)"}},
        {Put: {TableName: env.PROD_GATE_TABLE_NAME,
               Item: {pk: {S: "HELD#prod"}, sk: {S: "\($ms)#\($id)"}, repo: {S: $repo}, stack: {S: $stack},
                      run_id: {S: $run}, run_attempt: {S: $attempt}, job: {S: $job}, actor: {S: $actor},
                      sha: {S: $sha}, ref: {S: $ref}, run_url: {S: $url}, held_at: {N: $held_at},
                      reason: {S: $reason}, ttl: {N: $ttl}}}}
      ]')" || { echo "::warning::Could not build the held-run entry."; return 0; }
  if err="$(aws "${AWS_TIMEOUTS[@]}" dynamodb transact-write-items --transact-items "$items" 2>&1)"; then
    return 0
  fi
  if echo "$err" | grep -q "ConditionalCheckFailed"; then
    echo "Held-run entry for this run, attempt, job and stack already exists."
  else
    echo "::warning::Could not record the held run in '$TABLE': $(echo "$err" | tr '\n' ' ')"
  fi
  return 0
}

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

is_holder() { # lowercased GitHub login ; true if it is linked to $holder
  [ -n "$1" ] || return 1
  if ! read_item USER#github "$1"; then
    # The hold itself was read, so break-glass does not apply: someone we cannot identify is not the holder.
    echo "::warning::Could not check whether '$1' holds quicksilver, so this deploy is held: $READ_ERROR"
    return 1
  fi
  [ "$(field slack_user)" = "$holder" ]
}

export PROD_GATE_TABLE_NAME="$TABLE"

# Freeze wins, even over the actor's own quicksilver. Enforced before the next read, so a failure there cannot undo it.
read_item FREEZE CURRENT || unreadable "$READ_ERROR"
if [ "$(echo "$ITEM" | jq 'has("Item")')" = "true" ]; then
  reason="$(field reason)"
  record_held freeze
  echo "::error::prod is frozen: ${reason:-no reason given}"
  finish held 1
fi

read_item QUICKSILVER CURRENT || unreadable "$READ_ERROR"
if [ "$(echo "$ITEM" | jq 'has("Item")')" = "true" ]; then
  holder="$(field holder_slack_user)"
  holder_name="$(field holder_name)"
  expires="$(echo "$ITEM" | jq -r '.Item.expires_at.N // empty')"
  if [ -z "$holder" ] || ! [[ "$expires" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    unreadable "quicksilver item has no holder_slack_user or a bad expires_at"
  fi
  # Compared in jq: bash integers overflow on a huge value, and dropping a fraction would end the hold early.
  if [ "$(jq -n --arg expires "$expires" '($expires | tonumber) > now')" != "false" ]; then
    # A re-run keeps the original actor, so whoever triggered it must be the holder too.
    actor="$(lower "${GITHUB_ACTOR:-}")"
    triggering_actor="$(lower "${GITHUB_TRIGGERING_ACTOR:-$actor}")"
    if ! is_holder "$actor" || { [ "$triggering_actor" != "$actor" ] && ! is_holder "$triggering_actor"; }; then
      eastern="$(TZ=America/New_York date -d "@${expires%%.*}" '+%Y-%m-%d %H:%M %Z' 2>/dev/null \
        || TZ=America/New_York date -r "${expires%%.*}" '+%Y-%m-%d %H:%M %Z' 2>/dev/null || echo "$expires (epoch seconds)")"
      record_held quicksilver
      echo "::error::prod is held by ${holder_name:-$holder} until $eastern"
      finish held 1
    fi
  fi
fi

echo "prod gate: allowed"
finish allowed 0
