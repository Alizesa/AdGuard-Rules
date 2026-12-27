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

    def build(self, *options):
        run_cli(dedupe, "--lists-dir", self.root, "--output", self.output,
                "--dead-file", self.dead, *options)

    def refine(self):
        run_cli(build_refined, "--list", self.output,
                "--state", self.root / "first-seen.json",
                "--outdir", self.root / "refined",
                "--public-list", self.root / "adguard_2.txt")

    def scan(self, *options):
        run_cli(prune_dead, "--list", self.output, "--state", self.dead, *options)
        return json.loads(self.dead.read_text(encoding="utf-8"))

    def test_pruned_domain_stays_out_until_it_resolves(self):
        target = "gone.example"
        rule = f"||{target}^"
        self.write_source([rule] + [f"||live{i}.example^" for i in range(5)])
        self.build()
        start = date(2026, 1, 4)
        with patch.object(prune_dead.datetime, "date", wraps=date) as clock, \
                patch.object(prune_dead, "doh_status") as resolve:
            resolve.side_effect = lambda url, d: 3 if d == target else 0
            for week in range(6):
                clock.today.return_value = start + timedelta(weeks=week)
                resolve.reset_mock()
                state = self.scan()
                queried = [url for (url, d), _ in resolve.call_args_list if d == target]
                self.assertCountEqual(queried, [url for _, url in prune_dead.RESOLVERS])
                self.assertEqual(state["domains"][target], week + 1)
                self.assertNotIn(target, state.get("revived", {}))
                self.build()
                self.assertEqual(rule in self.output.read_text(encoding="utf-8"), week == 0)

            clock.today.return_value = start + timedelta(weeks=6)
            resolve.side_effect = None
            resolve.return_value = 0
            state = self.scan()
            self.assertEqual(state["domains"][target], 0)
            self.assertEqual(state["revived"][target], clock.today.return_value.isoformat())
            self.build()
            self.assertIn(rule, self.output.read_text(encoding="utf-8"))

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

    def test_drop_limit_applies_after_pruning_and_requires_explicit_confirmation(self):
        self.write_source([f"||d{i}.example^" for i in range(5)])
        self.build()
        self.dead.write_text('{"domains": {"d0.example": 2}}', encoding="utf-8")
        self.build()  # A drop of exactly 20% is allowed.
        before = self.output.read_bytes()
        self.assertIn(b"! Total lines: 4\n", before)
        self.dead.write_text('{"domains": {"d0.example": 2, "d1.example": 2}}',
                             encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "--allow-large-drop"):
            self.build()  # 4 -> 3 is a 25% drop.
        self.assertEqual(self.output.read_bytes(), before)
        self.build("--allow-large-drop")
        self.assertIn(b"! Total lines: 3\n", self.output.read_bytes())

    def test_confirmation_cannot_bypass_source_or_empty_result_checks(self):
        self.source.write_text("!Total lines: 99103\n||one.example^\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "Total lines"):
            self.build("--allow-large-drop")
        self.write_source(["||covered.example^", "@@||allowed.example^"])
        with self.assertRaisesRegex(SystemExit, "no blocking rules"):
            self.build("--allow-large-drop")
        self.assertFalse(self.output.exists())

    def test_invalid_official_filter_stops_generation(self):
        self.write_source(["||one.example^"])
        (self.root / "adguard_15.txt").write_text("<html>Unavailable</html>", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "filter 15"):
            self.build()
        self.assertFalse(self.output.exists())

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
