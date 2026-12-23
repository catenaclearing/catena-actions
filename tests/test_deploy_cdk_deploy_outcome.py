"""How composite/deploy-cdk posts deploy outcomes to Slack (PLAT-934).

Every repo that deploys with `deploy-cdk@v0` runs the outcome step, so what matters is that it can never fail or slow a
deploy, posts only for the dev and prod accounts, mentions people only when agreed, and never leaks the Slack token.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml


ACTION_DIR = Path(__file__).resolve().parent.parent / "composite" / "deploy-cdk"
SCRIPT = ACTION_DIR / "deploy-outcome.sh"


def _catena_cdk_account_ids() -> dict[str, str]:
    """The account IDs in catena_cdk, read from its source: importing it starts a Node runtime (~10 s per process)."""
    spec = importlib.util.find_spec("catena_cdk")
    constants = Path(spec.submodule_search_locations[0]) / "constants.py"
    return dict(re.findall(r'^\s+(DEVELOPMENT|PRODUCTION|MANAGEMENT)\s*=\s*"(\d{12})"', constants.read_text(), re.MULTILINE))


ACCOUNTS = _catena_cdk_account_ids()
assert set(ACCOUNTS) == {"DEVELOPMENT", "PRODUCTION", "MANAGEMENT"}, "could not read the account IDs from catena_cdk"
DEV, PROD, MANAGEMENT = ACCOUNTS["DEVELOPMENT"], ACCOUNTS["PRODUCTION"], ACCOUNTS["MANAGEMENT"]

TOKEN = "xoxb-super-secret-token-123"
DEV_CHANNEL = "C0TESTDEV"
PROD_CHANNEL = "C0TESTPROD"
SUBTEAM = "S0TESTGROUP"
CHANNEL_PARAMETER = "/platform/deploy-notify/channel"
ONCALL_PARAMETER = "/platform/deploy-notify/oncall-group"

ACTION = yaml.safe_load((ACTION_DIR / "action.yaml").read_text())
STEPS = ACTION["runs"]["steps"]
OUTCOME_STEP = STEPS[-1]
CREDENTIALS_STEP = STEPS[-2]
AWS_KEYS = {
    "AWS_ACCESS_KEY_ID": "aws-access-key-id",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-access-key",
    "AWS_SESSION_TOKEN": "aws-session-token",
}


# --- the composite: where the step sits and how it is wired ---------------------------------------------------------


def test_the_outcome_step_is_last_and_cannot_fail_or_be_skipped():
    assert OUTCOME_STEP["id"] == "deploy-outcome"
    assert OUTCOME_STEP["if"] == "always()"
    assert OUTCOME_STEP["continue-on-error"] is True
    assert OUTCOME_STEP["shell"] == "bash"


def test_the_outcome_step_has_a_short_timeout_and_runs_the_script_next_to_the_action():
    assert OUTCOME_STEP["run"].startswith('timeout --kill-after=5 60 "$ACTION_PATH/deploy-outcome.sh" || echo ')
    assert OUTCOME_STEP["env"]["ACTION_PATH"] == "${{ github.action_path }}"
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text().startswith("#!/bin/bash\n")


def test_the_outcome_step_reads_the_prod_gate_outcome_and_the_dev_lock_block():
    env = OUTCOME_STEP["env"]
    assert env["PROD_GATE_OUTCOME"] == "${{ steps.prod-gate.outputs.outcome }}"
    assert env["DEV_LOCK_BLOCKED_OUTCOME"] == "${{ steps.dev-lock-blocked.outcome }}"
    assert env["IS_FAILURE"] == "${{ github.action_status == 'failure' }}"
    assert env["IS_CANCELLED"] == "${{ job.status == 'cancelled' }}"
    assert env["START_EPOCH"] == "${{ steps.deploy-start.outputs.epoch }}"


def test_the_outcome_credentials_step_runs_just_before_and_cannot_fail_or_stall_the_deploy():
    assert CREDENTIALS_STEP["id"] == "deploy-outcome-credentials"
    assert CREDENTIALS_STEP["if"] == "always() && steps.deploy-outcome-oidc.outputs.available == 'true'"
    assert CREDENTIALS_STEP["continue-on-error"] is True
    assert CREDENTIALS_STEP["with"]["retry-max-attempts"] == 3
    assert CREDENTIALS_STEP["with"]["action-timeout-s"] == 30


@pytest.mark.parametrize(("token", "written"), [("a-token", "available=true\n"), ("", ""), (None, "")])
def test_without_a_github_oidc_token_the_outcome_credentials_step_is_skipped(tmp_path, token, written):
    """Even with other AWS logins available in the job."""
    check = STEPS[-3]
    assert (check["id"], check["if"], check["continue-on-error"]) == ("deploy-outcome-oidc", "always()", True)
    output = tmp_path / "output"
    output.touch()
    env = {"GITHUB_OUTPUT": str(output), "AWS_PROFILE": "other", "WEB_IDENTITY_TOKEN_FILE": "token-file"}
    if token is not None:
        env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = token
    subprocess.run(["/bin/bash", "-e", "-c", check["run"]], env=env, check=True)  # noqa: S603
    assert output.read_text() == written


def test_the_outcome_credentials_are_the_deploy_role_through_oidc_and_reach_only_the_outcome_step():
    """With credentials left by an earlier step and no OIDC token, the action would assume the role with those."""
    deploy = next(item for item in STEPS if item.get("name") == "Configure AWS credentials")
    assert CREDENTIALS_STEP["uses"] == deploy["uses"]
    assert deploy["with"].items() <= CREDENTIALS_STEP["with"].items()
    assert CREDENTIALS_STEP["env"] == dict.fromkeys(AWS_KEYS, "")
    assert CREDENTIALS_STEP["with"]["role-chaining"] is False
    assert CREDENTIALS_STEP["with"]["translate-env-variables"] is False
    assert "web-identity-token-file" not in CREDENTIALS_STEP["with"]
    assert "aws-access-key-id" not in CREDENTIALS_STEP["with"]
    assert CREDENTIALS_STEP["with"]["output-credentials"] is True
    assert CREDENTIALS_STEP["with"]["output-env-credentials"] is False
    assert [item["id"] for item in STEPS if "steps.deploy-outcome-credentials" in json.dumps(item)] == ["deploy-outcome"]
    env = OUTCOME_STEP["env"]
    assert env["CREDENTIALS_OUTCOME"] == "${{ steps.deploy-outcome-credentials.outcome }}"
    assert env["AWS_REGION"] == "${{ inputs.aws_region }}"
    for variable, output in AWS_KEYS.items():
        assert env[variable] == f"${{{{ steps.deploy-outcome-credentials.outputs.{output} }}}}"


def session_policy(**inputs: str) -> dict:
    """The policy as the runner renders it, with the action's defaults for the inputs that are not given."""
    text = CREDENTIALS_STEP["with"]["inline-session-policy"]
    values = {name: item.get("default", "") for name, item in ACTION["inputs"].items()} | inputs
    return json.loads(re.sub(r"\$\{\{ inputs\.(\w+) \}\}", lambda ref: values[ref[1]], text))


def test_the_outcome_credentials_can_only_read_the_token_secret_and_the_two_parameters():
    assert session_policy()["Statement"] == [
        {
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": "arn:aws:secretsmanager:*:*:secret:/platform/prod-deploy-control/slack-bot-token-*",
        },
        {
            "Effect": "Allow",
            "Action": "ssm:GetParameters",
            "Resource": [
                "arn:aws:ssm:*:*:parameter/platform/deploy-notify/channel",
                "arn:aws:ssm:*:*:parameter/platform/deploy-notify/oncall-group",
            ],
        },
    ]


def test_blank_parameter_names_leave_a_valid_policy_that_allows_no_parameter():
    policy = session_policy(deploy_notify_channel_parameter="", deploy_notify_oncall_parameter="")
    assert policy["Statement"][1]["Resource"] == ["arn:aws:ssm:*:*:parameter"] * 2


@pytest.mark.parametrize("name", ["action.yaml", "README.md", "deploy-outcome.sh"])
def test_no_slack_id_is_in_this_public_repo(name):
    assert re.findall(r"\b[CGSUW]0[A-Z0-9]{6,}\b", (ACTION_DIR / name).read_text()) == []


def test_every_step_uses_only_what_the_runner_accepts_in_a_composite():
    """One unknown key, or a status function outside `if`, and the runner refuses to load the action: every deploy fails.

    From action_yaml.json in actions/runner (run-step, uses-step, step-env).
    """
    common = {"name", "id", "if", "env", "continue-on-error"}
    for item in STEPS:
        allowed = common | ({"run", "shell", "working-directory"} if "run" in item else {"uses", "with"})
        assert set(item) <= allowed, item.get("name")
        rest = json.dumps({key: value for key, value in item.items() if key not in {"if", "run"}})
        assert not re.search(r"\$\{\{[^}]*\b(always|cancelled|failure|success)\(\)", rest), item.get("name")


@pytest.mark.skipif(shutil.which("timeout") is None, reason="GNU timeout is not installed")
def test_a_hung_script_is_stopped_without_failing_the_step(tmp_path):
    (tmp_path / "deploy-outcome.sh").write_text("#!/bin/bash\nsleep 30\n")
    (tmp_path / "deploy-outcome.sh").chmod(0o755)
    command = OUTCOME_STEP["run"].replace(" 60 ", " 1 ")
    env = {"PATH": os.environ["PATH"], "ACTION_PATH": str(tmp_path)}
    result = subprocess.run(["/bin/bash", "-e", "-c", command], env=env, capture_output=True, text=True, check=False, timeout=15)  # noqa: S603
    assert result.returncode == 0
    assert "stopped, exit code 124" in result.stdout


def test_no_expression_is_inside_the_script_that_runs():
    assert "${{" not in OUTCOME_STEP["run"]


def test_the_start_time_step_cannot_fail_the_job():
    start = next(item for item in STEPS if item.get("id") == "deploy-start")
    assert start["continue-on-error"] is True
    assert start["run"].rstrip().endswith("|| true")
    assert STEPS.index(start) < STEPS.index(next(item for item in STEPS if item.get("id") == "prod-gate"))


def test_the_new_inputs_and_their_defaults():
    inputs = ACTION["inputs"]
    assert inputs["deploy_notify_channel_parameter"]["default"] == CHANNEL_PARAMETER
    assert inputs["deploy_notify_oncall_parameter"]["default"] == ONCALL_PARAMETER
    assert inputs["deploy_notify_token_secret"]["default"] == "/platform/prod-deploy-control/slack-bot-token"
    assert inputs["prod_account_id"]["default"] == PROD
    for name in (
        "deploy_notify_channel_parameter",
        "deploy_notify_oncall_parameter",
        "deploy_notify_token_secret",
    ):
        assert inputs[name]["required"] is False


# --- the script, with a fake aws and a fake curl on PATH --------------------------------------------------------------


@pytest.fixture(name="fakes")
def fakes_fixture(tmp_path: Path) -> Path:
    """Fake `aws` (sts, ssm and secretsmanager) and fake `curl` (logs argv, stdin and body; can fail or answer anything)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$AWS_LOG"\n'
        'echo "$AWS_ACCESS_KEY_ID $AWS_SECRET_ACCESS_KEY $AWS_SESSION_TOKEN ${AWS_PROFILE-none}" >> "$AWS_LOG.keys"\n'
        'case "$1" in\n'
        "  sts)\n"
        '    [ -n "$FAKE_AWS_FAIL" ] && { echo boom >&2; exit 255; }\n'
        '    echo "$FAKE_AWS_ACCOUNT" ;;\n'
        # Like the real get-parameters: a blank name fails the call, an unknown one is listed in InvalidParameters.
        "  ssm)\n"
        '    [ -n "$FAKE_SSM_FAIL" ] && { echo "AccessDeniedException" >&2; exit 254; }\n'
        '    [ -n "$FAKE_SSM_DENY" ] && [[ " $* " == *" $FAKE_SSM_DENY "* ]] && { echo "AccessDeniedException" >&2; exit 254; }\n'
        "    shift 3\n"
        "    for arg; do\n"
        "      shift\n"
        '      case "$arg" in --*) break ;; "") exit 254 ;; *) set -- "$@" "$arg"; count=$((count + 1)) ;; esac\n'
        "    done\n"
        '    while [ $# -gt "$count" ]; do shift; done\n'
        '    jq -n --argjson store "$FAKE_PARAMETERS" \'$ARGS.positional as $names | {\n'
        "      Parameters: [$names[] | select($store[.] != null) | {Name: ., Value: $store[.]}],\n"
        '      InvalidParameters: [$names[] | select($store[.] == null)]}\' --args "$@" ;;\n'
        "  secretsmanager)\n"
        '    [ -n "$FAKE_SECRET_FAIL" ] && { echo "AccessDenied" >&2; exit 254; }\n'
        '    echo "$FAKE_TOKEN" ;;\n'
        "esac\n"
    )
    aws.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$CURL_LOG"\n'
        'cat > "$CURL_STDIN"\n'
        "while [ $# -gt 0 ]; do\n"
        '  case "$1" in --data-binary) case "$2" in @*) cat "${2#@}" > "$CURL_BODY" ;; esac ;; esac\n'
        "  shift\n"
        "done\n"
        '[ -n "$FAKE_CURL_EXIT" ] && exit "$FAKE_CURL_EXIT"\n'
        # An empty FAKE_CURL_RESPONSE must answer empty, so test "set", not "non-empty"; no ${:-} default, whose
        # quoting differs between dash (CI) and bash (macOS /bin/sh).
        'if [ "${FAKE_CURL_RESPONSE+set}" = set ]; then printf \'%s\\n\' "$FAKE_CURL_RESPONSE"; else echo \'{"ok":true}\'; fi\n'
    )
    curl.chmod(0o755)
    return bin_dir


class Result:
    def __init__(self, code: int, output: str, tmp_path: Path):
        self.code = code
        self.output = output
        self.curl_log = (tmp_path / "curl.log").read_text() if (tmp_path / "curl.log").exists() else ""
        self.curl_stdin = (tmp_path / "curl.stdin").read_text() if (tmp_path / "curl.stdin").exists() else ""
        body = tmp_path / "curl.body"
        self.body = json.loads(body.read_text()) if body.exists() else None
        self.aws_log = (tmp_path / "aws.log").read_text() if (tmp_path / "aws.log").exists() else ""

    @property
    def posted(self) -> bool:
        return self.body is not None

    @property
    def text(self) -> str:
        return self.body["text"]


def parameters(channel: str | None = PROD_CHANNEL, group: str | None = SUBTEAM) -> str:
    """The account's Parameter Store, for FAKE_PARAMETERS; None leaves that parameter out."""
    return json.dumps({CHANNEL_PARAMETER: channel, ONCALL_PARAMETER: group})


def run_script(tmp_path: Path, fakes: Path, path: str | None = None, **overrides: str) -> Result:
    env = {
        "PATH": path or f"{fakes}{os.pathsep}{os.environ['PATH']}",
        "TMPDIR": str(tmp_path),
        "AWS_LOG": str(tmp_path / "aws.log"),
        "CURL_LOG": str(tmp_path / "curl.log"),
        "CURL_STDIN": str(tmp_path / "curl.stdin"),
        "CURL_BODY": str(tmp_path / "curl.body"),
        "FAKE_AWS_ACCOUNT": PROD,
        "FAKE_TOKEN": TOKEN,
        "CREDENTIALS_OUTCOME": "success",
        "AWS_ACCESS_KEY_ID": "own-id",
        "AWS_SECRET_ACCESS_KEY": "own-secret",
        "AWS_SESSION_TOKEN": "own-token",
        "DEV_LOCK_ACCOUNT_ID": DEV,
        "PROD_ACCOUNT_ID": PROD,
        "FAKE_PARAMETERS": parameters(),
        "CHANNEL_PARAMETER": CHANNEL_PARAMETER,
        "ONCALL_PARAMETER": ONCALL_PARAMETER,
        "TOKEN_SECRET": "/platform/deploy-notify/slack-bot-token",
        "STACK_NAME": "Example-Stack",
        "START_EPOCH": str(int(time.time()) - 125),
        "PROD_GATE_OUTCOME": "",
        "DEV_LOCK_BLOCKED_OUTCOME": "skipped",
        "IS_CANCELLED": "false",
        "IS_FAILURE": "false",
        "REF_NAME": "main",
        "PR_NUMBER": "",
        "GITHUB_ACTOR": "octocat",
        "GITHUB_REPOSITORY": "catenaclearing/example",
        "GITHUB_RUN_ID": "4242",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": "0123456789abcdef0123456789abcdef01234567",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_SERVER_URL": "https://github.com",
        **overrides,
    }
    result = subprocess.run(["/bin/bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    return Result(result.returncode, result.stdout + result.stderr, tmp_path)


def prod(tmp_path, fakes, **overrides):
    return run_script(tmp_path, fakes, FAKE_AWS_ACCOUNT=PROD, **overrides)


def dev(tmp_path, fakes, **overrides):
    """Dev with a channel parameter; the real dev account has none, which the tests on the defaults cover."""
    return run_script(tmp_path, fakes, **{"FAKE_AWS_ACCOUNT": DEV, "FAKE_PARAMETERS": parameters(DEV_CHANNEL), **overrides})


OUTCOMES = {
    "success": {},
    "failure": {"IS_FAILURE": "true"},
    "cancelled": {"IS_CANCELLED": "true"},
    "held": {"IS_FAILURE": "true", "PROD_GATE_OUTCOME": "held"},
    "blocked": {"IS_FAILURE": "true", "DEV_LOCK_BLOCKED_OUTCOME": "failure"},
}


# the action's own defaults


def action_defaults() -> dict[str, str]:
    """The script's env as the outcome step sets it from the inputs, when the caller passes none of the optional ones."""
    refs = {name: re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", value) for name, value in OUTCOME_STEP["env"].items()}
    inputs = {name: ACTION["inputs"][ref[1]] for name, ref in refs.items() if ref}
    return {name: item["default"] for name, item in inputs.items() if "default" in item}


def test_with_the_defaults_a_prod_failure_posts_to_the_parameters_channel_and_mentions_its_group(tmp_path, fakes):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **action_defaults())
    assert result.code == 0
    assert result.body["channel"] == PROD_CHANNEL
    assert f"<!subteam^{SUBTEAM}>" in result.text
    assert f"ssm get-parameters --names {CHANNEL_PARAMETER} --output json" in result.aws_log
    assert f"ssm get-parameters --names {ONCALL_PARAMETER} --output json" in result.aws_log
    assert "--secret-id /platform/prod-deploy-control/slack-bot-token " in result.aws_log


@pytest.mark.parametrize("answer", [{"FAKE_PARAMETERS": "{}"}, {"FAKE_SSM_FAIL": "1"}], ids=["missing", "denied"])
def test_with_the_defaults_dev_without_parameters_posts_nothing(tmp_path, fakes, answer):
    result = dev(tmp_path, fakes, IS_FAILURE="true", **answer, **action_defaults())
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "secretsmanager" not in result.aws_log


# environment selection


def test_a_prod_success_posts_one_message_without_mentions_to_the_prod_channel(tmp_path, fakes):
    result = prod(tmp_path, fakes)
    assert result.code == 0
    assert result.body["channel"] == PROD_CHANNEL
    assert "<!" not in result.text
    assert "succeeded" in result.text
    assert len(result.curl_log.splitlines()) == 1
    assert "thread_ts" not in result.body


def test_a_dev_push_to_main_success_posts_to_the_dev_channel_without_mentions(tmp_path, fakes):
    result = dev(tmp_path, fakes)
    assert result.code == 0
    assert result.body["channel"] == DEV_CHANNEL
    assert "<!" not in result.text


@pytest.mark.parametrize("account", [MANAGEMENT, "000000000000"], ids=["management", "unknown"])
def test_other_accounts_post_nothing_and_make_no_slack_call(tmp_path, fakes, account):
    result = run_script(tmp_path, fakes, FAKE_AWS_ACCOUNT=account, IS_FAILURE="true")
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "neither the development nor the production account" in result.output
    assert "secretsmanager" not in result.aws_log
    assert "ssm" not in result.aws_log


def with_leftover_credentials(outcome: str, outputs: dict[str, str]) -> dict[str, str]:
    """What the script sees when an earlier step left credentials in the job: the step's own env wins over them."""
    leftover = {**{name: f"leftover-{name}" for name in AWS_KEYS}, "AWS_PROFILE": "leftover"}
    values = {f"${{{{ steps.deploy-outcome-credentials.outputs.{name} }}}}": outputs.get(name, "") for name in AWS_KEYS.values()}
    values["${{ steps.deploy-outcome-credentials.outcome }}"] = outcome
    return leftover | {name: values[value] for name, value in OUTCOME_STEP["env"].items() if value in values}


OWN = {"aws-access-key-id": "step-id", "aws-secret-access-key": "step-secret", "aws-session-token": "step-token"}


@pytest.mark.parametrize(
    ("outcome", "outputs"),
    [
        ("failure", {}),
        ("skipped", {}),
        ("cancelled", {}),
        ("failure", OWN),
        ("", {}),
        *(("success", {**OWN, name: ""}) for name in OWN),
    ],
    ids=["failed", "skipped-without-oidc", "cancelled", "failed-with-outputs", "never-ran", "no-key", "no-secret", "no-token"],
)
def test_without_its_own_credentials_it_makes_no_aws_call_and_says_why(tmp_path, fakes, outcome, outputs):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **with_leftover_credentials(outcome, outputs))
    assert (result.code, result.posted, result.curl_log, result.aws_log) == (0, False, "", "")
    assert f"no AWS credentials for the post (credentials step: {outcome or 'did not run'})" in result.output


def test_its_own_credentials_are_used_when_an_earlier_step_left_others(tmp_path, fakes):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **with_leftover_credentials("success", OWN))
    assert result.posted
    assert set((tmp_path / "aws.log.keys").read_text().splitlines()) == {"step-id step-secret step-token none"}


def test_a_failed_account_lookup_posts_nothing(tmp_path, fakes):
    result = run_script(tmp_path, fakes, FAKE_AWS_FAIL="1", IS_FAILURE="true")
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "could not tell which AWS account" in result.output


def test_blank_account_settings_post_nothing_and_never_match_a_failed_lookup(tmp_path, fakes):
    both = run_script(tmp_path, fakes, DEV_LOCK_ACCOUNT_ID="", PROD_ACCOUNT_ID="", IS_FAILURE="true")
    assert (both.code, both.posted, both.curl_log) == (0, False, "")
    assert "both blank" in both.output
    empty_answer = run_script(tmp_path, fakes, FAKE_AWS_ACCOUNT="", PROD_ACCOUNT_ID="", IS_FAILURE="true")
    assert (empty_answer.code, empty_answer.posted) == (0, False)
    blank_prod = run_script(tmp_path, fakes, FAKE_AWS_ACCOUNT=PROD, PROD_ACCOUNT_ID="")
    assert (blank_prod.code, blank_prod.posted) == (0, False)


@pytest.mark.parametrize("runner", [prod, dev])
def test_a_blank_channel_parameter_name_turns_posts_off(tmp_path, fakes, runner):
    result = runner(tmp_path, fakes, IS_FAILURE="true", CHANNEL_PARAMETER=" ")
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "is blank" in result.output
    assert "ssm" not in result.aws_log


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"FAKE_PARAMETERS": parameters(channel=None)}, "is missing or is not a Slack channel ID"),
        ({"FAKE_PARAMETERS": parameters(channel="#deploys")}, "is missing or is not a Slack channel ID"),
        ({"FAKE_SSM_FAIL": "1"}, "could not read the Slack channel from Parameter Store"),
    ],
    ids=["missing", "invalid", "denied"],
)
def test_without_a_channel_a_prod_failure_posts_nothing_and_says_why(tmp_path, fakes, answer, reason):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **answer)
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert len(result.output.splitlines()) == 1
    assert reason in result.output
    assert "#deploys" not in result.output
    assert "secretsmanager" not in result.aws_log


def test_the_slack_ids_are_never_logged(tmp_path, fakes):
    result = prod(tmp_path, fakes, IS_FAILURE="true")
    assert result.posted
    assert PROD_CHANNEL not in result.output
    assert SUBTEAM not in result.output


# mention matrix


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_prod_mentions_by_outcome(tmp_path, fakes, outcome):
    result = prod(tmp_path, fakes, **OUTCOMES[outcome])
    assert result.code == 0
    if outcome == "failure":
        assert result.text.startswith(f"<!here> <!subteam^{SUBTEAM}>")
    else:
        assert "<!" not in result.text


@pytest.mark.parametrize("outcome", list(OUTCOMES))
def test_dev_mentions_by_outcome_and_never_the_subteam(tmp_path, fakes, outcome):
    result = dev(tmp_path, fakes, **OUTCOMES[outcome])
    assert result.code == 0
    assert "subteam" not in result.text
    if outcome == "failure":
        assert result.text.startswith("<!here> ")
    else:
        assert "<!" not in result.text


@pytest.mark.parametrize(
    "group",
    [{"FAKE_PARAMETERS": parameters(group=None)}, {"ONCALL_PARAMETER": ""}, {"FAKE_SSM_DENY": ONCALL_PARAMETER}],
    ids=["missing", "blank-name", "denied"],
)
def test_a_prod_failure_without_a_subteam_posts_with_here_only_and_warns(tmp_path, fakes, group):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **group)
    assert result.body["channel"] == PROD_CHANNEL
    assert result.text.startswith("<!here> ")
    assert "subteam" not in result.text
    assert "::warning::" in result.output


@pytest.mark.parametrize("subteam", ["S1> <!channel", "U0PERSON1", "C0CHANNEL", "oncall", "s0oncall1"])
def test_a_malformed_subteam_id_is_not_put_in_the_message(tmp_path, fakes, subteam):
    result = prod(tmp_path, fakes, IS_FAILURE="true", FAKE_PARAMETERS=parameters(group=subteam))
    assert "::warning::" in result.output
    assert "<!channel" not in result.text
    assert "subteam" not in result.text


# the dev event filter


@pytest.mark.parametrize(
    ("event", "ref"),
    [("pull_request", "refs/pull/7/merge"), ("push", "refs/heads/feature"), ("workflow_dispatch", "refs/heads/main"), ("labeled", "")],
)
@pytest.mark.parametrize("outcome", ["success", "cancelled", "held", "blocked"])
def test_dev_non_failures_post_only_for_pushes_to_main(tmp_path, fakes, event, ref, outcome):
    result = dev(tmp_path, fakes, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, **OUTCOMES[outcome])
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "only posted for pushes to main" in result.output
    assert "ssm" not in result.aws_log


@pytest.mark.parametrize(("event", "ref"), [("pull_request", "refs/pull/7/merge"), ("push", "refs/heads/feature"), ("labeled", "")])
def test_dev_failures_always_post(tmp_path, fakes, event, ref):
    result = dev(tmp_path, fakes, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, IS_FAILURE="true")
    assert result.posted
    assert result.text.startswith("<!here> ")


@pytest.mark.parametrize(("event", "ref"), [("pull_request", "refs/pull/7/merge"), ("push", "refs/heads/feature"), ("schedule", "")])
def test_prod_always_posts(tmp_path, fakes, event, ref):
    assert prod(tmp_path, fakes, GITHUB_EVENT_NAME=event, GITHUB_REF=ref).posted


# held, blocked and a missing prod gate


def test_held_is_reported_as_held_never_as_a_failure(tmp_path, fakes):
    result = prod(tmp_path, fakes, **OUTCOMES["held"])
    assert "held" in result.text.lower()
    assert "fail" not in result.text.lower()
    assert "<!" not in result.text


def test_a_blocked_dev_deploy_is_reported_as_blocked_never_as_a_failure(tmp_path, fakes):
    result = dev(tmp_path, fakes, **OUTCOMES["blocked"])
    assert "blocked" in result.text.lower()
    assert "fail" not in result.text.lower()


def test_a_missing_prod_gate_output_falls_back_to_the_normal_outcome(tmp_path, fakes):
    """The prod-gate step may not exist in a caller's version of the composite: its expression is then empty."""
    failed = prod(tmp_path, fakes, IS_FAILURE="true", PROD_GATE_OUTCOME="")
    assert "failed" in failed.text
    ok = prod(tmp_path, fakes, PROD_GATE_OUTCOME="")
    assert "succeeded" in ok.text
    allowed = prod(tmp_path, fakes, PROD_GATE_OUTCOME="allowed", IS_FAILURE="true")
    assert "failed" in allowed.text


# content and escaping


def test_the_message_has_the_agreed_content(tmp_path, fakes):
    result = prod(tmp_path, fakes, IS_FAILURE="true", PR_NUMBER="77", REF_NAME="feature/x")
    for expected in (
        "catenaclearing/example",
        "Example-Stack",
        "prod",
        "feature/x",
        "PR: #77",
        "octocat",
        "0123456",
        "https://github.com/catenaclearing/example/actions/runs/4242/attempts/2",
    ):
        assert expected in result.text, expected
    assert re.search(r"Duration: 2m [5-9]s", result.text)
    assert "0123456789" not in result.text
    assert "@octocat" not in result.text
    assert "PR:" not in prod(tmp_path, fakes).text


def test_an_unknown_start_time_does_not_stop_the_post(tmp_path, fakes):
    assert "Duration: unknown" in prod(tmp_path, fakes, START_EPOCH="").text


def test_user_controlled_fields_are_escaped_for_slack(tmp_path, fakes):
    result = prod(tmp_path, fakes, REF_NAME="a<!channel>&b", GITHUB_ACTOR="<!here>", STACK_NAME="x&<y>")
    assert "a&lt;!channel&gt;&amp;b" in result.text
    assert "&lt;!here&gt;" in result.text
    assert "x&amp;&lt;y&gt;" in result.text
    assert "<!channel" not in result.text
    assert "<!here>" not in result.text


def test_a_message_is_valid_json_with_awkward_characters(tmp_path, fakes):
    assert prod(tmp_path, fakes, REF_NAME='quote" back\\slash\nnewline').posted


# the token


@pytest.mark.parametrize(
    ("outcome", "services"), [("success", ["sts", "ssm", "secretsmanager"]), ("failure", ["sts", "ssm", "ssm", "secretsmanager"])]
)
def test_every_aws_call_is_bounded(tmp_path, fakes, outcome, services):
    calls = prod(tmp_path, fakes, **OUTCOMES[outcome]).aws_log.splitlines()
    assert [call.split()[0] for call in calls] == services
    assert all("--cli-connect-timeout 3 --cli-read-timeout 5" in call for call in calls)
    assert "export AWS_MAX_ATTEMPTS=2" in SCRIPT.read_text()


def test_the_token_is_read_from_secrets_manager_with_the_configured_secret_id(tmp_path, fakes):
    result = prod(tmp_path, fakes, TOKEN_SECRET="/custom/secret")
    secret_calls = [line for line in result.aws_log.splitlines() if line.startswith("secretsmanager")]
    assert len(secret_calls) == 1
    assert "get-secret-value --secret-id /custom/secret" in secret_calls[0]
    assert "timeout" in secret_calls[0]


def test_the_token_never_appears_in_argv_or_output_and_is_masked(tmp_path, fakes):
    result = prod(tmp_path, fakes, IS_FAILURE="true")
    assert TOKEN not in result.curl_log
    assert TOKEN not in result.aws_log
    assert TOKEN not in json.dumps(result.body)
    assert result.curl_stdin == f"Authorization: Bearer {TOKEN}\n"
    assert f"::add-mask::{TOKEN}" in result.output
    assert result.output.replace(f"::add-mask::{TOKEN}", "").count(TOKEN) == 0
    assert "-H @-" in result.curl_log
    assert "--max-time" in result.curl_log
    assert "chat.postMessage" in result.curl_log


def test_the_token_is_not_logged_when_slack_rejects_it(tmp_path, fakes):
    result = prod(tmp_path, fakes, FAKE_CURL_RESPONSE=f'{{"ok":false,"error":"invalid_auth","echo":"{TOKEN}"}}')
    assert result.output.replace(f"::add-mask::{TOKEN}", "").count(TOKEN) == 0


# every error path exits 0 and says why


def test_a_missing_secret_or_access_denied_posts_nothing(tmp_path, fakes):
    result = prod(tmp_path, fakes, FAKE_SECRET_FAIL="1", IS_FAILURE="true")
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "could not read the Slack token" in result.output


@pytest.mark.parametrize("token", ["", "None"])
def test_an_empty_token_posts_nothing(tmp_path, fakes, token):
    result = prod(tmp_path, fakes, FAKE_TOKEN=token)
    assert (result.code, result.posted, result.curl_log) == (0, False, "")
    assert "could not read the Slack token" in result.output


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"FAKE_CURL_RESPONSE": '{"ok":false,"error":"channel_not_found"}'}, "channel_not_found"),
        ({"FAKE_CURL_RESPONSE": '{"ok":false,"error":"invalid_auth"}'}, "invalid_auth"),
        ({"FAKE_CURL_RESPONSE": "<html>bad gateway</html>"}, "Slack rejected"),
        ({"FAKE_CURL_RESPONSE": ""}, "Slack rejected"),
        ({"FAKE_CURL_EXIT": "28"}, "curl exited with 28"),
        ({"FAKE_CURL_EXIT": "6"}, "curl exited with 6"),
    ],
    ids=["channel", "bad-token", "html", "empty", "timeout", "network"],
)
def test_a_slack_error_exits_zero_with_a_reason(tmp_path, fakes, overrides, reason):
    result = prod(tmp_path, fakes, IS_FAILURE="true", **overrides)
    assert result.code == 0
    assert reason in result.output


@pytest.mark.parametrize("missing", ["jq", "curl", "aws"])
def test_missing_tooling_exits_zero_with_a_reason(tmp_path, fakes, missing):
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("date", "mktemp", "rm", "cat", "jq", "sh"):
        found = shutil.which(name)
        if found and name != missing:
            (tools / name).symlink_to(found)
    for name in ("aws", "curl"):
        if name != missing:
            (tools / name).symlink_to(fakes / name)
    result = run_script(tmp_path, fakes, path=str(tools), IS_FAILURE="true")
    assert result.code == 0
    assert f"{missing} is not available" in result.output
    assert not result.posted


def test_the_script_exits_zero_with_nothing_configured(tmp_path, fakes):
    env = {"PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}", "AWS_LOG": str(tmp_path / "a"), "CURL_LOG": str(tmp_path / "c")}
    result = subprocess.run(["/bin/bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == 0
