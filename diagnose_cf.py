"""LINUX DO 的 Cloudflare 兜底诊断：单独跑一遍浏览器流程，把每一步的现场打印出来。

它不采集任何素材，只回答一个问题：卡在哪一步、为什么。

    python diagnose_cf.py                 # 用项目配置里的 profile 和代理设置
    python diagnose_cf.py --system-proxy  # 让 Chrome 走系统代理（和默认的直连对比）
    python diagnose_cf.py --url https://linux.do/c/develop/4.json
    python diagnose_cf.py --keep-open     # 结束时留着浏览器窗口，自己按 Ctrl+C 关

只打印 Cookie 的**名字**，不打印值。
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))


def log(msg: str = ""):
    print(msg, flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def env_of() -> dict:
    from collect import load_env
    return load_env(ROOT / ".env")


def pure_http(url: str, proxy: str | None, timeout: float = 12):
    """先用纯 HTTP 客户端探一次：如果这一步就卡住，问题在网络而不是浏览器。"""
    log("① 纯 HTTP 探测（不走浏览器）")
    try:
        from curl_cffi import requests as creq
    except ImportError:
        creq = None
    t0 = time.time()
    try:
        if creq:
            kw = {"impersonate": "chrome", "timeout": timeout, "allow_redirects": True}
            if proxy:
                kw["proxies"] = {"http": proxy, "https": proxy}
            r = creq.get(url, **kw)
        else:
            import httpx
            kw = {"timeout": timeout, "follow_redirects": True}
            if proxy:
                kw["proxy"] = proxy
            with httpx.Client(**kw) as c:
                r = c.get(url)
        log(f"   {time.time() - t0:.1f} 秒，HTTP {r.status_code}，"
            f"cf-mitigated={r.headers.get('cf-mitigated') or '无'}，"
            f"body {len(r.text)} 字（{r.text[:80]!r}）")
    except Exception as e:
        log(f"   {time.time() - t0:.1f} 秒，失败：{type(e).__name__}: {e}")
        log("   → 纯 HTTP 就失败了，先排查网络/代理，浏览器兜底帮不上忙")
    log()


def my_ip(proxy: str | None, timeout: float = 10) -> str:
    """出口 IP：直连和走代理分别是多少。Cloudflare 就是按这个 IP 决定要不要质询你。"""
    try:
        from curl_cffi import requests as creq
        kw = {"impersonate": "chrome", "timeout": timeout}
        if proxy:
            kw["proxies"] = {"http": proxy, "https": proxy}
        r = creq.get("https://api.ipify.org", **kw)
        return r.text.strip() or "?"
    except Exception as e:
        return f"失败({type(e).__name__})"


def probe_ips(proxy: str | None):
    log("② 出口 IP（Cloudflare 按这个判断要不要质询；两条路必须一致，否则一边过盾一边继续被拦）")
    direct = my_ip(None)
    log(f"   直连：{direct}")
    if proxy:
        via = my_ip(proxy)
        log(f"   代理 {proxy}：{via}")
        if direct == via:
            log("   → 两条路出口相同（说明 TUN 把直连也劫持进隧道了），Chrome 用哪条都不影响")
        else:
            log("   → 两条路出口不同！HTTP 客户端和 Chrome 必须选同一条，否则 Cloudflare 看到的身份在来回跳")
    else:
        log("   没有配置代理，只测了直连")
    log()


def probe_hosts(proxy: str | None):
    """节点健康度：Cloudflare 的质询脚本、Google 这些如果自己都连不上，过盾必然失败。"""
    log("③ 关键地址可达性（质询页要加载 challenges.cloudflare.com 的脚本，它挂了就永远停在 Just a moment）")
    targets = [
        ("linux.do", "https://linux.do/"),
        ("质询脚本", "https://challenges.cloudflare.com/turnstile/v0/api.js"),
        ("Cloudflare", "https://www.cloudflare.com/cdn-cgi/trace"),
        ("Google", "https://www.google.com/generate_204"),
        ("出口 IP", "https://api.ipify.org"),
    ]
    try:
        from curl_cffi import requests as creq
    except ImportError:
        creq = None
    if not creq:
        log("   没有 curl_cffi，跳过")
        return
    for label, url in targets:
        t0 = time.time()
        try:
            kw = {"impersonate": "chrome", "timeout": 12}
            if proxy:
                kw["proxies"] = {"http": proxy, "https": proxy}
            r = creq.get(url, **kw)
            log(f"   {label:<10} HTTP {r.status_code}  {time.time() - t0:.1f} 秒")
        except Exception as e:
            log(f"   {label:<10} 失败  {time.time() - t0:.1f} 秒  {type(e).__name__}: {str(e)[:80]}")
    log()


def probe_socket(host: str, port: int = 443, timeout: float = 8) -> str:
    try:
        t0 = time.time()
        with socket.create_connection((host, port), timeout=timeout):
            return f"{host}:{port} 可连（{time.time() - t0:.2f} 秒）"
    except Exception as e:
        return f"{host}:{port} 连不上：{type(e).__name__}: {e}"


def cookie_check(url: str):
    """只用 .env 里的 Cookie 走纯 HTTP（不起浏览器）：验证从浏览器复制出来的 Cookie 还有没有效。
    这是最省事的通路——能过就不需要 Cloudflare 兜底。"""
    env = env_of()
    cookie = env.get("LINUXDO_COOKIE") or ""
    ua = env.get("LINUXDO_UA") or ""
    log("Cookie 校验（纯 HTTP，不启动浏览器）")
    log(f"   LINUXDO_COOKIE：{'有，' + str(len(cookie)) + ' 字符' if cookie else '没有配置'}")
    log(f"   LINUXDO_UA：{ua[:70] + '...' if len(ua) > 70 else (ua or '没有配置')}")
    if not cookie:
        log("   → .env 里没有 LINUXDO_COOKIE，先填上再试")
        return 1
    if not ua:
        log("   → 没配 LINUXDO_UA：cf_clearance 绑定浏览器 UA，几乎肯定过不了")
    headers = {"Cookie": cookie}
    if ua:
        headers["User-Agent"] = ua
    try:
        from curl_cffi import requests as creq
        r = creq.get(url, headers=headers, impersonate="chrome", timeout=20)
    except Exception as e:
        log(f"   请求失败：{type(e).__name__}: {e}")
        return 1
    log(f"   HTTP {r.status_code}，cf-mitigated={r.headers.get('cf-mitigated') or '无'}，"
        f"content-type={r.headers.get('content-type')}")
    if r.status_code == 200:
        try:
            j = r.json()
            n = len((j.get("topic_list") or {}).get("topics") or [])
            log(f"   ✓ 通了：解析出 {n} 个主题。Cookie 有效，用 --direct linux_do 就能采集")
            return 0
        except Exception:
            log(f"   200 但不是 JSON：{r.text[:120]!r}")
    else:
        log(f"   响应片段：{r.text[:160]!r}")
        log("   → 没过。Cookie 过期（cf_clearance 通常几小时到一天）、UA 没对上，或者已经换 IP")
    return 1


def browser(cfg, proxy, args):
    log("② 浏览器环境")
    try:
        import DrissionPage
        from DrissionPage import Chromium, ChromiumOptions
    except ImportError:
        log("   !! 没有安装 DrissionPage：在项目 .venv 里执行 pip install DrissionPage")
        return 1
    log(f"   DrissionPage {getattr(DrissionPage, '__version__', '?')}")

    # 照搬 cfbrowser 的启动参数，保证诊断和真实运行是同一条路
    if args.fresh:
        import tempfile
        prof = Path(tempfile.mkdtemp(prefix="cf-debug-fresh-"))
        log(f"   用全新的临时 profile（不碰持久 profile）：{prof}")
    else:
        prof = Path(args.profile).expanduser()
    prof.mkdir(parents=True, exist_ok=True)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        f = prof / name
        try:
            if f.is_symlink() or f.exists():
                f.unlink()
                log(f"   清掉了陈旧锁 {name}")
        except OSError:
            pass
    co = ChromiumOptions(read_file=False)
    if args.chrome_path:
        co.set_browser_path(args.chrome_path)
    co.set_local_port(free_port())
    co.set_user_data_path(str(prof))
    co.headless(False)
    if args.bare:
        # 只留端口和 profile，一个多余参数都不加：用来判断“是不是我们加的启动参数把它搞坏了”
        log("   --bare：不设代理、不关图片、不关声音、不加任何启动参数")
    elif proxy and not args.system_proxy:
        co.set_proxy(proxy)
        log(f"   Chrome 走代理：{proxy}")
    elif args.system_proxy:
        log("   Chrome 走系统代理（不加 --no-proxy-server）")
    else:
        co.set_argument("--no-proxy-server")
        log("   Chrome 直连（--no-proxy-server）")
    if not args.bare:
        co.no_imgs(True)
        co.mute(True)
        for a in ("--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                  "--disable-blink-features=AutomationControlled", "--window-size=1100,800"):
            co.set_argument(a)

    log(f"   profile：{prof}")
    t0 = time.time()
    try:
        chrome = Chromium(co)
    except Exception as e:
        log(f"   !! Chrome 启动失败（{time.time() - t0:.1f} 秒）：{type(e).__name__}: {e}")
        return 1
    log(f"   Chrome 启动用了 {time.time() - t0:.1f} 秒")
    page = chrome.latest_tab
    page.set.load_mode.eager()
    try:
        ua = page.run_js("return navigator.userAgent")
        log(f"   UA：{ua[:110]}")
    except Exception as e:
        log(f"   !! 读 UA 失败：{e}")
    log()

    # ③ 目标地址
    url = args.url
    log(f"③ 打开 {url}")
    t0 = time.time()
    stopped = False
    try:
        page.get(url, timeout=args.timeout)
    except Exception as e:
        log(f"   get() 在 {time.time() - t0:.1f} 秒抛了：{type(e).__name__}: {e}")
        log("   → 页面一直没加载完。强制停止加载，继续看 DOM 里有什么")
        try:
            page.stop_loading()
            stopped = True
        except Exception as e2:
            log(f"   stop_loading 也失败：{e2}")
    log(f"   get() 返回，用时 {time.time() - t0:.1f} 秒{ '（强制停止过）' if stopped else ''}")
    log()

    # ④ 轮询现场
    log(f"④ 观察 {args.watch} 秒（每 3 秒一行，只在有变化时打印）")
    deadline = time.time() + args.watch
    last = None
    first = None
    while time.time() < deadline:
        snap = snapshot(page)
        if snap != last:
            log(f"   [{time.time() - t0:5.1f}s] {snap}")
            last = snap
        if first is None:
            first = snap
        if "→ 已拿到 JSON" in snap:
            break
        time.sleep(1.0)
    log()

    # ⑤ 截图
    shot = ROOT / "output" / f"cf_debug_{time.strftime('%Y%m%d_%H%M%S')}.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    try:
        page.get_screenshot(path=str(shot.parent), name=shot.name)
        log(f"⑤ 截图：{shot}")
    except Exception as e:
        log(f"⑤ 截图失败：{e}")

    log()
    log("⑥ 诊断")
    for line in verdict(page, first, last):
        log("   " + line)
    log()
    log("⑥b 现场取证")
    for line in deep_probe(page, time.strftime("%Y%m%d_%H%M%S")):
        log("   " + line)
    log()
    log("⑥c 浏览器自己的出口 IP")
    ip = browser_exit_ip(page)
    log(f"   浏览器出口：{ip}")
    try:
        py_ip = my_ip(None if not proxy else None)
    except Exception:
        py_ip = "?"
    log(f"   Python 直连：{py_ip}")
    if ip and py_ip and ip == py_ip:
        log("   → 两边出口一致，问题不在 IP 身份")
    else:
        log("   → 两边出口不一致！Chrome 走了另一条路，Cloudflare 会把它当成另一个客户端")

    if args.keep_open:
        log("\n浏览器保持打开，按 Ctrl+C 退出（不会删除 profile）")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    try:
        chrome.quit(timeout=5, force=True, del_data=False)
    except Exception:
        pass
    return 0


def browser_exit_ip(page) -> str:
    """让浏览器自己去问出口 IP。跟 Python 直连的 IP 不一样，就说明 Chrome 走了另一条路，
    Cloudflare 看到的身份和你的正常浏览器不是同一个，质询自然更狠。"""
    try:
        page.run_js("location.href = 'https://api.ipify.org'; return 1")
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                txt = page.run_js("return document.body ? document.body.innerText : ''") or ""
            except Exception:
                txt = ""
            txt = txt.strip()
            if txt[:1].isdigit() and "." in txt:
                return txt
            time.sleep(0.5)
        return "取不到（页面没加载出来）"
    except Exception as e:
        return f"失败：{type(e).__name__}: {e}"


def deep_probe(page, tag: str) -> list[str]:
    """质询页只渲染外壳时，判断到底是“内联脚本没跑”还是“跑了但被挡”。
    按浏览器看到的样子另存一份 HTML，和 curl 拿到的对比就知道是不是同一份。"""
    out = []
    def js(expr, default="?"):
        try:
            return page.run_js(expr)
        except Exception as e:
            return f"<{type(e).__name__}: {e}>"
    html_len = js("return document.documentElement ? document.documentElement.outerHTML.length : -1")
    out.append(f"DOM 长度：{html_len}（curl 拿到的是 7340 左右，差太多说明浏览器收到的不是同一份）")
    out.append(f"_cf_chl_opt 是否已定义：{js('return typeof window._cf_chl_opt')}（undefined = 内联脚本根本没跑）")
    ck = js("return document.cookie || '(空)'")
    out.append(f"document.cookie：{ck}")
    out.append(f"navigator.webdriver：{js('return String(navigator.webdriver)')}")
    out.append(f"Chrome 版本：{js('return navigator.userAgent')}")
    out.append(f"online：{js('return String(navigator.onLine)')}")
    # 质询脚本自己能不能取到：这一步能过，说明同源资源没问题，问题在脚本执行环境
    st = js("""return fetch('/cdn-cgi/challenge-platform/scripts/jsd/main.js', {cache:'reload'})
        .then(r => r.status + ' / ' + (r.headers.get('content-type')||''))
        .catch(e => 'ERR ' + e)""")
    out.append(f"取质询脚本：{st}")
    try:
        html = page.run_js("return document.documentElement ? document.documentElement.outerHTML : ''")
        if html:
            p = ROOT / "output" / f"cf_page_{tag}.html"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(html, encoding="utf-8")
            out.append(f"浏览器里的 HTML 已存到：{p}（{len(html)} 字）")
    except Exception as e:
        out.append(f"存 HTML 失败：{e}")
    return out


def snapshot(page) -> str:
    def safe(fn, default="?"):
        try:
            return fn()
        except Exception as e:
            return f"<{type(e).__name__}>"
    title = safe(lambda: (page.title or "")[:40])
    url = safe(lambda: page.url[:80])
    ready = safe(lambda: page.run_js("return document.readyState"))
    text = safe(lambda: page.run_js("return document.body ? document.body.innerText : ''") or "", "")
    cnames = safe(lambda: sorted({c["name"] for c in page.cookies()}), [])
    frames = safe(lambda: page.run_js("return window.frames.length"), 0)
    st = safe(lambda: page.run_js(
        "var e=performance.getEntriesByType('navigation')[0]; return e && e.responseStatus ? e.responseStatus : 0"), 0)
    body = text.strip()
    if body.startswith("{") and '"' in body:
        tag = "→ 已拿到 JSON"
    elif "just a moment" in title.lower() or "稍候" in title:
        tag = "→ 停在 Cloudflare 质询页"
    elif not body:
        tag = "→ 页面空白（还没渲染出内容/被中断）"
    else:
        tag = "→ 普通页面"
    return (f"HTTP {st} | {title!r} | readyState={ready} | 正文 {len(body)} 字 | "
            f"iframe {frames} | Cookie {len(cnames)} 个 {cnames[:6]} | {tag}")


def verdict(page, first, last) -> list[str]:
    out = []
    if last and "已拿到 JSON" in last:
        out.append("浏览器这条路是通的：直接读到了 JSON。")
    elif last and "质询页" in last:
        out.append("停在 Cloudflare 质询页。如果窗口里显示「确认您是真人」，点一下；")
        out.append("如果一直是转圈的 Just a moment，通常是质询脚本加载不出来——看下面是不是代理/网络问题。")
    elif last and "页面空白" in last:
        out.append("页面是空白的：Chrome 打开了标签页但内容没进来，多半是连接被掐断或代理建不起隧道。")
    else:
        out.append("页面加载出了一个非质询的普通页面，检查是不是被重定向到了别处。")
    try:
        names = sorted({c["name"] for c in page.cookies()})
        out.append(f"Cookie：{len(names)} 个 → {names[:10]}")
        if not names:
            out.append("一个 Cookie 都没有 → 说明站点连会话都没建立起来，先怀疑网络/代理，不是过盾失败。")
    except Exception as e:
        out.append(f"读 Cookie 抛异常：{type(e).__name__}: {e} → DrissionPage 和 Chrome 版本可能不匹配。")
    try:
        res = page.run_js(
            "return (performance.getEntriesByType('resource')||[]).map(e => (e.name.split('/').slice(0,3).join('/')) + ' ' + e.responseStatus).slice(-8)")
        if res:
            out.append("最近加载的资源：" + "；".join(str(x) for x in res[:8]))
    except Exception:
        pass
    return out


def main():
    ap = argparse.ArgumentParser(description="LINUX DO 的 Cloudflare 浏览器兜底诊断")
    ap.add_argument("--url", default="https://linux.do/", help="先打开哪个地址，默认首页")
    ap.add_argument("--json-url", default="https://linux.do/c/develop/4.json?page=0&order=created",
                    help="首页诊断完后顺带试一次这个 .json 地址")
    ap.add_argument("--profile", default=".cache/chrome-linux-do")
    ap.add_argument("--topic", default=None, help="按哪个主题档案读配置，默认 config.yaml")
    ap.add_argument("--chrome-path", default="")
    ap.add_argument("--timeout", type=float, default=30, help="单次 get() 的超时秒数")
    ap.add_argument("--watch", type=float, default=45, help="打开后观察多少秒")
    ap.add_argument("--system-proxy", action="store_true", help="让 Chrome 读系统代理（默认直连）")
    ap.add_argument("--fresh", action="store_true", help="用全新的临时 profile，排除旧 Cookie 的影响")
    ap.add_argument("--bare", action="store_true",
                    help="完全不加启动参数（不用 --no-proxy-server、不关图片等），用来判断是不是参数导致的问题")
    ap.add_argument("--proxy", default="", help="给 Chrome 和探测都指定代理，如 http://127.0.0.1:7897")
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument("--cookie", action="store_true",
                    help="不起浏览器，只用 .env 里的 LINUXDO_COOKIE + LINUXDO_UA 验证 Cookie 是否有效")
    args = ap.parse_args()

    if args.cookie:
        # 只认显式写出来的 .json 地址；默认的首页地址要换成接口，否则校验的是 HTML 页面而不是数据
        url = args.url if ".json" in args.url else "https://linux.do/c/develop/4.json?page=0&order=created"
        return cookie_check(url)

    env = env_of()
    # 默认和真实运行保持一致：linux_do.use_proxy 为 false 时 Chrome 也直连（cfbrowser 就是这么传的）
    use_proxy = True
    try:
        from agent_collector import topics
        cfg, _ = topics.load(ROOT, args.topic, "config.yaml")
        use_proxy = bool(cfg["sources"]["linux_do"].get("use_proxy"))
    except Exception as e:
        log(f"读 config.yaml 失败，按走代理处理：{e}")
    proxy = args.proxy or (env.get("PROXY_URL") if use_proxy else None) or None
    log(f"项目目录：{ROOT}")
    log(f"linux_do.use_proxy = {use_proxy}；本次 Chrome 用：{proxy or '直连'}")
    log(f".env 里的 PROXY_URL：{env.get('PROXY_URL') or '未配置'}")
    log(probe_socket("linux.do"))
    log()

    probe_ips(proxy)
    probe_hosts(proxy)
    pure_http(args.url, None, timeout=12)          # 直连
    if env.get("PROXY_URL") and env.get("PROXY_URL") != proxy:
        pure_http(args.url, env["PROXY_URL"], timeout=12)   # 另一条出口，用来对比

    rc = browser({"proxy": proxy}, proxy, args)

    if rc == 0 and args.json_url:
        log()
        log(f"⑦ 再试 .json：{args.json_url}")
        log("   （真实运行时走的就是这条；首页能过不代表 .json 能过）")
        args.url = args.json_url
        args.watch = 20
        args.keep_open = False
        browser({"proxy": proxy}, proxy, args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
