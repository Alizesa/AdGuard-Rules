#!/usr/bin/env python3
"""
Deduplicate the anti-AD list against AdGuard's official filters.

anti-AD (https://anti-ad.net/adguard.txt) is essentially a domain blocklist:
every blocking rule is an unmodified `||domain^` (no modifiers, no cosmetic
rules). We therefore only have to decide, for each blocked domain, whether an
enabled AdGuard official filter already blocks that domain *unconditionally*
(no `$`-modifier restriction) and is not overridden by a whole-domain
`@@`-exception in those same filters. If so, the anti-AD rule is redundant.

Conservative on purpose:
  * rules with modifiers (`$third-party`, `$domain=`, ...) are never treated
    as coverage - a modifier may narrow the scope,
  * exception rules with modifiers are ignored too,
  * a parent-domain cover (`||example.com^` covers `sub.example.com`) is only
    applied when no whole-domain `@@`-exception targets the domain or any of
    its parents,
  * every non-`||domain^` line of anti-AD (its `@@` allow rules etc.) is kept
    verbatim, so dedup can never lose behavior anti-AD explicitly adds.

Usage:
    python scripts/dedupe.py [--lists-dir lists] [--output antiad-deduped.txt]
                             [--no-parent] [--dead-file dead-domains.json]
                             [--allow-large-drop]

Expected files inside --lists-dir:
    anti-ad.txt            <- https://anti-ad.net/adguard.txt
    adguard_2.txt          <- https://filters.adtidy.org/android/filters/2_optimized.txt
    adguard_3.txt          <- ... /3_optimized.txt
    adguard_11.txt         <- ... /11_optimized.txt
    adguard_15.txt         <- https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt
    adguard_19.txt         <- ... /19_optimized.txt
    adguard_20.txt         <- ... /20_optimized.txt
    adguard_21.txt         <- ... /21_optimized.txt
    adguard_224.txt        <- ... /224_optimized.txt
"""

import argparse
import datetime
import json
import os
import re
import sys

if __package__:
    from . import list_io
else:
    import list_io

MAX_DROP_PERCENT = 20

# AdGuard official filters this list is deduplicated against.
# Keep exactly these enabled in the AdGuard app, or the generated list may
# drop rules that would no longer be covered.
# ID 15 is the AdGuard DNS filter (App: DNS filtering -> DNS filters -> AdGuard
# DNS filter); it is only in effect while the DNS filtering module is enabled.
ADGUARD_FILTERS = [
    (2, "AdGuard Base"),
    (3, "AdGuard Tracking Protection"),
    (11, "AdGuard Mobile Ads"),
    (15, "AdGuard DNS"),
    (19, "AdGuard Popups"),
    (20, "AdGuard Mobile App Banners"),
    (21, "AdGuard Other Annoyances"),
    (224, "AdGuard Chinese"),
]

# Whole-domain rule shapes we consider as *full* coverage / exception.
# e.g. `||example.com^` / `||example.com` block the domain and all subdomains.
RE_BLOCK = re.compile(r"^\|\|([a-z0-9.\-]+)\^$")
RE_BLOCK_BARE = re.compile(r"^\|\|([a-z0-9.\-]+)$")
RE_ALLOW = re.compile(r"^@@\|\|([a-z0-9.\-]+)\^$")
RE_ALLOW_BARE = re.compile(r"^@@\|\|([a-z0-9.\-]+)$")


def read_lines(path):
    with open(path, encoding="utf-8-sig") as f:
        return f.readlines()


def check_output_size(path, total, allow_large_drop):
    """Compare actual rule counts, not header values or physical line counts."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        previous = list_io.count_rules(f)
    if total * 100 < previous * (100 - MAX_DROP_PERCENT):
        message = (f"{path}: {previous} -> {total} rules, a drop of "
                   f"{1 - total / previous:.1%} (limit: {MAX_DROP_PERCENT}%)")
        if not allow_large_drop:
            sys.exit(f"ABORT: {message}. Check the inputs and pruning state before "
                     "retrying with --allow-large-drop.")
        print(f"WARNING: explicitly approved large drop: {message}")


def load_adguard_filter(path):
    """Return (blocks, exceptions) domain sets for one AdGuard filter.

    blocks      domains blocked unconditionally (whole domain, no modifiers)
    exceptions  domains allowed by any `@@||domain` rule (with or without
                modifiers). A modified exception (e.g. `@@||d^$document`,
                `$important`, `$third-party`) still means AdGuard does *not*
                block the domain in some contexts, so it must prevent dedup
                or we could drop a rule anti-AD relies on.

    `$badfilter` rules cancel an earlier rule: `||d^$badfilter` removes `d`
    from blocks and `@@||d^$badfilter` removes `d` from exceptions.
    """
    blocks = set()
    exceptions = set()
    bad_blocks = set()
    bad_exceptions = set()
    for raw in read_lines(path):
        line = raw.strip()
        if not line or line.startswith(("!", "#", "$")):
            continue
        if line.startswith("@@"):
            m = re.match(r"^@@\|\|([a-z0-9.\-]+)", line)
            if m:
                domain = m.group(1).lower()
                if "$badfilter" in line:
                    bad_exceptions.add(domain)
                else:
                    exceptions.add(domain)
        elif line.startswith("||"):
            if "$badfilter" in line:
                m = re.match(r"^\|\|([a-z0-9.\-]+)", line)
                if m:
                    bad_blocks.add(m.group(1).lower())
                continue
            m = RE_BLOCK.match(line) or RE_BLOCK_BARE.match(line)
            if m:
                blocks.add(m.group(1).lower())
        # anything else (modifiers, regex, cosmetic, ...) -> not treated as coverage
    return blocks - bad_blocks, exceptions - bad_exceptions


def is_blocked_by_adguard(domain, blocks, exceptions, use_parent):
    """True if AdGuard already blocks `domain` unconditionally."""
    parts = domain.split(".")
    # An `@@`-exception on the domain or any parent whitelists it -> not covered.
    for i in range(len(parts)):
        if ".".join(parts[i:]) in exceptions:
            return False
    # Covered by a block on the domain itself, or (optionally) any parent.
    if domain in blocks:
        return True
    if use_parent:
        for i in range(1, len(parts)):
            if ".".join(parts[i:]) in blocks:
                return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lists-dir", default="lists", help="directory with downloaded filter files")
    parser.add_argument("--output", default="antiad-deduped.txt", help="output list path")
    parser.add_argument("--no-parent", action="store_true",
                        help="do not treat a parent-domain rule as covering subdomains")
    parser.add_argument("--allow-large-drop", action="store_true",
                        help=f"approve a verified drop of more than {MAX_DROP_PERCENT}%% "
                             "in output rules; input checks are still mandatory")
    parser.add_argument("--dead-file", default="dead-domains.json",
                        help="dead-domain streak state from prune_dead.py; "
                             "domains with streak >= 2 are excluded "
                             "(missing file = no pruning)")
    args = parser.parse_args()

    antiad_path = os.path.join(args.lists_dir, "anti-ad.txt")
    if not os.path.isfile(antiad_path):
        sys.exit(f"missing {antiad_path}")

    # --- parse AdGuard filters ------------------------------------------------
    all_blocks = set()
    all_exceptions = set()
    for fid, fname in ADGUARD_FILTERS:
        path = os.path.join(args.lists_dir, f"adguard_{fid}.txt")
        if not os.path.isfile(path):
            sys.exit(f"missing {path} (is the workflow up to date?)")
        blocks, exceptions = load_adguard_filter(path)
        all_blocks |= blocks
        all_exceptions |= exceptions
        print(f"  [{fid:>3}] {fname:<34} blocks={len(blocks):>7} exceptions={len(exceptions):>5}")
        if not blocks:
            sys.exit(f"ERROR: filter {fid} ({fname}) parsed to 0 block rules - "
                     "check the download before publishing")

    use_parent = not args.no_parent
    print(f"coverage: {len(all_blocks)} domains, {len(all_exceptions)} whole-domain exceptions, "
          f"parent-domain cover={'on' if use_parent else 'off'}")

    # --- parse anti-AD ---------------------------------------------------------
    preserved = []   # non-`||domain^` lines kept verbatim (incl. @@ allow rules)
    block_rules = []  # (domain, original_line) candidates for removal
    src_version = None
    src_updated = None
    for raw in list_io.read_counted_lines(antiad_path):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("!"):
            # carry the upstream version/update time over so the output only
            # changes when the source data actually changes (no churn commits)
            if src_version is None:
                m = re.match(r"^!Version:\s*(\S+)", line)
                if m:
                    src_version = m.group(1)
            if src_updated is None:
                m = re.match(r"^!Updated:\s*(\S+)", line)
                if m:
                    src_updated = m.group(1)
            continue  # other header/comments replaced by our own header
        m = RE_BLOCK.match(line)
        if m:
            block_rules.append((m.group(1).lower(), raw.rstrip("\n")))
        else:
            preserved.append(raw.rstrip("\n"))

    if not block_rules:
        sys.exit("ERROR: anti-AD source has no `||domain^` rules - refusing to "
                 "write an empty list (download failed?)")
    if src_version is None:
        print("WARNING: could not parse anti-AD '!Version' - fell back to run "
              "timestamp (output is no longer byte-deterministic, expect churn commits)")
    if src_updated is None:
        print("WARNING: could not parse anti-AD '!Updated' - fell back to run timestamp")

    print(f"anti-AD: {len(block_rules)} `||domain^` blocking rules, "
          f"{len(preserved)} other lines kept verbatim")

    # --- confirmed dead domains (see scripts/prune_dead.py) -------------------
    # Only domains NXDOMAIN on three resolvers in two consecutive weekly
    # scans (streak >= 2) are excluded. Missing state file = no pruning,
    # so this stays a no-op until the first two scans have run.
    dead = set()
    if os.path.isfile(args.dead_file):
        with open(args.dead_file, encoding="utf-8") as f:
            state = json.load(f).get("domains", {})
        dead = {d for d, streak in state.items() if streak >= 2}
        print(f"dead-domain state: {len(state)} tracked, "
              f"{len(dead)} confirmed dead (streak >= 2)")

    # --- remove redundant blocking rules --------------------------------------
    kept = []
    removed = 0
    pruned = 0
    seen = set()
    for domain, original in block_rules:
        if domain in seen:  # duplicate inside anti-AD itself
            removed += 1
            continue
        seen.add(domain)
        if domain in dead:
            pruned += 1
        elif is_blocked_by_adguard(domain, all_blocks, all_exceptions, use_parent):
            removed += 1
        else:
            kept.append(original)

    # Check the final result (including pruning) before opening the output.
    if not kept:
        sys.exit("ERROR: no blocking rules left after deduplication and pruning")
    total = len(preserved) + len(kept)
    check_output_size(args.output, total, args.allow_large_drop)

    # --- write output ----------------------------------------------------------
    now = datetime.datetime.now(datetime.timezone.utc)
    version = src_version or f"{now:%Y%m%d%H%M%S}"
    updated = src_updated or f"{now:%Y-%m-%dT%H:%M:%S+00:00}"
    lines = [
        "! Title: anti-AD (deduplicated for AdGuard)",
        "! Description: anti-AD with rules already covered by AdGuard official filters removed.",
        f"! Version: {version}",
        f"! TimeUpdated: {updated}",
        "! Expires: 1 day (update frequency)",
        "! Homepage: https://github.com/Alizesa/AdGuard-Rules",
        f"! Total lines: {total}",
        "",
        "! Source: https://anti-ad.net/adguard.txt",
        "! Deduplicated against AdGuard official filters - keep these enabled in the AdGuard app:",
    ] + [f"!   {fid}: {fname}" for fid, fname in ADGUARD_FILTERS] + ([
        f"! Dead domains pruned: {pruned} (NXDOMAIN on 3 resolvers in 2 "
        f"consecutive weekly scans, see dead-domains.json)",
    ] if pruned else []) + [
        "",
        *preserved,
        "",
        *kept,
    ]
    with list_io.atomic_output(args.output) as f:
        f.write("\n".join(lines) + "\n")

    print(f"\nkept {len(kept)} blocking + {len(preserved)} other lines = {total} total")
    print(f"removed {removed} redundant rules (out of {len(block_rules)}) = "
          f"{removed / len(block_rules) * 100:.1f}% of blocking rules")
    print(f"pruned {pruned} confirmed dead domains")
    print(f"wrote {args.output}")


if __name__ == "__main__":
    main()
