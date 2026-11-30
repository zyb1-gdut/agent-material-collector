#!/usr/bin/env python3
"""诊断掘金翻页和 LINUX DO 的 403。只发少量请求，输出可直接贴回聊天。"""
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from collect import load_env  # noqa: E402

env = load_env(Path(__file__).parent / ".env")
print("系统代理环境变量:", {k: v for k, v in os.environ.items() if "proxy" in k.lower()} or "无")

print("\n=== 掘金：查询 'AI Agent'，看每页返回 ===")
c = httpx.Client(headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json",
                          "Origin": "https://juejin.cn"}, timeout=20)
cursor = "0"
for page in range(1, 4):
    r = c.post("https://api.juejin.cn/search_api/v1/search", json={
        "key_word": "AI Agent", "id_type": 2, "cursor": cursor, "limit": 20,
        "search_type": 0, "sort_type": 1, "period_type": 0})
    j = r.json()
    arts = [x["result_model"]["article_info"] for x in j.get("data", [])
            if x.get("result_type") == 2 and x.get("result_model", {}).get("article_info")]
    ts = [datetime.fromtimestamp(int(a["ctime"])).strftime("%m-%d %H:%M") for a in arts]
    print(f"p{page}: http={r.status_code} err_no={j.get('err_no')} has_more={j.get('has_more')} "
          f"n={len(arts)} 最新={ts[:1]} 最旧={ts[-1:]} 全部={ts}")
    cursor = j.get("cursor", "0")
    time.sleep(1.5)

print("\n=== LINUX DO：连续 3 次请求，间隔 8 秒 ===")
from curl_cffi import requests as cr  # noqa: E402
s = cr.Session(impersonate="chrome", timeout=25)
for i in range(3):
    r = s.get("https://linux.do/latest.json", params={"page": i})
    h = r.headers
    print(f"第{i + 1}次: http={r.status_code} cf-mitigated={h.get('cf-mitigated')} "
          f"server={h.get('server')} retry-after={h.get('retry-after')}")
    print("   body:", r.text[:160].replace("\n", " "))
    time.sleep(8)
