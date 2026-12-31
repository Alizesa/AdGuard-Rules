import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


HAGEZI_SOURCE = "https://hagezi-mirror.dnsbunker.org/adblock/multi.txt"
HAGEZI_MIRROR = ("https://gitlab.com/hagezi/mirror/-/raw/main/"
                 "dns-blocklists/adblock/multi.txt")


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = self.root / "curl-calls.txt"
        workflow = (Path(__file__).resolve().parents[1]
                    / ".github/workflows/dedupe.yml").read_text(encoding="utf-8")
        step = workflow.split("      - name: Download filter lists\n        run: |\n", 1)[1]
        self.script = textwrap.dedent(step.split("\n      - name:", 1)[0])
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        curl = bin_dir / "curl"
        curl.write_text(f"#!{sys.executable}\n" + textwrap.dedent(r"""
            import os
            import sys
            from pathlib import Path

            args = sys.argv[1:]
            output = Path(args[args.index("-o") + 1])
            url = args[-1]
            with open(os.environ["CURL_CALLS"], "a") as f:
                f.write(url + "\n")
            mirror = ("/AdguardTeam/FiltersRegistry/" in url or
                      "/hagezi/mirror/-/raw/main/dns-blocklists/" in url)
            if output.name == os.environ.get("FAIL_LIST") and (
                    not mirror or os.environ.get("FAIL_MIRROR") == "1"):
                output.write_text("incomplete download\n")
                sys.exit(int(os.environ["CURL_EXIT"]))
            output.write_text("! source: " + url + "\n||covered.example^\n")
            """).lstrip(), encoding="utf-8")
        curl.chmod(0o755)
        self.env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
                        CURL_CALLS=str(self.calls))

    def download(self, **env):
        self.calls.write_text("")
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", self.script],
            cwd=self.root, env=dict(self.env, **env), capture_output=True, text=True)

    def test_success_uses_expected_sources_and_paths(self):
        result = self.download()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in (self.root / "lists").iterdir()}, {
            "anti-ad.txt", "adguard_2.txt", "adguard_3.txt", "adguard_11.txt",
            "adguard_15.txt", "adguard_19.txt", "adguard_20.txt", "adguard_21.txt",
            "adguard_224.txt", "oisd-small.txt", "hagezi-multi.txt"})
        self.assertEqual(len(self.calls.read_text().splitlines()), 11)
        self.assertNotIn("FiltersRegistry", self.calls.read_text())
        self.assertEqual(self.calls.read_text().splitlines()[-1], HAGEZI_SOURCE)

    def test_http_and_partial_download_errors_use_same_platform_mirror(self):
        for code in ("22", "18"):
            with self.subTest(curl_exit=code):
                result = self.download(FAIL_LIST="adguard_21.txt", CURL_EXIT=code)
                self.assertEqual(result.returncode, 0, result.stderr)
                mirror = ("https://raw.githubusercontent.com/AdguardTeam/FiltersRegistry/"
                          "master/platforms/android/filters/21_optimized.txt")
                self.assertIn(mirror, self.calls.read_text().splitlines())
                self.assertEqual((self.root / "lists/adguard_21.txt").read_text(),
                                 f"! source: {mirror}\n||covered.example^\n")
                self.assertIn("::warning::", result.stdout)

    def test_both_official_sources_failing_stops_the_step(self):
        result = self.download(FAIL_LIST="adguard_21.txt", CURL_EXIT="22", FAIL_MIRROR="1")
        self.assertEqual(result.returncode, 22, result.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 8)
        self.assertFalse((self.root / "lists/adguard_224.txt").exists())

    def test_required_antiad_source_failing_stops_the_step(self):
        result = self.download(FAIL_LIST="anti-ad.txt", CURL_EXIT="22")
        self.assertEqual(result.returncode, 22, result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["https://anti-ad.net/adguard.txt"])
        self.assertFalse((self.root / "lists/adguard_2.txt").exists())

    def test_hagezi_http_and_partial_errors_use_official_normal_mirror(self):
        for code in ("22", "18"):
            with self.subTest(curl_exit=code):
                result = self.download(FAIL_LIST="hagezi-multi.txt", CURL_EXIT=code)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls.read_text().splitlines()[-2:],
                                 [HAGEZI_SOURCE, HAGEZI_MIRROR])
                self.assertEqual((self.root / "lists/hagezi-multi.txt").read_text(),
                                 f"! source: {HAGEZI_MIRROR}\n||covered.example^\n")
                self.assertIn("::warning::", result.stdout)

    def test_both_hagezi_sources_failing_stops_the_step(self):
        result = self.download(FAIL_LIST="hagezi-multi.txt", CURL_EXIT="22", FAIL_MIRROR="1")
        self.assertEqual(result.returncode, 22, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls[-2:], [HAGEZI_SOURCE, HAGEZI_MIRROR])
        self.assertEqual(len(calls), 12)
