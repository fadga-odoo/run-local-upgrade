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
   The Odoo log is shown live. The next step only starts if the database really reached <step>.
4. traceback/<database>.log holds the raw Odoo logs of every phase in one file, laid out like an upgrade platform
   log (banner sections "Preparing unit tests", "Upgrading to <version>", "Checking unit tests"), ready for
   `odev upgrade-rr --logs-path`. It is rewritten after every phase, so it is there even when a step fails.
   At the end (also on failure), its summary is printed in the format of `odev upgrade-rr`, by parser.py
   (a copy of ~/Dev/odev-upgrade-rr/utils/parser.py, so this repository does not depend on the plugin).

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
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import parser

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
# Log parser of the odev upgrade-rr plugin: the summary has the same format as for a platform log
BANNER = "-" * 55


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


class Summary:
    """traceback/<database>.log: the raw Odoo logs of every phase in one file, laid out like an upgrade platform log.

    Each phase (test_prepare, one per upgrade step, test_check) goes under a platform banner, so the file can be
    given to `odev upgrade-rr --logs-path` and parsed by its log parser (parser.py). The file is rewritten
    after each phase; the parsed summary is printed in the terminal at the end (`show()`), it is not written.
    """

    def __init__(self, path, header):
        self.path = path
        self.header = header
        self.phases = []  # (banner title, odev exit code, Odoo log file)
        self.success = False  # every upgrade step reached: "Upgrade request successfully processed"

    def add(self, title, returncode, logfile):
        self.phases.append((title, returncode, logfile))
        self.write()

    def write(self):
        """Write the header and every phase log under its banner (lines before the first banner are not parsed)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w") as out:
            out.write("\n".join(self.header) + "\n")
            out.writelines(f"# {name}: odev exit code {code}\n" for name, code, _log in self.phases)
            for name, _code, log in self.phases:
                out.write(f"{BANNER}\n  {name}\n{BANNER}\n")
                if log.exists():
                    with open(log, errors="replace") as src:
                        shutil.copyfileobj(src, out)
            if self.success:
                out.write(parser.SUCCESS + "\n")
        info(f"raw log: {self.path}")

    def parse(self):
        return parser.parse(self.path.read_text(errors="replace"))

    def show(self):
        """Print the parsed summary of the raw log (the format of odev upgrade-rr)."""
        if not self.phases:
            return
        print()
        print("\n".join(self.header))
        print("\n".join(f"  {name}: odev exit code {code}" for name, code, _log in self.phases))
        print()
        print(parser.format_summary(self.parse()), flush=True)
        print(f"\n(raw log: {self.path})", flush=True)

    def failed_tests(self, name):
        """Failed tests + errors of a test run (None if its result line is missing)."""
        tests = self.parse()["tests"]
        test = next((t for t in reversed(tests) if t["name"] == name), None)
        if not test or not test["summary"]:
            return None
        failed, errors = re.search(r"(\d+) failed, (\d+) error", test["summary"]).groups()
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
    arg_parser = argparse.ArgumentParser(
        prog="run-local-upgrade",
        description="Copy a local Odoo database as <database>_up and upgrade the copy locally step by step.",
    )
    arg_parser.add_argument("--template", required=True, help="local database to copy (left untouched)")
    arg_parser.add_argument("--target", required=True, help="target version (e.g. 19.0, 19, saas-18.3)")
    arg_parser.add_argument("--contract", required=True, help="contract folder in upgrade-specific/scripts (e.g. M123456)")
    arg_parser.add_argument("--port", default=8070, type=int, help="http port for odoo-bin (default: 8070)")
    arg_parser.add_argument(
        "--tests",
        action="store_true",
        help="run the upgrade integrity tests like the upgrade platform: test_prepare before, test_check after",
    )
    arg_parser.add_argument("--dry-run", action="store_true", help="print the commands without running them")
    args = arg_parser.parse_args()

    template = args.template
    database = f"{template}_up"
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
    summary = Summary(
        TRACEBACK_DIR / f"{template}.log",
        [
            f"# {template}: local upgrade {version_name(current)} -> {version_name(target)} "
            f"(copy {database}, contract {args.contract})",
            "# steps: " + " -> ".join(version_name(v) for v in [current, *steps]),
        ],
    )

    def run_phase(title, command, env, logfile):
        """Run one phase with its Odoo log in logfile and add it to the summary. Return the odev exit code."""
        command = [*command, f"--logfile={logfile}"]
        if args.dry_run:
            run(command, env=env, dry_run=True)
            return 0
        returncode = run_logged(command, logfile, env=env)
        summary.add(title, returncode, logfile)
        return returncode

    def run_phases(tmp):
        """test_prepare, every upgrade step, test_check: stop (fail) at the first one that goes wrong."""
        if args.tests:
            info(f"===== integrity tests: prepare in {version_name(current)} =====")
            command = test_command(current, database, "test_prepare", args.port, upgrade_path)
            returncode = run_phase("Preparing unit tests", command, tests_env, tmp / "test_prepare.log")
            if returncode != 0:
                info(f"WARNING: test_prepare exited with code {returncode}, the checks may have nothing to compare to")

        for step in steps:
            info(f"===== upgrading {database} to {version_name(step)} =====")
            step_name = re.sub(r"[.-]", "_", version_name(step))
            command = [
                "odev", "run", "-V", version_name(step), database,
                "-u", "all", "--stop-after-init", "--http-port", str(args.port),
                f"--upgrade-path={upgrade_path}",
            ]  # fmt: skip
            returncode = run_phase(f"Upgrading to {odoo_series(step)}", command, ENV, tmp / f"to_{step_name}.log")
            if args.dry_run:
                continue
            reached = database_version(database)
            if returncode != 0 or reached != step:
                fail(
                    f"upgrade to {version_name(step)} failed (exit code {returncode}, database now in "
                    f"{version_name(reached)}): see {summary.path}, fix it, then rerun the command"
                )
            info(f"{database} is now in {version_name(reached)}")

        if not args.dry_run:
            summary.success = True
            summary.write()
        info(f"done: {database} upgraded to {version_name(target)} ({template} untouched)")

        if args.tests:
            info(f"===== integrity tests: check in {version_name(target)} =====")
            command = test_command(target, database, "test_check", args.port, upgrade_path)
            returncode = run_phase("Checking unit tests", command, tests_env, tmp / "test_check.log")
            if args.dry_run:
                return
            failed = summary.failed_tests("test_check")
            if failed is None:
                fail(f"test_check did not finish (exit code {returncode}): see {summary.path}")
            if failed:
                fail(f"test_check: {failed} test(s) failed, see {summary.path}")
            info("test_check passed")

    # The summary is printed even when a phase fails: fail() exits through the finally
    with tempfile.TemporaryDirectory(prefix="run-local-upgrade-") as tmp:
        try:
            run_phases(Path(tmp))
        finally:
            summary.show()

if __name__ == "__main__":
    main()
