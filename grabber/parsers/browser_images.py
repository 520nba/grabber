# -*- coding: utf-8 -*-
"""抖音图集的「浏览器兜底」：用真实 Chromium 打开作品页，取网页真正加载的原尺寸图片。

为什么需要它
------------
2026-12 实测：抖音新图集作品在**分享页**（m.douyin.com / iesdouyin.com 的 SSR）里
只下发 ``~tplv-dy-lqen-new:1440:2160:q80`` 这种**被缩小**的档位（1440 宽）；
网页客户端拿到的却是 ``~tplv-dy-aweme-images:q75``（同作品实测 2160×3240）。
后者只出现在需要 secsdk 签名的 detail 接口里，服务端直接请求会被
``403 Blocked by ArgusSecurityPlugin`` 拦掉（补 uifid 也不够，还要 x-secsdk 签名）。

所以这里换一条路：容器里跑一个 headless Chromium，带上用户填的登录 Cookie
打开作品页，等前端把详情接口的数据渲染出来后，从 DOM 里收集图片真实地址。
实测（2026-12）带 Cookie 的 headless Chrome 能正常渲染作品页、不触发滑块。

设计取舍
--------
- 只在**图片作品**上调用；视频仍走原来的 HTTP 路径（不额外开浏览器）。
- 进程内缓存 30 分钟：同一个作品短时间重复解析不再开浏览器。
- 全局一把锁：同一时刻只开一个浏览器实例，避免 NAS 上并发把内存打满。
- 任何失败都只返回空列表，由调用方回退到 HTTP 结果——兜底不能反过来拖垮解析。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

# 只收「作品图集」的图片地址：
#   · 主机是 douyinpic.com 系（图床）
#   · 变换段是 dy-aweme-images:q75（网页大图档）或 noop（原图档）
# 头像 / 评论贴纸 / 封面都不在这个范围里。
_IMG_URL_RE = re.compile(
    r"https://[^\"'\s]+douyinpic\.com/[^\"'\s]+~(?:tplv-dy-aweme-images|noop)[^\"'\s]*", re.I
)
# 用对象 key 去重：同一张图会有多个主机/格式的签名地址
_KEY_RE = re.compile(r"/tos-[^/]+/([^~?]+)")

CACHE_TTL = 30 * 60.0
_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, list[str]]] = {}
_LAST: dict[str, Any] = {"at": 0.0, "error": "", "ok": 0}


def enabled() -> bool:
    import os

    return (os.environ.get("GRABBER_DOUYIN_BROWSER") or "1") != "0"


def available() -> tuple[bool, str]:
    """Playwright 是否装了（镜像里没装就优雅降级）。"""
    try:
        import playwright  # noqa: F401
    except Exception:
        return False, "未安装 Playwright（镜像构建时 INSTALL_BROWSER=0）"
    return True, ""


def status() -> dict[str, Any]:
    """给 /api/diagnostics 看的状态，不含 Cookie。"""
    ok, why = available()
    return {
        "enabled": enabled(),
        "available": ok,
        "unavailable_reason": why,
        "cache_entries": len(_CACHE),
        "successes": _LAST.get("ok", 0),
        "last_success_at": _LAST.get("at", 0.0),
        "last_error": _LAST["error"],
    }


def _cookie_list(raw: str) -> list[dict[str, Any]]:
    """把整行 Cookie 拆成 Playwright add_cookies 需要的结构。"""
    out: list[dict[str, Any]] = []
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if not name or not value:
            continue
        out.append({"name": name, "value": value, "domain": ".douyin.com", "path": "/"})
    return out


def _variant_score(url: str) -> int:
    """同一张图的多个地址里挑质量最好的：noop（原图）> dy-aweme-images（网页大图档）。"""
    if "~noop" in url:
        return 3
    if "dy-aweme-images" in url:
        return 2
    return 1


def pick_image_urls(raw_html: str) -> list[str]:
    """从页面 HTML / DOM 地址串里挑出作品图片（按首次出现顺序，同一张图取最优档）。"""
    order: list[str] = []
    best: dict[str, tuple[int, str]] = {}
    for url in _IMG_URL_RE.findall(raw_html or ""):
        m = _KEY_RE.search(url)
        key = m.group(1) if m else url
        score = _variant_score(url)
        if key not in best:
            order.append(key)
            best[key] = (score, url)
        elif score > best[key][0]:
            best[key] = (score, url)
    return [best[k][1] for k in order]


def _collect_from_page(page) -> list[str]:
    """滚动触发懒加载，然后收集 DOM 里所有符合条件的图片地址。"""
    try:
        page.evaluate(
            "() => new Promise(r => { let y = 0; const t = setInterval(() => {"
            "  window.scrollTo(0, y); y += 600;"
            "  if (y > document.body.scrollHeight + 1200) { clearInterval(t); r(); }"
            " }, 120); })"
        )
    except Exception:
        pass
    page.wait_for_timeout(1500)
    try:
        return page.evaluate(
            "() => Array.from(document.querySelectorAll('img'))"
            ".map(i => i.currentSrc || i.src || '').filter(Boolean)"
        )
    except Exception:
        return []


def _scrape(aweme_id: str, timeout_ms: int) -> list[str]:
    from playwright.sync_api import sync_playwright

    from .base import UA_DESKTOP, get_douyin_cookie

    cookies = _cookie_list(get_douyin_cookie())
    if not cookies:
        raise RuntimeError("没有抖音 Cookie，浏览器兜底拿不到数据")

    errors: list[str] = []
    with sync_playwright() as pw:
        browser = None
        for channel in ("chrome", None):
            try:
                kwargs: dict[str, Any] = {
                    "headless": True,
                    "args": ["--no-sandbox", "--disable-dev-shm-usage"],
                }
                if channel:
                    kwargs["channel"] = channel
                browser = pw.chromium.launch(**kwargs)
                break
            except Exception as e:  # noqa: BLE001
                errors.append("%s: %s" % (channel or "bundled", type(e).__name__))
        if browser is None:
            raise RuntimeError("启动 Chromium 失败：" + "; ".join(errors))

        try:
            ctx = browser.new_context(
                locale="zh-CN",
                viewport={"width": 1280, "height": 900},
                user_agent=UA_DESKTOP,
            )
            ctx.add_cookies(cookies)
            page = ctx.new_page()
            net_urls: list[str] = []

            def on_response(resp):
                try:
                    req = resp.request
                    if req.resource_type != "image":
                        return
                    u = resp.url
                    if "douyinpic.com" in u and ("dy-aweme-images" in u or "~noop" in u):
                        net_urls.append(u)
                except Exception:
                    pass

            page.on("response", on_response)
            for path in ("note", "video"):
                url = "https://www.douyin.com/%s/%s" % (path, aweme_id)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                except Exception:
                    continue
                # 图集里的图是懒加载的：滚动 + 多轮收集，数量连续两轮不再增长就收工。
                picked: list[str] = []
                prev_len = -1
                same = 0
                for _ in range(4):
                    page.wait_for_timeout(2000)
                    dom = _collect_from_page(page)
                    picked = pick_image_urls("\n".join(list(dom) + list(net_urls)))
                    if picked and len(picked) == prev_len:
                        same += 1
                        if same >= 2:
                            break
                    else:
                        same = 0
                    prev_len = len(picked)
                if picked:
                    return picked
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return []


def fetch_douyin_images(aweme_id: str, *, timeout_ms: int = 30000) -> list[str]:
    """返回该作品图集的原尺寸图片地址（失败返回空列表，绝不抛异常）。"""
    if not enabled():
        return []
    ok, why = available()
    if not ok:
        _LAST["error"] = why
        return []
    now = time.time()
    hit = _CACHE.get(aweme_id)
    if hit and now - hit[0] < CACHE_TTL:
        return list(hit[1])
    with _LOCK:
        # 等锁期间可能已经被别的请求抓好了
        hit = _CACHE.get(aweme_id)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return list(hit[1])
        try:
            urls = _scrape(aweme_id, timeout_ms)
        except Exception as e:  # noqa: BLE001
            _LAST["error"] = "%s: %s" % (type(e).__name__, e)
            urls = []
        if urls:
            _CACHE[aweme_id] = (time.time(), urls)
            _LAST.update(at=time.time(), error="", ok=_LAST.get("ok", 0) + 1)
    return list(urls)
