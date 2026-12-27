import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import build_refined


class FirstSeenTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "lists" / "sample rules.txt"
        self.source.parent.mkdir()
        self.state = self.root / "first-seen.json"
        self.out = self.root / "refined"
        self.public = self.root / "public.txt"
        self.public.write_text("||unused.example^\n", encoding="utf-8")
        self.git("init", "-q")

    def git(self, *args, timestamp=None):
        env = os.environ.copy()
        if timestamp:
            env.update(GIT_AUTHOR_DATE=timestamp, GIT_COMMITTER_DATE=timestamp)
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
            cwd=self.root, env=env, check=True, stdout=subprocess.PIPE, encoding="utf-8"
        ).stdout.strip()

    def snapshot(self, *domains, timestamp=None, total=None):
        rules = [f"||{d}.example^" for d in domains] + ["@@||allowed.example^", "||wild*.example^"]
        count = len(rules) if total is None else total
        self.source.write_text(f"! Total lines: {count}\n" + "\n".join(rules) + "\n",
                               encoding="utf-8-sig")
        if timestamp:
            self.git("add", "--", self.source.relative_to(self.root).as_posix())
            self.git("commit", "-q", "-m", "snapshot", timestamp=timestamp)

    def build(self, *options, state=None, day="2026-01-09"):
        path = state or self.state
        args = ["build_refined", "--list", str(self.source), "--state", str(path),
                "--outdir", str(self.out), "--public-list", str(self.public), *options]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()), \
                patch.object(build_refined, "utc_today", return_value=date.fromisoformat(day)):
            build_refined.main()
        return json.loads(path.read_text(encoding="utf-8"))

    def test_bootstrap_matches_daily_updates_and_ignores_working_copy(self):
        daily = self.root / "daily.json"
        snapshots = [
            ("2026-01-02T01:00:00+08:00", "2026-01-01", ("stay", "back", "gone")),
            ("2026-01-03T08:00:00Z", "2026-01-03", ("stay", "new")),
            ("2026-01-03T12:00:00Z", "2026-01-03", ("stay", "back", "new")),
            ("2026-01-05T08:00:00Z", "2026-01-05", ("new", "stay", "back")),
        ]
        for timestamp, day, domains in snapshots:
            self.snapshot(*domains, timestamp=timestamp)
            daily_state = self.build(state=daily, day=day)
        self.snapshot("uncommitted")
        rebuilt = self.build("--bootstrap")
        self.assertEqual(rebuilt["bootstrap"], "2026-01-01")
        self.assertEqual(rebuilt["updated"], "2026-01-03")
        self.assertEqual(rebuilt["domains"], {"stay.example": "2026-01-01",
                                             "new.example": "2026-01-03",
                                             "back.example": "2026-01-03"})
        for key in ("domains", "bootstrap", "updated"):
            self.assertEqual(rebuilt[key], daily_state[key])

    def test_migration_replays_once_then_applies_pending_list_and_preserves_dates(self):
        self.snapshot("stay", "back", timestamp="2026-01-01T08:00:00Z")
        self.snapshot("stay", timestamp="2026-01-02T08:00:00Z")
        self.snapshot("stay", "back", "gone", timestamp="2026-01-04T08:00:00Z")
        self.snapshot("stay", "back", "pending")
        old = {"bootstrap": "2026-01-02",
               "domains": {"stay.example": "2026-01-01", "back.example": "2026-01-01"}}
        self.state.write_text(json.dumps(old), encoding="utf-8")
        before = self.state.read_bytes()
        self.public.write_text("unavailable", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "public list"):
            self.build("--bootstrap-if-needed")
        self.assertEqual(self.state.read_bytes(), before)
        self.assertFalse(self.out.exists())
        self.public.write_text("||unused.example^\n", encoding="utf-8")
        migrated = self.build("--bootstrap-if-needed")
        self.assertEqual(migrated["bootstrap"], old["bootstrap"])
        self.assertEqual(migrated["domains"], {"stay.example": "2026-01-01",
                                              "back.example": "2026-01-04",
                                              "pending.example": "2026-01-09"})
        new = (self.out / "longtail-new.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual({line for line in new if line.startswith("||")},
                         {"||back.example^", "||pending.example^"})
        with patch.object(build_refined.subprocess, "run", side_effect=AssertionError("unexpected git")):
            self.snapshot("stay", "pending")
            self.build(day="2026-01-10")
            self.snapshot("stay", "pending", "back")
            updated = self.build("--bootstrap-if-needed", day="2026-01-11")
            self.assertEqual(updated["domains"]["back.example"], "2026-01-11")
            with patch.object(build_refined.list_io, "atomic_output",
                              wraps=build_refined.list_io.atomic_output) as write:
                self.build("--bootstrap-if-needed", day="2026-01-12")
            self.assertNotIn(str(self.state), [call.args[0] for call in write.call_args_list])

    def test_missing_state_and_legacy_state_with_unchanged_dates_are_migrated(self):
        self.snapshot("stay", timestamp="2026-01-01T08:00:00Z")
        initial = self.build("--bootstrap-if-needed")
        self.assertEqual(initial["domains"], {"stay.example": "2026-01-01"})
        self.assertEqual(initial["updated"], "2026-01-01")
        old = dict(initial)
        del old["history_version"]
        self.state.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(self.build("--bootstrap-if-needed"), initial)

    def test_history_with_no_ordinary_blocks_is_rejected(self):
        self.snapshot(timestamp="2026-01-01T08:00:00Z")
        with self.assertRaisesRegex(SystemExit, "no .*rules found"):
            self.build("--bootstrap")
        self.assertFalse(self.state.exists())

    def test_invalid_history_cannot_replace_previous_state(self):
        self.snapshot("stay", "back", timestamp="2026-01-01T08:00:00Z")
        self.snapshot("stay", timestamp="2026-01-02T08:00:00Z", total=4)
        self.snapshot("stay", "back", timestamp="2026-01-03T08:00:00Z")
        self.state.write_bytes(b'{"domains": {"old.example": "2026-01-01"}}\n')
        before = self.state.read_bytes()
        with self.assertRaisesRegex(SystemExit, "incomplete download"):
            self.build("--bootstrap")
        self.assertEqual(self.state.read_bytes(), before)

    def test_shallow_history_does_not_reset_first_seen(self):
        self.snapshot("stay", timestamp="2026-01-01T08:00:00Z")
        (self.root / ".git" / "shallow").write_text(self.git("rev-parse", "HEAD") + "\n",
                                                     encoding="ascii")
        with self.assertRaisesRegex(SystemExit, "shallow"):
            self.build("--bootstrap-if-needed")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.out.exists())
