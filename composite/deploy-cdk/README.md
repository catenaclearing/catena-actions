# Deploy CDK Stack

This composite action configures the environment and deploys a CDK stack.

## Usage

Example Workflow:

```yaml
---
name: Deploy CDK

on:
  push:
    branches:
      - main
  pull_request:
    types:
      - labeled
      - synchronize

permissions:
  id-token: write
  contents: read

jobs:
  deploy-development:
    name: Development Deploy
    if: |
      (github.event.action == 'labeled' && github.event.label.name == ':test_tube: dev deploy') ||
      (github.event.action != 'labeled' && contains(github.event.pull_request.labels.*.name, ':test_tube: dev deploy')) ||
      (github.event_name == 'push' && github.ref_name == 'main')
    environment: development
    concurrency:
      group: development-${{ github.workflow }}-${{ github.actor }}-${{ github.ref }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6

      - name: Deploy CDK Stack
        uses: catenaclearing/catena-actions/composite/deploy-cdk@v0
        with:
          machine_user_pat: ${{ secrets.MACHINE_USER_PAT }}
          role_to_assume: ${{ vars.ROLE_TO_ASSUME }}
          aws_region: ${{ vars.AWS_REGION }}
          stack_name: Actions-Development
```

## TypeScript CDK apps

Set `language: typescript` for a CDK app written in TypeScript. The default, `python`, is unchanged.

```yaml
      - name: Deploy CDK Stack
        uses: catenaclearing/catena-actions/composite/deploy-cdk@v0
        with:
          language: typescript
          machine_user_pat: ${{ secrets.MACHINE_USER_PAT }}
          role_to_assume: ${{ vars.ROLE_TO_ASSUME }}
          aws_region: ${{ vars.AWS_REGION }}
          stack_name: Example-Development
          directory: infra
```

Instead of the Python environment, the action sets up pnpm and Node 24 and runs `pnpm install --frozen-lockfile` in
`directory`. Your repo needs:

- a `packageManager` field (for example `"pnpm@12.5.1"`) in the root `package.json`, which sets the pnpm version
- a `pnpm-lock.yaml` for the pnpm project `directory` belongs to: at the root for a workspace package, or in `directory` for a pnpm project of its own

`machine_user_pat` is passed as `NODE_AUTH_TOKEN` to the install and to `cdk deploy`. The install uses it for private
`@catenaclearing` packages. A Docker image asset can read it as a build secret, for example
`buildSecrets: { node_auth_token: "env=NODE_AUTH_TOKEN" }`. As for Python apps, the token also logs Docker in to
`ghcr.io` and lets git clone private `catenaclearing` repos.

## Building Docker images in parallel

CDK builds Docker image assets one at a time by default. A stack with several images can build them in
parallel with `asset_build_concurrency` (passed to `cdk deploy` as `--asset-build-concurrency`):

```yaml
      - name: Deploy CDK Stack
        uses: catenaclearing/catena-actions/composite/deploy-cdk@v0
        with:
          # ...
          asset_build_concurrency: 4
```

Set it here, not as `"assetBuildConcurrency"` in `cdk.json`: the CDK CLI's command-line default of 1 for
this flag overrides the `cdk.json` value.

The flag is only passed when the value isn't `1`, so the default leaves the deploy command exactly as it was.
Values above 1 need CDK CLI 2.1109.0 or later (the flag's first release), which the default `cdk_version:
latest` always is; if you pin an older `cdk_version`, leave this input at its default. Standard GitHub-hosted runners have 2 vCPUs, and most of an image
build is waiting on downloads, cache exports and pushes, so values around 3–4 are a reasonable start.

## The dev lock, and building before it

In the development account, deploys of the repos in `dev_lock_repos` take the global dev lock
([actions/dev-lock](../../actions/dev-lock/README.md)) before deploying. Those deploys first check that this repo owns
the stack (the same guard that runs again right before the deploy), then synthesize the app and publish the stack's
assets (`cdk synth`, then `cdk publish-assets`, which only writes to the CDK bootstrap bucket and
repositories, never to the stack), then take the lock, run the ownership guard, and deploy the assembly they built
(`cdk deploy --app <assembly>`, with the same `catena:managed-by` tag, `exclusively` and `asset_build_concurrency`
as always). A deploy that has to wait for dev therefore waits with its build done.

That deploy leaves out `--force`: with it, `cdk deploy` rebuilds and re-pushes every asset instead of skipping the ones
already published. CDK still deploys whenever the template, tags or parameters differ (so a stack without the
`catena:managed-by` tag still gets it); it skips only a deploy that would change nothing. Every other deploy keeps
`--force`, as before.

`cdk publish-assets` needs CDK CLI 2.1116.0 or later and is still marked unstable by the CDK
(`--unstable=publish-assets`). With an older pinned `cdk_version`, or if building before the lock fails for any reason,
the step only warns and the deploy synthesizes and builds after taking the lock, exactly as before. If the early
ownership check fails, nothing is built or published, and the guard before the deploy stops the job as it always did. Production,
management and every repo outside `dev_lock_repos` skip both the build-first step and the lock, and run the same single
`cdk deploy` they always did.

## The prod gate (PLAT-936)

In the production account only (`prod_account_id`, found with `aws sts get-caller-identity`), the step `prod-gate`
runs before anything is installed or built, and stops the deploy when:

1. prod is **frozen**: `prod is frozen: <reason>`. A freeze wins, even over the actor's own quicksilver.
2. **quicksilver** is active and held by someone else: `prod is held by <name> until <US Eastern time>`. The Slack user
   linked to `github.actor` must be the holder and, when someone else re-runs the workflow, so must the one linked to
   `github.triggering_actor`; a login with no link counts as someone else. An expired quicksilver is ignored.

Either way it writes a held-run entry and sets the step output `outcome` (`skipped`, `allowed`, `held` or `error`)
before exiting, so a later `if: always()` step in the same composite can read `steps.prod-gate.outputs.outcome`. There
is no composite-level `outputs` block. In any other account it outputs `skipped` and makes no table calls. It is meant
to fail the job, so it has no `continue-on-error`.

It **fails closed**: if the state can't be read (CLI error, timeout, missing table, unexpected item shape), prod
deploys stop with outcome `error`, unless the break-glass is on. A failed account lookup does the same, since it could be
production, so an STS failure also stops deploys to development and other accounts. Every `aws` call has 3 s connect /
5 s read timeouts and 2 attempts.

The gate has its own credentials, from the step `prod-gate-credentials`: the deploy role through OIDC, with a session
policy that allows only the calls below, passed to the gate step alone. The installs never see them, and the full deploy
credentials are configured after the installs. Without a GitHub OIDC token (`permissions: id-token: write`) the deploy
stops before the gate.

Only `deploy-cdk` has this gate. `deploy-cdk-static-site` does not: today only this repo's dummy development stack uses
it, so add the gate there before using it for a production stack.

### Assumed interface (PLAT-935 builds it)

Inputs `prod_gate_table_name` (default `catena-prod-deploy-control`, in `aws_region`) and `prod_account_id`. Keys are
`pk` / `sk` (strings), reads are consistent.

| Item | pk | sk | Attributes |
| --- | --- | --- | --- |
| Freeze (exists = frozen) | `FREEZE` | `CURRENT` | `reason`, `set_by`, `set_at` (epoch s) |
| Quicksilver (active if `expires_at` > now) | `QUICKSILVER` | `CURRENT` | `holder_slack_user`, `holder_name`, `expires_at` (epoch s), `approved_by`, `reason` |
| GitHub to Slack | `USER#github` | GitHub login, lowercased | `slack_user` |
| Held run | `HELD#prod` | `<epoch ms, 13 digits>#<owner/repo>#<run_id>#<run_attempt>#<job>#<stack>` | `repo`, `stack`, `run_id`, `run_attempt`, `job`, `actor`, `sha`, `ref`, `run_url`, `held_at` (N), `reason` (`freeze`/`quicksilver`), `ttl` (N, 30 days) |
| Held-run marker | `HELDKEY#prod` | `<owner/repo>#<run_id>#<run_attempt>#<job>#<stack>` | `ttl` |

The sort key of a held run starts with the time, so the entry itself is not deterministic. To keep one entry per run,
attempt, job and stack, the gate writes the held run and the marker in one `TransactWriteItems`, the marker with
`attribute_not_exists(pk)`: a repeat fails the condition and adds nothing, and a new attempt has its own marker. The
role therefore needs `dynamodb:GetItem` and `dynamodb:PutItem` on the table, and `ssm:GetParameter` on the break-glass
parameter. If the write fails after the decision, the job still fails as held, with a warning.

### Break-glass

SSM parameter `/platform/prod-gate/break-glass` in the production account (in `aws_region`). It is read only after a
table read or the account lookup fails. If its value is exactly `on`, the deploy continues with a loud `::warning::`
(outcome `allowed`); a missing, unreadable or any other value (`off`, `ON`, ...) stays closed. It does not override a
freeze or quicksilver that was read successfully: when quicksilver is active but the GitHub link of the actor or of
whoever re-ran it can't be read, the deploy is held and recorded, whatever the break-glass says. Who can set it is IAM in
PLAT-935 (admins only). Turn it off again by setting the value to `off` (or deleting the parameter) once the table is back.

### Rollout

PLAT-935's table and IAM (read on the table, write of held entries, read of the break-glass parameter) must be in
production **before** this reaches `v0`; otherwise every prod deploy fails closed. A freeze set after the gate has
passed does not stop a deploy already past it.

## Deploy outcome posts to Slack (PLAT-934)

The last step, `deploy-outcome` (`if: always()`, `continue-on-error`, stopped after 60 seconds), posts how the deploy ended to
Slack. The script `deploy-outcome.sh` always exits 0 and logs a one-line reason whenever it does not post (blank
setting, no credentials, unknown account, no token, Slack error, curl timeout, missing `jq` or `curl`). A step recorded at the start
(`deploy-start`) supplies the duration. Messages are standalone (not threaded) and read as deploy outcomes: repo, stack,
environment, ref, PR number when there is one, the actor as a plain GitHub login (no Slack mention), short SHA, duration
and the run link (with the attempt).

**Environments** come from `aws sts get-caller-identity`: only `dev_lock_account_id` and
`prod_account_id` post, each to the channel in its own `deploy_notify_channel_parameter`. An account without that
parameter, management, any other account, a failed lookup or a blank account setting post nothing and make no Slack call.

**Outcomes**: `success`, `failure`, `cancelled`, `held` (`steps.prod-gate.outputs.outcome == 'held'`, wins over failure)
and `blocked` (the `dev-lock-blocked` step ran: dev is locked). Without a `prod-gate` step the output is empty and the
normal outcome applies. `failure` is `github.action_status == 'failure'`, which covers this composite's own steps
only, not caller-job steps that ran before `deploy-cdk`.

**Mentions**: success, cancelled, held and blocked mention nobody. A failure mentions `<!here>`, plus
`<!subteam^ID>` in prod only. When `deploy_notify_oncall_parameter` is blank, missing, unreadable or does not hold a user group ID (`S...`), the prod failure posts with `<!here>` only,
and logs a warning.

**Which dev deploys post**: failures always. Success, cancelled, held and blocked only for pushes to `main`; a dev PR
or label success posts nothing. Prod always posts.

| Input | Default | Meaning |
| --- | --- | --- |
| `deploy_notify_channel_parameter` | `/platform/deploy-notify/channel` | SSM parameter holding the channel ID; blank turns posts off. |
| `deploy_notify_oncall_parameter` | `/platform/deploy-notify/oncall-group` | SSM parameter holding the user group ID mentioned on prod failures. |
| `deploy_notify_token_secret` | `/platform/prod-deploy-control/slack-bot-token` | Secrets Manager secret holding the bot token. |

**Credentials**: the step `deploy-outcome-credentials` (`if: always()`, `continue-on-error`, at most 30 seconds) gets the
deploy role through OIDC with a session policy that only allows reading the token secret and the two parameters, and passes it
to the outcome step alone. The deploy credentials can't be used, because they are not configured when the gate holds the deploy or an
install fails. If the step fails, or is skipped because there is no GitHub OIDC token, nothing is posted and no AWS call is made: credentials left by an earlier step of the
job are never used.

**Token**: read at runtime from AWS Secrets Manager (the `get-secret-value` call) in the account in use, with those
credentials. Secrets Manager means no repo secret and no change in any caller repo, and follows PLAT-482. It is
masked, and goes to curl only as a header on stdin, never in argv, logs or `GITHUB_OUTPUT`. A missing secret or access
denied means no post.

**Slack IDs**: this repo is public, so channel and user group IDs live in SSM Parameter Store in the account in use, never
here. If the channel can't be read, nothing is posted. The group is read separately, only for a prod failure.

**One-time setup (human)**: in each account that should post, create the secret and the two parameters (type `String`, in
`aws_region`), and grant the deployer role `secretsmanager:GetSecretValue` on the secret and `ssm:GetParameters` on both
parameters; invite the Slack app to that account's channel. An account without the secret or the channel parameter posts
nothing, and its deploys are unaffected.

**Prod-gate interface**: step id `prod-gate` writes `outcome` = `skipped` | `allowed` | `held` | `error`; only `held`
changes the post.
