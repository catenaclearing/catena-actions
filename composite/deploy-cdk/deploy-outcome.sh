#!/bin/bash
# Post the outcome of this deploy to Slack (PLAT-934), in the development and production accounts only: to the channel
# named by that account's SSM parameter, and nowhere when the account has none. This repo is public, so no Slack ID may
# be written here or logged.
#
# This runs at the end of every deploy of every repo that uses deploy-cdk, so it must never fail or hang one: it
# always exits 0, and says on stdout why it did not post. The Slack bot token is read from AWS Secrets Manager at
# runtime; it is masked, and only ever travels to curl on stdin, never in argv, logs or GITHUB_OUTPUT.
set +e

# Bound every AWS call, as prod-gate.sh does (2 attempts x 3 s connect / 5 s read).
export AWS_MAX_ATTEMPTS=2
export AWS_RETRY_MODE=standard
AWS_TIMEOUTS=(--cli-connect-timeout 3 --cli-read-timeout 5)

log() { echo "deploy outcome: $*"; }

# Slack mrkdwn treats & < > as markup, so user-controlled text must not carry them raw.
esc() {
  local s="$1" amp='&amp;' lt='&lt;' gt='&gt;'
  # Bash 5.2 would read & in the replacement as "the match"; the shopt turns that off (older bash has no such option).
  shopt -u patsub_replacement 2>/dev/null
  s="${s//&/$amp}"
  s="${s//</$lt}"
  s="${s//>/$gt}"
  printf '%s' "$s"
}

trim() { printf '%s' "${1//[[:space:]]/}"; }

# The value of parameter $2 in the get-parameters answer $1; empty when it is not there.
parameter() {
  trim "$(printf '%s' "$1" | jq -r --arg name "$2" '.Parameters[]? | select(.Name == $name) | .Value' 2>/dev/null)"
}

duration() {
  local start now secs
  start="$(trim "$START_EPOCH")"
  now="$(date +%s 2>/dev/null)"
  if ! [[ "$start" =~ ^[0-9]+$ && "$now" =~ ^[0-9]+$ ]] || [ "$now" -lt "$start" ]; then
    printf 'unknown'
    return
  fi
  secs=$((now - start))
  if [ "$secs" -ge 60 ]; then
    printf '%dm %ds' $((secs / 60)) $((secs % 60))
  else
    printf '%ds' "$secs"
  fi
}

main() {
  local dev_account prod_account channel_name oncall_name parameters subteam account env_name channel
  local outcome post mention title icon token body_file response ok err text pr_part

  for tool in aws curl jq; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      log "not posting, $tool is not available"
      return
    fi
  done

  dev_account="$(trim "$DEV_LOCK_ACCOUNT_ID")"
  prod_account="$(trim "$PROD_ACCOUNT_ID")"
  if [ -z "$dev_account" ] && [ -z "$prod_account" ]; then
    log "not posting, dev_lock_account_id and prod_account_id are both blank"
    return
  fi

  # Only this step's own credentials: with a blank value the CLI would look for others (a profile, the instance role).
  if [ "$CREDENTIALS_OUTCOME" != "success" ] || [ -z "$(trim "$AWS_ACCESS_KEY_ID")" ] \
    || [ -z "$(trim "$AWS_SECRET_ACCESS_KEY")" ] || [ -z "$(trim "$AWS_SESSION_TOKEN")" ]; then
    log "not posting, no AWS credentials for the post (credentials step: ${CREDENTIALS_OUTCOME:-did not run})"
    return
  fi
  unset AWS_PROFILE AWS_DEFAULT_PROFILE

  account="$(aws sts get-caller-identity --query Account --output text "${AWS_TIMEOUTS[@]}" 2>/dev/null)"
  account="$(trim "$account")"
  if [ -z "$account" ]; then
    log "not posting, could not tell which AWS account these credentials belong to"
    return
  fi
  if [ -n "$dev_account" ] && [ "$account" = "$dev_account" ]; then
    env_name=dev
  elif [ -n "$prod_account" ] && [ "$account" = "$prod_account" ]; then
    env_name=prod
  else
    log "not posting, the account in use is neither the development nor the production account"
    return
  fi
  channel_name="$(trim "$CHANNEL_PARAMETER")"
  if [ -z "$channel_name" ]; then
    log "not posting, deploy_notify_channel_parameter is blank (notifications are off)"
    return
  fi

  # held wins over failure; a deliberate dev-lock block is not a failure either.
  if [ "$PROD_GATE_OUTCOME" = "held" ]; then
    outcome=held
  elif [ "$DEV_LOCK_BLOCKED_OUTCOME" = "failure" ] || [ "$DEV_LOCK_BLOCKED_OUTCOME" = "success" ]; then
    outcome=blocked
  elif [ "$IS_CANCELLED" = "true" ]; then
    outcome=cancelled
  elif [ "$IS_FAILURE" = "true" ]; then
    outcome=failure
  else
    outcome=success
  fi

  post=true
  if [ "$env_name" = dev ] && [ "$outcome" != failure ]; then
    if [ "$GITHUB_EVENT_NAME" != push ] || [ "$GITHUB_REF" != refs/heads/main ]; then
      post=false
    fi
  fi
  if [ "$post" = false ]; then
    log "not posting, a dev ${outcome} is only posted for pushes to main (event '${GITHUB_EVENT_NAME}', ref '${GITHUB_REF}')"
    return
  fi

  if ! parameters="$(aws ssm get-parameters --names "$channel_name" --output json "${AWS_TIMEOUTS[@]}" 2>/dev/null)"; then
    log "not posting, could not read the Slack channel from Parameter Store (access denied or AWS error)"
    return
  fi
  channel="$(parameter "$parameters" "$channel_name")"
  if ! [[ "$channel" =~ ^[CG][A-Z0-9]+$ ]]; then
    log "not posting, ${channel_name} is missing or is not a Slack channel ID (${env_name} notifications are off)"
    return
  fi

  mention=""
  if [ "$outcome" = failure ]; then
    mention="<!here>"
    if [ "$env_name" = prod ]; then
      # Read on its own: if this is denied or fails, the failure must still be posted.
      oncall_name="$(trim "$ONCALL_PARAMETER")"
      parameters=""
      if [ -n "$oncall_name" ]; then
        parameters="$(aws ssm get-parameters --names "$oncall_name" --output json "${AWS_TIMEOUTS[@]}" 2>/dev/null)"
      fi
      subteam="$(parameter "$parameters" "$oncall_name")"
      if [[ "$subteam" =~ ^S[A-Z0-9]+$ ]]; then
        mention="$mention <!subteam^${subteam}>"
      else
        echo "::warning::deploy outcome: the on-call group parameter is blank, missing, unreadable or invalid, posting the prod failure without the on-call group"
      fi
    fi
  fi

  case "$outcome" in
    success) icon=":white_check_mark:"; title="Deploy succeeded" ;;
    failure) icon=":x:"; title="Deploy failed" ;;
    cancelled) icon=":no_entry_sign:"; title="Deploy cancelled" ;;
    held) icon=":pause_button:"; title="Deploy held (prod gate)" ;;
    blocked) icon=":lock:"; title="Deploy blocked (dev is locked by another deploy)" ;;
  esac

  pr_part=""
  if [ -n "$(trim "$PR_NUMBER")" ]; then
    pr_part=" | PR: #$(esc "$(trim "$PR_NUMBER")")"
  fi
  text="${mention:+$mention }${icon} *${title}* in *${env_name}*"$'\n'
  text+="Repo: $(esc "$GITHUB_REPOSITORY") | Stack: $(esc "$STACK_NAME") | Environment: ${env_name}"$'\n'
  text+="Ref: $(esc "$REF_NAME")${pr_part} | By: $(esc "$GITHUB_ACTOR") | SHA: $(esc "${GITHUB_SHA:0:7}") | Duration: $(duration)"$'\n'
  text+="<${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}/attempts/${GITHUB_RUN_ATTEMPT:-1}|View the run>"

  token="$(aws secretsmanager get-secret-value --secret-id "$TOKEN_SECRET" --query SecretString --output text \
    "${AWS_TIMEOUTS[@]}" 2>/dev/null)"
  token="$(trim "$token")"
  if [ -z "$token" ] || [ "$token" = "None" ]; then
    log "not posting, could not read the Slack token from Secrets Manager (missing secret or access denied)"
    return
  fi
  echo "::add-mask::$token"

  body_file="$(mktemp 2>/dev/null)"
  if [ -z "$body_file" ]; then
    log "not posting, could not create a temporary file"
    return
  fi
  if ! jq -n --arg channel "$channel" --arg text "$text" \
    '{channel: $channel, text: $text, mrkdwn: true, unfurl_links: false, unfurl_media: false}' >"$body_file" 2>/dev/null; then
    log "not posting, could not build the message"
    rm -f "$body_file"
    return
  fi

  # The token goes in a header read from stdin (-H @-), so it is never in curl's argv.
  response="$(printf 'Authorization: Bearer %s\n' "$token" | curl -sS --max-time 8 --connect-timeout 4 \
    -X POST -H @- -H 'Content-Type: application/json; charset=utf-8' \
    --data-binary "@${body_file}" https://slack.com/api/chat.postMessage 2>/dev/null)"
  err=$?
  rm -f "$body_file"
  if [ "$err" -ne 0 ]; then
    log "Slack post failed, curl exited with ${err} (timeout or network error)"
    return
  fi
  ok="$(printf '%s' "$response" | jq -r '.ok // false' 2>/dev/null)"
  if [ "$ok" != "true" ]; then
    err="$(printf '%s' "$response" | jq -r '.error // "unreadable response"' 2>/dev/null)"
    log "Slack rejected the post: ${err:-unreadable response}"
    return
  fi
  log "posted ${outcome} for ${env_name} to Slack"
}

main
exit 0
