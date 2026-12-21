"""How composite/deploy-cdk checks the migration order before a pull request's dev deploy.

Migrations are run by hand, so the check cannot look at the database: it reads the pull request. When the diff adds an
Alembic revision file, the description must say which kind of migration it is and, for an additive one, that it was
already run on dev. Every repo that deploys with `deploy-cdk@v0` runs these steps, so what matters most is that the
default only reports, that only a deliberate block (mode "enforce") stops a deploy, and that nothing the check cannot
find out ever does.
"""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parent.parent
ACTION_DIR = ROOT / "composite" / "deploy-cdk"
SCRIPT = ACTION_DIR / "migration_order_check.py"
ACTION = yaml.safe_load((ACTION_DIR / "action.yaml").read_text())
STEPS = ACTION["runs"]["steps"]
STANDALONE = yaml.safe_load((ROOT / "composite" / "migration-check" / "action.yaml").read_text())

_spec = importlib.util.spec_from_file_location("migration_order_check", SCRIPT)
check = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = check
_spec.loader.exec_module(check)

REPO = "catenaclearing/example-service"
NEW = "0a1b2c3d4e5f"
PREVIOUS = "f5e4d3c2b1a0"
REVISION_PATH = f"database/migrations/versions/202601151200_add_order_dates_{NEW}.py"

ADDITIVE_REVISION = f'''"""Add effective and expiration dates to orders"""

import sqlalchemy as sa
from alembic import op


revision: str = "{NEW}"
down_revision: str | None = "{PREVIOUS}"


def upgrade() -> None:
    op.add_column("orders", sa.Column("effective_date", sa.DateTime(timezone=True), nullable=True))
    op.add_column("orders", sa.Column("expiration_date", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "expiration_date")
    op.drop_column("orders", "effective_date")
'''

DESTRUCTIVE_REVISION = f"""
revision = "{NEW}"
down_revision = "{PREVIOUS}"


def upgrade():
    # op.add_column is not what this does
    op.drop_column("orders", "legacy_scope")


def downgrade():
    op.add_column("orders", sa.Column("legacy_scope", sa.String(), nullable=True))
"""

# A description that says nothing about the migration. GitHub sends CRLF line endings.
NO_SECTION = "## What\r\nAdds two dates.\r\n\r\n## How\r\n- **Migration `0a1b2c3d4e5f`** adds both columns.\r\n"


def description(kind: str = "additive", dev: str = "x", prod: str = " ", dev_id: str = NEW, prod_id: str = "<id>") -> str:
    return (
        "## What\nAdds two dates.\n\n"
        "## Migration\n"
        f"Type: {kind}\n"
        f"- [{dev}] dev: upgrade run 2026-01-15 17:05 UTC, alembic-current = {dev_id}\n"
        f"- [{prod}] prod: upgrade run <time>, alembic-current = {prod_id}\n\n"
        "## Tests\n- [x] dev: this ticked line is in another section\n"
    )


def step(name_or_id: str) -> dict:
    return next(item for item in STEPS if name_or_id in {item.get("id"), item.get("name")})


@pytest.fixture(name="fake_gh")
def fake_gh_fixture(tmp_path: Path) -> Path:
    """A stand-in `gh` CLI on PATH: answers the two API calls from files, or fails when FAKE_GH_FAIL is set."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'echo "$GH_TOKEN|$*" >> "$FAKE_GH_LOG"\n'
        '[ -n "$FAKE_GH_FAIL" ] && { echo "HTTP 502: Bad Gateway" >&2; exit 1; }\n'
        'case "$*" in\n'
        '  *"/files "*) cat "$FAKE_GH_FILES" ;;\n'
        '  *) cat "$FAKE_GH_BODY" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    return bin_dir


def run_check(
    tmp_path: Path,
    fake_gh: Path,
    *,
    body: str = "",
    files: tuple[tuple[str, str], ...] = (("added", REVISION_PATH),),
    source: str | None = ADDITIVE_REVISION,
    event: dict | None = None,
    **overrides: str | None,
) -> tuple[int, dict[str, str], str, list[str]]:
    """Run the script as the step does; returns (exit code, outputs written, what it printed, the gh calls made)."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    if source is not None:
        for status, path in files:
            if status != "removed":
                (workspace / path).parent.mkdir(parents=True, exist_ok=True)
                (workspace / path).write_text(source)
    (tmp_path / "files").write_text("".join(f"{status}\t{path}\n" for status, path in files))
    (tmp_path / "body").write_text(body)
    (tmp_path / "event.json").write_text(json.dumps({"pull_request": {"number": 42}} if event is None else event))
    output, log = tmp_path / "github_output", tmp_path / "gh.log"
    env = {
        "PATH": f"{fake_gh}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_WORKSPACE": str(workspace),
        "GH_TOKEN": "machine-user-pat",
        "MIGRATION_CHECK_MODE": "report",
        "MIGRATION_CHECK_STAGE": "dev",
        "MIGRATION_CHECK_PATHS": ACTION["inputs"]["migration_paths"]["default"],
        "FAKE_GH_FILES": str(tmp_path / "files"),
        "FAKE_GH_BODY": str(tmp_path / "body"),
        "FAKE_GH_LOG": str(log),
    }
    env.update({key: value for key, value in overrides.items() if value is not None})
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
    result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False)  # noqa: S603
    written = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
    return result.returncode, written, result.stdout + result.stderr, log.read_text().splitlines() if log.exists() else []


# --- the case this is for: an additive migration, labelled for dev before it was run --------------------------------


def test_report_mode_warns_and_lets_the_deploy_go_ahead(tmp_path, fake_gh):
    code, written, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION)
    assert code == 0
    assert written == {"result": "missing", "blocked": "false"}
    assert "::warning title=Migration order::" in log
    assert '"## Migration" section' in log
    assert "::error" not in log


def test_enforce_mode_blocks_the_same_deploy(tmp_path, fake_gh):
    code, written, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, MIGRATION_CHECK_MODE="enforce")
    assert code == 0, "the script never fails; the step after it stops the deploy"
    assert written == {"result": "missing", "blocked": "true"}
    assert "::error title=Migration order::" in log
    assert "Not deploying." in log


def test_the_message_says_what_to_do_and_links_the_guide(tmp_path, fake_gh):
    _, _, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, MIGRATION_CHECK_MODE="enforce")
    summary = (tmp_path / "summary.md").read_text()
    for text in (log, summary):
        assert "https://app.notion.com/p/3f164cb8bf2f81c09c6af82b52dca588" in text
        assert "- [ ] dev: upgrade run <time>, alembic-current = <id>" in text
        assert "make alembic-upgrade AWS_PROFILE=developer-dev" in text
        assert "re-run this job" in text


def test_once_the_dev_line_is_ticked_with_this_revision_the_deploy_goes_ahead(tmp_path, fake_gh):
    code, written, log, _ = run_check(tmp_path, fake_gh, body=description(), MIGRATION_CHECK_MODE="enforce")
    assert (code, written) == (0, {"result": "ok", "blocked": "false"})
    assert "migration check: ok" in log
    assert "::warning" not in log
    assert "::error" not in log


def test_the_description_is_read_from_github_on_every_run_not_from_the_event(tmp_path, fake_gh):
    """A re-run replays the original event, whose description is the one from before the box was ticked."""
    stale = {"pull_request": {"number": 42, "body": NO_SECTION}}
    _, written, _, calls = run_check(tmp_path, fake_gh, body=description(), event=stale, MIGRATION_CHECK_MODE="enforce")
    assert written["result"] == "ok"
    assert any(f"repos/{REPO}/pulls/42 " in call for call in calls)
    assert all(call.startswith("machine-user-pat|") for call in calls)


# --- which pull requests are checked at all --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        (("modified", "database/database/models/order.py"),),
        (("added", "functions/api/versions/v2.py"),),  # a "versions" directory that is not under database/
        (("added", "database/migrations/versions/__init__.py"),),
        (("added", "database/migrations/versions/README.md"),),
        (("modified", REVISION_PATH),),  # an edit to an existing revision is not a new migration to run
        (("removed", REVISION_PATH),),
        (),
    ],
    ids=["model-only", "other-versions-dir", "init", "not-python", "edited-revision", "deleted-revision", "no-files"],
)
def test_pull_requests_that_add_no_revision_file_are_not_asked_for_anything(tmp_path, fake_gh, files):
    code, written, _, calls = run_check(tmp_path, fake_gh, body=NO_SECTION, files=files, MIGRATION_CHECK_MODE="enforce")
    assert (code, written) == (0, {"result": "not-needed", "blocked": "false"})
    assert len(calls) == 1, "the description is not even fetched"


@pytest.mark.parametrize(
    "path",
    [
        REVISION_PATH,
        "database/versions/abc.py",
        "database/alembic/versions/202601010000_x_0123456789ab.py",
        "services/usage/database/migrations/versions/202601010000_x_0123456789ab.py",
    ],
)
def test_revision_files_are_found_wherever_the_database_folder_keeps_them(tmp_path, fake_gh, path):
    _, written, _, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, files=(("added", path),))
    assert written["result"] == "missing"


def test_a_run_that_is_not_for_a_pull_request_is_skipped(tmp_path, fake_gh):
    """A push to main is already merged: stopping its deploy would leave main undeployed."""
    code, written, log, calls = run_check(
        tmp_path,
        fake_gh,
        body=NO_SECTION,
        event={"ref": "refs/heads/main"},
        GITHUB_REF="refs/heads/main",
        MIGRATION_CHECK_MODE="enforce",
    )
    assert (code, written) == (0, {"result": "skipped", "blocked": "false"})
    assert "not a pull request run" in log
    assert calls == []


def test_off_does_nothing(tmp_path, fake_gh):
    code, written, _, calls = run_check(tmp_path, fake_gh, body=NO_SECTION, MIGRATION_CHECK_MODE="off")
    assert (code, written, calls) == (0, {"result": "skipped", "blocked": "false"}, [])


# --- additive: the line for this stage must be ticked and name the pull request's newest revision ------------------


def one(source: str = ADDITIVE_REVISION, path: str = REVISION_PATH) -> list:
    return [check.read_revision(path, source)]


def test_an_unticked_dev_line_is_not_enough():
    verdict = check.evaluate(description(dev=" "), one(), "dev")
    assert verdict.result == "missing"
    assert "the dev line is not ticked" in verdict.problems[0]


def test_a_ticked_line_still_holding_the_placeholder_is_not_enough():
    verdict = check.evaluate(description(dev_id="<id>"), one(), "dev")
    assert verdict.result == "missing"
    assert "alembic-current = <id>" in verdict.problems[0]


def test_a_ticked_line_naming_another_revision_is_not_enough():
    """`make alembic-upgrade` applies one revision at a time: dev can be upgraded and still not be on this revision."""
    verdict = check.evaluate(description(dev_id=PREVIOUS), one(), "dev")
    assert verdict.result == "missing"
    assert PREVIOUS in verdict.problems[0]
    assert NEW in verdict.problems[0]


def test_with_two_revisions_in_one_pull_request_dev_has_to_be_on_the_newer_one():
    older = check.read_revision("database/migrations/versions/1_a_aaaaaaaaaaaa.py", 'revision = "aaaaaaaaaaaa"\ndown_revision = "0"\n')
    newer = check.read_revision(
        "database/migrations/versions/2_b_bbbbbbbbbbbb.py", 'revision = "bbbbbbbbbbbb"\ndown_revision = "aaaaaaaaaaaa"\n'
    )
    assert check.evaluate(description(dev_id="aaaaaaaaaaaa"), [older, newer], "dev").result == "missing"
    assert check.evaluate(description(dev_id="bbbbbbbbbbbb"), [older, newer], "dev").result == "ok"


def test_a_tick_in_another_section_does_not_count():
    body = (
        "## Tests\n- [x] dev: upgrade run now, alembic-current = "
        + NEW
        + "\n\n## Migration\nType: additive\n- [ ] dev: upgrade run <time>\n"
    )
    assert check.evaluate(body, one(), "dev").result == "missing"


def test_the_revision_id_comes_from_the_file_name_when_the_file_cannot_be_read(tmp_path, fake_gh):
    """No checkout before the deploy step: the check still works, without the look at upgrade()."""
    _, ticked, _, _ = run_check(tmp_path, fake_gh, body=description(), source=None, MIGRATION_CHECK_MODE="enforce")
    _, wrong, _, _ = run_check(tmp_path, fake_gh, body=description(dev_id=PREVIOUS), source=None, MIGRATION_CHECK_MODE="enforce")
    assert ticked["result"] == "ok"
    assert wrong["result"] == "missing"


@pytest.mark.parametrize(
    "section",
    [
        f"## Migration\nType: additive\n- [x] dev: upgrade run 2026-01-15 17:05 UTC, alembic-current = {NEW}\n",
        f"### Migration\n**Type:** Additive\n* [X] **dev**: upgrade run 17:05, alembic-current = `{NEW}`\n",
        f"## Migrations\n- Type: additive (expand)\n- [x] Dev: upgrade run 17:05, alembic current: {NEW.upper()}\n",
        f"## Migration\r\nKind: additive\r\n- [x] dev: upgrade run 17:05, alembic-current = {NEW} (head)\r\n",
        f"## Migration\nType: additive <!-- or: destructive -->\n- [x] dev: upgrade run 17:05, alembic-current={NEW}\n### Notes\nx\n",
    ],
    ids=["as-documented", "bold-and-backticks", "plural-and-capitals", "crlf-and-kind", "template-comment-left-in"],
)
def test_small_differences_in_how_the_section_is_written_are_accepted(section):
    assert check.evaluate(section, one(), "dev").result == "ok"


@pytest.mark.parametrize("kind", ["", "additive | destructive", "<additive or destructive>", "expand"])
def test_the_section_has_to_say_which_kind_it_is(kind):
    verdict = check.evaluate(description(kind=kind), one(), "dev")
    assert verdict.result == "missing"
    assert "Type: additive" in verdict.problems[0]


# --- destructive: the deploy correctly comes first, so nothing is required before it --------------------------------


def test_a_destructive_migration_is_deployed_before_it_is_run(tmp_path, fake_gh):
    body = description(kind="destructive", dev=" ", dev_id="<id>")
    code, written, log, _ = run_check(tmp_path, fake_gh, body=body, source=DESTRUCTIVE_REVISION, MIGRATION_CHECK_MODE="enforce")
    assert (code, written) == (0, {"result": "ok", "blocked": "false"})
    assert "::notice title=Migration order::Declared destructive" in log
    assert "once the deploy has finished" in log


def test_a_destructive_migration_already_run_on_dev_is_fine_too():
    """The second push to a labelled pull request deploys again, after the migration was run following the first."""
    assert check.evaluate(description(kind="destructive"), one(DESTRUCTIVE_REVISION), "dev").result == "ok"


def test_declaring_additive_when_upgrade_drops_something_is_pointed_out_but_does_not_block():
    """The look at upgrade() is a hint: only the description decides, so a wrong guess can never stop a deploy."""
    verdict = check.evaluate(description(), one(DESTRUCTIVE_REVISION), "dev")
    assert verdict.result == "ok"
    assert "drops a column" in verdict.notes[0]
    assert "destructive" in verdict.notes[0]


def test_declaring_destructive_when_upgrade_only_adds_is_pointed_out():
    """Otherwise "destructive" would be the quiet way to skip running an additive migration first."""
    verdict = check.evaluate(description(kind="destructive", dev=" "), one(), "dev")
    assert verdict.result == "ok"
    assert any('declare it "additive"' in note for note in verdict.notes)


def test_only_upgrade_is_looked_at_not_downgrade_or_comments():
    assert check.read_revision(REVISION_PATH, ADDITIVE_REVISION).destructive_hints == []
    assert check.read_revision(REVISION_PATH, DESTRUCTIVE_REVISION).destructive_hints == ["drops a column"]


@pytest.mark.parametrize(
    ("statement", "hint"),
    [
        ('op.drop_table("old")', "drops a table"),
        ('op.execute("ALTER TABLE t DROP COLUMN c")', "drops a column"),
        ('op.alter_column("t", "c", existing_type=sa.String(length=5), nullable=False)', "sets NOT NULL on an existing column"),
        ('op.execute("ALTER TABLE t ALTER COLUMN c SET NOT NULL")', "sets NOT NULL on an existing column"),
        ('op.alter_column("t", "c", new_column_name="d")', "renames a column or table"),
        ('with op.batch_alter_table("t") as batch_op:\n        batch_op.drop_column("c")', "drops a column"),
    ],
)
def test_what_counts_as_a_destructive_hint(statement, hint):
    assert check.read_revision(REVISION_PATH, f"def upgrade():\n    {statement}\n").destructive_hints == [hint]


@pytest.mark.parametrize(
    "statement",
    [
        'op.add_column("t", sa.Column("c", sa.String(), nullable=False, server_default=""))',
        'op.create_index("ix", "t", ["c"])',
        'op.execute("CREATE OR REPLACE FUNCTION app.sync_orders() RETURNS void")',
        'op.drop_index("ix")',
    ],
)
def test_what_does_not(statement):
    assert check.read_revision(REVISION_PATH, f"def upgrade():\n    {statement}\n").destructive_hints == []


# --- the prod stage, for a status check before the merge (composite/migration-check) --------------------------------


def test_before_the_merge_an_additive_migration_needs_the_prod_line(tmp_path, fake_gh):
    _, dev_only, log, _ = run_check(
        tmp_path, fake_gh, body=description(), MIGRATION_CHECK_STAGE="prod", MIGRATION_CHECK_MODE="enforce"
    )
    _, both, _, _ = run_check(
        tmp_path, fake_gh, body=description(prod="x", prod_id=NEW), MIGRATION_CHECK_STAGE="prod", MIGRATION_CHECK_MODE="enforce"
    )
    assert dev_only == {"result": "missing", "blocked": "true"}
    assert "the prod line is not ticked" in log
    assert "developer-prod" in log
    assert both == {"result": "ok", "blocked": "false"}


def test_before_the_merge_a_destructive_migration_needs_nothing():
    assert check.evaluate(description(kind="destructive", dev=" "), one(DESTRUCTIVE_REVISION), "prod").result == "ok"


# --- nothing the check cannot find out ever stops a deploy ------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"FAKE_GH_FAIL": "1"},
        {"GH_TOKEN": None},
        {"GITHUB_REPOSITORY": None},
        {"MIGRATION_CHECK_PATHS": "(unclosed"},
        {"MIGRATION_CHECK_STAGE": "staging"},
        {"PATH": "/nonexistent"},
    ],
    ids=["github-not-answering", "no-token", "no-repository", "bad-pattern", "bad-stage", "no-gh-cli"],
)
def test_when_the_check_cannot_run_it_warns_and_the_deploy_goes_ahead(tmp_path, fake_gh, overrides):
    code, written, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, MIGRATION_CHECK_MODE="enforce", **overrides)
    assert code == 0
    assert written == {"result": "unknown", "blocked": "false"}
    assert "::warning title=Migration order::" in log
    assert "Carrying on." in log


def test_an_unknown_mode_only_reports(tmp_path, fake_gh):
    code, written, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, MIGRATION_CHECK_MODE="enforced")
    assert (code, written) == (0, {"result": "missing", "blocked": "false"})
    assert "using report" in log


def test_an_unwritable_output_file_does_not_fail_the_step(tmp_path, fake_gh):
    code, _, log, _ = run_check(tmp_path, fake_gh, body=NO_SECTION, GITHUB_OUTPUT=str(tmp_path / "missing-dir" / "output"))
    assert code == 0
    assert "Could not write" in log


def test_text_from_the_pull_request_cannot_issue_workflow_commands():
    """File names come from the pull request; GitHub would read "::" at the start of a log line as a command."""
    path = "database/versions/x\n::error::pwned.py"
    assert check.clean(path) == "database/versions/x : :error: :pwned.py"
    assert check.clean("50%\r\n") == "50%25  "


def test_a_revision_path_that_leaves_the_workspace_is_not_read(tmp_path):
    (tmp_path / "workspace").mkdir()
    (tmp_path / "secret.py").write_text('revision = "0123456789ab"\n')
    assert check.read_in_workspace({"GITHUB_WORKSPACE": str(tmp_path / "workspace")}, "../secret.py") is None


# --- how action.yaml wires it in --------------------------------------------------------------------------------------


def test_the_default_only_reports():
    assert ACTION["inputs"]["migration_check"]["default"] == "report"
    assert ACTION["inputs"]["migration_check"]["required"] is False
    assert STANDALONE["inputs"]["mode"]["default"] == "report"


def test_the_default_pattern_is_the_one_the_script_falls_back_to():
    assert ACTION["inputs"]["migration_paths"]["default"] == check.DEFAULT_PATHS
    assert STANDALONE["inputs"]["migration_paths"]["default"] == check.DEFAULT_PATHS


def test_only_pull_request_deploys_are_checked_so_main_and_production_never_are():
    condition = step("migration-check")["if"]
    assert "github.event_name == 'pull_request'" in condition
    assert "inputs.migration_check != 'off'" in condition


def test_the_check_step_itself_can_never_fail_the_deploy():
    assert step("migration-check")["continue-on-error"] is True


def test_only_a_deliberate_block_stops_the_deploy():
    blocked = step("migration-check-blocked")
    assert blocked["if"] == "steps.migration-check.outputs.blocked == 'true'"
    assert "continue-on-error" not in blocked
    assert "exit 1" in blocked["run"]


def test_a_blocked_deploy_stops_before_anything_is_installed_built_or_given_credentials():
    names = [item.get("id") or item.get("name") for item in STEPS]
    blocked = names.index("migration-check-blocked")
    assert names.index("migration-check") + 1 == blocked
    for later in ("Set Up Environment and load Cached Dependencies", "Configure AWS credentials", "dev-lock", "CDK Deploy"):
        assert blocked < names.index(later)


def test_the_check_reads_the_pull_request_with_the_machine_user_token():
    """Callers give their workflow token `contents: read` only, which cannot read a pull request."""
    env = step("migration-check")["env"]
    assert env["GH_TOKEN"] == "${{ inputs.machine_user_pat }}"
    assert env["MIGRATION_CHECK_STAGE"] == "dev"
    assert env["MIGRATION_CHECK_MODE"] == "${{ inputs.migration_check }}"


def test_the_script_is_executable_and_needs_nothing_but_the_standard_library():
    assert os.access(SCRIPT, os.X_OK)
    imports = {line.split()[1].split(".")[0] for line in SCRIPT.read_text().splitlines() if line.startswith(("import ", "from "))}
    assert imports <= {"__future__", "dataclasses", "json", "os", "pathlib", "re", "subprocess", "sys"}


def test_the_standalone_action_runs_the_same_script_and_fails_only_on_a_deliberate_block():
    run, fail = STANDALONE["runs"]["steps"]
    assert "deploy-cdk/migration_order_check.py" in run["run"]
    assert run["continue-on-error"] is True
    assert fail["if"] == "steps.check.outputs.blocked == 'true'"
    assert STANDALONE["inputs"]["stage"]["default"] == "prod"
