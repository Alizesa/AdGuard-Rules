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
  * that repeats in two consecutive weekly scans (streak >= 2).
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

Safety guards: if the first-pass NXDOMAIN ratio exceeds 40% or the error
ratio exceeds 20%, the scan aborts without touching state - that pattern
means a resolver/network outage, not a mass extinction of ad domains.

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

RESOLVERS = [
    ("google", "https://dns.google/resolve?name={}&type=A"),
    ("cloudflare", "https://cloudflare-dns.com/dns-query?name={}&type=A"),
    ("alidns", "https://dns.alidns.com/resolve?name={}&type=A"),
]

RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")
CONFIRM_STREAK = 2
MAX_NXDOMAIN_RATIO = 0.40
MAX_ERROR_RATIO = 0.20
# A revived domain (previously streak >= 2, now resolves) is remembered with
# streak 0 for this many days, then dropped from the state file.
REVIVED_KEEP_DAYS = 30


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


def scan(domains, url_template, workers=50):
    """Return (nxdomain_set, error_count) for one resolver."""
    with ThreadPoolExecutor(max_workers=workers) as ex:
        statuses = list(ex.map(lambda d: doh_status(url_template, d), domains))
    nxdomain = {d for d, s in zip(domains, statuses) if s == 3}
    errors = sum(1 for s in statuses if s is None)
    return nxdomain, errors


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
    old = data.get("domains", {})
    old_revived = data.get("revived", {})

    # The input is already pruned. Absence from it is not evidence of revival.
    previously_dead = {d for d, streak in old.items() if streak >= CONFIRM_STREAK}
    domains = sorted(domains | previously_dead)
    if args.limit is not None:
        domains = domains[:args.limit]
        print("Read-only sample (--limit): state will not be updated")
    print(f"scanning {len(domains)} domains")

    # Pass 1: Google only. Only its NXDOMAINs need cross-checking; anything
    # that resolves there is kept regardless of the other resolvers.
    candidates, errors = scan(domains, RESOLVERS[0][1])
    nx_ratio = len(candidates) / len(domains)
    err_ratio = errors / len(domains)
    print(f"pass 1 (google): {len(candidates)} NXDOMAIN ({nx_ratio:.1%}), "
          f"{errors} errors ({err_ratio:.1%})")
    if nx_ratio > MAX_NXDOMAIN_RATIO or err_ratio > MAX_ERROR_RATIO:
        sys.exit("ABORT: ratios look like a resolver/network outage, "
                 "state left untouched")

    # Pass 2: candidates must be NXDOMAIN on every other resolver too.
    confirmed_this_scan = set(candidates)
    for name, url in RESOLVERS[1:]:
        nx, err = scan(sorted(confirmed_this_scan), url)
        print(f"pass 2 ({name}): {len(nx)}/{len(confirmed_this_scan)} "
              f"still NXDOMAIN, {err} errors")
        confirmed_this_scan = nx
    print(f"NXDOMAIN on all resolvers this scan: {len(confirmed_this_scan)}")
    if args.limit is not None:
        # Even an oversized sample is not a scheduled observation.
        return

    # Update streaks: confirmed domains gain one, everything else resets.
    # Domains that were confirmed dead (streak >= 2) but are not NXDOMAIN
    # this scan get streak 0 (revived); their revival date is kept in the
    # "revived" field for REVIVED_KEEP_DAYS for visibility.
    today = datetime.date.today()
    cutoff = (today - datetime.timedelta(days=REVIVED_KEEP_DAYS)).isoformat()
    # drop expired revived entries before adding new ones
    revived_since = {d: day for d, day in old_revived.items() if day >= cutoff}
    new = {d: old.get(d, 0) + 1 for d in confirmed_this_scan}
    revived = previously_dead.intersection(domains) - confirmed_this_scan
    for d in revived:
        new[d] = 0
        revived_since.setdefault(d, today.isoformat())
    # a revived domain that is NXDOMAIN again later must not keep an old
    # revival date lying around
    for d in list(revived_since):
        if d in new and new[d] > 0:
            del revived_since[d]
    confirmed = {d for d, s in new.items() if s >= CONFIRM_STREAK}
    print(f"streak>=1: {len(new)}, confirmed dead (streak>={CONFIRM_STREAK}): "
          f"{len(confirmed)}, revived since last scan: {len(revived)}")

    state = {
        "updated": today.isoformat(),
        "domains": dict(sorted(new.items())),
    }
    if revived_since:
        state["revived"] = dict(sorted(revived_since.items()))
    with open(args.state, "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print(f"wrote {args.state}")


if __name__ == "__main__":
    main()
