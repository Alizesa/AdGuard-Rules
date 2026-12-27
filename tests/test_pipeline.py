import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import dedupe, prune_dead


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

    def test_empty_input_still_aborts_with_confirmed_domains(self):
        self.output.write_text("! no rules\n", encoding="utf-8")
        self.dead.write_text('{"domains": {"z.example": 2}}', encoding="utf-8")
        before = self.dead.read_bytes()
        with patch.object(prune_dead, "doh_status") as resolve:
            with self.assertRaisesRegex(SystemExit, "empty list"):
                self.scan()
            resolve.assert_not_called()
        self.assertEqual(self.dead.read_bytes(), before)
