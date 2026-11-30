from __future__ import annotations

import html
import random
import re
import time
from datetime import datetime, timezone

import httpx

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class Fetcher:
    def __init__(self, proxy=None, headers=None, delay=(1.0, 2.0), impersonate=False,
                 retry_statuses=(429, 500, 502, 503, 504), backoff=15, retries=3, timeout=25):
        hdr = {"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
        hdr.update(headers or {})
        if impersonate:
            from curl_cffi import requests as cr
            self.session = cr.Session(
                impersonate="chrome", headers=hdr, timeout=timeout,
                proxies={"http": proxy, "https": proxy} if proxy else None,
            )
        else:
            hdr.setdefault("User-Agent", UA)
            self.session = httpx.Client(headers=hdr, timeout=timeout, proxy=proxy, follow_redirects=True)
        self.delay = delay
        self.retry_statuses = set(retry_statuses)
        self.backoff = backoff
        self.retries = retries
        self.requests = 0

    def request(self, method, url, **kw):
        last_exc = None
        for attempt in range(self.retries + 1):
            if self.requests:
                time.sleep(random.uniform(*self.delay))
            self.requests += 1
            try:
                r = self.session.request(method, url, **kw)
            except Exception as e:
                last_exc = e
                time.sleep(self.backoff * (attempt + 1) / 3)
                continue
            retry_after = r.headers.get("retry-after")
            should_retry = r.status_code in self.retry_statuses or (r.status_code == 403 and retry_after)
            if should_retry and attempt < self.retries:
                wait = int(retry_after) if retry_after and retry_after.isdigit() else self.backoff * (attempt + 1)
                time.sleep(min(wait, 90))
                continue
            return r
        raise RuntimeError(f"请求失败 {url}: {last_exc}")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


def strip_html(s: str | None) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


# 残留的 HTML 属性片段：多行 <img ...> 被逐行处理后，后面几行只剩 src="https://..." width="100" 之类
_ATTR = re.compile(
    r"""\b(?:src|srcset|href|alt|title|class|id|style|target|rel|loading|data-[\w-]+)\s*=\s*(?:"[^"]*"|'[^']*')"""
    r"""|\b(?:width|height|align|valign)\s*=\s*["']?[\w%]+["']?""", re.I)
_TAG_FRAGMENT = re.compile(
    r"</?(?:img|a|p|br|div|span|picture|source|details|summary|table|tr|td|th|h[1-6]|b|i|em|strong|code|pre|"
    r"center|sub|sup|video|svg|kbd|ul|ol|li)\b|\"\s*/?>|\s/>", re.I)
_INVISIBLE = re.compile(r"[​-‍⁠﻿]")


def clean_text(s: str | None) -> str:
    """摘要清洗：解码 HTML 实体 → 去标签 → 去残留属性/标签碎片 → 规整空白，输出单行文本。"""
    s = s or ""
    for _ in range(2):  # 兼容 &amp;nbsp; 这类被二次编码的实体
        u = html.unescape(s)
        if u == s:
            break
        s = u
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    s = re.sub(r"</?[A-Za-z][^>]*>", "", s)
    s = _ATTR.sub("", s)
    s = _TAG_FRAGMENT.sub("", s)
    s = _INVISIBLE.sub("", s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def from_ts(ts) -> datetime:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def to_int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0
