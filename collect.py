#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from agent_collector.adapters import ADAPTERS
from agent_collector.export import write_markdown, write_xlsx
from agent_collector.keywords import KeywordMatcher
from agent_collector.models import TZ, Window

HEAT = {
    "github": lambda p: p.stars_or_collects,
    "linux_do": lambda p: p.likes * 3 + p.comments_count,
    "v2ex": lambda p: p.comments_count,
    "juejin": lambda p: p.likes + p.stars_or_collects,
    "csdn": lambda p: p.likes + p.stars_or_collects,
}


def log(msg: str):
    print(msg, file=sys.stderr, flush=True)


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("GITHUB_TOKEN", "V2EX_TOKEN", "LINUXDO_COOKIE", "LINUXDO_UA", "PROXY_URL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return {k: v for k, v in env.items() if v}


def parse_dt(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt


def build_window(args) -> Window:
    end = parse_dt(args.end) if args.end else datetime.now(TZ)
    if args.start:
        start = parse_dt(args.start)
    elif args.hours:
        start = end - timedelta(hours=args.hours)
    else:
        start = end - timedelta(days=args.days)
    return Window(start=start, end=end, mode=args.mode)


def write_preview(path: Path, window: Window, results: dict, stats: list, top: int):
    L = [f"# Agent 素材采集预览",
         f"- 窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{window.mode}）", ""]
    L += ["| 来源 | 请求数 | 抓取 | 窗口内 | 状态 |", "|---|---|---|---|---|"]
    for s in stats:
        L.append(f"| {s['source']} | {s['requests']} | {s['fetched']} | {s['kept']} | {s['status']} |")
    for s in stats:
        for n in s["notes"]:
            L.append(f"\n> {s['source']}：{n}")
    for name, posts in results.items():
        L += ["", f"## {name}（{len(posts)} 条，展示前 {min(top, len(posts))}）", ""]
        for i, p in enumerate(posts[:top], 1):
            m = f"浏览 {p.views} | 赞 {p.likes} | 评论 {p.comments_count} | 收藏/Star {p.stars_or_collects}"
            L.append(f"{i}. [{p.title}]({p.url})  \n   {p.published_at.astimezone(TZ):%m-%d %H:%M} | {m} | 命中：{', '.join(p.matched_keywords)}")
            if p.summary:
                L.append(f"   > {p.summary[:120].replace(chr(10), ' ')}")
    path.write_text("\n".join(L), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="AI Agent 素材采集（第一阶段：列表 + 热度）")
    ap.add_argument("--days", type=float, default=3)
    ap.add_argument("--hours", type=float)
    ap.add_argument("--start", help="起始时间，如 2026-11-20 或 2026-11-20T08:00（默认东八区）")
    ap.add_argument("--end", help="结束时间，默认现在")
    ap.add_argument("--mode", choices=["created", "active"], default="created",
                    help="created=窗口内新发布；active=窗口内有更新/回复")
    ap.add_argument("--sources", default=",".join(ADAPTERS), help="逗号分隔：" + ",".join(ADAPTERS))
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--out", default="output")
    ap.add_argument("--top", type=int, default=15, help="预览中每个来源展示条数")
    ap.add_argument("--run-id", help="输出目录名，默认用当前时间；网页启动时由服务指定")
    args = ap.parse_args()

    root = Path(__file__).parent
    cfg = yaml.safe_load((root / args.config).read_text(encoding="utf-8"))
    env = load_env(root / ".env")
    window = build_window(args)
    matcher = KeywordMatcher(cfg["keywords"], cfg.get("exclude_title", []))
    log(f"时间窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{window.mode}）")

    results, stats = {}, []
    for name in [s.strip() for s in args.sources.split(",") if s.strip()]:
        log(f"\n[{name}]")
        adapter = ADAPTERS[name](cfg["sources"][name], env, window, matcher, log)
        status = "ok"
        try:
            adapter.run()
        except Exception as e:
            status = f"出错：{e}"
            log(f"  !! {status}")
        fetched = list(adapter.posts.values())
        kept = [p for p in fetched if window.contains(p) and not matcher.excluded(p.title)
                and (name == "github" or p.matched_keywords)]
        kept.sort(key=HEAT[name], reverse=True)
        results[name] = kept
        stats.append({"source": name, "requests": adapter.requests, "fetched": len(fetched),
                      "kept": len(kept), "status": status, "notes": adapter.notes})

    run_id = args.run_id or datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
    out_dir = root / args.out / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "stats.json").write_text(json.dumps({
        "run_id": run_id,
        "finished_at": datetime.now(TZ).isoformat(),
        "window": {"start": window.start.isoformat(), "end": window.end.isoformat(), "mode": window.mode},
        "stats": stats,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "posts.json").write_text(
        json.dumps([p.to_dict() for ps in results.values() for p in ps], ensure_ascii=False, indent=2),
        encoding="utf-8")
    write_markdown(out_dir / "result.md", window, results, stats)
    write_xlsx(out_dir / "result.xlsx", window, results)

    log("\n===== 汇总 =====")
    for s in stats:
        log(f"{s['source']:<9} 请求 {s['requests']:<3} 抓取 {s['fetched']:<4} 窗口内 {s['kept']:<4} {s['status']}")
        for n in s["notes"]:
            log(f"          提示：{n}")
    log(f"\n输出目录：{out_dir}")


if __name__ == "__main__":
    main()
