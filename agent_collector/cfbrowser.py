"""Cloudflare 人机验证（5 秒盾）的浏览器兜底。

为什么需要：LINUX DO 偶尔对纯 HTTP 客户端返回 403 + cf-mitigated=challenge。这是隐形 JS 质询，
curl_cffi 这类客户端过不去（你自己的 Chrome 能秒开，说明不是 IP 被封）。

怎么做：只在 HTTP 请求被质询时才启动本机 Chrome；先用**顶层导航**直接打开被质询的 .json 地址过盾（打开首页
不会触发质询、拿不到 cf_clearance），之后请求优先在**浏览器页面里用 fetch 发**，fetch 不行就继续用导航读 JSON（同源、同 TLS 指纹、带着过盾后的 cookie），避免“把 cf_clearance 抄回 Python
还是因为指纹不一致被拒”。保持原来的请求礼貌间隔。用完立即关闭并清掉临时目录。

用 DrissionPage 而不是 Playwright / Selenium 的原因：它直接用 CDP 驱动你机器上已有的 Chrome，没有
webdriver 标志也不用下载驱动或另一份浏览器，Cloudflare 对它的识别率相对更低。

隔离（不打扰你平时开的 Chrome）靠三件套，缺一不可：
  1. ChromiumOptions(read_file=False)：不读 DrissionPage 自带的 configs.ini（里面是默认 9222 端口）
  2. 随机空闲端口：DrissionPage 发现某个端口上已有浏览器就会直接接管它，所以绝不能用固定端口
  3. 全新的临时 user_data_dir：不碰你的登录态、扩展和标签页；退出时整个目录删掉
"""
from __future__ import annotations

import atexit
import json
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlencode, urlparse

from .issues import KindError

DEFAULTS = {
    "enabled": True,
    "headless_first": True,       # 先试无头，过不了盾再弹出可视窗口让你手动点
    "wait_sec": 30,               # 无头模式等待过盾的最长时间
    "manual_wait_sec": 120,       # 首次启动过盾时，可视窗口里等你手动点一下的最长时间
    "recheck_wait_sec": 20,       # 浏览器已经用上之后，中途再遇到质询/读取失败时的等待时间
    "chrome_path": "",            # 留空自动查找；找不到时填 Chrome 的可执行文件路径
    "profile_dir": "",            # 非空则复用一份独立的 Chrome profile：过一次盾，之后每次运行都带着 Cookie
    "follow_system_proxy": False,  # False = Chrome 和 HTTP 客户端走同一条出口（直连时加 --no-proxy-server）
}
CHALLENGE_TITLES = ("just a moment", "请稍候", "attention required", "checking your browser", "执行安全验证")


class BrowserResponse:
    """长得像 httpx / curl_cffi 响应的最小对象，让 Fetcher 的调用方不用区分走的是哪条路。"""

    class _Headers(dict):
        def get(self, k, default=None):
            return super().get(str(k).lower(), default)

    def __init__(self, status: int, headers: dict, text: str):
        self.status_code = status
        self.headers = self._Headers({k.lower(): v for k, v in (headers or {}).items() if v is not None})
        self.text = text or ""

    def json(self):
        return json.loads(self.text)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _is_challenge(resp: BrowserResponse) -> bool:
    return bool(resp.headers.get("cf-mitigated")) or (
        resp.status_code in (403, 429, 503) and "just a moment" in resp.text[:1200].lower())


class CFBrowser:
    """一个按需启动、串行使用的 Chrome。所有公开方法线程安全（内部加锁）。"""

    def __init__(self, cfg: dict | None = None, proxy: str | None = None, log=print):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.proxy = proxy
        self.log = log
        self.events: list[tuple[str, str, str]] = []   # (级别, 分类, 详情)，由适配器取走写进问题日志
        self.requests = 0
        self.failed = False        # 启动或过盾失败后不再反复尝试，调用方回退成原来的 403
        self.visible = False
        self._lock = threading.RLock()
        self._page = None
        self._chromium = None
        self._tmp = None
        self._profile = None
        self._passed = False
        self._nav_only = False     # fetch 被拒过一次后，之后都用顶层导航
        atexit.register(self.close)

    # ---------- 事件 ----------
    @property
    def engaged(self) -> bool:
        """浏览器已经启动并通过了 Cloudflare 质询，可以直接用。"""
        return self._passed

    def _event(self, level: str, kind: str, detail: str):
        self.events.append((level, kind, detail))

    def drain(self) -> list[tuple[str, str, str]]:
        with self._lock:
            ev, self.events = self.events, []
        return ev

    # ---------- 启动与过盾 ----------
    def _launch(self, headless: bool):
        try:
            from DrissionPage import Chromium, ChromiumOptions
        except ImportError as e:
            raise KindError("浏览器兜底未安装", "没有安装 DrissionPage，请在虚拟环境里执行 pip install DrissionPage") from e
        self._cleanup_browser()
        # 默认用全新的临时目录（完全隔离）；配了 profile_dir 就复用一份独立的持久 profile。
        # 持久 profile 的意义：cf_clearance / __cf_bm 这些 Cookie 能留到下次运行，不用每次从零过盾。
        prof = (self.cfg.get("profile_dir") or "").strip()
        if prof:
            self._profile = str(Path(prof).expanduser())
            Path(self._profile).mkdir(parents=True, exist_ok=True)
            self._drop_stale_lock(self._profile)
        else:
            self._tmp = tempfile.mkdtemp(prefix="agent-collector-chrome-")
            self._profile = self._tmp
        co = ChromiumOptions(read_file=False)
        if self.cfg["chrome_path"]:
            co.set_browser_path(self.cfg["chrome_path"])
        co.set_local_port(_free_port())
        co.set_user_data_path(self._profile)
        co.headless(headless)
        if self.proxy:
            co.set_proxy(self.proxy)
        elif not self.cfg.get("follow_system_proxy"):
            # 不带 --no-proxy-server 时 Chrome 会自己读系统代理（比如 Clash），
            # 和 Python 客户端的出口 IP 就不一致：HTTP 直连被质询、浏览器却从代理出口过盾，
            # 或者反过来。统一成直连，两边才是同一个身份。
            co.set_argument("--no-proxy-server")
        co.no_imgs(True)         # 不加载图片，首页能省几十 MB 流量
        co.mute(True)
        # DrissionPage 默认带 --disable-features=PrivacySandboxSettings4；以前我们还加过
        # --disable-blink-features=AutomationControlled。实测带着这两个参数时，Cloudflare 的验证框一次都没自动通过，
        # 去掉后偶尔能自己过（2026-12-09 测试），所以都不再加。
        co.remove_argument("--disable-features")
        for a in ("--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                  "--window-size=1100,800"):
            co.set_argument(a)
        try:
            self._chromium = Chromium(co)
        except Exception as e:
            raise KindError("浏览器启动失败", f"无法启动 Chrome：{e}。若装在非默认位置，请在 config.yaml 的 cf_browser.chrome_path 填路径") from e
        self._page = self._chromium.latest_tab
        self._page.set.load_mode.eager()   # 页面可交互就返回，不等图片和统计脚本
        self.visible = not headless

    def _cleanup_browser(self):
        try:
            if self._chromium is not None:
                self._chromium.quit(timeout=5, force=True, del_data=False)
        except Exception:
            pass
        self._chromium = self._page = None
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None
        self._profile = None
        self._passed = False
        self._nav_only = False

    @staticmethod
    def _drop_stale_lock(profile: str):
        """上次被强杀时 Chrome 会留下 SingletonLock，导致这次启动直接失败。"""
        for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            f = Path(profile) / name
            try:
                if f.is_symlink() or f.exists():
                    f.unlink()
            except OSError:
                pass

    # ---------- 读取页面状态 ----------
    def _title(self) -> str:
        try:
            return (self._page.title or "").lower()
        except Exception:
            return ""

    def _cookie_names(self) -> list[str]:
        try:
            return sorted({c["name"] for c in self._page.cookies()})
        except Exception:
            return []

    def _snapshot(self) -> str:
        """超时排查用：当前页面标题、网址、有没有拿到 cf_clearance（只报有无，不打印值）。"""
        try:
            url = self._page.url
        except Exception:
            url = "?"
        names = self._cookie_names()
        return (f"页面标题「{self._title()[:40]}」，网址 {url[:90]}，cf_clearance Cookie："
                f"{'有' if 'cf_clearance' in names else '没有'}（共 {len(names)} 个 Cookie）")

    def _diagnose(self) -> str:
        """过盾失败时到底卡在哪：Cookie 调用有没有抛错、页面 readyState、Chrome 版本、正文长度。"""
        bits = []
        try:
            bits.append(f"readyState={self._page.run_js('return document.readyState')}")
        except Exception as e:
            bits.append(f"readyState 读取失败({type(e).__name__})")
        try:
            n = len(self._page.cookies())
            bits.append(f"Cookie {n} 个")
        except Exception as e:
            bits.append(f"Cookie 读取失败({type(e).__name__}): {e}")
        try:
            bits.append(f"Chrome {self._page.run_js('return navigator.userAgent').split('Chrome/')[-1][:12]}")
        except Exception:
            pass
        try:
            body = self._page.run_js("return document.body ? document.body.innerText : ''") or ""
            bits.append(f"正文 {len(body)} 字")
        except Exception:
            pass
        try:
            bits.append(f"代理 {self.proxy or '直连'}")
        except Exception:
            pass
        return "，".join(bits)

    def _page_text(self) -> tuple[str, str]:
        """顶层导航到 .json 后，浏览器会把 JSON 当文本显示。返回 (正文, contentType)。"""
        try:
            r = self._page.run_js("return [document.body ? document.body.innerText : '', document.contentType || '']")
            return (r[0] or ""), (r[1] or "")
        except Exception:
            return "", ""

    def _nav_status(self) -> int:
        try:
            st = self._page.run_js("var e = performance.getEntriesByType('navigation')[0]; return e && e.responseStatus ? e.responseStatus : 0")
            return int(st or 0)
        except Exception:
            return 0

    # ---------- 顶层导航取 JSON（过盾的主路径） ----------
    def _nav_json(self, url: str, seconds: float) -> BrowserResponse:
        """用浏览器顶层导航打开 url（Cloudflare 的质询页只有在顶层导航时才会渲染并执行 JS），
        等页面内容真的变成 JSON 才算成功。

        不能只打开首页：质询是挂在 .json 接口上的，打开首页不会触发，也就拿不到 cf_clearance；
        在首页里 fetch .json 又会因为质询页无法渲染而一直卡着。
        返回：成功 → 200 + JSON 文本；到时间仍是质询页 → 403 + cf-mitigated；其它情况 → 页面的真实内容和状态码。
        """
        try:
            # 用 JS 跳转而不是 page.get()：page.get() 会一直等页面 load 完，页面卡在质询时它自己就挂住，
            # 后面的轮询一行都跑不到（实测表现为“Chrome 停在首页/空白页，什么都不发生”）。
            # location.href 赋值立刻返回，加载交给浏览器后台，我们自己轮询 DOM。
            self._page.run_js("location.href = %s; return 1" % json.dumps(url))
            time.sleep(0.5)
            for _ in range(3):   # JS 跳转偶尔被拦（新标签页还没就绪），退回 page.get
                try:
                    if (self._page.url or "") not in ("about:blank", ""):
                        break
                except Exception:
                    break
                time.sleep(1.0)
            else:
                self._page.get(url, timeout=min(seconds, 15))
        except Exception:
            try:
                self._page.get(url, timeout=min(seconds, 15))
            except Exception:
                pass   # 质询页跳转中途加载超时很常见，继续轮询
        deadline = time.time() + seconds
        stable = 0
        reloads = 0
        self._challenged = False   # 这次导航有没有真的遇到质询页，_ensure 用它区分“过了盾”和“根本没被质询”
        told = False
        marks = (20, 45)   # 第 20、45 秒各试一次重载：节点不稳时质询脚本常加载到一半断掉
        while time.time() < deadline:
            # 质询页偶尔会“卡死”：JS 还没跑完会话就断了，页面永远停在 Just a moment。
            # 还没过盾、而且一个 Cookie 都没拿到时重新导航，让它重跑整个质询。
            elapsed = seconds - (deadline - time.time())
            if (reloads < len(marks) and seconds > marks[reloads] + 5
                    and elapsed >= marks[reloads] and not self._cookie_names()):
                reloads += 1
                try:
                    self.log(f"  [CF 兜底] 质询页 {marks[reloads - 1]} 秒仍未通过且没有 Cookie，重新加载（第 {reloads} 次）…")
                    self._page.run_js("location.reload(); return 1")
                except Exception:
                    pass
            title = self._title()
            if any(t in title for t in CHALLENGE_TITLES):
                self._challenged = True
                if self.visible and self._passed and not told:
                    told = True
                    self.log(f"  [CF 兜底] 又遇到 Cloudflare 验证：请在 Chrome 窗口里点一下“确认您是真人”，最多等 {seconds:.0f} 秒")
            text, ctype = self._page_text()
            if not any(t in title for t in CHALLENGE_TITLES) and text.strip():
                try:
                    json.loads(text)
                    return BrowserResponse(self._nav_status() or 200, {"content-type": ctype or "application/json"}, text)
                except ValueError:
                    # 有内容但不是 JSON（比如 500 错误页）：连续几次都是这样就如实返回，别干等到超时
                    stable += 1
                    if stable >= 3:
                        return BrowserResponse(self._nav_status() or 502, {"content-type": ctype}, text)
            else:
                stable = 0
            time.sleep(1.0)
        return BrowserResponse(403, {"cf-mitigated": "challenge"}, "")

    def _pass_note(self, mode: str, t0: float) -> str:
        """首次读到 JSON 时的说明：只有真的出现过质询页才说“通过”，否则如实说没被质询（这时也拿不到 cf_clearance）。"""
        sec = time.time() - t0
        if getattr(self, "_challenged", False):
            how = "，可能经过手动点击" if mode == "可视" else ""
            return f"{mode} Chrome 用 {sec:.0f} 秒通过 Cloudflare 质询{how}（{self._snapshot()}）"
        return (f"{mode} Chrome 打开接口时没有遇到质询，{sec:.0f} 秒直接读到 JSON；后续请求仍可能被质询"
                f"（{self._snapshot()}）")

    def _ensure(self, trigger_url: str):
        """保证有一个已过盾的页面。失败抛 KindError。trigger_url 是第一个被质询的地址，用它来过盾。"""
        if self._passed:
            return
        if self.failed:
            raise KindError("浏览器兜底不可用", "此前已尝试启动或过盾失败，本次运行不再重试")
        stages = []
        try:
            if self.cfg["headless_first"]:
                self.log("  [CF 兜底] HTTP 请求被 Cloudflare 质询，启动本机 Chrome（无头、独立临时目录），直接打开被质询的接口过盾…")
                self._launch(True)
                t0 = time.time()
                r = self._nav_json(trigger_url, self.cfg["wait_sec"])
                if r.status_code == 200 and not _is_challenge(r):
                    self._passed = True
                    self._event("警告", "已启用浏览器兜底", self._pass_note("无头", t0))
                    return
                snap = self._snapshot()
                stages.append(f"无头 {self.cfg['wait_sec']} 秒未通过（{snap}；{self._diagnose()}）")
                self.log(f"  [CF 兜底] 无头模式 {self.cfg['wait_sec']} 秒内没过盾（{snap}），改用可视窗口")
            self._launch(False)
            self.log(f"  [CF 兜底] 已弹出 Chrome 窗口：如果页面停在“确认您是真人”，请手动点一下，最多等 {self.cfg['manual_wait_sec']} 秒")
            t0 = time.time()
            r = self._nav_json(trigger_url, self.cfg["manual_wait_sec"])
            if r.status_code == 200 and not _is_challenge(r):
                self._passed = True
                self._event("警告", "已启用浏览器兜底", self._pass_note("可视", t0))
                return
            snap = self._snapshot()
            stages.append(f"可视 {self.cfg['manual_wait_sec']} 秒未通过（{snap}；{self._diagnose()}）")
            raise KindError("浏览器过盾超时", "；".join(stages) + f"。目标：{trigger_url}")
        except Exception:
            self.failed = True
            self._cleanup_browser()
            raise

    # ---------- 页面内 fetch ----------
    def _js_fetch(self, path_or_url: str, timeout: float = 30) -> BrowserResponse | None:
        """在页面里发 fetch（模拟 Discourse 前端的真实请求头），结果写到 window 上再轮询取。失败返回 None。"""
        js = """
        window.__cf = null;
        fetch(%s, {credentials: 'same-origin', headers: {
              'Accept': 'application/json, text/javascript, */*; q=0.01', 'X-Requested-With': 'XMLHttpRequest'}})
          .then(async r => { window.__cf = {status: r.status, text: await r.text(), h: {
              'cf-mitigated': r.headers.get('cf-mitigated'), 'content-type': r.headers.get('content-type'),
              'retry-after': r.headers.get('retry-after'), 'server': r.headers.get('server')}}; })
          .catch(e => { window.__cf = {status: 0, text: String(e), h: {}}; });
        return 1;
        """ % json.dumps(path_or_url)
        try:
            self._page.run_js(js)
        except Exception:
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                res = self._page.run_js("return window.__cf")
            except Exception:
                return None
            if res:
                return BrowserResponse(int(res["status"]), res.get("h") or {}, res.get("text") or "")
            time.sleep(0.25)
        return None

    @staticmethod
    def _usable(resp: BrowserResponse | None) -> bool:
        """fetch 的结果能不能直接用：不是质询、不是网络错误（status 0）、不是 200 却不是 JSON 的页面。"""
        if resp is None or resp.status_code == 0 or _is_challenge(resp):
            return False
        if resp.status_code == 200:
            try:
                resp.json()
            except ValueError:
                return False
        return True

    def get(self, url: str, params: dict | None = None) -> BrowserResponse:
        """在浏览器里 GET。需要时自动启动并用这个地址过盾；先在页面里 fetch，
        fetch 被质询或没返回，就改用同一个标签页顶层导航读 JSON 文本（这条路径能渲染并通过质询页）。"""
        full = url + (("&" if "?" in url else "?") + urlencode(params)) if params else url
        with self._lock:
            try:
                self._ensure(full)
            except Exception as e:
                if getattr(e, "kind", "") != "浏览器兜底不可用":   # 只记第一次真正的失败原因，之后的“不可用”不重复记
                    self._event("失败", getattr(e, "kind", "浏览器兜底失败"), str(e))
                raise
            self.requests += 1
            resp = self._js_fetch(full) if not self._nav_only else None
            if self._usable(resp):
                return resp
            if not self._nav_only and resp is not None:
                # fetch 在这个浏览器里不好使，之后直接用导航，省得每个请求都先白白 fetch 一次
                self._nav_only = True
                self._event("警告", "浏览器内 fetch 被拒，改用页面导航取 JSON",
                            f"fetch 返回 {resp.status_code}（{'质询' if _is_challenge(resp) else '非 JSON 内容'}），之后改用顶层导航读取")
            # 中途的等待单独收紧：首次过盾才值得等你手动点，之后单条请求失败不该拖几分钟
            resp = self._nav_json(full, self.cfg["recheck_wait_sec"])
            if _is_challenge(resp):
                self._event("警告", "浏览器内再次遇到质询", f"导航仍停在质询页：{self._snapshot()}")
            return resp

    def close(self):
        with self._lock:
            self._cleanup_browser()


def from_source_cfg(src_cfg: dict, proxy: str | None, log=print) -> "CFBrowser | None":
    """按某个来源在 config.yaml 里的 cf_browser_* 配置取共享浏览器；开关关着就返回 None。"""
    if not src_cfg.get("cf_browser_fallback"):
        return None
    # cf_browser_headless 是现在的开关；旧名 cf_browser_headless_first 仍然兼容
    cfg = {"headless_first": src_cfg.get("cf_browser_headless", src_cfg.get("cf_browser_headless_first", True)),
           "recheck_wait_sec": src_cfg.get("cf_browser_recheck_wait_sec", 20),
           "wait_sec": src_cfg.get("cf_browser_wait_sec", 30),
           "manual_wait_sec": src_cfg.get("cf_browser_manual_wait_sec", 120),
           "chrome_path": src_cfg.get("cf_browser_chrome_path", ""),
           "profile_dir": src_cfg.get("cf_browser_profile_dir", ""),
           "follow_system_proxy": src_cfg.get("cf_browser_follow_system_proxy", False)}
    return shared(cfg, proxy, log)


# ---------- 进程内共享：列表阶段和评论阶段用同一个浏览器，只过一次盾 ----------
_shared: CFBrowser | None = None
_shared_lock = threading.Lock()


def shared(cfg: dict | None, proxy: str | None, log=print) -> CFBrowser:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = CFBrowser(cfg, proxy, log)
        return _shared


def close_all():
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.close()
            _shared = None
