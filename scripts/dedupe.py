#!/usr/bin/env python3
"""
Deduplicate the anti-AD list against AdGuard's official filters.

Only unmodified `||domain^` rules from anti-AD are candidates for removal.
A rule is redundant if the enabled AdGuard filters block that domain
unconditionally and no active exception targets it or an ancestor.

Conservative on purpose:
  * resolve `$badfilter` against full rules within each engine (web or DNS)
    before reducing the remaining rules to domains,
  * blocking rules with modifiers (`$third-party`, `$domain=`, ...) are never
    treated as coverage - a modifier may narrow the scope,
  * a parent-domain cover (`||example.com^` covers `sub.example.com`) is only
    applied when no `@@||` exception, even with a path or modifiers, targets
    the domain or any of its parents,
  * other anti-AD rules (including `@@` exceptions and wildcards) are kept
    verbatim. The output gets a new header.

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
PRUNED_HEADER = "! Dead domains pruned:"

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

# Official filters also have bare `||domain` blocks. Keep the optional ^ in
# the rule key: only a sole $badfilter on the same rule can cancel coverage.
RE_OFFICIAL_BLOCK = re.compile(r"^(\|\|([a-z0-9.\-]+)\^?)(\$badfilter)?$")
RE_ALLOW_HOST = re.compile(r"^@@\|\|([a-z0-9.\-]+)")


def previous_unpruned_count(path):
    """Restore the previous build's baseline from its payload and actual removals."""
    with open(path, encoding="utf-8-sig") as f:
        lines = f.readlines()
    total = list_io.count_rules(lines)
    # No header before the first pruning, or whenever nothing was pruned.
    headers = [s for s in map(str.strip, lines) if s.startswith(PRUNED_HEADER)]
    if not headers:
        return total
    match = re.fullmatch(r"([0-9]+)(?:\s+\(.*\))?", headers[0][len(PRUNED_HEADER):].strip())
    if len(headers) != 1 or not match:
        sys.exit(f"ERROR: {path}: invalid or duplicate '{PRUNED_HEADER}' header")
    return total + int(match[1])


def check_output_size(path, total, allow_large_drop):
    """Compare deduplicated counts before dead-domain pruning in both builds."""
    if not os.path.isfile(path):
        return
    previous = previous_unpruned_count(path)
    print(f"deduplicated rules before dead-domain pruning: {previous} -> {total}")
    if total * 100 < previous * (100 - MAX_DROP_PERCENT):
        message = (f"{path} before dead-domain pruning: {previous} -> {total} rules, a drop of "
                   f"{1 - total / previous:.1%} (limit: {MAX_DROP_PERCENT}%)")
        if not allow_large_drop:
            sys.exit(f"ABORT: {message}. Check the upstream lists and filters before "
                     "retrying with --allow-large-drop.")
        print(f"WARNING: explicitly approved large drop: {message}")


def split_rule(line):
    """Split at the first unescaped '$', then unescaped commas, keeping escapes."""
    parts = []
    start = 0
    # Consume backslash pairs together so an escaped separator stays literal.
    for match in re.finditer(r"\\.|[$,]", line):
        if match[0] == ("," if parts else "$"):
            parts.append(line[start:match.start()])
            start = match.end()
    parts.append(line[start:])
    return parts


def exception_keys(pattern, modifiers):
    """Keep exact rule text, except that positive $domain sites cancel separately."""
    if not modifiers:
        yield pattern
        return
    for i, modifier in enumerate(modifiers):
        if not modifier.startswith("domain=") or "|" not in modifier:
            continue
        sites = modifier[len("domain="):].split("|")
        # Exclusions, wildcard TLDs and more complex expressions need an exact match.
        if all(re.fullmatch(r"[a-zA-Z0-9.\-]+", site) for site in sites):
            for site in sites:
                scoped = modifiers[:i] + ["domain=" + site] + modifiers[i + 1:]
                yield pattern + "$" + ",".join(scoped)
            return
    yield pattern + "$" + ",".join(modifiers)


class AdGuardRules:
    """Full rule identities for one engine; cancellation can cross filter files."""

    def __init__(self):
        self.blocks = {}
        self.exceptions = {}
        self.disabled = set()

    def update(self, other):
        self.blocks.update(other.blocks)
        self.exceptions.update(other.exceptions)
        self.disabled.update(other.disabled)

    def domains(self):
        """Project only active rules onto domains, including narrow exceptions."""
        return ({d for rule, d in self.blocks.items() if rule not in self.disabled},
                {d for rule, d in self.exceptions.items() if rule not in self.disabled})


def load_adguard_filter(path, *, engine=None):
    """Return this file's active domains and optionally collect its raw rules.

    Check each download in isolation, but defer final coverage to the engine:
    another filter may contain either the target or its cancellation.
    """
    rules = AdGuardRules()
    with open(path, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if m := RE_OFFICIAL_BLOCK.match(line):
                rule, domain, cancelled = m.groups()
                if cancelled:
                    rules.disabled.add(rule)
                else:
                    rules.blocks[rule] = domain
            elif m := RE_ALLOW_HOST.match(line):
                pattern, *modifiers = split_rule(line)
                if "badfilter" in modifiers:
                    modifiers.remove("badfilter")
                    rules.disabled.update(exception_keys(pattern, modifiers))
                else:
                    for key in exception_keys(pattern, modifiers):
                        rules.exceptions[key] = m[1]
    if engine is not None:
        engine.update(rules)
    return rules.domains()


def load_adguard_filters(lists_dir):
    web, dns = AdGuardRules(), AdGuardRules()
    for fid, fname in ADGUARD_FILTERS:
        path = os.path.join(lists_dir, f"adguard_{fid}.txt")
        if not os.path.isfile(path):
            sys.exit(f"missing {path} (is the workflow up to date?)")
        engine = dns if fid == 15 else web
        blocks, exceptions = load_adguard_filter(path, engine=engine)
        print(f"  [{fid:>3}] {fname:<34} blocks={len(blocks):>7} exceptions={len(exceptions):>5}")
        if not blocks:
            sys.exit(f"ERROR: filter {fid} ({fname}) parsed to 0 block rules - "
                     "check the download before publishing")
    web_blocks, web_exceptions = web.domains()
    dns_blocks, dns_exceptions = dns.domains()
    return web_blocks | dns_blocks, web_exceptions | dns_exceptions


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
                             "in deduplicated rules before pruning; input checks are still mandatory")
    parser.add_argument("--dead-file", default="dead-domains.json",
                        help="dead-domain streak state from prune_dead.py; "
                             "domains with streak >= 2 are excluded "
                             "(missing file = no pruning)")
    args = parser.parse_args()

    antiad_path = os.path.join(args.lists_dir, "anti-ad.txt")
    if not os.path.isfile(antiad_path):
        sys.exit(f"missing {antiad_path}")

    # --- parse AdGuard filters ------------------------------------------------
    all_blocks, all_exceptions = load_adguard_filters(args.lists_dir)
    use_parent = not args.no_parent
    print(f"coverage: {len(all_blocks)} domains, {len(all_exceptions)} exception hosts, "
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
        m = list_io.PLAIN_BLOCK.match(line)
        if m:
            block_rules.append((m[1], raw.rstrip("\n")))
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
        # Only count a dead domain if it would otherwise reach the subscription.
        if is_blocked_by_adguard(domain, all_blocks, all_exceptions, use_parent):
            removed += 1
        elif domain in dead:
            pruned += 1
        else:
            kept.append(original)

    # Never publish an empty blocklist, even with an approved upstream drop.
    if not kept:
        sys.exit("ERROR: no blocking rules left after deduplication and pruning")
    total = len(preserved) + len(kept)
    check_output_size(args.output, total + pruned, args.allow_large_drop)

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
        f"{PRUNED_HEADER} {pruned} (NXDOMAIN on 3 resolvers in 2 "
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
