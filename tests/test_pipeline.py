import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import build_refined, dedupe, list_io, prune_dead


def run_cli(module, *args):
    with patch.object(sys, "argv", [module.__name__, *map(str, args)]), \
            redirect_stdout(io.StringIO()):
        module.main()


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "anti-ad.txt"
        self.output = self.root / "antiad-deduped.txt"
        self.dead = self.root / "dead-domains.json"
        for fid, _ in dedupe.ADGUARD_FILTERS:
            (self.root / f"adguard_{fid}.txt").write_text(
                "||covered.example^\n", encoding="utf-8")

    def write_source(self, rules):
        self.source.write_text(
            "!Version: 1\n!Updated: 2026-01-01T00:00:00+00:00\n"
            f"!Total lines: {len(rules)}\n" + "\n".join(rules) + "\n",
            encoding="utf-8")

    def assert_subscription(self, path, rules):
        """Check the inherited write_source headers and the entire payload, including duplicates."""
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertIn("! Version: 1", lines)
        self.assertIn("! TimeUpdated: 2026-01-01T00:00:00+00:00", lines)
        self.assertIn(f"! Total lines: {len(rules)}", lines)
        self.assertCountEqual([s for s in lines if s and not s.startswith("!")], rules)

    def build(self, *options):
        run_cli(dedupe, "--lists-dir", self.root, "--output", self.output,
                "--dead-file", self.dead, *options)

    def refine(self, *options):
        run_cli(build_refined, "--list", self.output,
                "--state", self.root / "first-seen.json",
                "--outdir", self.root / "refined",
                "--public-list", self.root / "adguard_2.txt", *options)

    def scan(self, *options):
        run_cli(prune_dead, "--list", self.output, "--state", self.dead, *options)
        return json.loads(self.dead.read_text(encoding="utf-8"))

    def test_pruned_domain_stays_out_until_it_resolves(self):
        target = "gone.example"
        rule = f"||{target}^"
        self.write_source([rule] + [f"||live{i}.example^" for i in range(5)])
        self.build()
        start = date(2026, 1, 4)
        with patch.object(prune_dead, "utc_today") as clock, \
                patch.object(prune_dead, "doh_status") as resolve:
            resolve.side_effect = lambda url, d: 3 if d == target else 0
            for week in range(6):
                clock.return_value = start + timedelta(weeks=week)
                resolve.reset_mock()
                state = self.scan()
                queried = [url for (url, d), _ in resolve.call_args_list if d == target]
                self.assertCountEqual(queried, [url for _, url in prune_dead.RESOLVERS])
                self.assertEqual(state["domains"][target], week + 1)
                self.assertNotIn(target, state.get("revived", {}))
                self.build()
                self.assertEqual(rule in self.output.read_text(encoding="utf-8"), week == 0)

            clock.return_value = start + timedelta(weeks=6)
            resolve.side_effect = None
            resolve.return_value = 0
            state = self.scan()
            self.assertEqual(state["domains"][target], 0)
            self.assertEqual(state["revived"][target], clock.return_value.isoformat())
            self.build()
            self.assertIn(rule, self.output.read_text(encoding="utf-8"))

    def test_revival_history_expires_and_is_cleared_on_new_nxdomain(self):
        self.output.write_text("||old.example^\n||live.example^\n||again.example^\n", encoding="utf-8")
        self.dead.write_text(json.dumps({
            "updated": "2026-01-25", "domains": {"again.example": 0},
            "revived": {"old.example": "2026-01-01", "live.example": "2026-01-03",
                        "again.example": "2026-01-25"},
        }), encoding="utf-8")
        with patch.object(prune_dead, "utc_today", return_value=date(2026, 2, 1)), \
                patch.object(prune_dead, "doh_status") as resolve:
            resolve.side_effect = lambda url, d: 3 if d == "again.example" else 0
            state = self.scan()
        self.assertEqual(state["revived"], {"live.example": "2026-01-03"})
        self.assertEqual(state["domains"], {"again.example": 1})

    def test_retries_do_not_double_count_or_postpone_next_week(self):
        self.output.write_text("||gone.example^\n||a.example^\n||b.example^\n", encoding="utf-8")
        start = date(2026, 12, 25)
        with patch.object(prune_dead, "utc_today", return_value=start) as clock, \
                patch.object(prune_dead, "doh_status") as resolve:
            resolve.side_effect = lambda url, d: 3 if d == "gone.example" else 0
            first = self.scan()
            self.assertEqual(first["domains"], {"gone.example": 1})
            before = self.dead.read_bytes()
            resolve.reset_mock()
            for days in (0, 1, 2, 6):
                clock.return_value = start + timedelta(days=days)
                self.scan()
                resolve.assert_not_called()
                self.assertEqual(self.dead.read_bytes(), before)

            clock.return_value = start + timedelta(days=7)
            state = self.scan()
            self.assertEqual(state["updated"], "2027-01-01")
            self.assertEqual(state["domains"], {"gone.example": 2})
            resolve.reset_mock()
            self.assertEqual(self.scan(), state)
            resolve.assert_not_called()

    def test_sample_can_run_inside_the_weekly_interval(self):
        self.output.write_text("||a.example^\n", encoding="utf-8")
        before = b'{"updated":"2026-01-04","domains":{"a.example":1}}\n'
        self.dead.write_bytes(before)
        with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 4)), \
                patch.object(prune_dead, "doh_status", return_value=0) as resolve:
            self.scan("--limit", 1)
            resolve.assert_called_once()
        self.assertEqual(self.dead.read_bytes(), before)

    def test_failed_weekly_scan_can_be_retried_immediately(self):
        self.output.write_text("||a.example^\n", encoding="utf-8")
        before = b'{"updated":"2026-01-04","domains":{"a.example":1}}\n'
        self.dead.write_bytes(before)
        with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 12)), \
                patch.object(prune_dead, "doh_status", side_effect=[None, 0]):
            with self.assertRaisesRegex(SystemExit, "ABORT.*google"):
                self.scan()
            self.assertEqual(self.dead.read_bytes(), before)
            self.assertEqual(self.scan(), {"updated": "2026-01-12", "domains": {}})

    def test_unreliable_previous_scan_date_cannot_advance_a_streak(self):
        self.output.write_text("||a.example^\n", encoding="utf-8")
        for metadata in ({}, {"updated": "invalid"}, {"updated": None},
                         {"updated": "20260101"}, {"updated": "2026-01-06"}):
            with self.subTest(metadata=metadata):
                before = json.dumps({**metadata, "domains": {"a.example": 1}}).encode()
                self.dead.write_bytes(before)
                with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 5)), \
                        patch.object(prune_dead, "doh_status") as resolve:
                    with self.assertRaisesRegex(SystemExit, "ABORT.*updated"):
                        self.scan()
                    resolve.assert_not_called()
                self.assertEqual(self.dead.read_bytes(), before)

    def test_unscanned_domain_is_not_revived(self):
        self.output.write_text("||a.example^\n", encoding="utf-8")
        self.dead.write_text('{"domains": {"z.example": 2}}', encoding="utf-8")
        with patch.object(prune_dead, "doh_status", return_value=0) as resolve:
            state = self.scan("--limit", 1)
            resolve.assert_called_once_with(prune_dead.RESOLVERS[0][1], "a.example")
        self.assertEqual(state["domains"]["z.example"], 2)
        self.assertNotIn("z.example", state.get("revived", {}))

    def test_sample_checks_candidates_but_never_changes_state(self):
        self.output.write_text("||a.example^\n||b.example^\n||c.example^\n", encoding="utf-8")
        before = (b'{"updated":"2026-01-04","domains":{"a.example":1,"z.example":2},'
                  b'"revived":{"old.example":"2025-01-01"}}\n')
        for limit in (3, 300):
            with self.subTest(limit=limit), patch.object(prune_dead, "doh_status") as resolve:
                self.dead.write_bytes(before)
                resolve.side_effect = lambda url, d: 3 if d == "a.example" else 0
                self.scan("--limit", limit)
                queried = [url for (url, d), _ in resolve.call_args_list if d == "a.example"]
                self.assertCountEqual(queried, [url for _, url in prune_dead.RESOLVERS])
                self.assertEqual(self.dead.read_bytes(), before)

    def test_sample_does_not_create_missing_state(self):
        self.output.write_text("||live.example^\n", encoding="utf-8")
        with patch.object(prune_dead, "doh_status", return_value=0):
            run_cli(prune_dead, "--list", self.output, "--state", self.dead, "--limit", 1)
        self.assertFalse(self.dead.exists())

    def test_nonpositive_limit_cannot_start_a_full_scan(self):
        self.output.write_text("||live.example^\n", encoding="utf-8")
        for limit in (-1, 0):
            with self.subTest(limit=limit), patch.object(prune_dead, "doh_status") as resolve:
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    run_cli(prune_dead, "--list", self.output, "--state", self.dead, "--limit", limit)
                self.assertEqual(error.exception.code, 2)
                resolve.assert_not_called()
                self.assertFalse(self.dead.exists())

    def test_empty_input_still_aborts_with_confirmed_domains(self):
        self.output.write_text("! no rules\n", encoding="utf-8")
        self.dead.write_text('{"domains": {"z.example": 2}}', encoding="utf-8")
        before = self.dead.read_bytes()
        with patch.object(prune_dead, "doh_status") as resolve:
            with self.assertRaisesRegex(SystemExit, "empty list"):
                self.scan()
            resolve.assert_not_called()
        self.assertEqual(self.dead.read_bytes(), before)

    def test_resolver_outage_aborts_before_next_pass_or_state_write(self):
        self.output.write_text("".join(f"||d{i}.example^\n" for i in range(10)), encoding="utf-8")
        before = b'{"updated":"2026-01-04","domains":{"d0.example":2,"d1.example":1}}\n'
        candidates = {f"d{i}.example" for i in range(4)}
        for index, (name, failed_url) in enumerate(prune_dead.RESOLVERS):
            for failure in (None, 2, 5):  # timeout, SERVFAIL, REFUSED
                with self.subTest(resolver=name, failure=failure):
                    self.dead.write_bytes(before)

                    def answer(url, domain):
                        if url == failed_url:
                            return failure
                        return 3 if domain in candidates else 0

                    with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 11)), \
                            patch.object(prune_dead, "doh_status", side_effect=answer) as resolve:
                        with self.assertRaisesRegex(SystemExit, f"ABORT.*{name}"):
                            self.scan()
                    self.assertEqual(self.dead.read_bytes(), before)
                    queried = {call.args[0] for call in resolve.call_args_list}
                    self.assertEqual(queried, {url for _, url in prune_dead.RESOLVERS[:index + 1]})

    def test_last_resolver_error_ratio_uses_remaining_candidates(self):
        self.output.write_text("".join(f"||d{i}.example^\n" for i in range(15)), encoding="utf-8")
        google, cloudflare, alidns = [url for _, url in prune_dead.RESOLVERS]

        def answer(url, domain):
            if url == google:
                return 3 if domain in {f"d{i}.example" for i in range(5)} else 0
            if url == cloudflare and domain == "d4.example":
                return 0
            if url == alidns and domain == "d0.example":
                return None  # 1/4 > 20%, even though 1/5 and 1/15 are not.
            return 3

        with patch.object(prune_dead, "doh_status", side_effect=answer):
            with self.assertRaisesRegex(SystemExit, "ABORT.*alidns"):
                self.scan()
        self.assertFalse(self.dead.exists())

    def test_exact_thresholds_allow_progress_without_false_revival(self):
        self.output.write_text("".join(f"||d{i}.example^\n" for i in range(15)), encoding="utf-8")
        self.dead.write_text('{"updated":"2026-01-04",'
                             '"domains":{"d0.example":2,"d1.example":1,"d5.example":2}}',
                             encoding="utf-8")
        google, cloudflare, alidns = [url for _, url in prune_dead.RESOLVERS]
        candidates = {f"d{i}.example" for i in range(6)}

        def answer(url, domain):
            if url == google:
                return 3 if domain in candidates else 0  # exactly 40% NXDOMAIN
            if url == cloudflare and domain == "d5.example":
                return 0  # genuine revival
            if url == alidns and domain == "d0.example":
                return 2  # exactly 20% errors, not evidence of revival
            return 3

        with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 11)), \
                patch.object(prune_dead, "doh_status", side_effect=answer):
            state = self.scan()
        self.assertEqual(state["domains"]["d1.example"], 2)
        self.assertEqual(state["domains"].get("d0.example", 0), 0)
        self.assertEqual(set(state["revived"]), {"d5.example"})

    def test_first_pass_excess_nxdomain_still_aborts(self):
        self.output.write_text("||d.example^\n", encoding="utf-8")
        with patch.object(prune_dead, "doh_status", return_value=3) as resolve:
            with self.assertRaisesRegex(SystemExit, "ABORT.*google"):
                self.scan()
            resolve.assert_called_once()
        self.assertFalse(self.dead.exists())

    def test_invalid_dns_status_is_an_error_not_a_valid_answer(self):
        answers = dict(enumerate([0, 3, None, 2, 5, "0", "3", False, 3.0]))
        with patch.object(prune_dead, "doh_status", side_effect=lambda url, d: answers[d]):
            nx, errors = prune_dead.scan(list(answers), "unused")
        self.assertEqual(nx, {1})
        self.assertEqual(errors, 7)

    def test_failed_state_write_keeps_previous_scan(self):
        self.output.write_text("||live.example^\n", encoding="utf-8")
        before = b'{"updated":"2026-01-04","domains":{"live.example":1}}\n'
        self.dead.write_bytes(before)
        with patch.object(prune_dead, "utc_today", return_value=date(2026, 1, 11)), \
                patch.object(prune_dead, "doh_status", return_value=0), \
                patch.object(prune_dead.json, "dump", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.scan()
        self.assertEqual(self.dead.read_bytes(), before)

    def test_bad_source_count_cannot_replace_last_good_output(self):
        self.write_source(["||good.example^"])
        self.build()
        before = self.output.read_bytes()
        for header in ("!Total lines: 99103", "", "!Total lines: invalid",
                       "!Total lines: 1\n!Total lines: 1"):
            with self.subTest(header=header):
                self.source.write_text(header + "\n||partial.example^\n", encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "Total lines"):
                    self.build()
                self.assertEqual(self.output.read_bytes(), before)

    def test_count_includes_exceptions_wildcards_and_duplicates_before_dedupe(self):
        self.source.write_text(
            "\ufeff!Total lines: 5\n! comment\n\n@@||ok.example^\n||ad*.example^\n"
            "||a.example^\n||a.example^\n||covered.example^\n", encoding="utf-8")
        self.build()
        self.assertIn("! Total lines: 3\n", self.output.read_text(encoding="utf-8"))
        self.refine()
        first = json.loads((self.root / "first-seen.json").read_text(encoding="utf-8"))
        self.assertEqual(set(first["domains"]), {"a.example"})

    def test_first_bulk_prune_after_two_scans_needs_no_approval(self):
        rules = [f"||d{i}.example^" for i in range(10)]
        self.write_source(rules)
        self.build()
        candidates = {"d0.example", "d1.example", "d2.example"}
        with patch.object(prune_dead, "utc_today") as clock, \
                patch.object(prune_dead, "doh_status") as resolve:
            resolve.side_effect = lambda url, d: 3 if d in candidates else 0
            clock.return_value = date(2026, 12, 25)
            self.scan()
            self.build()
            self.assert_subscription(self.output, rules)
            clock.return_value = date(2027, 1, 3)
            self.scan()
        self.build()  # First pruning removes 30%, but the unpruned list is unchanged.
        self.assert_subscription(self.output, rules[3:])
        before = self.output.read_bytes()
        self.assertIn(b"! Dead domains pruned: 3 ", before)
        self.build()
        self.assertEqual(self.output.read_bytes(), before)

    def test_drop_guard_compares_both_builds_before_pruning(self):
        rules = [f"||d{i}.example^" for i in range(10)]
        self.dead.write_text('{"domains":{"d0.example":2,"d1.example":2,"d2.example":2}}',
                             encoding="utf-8")
        self.write_source(rules)
        self.build()
        self.assert_subscription(self.output, rules[3:])
        self.write_source(rules[:8])
        self.build()  # 10 -> 8 is allowed even though the published count falls from 7 to 5.
        self.assert_subscription(self.output, rules[3:8])
        before = self.output.read_bytes()
        self.write_source(rules[2:8])  # Two previously pruned domains disappear upstream.
        with self.assertRaisesRegex(SystemExit, "8 -> 6.*--allow-large-drop"):
            self.build()  # Same 5 published rules, but the pre-pruning drop is 25%.
        self.assertEqual(self.output.read_bytes(), before)
        self.build("--allow-large-drop")
        self.assert_subscription(self.output, rules[3:8])
        self.assertIn(b"! Dead domains pruned: 1 ", self.output.read_bytes())

    def test_pruning_cannot_mask_new_official_coverage_or_count_duplicates(self):
        rules = [f"||d{i}.example^" for i in range(10)]
        self.write_source(rules)
        self.build()
        before = self.output.read_bytes()
        (self.root / "adguard_2.txt").write_text("\n".join(rules[:3]), encoding="utf-8")
        self.write_source(rules + [rules[3]])
        self.dead.write_text(json.dumps({"domains": {"d0.example": 2, "d3.example": 2,
                                                     "absent.example": 2}}), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "10 -> 7.*--allow-large-drop"):
            self.build()
        self.assertEqual(self.output.read_bytes(), before)
        self.build("--allow-large-drop")
        self.assert_subscription(self.output, rules[4:])
        self.assertIn(b"! Dead domains pruned: 1 ", self.output.read_bytes())

    def test_invalid_previous_pruning_count_cannot_weaken_drop_guard(self):
        self.write_source(["||live.example^"])
        self.build()
        original = self.output.read_bytes()
        for header in (b"! Dead domains pruned: unknown\n", b"! Dead domains pruned: 2\n" * 2):
            with self.subTest(header=header):
                self.output.write_bytes(header + original)
                with self.assertRaisesRegex(SystemExit, "Dead domains pruned"):
                    self.build()
                self.assertEqual(self.output.read_bytes(), header + original)

    def test_confirmation_cannot_bypass_source_or_empty_result_checks(self):
        self.source.write_text("!Total lines: 99103\n||one.example^\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "Total lines"):
            self.build("--allow-large-drop")
        self.write_source(["||covered.example^", "@@||allowed.example^"])
        with self.assertRaisesRegex(SystemExit, "no blocking rules"):
            self.build("--allow-large-drop")
        self.assertFalse(self.output.exists())
        self.write_source(["||gone.example^", "@@||allowed.example^"])
        self.dead.write_text('{"domains":{"gone.example":2}}', encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "no blocking rules"):
            self.build("--allow-large-drop")
        self.assertFalse(self.output.exists())

    def test_invalid_official_filter_stops_generation(self):
        self.write_source(["||one.example^"])
        (self.root / "adguard_15.txt").write_text("<html>Unavailable</html>", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "filter 15"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_fully_cancelled_download_still_fails_validation(self):
        self.write_source(["||live.example^"])
        (self.root / "adguard_3.txt").write_text(
            "||covered.example^\n||covered.example^$badfilter\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "filter 3 .*0 block rules"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_parent_coverage_respects_label_boundaries_and_no_parent(self):
        child = "||deep.sub.covered.example^"
        other = "||notcovered.example^"
        self.write_source(["||covered.example^", child, other])
        self.build()
        self.assert_subscription(self.output, [other])
        self.build("--no-parent")
        self.assert_subscription(self.output, [child, other])

    def test_ancestor_exceptions_and_conditional_blocks_prevent_removal(self):
        (self.root / "adguard_2.txt").write_text(
            "||exact.safe.covered.example^\n||narrow.example^$third-party\n"
            "||local.example^$domain=site.example\n", encoding="utf-8")
        (self.root / "adguard_3.txt").write_text(
            "||covered.example^\n@@||safe.covered.example/path$document\n", encoding="utf-8")
        kept = ["||exact.safe.covered.example^", "||sub.safe.covered.example^",
                "||narrow.example^", "||sub.local.example^"]
        self.write_source(kept + ["||other.covered.example^"])
        self.build()
        self.assert_subscription(self.output, kept)

    def test_cross_filter_badfilter_is_order_independent(self):
        self.write_source(["||sub.ads.example^", "||other.example^", "||live.example^"])
        block = "||ads.example^\n||other.example^\n@@||other.example^$document\n"
        cancel = "||ads.example^$badfilter\n@@||other.example^$document,badfilter\n"
        for first, second in ((block, cancel), (cancel, block)):
            with self.subTest(first=first):
                for fid, rules in ((2, first), (3, second)):
                    (self.root / f"adguard_{fid}.txt").write_text(
                        "||covered.example^\n" + rules, encoding="utf-8")
                self.build()
                actual = self.output.read_text(encoding="utf-8").splitlines()
                self.assertIn("||sub.ads.example^", actual)
                self.assertNotIn("||other.example^", actual)

    def test_web_and_dns_cancellations_are_independent(self):
        self.write_source(["||web.example^", "||dns.example^", "||live.example^"])
        (self.root / "adguard_2.txt").write_text(
            "||web.example^\n||dns.example^$badfilter\n", encoding="utf-8")
        (self.root / "adguard_15.txt").write_text(
            "||dns.example^\n||web.example^$badfilter\n", encoding="utf-8")
        self.build()
        actual = self.output.read_text(encoding="utf-8").splitlines()
        self.assertIn("||live.example^", actual)
        self.assertNotIn("||web.example^", actual)
        self.assertNotIn("||dns.example^", actual)

    def test_default_split_is_an_exact_repeatable_partition_with_source_headers(self):
        # Seed legacy dates on the cutoff, then introduce both known and unknown hosts.
        warm, cold = "||pixel.old.example^", "||plain.example^"
        self.write_source([warm, cold])
        self.build()
        with patch.object(build_refined, "utc_today", return_value=date(2026, 1, 1)):
            self.refine()

        expected = {
            "core.txt": ["@@||allow.example^", "||wild*.example^", "||other.example^$image",
                         "||ads.site.example^", *[f"||s{i}.tanx.com^" for i in range(5)]],
            "longtail-new.txt": ["||pixel.fresh.example^"],  # new outranks warm
            "longtail-warm.txt": [warm],
            "longtail-cold.txt": [cold],
        }
        all_rules = [rule for rules in expected.values() for rule in rules]
        self.write_source(all_rules)
        self.build()
        self.assert_subscription(self.output, all_rules)
        original = self.output.read_bytes()
        with patch.object(build_refined, "utc_today", return_value=date(2026, 1, 2)):
            self.refine()
        out = self.root / "refined"
        self.assertEqual({p.name for p in out.iterdir()}, set(expected))
        for name, rules in expected.items():
            with self.subTest(name=name):
                self.assert_subscription(out / name, rules)

        before = {p: p.read_bytes() for p in [*out.iterdir(), self.root / "first-seen.json"]}
        with patch.object(build_refined, "utc_today", return_value=date(2026, 2, 2)):
            self.refine()
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_public_lists_warm_exact_and_child_hosts_only(self):
        public = self.root / "public.txt"
        public.write_text("||listed.example^\n@@||except.example^\n", encoding="utf-8-sig")
        warm = ["||listed.example^", "||child.listed.example^"]
        cold = ["||unlisted.example^", "||except.example^"]
        self.write_source(warm + cold)
        self.build()
        self.refine("--public-list", self.root / "missing.txt", "--public-list", public)
        for tier, rules in (("warm", warm), ("cold", cold)):
            path = self.root / "refined" / f"longtail-{tier}.txt"
            self.assert_subscription(path, rules)

    def test_compact_mode_changes_only_refined_rules_not_first_seen_or_source(self):
        rules = ["||a.tanx.com^", "||b.tanx.com^", "@@||safe.tanx.com^"]
        self.write_source(rules)
        self.build()
        self.refine()
        first_seen = self.root / "first-seen.json"
        before = first_seen.read_bytes()
        self.refine("--merge-threshold", 2)
        self.assert_subscription(self.root / "refined" / "core.txt",
                                 ["||tanx.com^", "@@||safe.tanx.com^"])
        self.assert_subscription(self.output, rules)
        self.assertEqual(first_seen.read_bytes(), before)

    def test_truncated_deduped_list_cannot_erase_first_seen_or_refined_files(self):
        self.write_source(["||one.example^", "||two.example^"])
        self.build()
        self.refine()
        paths = [self.root / "first-seen.json", *(self.root / "refined").glob("*.txt")]
        self.assertEqual(len(paths), 5)
        before = {p: p.read_bytes() for p in paths}
        self.output.write_text("! Total lines: 2\n||one.example^\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "Total lines"):
            self.refine()
        self.assertEqual({p: p.read_bytes() for p in paths}, before)

    def test_invalid_public_download_does_not_change_first_seen(self):
        self.write_source(["||old.example^"])
        self.build()
        self.refine()
        state = self.root / "first-seen.json"
        before = state.read_bytes()
        self.write_source(["||new.example^"])
        self.build()
        (self.root / "adguard_2.txt").write_text("<html>Unavailable</html>", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "public list"):
            self.refine()
        self.assertEqual(state.read_bytes(), before)

    def test_interrupted_write_leaves_previous_file_intact(self):
        self.output.write_bytes(b"previous\n")
        with self.assertRaises(OSError):
            with list_io.atomic_output(self.output) as f:
                f.write("partial")
                raise OSError("simulated write failure")
        self.assertEqual(self.output.read_bytes(), b"previous\n")
