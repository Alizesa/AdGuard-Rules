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
  longtail-new.txt     unknown-owner domains first seen after the bootstrap
                       date (--bootstrap-date, default 2026-08-12) - likely
                       active; monotonic, so a domain never falls out of this
                       bucket as it ages
  longtail-warm.txt    legacy unknown-owner domains with a positive signal:
                       >= 5 rules under one root, root or brand seen in core,
                       an ad/tracking token in the name, or covered by a
                       public blocklist (--public-list, e.g. OISD small,
                       HaGeZi multi)
  longtail-cold.txt    the rest: legacy unknown-owner domains with no signal

Suggested minimal setup: core + longtail-new + longtail-warm. Add
longtail-cold only if ads still slip through.

Parent merging is DISABLED by default (--merge-threshold 0): the refined
files are an exact partition of the original rules, so subscribing to all
of them equals the original subscription. An optional compact mode
(--merge-threshold N) collapses >= N subdomain rules under one root into a
single parent rule, but only for roots classified as sdk/tracking (never
for unknown-owner, big-platform, CDN or attribution roots), because
collapsing a shared root would block the whole domain.

First-seen state (first-seen.json) is maintained here: new domains get
today's date, vanished domains are dropped (if one returns, it counts as
new again). The file is only rewritten when the domain set changes, so
unchanged runs do not create churn commits. Bootstrap from git history
once with:
    python scripts/build_refined.py --bootstrap
(requires full history: actions/checkout with fetch-depth: 0)

Usage:
    python scripts/build_refined.py [--list antiad-deduped.txt]
                                    [--state first-seen.json]
                                    [--outdir refined]
                                    [--bootstrap-date 2026-08-12]
                                    [--public-list lists/oisd-small.txt]
                                    [--merge-threshold 0]
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

if __package__:
    from . import list_io
    from .classify import MERGE_EXCLUSIONS, classify, registrable
else:
    import list_io
    from classify import MERGE_EXCLUSIONS, classify, registrable

RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")

FILES = {
    "core": "identifiable rules (SDK/attribution/tracking/web/big-platform/CDN) + exceptions",
    "longtail-new": "unknown-owner domains first seen after the bootstrap date (likely active)",
    "longtail-warm": "legacy unknown-owner domains with a positive signal (shared root, brand in core, ad/tracking token, or public blocklist)",
    "longtail-cold": "remaining legacy unknown-owner domains with no positive signal",
}

# --- warm/cold signals for legacy domains -----------------------------------
WARM_ROOT_MIN = 5  # >= N rules under one registrable root
WARM_TOKEN_RE = re.compile(
    r"(^|[.\-])(ad|ads|adv|adserver|adservice|adnetwork|adsdk|adunion|"
    r"adplatform|ssp|dsp|adx|adexchange|advertising|advertisement|"
    r"analytics|tracking|tracker|stat|stats|statistic|statistics|tongji|"
    r"telemetry|metrics|metric|beacon|collector|collect|applog|log|logs|"
    r"report|reporting|monitor|monitoring|click|clicks|event|events|pixel|"
    r"imp|impression|trace|tracing|apm|crash|rum|view|views|exposure)"
    r"([.\-]|$)")


def load_public_domains(paths):
    """Load ||domain^ rules from extra blocklists (used as a warm signal)."""
    domains = set()
    for path in paths:
        if not os.path.isfile(path):
            print(f"WARNING: public list {path} missing - skipped")
            continue
        count = 0
        with open(path, encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith(("!", "#", "[", "@@")):
                    continue
                m = re.match(r"^\|\|([a-z0-9.\-]+)\^?(\$.*)?$", line)
                if m:
                    domains.add(m.group(1).lower())
                    count += 1
        if not count:
            sys.exit(f"ERROR: public list {path} has no usable domains - check the download")
        print(f"public list {path}: {count} domains")
    return domains


def is_covered(domain, block_set):
    """True if domain or any parent is in block_set."""
    parts = domain.split(".")
    return any(".".join(parts[i:]) in block_set for i in range(len(parts)))


def split_legacy(legacy, core, public):
    """Split legacy domains into (warm, cold) by deterministic signals."""
    roots = defaultdict(int)
    for d in legacy:
        roots[registrable(d)] += 1
    core_roots = {registrable(d) for d in core}
    core_brands = {registrable(d).split(".")[0] for d in core}
    warm, cold = [], []
    for d in legacy:
        root = registrable(d)
        brand = root.split(".")[0]
        if (roots[root] >= WARM_ROOT_MIN
                or root in core_roots
                or brand in core_brands
                or WARM_TOKEN_RE.search(d)
                or is_covered(d, public)):
            warm.append(d)
        else:
            cold.append(d)
    return sorted(warm), sorted(cold)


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
    bootstrap_day = out[0].split()[1]
    write_state(state_path, first_seen, bootstrap=bootstrap_day)
    print(f"bootstrapped {len(first_seen)} first-seen dates "
          f"from {len(out)} commits ({bootstrap_day} .. {out[-1].split()[1]})")


def write_state(state_path, domains, updated=None, bootstrap=None):
    """Write first-seen state; skip the write when the domain map is unchanged."""
    if os.path.isfile(state_path):
        try:
            with open(state_path, encoding="utf-8") as f:
                data = json.load(f)
            if bootstrap is None:
                bootstrap = data.get("bootstrap")
            if data.get("domains", {}) == domains and data.get("bootstrap") == bootstrap:
                return False
        except ValueError:
            pass
    updated = updated or datetime.date.today().isoformat()
    with list_io.atomic_output(state_path) as f:
        f.write('{\n "updated": "%s",\n' % updated)
        if bootstrap:
            f.write(' "bootstrap": "%s",\n' % bootstrap)
        f.write(' "domains": {\n')
        items = sorted(domains.items())
        for i, (d, day) in enumerate(items):
            comma = "," if i < len(items) - 1 else ""
            f.write(f'  "{d}": "{day}"{comma}\n')
        f.write(" }\n}\n")
    return True


def merge_parents(domains, threshold):
    """Collapse >=threshold sibling subdomain rules into the parent rule.

    Disabled when threshold <= 0. Only roots classified as sdk/tracking are
    eligible; unknown-owner, big-platform, CDN and attribution roots are
    never merged because blocking the whole root would overblock.
    """
    if threshold <= 0:
        return sorted(domains), 0, 0
    by_root = defaultdict(list)
    for d in domains:
        by_root[registrable(d)].append(d)
    kept, merged_roots, saved = [], 0, 0
    for root, members in by_root.items():
        subdomains = [d for d in members if d != root]
        if (len(subdomains) >= threshold and root not in MERGE_EXCLUSIONS
                and root not in members
                and classify(root) in ("sdk", "tracking")):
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
    parser.add_argument("--bootstrap-date", default=None,
                        help="date (YYYY-MM-DD) before which first-seen dates are "
                             "unknown; unknown-owner domains first seen after it "
                             "go to longtail-new. Default: the bootstrap date "
                             "recorded in first-seen.json, else 2026-08-12")
    parser.add_argument("--public-list", action="append", default=None,
                        help="extra blocklist used as a warm signal for legacy "
                             "domains (repeatable; default: lists/oisd-small.txt "
                             "and lists/hagezi-multi.txt if present)")
    parser.add_argument("--merge-threshold", type=int, default=0,
                        help="compact mode: collapse >= N subdomains into the "
                             "parent rule (only sdk/tracking roots); 0 = off")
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
    src_version, src_updated = None, None
    for raw in list_io.read_counted_lines(args.list):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("!"):
            m = re.match(r"^! Version:\s*(\S+)", line)
            if m and src_version is None:
                src_version = m.group(1)
            m = re.match(r"^! TimeUpdated:\s*(\S+)", line)
            if m and src_updated is None:
                src_updated = m.group(1)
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
    bootstrap = None
    if os.path.isfile(args.state):
        with open(args.state, encoding="utf-8") as f:
            data = json.load(f)
            state = data.get("domains", {})
            bootstrap = data.get("bootstrap")
    else:
        print("WARNING: no first-seen state - run --bootstrap once, "
              "otherwise everything counts as new today")
    new_state = {}
    for d in domains:
        new_state[d] = state.get(d, today.isoformat())
    if args.bootstrap_date:
        bootstrap = args.bootstrap_date
    if not bootstrap:
        # fallback for state files written before "bootstrap" was recorded
        bootstrap = min(new_state.values()) if new_state else today.isoformat()
    added = sum(1 for d in domains if d not in state)
    print(f"bootstrap date: {bootstrap} (unknown-owner domains first seen "
          f"after it go to longtail-new)")

    # --- partition -----------------------------------------------------------
    buckets = {"core": [], "longtail-new": [], "longtail-legacy": []}
    for d in domains:
        cat = classify(d)
        if cat != "unknown":
            buckets["core"].append(d)
        elif new_state[d] > bootstrap:
            buckets["longtail-new"].append(d)
        else:
            buckets["longtail-legacy"].append(d)

    public_paths = args.public_list
    if public_paths is None:
        public_paths = [p for p in ("lists/oisd-small.txt", "lists/hagezi-multi.txt")
                        if os.path.isfile(p)]
    public = load_public_domains(public_paths)
    warm, cold = split_legacy(buckets.pop("longtail-legacy"), buckets["core"], public)
    buckets["longtail-warm"] = warm
    buckets["longtail-cold"] = cold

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
        version = src_version or f"{today:%Y%m%d}"
        time_updated = src_updated or f"{today.isoformat()}T00:00:00+00:00"
        lines = [
            f"! Title: anti-AD refined - {name}",
            f"! Description: {desc}. Split from antiad-deduped.txt; "
            f"the original subscription is unchanged.",
            f"! Version: {version}",
            f"! TimeUpdated: {time_updated}",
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
        with list_io.atomic_output(path) as f:
            f.write("\n".join(lines) + "\n")
        print(f"{name}: {len(members)} rules -> {len(merged)} after merging "
              f"({roots} roots, saved {saved})"
              + (f" + {len(extra)} preserved lines" if extra else ""))

    # Don't discard history until all inputs and the partition have passed checks.
    changed = write_state(args.state, new_state, bootstrap=bootstrap)
    print(f"first-seen: {added} new domains today, state holds {len(new_state)}"
          + ("" if changed else " (unchanged, state not rewritten)"))


if __name__ == "__main__":
    main()
