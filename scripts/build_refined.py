#!/usr/bin/env python3
"""
Build refined (split) subscriptions from the deduplicated list.

The original subscription (antiad-deduped.txt) is NOT touched. This script
reads it and partitions its rules into additional, optional subscriptions
for on-demand use - most rules are never hit on a given device, but all of
them are loaded, which costs memory and compile time in AdGuard.

Partition (precedence order, disjoint and exhaustive):
  core.txt             identifiable rules: ad SDKs, attribution, tracking,
                       website ad subdomains, big-platform subdomains,
                       CDN-hosted, plus @@ exceptions and other lines
  longtail-cheap-tld.txt
                       unknown-owner domains on cheap ad-farm gTLDs
                       (.site/.online/.space/.website, ~25% of the list)
  longtail-recent.txt  unknown-owner domains first seen upstream within
                       the last --recent-days (default 90) - likely active
  longtail-legacy.txt  the rest: long-standing unknown-owner domains

Suggested minimal setup: core + longtail-recent. Add the other two only
if ads slip through.

Parent merging: within each refined file, >= --merge-threshold subdomain
rules under one registrable root collapse into a single parent rule
(shared/big-platform roots excluded). This makes refined files slightly
broader than the original partition - a compact variant, documented in
each file header. The original subscription keeps exact rules.

First-seen state (first-seen.json) is maintained here: new domains get
today's date, vanished domains are dropped (if one returns, it counts as
recent again). Bootstrap from git history once with:
    python scripts/build_refined.py --bootstrap
(requires full history: actions/checkout with fetch-depth: 0)

Usage:
    python scripts/build_refined.py [--list antiad-deduped.txt]
                                    [--state first-seen.json]
                                    [--outdir refined]
                                    [--recent-days 90]
                                    [--merge-threshold 5]
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from classify import CHEAP_TLDS, MERGE_EXCLUSIONS, classify, registrable

RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")

FILES = {
    "core": "identifiable rules (SDK/attribution/tracking/web/big-platform/CDN) + exceptions",
    "longtail-cheap-tld": "unknown-owner domains on cheap ad-farm gTLDs (.site/.online/.space/.website)",
    "longtail-recent": "unknown-owner domains first seen upstream recently (likely active)",
    "longtail-legacy": "long-standing unknown-owner domains",
}


def bootstrap_state(list_path, state_path):
    """Rebuild first-seen dates from git history of the list file."""
    out = subprocess.run(
        ["git", "log", "--reverse", "--format=%H %ad", "--date=short",
         "--", list_path],
        capture_output=True, text=True, check=True).stdout.strip().splitlines()
    if not out:
        sys.exit(f"no git history for {list_path}")
    first_seen = {}
    for line in out:
        sha, day = line.split()
        content = subprocess.run(
            ["git", "show", f"{sha}:{list_path}"],
            capture_output=True, text=True, check=True).stdout
        for raw in content.splitlines():
            m = RE_BLOCK.match(raw.strip())
            if m and m.group(1) not in first_seen:
                first_seen[m.group(1)] = day
    write_state(state_path, first_seen)
    print(f"bootstrapped {len(first_seen)} first-seen dates "
          f"from {len(out)} commits ({out[0].split()[1]} .. {out[-1].split()[1]})")


def write_state(state_path, domains):
    with open(state_path, "w", encoding="utf-8", newline="\n") as f:
        f.write('{\n "updated": "%s",\n "domains": {\n'
                % datetime.date.today().isoformat())
        items = sorted(domains.items())
        for i, (d, day) in enumerate(items):
            comma = "," if i < len(items) - 1 else ""
            f.write(f'  "{d}": "{day}"{comma}\n')
        f.write(" }\n}\n")


def merge_parents(domains, threshold):
    """Collapse >=threshold sibling subdomain rules into the parent rule."""
    by_root = defaultdict(list)
    for d in domains:
        by_root[registrable(d)].append(d)
    kept, merged_roots, saved = [], 0, 0
    for root, members in by_root.items():
        subdomains = [d for d in members if d != root]
        if (len(subdomains) >= threshold and root not in MERGE_EXCLUSIONS
                and root not in members):
            kept.append(root)
            merged_roots += 1
            saved += len(members) - 1
        else:
            kept.extend(members)
    return sorted(kept), merged_roots, saved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", default="antiad-deduped.txt")
    parser.add_argument("--state", default="first-seen.json")
    parser.add_argument("--outdir", default="refined")
    parser.add_argument("--recent-days", type=int, default=90)
    parser.add_argument("--merge-threshold", type=int, default=5)
    parser.add_argument("--bootstrap", action="store_true",
                        help="rebuild first-seen state from git history, then exit")
    args = parser.parse_args()

    if args.bootstrap:
        bootstrap_state(args.list, args.state)
        return
    if not os.path.isfile(args.list):
        sys.exit(f"missing {args.list}")

    # --- parse the deduplicated list ---------------------------------------
    domains, preserved = [], []
    with open(args.list, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("!"):
                continue
            m = RE_BLOCK.match(line)
            if m:
                domains.append(m.group(1).lower())
            else:
                preserved.append(line)
    domains = sorted(set(domains))
    if not domains:
        sys.exit("no ||domain^ rules found - refusing to build refined lists")
    print(f"input: {len(domains)} blocking rules, {len(preserved)} other lines")

    # --- first-seen state ----------------------------------------------------
    today = datetime.date.today()
    state = {}
    if os.path.isfile(args.state):
        with open(args.state, encoding="utf-8") as f:
            state = json.load(f).get("domains", {})
    else:
        print("WARNING: no first-seen state - run --bootstrap once, "
              "otherwise everything counts as recent today")
    new_state = {}
    for d in domains:
        new_state[d] = state.get(d, today.isoformat())
    added = sum(1 for d in domains if d not in state)
    write_state(args.state, new_state)
    print(f"first-seen: {added} new domains today, state holds {len(new_state)}")

    # --- partition -----------------------------------------------------------
    recent_cutoff = today - datetime.timedelta(days=args.recent_days)
    buckets = {name: [] for name in FILES}
    for d in domains:
        cat = classify(d)
        if cat != "unknown":
            buckets["core"].append(d)
        elif d.rsplit(".", 1)[-1] in CHEAP_TLDS:
            buckets["longtail-cheap-tld"].append(d)
        elif datetime.date.fromisoformat(new_state[d]) >= recent_cutoff:
            buckets["longtail-recent"].append(d)
        else:
            buckets["longtail-legacy"].append(d)

    total_partitioned = sum(len(v) for v in buckets.values())
    if total_partitioned != len(domains):
        sys.exit(f"CONSERVATION FAILED: partitioned {total_partitioned} "
                 f"!= input {len(domains)}")

    # --- write refined files ---------------------------------------------------
    os.makedirs(args.outdir, exist_ok=True)
    for name, desc in FILES.items():
        members = buckets[name]
        merged, roots, saved = merge_parents(members, args.merge_threshold)
        extra = preserved if name == "core" else []
        lines = [
            f"! Title: anti-AD refined - {name}",
            f"! Description: {desc}. Split from antiad-deduped.txt; "
            f"the original subscription is unchanged.",
            f"! Version: {today:%Y%m%d}",
            f"! TimeUpdated: {today.isoformat()}T00:00:00+00:00",
            "! Expires: 1 day (update frequency)",
            "! Homepage: https://github.com/Alizesa/AdGuard-Rules",
            f"! Total lines: {len(merged) + len(extra)}",
        ]
        if saved:
            lines.append(
                f"! Parent-merged: {roots} roots collapsed, {saved} rules "
                f"saved (compact variant, slightly broader than original)")
        lines += ["", *extra, *([""] if extra else []),
                  *[f"||{d}^" for d in merged]]
        path = os.path.join(args.outdir, f"{name}.txt")
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        print(f"{name}: {len(members)} rules -> {len(merged)} after merging "
              f"({roots} roots, saved {saved})"
              + (f" + {len(extra)} preserved lines" if extra else ""))


if __name__ == "__main__":
    main()
