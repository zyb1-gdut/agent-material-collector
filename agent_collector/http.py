from __future__ import annotations

import html
import random
import re
import socket
import threading
import time
from datetime import datetime, timezone

import httpx

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


_tls = threading.local()


class Track:
    """给一段代码计时，并统计其中所有 Fetcher 请求花在哪：

        with Track() as t:
            ...
        t.sec 总耗时；t.wait 请求之间的礼貌间隔；t.backoff 失败后的重试退避；t.net 真正等网络的时间；
        t.requests 请求次数；t.retries 重试次数；t.errors 请求异常次数（超时、连接失败等）

    按线程隔离，所以多个来源并行采集时各自的数字互不干扰。可以嵌套，内层结束后会累加进外层。
    """

    def __enter__(self):
        self.t0 = time.time()
        self.sec = self.wait = self.backoff = self.net = 0.0
        self.requests = self.retries = self.errors = self.browser = 0
        self._prev = getattr(_tls, "cur", None)
        _tls.cur = self
        return self

    def __exit__(self, *exc):
        self.sec = time.time() - self.t0
        _tls.cur = self._prev
        if self._prev is not None:
            p = self._prev
            p.wait += self.wait; p.backoff += self.backoff; p.net += self.net
            p.requests += self.requests; p.retries += self.retries; p.errors += self.errors; p.browser += self.browser

    def as_dict(self) -> dict:
        return {"sec": round(self.sec, 1), "requests": self.requests, "wait": round(self.wait, 1),
                "backoff": round(self.backoff, 1), "net": round(self.net, 1), "retries": self.retries,
                "errors": self.errors, "browser": self.browser}


def _sleep(seconds: float, field: str):
    t0 = time.time()
    time.sleep(seconds)
    cur = getattr(_tls, "cur", None)
    if cur is not None:
        setattr(cur, field, getattr(cur, field) + time.time() - t0)


class Fetcher:
    def __init__(self, proxy=None, headers=None, delay=(1.0, 2.0), impersonate=False,
                 retry_statuses=(429, 500, 502, 503, 504), backoff=15, retries=3, timeout=25, fallback=None):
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
        # fallback：有 get(url, params) 方法的对象（见 cfbrowser.CFBrowser）。HTTP 请求被 Cloudflare 质询时才启用，
        # 启用后这个 Fetcher 之后的 GET 请求都交给它（过盾凭证和 TLS 指纹绑在浏览器上，回头走 HTTP 还会被拦）
        self.fallback = fallback
        # 共享的浏览器已经过盾（比如列表阶段刚用过），评论阶段新建的 Fetcher 就不必先碰一次 HTTP 再被质询
        self.use_fallback = bool(fallback is not None and getattr(fallback, "engaged", False))
        self.fallback_error = None

    def _via_fallback(self, url, kw, cur):
        """交给浏览器兜底。保持原来的请求礼貌间隔；浏览器不可用时返回 None，调用方退回原响应。"""
        if self.requests:
            _sleep(random.uniform(*self.delay), "wait")
        self.requests += 1
        t0 = time.time()
        try:
            r = self.fallback.get(url, params=kw.get("params"))
        except Exception as e:
            self.fallback_error = e
            return None
        finally:
            if cur is not None:
                cur.requests += 1
                cur.browser += 1
                cur.net += time.time() - t0
        return r

    def request(self, method, url, **kw):
        last_exc = None
        cur = getattr(_tls, "cur", None)
        if self.use_fallback and method.upper() == "GET":
            r = self._via_fallback(url, kw, cur)
            if r is not None:
                return r
            self.use_fallback = False   # 浏览器已经坏了，退回 HTTP（会被拦，由调用方当普通失败处理）
        for attempt in range(self.retries + 1):
            if self.requests:
                _sleep(random.uniform(*self.delay), "wait")
            self.requests += 1
            if cur is not None:
                cur.requests += 1
                if attempt:
                    cur.retries += 1
            t0 = time.time()
            try:
                r = self.session.request(method, url, **kw)
            except Exception as e:
                last_exc = e
                if cur is not None:
                    cur.net += time.time() - t0
                    cur.errors += 1
                _sleep(self.backoff * (attempt + 1) / 3, "backoff")
                continue
            if cur is not None:
                cur.net += time.time() - t0
            retry_after = r.headers.get("retry-after")
            should_retry = r.status_code in self.retry_statuses or (r.status_code == 403 and retry_after)
            if r.headers.get("cf-mitigated"):
                # Cloudflare 的人机验证页是针对 IP/行为的确定性拦截，等一两分钟再试几乎不会变：只短等 10 秒重试 1 次，
                # 别像限流那样一路退避到几分钟（实测过：一个请求白白等了 2 分 30 秒）
                if self.fallback is not None and method.upper() == "GET":
                    br = self._via_fallback(url, kw, cur)
                    if br is not None:
                        self.use_fallback = True
                        return br
                    return r   # 浏览器兜底失败，把原来的 403 响应交回去，调用方照常记入问题日志
                if should_retry and attempt < min(self.retries, 1):
                    _sleep(min(self.backoff, 10), "backoff")
                    continue
                return r
            if should_retry and attempt < self.retries:
                wait = int(retry_after) if retry_after and retry_after.isdigit() else self.backoff * (attempt + 1)
                _sleep(min(wait, 90), "backoff")
                continue
            return r
        raise RuntimeError(f"请求失败 {url}: {last_exc}")

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


# 各来源用来探测代理链路的地址：能拿到任何响应（含 4xx/5xx）就算代理通了，这里不关心站点本身答不答
PROBE_URLS = {
    "github": "https://api.github.com/rate_limit",     # 不消耗 search 配额
    "v2ex": "https://www.v2ex.com/api/topics/hot.json",
    "linux_do": "https://linux.do/latest.json",
    "csdn": "https://so.csdn.net/so/search?q=agent",
    "juejin": "https://api.juejin.cn/",
}
_PROBE_FALLBACK = "https://www.google.com/generate_204"


def split_host_port(proxy_url: str) -> tuple[str, int]:
    from urllib.parse import urlparse
    p = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    return (p.hostname or "127.0.0.1"), (p.port or (443 if p.scheme == "https" else 80))


def explain_proxy_error(e: BaseException) -> str:
    """把底层异常翻译成“该怎么改”的话。"""
    s = f"{type(e).__name__}: {e}"
    if "UNEXPECTED_EOF" in s or "EOF occurred in violation of protocol" in s:
        return "代理收下了 CONNECT 又把隧道切断了（TLS 握手中途 EOF）——通常是代理客户端没退干净或它的节点连不出去"
    if "Connection refused" in s or "ConnectError" in s and "refused" in s.lower():
        return "代理端口没有程序在监听——端口写错了，或者代理客户端没开"
    if "Tunnel connection failed" in s or "407" in s:
        return "代理拒绝了 CONNECT（需要认证或被规则拦截）"
    if "timed out" in s.lower() or isinstance(e, (httpx.TimeoutException, OSError)) and "timeout" in s.lower():
        return "连接代理或等隧道建立超时"
    if "Name or service not known" in s or "nodename nor servname" in s:
        return "代理地址解析不了"
    return s


def check_proxy(proxy_url: str, sources: list[str] | None = None, timeout: float = 12) -> dict:
    """启动时的代理预检：先用 TCP 查端口通不通，再真的发一个请求看隧道能不能建起来。

    两种情况要区分开：
      * 端口没人监听  → PROXY_URL 写错了端口（换过代理客户端最常见）
      * 端口能连、但请求全挂在 TLS 握手 → 旧客户端没退出占着这个端口，或者它的节点/订阅已经失效
    判据只看“有没有拿到响应”，4xx/5xx 也算通。
    """
    from concurrent.futures import ThreadPoolExecutor
    host, port = split_host_port(proxy_url)
    t0 = time.time()
    tcp_ok, tcp_detail = True, ""
    try:
        with socket.create_connection((host, port), timeout=min(timeout, 5)):
            pass
    except Exception as e:
        tcp_ok, tcp_detail = False, explain_proxy_error(e)

    names = [s for s in (sources or []) if s] or [""]

    def probe(name: str) -> dict:
        url = PROBE_URLS.get(name, _PROBE_FALLBACK)
        try:
            with httpx.Client(proxy=proxy_url, timeout=timeout, follow_redirects=False,
                              headers={"User-Agent": UA}) as c:
                r = c.get(url)
            return {"source": name, "url": url, "ok": True, "status": r.status_code, "error": ""}
        except Exception as e:
            return {"source": name, "url": url, "ok": False, "status": 0, "error": explain_proxy_error(e),
                    "raw": f"{type(e).__name__}: {e}"}

    with ThreadPoolExecutor(max_workers=min(5, len(names))) as ex:
        probes = list(ex.map(probe, names))
    ok = tcp_ok and any(p["ok"] for p in probes)
    return {"ok": ok, "tcp_ok": tcp_ok, "tcp_detail": tcp_detail, "proxy": proxy_url,
            "host": host, "port": port, "probes": probes, "elapsed": round(time.time() - t0, 1)}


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


_PROMO_FULL = re.compile(
    r"本帖使用社区开源推广.*?以下为项目介绍正文内容[，,]?\s*AI\s*生成[、，,]?\s*润色内容已使用截图方式发出[。.]?", re.S)
_PROMO_HEAD = re.compile(r"本帖使用社区开源推广.*", re.S)


def strip_linuxdo_promo(text: str | None) -> str:
    """去掉 LINUX DO「开源推广」帖开头那段固定的声明模板，只留项目介绍本身。

    完整模板有明确的结束句；摘录被截断时找不到结束句，就从模板开头起整段丢弃（不留半截声明）。
    """
    s = _PROMO_FULL.sub("", text or "", count=1)
    s = _PROMO_HEAD.sub("", s, count=1)
    return s.strip()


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
