## 0.22.0 (2026-12-23)

### Feat

- **PLAT-59**: post prod deploy results to #production-deploys (#113)

## 0.21.0 (2026-12-23)

### Feat

- **PLAT-934**: post deploy outcomes from deploy-cdk to Slack (#110)

## 0.20.0 (2026-12-23)

### Feat

- **PLAT-936**: add a fail-closed prod gate for freeze and quicksilver to deploy-cdk (#109)

## 0.19.0 (2026-11-16)

### Feat

- **FE-1016**: let deploy-cdk deploy TypeScript CDK apps (#107)

## 0.18.1 (2026-11-03)

### Fix

- **PLAT-590**: pin deploy-cdk's dev-lock step to the v0.18.0 release (#106)
- **PLAT-590**: pin deploy-cdk's dev-lock step to the v0.18.0 release, which waits in line

## 0.18.0 (2026-11-03)

### Feat

- **PLAT-590**: let blocked PR dev deploys wait in line, building before the lock (#105)

## 0.17.0 (2026-10-26)

### Feat

- **PLAT-543**: let deploy-cdk build Docker image assets in parallel (#103)

## 0.16.2 (2026-10-20)

### Fix

- **PLAT-539**: document how setup actions pass the PAT to git, and release the credential-helper fix to v0 (#100)

## 0.16.1 (2026-10-16)

## 0.16.0 (2026-10-16)

### Feat

- **PLAT-478**: wire dev-lock into deploy-cdk (#97)

## 0.15.2 (2026-09-10)

### Fix

- count the request body without the here-string's added newline
- prefix the quoted body so it cannot start with a runner command
- keep the quoted spec body to one line
- validate max_new_endpoints and quote the new spec on rejection
- refuse to generate a changelog from a diff that is not a change

## 0.15.1 (2026-09-08)

### Fix

- skip the toggle when already in the target state
- fail fast when branch protection cannot be read
- replace unmaintained branch-protection-bot with gh api calls

### Refactor

- name the no-HTTP-response case explicitly

## 0.15.0 (2026-08-27)

### Feat

- track stack ownership via catena:managed-by tag to block cross-service overwrites [PLAT-247]
- guard deploy-cdk against foreign stack-name collisions [PLAT-247]

### Fix

- fail closed on describe-stacks errors, drop jq dependency [PLAT-247]
- compare stack ownership like-for-like on cost:repo, not repo name [PLAT-247]

## 0.14.3 (2026-08-27)

### Fix

- pin hadolint image and silence DL3064 false positive on release Dockerfile [PLAT-247]

## 0.14.2 (2026-07-15)

### Fix

- **sast-semgrep**: bump actions/upload-artifact v4 -> v6

## 0.14.1 (2026-07-10)

### Fix

- **plat-256**: bump actions/checkout to v7
- **plat-256**: bump actions/checkout to v7
- **plat-256**: bump actions/checkout to v7
- **plat-256**: bump actions/checkout to v7

## 0.14.0 (2026-07-02)

### Feat

- **plat-186**: add Semgrep SAST

## 0.13.0 (2026-06-09)

### Feat

- **PLAT-131**: upgrade node to 24

## 0.12.2 (2026-05-21)

### Fix

- **TECH-4899**: Use system git client to avoid dulwich issues

## 0.12.1 (2026-05-05)

### Fix

- apply latest adjustments to Makefiles/pyprojects

## 0.12.0 (2026-04-20)

### Fix

- last adjustments to keep consistency

## v0.11.1 (2026-04-14)

### Fix

- consolidate configuration files

## v0.11.0 (2026-04-14)

### Feat

- add support for lock/fix-lock (and update some deps)

## v0.10.0 (2026-04-08)

### Feat

- retire black and embrace ruff

### Fix

- update poetry version at setup-python action to 2.3.3

## v0.9.9 (2026-03-20)

### Fix

- **TECH-3948**: force HTTP 1.1 when calling mintlify

## v0.9.8 (2026-03-17)

### Fix

- **TECH-3948**: debug changelog action randomly failing

## v0.9.7 (2026-03-17)

### Fix

- missing updates

## v0.9.6 (2026-03-16)

### Fix

- **TECH-3963**: update actions major versions to use new node24, as node20 is being deprecated from GH Actions

## v0.9.5 (2026-03-16)

### Fix

- **TECH-3948**: pass changelog diff through file instead of raw body

## v0.9.4 (2026-02-25)

### Fix

- add exclusively tag

## v0.9.3 (2026-02-25)

### Fix

- Add input for docker_driver

## v0.9.2 (2026-02-24)

### Fix

- **TECH-3434**: use expected input in mintlify changelog action

## v0.9.1 (2026-02-12)

### Fix

- **TECH-3434**: fix mintlify changelog action

## v0.9.0 (2026-02-11)

### Feat

- improve the changelog action to use oasdiff to compare openapi specs

## v0.8.2 (2026-01-05)

### Fix

- **TECH-2161**: set up docker buildx before deploying CDK

## v0.8.1 (2026-01-05)

### Fix

- **TECH-2161**: optimize static site deployment

## v0.8.0 (2026-01-05)

### Feat

- **TECH-2161**: improve python setup and CDK deploy times

## v0.7.13 (2025-12-15)

### Fix

- add instructions to ignore hidden and exluded endpoints

## v0.7.12 (2025-12-12)

### Fix

- changelog job not exiting loop

## v0.7.11 (2025-12-11)

### Fix

- changelog instructions

## v0.7.10 (2025-12-11)

### Fix

- servers issue

## v0.7.9 (2025-12-11)

### Fix

- changelog action
- changelog action

## v0.7.8 (2025-12-11)

### Fix

- exit rule

## v0.7.7 (2025-12-11)

### Fix

- update changelog action
- instructions to generate changelogs
- request parameter

## v0.7.6 (2025-12-11)

### Fix

- instructions to generate changelogs

## v0.7.5 (2025-12-11)

### Fix

- request parameter

## v0.7.4 (2025-12-11)

### Fix

- pass openapi diff file

## v0.7.3 (2025-12-11)

### Fix

- wrong monitor endpoiint

## v0.7.2 (2025-12-11)

### Fix

- failing to parse correct statuses

## v0.7.1 (2025-12-11)

### Fix

- failing when mintlify was returning 202

## v0.7.0 (2025-12-11)

### Feat

- **TECH-2405**: add actions to autoupdate docs and generate changelogs

## v0.6.0 (2025-11-06)

### Feat

- **TECH-2111**: remove SonarQube step from test action

### Fix

- remove sonar token from action's input
- remove sonar props

## v0.5.0 (2025-10-07)

### Feat

- enable deploying from subdirectories

## v0.4.8 (2025-02-10)

### Fix

- allow tests and setup to run in subdirectories

## v0.4.7 (2025-02-10)

### Fix

- set default python version to 3.12

## v0.4.6 (2025-02-10)

### Fix

- install all extras

## v0.4.5 (2025-02-03)

### Fix

- disable quality gate

## v0.4.4 (2025-02-03)

### Fix

- re-enable-quality gate

## v0.4.3 (2025-02-03)

### Fix

- remove quality gate from tests

## v0.4.2 (2025-02-03)

### Fix

- require token when creating PR

## v0.4.1 (2025-02-03)

### Fix

- add dummy function to generate code coverage

## v0.4.0 (2025-02-03)

### Feat

- add test,lint and checkov actions

## v0.3.1 (2025-02-03)

### Fix

- get template path from context

## v0.3.0 (2025-01-31)

### Feat

- add sonar

### Fix

- python version
- python version
- sonarqube issues

## v0.2.1 (2025-01-31)

### Fix

- deploy action
- deploy action
- deploy action

## v0.2.0 (2025-01-31)

### Feat

- add deploy actions
- create action to build node project
- action to setup node environment
- action to setup python environment
- initial commita

### Fix

- tag prefix issue
- tag prefix
- tag prefix
- tag prefix
