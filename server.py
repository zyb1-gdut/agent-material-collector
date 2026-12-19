#!/usr/bin/env python3
"""本地网页入口：python server.py  然后浏览器打开 http://127.0.0.1:8765

只用标准库。采集仍由 collect.py 完成，这里只负责启动子进程、转发日志、读取历史结果。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from agent_collector.adapters import ADAPTERS
from agent_collector import topics
from agent_collector.export import find_output
from agent_collector.models import TZ

ROOT = Path(__file__).parent
OUT = ROOT / "output"
WEB = ROOT / "web"
RUN_ID = re.compile(r"^\d{8}_\d{6}$")
DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2})?$")


class Job:
    """同一时间只允许一个采集任务。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.run_id: str | None = None
        self.lines: list[str] = []
        self.returncode: int | None = None
        self.cancelled = False

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, cmd: list[str], run_id: str):
        with self.lock:
            self.run_id, self.lines, self.returncode, self.cancelled = run_id, [], None, False
            self.proc = subprocess.Popen(
                cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", bufsize=1,
            )
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen):
        for line in proc.stdout:
            self.lines.append(line.rstrip("\n"))
        self.returncode = proc.wait()

    def cancel(self):
        if self.running:
            self.cancelled = True
            self.proc.terminate()


JOB = Job()


def build_command(body: dict) -> tuple[list[str], str]:
    """把网页表单转成 collect.py 的参数。所有值都校验后才拼接，不经过 shell。"""
    run_id = datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
    cmd = [sys.executable, "-u", "collect.py", "--run-id", run_id]

    topic = body.get("topic") or ""
    if topic and topic not in topics.list_topics(ROOT):
        raise ValueError(f"没有这个主题：{topic}")
    if topic:
        cmd += ["--topic", topic]

    mode = body.get("mode", "created")
    if mode not in ("created", "active"):
        raise ValueError("mode 只能是 created 或 active")
    cmd += ["--mode", mode]

    sources = body.get("sources") or list(ADAPTERS)
    if not isinstance(sources, list) or not sources or any(s not in ADAPTERS for s in sources):
        raise ValueError("sources 包含未知来源")
    cmd += ["--sources", ",".join(sources)]

    if body.get("start"):
        for key in ("start", "end"):
            v = body.get(key)
            if v:
                if not isinstance(v, str) or not DATETIME.match(v):
                    raise ValueError(f"{key} 格式应为 2026-11-20 或 2026-11-20T08:00")
                cmd += [f"--{key}", v.replace(" ", "T")]
    else:
        hours = float(body.get("hours") or 72)
        if not 1 <= hours <= 24 * 60:
            raise ValueError("时间范围需在 1 小时到 60 天之间")
        cmd += ["--hours", str(hours)]

    cmd += ["--top", "500"]
    if body.get("comments") is False:
        cmd.append("--no-comments")
    if body.get("record") is False:
        cmd.append("--no-record")
    return cmd, run_id


def list_runs() -> list[dict]:
    runs = []
    for d in sorted(OUT.glob("*_*"), reverse=True) if OUT.exists() else []:
        if not (RUN_ID.match(d.name) and (d / "posts.json").exists()):
            continue
        meta = {"run_id": d.name, "window": None, "counts": None}
        sf = d / "stats.json"
        if sf.exists():
            try:
                s = json.loads(sf.read_text(encoding="utf-8"))
                meta["window"] = s.get("window")
                meta["counts"] = {x["source"]: x["kept"] for x in s.get("stats", [])}
            except (ValueError, KeyError):
                pass
        runs.append(meta)
    return runs[:50]


def load_run(run_id: str) -> dict | None:
    d = OUT / run_id
    if not RUN_ID.match(run_id) or not (d / "posts.json").exists():
        return None
    stats = None
    if (d / "stats.json").exists():
        stats = json.loads((d / "stats.json").read_text(encoding="utf-8"))
    return {"run_id": run_id, "stats": stats,
            "posts": json.loads((d / "posts.json").read_text(encoding="utf-8"))}


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentCollector"

    def log_message(self, fmt, *args):
        pass

    # 只接受发给本机地址的请求，防止 DNS 重绑定和其他网页跨站调用
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        if host not in ("127.0.0.1", "localhost"):
            return False
        if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            return False
        return True

    def _send(self, code: int, payload, ctype="application/json; charset=utf-8"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
        if u.path == "/api/config":
            return self._send(200, {"sources": list(ADAPTERS), "env": self._env_hints(),
                                    "topics": topics.list_topics(ROOT), "default_topic": topics.DEFAULT})
        if u.path == "/api/status":
            since = int(parse_qs(u.query).get("since", ["0"])[0] or 0)
            return self._send(200, {
                "running": JOB.running, "run_id": JOB.run_id, "returncode": JOB.returncode,
                "cancelled": JOB.cancelled, "lines": JOB.lines[since:], "next": len(JOB.lines),
            })
        if u.path == "/api/runs":
            return self._send(200, list_runs())
        m = re.match(r"^/download/(\d{8}_\d{6})/(xlsx|md)$", u.path)
        if m:
            f = find_output(OUT / m.group(1), m.group(2))
            if not f:
                return self._send(404, {"error": "not found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            # 文件名含中文，用 RFC 5987 的 filename* 编码，浏览器才能正确显示
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(f.name)}")
            self.send_header("Content-Length", str(f.stat().st_size))
            self.end_headers()
            self.wfile.write(f.read_bytes())
            return
        if u.path.startswith("/api/runs/"):
            run = load_run(u.path.rsplit("/", 1)[-1])
            return self._send(200, run) if run else self._send(404, {"error": "not found"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            return self._send(415, {"error": "需要 JSON 请求"})
        u = urlparse(self.path)
        if u.path == "/api/cancel":
            JOB.cancel()
            return self._send(200, {"ok": True})
        if u.path == "/api/run":
            if JOB.running:
                return self._send(409, {"error": "已有采集在运行，请等它结束或先停止"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                cmd, run_id = build_command(body)
            except (ValueError, TypeError) as e:
                return self._send(400, {"error": str(e)})
            JOB.start(cmd, run_id)
            return self._send(200, {"run_id": run_id})
        self._send(404, {"error": "not found"})

    @staticmethod
    def _env_hints() -> dict:
        """只告诉页面哪些凭证已配置，不返回内容。"""
        env_file = ROOT / ".env"
        found = {}
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    found[k.strip()] = bool(v.strip())
        return {k: found.get(k, False) for k in ("GITHUB_TOKEN", "V2EX_TOKEN", "LINUXDO_COOKIE", "PROXY_URL")}


def reexec_in_venv():
    """用 `python server.py` 启动时，如果当前解释器不是项目 .venv 里的那个，就换成它再启动。

    网页触发的采集是用本进程的 sys.executable 去跑 collect.py 的。以前用错解释器（比如 conda base 或系统 python3），
    依赖不全的运行会安静地少掉整个来源——LINUX DO 直接报 No module named 'curl_cffi'，其他来源看着却都正常。
    """
    venv = ROOT / ".venv" / "bin" / "python"
    if not venv.exists() or os.environ.get("_COLLECTOR_REEXEC"):
        return
    try:
        if Path(sys.executable).resolve() == venv.resolve():
            return
    except OSError:
        pass
    os.environ["_COLLECTOR_REEXEC"] = "1"
    print(f"当前解释器是 {sys.executable}，改用项目虚拟环境重新启动：{venv}", flush=True)
    try:
        os.execv(str(venv), [str(venv), "-u", *sys.argv])
    except OSError as e:
        print(f"切换失败（{e}），继续用当前解释器启动", flush=True)
        os.environ.pop("_COLLECTOR_REEXEC", None)


def dep_check():
    """网页里每次采集都是用启动本服务的这个 Python 跑 collect.py。
    如果它不是项目 .venv 里的那个，缺依赖的运行会安静地少掉整个来源（比如 LINUX DO 报 No module named 'curl_cffi'），
    所以启动时就把话说在前面。"""
    import importlib
    need = {"httpx": "所有来源", "yaml": "主题配置", "openpyxl": "Excel 导出", "curl_cffi": "LINUX DO"}
    missing = []
    for mod, use in need.items():
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(f"{mod}（{use}）")
    try:
        importlib.import_module("DrissionPage")
    except ImportError:
        print("提示：没装 DrissionPage，LINUX DO 遇到 Cloudflare 质询时没有浏览器兜底（有 Cookie 时用不到）")
    print(f"Python：{sys.executable}")
    if missing:
        print("!! 这个 Python 缺依赖：" + "、".join(missing))
        print("   网页触发的采集会用它来跑 collect.py，缺的模块对应的来源会直接失败。")
        print("   正确做法：停掉本服务，在项目目录执行 source .venv/bin/activate 后重新 python server.py")
        print(f"   或者直接用虚拟环境里的解释器启动：{ROOT / '.venv' / 'bin' / 'python'} server.py")
    else:
        print("依赖检查通过")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args()
    reexec_in_venv()
    dep_check()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"采集台已启动：{url}（Ctrl+C 退出）")
    if not args.no_open:
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        JOB.cancel()
        print("\n已退出")


if __name__ == "__main__":
    main()
