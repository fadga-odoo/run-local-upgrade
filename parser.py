#!/usr/bin/env python3
"""Parse the logs of an upgrade request and keep what needs a fix.

usage: parser.py FILE [--json]      (FILE "-" reads stdin)

Standard library only and no import from the rest of odev-upgrade-rr, so the file can be
copied as is into another tool.

The Upgrade Platform serves one plain-text log per request, cut into sections by banners:

    -------------------------------------------------------
      Upgrading to 18.0
    -------------------------------------------------------

"Preparing unit tests" holds the test_prepare run, each "Upgrading to <version>" one step
of a gradual upgrade (17.0 -> 18.0 -> 19.0 in one request), "Checking unit tests" the
test_check run. Kept, per section:

- the disabled views: the "'Disabled views': [...]" list of the upgrade report, falling
  back on the "The custom view ... caused validation issues" warnings, and the
  "Disabled views count" line;
- the CRITICAL entries, with their traceback; when the request failed, the last one is the
  one that stopped the upgrade and is marked blocking;
- in the test sections, the ERROR and CRITICAL entries (failing test_prepare / test_check).
"""

from __future__ import annotations

import argparse
import json
import re
import sys


BANNER = re.compile(r"^-{20,}$")
LOGLINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \d+ (?P<level>[A-Z]+) (?P<db>\S+) (?P<logger>[^:\s]+): ")
PLATFORM_LINE = re.compile(r"^\[(?P<level>[A-Z]+)\]::(?P<message>.*)$")
STEP = re.compile(r"^Upgrading to (?P<version>\d+\.\d+|saas~\d+\.\d+)$")
TEST_SECTIONS = {"Preparing unit tests": "test_prepare", "Checking unit tests": "test_check"}
SUCCESS = "Upgrade request successfully processed"

VIEW = re.compile(
    r"\{'id': (?P<id>\d+), 'name': '(?P<name>(?:[^'\\]|\\.)*)', 'model': (?P<model>'[^']*'|False), "
    r"'inherit_id': ir\.ui\.view\((?P<inherit>\d*),?\), 'arch_fs': (?P<arch_fs>'[^']*'|False), "
    r"'module': (?P<module>'[^']*'|False), 'xml_id': (?P<xml_id>'[^']*'|False)\}"
)
VIEW_WARNING = re.compile(
    r"The custom view `(?P<name>.*)` \(ID: (?P<id>\d+), Inherit: (?P<inherit>\w+), Model: (?P<model>[^)]*)\) "
    r"caused validation issues"
)
DISABLED_COUNT = re.compile(r"Disabled views count: (?P<count>\d+)")
TEST_SUMMARY = re.compile(r"odoo\.tests\.result: (?P<summary>\d+ failed, \d+ error\(s\) of \d+ tests)")


class LogFormatError(ValueError):
    """The text is not the raw log of an upgrade request."""


def _unquote(value: str) -> str | None:
    return None if value == "False" else value.strip("'")


def split_sections(text: str) -> list[tuple[str, list[str]]]:
    """Cut the log into (title, lines) at the banners; text before the first one is "Start"."""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = [("Start", [])]
    index = 0

    while index < len(lines):
        line = lines[index]
        if (
            BANNER.match(line)
            and index + 2 < len(lines)
            and BANNER.match(lines[index + 2])
            and lines[index + 1].startswith("  ")
        ):
            sections.append((lines[index + 1].strip(), []))
            index += 3
            continue
        sections[-1][1].append(line)
        index += 1

    return sections


def split_entries(lines: list[str]) -> list[list[str]]:
    """Group lines into log entries: an entry starts at a timestamped line, a traceback follows it."""
    entries: list[list[str]] = []
    current: list[str] = []

    for line in lines:
        if LOGLINE.match(line) or PLATFORM_LINE.match(line):
            if current:
                entries.append(current)
            current = [line]
        elif current:
            current.append(line)

    if current:
        entries.append(current)

    return entries


def summarize_entry(entry: list[str]) -> dict:
    first = entry[0].rstrip()
    match = LOGLINE.match(first)
    frames = [line.strip() for line in entry if line.strip().startswith('File "')]
    # Python prints the exception as the first unindented line after the frames of a
    # traceback; the last such line is the one raised last, in a chain of exceptions.
    exceptions: list[str] = []
    in_traceback = False
    for line in entry[1:]:
        if line.startswith("Traceback (most recent call last)"):
            in_traceback = True
        elif in_traceback and line.strip() and not line.startswith((" ", "\t")):
            exceptions.append(line.strip())
            in_traceback = False
    return {
        "level": match["level"] if match else (PLATFORM_LINE.match(first) or {"level": None})["level"],
        "logger": match["logger"] if match else None,
        "line": first,
        "exception": exceptions[-1] if exceptions else None,
        "last_frame": frames[-1] if frames else None,
        "traceback": "\n".join(entry),
    }


def parse_views(lines: list[str]) -> list[dict]:
    """Return the disabled views of one step, from the report list or else the warnings."""
    body = "\n".join(lines)
    views: dict[int, dict] = {}

    for match in VIEW.finditer(body):
        views.setdefault(
            int(match["id"]),
            {
                "id": int(match["id"]),
                "name": match["name"],
                "model": _unquote(match["model"]),
                "inherit_id": int(match["inherit"]) if match["inherit"] else None,
                "arch_fs": _unquote(match["arch_fs"]),
                "module": _unquote(match["module"]),
                "xml_id": _unquote(match["xml_id"]),
            },
        )

    for match in VIEW_WARNING.finditer(body):
        views.setdefault(
            int(match["id"]),
            {
                "id": int(match["id"]),
                "name": match["name"],
                "model": None if match["model"] == "False" else match["model"],
                "inherit_id": int(match["inherit"]) if match["inherit"].isdigit() else None,
                "arch_fs": None,
                "module": None,
                "xml_id": None,
            },
        )

    return list(views.values())


def _is_test_error(entry: dict) -> bool:
    """Return True for an ERROR/CRITICAL entry of a test run that is a test failing.

    The test sections also log the module loading of the platform, e.g. "Some modules are
    not loaded ... ['saas_trial', ...]" for the SaaS-only modules, which fails no test.
    """
    if entry["level"] not in ("ERROR", "CRITICAL") or not entry["logger"]:
        return False
    logger = entry["logger"]
    return "tests" in logger or logger.startswith("odoo.upgrade") or "Traceback" in entry["traceback"]


def parse(text: str) -> dict:
    """Return the steps, test runs and outcome of one upgrade request log."""
    result = {
        "success": SUCCESS in text,
        "platform_errors": [],
        "steps": [],
        "tests": [],
    }

    for title, lines in split_sections(text):
        entries = [summarize_entry(entry) for entry in split_entries(lines)]
        result["platform_errors"].extend(
            entry["line"] for entry in entries if entry["logger"] is None and entry["level"] in ("ERROR", "CRITICAL")
        )

        if step := STEP.match(title):
            count = DISABLED_COUNT.search("\n".join(lines))
            result["steps"].append(
                {
                    "version": step["version"],
                    "disabled_count": int(count["count"]) if count else None,
                    "disabled_views": parse_views(lines),
                    "critical": [entry for entry in entries if entry["level"] == "CRITICAL" and entry["logger"]],
                }
            )
        elif title in TEST_SECTIONS:
            summary = TEST_SUMMARY.search("\n".join(lines))
            result["tests"].append(
                {
                    "name": TEST_SECTIONS[title],
                    "summary": summary["summary"] if summary else None,
                    "errors": [entry for entry in entries if _is_test_error(entry)],
                }
            )

    # The request stopped at its last CRITICAL: the one to fix first.
    if not result["success"]:
        last = next(
            (entry for step in reversed(result["steps"]) for entry in reversed(step["critical"])),
            None,
        )
        if last is not None:
            last["blocking"] = True

    return result


def format_summary(result: dict) -> str:
    """Render the parsed log for a terminal or a prompt."""
    out = [f"Upgrade request: {'successfully processed' if result['success'] else 'FAILED (not processed)'}"]

    for line in result["platform_errors"]:
        out.append(f"  platform: {line[:300]}")

    for test in result["tests"]:
        if test["name"] == "test_prepare":
            out.extend(_format_test(test))

    for step in result["steps"]:
        count = step["disabled_count"]
        out.append(f"\nStep: upgrade to {step['version']}")
        out.append(f"  Disabled views count: {'not found in the log' if count is None else count}")
        for view in step["disabled_views"]:
            out.append(
                f"  - view [{view['id']}] {view['name']} | model={view['model']} inherit={view['inherit_id']} "
                f"module={view['module']} xmlid={view['xml_id']}"
            )
        for entry in step["critical"]:
            if entry.get("blocking"):
                # The error that stopped the upgrade: in full, traceback included, as logged.
                out.append("  BLOCKING CRITICAL (full log entry):")
                out.extend(f"    | {line}" for line in entry["traceback"].rstrip().splitlines())
                continue
            out.append(f"  CRITICAL: {entry['line'][:300]}")
            if entry["exception"]:
                out.append(f"      exc: {entry['exception'][:300]}")
            if entry["last_frame"]:
                out.append(f"      at:  {entry['last_frame'][:300]}")

    for test in result["tests"]:
        if test["name"] == "test_check":
            out.extend(_format_test(test))

    return "\n".join(out)


def _format_test(test: dict) -> list[str]:
    out = [f"\nTests: {test['name']}: {test['summary'] or 'no summary line'}"]
    for entry in test["errors"]:
        out.append(f"  {entry['level']}: {entry['line'][:300]}")
        if entry["exception"]:
            out.append(f"      exc: {entry['exception'][:300]}")
    return out


def check_format(text: str, result: dict) -> None:
    """Raise when ``parse`` found no section in ``text``: a summary, or not a log of an upgrade at all."""
    if result["steps"] or result["tests"]:
        return
    if "Upgrade request: " in text or "\nStep: upgrade to " in text:
        raise LogFormatError(
            "the logs are a parsed summary (format_summary output), not a raw log: give the raw log, "
            "with its 'Upgrading to <version>' sections"
        )
    raise LogFormatError(
        "no 'Upgrading to <version>', 'Preparing unit tests' or 'Checking unit tests' section in the logs: "
        "is it the log of an upgrade request?"
    )


def has_work(result: dict) -> bool:
    """Return True when the log holds a view to fix or an error to analyse."""
    return bool(
        not result["success"]
        or result["platform_errors"]
        or any(step["disabled_views"] or step["critical"] for step in result["steps"])
        or any(test["errors"] for test in result["tests"])
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help='raw log of an upgrade request, "-" for stdin')
    parser.add_argument("--json", action="store_true", help="print the parsed data as JSON")
    args = parser.parse_args()

    try:
        if args.file == "-":
            text = sys.stdin.read()
        else:
            with open(args.file, errors="replace") as file:
                text = file.read()
    except OSError as error:
        sys.exit(f"error: {error}")

    result = parse(text)
    try:
        check_format(text, result)
    except LogFormatError as error:
        sys.exit(f"error: {error}")

    print(json.dumps(result, indent=2) if args.json else format_summary(result))


if __name__ == "__main__":
    main()
