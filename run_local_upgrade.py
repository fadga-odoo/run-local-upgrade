#!/usr/bin/env python3
"""Copy an Odoo database and upgrade the copy locally, one version step at a time.

    run-local-upgrade --template <database> --target <version> --contract <M-id> [--tests] [--port <port>] [--dry-run]

1. odev delete -f <database>_up               (only if it exists: the copy is always overwritten)
   odev create -t <database> <database>_up    (copy of the template, filestore included; the template is untouched)
2. read the database version (base module in ir_module_module)
3. for each step until --target:
   ODOO_MIG_TRY_FIX_VIEWS=1 odev run -V <step> <database>_up -u all --stop-after-init --http-port <port> \
       --upgrade-path=<upgrade-util>,<upgrade>,<upgrade-specific>/scripts/<M-id>,upgrade_path --logfile=<tmp>
       (upgrade_path/ holds local_util.py for every contract, see NOTES_CLAUDE.md)
   The Odoo log is shown live and summed up in traceback/<database>/to_<step>.log (disabled views, CRITICAL
   errors). The next step only starts if the database really reached <step>.

Steps: from a major version (17.0) go to the next major one (18.0); from a saas version (saas-18.2) go to the
next version found in the worktrees (saas-18.3, then saas-18.4, then 19.0). When the next major version is past
--target (e.g. --target saas-19.2 from 19.0), go through the saas versions instead.

With --tests, the upgrade integrity tests (IntegrityCase, as on the upgrade platform) run around the steps:
--test-tags integrity_case.test_prepare in the source version before the first step, and
--test-tags integrity_case.test_check in the target version after the last one.
"""

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HOME = Path.home()
WORKTREES = HOME / "odev" / "worktrees"
UPGRADE_UTIL = HOME / "Dev" / "upgrade-util" / "src"
UPGRADE = HOME / "Dev" / "upgrade" / "migrations"
UPGRADE_SPECIFIC = HOME / "Dev" / "upgrade-specific"
# Always last in --upgrade-path: holds local_util.py (link to upgrade-specific) for `from odoo.upgrade import local_util`
SHARED_PATH = Path(__file__).resolve().parent / "upgrade_path"
TRACEBACK_DIR = Path(__file__).resolve().parent / "traceback"
ENV = {"ODOO_MIG_TRY_FIX_VIEWS": "1"}

VERSION_RE = re.compile(r"^(?:saas[~-])?(\d+)\.(\d+)$")
LOG_RECORD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) \d+ ([A-Z]+) (\S+) ([^:\s]+): (.*)$")
DISABLED_VIEWS_KEY = "'Disabled views': ["


def fail(message):
    print(f"[run-local-upgrade] ERROR: {message}", file=sys.stderr)
    sys.exit(1)


def info(message):
    print(f"[run-local-upgrade] {message}", flush=True)


def parse_version(name):
    """'17.0' -> (17, 0), 'saas-18.2' / 'saas~18.2' -> (18, 2). None if it is not an Odoo version."""
    match = VERSION_RE.match(name.strip())
    if not match:
        return None
    major, minor = int(match.group(1)), int(match.group(2))
    if name.startswith("saas") == (minor == 0):
        return None
    return major, minor


def version_name(version):
    """(17, 0) -> '17.0', (18, 2) -> 'saas-18.2' (the worktree / odev name)."""
    major, minor = version
    return f"{major}.0" if minor == 0 else f"saas-{major}.{minor}"


def odoo_series(version):
    """(17, 0) -> '17.0', (18, 2) -> 'saas~18.2' (how Odoo itself names the series)."""
    major, minor = version
    return f"{major}.0" if minor == 0 else f"saas~{major}.{minor}"


def available_versions():
    if not WORKTREES.is_dir():
        fail(f"worktrees folder not found: {WORKTREES}")
    versions = {parse_version(p.name) for p in WORKTREES.iterdir() if p.is_dir()}
    versions.discard(None)
    return sorted(versions)


def upgrade_steps(current, target, versions):
    """List of versions to run, in order, to go from current (excluded) to target (included)."""
    steps = []
    while current < target:
        later = [v for v in versions if current < v <= target]
        if not later:
            fail(f"no worktree between {version_name(current)} and {version_name(target)}")
        next_major = (current[0] + 1, 0)
        if current[1] == 0 and next_major in later:
            current = next_major
        else:
            current = later[0]
        steps.append(current)
    return steps


def database_exists(database):
    result = subprocess.run(
        ["psql", "-d", "postgres", "-Atc", "SELECT datname FROM pg_database"],
        capture_output=True,
        text=True,
    )
    return database in result.stdout.splitlines()


def database_version(database):
    """Odoo series of the database, from the version of the base module ('17.0.1.3' -> (17, 0))."""
    result = subprocess.run(
        ["psql", "-d", database, "-Atc", "SELECT latest_version FROM ir_module_module WHERE name = 'base'"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        fail(f"cannot read the version of database {database!r}: {result.stderr.strip() or 'no base module'}")
    raw = result.stdout.strip()
    match = re.match(r"^(saas~)?(\d+)\.(\d+)\.", raw)
    if not match:
        fail(f"unexpected base version {raw!r} in database {database!r}")
    return int(match.group(2)), int(match.group(3))


def run(command, env=None, dry_run=False):
    prefix = " ".join(f"{k}={v}" for k, v in (env or {}).items())
    info(f"$ {prefix + ' ' if prefix else ''}{shlex.join(command)}")
    if dry_run:
        return 0
    return subprocess.run(command, env={**os.environ, **(env or {})}).returncode


def follow(path, stop):
    """Print the lines written to path until stop is set and everything has been printed (like tail -f)."""
    while not path.exists():
        if stop.is_set():
            return
        time.sleep(0.2)
    with open(path, errors="replace") as log:
        pending = ""
        while True:
            chunk = log.read()
            if chunk:
                pending += chunk
                *lines, pending = pending.split("\n")
                for line in lines:
                    print(line, flush=True)
            elif stop.is_set():
                if pending:
                    print(pending, flush=True)
                return
            else:
                time.sleep(0.2)


def run_logged(command, logfile, env=None):
    """Run an odev command whose odoo-bin writes to logfile, showing that log live. Return the exit code."""
    info(f"$ {' '.join(f'{k}={v}' for k, v in (env or {}).items())} {shlex.join(command)}")
    stop = threading.Event()
    printer = threading.Thread(target=follow, args=(logfile, stop), daemon=True)
    printer.start()
    try:
        returncode = subprocess.run(command, env={**os.environ, **(env or {})}).returncode
    finally:
        stop.set()
        printer.join()
    return returncode


def log_records(logfile):
    """Odoo log records of the file, each with its continuation lines (tracebacks): (level, message, text)."""
    records = []
    for line in logfile.read_text(errors="replace").splitlines():
        match = LOG_RECORD_RE.match(line)
        if match:
            records.append([match.group(2), match.group(5), [line]])
        elif records:
            records[-1][2].append(line)
    return [(level, message, "\n".join(lines)) for level, message, lines in records]


def bracket_end(text, start):
    """Index just after the bracket closing the one at text[start], skipping python string literals."""
    depth, quote, i = 0, None, start
    while i < len(text):
        char = text[i]
        if quote:
            if char == "\\":
                i += 1
            elif char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char in "[({":
            depth += 1
        elif char in "])}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def top_level_items(list_text):
    """'[(a, b), (c, d)]' -> ['(a, b)', '(c, d)'], splitting on the commas of the outer list only."""
    items, start, i = [], 1, 1
    while i < len(list_text) - 1:
        if list_text[i] in "[({'\"":
            i = bracket_end(list_text, i) if list_text[i] in "[({" else string_end(list_text, i)
            continue
        if list_text[i] == ",":
            items.append(list_text[start:i].strip())
            start = i + 1
        i += 1
    last = list_text[start:-1].strip()
    if last:
        items.append(last)
    return items


def string_end(text, start):
    quote, i = text[start], start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return len(text)


def write_summary(path, database, step, returncode, logfile):
    """traceback/<database>/to_<step>.log: disabled views (count + details) and CRITICAL errors of the step."""
    records = log_records(logfile) if logfile.exists() else []
    counts = [text for level, message, text in records if message.startswith("Disabled views count:")]
    reports = [text for level, message, text in records if DISABLED_VIEWS_KEY in text]
    criticals = [text for level, message, text in records if level == "CRITICAL"]

    out = [f"# {database}: upgrade to {version_name(step)} (odev exit code {returncode})", ""]
    out.append("## Disabled views")
    out.append("")
    if counts:
        out.append(counts[-1])
    else:
        out.append("Disabled views count: not found in the log (the upgrade did not reach the views validation)")
    if reports:
        report = reports[-1]
        start = report.index(DISABLED_VIEWS_KEY) + len(DISABLED_VIEWS_KEY) - 1
        views = report[start : bracket_end(report, start)]
        out.append("")
        for item in top_level_items(views):
            match = re.search(r"'id': (\d+), 'name': ('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")", item)
            if match:
                out.append(f"- [{match.group(1)}] {match.group(2)[1:-1]}")
        out.append("")
        out.append(f"'Disabled views': {views}")
    if criticals:
        out.append("")
        out.append("## CRITICAL")
        for text in criticals:
            out.append("")
            out.append(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n")
    info(f"log summary: {path}")


def write_test_summary(path, database, returncode, logfile):
    """traceback/<database>/test_check.log: result line, failing tests (with tracebacks), skipped checks.

    Return the number of failed tests + errors (None if the result line is missing).
    """
    records = log_records(logfile) if logfile.exists() else []
    result_re = re.compile(r"\d+ failed, \d+ error\(s\) of \d+ tests")
    results = [message for level, message, text in records if result_re.search(message)]
    failures = [text for level, message, text in records if level in ("ERROR", "CRITICAL")]
    skipped = [
        text
        for level, message, text in records
        if (message.startswith(("skipped ", "No value found for ")) or ": skipped " in message)
        and "abstract test class" not in message
    ]

    out = [f"# {database}: integrity tests test_check (odev exit code {returncode})", ""]
    out.append(results[-1] if results else "Test result not found in the log (the tests did not run to the end)")
    if failures:
        out.append("")
        out.append("## FAIL / ERROR")
        for text in failures:
            out.append("")
            out.append(text)
    if skipped:
        out.append("")
        out.append("## Skipped checks")
        out.append("")
        out.extend(skipped)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n")
    info(f"log summary: {path}")
    if not results:
        return None
    failed, errors = re.search(r"(\d+) failed, (\d+) error", results[-1]).groups()
    return int(failed) + int(errors)


def test_command(version, database, phase, port, upgrade_path):
    """odev command running the upgrade integrity tests (IntegrityCase) of one phase: test_prepare or test_check."""
    return [
        "odev", "run", "-V", version_name(version), database,
        "--test-tags", f"integrity_case.{phase}", "--stop-after-init", "--http-port", str(port),
        f"--upgrade-path={upgrade_path}",
    ]  # fmt: skip


def check_contract(contract_dir):
    """Whether the contract folder can go in the upgrade path; warn about the known traps (see NOTES_CLAUDE.md)."""
    if not contract_dir.is_dir():
        info(f"WARNING: contract folder not found: {contract_dir}, upgrading without specific scripts")
        return False
    if not any(any(contract_dir.glob(f"*/*/{stage}-*.py")) for stage in ("pre", "post", "end")):
        info(
            f"WARNING: {contract_dir} has no <module>/<version>/(pre|post|end)-*.py script (odoo-bin rejects it), "
            "upgrading without specific scripts"
        )
        return False
    return True


def main():
    parser = argparse.ArgumentParser(
        prog="run-local-upgrade",
        description="Copy a local Odoo database as <database>_up and upgrade the copy locally step by step.",
    )
    parser.add_argument("--template", required=True, help="local database to copy (left untouched)")
    parser.add_argument("--target", required=True, help="target version (e.g. 19.0, 19, saas-18.3)")
    parser.add_argument("--contract", required=True, help="contract folder in upgrade-specific/scripts (e.g. M123456)")
    parser.add_argument("--port", default=8070, type=int, help="http port for odoo-bin (default: 8070)")
    parser.add_argument(
        "--tests",
        action="store_true",
        help="run the upgrade integrity tests like the upgrade platform: test_prepare before, test_check after",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the commands without running them")
    args = parser.parse_args()

    template = args.template
    database = f"{template}_up"
    traceback_dir = TRACEBACK_DIR / template
    if template.endswith("_up"):
        info(f"WARNING: the template {template!r} already ends with _up, the copy will be {database!r}")
    if not database_exists(template):
        fail(f"database {template!r} not found")

    target_arg = args.target.strip()
    target = parse_version(f"{target_arg}.0" if target_arg.isdigit() else target_arg)
    if target is None:
        fail(f"invalid target version {args.target!r} (expected e.g. 19.0 or saas-18.3)")
    versions = available_versions()
    if target not in versions:
        fail(f"no worktree for {version_name(target)} in {WORKTREES}")

    contract_dir = UPGRADE_SPECIFIC / "scripts" / args.contract
    paths = [UPGRADE_UTIL, UPGRADE, contract_dir] if check_contract(contract_dir) else [UPGRADE_UTIL, UPGRADE]
    if (SHARED_PATH / "local_util.py").is_file():
        paths.append(SHARED_PATH)
    else:
        info(f"WARNING: {SHARED_PATH}/local_util.py not found: scripts importing local_util will fail")
    upgrade_path = ",".join(str(p) for p in paths)

    # Checked on the template so that a dry run can plan the steps without creating the copy
    current = database_version(template)
    info(f"{template} is in {version_name(current)}, target {version_name(target)}")
    if current >= target:
        fail(f"{template!r} is already in {version_name(current)}, nothing to upgrade to {version_name(target)}")

    # <database>_up is always reset to the template
    if database_exists(database) and run(["odev", "delete", "-f", database], dry_run=args.dry_run) != 0:
        fail(f"odev delete failed for {database!r}")
    if run(["odev", "create", "-t", template, database], dry_run=args.dry_run) != 0:
        fail(f"odev create failed: cannot copy {template!r} to {database!r}")
    if not args.dry_run and database_version(database) != current:
        fail(f"the copy {database!r} is not in {version_name(current)} like {template!r}")

    steps = upgrade_steps(current, target, versions)
    info("steps: " + " -> ".join(version_name(v) for v in [current, *steps]))

    tests_env = {
        "ODOO_UPG_DB_SOURCE_VERSION": odoo_series(current),
        "ODOO_UPG_DB_TARGET_VERSION": odoo_series(target),
    }
    if args.tests:
        info(f"===== integrity tests: prepare in {version_name(current)} =====")
        command = test_command(current, database, "test_prepare", args.port, upgrade_path)
        returncode = run(command, env=tests_env, dry_run=args.dry_run)
        if returncode != 0:
            info(f"WARNING: test_prepare exited with code {returncode}, the checks may have nothing to compare to")

    with tempfile.TemporaryDirectory(prefix="run-local-upgrade-") as tmp:
        for step in steps:
            info(f"===== upgrading {database} to {version_name(step)} =====")
            step_name = re.sub(r"[.-]", "_", version_name(step))
            logfile = Path(tmp) / f"to_{step_name}.log"
            command = [
                "odev", "run", "-V", version_name(step), database,
                "-u", "all", "--stop-after-init", "--http-port", str(args.port),
                f"--upgrade-path={upgrade_path}", f"--logfile={logfile}",
            ]  # fmt: skip
            if args.dry_run:
                run(command, env=ENV, dry_run=True)
                continue
            returncode = run_logged(command, logfile, env=ENV)
            write_summary(traceback_dir / f"to_{step_name}.log", template, step, returncode, logfile)
            reached = database_version(database)
            if returncode != 0 or reached != step:
                fail(
                    f"upgrade to {version_name(step)} failed (exit code {returncode}, database now in "
                    f"{version_name(reached)}): fix it, then rerun the remaining steps by hand"
                )
            info(f"{database} is now in {version_name(reached)}")

        info(f"done: {database} upgraded to {version_name(target)} ({template} untouched)")

        if args.tests:
            info(f"===== integrity tests: check in {version_name(target)} =====")
            logfile = Path(tmp) / "test_check.log"
            command = [*test_command(target, database, "test_check", args.port, upgrade_path), f"--logfile={logfile}"]
            if args.dry_run:
                run(command, env=tests_env, dry_run=True)
                return
            returncode = run_logged(command, logfile, env=tests_env)
            summary = traceback_dir / "test_check.log"
            failed = write_test_summary(summary, template, returncode, logfile)
            if failed is None:
                fail(f"test_check did not finish (exit code {returncode}): see {summary}")
            if failed:
                fail(f"test_check: {failed} test(s) failed, see {summary}")
            info("test_check passed")


if __name__ == "__main__":
    main()
