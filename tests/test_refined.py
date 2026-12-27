import unittest

from scripts import build_refined
from scripts.classify import classify


class ClassificationTests(unittest.TestCase):
    def test_specific_suffixes_take_priority_over_platforms_and_keywords(self):
        cases = {
            "analytics.gdt.qq.com": "sdk",
            "ads.bugly.qq.com": "tracking",
            "ads.appsflyer.com": "attribution",
            "tracker.cloudfront.net": "cdn",
            "tracker.qq.com": "bigco",
            "some-adserver.example": "sdk",
            "telemetry.site.example": "tracking",
            "ads.site.example": "web",
            "notadserver.example": "unknown",
        }
        for domain, expected in cases.items():
            with self.subTest(domain=domain):
                self.assertEqual(classify(domain), expected)

    def test_five_legacy_siblings_are_warm_but_four_are_cold(self):
        five = [f"s{i}.alpha.com.cn" for i in range(5)]
        four = [f"s{i}.beta.com.cn" for i in range(4)]
        warm, cold = build_refined.split_legacy(four + five, [], set())
        self.assertEqual(warm, five)
        self.assertEqual(cold, four)

    def test_core_brand_and_warm_tokens_match_whole_labels_or_words(self):
        core = ["ads.shop.co.uk"]
        matching = ["static.shop.co.uk", "static.shop.example", "img-pixel.site.example",
                    "pixel.other.example"]
        unrelated = ["static.shopper.co.uk", "megapixel.site.example", "pixelated.other.example"]
        warm, cold = build_refined.split_legacy(matching + unrelated, core, set())
        self.assertCountEqual(warm, matching)
        self.assertCountEqual(cold, unrelated)


class ParentMergeTests(unittest.TestCase):
    def test_only_sdk_and_tracking_roots_collapse_at_threshold(self):
        domains = [f"s{i}.{root}" for root in ("tanx.com", "umeng.com") for i in range(3)]
        self.assertEqual(build_refined.merge_parents(domains, 4), (sorted(domains), 0, 0))
        self.assertEqual(build_refined.merge_parents(domains, 3),
                         (["tanx.com", "umeng.com"], 2, 4))

    def test_shared_unidentified_and_attribution_roots_never_collapse(self):
        for root in ("gdt.qq.com", "cloudfront.net", "unknown.example", "appsflyer.com"):
            with self.subTest(root=root):
                domains = [f"s{i}.{root}" for i in range(3)]
                self.assertEqual(build_refined.merge_parents(domains, 3), (domains, 0, 0))

    def test_existing_parent_does_not_replace_children(self):
        domains = ["tanx.com", "a.tanx.com", "b.tanx.com"]
        self.assertEqual(build_refined.merge_parents(domains, 2), (sorted(domains), 0, 0))
