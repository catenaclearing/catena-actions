#!/usr/bin/env python3
"""Check that a pull request with an Alembic migration says the migration was run in the right order.

Migrations are run by hand (they need the VPN and the Developer role), so CI cannot run one or look at the database.
What it can do is read the pull request: when the diff adds a revision file, the description must have a
"## Migration" section that says which kind of migration it is and, for an additive one, that it was already applied
to the environment the code is about to reach.

    ## Migration
    Type: additive
    - [x] dev: upgrade run 2026-01-15 17:05 UTC, alembic-current = 0a1b2c3d4e5f
    - [ ] prod: upgrade run <time>, alembic-current = <id>

An additive migration runs before the code, so its line for this stage must be ticked and name the pull request's
newest revision. A destructive one runs after the code, so nothing is required of it here.

This runs in the deploys of every repo that uses deploy-cdk. It never exits non-zero: it writes blocked=true to
$GITHUB_OUTPUT only when the mode is "enforce" and the description is missing what the rule asks for. Anything it
cannot find out (no token, no gh, GitHub not answering) is a warning, and the deploy goes ahead.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


GUIDE_URL = "https://app.notion.com/p/3f164cb8bf2f81c09c6af82b52dca588"
DEFAULT_PATHS = r"(^|/)database/(.+/)?versions/[^/]+\.py$"
STAGES = {
    "dev": "the dev deploy",
    "prod": "the merge, which deploys to prod",
}

SECTION_HEADING = re.compile(r"^(#{1,6})\s*migrations?\b.*$", re.IGNORECASE)
ANY_HEADING = re.compile(r"^(#{1,6})\s+\S")
TYPE_LINE = re.compile(r"^[\s>*\-_]*(?:type|kind)\b[\s*_]*:(.*)$", re.IGNORECASE)
CHECKBOX = re.compile(r"^\s*[-*+]\s*\[([ xX])\][\s*_`]*(dev|prod)\w*[\s*_`]*:(.*)$", re.IGNORECASE)
CURRENT_ID = re.compile(r"alembic[\s\-_]*current[\s*_`]*[=:][\s*_`]*([0-9a-f]{8,40})\b", re.IGNORECASE)
REVISION = re.compile(r"^revision\b[^=\n]*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)
DOWN_REVISION = re.compile(r"^down_revision\b[^=\n]*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)
ID_IN_FILENAME = re.compile(r"_([0-9a-f]{12})\.py$")
UPGRADE_BODY = re.compile(r"^def upgrade\(.*?(?=^def |\Z)", re.MULTILINE | re.DOTALL)

# What the guide calls destructive. Only ever a hint: the description says which kind the migration is.
DESTRUCTIVE_HINTS = {
    "drops a column": re.compile(r"\.drop_column\(|\bDROP\s+COLUMN\b", re.IGNORECASE),
    "drops a table": re.compile(r"\.drop_table\(|\bDROP\s+TABLE\b", re.IGNORECASE),
    "sets NOT NULL on an existing column": re.compile(
        r"\.alter_column\((?:[^()]|\([^()]*\))*nullable\s*=\s*False|\bSET\s+NOT\s+NULL\b", re.IGNORECASE
    ),
    "renames a column or table": re.compile(r"new_column_name\s*=|\.rename_table\(|\bRENAME\s+(?:COLUMN|TO)\b", re.IGNORECASE),
}

TEMPLATE = """## Migration
Type: additive  <!-- or: destructive -->
- [ ] dev: upgrade run <time>, alembic-current = <id>
- [ ] prod: upgrade run <time>, alembic-current = <id>"""


@dataclass
class Revision:
    """A revision file the pull request adds."""

    path: str
    revision: str | None = None
    down_revision: str | None = None
    destructive_hints: list[str] = field(default_factory=list)


@dataclass
class Declaration:
    """What the description's Migration section says."""

    found: bool = False
    kind: str | None = None  # "additive", "destructive" or None when it does not say (or says both)
    ticked: dict[str, bool] = field(default_factory=dict)
    current: dict[str, str | None] = field(default_factory=dict)


@dataclass
class Verdict:
    """The outcome for one pull request at one stage."""

    result: str  # "not-needed", "ok" or "missing"
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def parse_description(body: str | None) -> Declaration:
    """Read the Migration section of a pull request description."""
    declaration = Declaration()
    level = 0
    for raw in (body or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        heading = ANY_HEADING.match(raw)
        if heading:
            migration = SECTION_HEADING.match(raw)
            if migration and not declaration.found:
                declaration.found = True
                level = len(migration.group(1))
                continue
            if declaration.found and level and len(heading.group(1)) <= level:
                level = 0  # the section is over; a second "Migration" heading further down is not read
            continue
        if not (declaration.found and level):
            continue
        line = re.sub(r"<!--.*?-->", "", raw)
        kind = TYPE_LINE.match(line)
        if kind and declaration.kind is None:
            words = {word for word in ("additive", "destructive") if re.search(rf"\b{word}\b", kind.group(1), re.IGNORECASE)}
            declaration.kind = words.pop() if len(words) == 1 else None
        box = CHECKBOX.match(line)
        if box:
            stage = box.group(2).lower()
            current = CURRENT_ID.search(box.group(3))
            declaration.ticked[stage] = box.group(1) in "xX"
            declaration.current[stage] = current.group(1).lower() if current else None
    return declaration


def read_revision(path: str, source: str | None) -> Revision:
    """Read a revision file's IDs and look at its upgrade() for changes the guide calls destructive."""
    revision = Revision(path=path)
    in_name = ID_IN_FILENAME.search(path)
    if source is None:
        revision.revision = in_name.group(1) if in_name else None
        return revision
    declared = REVISION.search(source)
    down = DOWN_REVISION.search(source)
    revision.revision = declared.group(1) if declared else (in_name.group(1) if in_name else None)
    revision.down_revision = down.group(1) if down else None
    upgrade = UPGRADE_BODY.search(source)
    if upgrade:
        code = "\n".join(line for line in upgrade.group(0).split("\n") if not line.lstrip().startswith("#"))
        revision.destructive_hints = [what for what, pattern in DESTRUCTIVE_HINTS.items() if pattern.search(code)]
    return revision


def newest_revisions(revisions: list[Revision]) -> set[str]:
    """Return the pull request's revision IDs that no other revision in it builds on: where the database ends up."""
    ids = {item.revision.lower() for item in revisions if item.revision}
    parents = {item.down_revision.lower() for item in revisions if item.down_revision}
    return (ids - parents) or ids


def additive_problems(declaration: Declaration, revisions: list[Revision], stage: str) -> list[str]:
    """Say what an additive migration's line for this stage lacks: the tick, the revision ID, or the right one."""
    newest = newest_revisions(revisions)
    current = declaration.current.get(stage)
    if not declaration.ticked.get(stage):
        return [f"An additive migration has to be applied to {stage} before {STAGES[stage]}, and the {stage} line is not ticked."]
    if current is None:
        return [
            f'The {stage} line is ticked but does not give the revision: end it with "alembic-current = <id>", '
            "the ID `make alembic-current` printed after the upgrade."
        ]
    if newest and current not in newest:
        return [
            f"The {stage} line says alembic-current = {current}, but this pull request's newest revision is "
            f"{' / '.join(sorted(newest))}. `make alembic-upgrade` applies one revision at a time by default."
        ]
    return []


def evaluate(body: str | None, revisions: list[Revision], stage: str) -> Verdict:
    """Decide whether the description shows the migration was handled in the right order for this stage."""
    if not revisions:
        return Verdict("not-needed")
    before = STAGES[stage]
    files = ", ".join(item.path.rsplit("/", 1)[-1] for item in revisions)
    declaration = parse_description(body)
    hints = sorted({hint for item in revisions for hint in item.destructive_hints})
    verdict = Verdict("ok")

    if not declaration.found:
        verdict.problems.append(f'This pull request adds a migration ({files}) but its description has no "## Migration" section.')
    elif declaration.kind is None:
        verdict.problems.append('The Migration section does not say "Type: additive" or "Type: destructive" (one of them, not both).')
    elif declaration.kind == "destructive":
        verdict.notes.append(
            f"Declared destructive: it runs after the code is deployed, so nothing is required before {before}. "
            f"Run the upgrade on {stage} once the deploy has finished, then tick the {stage} line."
        )
        if not hints:
            verdict.notes.append(
                "upgrade() has no drop, rename or NOT NULL that this check recognises. If the migration only adds, "
                'declare it "additive" and run it before the deploy.'
            )
    else:
        verdict.problems.extend(additive_problems(declaration, revisions, stage))
        if hints:
            verdict.notes.append(
                f"Declared additive, but upgrade() {' and '.join(hints)}. The running code breaks if that is applied "
                'before the deploy: declare it "destructive", or split it into two pull requests.'
            )

    if verdict.problems:
        verdict.result = "missing"
    return verdict


# --- talking to GitHub and to the runner ----------------------------------------------------------------------------


class UnknownError(Exception):
    """Something this check could not find out. Never a reason to stop a deploy."""


def gh(*args: str) -> str:
    """Run the gh CLI and return what it printed; raise UnknownError when it is missing, slow or fails."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, check=False, timeout=60)  # noqa: S603, S607
    except (OSError, subprocess.SubprocessError) as error:
        message = f"could not run gh ({type(error).__name__})"
        raise UnknownError(message) from error
    if done.returncode != 0:
        message = f"gh {args[0]} failed: {done.stderr.strip()[:200] or 'no message'}"
        raise UnknownError(message)
    return done.stdout


def pull_request_number(env: dict[str, str]) -> str | None:
    """Return the pull request this run is for, from the event or the ref; None when it is not a pull request run."""
    try:
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
        number = event["pull_request"]["number"]
    except (KeyError, OSError, ValueError, TypeError):
        ref = re.fullmatch(r"refs/pull/(\d+)/(?:merge|head)", env.get("GITHUB_REF", ""))
        return ref.group(1) if ref else None
    return str(number) if isinstance(number, int) else None


def added_revision_paths(repo: str, number: str, paths: re.Pattern[str]) -> list[str]:
    """Return the revision files the pull request adds. A changed or deleted one is not a new migration to run."""
    listing = gh("api", "--paginate", f"repos/{repo}/pulls/{number}/files", "--jq", ".[] | [.status, .filename] | @tsv")
    found = []
    for line in listing.splitlines():
        status, _, name = line.partition("\t")
        if status == "added" and paths.search(name) and not name.endswith("__init__.py"):
            found.append(name)
    return sorted(found)


def read_in_workspace(env: dict[str, str], path: str) -> str | None:
    """Return a file from the checkout, or None when it is not there (no checkout, or a path outside the workspace)."""
    workspace = Path(env.get("GITHUB_WORKSPACE") or ".").resolve()
    target = (workspace / path).resolve()
    if workspace != target and workspace not in target.parents:
        return None
    try:
        return target.read_text(errors="replace")
    except OSError:
        return None


def clean(text: str) -> str:
    """Make text safe to put in a workflow command: one line, and nothing GitHub would read as a second command."""
    return text.replace("%", "%25").replace("\r", " ").replace("\n", " ").replace("::", ": :")


def say(text: str = "") -> None:
    """Print a line to the job log."""
    sys.stdout.write(text + "\n")


def write_output(env: dict[str, str], **values: str) -> None:
    """Write step outputs, or print them when not running in GitHub Actions."""
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    if env.get("GITHUB_OUTPUT"):
        with Path(env["GITHUB_OUTPUT"]).open("a") as handle:
            handle.write(lines)
    else:
        sys.stdout.write(lines)


def report(env: dict[str, str], verdict: Verdict, stage: str, mode: str, number: str) -> None:
    """Say what was found: annotations in the log, and the full explanation in the job summary."""
    enforce = mode == "enforce"
    level = "error" if enforce else "warning"
    for problem in verdict.problems:
        say(f"::{level} title=Migration order::{clean(problem)}")
    for note in verdict.notes:
        say(f"::notice title=Migration order::{clean(note)}")
    if not verdict.problems:
        say(f"migration check: ok (pull request #{number}, {stage})")
        return

    outcome = "Not deploying." if enforce else "Report only: the deploy goes ahead."
    if stage == "prod":
        outcome = "This check fails." if enforce else "Report only: this check passes."
    fix = [
        f"Migration order ({stage}): {outcome}",
        "",
        *[f"- {problem}" for problem in verdict.problems],
        "",
        f"Additive migrations (new nullable column, table, index) run BEFORE {STAGES[stage]}; destructive ones (drop,",
        "NOT NULL, rename) run AFTER. Say which it is in the pull request description, like this:",
        "",
        TEMPLATE,
        "",
        f"For an additive migration: run `make alembic-upgrade AWS_PROFILE=developer-{stage}`, confirm with",
        f"`make alembic-current AWS_PROFILE=developer-{stage}`, tick the {stage} line with the time and the revision ID,",
        "then re-run this job. The description is read again on every run; no new commit is needed.",
        "",
        f"How to Run Alembic Migrations: {GUIDE_URL}",
    ]
    say("\n".join(fix))
    if env.get("GITHUB_STEP_SUMMARY"):
        with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as handle:
            handle.write("### " + fix[0] + "\n\n" + "\n".join(fix[2:]).replace(TEMPLATE, f"```markdown\n{TEMPLATE}\n```") + "\n")


def check(env: dict[str, str]) -> tuple[str, bool]:
    """Run the check; returns (result, blocked)."""
    mode = env.get("MIGRATION_CHECK_MODE", "report").strip().lower() or "report"
    stage = env.get("MIGRATION_CHECK_STAGE", "dev").strip().lower() or "dev"
    if mode == "off":
        say("migration check: off")
        return "skipped", False
    if mode not in {"report", "enforce"}:
        say(f"::warning title=Migration order::migration_check must be off, report or enforce, got '{clean(mode)}'; using report.")
        mode = "report"
    if stage not in STAGES:
        message = f"stage must be dev or prod, got '{stage}'"
        raise UnknownError(message)

    number = pull_request_number(env)
    if number is None:
        say("migration check: skipped (not a pull request run)")
        return "skipped", False
    repo = env.get("GITHUB_REPOSITORY", "")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        message = "GITHUB_REPOSITORY is not set"
        raise UnknownError(message)
    if not (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")):
        message = "no token to read the pull request with"
        raise UnknownError(message)
    try:
        paths = re.compile(env.get("MIGRATION_CHECK_PATHS", "").strip() or DEFAULT_PATHS)
    except re.error as error:
        message = f"migration_paths is not a valid regular expression ({error})"
        raise UnknownError(message) from error

    added = added_revision_paths(repo, number, paths)
    if not added:
        say(f"migration check: not needed (pull request #{number} adds no revision file)")
        return "not-needed", False
    say(f"migration check: pull request #{number} adds {', '.join(added)}")
    # Read the description now, not from the event: a re-run after ticking the box must see the tick.
    body = gh("api", f"repos/{repo}/pulls/{number}", "--jq", '.body // ""')
    revisions = [read_revision(path, read_in_workspace(env, path)) for path in added]
    verdict = evaluate(body, revisions, stage)
    report(env, verdict, stage, mode, number)
    return verdict.result, bool(verdict.problems) and mode == "enforce"


def main() -> int:
    """Entry point: always exits 0. Whether to stop is the blocked output, which the caller acts on."""
    env = dict(os.environ)
    result, blocked = "unknown", False
    try:
        result, blocked = check(env)
    except UnknownError as error:
        say(f"::warning title=Migration order::Could not check the migration order ({clean(str(error))}). Carrying on.")
    except Exception as error:  # noqa: BLE001 - a bug here must never stop a deploy
        say(f"::warning title=Migration order::The migration check failed ({type(error).__name__}). Carrying on.")
    try:
        write_output(env, result=result, blocked="true" if blocked else "false")
    except OSError:
        say("::warning title=Migration order::Could not write the migration check's outputs. Carrying on.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
