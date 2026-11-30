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
from agent_collector.comments import run_comments
from agent_collector.export import write_markdown, write_xlsx
from agent_collector.keywords import KeywordMatcher
from agent_collector.models import TZ, Post, Window

HEAT = {
    "github": lambda p: p.extra.get("heat_per_day", p.stars_or_collects),  # 日均涨星/Trending 涨星，避免老牌大仓库靠总星数霸榜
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


def save_all(out_dir: Path, run_id: str, window: Window, results: dict, stats: list):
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


def stage1(args, cfg, env, window):
    matcher = KeywordMatcher(cfg["keywords"], cfg.get("exclude_title", []))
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
        kept = [p for p in fetched if (name == "github" or window.contains(p)) and not matcher.excluded(p.title)
                and (name == "github" or p.matched_keywords)]
        kept.sort(key=HEAT[name], reverse=True)
        cap = cfg["sources"][name].get("max_per_author")
        if cap:  # 已按热度排序，同作者只保留最热的前 cap 篇
            seen, out, dropped = {}, [], 0
            for p in kept:
                a = p.extra.get("author_id") or p.extra.get("author")
                if a:
                    seen[a] = seen.get(a, 0) + 1
                    if seen[a] > cap:
                        dropped += 1
                        continue
                out.append(p)
            kept = out
            if dropped:
                adapter.notes.append(f"同一作者最多收录 {cap} 篇，丢弃了 {dropped} 篇")
        mk = cfg["sources"][name].get("max_keep")
        if mk and len(kept) > mk:
            adapter.notes.append(f"按热度只保留前 {mk} 条，截掉了 {len(kept) - mk} 条")
            kept = kept[:mk]
        results[name] = kept
        stats.append({"source": name, "requests": adapter.requests, "fetched": len(fetched),
                      "kept": len(kept), "status": status, "notes": adapter.notes})
    return results, stats


def load_run(out_dir: Path):
    """--resume：读回上次的帖子列表和时间窗口，只补做评论阶段。"""
    s = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
    w = s["window"]
    window = Window(start=datetime.fromisoformat(w["start"]), end=datetime.fromisoformat(w["end"]), mode=w["mode"])
    results = {st["source"]: [] for st in s["stats"]}
    for d in json.loads((out_dir / "posts.json").read_text(encoding="utf-8")):
        results.setdefault(d["platform"], []).append(Post.from_dict(d))
    return window, results, s["stats"]


def main():
    ap = argparse.ArgumentParser(description="AI Agent 素材采集（列表+热度，再抓代表评论）")
    ap.add_argument("--days", type=float, default=3)
    ap.add_argument("--hours", type=float)
    ap.add_argument("--start", help="起始时间，如 2026-11-20 或 2026-11-20T08:00（默认东八区）")
    ap.add_argument("--end", help="结束时间，默认现在")
    ap.add_argument("--mode", choices=["created", "active"], default="created",
                    help="created=窗口内新发布；active=窗口内有更新/回复")
    ap.add_argument("--sources", default=",".join(ADAPTERS), help="逗号分隔：" + ",".join(ADAPTERS))
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--out", default="output")
    ap.add_argument("--top", type=int, default=15, help="（保留参数，已不影响输出）")
    ap.add_argument("--run-id", help="输出目录名，默认用当前时间；网页启动时由服务指定")
    ap.add_argument("--no-comments", action="store_true", help="只采集列表，不抓评论")
    ap.add_argument("--resume", metavar="RUN_ID", help="接着某次采集继续抓评论（只重试未完成和失败的）")
    ap.add_argument("--no-proxy", action="store_true", help="忽略 .env 里的 PROXY_URL（排查网络时用）")
    args = ap.parse_args()

    root = Path(__file__).parent
    cfg = yaml.safe_load((root / args.config).read_text(encoding="utf-8"))
    env = load_env(root / ".env")
    if args.no_proxy:
        env.pop("PROXY_URL", None)

    if args.resume:
        run_id = args.resume
        out_dir = root / args.out / run_id
        window, results, stats = load_run(out_dir)
        log(f"继续 {run_id} 的评论采集，窗口 {window.start:%m-%d %H:%M} ~ {window.end:%m-%d %H:%M}")
    else:
        window = build_window(args)
        log(f"时间窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{window.mode}）")
        results, stats = stage1(args, cfg, env, window)
        run_id = args.run_id or datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        out_dir = root / args.out / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        save_all(out_dir, run_id, window, results, stats)  # 列表阶段先落盘，评论阶段失败也不丢

    if not args.no_comments:
        report = run_comments(results, cfg, env, window, out_dir, log)
        for s in stats:
            if s["source"] in report:
                s["comments"] = report[s["source"]]
        save_all(out_dir, run_id, window, results, stats)

    log("\n===== 汇总 =====")
    for s in stats:
        line = f"{s['source']:<9} 请求 {s['requests']:<3} 抓取 {s['fetched']:<4} 窗口内 {s['kept']:<4} {s['status']}"
        c = s.get("comments")
        if c:
            line += f" | 评论 成功{c.get('done', 0)} 失败{c.get('failed', 0)} 跳过{c.get('skipped', 0)}"
        log(line)
        for n in s["notes"] + (c["notes"] if c else []):
            log(f"          提示：{n}")
    log(f"\n输出目录：{out_dir}")


if __name__ == "__main__":
    main()
