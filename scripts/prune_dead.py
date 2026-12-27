#!/usr/bin/env python3
"""
Conservative dead-domain pruning for the deduplicated anti-AD list.

anti-AD is a long-accumulated list: a sampled check (2026-12-25, Google DoH,
n=1000) found ~17% of the deduplicated domains return NXDOMAIN - they no
longer exist, so blocking them only costs memory and compile time in
AdGuard. This script finds such domains so dedupe.py can drop them.

Conservative on purpose. A domain counts as dead only when ALL of these hold:
  * NXDOMAIN from three independent DoH resolvers (Google, Cloudflare,
    AliDNS) in the same scan, and
  * that repeats in two consecutive full scans at least 7 calendar days apart (UTC).
An early rerun skips DNS and writes nothing. Failed scans and read-only
samples do not change the date of the last successful full scan.
Any other outcome - resolves, NODATA (exists but no address record),
SERVFAIL, timeout - resets the streak. NODATA/SERVFAIL domains are kept:
they are probably dead too, but "probably" is not enough to drop a rule.

State lives in dead-domains.json:
    {"updated": "2026-01-04", "domains": {"example.com": 2, ...},
     "revived": {"old.example": "2026-01-04", ...}}
where the number is the consecutive all-resolver NXDOMAIN streak.
dedupe.py excludes domains with streak >= 2. These domains are added back
to the scan, not to the published list. If one resolves again, its streak
resets to 0 and the rule returns; "revived" records the date for 30 days.

Safety guards: abort without touching state if the first-pass NXDOMAIN
ratio exceeds 40% or any resolver fails on more than 20% of its own
queries. Isolated failures break a streak but do not prove revival.

Usage:
    python scripts/prune_dead.py [--list antiad-deduped.txt]
                                 [--state dead-domains.json]
                                 [--limit N]   # read-only sample, N > 0
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

if __package__:
    from . import list_io
else:
    import list_io

RESOLVERS = [
    ("google", "https://dns.google/resolve?name={}&type=A"),
    ("cloudflare", "https://cloudflare-dns.com/dns-query?name={}&type=A"),
    ("alidns", "https://dns.alidns.com/resolve?name={}&type=A"),
]

RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")
CONFIRM_STREAK = 2
SCAN_INTERVAL = datetime.timedelta(days=7)
MAX_NXDOMAIN_RATIO = 0.40
MAX_ERROR_RATIO = 0.20
# A revived domain (previously streak >= 2, now resolves) is remembered with
# streak 0 for this many days, then dropped from the state file.
REVIVED_KEEP_DAYS = 30


def utc_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def scan_due(state, today):
    """Use the last successful scan, not the most recent attempted rerun."""
    if "updated" not in state and not state.get("domains"):
        return True  # first scan
    try:
        previous = datetime.date.fromisoformat(state.get("updated"))
        if previous.isoformat() != state["updated"]:
            raise ValueError  # reject alternate formats accepted by newer Python versions
    except (ValueError, TypeError):
        sys.exit("ABORT: missing or invalid 'updated' date in scan state; expected YYYY-MM-DD")
    if previous > today:
        sys.exit(f"ABORT: scan state 'updated' date {previous} is after today ({today} UTC)")
    if today - previous < SCAN_INTERVAL:
        print(f"Skipping early rerun: last full scan {previous}, next eligible date "
              f"{previous + SCAN_INTERVAL} UTC. State unchanged.")
        return False
    return True


def doh_status(url_template, domain):
    """Return DNS status code (0=NOERROR, 3=NXDOMAIN, ...), or None on error."""
    url = url_template.format(domain)
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
    for _ in range(2):  # one retry
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.load(resp).get("Status")
        except Exception:
            continue
    return None


def scan(domains, url_template, workers=50, *, failed_domains=None):
    """Return (NXDOMAIN set, error count), optionally recording inconclusive domains."""
    nxdomain = set()
    errors = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        statuses = ex.map(lambda d: doh_status(url_template, d), domains)
        for domain, status in zip(domains, statuses):
            # Only integer NOERROR (including NODATA) and NXDOMAIN are conclusive.
            if type(status) is not int or status not in (0, 3):
                errors += 1
                if failed_domains is not None:
                    failed_domains.add(domain)
            elif status == 3:
                nxdomain.add(domain)
    return nxdomain, errors


def confirm_nxdomain(domains):
    """Cross-check only remaining candidates; validate each pass before continuing."""
    candidates = domains
    failed = set()
    for number, (name, url) in enumerate(RESOLVERS, 1):
        if not candidates:
            break
        queried = len(candidates)
        nx, errors = scan(sorted(candidates), url, failed_domains=failed)
        nx_ratio = len(nx) / queried
        err_ratio = errors / queried
        print(f"pass {number} ({name}): {len(nx)}/{queried} NXDOMAIN ({nx_ratio:.1%}), "
              f"{errors} errors ({err_ratio:.1%})")
        if err_ratio > MAX_ERROR_RATIO:
            sys.exit(f"ABORT: {name} error rate {errors}/{queried} exceeds "
                     f"{MAX_ERROR_RATIO:.0%}; state left untouched")
        # Later resolvers see only NXDOMAIN candidates, so even 100% is normal.
        if number == 1 and nx_ratio > MAX_NXDOMAIN_RATIO:
            sys.exit(f"ABORT: {name} NXDOMAIN rate {len(nx)}/{queried} exceeds "
                     f"{MAX_NXDOMAIN_RATIO:.0%}; state left untouched")
        candidates = nx
    return candidates, failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", default="antiad-deduped.txt",
                        help="deduplicated list to scan")
    parser.add_argument("--state", default="dead-domains.json",
                        help="streak state file to read/update")
    parser.add_argument("--limit", type=int,
                        help="scan the first N domains without writing state (N > 0)")
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive; omit it for a full scan")

    if not os.path.isfile(args.list):
        sys.exit(f"missing {args.list}")

    domains = set()
    with open(args.list, encoding="utf-8", errors="replace") as f:
        for raw in f:
            m = RE_BLOCK.match(raw.strip())
            if m:
                domains.add(m.group(1).lower())
    if not domains:
        sys.exit("no ||domain^ rules found - refusing to scan an empty list")

    data = {}
    if os.path.isfile(args.state):
        with open(args.state, encoding="utf-8") as f:
            data = json.load(f)
    today = utc_today()
    if args.limit is None and not scan_due(data, today):
        return
    old = data.get("domains", {})
    old_revived = data.get("revived", {})

    # The input is already pruned. Absence from it is not evidence of revival.
    previously_dead = {d for d, streak in old.items() if streak >= CONFIRM_STREAK}
    domains.update(previously_dead)
    if args.limit is not None:
        domains = sorted(domains)[:args.limit]
        print("Read-only sample (--limit): state will not be updated")
    print(f"scanning {len(domains)} domains")

    confirmed_this_scan, failed = confirm_nxdomain(domains)
    print(f"NXDOMAIN on all resolvers this scan: {len(confirmed_this_scan)}")
    if args.limit is not None:
        # Even an oversized sample is not a scheduled observation.
        return

    # Update streaks: confirmed domains gain one, everything else resets.
    # Reset on inconclusive answers too, but only record a revival on NOERROR.
    cutoff = (today - datetime.timedelta(days=REVIVED_KEEP_DAYS)).isoformat()
    # drop expired revived entries before adding new ones
    revived_since = {d: day for d, day in old_revived.items() if day >= cutoff}
    new = {d: old.get(d, 0) + 1 for d in confirmed_this_scan}
    reset = previously_dead - confirmed_this_scan
    new.update((d, 0) for d in reset)
    revived = reset - failed
    for d in revived:
        revived_since.setdefault(d, today.isoformat())
    # a revived domain that is NXDOMAIN again later must not keep an old
    # revival date lying around
    for d in list(revived_since):
        if d in new and new[d] > 0:
            del revived_since[d]
    confirmed = {d for d, s in new.items() if s >= CONFIRM_STREAK}
    print(f"streak>=1: {len(confirmed_this_scan)}, confirmed dead (streak>={CONFIRM_STREAK}): "
          f"{len(confirmed)}, revived since last scan: {len(revived)}")

    state = {
        "updated": today.isoformat(),
        "domains": dict(sorted(new.items())),
    }
    if revived_since:
        state["revived"] = dict(sorted(revived_since.items()))
    with list_io.atomic_output(args.state) as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"wrote {args.state}")


if __name__ == "__main__":
    main()
