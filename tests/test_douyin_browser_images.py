# -*- coding: utf-8 -*-
"""抖音图集「浏览器兜底」的离线测试（不启动浏览器、不发网络）。

覆盖：
  · pick_image_urls：只收作品图（dy-aweme-images:q75 / noop），过滤头像/贴纸，按对象 key 去重
  · Cookie 整行 → Playwright add_cookies 结构
  · GRABBER_DOUYIN_BROWSER=0 时整个兜底关闭（不触发抓取）
  · 缓存：同一作品第二次调用不再抓取
  · 抓取失败返回空列表，不抛异常
  · douyin._looks_downscaled：lqen/shrink/写死尺寸 判为「可能缩小档」
  · douyin._browser_upgrade_images：替换 items、写实测尺寸、失败时保留 HTTP 结果

运行：python tests/test_douyin_browser_images.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "grabber"))

from parsers import browser_images, douyin  # noqa: E402

_ok = _bad = 0


def check(label, cond, extra=""):
    global _ok, _bad
    if cond:
        _ok += 1
        print(f"  PASS  {label}")
    else:
        _bad += 1
        print(f"  FAIL  {label}  {extra}")


# ── 1. pick_image_urls ────────────────────────────────────────────────
K1 = "o0dApFADiwjD3t7tBIQdaY4iEAkAxjujPgIAP"
K2 = "oobxiAAUVGBasxG7E3FEAMDUBuA7ehAQIdfGGe"
SAMPLE = f"""
<img src="https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c001/{K1}~tplv-dy-aweme-images:q75.webp?biz_tag=aweme_images&amp;from=327834062&amp;x-signature=AAA">
<img src="https://p3-pc-sign.douyinpic.com/tos-cn-i-0813/{K2}~tplv-dy-aweme-images:q75.webp?biz_tag=aweme_images&amp;x-signature=BBB">
<img src="https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c001/{K1}~tplv-dy-aweme-images:q75.jpeg?biz_tag=aweme_images&amp;x-signature=CCC">
<img src="https://p3-pc-sign.douyinpic.com/tos-cn-i-0813c001/{K1}~tplv-dy-aweme-images:q75.webp?biz_tag=aweme_images&amp;from=other-host&amp;x-signature=DDD">
<img src="https://p3-pc.douyinpic.com/aweme/100x100/aweme-avatar/mosaic-legacy_f659000fd14f80987a06.jpeg?from=2480802190">
<img src="https://p9-sign.douyinpic.com/obj/tos-cn-i-3jr8j4ixpe/abc~tplv-dy-shrink:480:720.webp?x-signature=EEE">
<img src="https://p26-sign.douyinpic.com/tos-cn-i-0813c001/{K1}~noop.jpeg?biz_tag=aweme_images&amp;x-signature=FFF">
https://v3-web.douyinvod.com/abc/video.mp4
"""
picked = browser_images.pick_image_urls(SAMPLE)
check("只保留作品图地址（两张图）", len(picked) == 2, picked)
check("按首次出现顺序", picked[0].find(K1) > 0 and picked[1].find(K2) > 0, picked)
check("第二条是第二张图", K2 in picked[1], picked)
check("同一张图只留一条（去重）", sum(1 for u in picked if K1 in u) == 1, picked)
check("同一张图优先 noop 原图档", "~noop" in picked[0], picked)
check("过滤头像", not any("aweme-avatar" in u for u in picked), picked)
check("过滤缩略贴纸", not any("dy-shrink" in u for u in picked), picked)
check("空输入不炸", browser_images.pick_image_urls("") == [])

# ── 2. Cookie 拆分 ────────────────────────────────────────────────────
cookies = browser_images._cookie_list("sessionid=a; sid_tt=b; ; bad; =c; ttwid=1%7Cx")
names = [c["name"] for c in cookies]
check("Cookie 拆成 add_cookies 结构", names == ["sessionid", "sid_tt", "ttwid"], names)
check("domain/path 正确", all(c["domain"] == ".douyin.com" and c["path"] == "/" for c in cookies), cookies[:1])
check("空 Cookie 返回空", browser_images._cookie_list("") == [])

# ── 3. 开关 ───────────────────────────────────────────────────────────
os.environ["GRABBER_DOUYIN_BROWSER"] = "0"
check("GRABBER_DOUYIN_BROWSER=0 → 关闭", browser_images.enabled() is False)
check("关闭时不抓取", browser_images.fetch_douyin_images("123") == [])
os.environ["GRABBER_DOUYIN_BROWSER"] = "1"
check("默认开启", browser_images.enabled() is True)

# ── 4. 缓存 / 失败 ────────────────────────────────────────────────────
calls = {"n": 0}


def fake_scrape(aweme_id, timeout_ms):
    calls["n"] += 1
    if aweme_id == "boom":
        raise RuntimeError("browser crashed")
    return ["https://p3-pc-sign.douyinpic.com/tos-cn-i-0813/AAA~tplv-dy-aweme-images:q75.webp?x-signature=1"]


browser_images._scrape = fake_scrape  # type: ignore[assignment]
browser_images._CACHE.clear()
first = browser_images.fetch_douyin_images("aweme-1")
second = browser_images.fetch_douyin_images("aweme-1")
check("首次抓取成功", len(first) == 1, first)
check("缓存命中：第二次不再抓", calls["n"] == 1, calls)
check("返回的是副本（改它不影响缓存）", first is not second)
check("抓取出错返回空列表", browser_images.fetch_douyin_images("boom") == [])
check("出错记录 last_error", "browser crashed" in browser_images.status()["last_error"], browser_images.status())
browser_images._CACHE.clear()
browser_images._scrape = fake_scrape  # 保留

# 关闭时缓存也不该被写入
browser_images._CACHE.clear()
os.environ["GRABBER_DOUYIN_BROWSER"] = "0"
browser_images.fetch_douyin_images("off-1")
check("关闭时不写缓存", "off-1" not in browser_images._CACHE)
os.environ["GRABBER_DOUYIN_BROWSER"] = "1"

# ── 5. _looks_downscaled ─────────────────────────────────────────────
def items_of(*urls):
    return [{"kind": "image", "url": u} for u in urls]


check(
    "lqen 缩小档 → 判为可能缩小",
    douyin._looks_downscaled(items_of("https://p3.douyinpic.com/tos-cn-i/x~tplv-dy-lqen-new:1440:2160:q80.jpeg")),
)
check(
    "shrink 档 → 判为可能缩小",
    douyin._looks_downscaled(items_of("https://p3.douyinpic.com/tos-cn-i/x~tplv-dy-shrink:1440:2160.webp")),
)
check(
    "q75 原尺寸档 → 不需要浏览器",
    not douyin._looks_downscaled(items_of("https://p3.douyinpic.com/tos-cn-i/x~tplv-dy-aweme-images:q75.jpeg")),
)

# ── 6. _browser_upgrade_images ───────────────────────────────────────
async def test_upgrade():
    calls["n"] = 0
    browser_images._CACHE.clear()
    os.environ["GRABBER_DOUYIN_BROWSER"] = "1"

    urls = [
        "https://p3-sign.douyinpic.com/tos-cn-i-0813/A~tplv-dy-aweme-images:q75.webp?x-signature=a",
        "https://p3-sign.douyinpic.com/tos-cn-i-0813/B~tplv-dy-aweme-images:q75.webp?x-signature=b",
    ]

    async def fake_fetch(aweme_id):
        return list(urls)

    # fetch_douyin_images 是同步函数（在 to_thread 里跑），这里直接用同步替身
    def fake_fetch_sync(aweme_id):
        return list(urls)

    browser_images.fetch_douyin_images = fake_fetch_sync  # type: ignore[assignment]

    async def fake_measure(u, client=None):
        return (2160, 3240) if "A~" in u else (2160, 1440)

    douyin.measure_image_size = fake_measure  # type: ignore[assignment]

    items = [
        {"kind": "image", "url": "https://p3.douyinpic.com/tos-cn-i/old1~tplv-dy-lqen-new:1440:2160:q80.jpeg"},
        {"kind": "image", "url": "https://p3.douyinpic.com/tos-cn-i/old2~tplv-dy-lqen-new:2160:1440:q80.jpeg"},
    ]
    warnings: list[str] = []
    await douyin._browser_upgrade_images("aweme-x", items, warnings)
    check("兜底后 items 数量不变", len(items) == 2, items)
    check("URL 换成浏览器拿到的原尺寸档", items[0]["url"] == urls[0] and items[1]["url"] == urls[1], items)
    check("尺寸用实测值", (items[0]["width"], items[0]["height"]) == (2160, 3240) and
          (items[1]["width"], items[1]["height"]) == (2160, 1440), items)
    check("warnings 说明用了浏览器", any("无头浏览器" in w for w in warnings), warnings)

    # 抓不到完整图集 → 保留 HTTP 结果
    def few(aweme_id):
        return [urls[0]]

    browser_images.fetch_douyin_images = few  # type: ignore[assignment]
    items2 = [{"kind": "image", "url": "https://p3.douyinpic.com/x~tplv-dy-lqen-new:1:2:q80.jpeg"},
              {"kind": "image", "url": "https://p3.douyinpic.com/y~tplv-dy-lqen-new:1:2:q80.jpeg"}]
    w2: list[str] = []
    await douyin._browser_upgrade_images("aweme-y", items2, w2)
    check("图集不全时不替换", "lqen" in items2[0]["url"], items2)
    check("图集不全时有 warning", any("未拿到完整图集" in w for w in w2), w2)


asyncio.run(test_upgrade())

print("\n%d/%d 通过" % (_ok, _ok + _bad))
sys.exit(0 if _bad == 0 else 1)
