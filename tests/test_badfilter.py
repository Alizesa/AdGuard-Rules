import tempfile
import unittest
from pathlib import Path

from scripts import dedupe


class BadfilterTests(unittest.TestCase):
    def load(self, *rules):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "adguard.txt"
            path.write_text("\n".join(rules) + "\n", encoding="utf-8")
            return dedupe.load_adguard_filter(path)

    def test_only_the_matching_whole_domain_block_is_disabled(self):
        block = "||ads.example^"
        for other in ("||ads.example/path$badfilter", "||ads.example$badfilter",
                      block + "$image,badfilter", block + "$badfilter,third-party",
                      block + "$badfilter-extra", "@@" + block + "$badfilter"):
            with self.subTest(other=other):
                self.assertEqual(self.load(block, other), ({"ads.example"}, set()))
        self.assertEqual(self.load(block + "$badfilter", block, block), (set(), set()))
        self.assertEqual(self.load(block, "||ads.example", block + "$badfilter"),
                         ({"ads.example"}, set()))

    def test_distinct_exceptions_on_same_host_survive(self):
        target = "@@||ads.example/path"
        for other in ("@@||ads.example^", "@@||ads.example/Path", target + "$document"):
            with self.subTest(other=other):
                self.assertEqual(self.load(target, other, target + "$badfilter"),
                                 (set(), {"ads.example"}))
        self.assertEqual(self.load(target, target + "$badfilter"), (set(), set()))

    def test_modifier_position_does_not_turn_a_cancellation_into_an_exception(self):
        target = "@@||ads.example^$image,third-party"
        for modifiers in ("badfilter,image,third-party", "image,badfilter,third-party",
                          "image,third-party,badfilter"):
            with self.subTest(modifiers=modifiers):
                cancel = "@@||ads.example^$" + modifiers
                self.assertEqual(self.load(cancel), (set(), set()))
                self.assertEqual(self.load(target, cancel), (set(), set()))
                self.assertEqual(self.load(target + ",important", cancel), (set(), {"ads.example"}))

    def test_remaining_modifier_order_and_escapes_are_preserved(self):
        target = r"@@||ads.example/a\$b$cookie=x\,y,third-party"
        reordered = r"@@||ads.example/a\$b$third-party,cookie=x\,y,badfilter"
        self.assertEqual(self.load(target, reordered), (set(), {"ads.example"}))
        self.assertEqual(self.load(target, target + ",badfilter"), (set(), set()))

    def test_literal_badfilter_text_is_not_a_modifier(self):
        for suffix in (r"/path\$badfilter", "/path,badfilter", "$badfilter-extra",
                       r"$cookie=value\,badfilter", "$domain=badfilter.example"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.load("@@||ads.example" + suffix), (set(), {"ads.example"}))

    def test_positive_domain_list_requires_cancellation_of_every_site(self):
        prefix = "@@||ads.example^$image,domain="
        allow = prefix + "a.example|b.example"
        cancel_a = prefix + "a.example,badfilter"
        cancel_b = prefix + "b.example,badfilter"
        self.assertEqual(self.load(allow, cancel_a), (set(), {"ads.example"}))
        self.assertEqual(self.load(allow, cancel_a, cancel_b), (set(), set()))
        self.assertEqual(self.load(allow, prefix + "b.example|a.example|c.example,badfilter"),
                         (set(), set()))
        self.assertEqual(self.load(allow, prefix + "a.example|~b.example,badfilter"),
                         (set(), {"ads.example"}))
        negated = prefix + "a.example|~b.example"
        self.assertEqual(self.load(negated, cancel_a), (set(), {"ads.example"}))
        self.assertEqual(self.load(negated, negated + ",badfilter"), (set(), set()))

    def test_wildcard_tld_domain_list_requires_exact_match(self):
        prefix = "@@||ads.example^$domain="
        target = prefix + "a.example|b.*"
        self.assertEqual(self.load(target, prefix + "a.example,badfilter", prefix + "b.*,badfilter"),
                         (set(), {"ads.example"}))
        self.assertEqual(self.load(target, target + ",badfilter"), (set(), set()))
