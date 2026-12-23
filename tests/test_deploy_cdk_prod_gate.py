"""The prod gate in composite/deploy-cdk (PLAT-936): freeze and quicksilver hold prod deploys, and it fails closed.

The decision table runs prod-gate.sh with a fake `aws` on PATH. The DynamoDB Local test at the end runs the real `aws`
CLI, and is skipped unless PROD_GATE_DYNAMODB_ENDPOINT is set (it fails in CI when it is not).
"""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_deploy_cdk_dev_lock import ACTION, ACTION_DIR, DEV, MANAGEMENT, PROD, STEPS, position, step


GATE_SCRIPT = ACTION_DIR / "prod-gate.sh"
TABLE = "catena-prod-deploy-control"
NOW = int(time.time())

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is needed to run the gate")


def item(**attributes: str) -> str:
    """A get-item answer for an item with these attributes; expires_at and set_at are numbers."""
    typed = {"pk": {"S": "X"}}
    for name, value in attributes.items():
        typed[name] = {"N": value} if name in {"expires_at", "set_at"} else {"S": value}
    return json.dumps({"Item": typed})


FREEZE = item(reason="incident 42", set_by="U1")
OWN_QS = item(holder_slack_user="UME", holder_name="Me", expires_at=str(NOW + 3600))
OTHER_QS = item(holder_slack_user="UOTHER", holder_name="Dana", expires_at=str(NOW + 3600))
EXPIRED_QS = item(holder_slack_user="UOTHER", holder_name="Dana", expires_at=str(NOW - 5))
LINK_ME = item(slack_user="UME")


@pytest.fixture(name="fake_aws")
def fake_aws_fixture(tmp_path: Path) -> Path:
    """A stand-in `aws`: logs every call to $AWS_LOG and answers from FAKE_* variables.

    FAKE_ACCOUNT / FAKE_STS_FAIL for sts; FAKE_FREEZE, FAKE_QUICKSILVER, FAKE_LINK for the get-item of that key (unset =
    no item); FAKE_DDB_FAIL makes every dynamodb get-item fail; FAKE_WRITE_FAIL makes the write fail; FAKE_BREAK_GLASS is
    the SSM value, answered as JSON (unset = parameter missing). FAKE_FAIL_KEY makes the get-item of that pk or sk fail.
    FAKE_LINK_OTHER is the link of the login "other-login"; FAKE_WARNING is printed to stderr by every call.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(
        r"""#!/bin/bash
echo "$*" >> "$AWS_LOG"
[ -n "$FAKE_WARNING" ] && echo "$FAKE_WARNING" >&2
EMPTY=''  # the real CLI prints nothing for a key with no item
case "$*" in
  *"sts get-caller-identity"*)
    [ -n "$FAKE_STS_FAIL" ] && { echo "sts boom" >&2; exit 255; }
    echo "$FAKE_ACCOUNT" ;;
  *"dynamodb get-item"*)
    [ -n "$FAKE_DDB_FAIL" ] && { echo "$FAKE_DDB_FAIL" >&2; exit 255; }
    [ -n "$FAKE_FAIL_KEY" ] && case "$*" in *"\"$FAKE_FAIL_KEY\""*) echo "denied" >&2; exit 255 ;; esac
    case "$*" in
      *'"FREEZE"'*) echo "${FAKE_FREEZE:-$EMPTY}" ;;
      *'"QUICKSILVER"'*) echo "${FAKE_QUICKSILVER:-$EMPTY}" ;;
      *'"USER#github"'*'"other-login"'*) echo "${FAKE_LINK_OTHER:-$EMPTY}" ;;
      *'"USER#github"'*) echo "${FAKE_LINK:-$EMPTY}" ;;
      *) exit 9 ;;
    esac ;;
  *"dynamodb transact-write-items"*)
    [ -n "$FAKE_WRITE_FAIL" ] && { echo "write boom" >&2; exit 255; }
    echo "{}" ;;
  *"ssm get-parameter"*)
    [ -z "${FAKE_BREAK_GLASS+x}" ] && { echo "ParameterNotFound" >&2; exit 254; }
    jq -n --arg value "$FAKE_BREAK_GLASS" '$value' ;;
  *) exit 8 ;;
esac
"""
    )
    aws.chmod(0o755)
    return bin_dir


def run_gate(tmp_path: Path, fake_aws: Path, **overrides: str | None) -> dict:
    """Run the gate; returns code, outcome (from GITHUB_OUTPUT), output text, and the aws calls."""
    log = tmp_path / "aws.log"
    log.unlink(missing_ok=True)
    output = tmp_path / "github_output"
    output.unlink(missing_ok=True)
    env = {
        "PATH": f"{fake_aws}{os.pathsep}{os.environ['PATH']}",
        "AWS_LOG": str(log),
        "GITHUB_OUTPUT": str(output),
        "PROD_ACCOUNT_ID": PROD,
        "PROD_GATE_TABLE_NAME": TABLE,
        "STACK_NAME": "Example-Production",
        "GITHUB_ACTOR": "Me-Login",
        "GITHUB_REPOSITORY": "catenaclearing/example",
        "GITHUB_RUN_ID": "100",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_JOB": "deploy-production",
        "GITHUB_SHA": "abc123",
        "GITHUB_REF": "refs/heads/main",
        "FAKE_ACCOUNT": PROD,
        "TZ": "UTC",
    }
    env.update({key: value for key, value in overrides.items() if value is not None})
    result = subprocess.run(["/bin/bash", str(GATE_SCRIPT)], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    written = output.read_text().strip() if output.exists() else ""
    calls = log.read_text().splitlines() if log.exists() else []
    return {
        "code": result.returncode,
        "outcome": written.removeprefix("outcome="),
        "output": result.stdout + result.stderr,
        "calls": calls,
        "writes": [call for call in calls if "transact-write-items" in call],
    }


# --- decision table ----------------------------------------------------------------------------------------------


def test_a_freeze_holds_the_deploy_and_records_it(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "::error::prod is frozen: incident 42" in result["output"]
    assert len(result["writes"]) == 1
    assert '"reason":{"S":"freeze"}' in result["writes"][0]
    assert "#catenaclearing/example#100#1#deploy-production#Example-Production" in result["writes"][0]


def test_freeze_wins_over_the_actors_own_quicksilver(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "prod is frozen: incident 42" in result["output"]


def test_someone_elses_quicksilver_holds_the_deploy_with_eastern_time(tmp_path, fake_aws):
    expires = 4102488000  # 2100-01-01 12:00 UTC = 07:00 EST; far off, since the gate compares it with the real clock
    qs = item(holder_slack_user="UOTHER", holder_name="Dana", expires_at=str(expires))
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=qs, FAKE_LINK=LINK_ME)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "::error::prod is held by Dana until 2100-01-01 07:00 EST" in result["output"]
    assert len(result["writes"]) == 1
    assert '"reason":{"S":"quicksilver"}' in result["writes"][0]


def test_an_unlinked_actor_counts_as_someone_else(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "prod is held by Me until" in result["output"]


def test_the_actor_is_looked_up_lowercased(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME)
    assert any('"sk":{"S":"me-login"}' in call for call in result["calls"])


def test_the_quicksilver_holder_is_allowed(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME)
    assert (result["code"], result["outcome"]) == (0, "allowed")
    assert result["writes"] == []


def test_someone_else_re_running_the_holders_deploy_is_held_and_recorded(tmp_path, fake_aws):
    """github.actor stays the holder on a re-run, so the person who re-ran it is checked too."""
    result = run_gate(
        tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME,
        FAKE_LINK_OTHER=item(slack_user="UOTHER"), GITHUB_TRIGGERING_ACTOR="Other-Login",
    )  # fmt: skip
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "prod is held by Me until" in result["output"]
    assert len(result["writes"]) == 1
    assert '"actor":{"S":"Me-Login"}' in result["writes"][0]


def test_the_holder_re_running_someone_elses_deploy_is_held(tmp_path, fake_aws):
    result = run_gate(
        tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME, FAKE_LINK_OTHER=item(slack_user="UOTHER"),
        GITHUB_ACTOR="Other-Login", GITHUB_TRIGGERING_ACTOR="Me-Login",
    )  # fmt: skip
    assert (result["code"], result["outcome"]) == (1, "held")


@pytest.mark.parametrize("triggering_actor", ["Me-Login", "me-LOGIN", ""], ids=["same", "other-case", "blank"])
def test_the_holder_re_running_their_own_deploy_is_allowed(tmp_path, fake_aws, triggering_actor):
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME, GITHUB_TRIGGERING_ACTOR=triggering_actor)
    assert (result["code"], result["outcome"]) == (0, "allowed")
    assert len([call for call in result["calls"] if "USER#github" in call]) == 1


def test_a_second_login_of_the_holder_may_re_run_the_deploy(tmp_path, fake_aws):
    result = run_gate(
        tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME, FAKE_LINK_OTHER=LINK_ME,
        GITHUB_TRIGGERING_ACTOR="Other-Login",
    )  # fmt: skip
    assert (result["code"], result["outcome"]) == (0, "allowed")


def test_an_expired_quicksilver_is_ignored(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=EXPIRED_QS)
    assert (result["code"], result["outcome"]) == (0, "allowed")
    assert not any("USER#github" in call for call in result["calls"])


def test_no_freeze_and_no_quicksilver_is_allowed(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws)
    assert (result["code"], result["outcome"]) == (0, "allowed")


def test_reads_are_consistent_and_bounded(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE)
    reads = [call for call in result["calls"] if "get-item" in call]
    assert reads
    for call in result["calls"]:
        assert "--cli-connect-timeout" in call
        assert "--cli-read-timeout" in call
    assert all("--consistent-read" in call and f"--table-name {TABLE}" in call for call in reads)


def test_a_held_write_failure_still_fails_as_held_with_a_warning(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, FAKE_WRITE_FAIL="1")
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "::warning::Could not record the held run" in result["output"]
    assert "prod is frozen: incident 42" in result["output"]


# --- fail closed -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [
        {"FAKE_DDB_FAIL": "An error occurred (ResourceNotFoundException)"},
        {"FAKE_DDB_FAIL": "Read timeout on endpoint URL"},
        {"FAKE_FREEZE": "not json at all"},
        {"FAKE_FREEZE": '{"Item": "oops"}'},
        {"FAKE_QUICKSILVER": item(holder_name="No holder", expires_at=str(NOW + 60))},
        {"FAKE_QUICKSILVER": item(holder_slack_user="U1", expires_at="soon")},
    ],
    ids=["cli-error-missing-table", "timeout", "malformed-output", "malformed-item", "no-holder", "bad-expiry"],
)
def test_unreadable_state_fails_closed_and_names_the_break_glass(tmp_path, fake_aws, state):
    result = run_gate(tmp_path, fake_aws, **state)
    assert (result["code"], result["outcome"]) == (1, "error")
    assert TABLE in result["output"]
    assert "/platform/prod-gate/break-glass" in result["output"]
    assert result["writes"] == []


@pytest.mark.parametrize("break_glass", ["on", "off"])
def test_a_freeze_holds_and_is_recorded_even_if_the_quicksilver_read_would_fail(tmp_path, fake_aws, break_glass):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, FAKE_FAIL_KEY="QUICKSILVER", FAKE_BREAK_GLASS=break_glass)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert len(result["writes"]) == 1


@pytest.mark.parametrize("break_glass", ["on", "off"])
def test_a_failed_link_lookup_stays_held_even_with_break_glass(tmp_path, fake_aws, break_glass):
    """The quicksilver was read, so it is enforced: an actor that cannot be identified is not the holder."""
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_FAIL_KEY="USER#github", FAKE_BREAK_GLASS=break_glass)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "Could not check whether 'me-login' holds quicksilver" in result["output"]
    assert len(result["writes"]) == 1


@pytest.mark.parametrize("break_glass", ["on", "off"])
def test_a_failed_link_lookup_of_the_triggering_actor_stays_held(tmp_path, fake_aws, break_glass):
    result = run_gate(
        tmp_path, fake_aws, FAKE_QUICKSILVER=OWN_QS, FAKE_LINK=LINK_ME, FAKE_FAIL_KEY="other-login",
        FAKE_BREAK_GLASS=break_glass, GITHUB_TRIGGERING_ACTOR="Other-Login",
    )  # fmt: skip
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "Could not check whether 'other-login' holds quicksilver" in result["output"]
    assert len(result["writes"]) == 1


@pytest.mark.parametrize("tmpdir", ["exists", "missing"])
def test_a_cli_warning_on_a_successful_read_is_ignored(tmp_path, fake_aws, tmpdir):
    """Also without a usable temp dir, where stderr is discarded. The temp file never outlives the gate."""
    temp = tmp_path / "temp"
    if tmpdir == "exists":
        temp.mkdir()
    mktemp = fake_aws / "mktemp"  # macOS mktemp falls back to another directory, so make it honour TMPDIR
    mktemp.write_text('#!/bin/bash\nf="$TMPDIR/err.$$"\n: > "$f" && echo "$f"\n')
    mktemp.chmod(0o755)
    state = {"FAKE_WARNING": "UserWarning: old Python", "TMPDIR": str(temp), "FAKE_QUICKSILVER": OWN_QS}
    result = run_gate(tmp_path, fake_aws, FAKE_LINK=LINK_ME, **state)
    assert (result["code"], result["outcome"]) == (0, "allowed")
    failed = run_gate(tmp_path, fake_aws, FAKE_DDB_FAIL="boom", **state)
    assert (failed["code"], failed["outcome"]) == (1, "error")
    assert ("boom" in failed["output"]) == (tmpdir == "exists")
    assert not temp.exists() or list(temp.iterdir()) == []


def test_an_expiry_beyond_bash_integers_still_holds(tmp_path, fake_aws):
    qs = item(holder_slack_user="UOTHER", holder_name="Dana", expires_at="99999999999999999999999")
    result = run_gate(tmp_path, fake_aws, FAKE_QUICKSILVER=qs, FAKE_LINK=LINK_ME)
    assert (result["code"], result["outcome"]) == (1, "held")
    assert "prod is held by Dana until" in result["output"]


def test_a_fractional_expiry_keeps_its_fraction():
    comparison = next(line for line in GATE_SCRIPT.read_text().splitlines() if "tonumber) > now" in line)
    program = re.search(r"'(.*)'", comparison)[1].replace("now", "1000.5")
    for expires, active in (("1000.9", "true"), ("1000.2", "false")):
        result = subprocess.run(["jq", "-n", "--arg", "expires", expires, program], capture_output=True, text=True, check=True)  # noqa: S603, S607
        assert result.stdout.strip() == active


def test_the_held_entry_is_keyed_by_real_milliseconds(tmp_path, fake_aws):
    before = int(time.time() * 1000)
    stamps = []
    for _ in range(3):
        write = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE)["writes"][0]
        stamps.append(int(re.search(r'"(\d{13})#catenaclearing/example#', write)[1]))
        assert f'"held_at":{{"N":"{stamps[-1] // 1000}"}}' in write
    assert before <= stamps[0] <= stamps[1] <= stamps[2] <= int(time.time() * 1000) + 1
    assert any(stamp % 1000 for stamp in stamps)


def test_break_glass_on_continues_with_a_loud_warning(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_DDB_FAIL="boom", FAKE_BREAK_GLASS="on")
    assert (result["code"], result["outcome"]) == (0, "allowed")
    assert "::warning::PROD GATE BREAK-GLASS IS ON" in result["output"]


@pytest.mark.parametrize("value", ["off", "ON", "on ", "on\n", "true", ""])
def test_any_other_break_glass_value_stays_closed(tmp_path, fake_aws, value):
    result = run_gate(tmp_path, fake_aws, FAKE_DDB_FAIL="boom", FAKE_BREAK_GLASS=value)
    assert (result["code"], result["outcome"]) == (1, "error")


def test_a_missing_break_glass_parameter_stays_closed(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_DDB_FAIL="boom")
    assert (result["code"], result["outcome"]) == (1, "error")


def test_the_break_glass_is_read_only_after_a_read_fails(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, FAKE_BREAK_GLASS="on")
    assert result["outcome"] == "held"
    assert not any("ssm" in call for call in result["calls"])


def test_break_glass_does_not_override_a_freeze_that_was_read(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, FAKE_BREAK_GLASS="on")
    assert result["code"] == 1


# --- only in production ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("account", [DEV, MANAGEMENT, "000000000000"], ids=["development", "management", "unknown"])
def test_other_accounts_are_skipped_without_table_calls(tmp_path, fake_aws, account):
    result = run_gate(tmp_path, fake_aws, FAKE_ACCOUNT=account, FAKE_FREEZE=FREEZE)
    assert (result["code"], result["outcome"]) == (0, "skipped")
    assert all("sts get-caller-identity" in call for call in result["calls"])


@pytest.mark.parametrize("prod_account", [PROD, ""], ids=["prod-account", "blank-prod-account"])
@pytest.mark.parametrize(
    ("lookup", "error"),
    [({"FAKE_STS_FAIL": "1"}, "sts boom"), ({"FAKE_ACCOUNT": ""}, "returned no account")],
    ids=["failed", "empty"],
)
def test_an_unknown_account_fails_closed_without_table_calls(tmp_path, fake_aws, lookup, error, prod_account):
    """It could be production, so only a different account that was actually read is skipped."""
    result = run_gate(tmp_path, fake_aws, FAKE_FREEZE=FREEZE, PROD_ACCOUNT_ID=prod_account, **lookup)
    assert (result["code"], result["outcome"]) == (1, "error")
    assert "could not read the AWS account" in result["output"]
    assert error in result["output"]
    assert TABLE not in result["output"]
    assert not any("dynamodb" in call for call in result["calls"])


@pytest.mark.parametrize(("break_glass", "expected"), [("on", (0, "allowed")), ("off", (1, "error"))])
def test_break_glass_applies_to_a_failed_account_lookup(tmp_path, fake_aws, break_glass, expected):
    result = run_gate(tmp_path, fake_aws, FAKE_STS_FAIL="1", FAKE_BREAK_GLASS=break_glass)
    assert (result["code"], result["outcome"]) == expected
    assert ("PROD GATE BREAK-GLASS IS ON: could not read the AWS account" in result["output"]) == (break_glass == "on")


def test_a_blank_prod_account_is_skipped_once_the_account_was_read(tmp_path, fake_aws):
    result = run_gate(tmp_path, fake_aws, PROD_ACCOUNT_ID="", FAKE_FREEZE=FREEZE)
    assert (result["code"], result["outcome"]) == (0, "skipped")


# --- wiring ------------------------------------------------------------------------------------------------------

GATE_STEP = step("prod-gate")


GATE_CREDENTIALS = step("prod-gate-credentials")
INSTALLS = (
    "Set up pnpm",
    "Set up Node.js with pnpm",
    "Install Node dependencies",
    "Set Up Environment and load Cached Dependencies",
    "Setup Node.js",
)


def test_the_gate_runs_after_its_credentials_and_before_the_guard_and_the_deploy():
    order = [
        position("prod-gate-credentials"),
        position("prod-gate"),
        position("Configure AWS credentials"),
        position("Guard against overwriting another service's stack"),
        position("CDK Deploy"),
    ]
    assert order == sorted(order)


def test_the_gate_runs_before_anything_is_installed():
    """A failed install must not keep a held run from being recorded for the re-run."""
    for name in INSTALLS:
        assert position("prod-gate") < position(name)


def test_the_installs_never_see_aws_credentials():
    """The only credentials before them are step outputs that the gate alone reads."""
    for name in INSTALLS:
        assert position(name) < position("Configure AWS credentials")
    before = [item for item in STEPS[: position("Configure AWS credentials")] if "configure-aws-credentials" in item.get("uses", "")]
    assert before == [GATE_CREDENTIALS]
    assert GATE_CREDENTIALS["with"]["output-credentials"] is True
    assert GATE_CREDENTIALS["with"]["output-env-credentials"] is False
    readers = [item.get("id") for item in STEPS if "steps.prod-gate-credentials" in json.dumps(item)]
    assert readers == ["prod-gate"]
    for name in ("access-key-id", "secret-access-key", "session-token"):
        variable = f"AWS_{name.replace('-', '_').upper()}"
        assert GATE_STEP["env"][variable] == f"${{{{ steps.prod-gate-credentials.outputs.aws-{name} }}}}"


def test_the_gate_credentials_are_the_deploy_role_through_oidc_only():
    """With credentials left by an earlier step and no OIDC token, the action would assume the role with those."""
    assert GATE_CREDENTIALS["env"] == {"AWS_ACCESS_KEY_ID": "", "AWS_SECRET_ACCESS_KEY": "", "AWS_SESSION_TOKEN": ""}
    assert GATE_CREDENTIALS["with"]["role-chaining"] is False
    assert GATE_CREDENTIALS["with"]["translate-env-variables"] is False
    assert "web-identity-token-file" not in GATE_CREDENTIALS["with"]
    assert "aws-access-key-id" not in GATE_CREDENTIALS["with"]
    assert "continue-on-error" not in GATE_CREDENTIALS
    deploy = step("Configure AWS credentials")
    assert GATE_CREDENTIALS["uses"] == deploy["uses"]
    assert deploy["with"].items() <= GATE_CREDENTIALS["with"].items()


@pytest.mark.parametrize(("token", "code"), [("a-token", 0), ("", 1), (None, 1)])
def test_a_deploy_without_a_github_oidc_token_stops_before_any_aws_login(token, code):
    """Even with other AWS logins available in the job."""
    require = step("Require GitHub OIDC")
    assert "if" not in require
    assert "continue-on-error" not in require
    first_login = next(index for index, item in enumerate(STEPS) if "configure-aws-credentials" in item.get("uses", ""))
    assert position("Require GitHub OIDC") < first_login
    env = {"PATH": os.environ["PATH"], "AWS_PROFILE": "other", "WEB_IDENTITY_TOKEN_FILE": "token-file"}
    if token is not None:
        env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = token
    result = subprocess.run(["/bin/bash", "-e", "-c", require["run"]], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    assert result.returncode == code
    assert ("id-token: write" in result.stdout) is (code == 1)
    assert "a-token" not in result.stdout + result.stderr


def test_the_gate_credentials_allow_only_what_the_gate_calls():
    policy = json.loads(GATE_CREDENTIALS["with"]["inline-session-policy"])
    assert policy["Statement"] == [
        {
            "Effect": "Allow",
            "Action": ["dynamodb:GetItem", "dynamodb:PutItem"],
            "Resource": "arn:aws:dynamodb:*:*:table/${{ inputs.prod_gate_table_name }}",
        },
        {
            "Effect": "Allow",
            "Action": "ssm:GetParameter",
            "Resource": "arn:aws:ssm:*:*:parameter/platform/prod-gate/break-glass",
        },
    ]


def test_the_gate_can_fail_the_job():
    assert "continue-on-error" not in GATE_STEP
    assert "if" not in GATE_STEP
    assert "prod-gate.sh" in GATE_STEP["run"]


def test_nothing_is_interpolated_into_run():
    assert "${{" not in GATE_STEP["run"]
    assert GATE_STEP["env"]["PROD_ACCOUNT_ID"] == "${{ inputs.prod_account_id }}"
    assert GATE_STEP["env"]["PROD_GATE_TABLE_NAME"] == "${{ inputs.prod_gate_table_name }}"
    assert GATE_STEP["env"]["GITHUB_ACTOR"] == "${{ github.actor }}"
    assert GATE_STEP["env"]["GITHUB_TRIGGERING_ACTOR"] == "${{ github.triggering_actor }}"


def test_the_prod_account_default_is_production():
    default = ACTION["inputs"]["prod_account_id"]["default"]
    assert default == PROD
    assert default not in {DEV, MANAGEMENT}
    assert ACTION["inputs"]["prod_account_id"]["required"] is False
    assert list(ACTION["inputs"]).index("prod_account_id") == list(ACTION["inputs"]).index("dev_lock_account_id") + 1


def test_the_table_name_defaults_to_the_agreed_table():
    assert ACTION["inputs"]["prod_gate_table_name"]["default"] == TABLE


def test_no_composite_outputs_block():
    assert "outputs" not in ACTION


def test_the_script_writes_the_output_before_it_exits():
    text = GATE_SCRIPT.read_text()
    assert text.startswith("#!/bin/bash")
    assert not re.search(r"^\s*exit [01]\s*$", text, re.MULTILINE)  # every exit goes through finish()
    assert "${{" not in text
    assert len(STEPS) == len({item.get("id", item.get("name")) for item in STEPS})


# --- the real aws CLI against DynamoDB Local ---------------------------------------------------------------------

ENDPOINT = os.environ.get("PROD_GATE_DYNAMODB_ENDPOINT")


def test_ci_has_dynamodb_local():
    if os.environ.get("CI") and not ENDPOINT:
        pytest.fail("PROD_GATE_DYNAMODB_ENDPOINT is not set in CI: the held-entry test would silently not run")


@pytest.mark.skipif(not ENDPOINT, reason="PROD_GATE_DYNAMODB_ENDPOINT is not set (DynamoDB Local)")
def test_the_held_entry_is_written_once_per_run_attempt_job_and_stack(tmp_path):
    real_env = {
        **os.environ,
        "AWS_ENDPOINT_URL": ENDPOINT or "",
        "AWS_ACCESS_KEY_ID": "dummy",
        "AWS_SECRET_ACCESS_KEY": "dummy",
        "AWS_REGION": "eu-west-1",
        "AWS_DEFAULT_REGION": "eu-west-1",
        "AWS_PAGER": "",
    }
    table = f"prod-gate-test-{os.getpid()}-{time.time_ns()}"

    def aws(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["aws", *args], env=real_env, capture_output=True, text=True, check=True)  # noqa: S603, S607

    aws(
        "dynamodb", "create-table", "--table-name", table, "--billing-mode", "PAY_PER_REQUEST",
        "--attribute-definitions", "AttributeName=pk,AttributeType=S", "AttributeName=sk,AttributeType=S",
        "--key-schema", "AttributeName=pk,KeyType=HASH", "AttributeName=sk,KeyType=RANGE",
    )  # fmt: skip
    aws(
        "dynamodb", "put-item", "--table-name", table,
        "--item", json.dumps({"pk": {"S": "FREEZE"}, "sk": {"S": "CURRENT"}, "reason": {"S": "holiday"}}),
    )  # fmt: skip
    try:
        gate_env = {
            **real_env,
            "GITHUB_OUTPUT": str(tmp_path / "out"),
            "PROD_ACCOUNT_ID": "123456789012",
            "PROD_GATE_TABLE_NAME": table,
            "STACK_NAME": "Example-Production",
            "GITHUB_ACTOR": "someone",
            "GITHUB_REPOSITORY": "catenaclearing/example",
            "GITHUB_RUN_ID": "100",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_JOB": "deploy-production",
            "GITHUB_SHA": "abc123",
            "GITHUB_REF": "refs/heads/main",
        }
        # The real sts call has no DynamoDB Local; a tiny aws shim answers it and passes everything else through.
        shim = tmp_path / "shim"
        shim.mkdir()
        real_aws = shutil.which("aws")
        (shim / "aws").write_text(
            f'#!/bin/bash\ncase "$*" in *"sts get-caller-identity"*) echo 123456789012; exit 0;; esac\nexec {real_aws} "$@"\n'
        )
        (shim / "aws").chmod(0o755)
        gate_env["PATH"] = f"{shim}{os.pathsep}{gate_env['PATH']}"

        def held(attempt: str) -> subprocess.CompletedProcess:
            return subprocess.run(  # noqa: S603
                ["/bin/bash", str(GATE_SCRIPT)],
                env={**gate_env, "GITHUB_RUN_ATTEMPT": attempt},
                capture_output=True,
                text=True,
                check=False,
            )

        def entries() -> list[dict]:
            out = aws(
                "dynamodb", "query", "--table-name", table, "--consistent-read",
                "--key-condition-expression", "pk = :pk",
                "--expression-attribute-values", '{":pk": {"S": "HELD#prod"}}',
            )  # fmt: skip
            return json.loads(out.stdout)["Items"]

        first = held("1")
        assert first.returncode == 1
        assert "prod is frozen: holiday" in first.stdout + first.stderr
        assert len(entries()) == 1
        entry = entries()[0]
        assert re.fullmatch(r"\d{13}#catenaclearing/example#100#1#deploy-production#Example-Production", entry["sk"]["S"])
        assert entry["reason"]["S"] == "freeze"
        assert entry["actor"]["S"] == "someone"

        assert held("1").returncode == 1  # a repeat of the same run, attempt, job and stack
        assert len(entries()) == 1
        assert held("2").returncode == 1  # a new attempt gets its own entry
        assert len(entries()) == 2
    finally:
        aws("dynamodb", "delete-table", "--table-name", table)
