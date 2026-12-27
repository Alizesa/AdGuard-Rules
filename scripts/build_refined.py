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
                       date (--bootstrap-date or state file) - likely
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

First-seen dates mark the start of each domain's current uninterrupted
presence. Both daily builds and Git replay drop vanished domains and date
returns as new (UTC). Use --bootstrap-if-needed to initialize or migrate
state from full history before applying the working copy. Use --bootstrap
to rebuild only the committed state and exit. Replay requires a full clone
(actions/checkout with fetch-depth: 0).

Usage:
    python scripts/build_refined.py [--list antiad-deduped.txt]
                                    [--state first-seen.json]
                                    [--outdir refined]
                                    [--bootstrap | --bootstrap-if-needed]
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
from pathlib import Path

if __package__:
    from . import list_io
    from .classify import MERGE_EXCLUSIONS, classify, registrable
else:
    import list_io
    from classify import MERGE_EXCLUSIONS, classify, registrable

RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")
# Unversioned bootstraps kept the earliest appearance, even across gaps.
HISTORY_VERSION = 2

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


def utc_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def next_first_seen(previous, domains, day):
    """Only uninterrupted membership carries a date into the next snapshot."""
    return {domain: previous.get(domain, day) for domain in domains}


def bootstrap_state(list_path, state_path=None):
    """Replay committed snapshots; builds defer writing until partitioning succeeds."""
    path = Path(list_path).resolve()

    def git(*args):
        result = subprocess.run(["git", *args], cwd=path.parent, check=True,
                                stdout=subprocess.PIPE)
        return result.stdout.decode("utf-8-sig")

    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        sys.exit("cannot rebuild first-seen dates from shallow history; use fetch-depth: 0")
    # Follow the published branch, not intermediate snapshots on merged branches.
    commits = git("log", "--reverse", "--first-parent", "--format=%H %at",
                  "--", path.name).splitlines()
    if not commits:
        sys.exit(f"no git history for {list_path}")
    first_seen = {}
    bootstrap_day = updated = None
    for entry in commits:
        sha, timestamp = entry.split()
        instant = datetime.datetime.fromtimestamp(int(timestamp), datetime.timezone.utc)
        day = instant.date().isoformat()
        bootstrap_day = bootstrap_day or day
        lines = git("show", f"{sha}:./{path.name}").splitlines()
        source = f"{sha[:12]}:{path.name}"
        list_io.validate_rule_count(source, lines)
        domains = {m[1] for raw in lines if (m := RE_BLOCK.match(raw.strip()))}
        if not domains:
            sys.exit(f"{source}: no ||domain^ rules found - refusing to rebuild first-seen dates")
        if domains != first_seen.keys():
            first_seen = next_first_seen(first_seen, domains, day)
            updated = day
    data = {"domains": first_seen, "updated": updated, "bootstrap": bootstrap_day,
            "history_version": HISTORY_VERSION}
    if state_path is not None:
        write_state(state_path, **data)
    print(f"bootstrapped {len(first_seen)} first-seen dates "
          f"from {len(commits)} commits ({bootstrap_day} .. {day})")
    return data


def write_state(state_path, domains, updated=None, bootstrap=None, history_version=None):
    """Skip unchanged state, but persist a completed history migration once."""
    if os.path.isfile(state_path):
        try:
            with open(state_path, encoding="utf-8") as f:
                data = json.load(f)
            if bootstrap is None:
                bootstrap = data.get("bootstrap")
            if (data.get("domains", {}) == domains and data.get("bootstrap") == bootstrap
                    and data.get("history_version") == history_version):
                return False
        except ValueError:
            pass
    updated = updated or utc_today().isoformat()
    with list_io.atomic_output(state_path) as f:
        f.write('{\n "updated": "%s",\n' % updated)
        if bootstrap:
            f.write(' "bootstrap": "%s",\n' % bootstrap)
        if history_version is not None:
            f.write(' "history_version": %s,\n' % json.dumps(history_version))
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
                             "recorded in first-seen.json, else the earliest active date")
    parser.add_argument("--public-list", action="append", default=None,
                        help="extra blocklist used as a warm signal for legacy "
                             "domains (repeatable; default: lists/oisd-small.txt "
                             "and lists/hagezi-multi.txt if present)")
    parser.add_argument("--merge-threshold", type=int, default=0,
                        help="compact mode: collapse >= N subdomains into the "
                             "parent rule (only sdk/tracking roots); 0 = off")
    history = parser.add_mutually_exclusive_group()
    history.add_argument("--bootstrap", action="store_true",
                         help="rebuild first-seen state from Git history, then exit")
    history.add_argument("--bootstrap-if-needed", action="store_true",
                         help="replay Git history for missing or legacy state, then build")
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
    today = utc_today()
    data = {}
    if os.path.isfile(args.state):
        with open(args.state, encoding="utf-8") as f:
            data = json.load(f)
    # Keep an explicitly configured cutoff when upgrading an existing state file.
    bootstrap = args.bootstrap_date or data.get("bootstrap")
    if args.bootstrap_if_needed and data.get("history_version") != HISTORY_VERSION:
        data = bootstrap_state(args.list)
        bootstrap = bootstrap or data["bootstrap"]
    elif not data:
        print("WARNING: no first-seen state - using today for all domains; "
              "run with --bootstrap-if-needed to recover history")
    state = data.get("domains", {})
    new_state = next_first_seen(state, domains, today.isoformat())
    if not bootstrap:
        # fallback for state files written before "bootstrap" was recorded
        bootstrap = min(new_state.values())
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
    updated = data.get("updated") if new_state == state else today.isoformat()
    changed = write_state(args.state, new_state, updated=updated, bootstrap=bootstrap,
                          history_version=data.get("history_version"))
    print(f"first-seen: {added} new domains today, state holds {len(new_state)}"
          + ("" if changed else " (unchanged, state not rewritten)"))


if __name__ == "__main__":
    main()
