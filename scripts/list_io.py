"""Shared subscription syntax, integrity checks and safe file replacement."""

import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


# Only these unmodified anti-AD rules participate in deduplication, first-seen
# tracking and DNS scans. Official and public lists have their own syntax.
PLAIN_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")
TOTAL_HEADER = re.compile(r"!\s*Total lines\s*:\s*(.*)", re.IGNORECASE)


def count_rules(lines):
    """Count the entire payload, including exceptions, wildcards and duplicates."""
    return sum(1 for line in map(str.strip, lines) if line and not line.startswith("!"))


def read_counted_lines(path):
    """Validate anti-AD's !Total lines or our ! Total lines before processing."""
    with open(path, encoding="utf-8-sig") as f:
        lines = f.readlines()
    validate_rule_count(path, lines)
    return lines


def validate_rule_count(path, lines):
    """Validate a complete subscription, including snapshots read from Git."""
    totals = [m.group(1) for line in lines if (m := TOTAL_HEADER.fullmatch(line.strip()))]
    if len(totals) != 1 or not totals[0].isdecimal():
        sys.exit(f"ERROR: {path} must contain exactly one numeric '!Total lines' header")
    actual = count_rules(lines)
    if actual != int(totals[0]):
        sys.exit(f"ERROR: {path} declares !Total lines: {totals[0]}, found {actual} "
                 "rules - possible incomplete download")


@contextmanager
def atomic_output(path):
    """Close a complete file on the same filesystem before replacing the old one."""
    target = Path(path)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        with staged.open("w", encoding="utf-8", newline="\n") as f:
            yield f
        staged.replace(target)
