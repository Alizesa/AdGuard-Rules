#!/usr/bin/env python3
"""
Domain classification for the refined subscriptions.

Dictionary-first, heuristics second, "unknown" otherwise. Classification is
inherently approximate: rules are bare domains, and after deduplication the
well-known SDK domains are mostly gone (AdGuard official filters cover
them), so the long tail is largely unclassifiable by owner. That is fine -
build_refined.py layers first-seen recency and TLD signals on top.

Categories: sdk / attribution / tracking / web / cdn / bigco / unknown.
Maintained by hand: add suffix -> category entries to DICT as new ad
networks are identified. Longest suffix match wins.
"""

import re

DICT = {}


def _add(cat, *suffixes):
    for s in suffixes:
        DICT[s] = cat


_add("sdk",
     "pangle.io", "pangleglobal.com", "oceanengine.com", "gdt.qq.com",
     "mobads.baidu.com", "cpro.baidu.com", "pos.baidu.com",
     "tanx.com", "alimama.com", "adkwai.com", "lianmeng.360.cn",
     "mediav.com", "ad.xiaomi.com", "adv.sec.miui.com", "ads.huawei.com",
     "union.vivo.com", "ad.oppo.com", "ad.oppomobile.com", "jzt.jd.com",
     "ads.jd.com", "ad.meituan.com", "ad.bilibili.com", "ad.iqiyi.com",
     "atm.youku.com", "ad.sina.com.cn", "sax.sina.com.cn", "ad.163.com",
     "g.163.com", "ad.12306.cn", "doubleclick.net", "googleadservices.com",
     "googlesyndication.com", "adnxs.com", "amazon-adsystem.com",
     "applovin.com", "unityads.unity3d.com", "ironsrc.com", "vungle.com",
     "chartboost.com", "inmobi.com", "mintegral.com", "tapjoy.com",
     "adcolony.com", "fyber.com", "smaato.net", "pubmatic.com",
     "rubiconproject.com", "openx.net", "casalemedia.com",
     "smartadserver.com", "teads.tv", "criteo.com", "criteo.net",
     "outbrain.com", "taboola.com", "mgid.com", "revcontent.com",
     "sharethrough.com", "triplelift.com", "33across.com", "yieldmo.com",
     "gumgum.com", "lijit.com", "sovrn.com", "media.net", "adform.net",
     "adroll.com", "adsrvr.org", "mathtag.com", "bidswitch.net",
     "contextweb.com", "indexww.com", "spotxchange.com", "spotx.tv",
     "adsterra.com", "propellerads.com", "popads.net", "popcash.net",
     "exoclick.com", "juicyads.com", "trafficjunky.net", "adcash.com",
     "hilltopads.net", "clickadu.com", "richads.com", "galaksion.com",
     "evadav.com", "rollerads.com", "mybid.io", "infolinks.com",
     )

_add("attribution",
     "appsflyer.com", "appsflyersdk.com", "adjust.com", "adjust.world",
     "branch.io", "kochava.com", "singular.net", "tenjin.io",
     "onelink.me", "onelink.to", "app.link", "bnc.lt", "smarturl.it",
     "tune.com", "hasoffers.com", "voluum.com", "redtrack.io",
     "binom.org", "keitaro.io", "adsbridge.com", "bemob.com",
     "openapp.link",
     )

_add("tracking",
     "umeng.com", "umtrack.com", "sensorsdata.cn", "sensorsdata.com",
     "growingio.com", "zhugeio.com", "cnzz.com", "hm.baidu.com",
     "google-analytics.com", "googletagmanager.com", "hotjar.com",
     "mixpanel.com", "amplitude.com", "segment.io", "segment.com",
     "clarity.ms", "bugly.qq.com", "crashlytics.com", "sentry.io",
     "talkingdata.com", "51.la", "newrelic.com", "nr-data.net",
     "datadoghq.com", "bugsnag.com", "rollbar.com", "fullstory.com",
     "logrocket.com", "heap.io", "heapanalytics.com", "chartbeat.com",
     "parsely.com", "comscore.com", "quantcast.com", "bluekai.com",
     "krxd.net", "addthis.com", "sharethis.com", "jiguang.cn",
     "jpush.cn", "getui.com", "igexin.com", "onesignal.com",
     "leancloud.cn", "mob.com", "openinstall.io",
     )

CDN_SUFFIXES = {
    "cloudfront.net", "amazonaws.com", "akamai.net", "akamaized.net",
    "akamaiedge.net", "azureedge.net", "fastly.net", "fastlylb.net",
    "cdn77.org", "b-cdn.net", "aliyuncs.com", "myqcloud.com",
    "bdstatic.com", "bytecdn.cn", "byteimg.com", "cloudflare.net",
    "workers.dev", "pages.dev", "surge.sh", "netlify.app", "vercel.app",
    "github.io", "gitlab.io", "herokuapp.com", "appspot.com",
    "firebaseapp.com", "web.app", "r2.dev", "storage.googleapis.com",
    "blob.core.windows.net", "trafficmanager.net", "cloudapp.net",
    "kxcdn.com", "keycdn.com", "stackpathcdn.com",
}

BIG_ROOTS = {
    "qq.com", "baidu.com", "baidu.cn", "taobao.com", "tmall.com",
    "jd.com", "163.com", "126.net", "sina.com.cn", "sina.cn", "sohu.com",
    "youku.com", "iqiyi.com", "bilibili.com", "kugou.com", "360.cn",
    "microsoft.com", "windows.com", "google.com", "apple.com",
    "amazon.com", "facebook.com", "fbcdn.net", "adobe.com", "yahoo.com",
    "aol.com", "live.com", "msn.com", "bing.com", "xiaomi.com",
    "huawei.com", "vivo.com.cn", "oppo.com", "meituan.com",
    "dianping.com", "pinduoduo.com", "yangkeduo.com", "bytedance.com",
    "toutiao.com", "douyin.com", "kuaishou.com", "weibo.com",
    "zhihu.com", "csdn.net", "tencent.com", "alibaba.com", "aliyun.com",
    "netflix.com", "spotify.com", "twitch.tv", "twitter.com", "x.com",
    "instagram.com", "youtube.com", "ytimg.com", "ggpht.com",
    "gstatic.com", "googleapis.com", "googleusercontent.com",
    "samsung.com", "americanexpress.com", "total.fr", "orange.fr",
    "free.fr", "snssdk.com", "mgtv.com",
}

# Cheap gTLDs heavily used by ad farms; together ~25% of the list.
# Rarely host sites a user intentionally visits.
CHEAP_TLDS = {"site", "online", "space", "website"}

# Roots that must never be parent-merged (shared infrastructure / big
# platforms where blocking the parent would overblock massively).
MERGE_EXCLUSIONS = CDN_SUFFIXES | BIG_ROOTS

_HEURISTICS = [
    ("sdk", {"adserver", "adservice", "adservices", "adnetwork", "adsdk",
             "adunion", "adplatform", "ssp", "dsp", "adx", "adexchange",
             "advertising", "advertisement", "admarket", "adtech"}),
    ("tracking", {"analytics", "tracking", "tracker", "statistic",
                  "statistics", "tongji", "telemetry", "metrics",
                  "beacon", "collector", "applog"}),
    ("attribution", {"attribution", "deeplink", "onelink", "applink",
                     "installtrack", "clicktrack"}),
]


def registrable(domain):
    """Approximate registrable domain (eTLD+1) without a public suffix list."""
    parts = domain.split(".")
    if (len(parts) >= 3 and len(parts[-1]) == 2
            and parts[-2] in ("com", "net", "org", "gov", "edu",
                              "co", "ac", "or", "ne", "go")):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else domain


def classify(domain):
    """Return category for a domain: sdk/attribution/tracking/web/cdn/bigco/unknown."""
    parts = domain.split(".")
    for i in range(len(parts)):
        suffix = ".".join(parts[i:])
        if suffix in DICT:
            return DICT[suffix]
        if suffix in CDN_SUFFIXES:
            return "cdn"
    if registrable(domain) in BIG_ROOTS:
        return "bigco"
    tokens = set(re.split(r"[.\-]", domain))
    for cat, words in _HEURISTICS:
        if tokens & words:
            return cat
    if parts[0] in ("ad", "ads", "adv", "banner", "promo", "guanggao", "gg"):
        return "web"
    return "unknown"
