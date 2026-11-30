from __future__ import annotations

import json
import os
from datetime import datetime

from ..models import TZ
from .fetchers import FETCHERS

STATE_FILE = "comments_state.json"
BREAKER = 3  # 同一来源连续失败这么多次就停止该来源，剩余留给 --resume


def load_state(out_dir) -> dict:
    f = out_dir / STATE_FILE
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def save_state(out_dir, state: dict):
    """每处理完一条就整体原子写盘：先写临时文件再替换，中途中断也不会留下半个文件。"""
    f = out_dir / STATE_FILE
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, f)


def apply_state(results: dict, state: dict):
    for posts in results.values():
        for p in posts:
            s = state.get(f"{p.platform}:{p.post_id}")
            if not s:
                continue
            p.comments_status = s["status"]
            p.top_comments = s.get("comments", [])
            if s.get("summary"):
                p.summary = s["summary"]


def run_comments(results: dict, cfg: dict, env: dict, window, out_dir, log) -> dict:
    """对每个来源的热度前 N 条抓代表评论。返回 {来源: {done, failed, skipped, requests, notes}}。"""
    ccfg = cfg.get("comments", {})
    quotas = ccfg.get("quota", {})
    state = load_state(out_dir)
    apply_state(results, state)
    report = {}
    cands_by_name = {}
    for name, quota in quotas.items():
        posts = results.get(name)
        if posts is None:
            continue
        # results 已按站内热度降序。GitHub 取前 N；其它来源只在“有评论”的帖子里取前 N，避免配额浪费在零评论帖上
        pool = posts if name == "github" else [p for p in posts if p.comments_count > 0]
        cands = pool[:quota]
        todo = [p for p in cands if state.get(f"{p.platform}:{p.post_id}", {}).get("status") not in ("done", "skipped")]
        rep = {"requests": 0, "notes": []}
        report[name] = rep
        cands_by_name[name] = cands
        log(f"\n[评论·{name}] 候选 {len(cands)} 条，待处理 {len(todo)} 条")
        fetcher, fails, kinds = None, 0, {}
        for i, p in enumerate(todo, 1):
            key = f"{p.platform}:{p.post_id}"
            entry = {"at": datetime.now(TZ).isoformat(), "title": p.title}
            if fails >= BREAKER:
                entry.update(status="failed", error="同来源连续失败，已熔断未尝试，可用 --resume 继续")
            else:
                try:
                    if fetcher is None:
                        fetcher = FETCHERS[name](cfg["sources"][name], env, window, ccfg, log)
                    comments, summary = fetcher.fetch(p)
                    # 抓取成功但没有任何符合条件的评论（全是水评/无互动）记为 skipped，和“失败”区分开
                    if comments:
                        entry.update(status="done", comments=comments)
                    else:
                        entry.update(status="skipped", reason="没有符合条件的评论", comments=[])
                    if summary:
                        entry["summary"] = summary
                    fails = 0
                except Exception as e:  # 单条失败不影响其它
                    kind = getattr(e, "kind", "其它异常")
                    kinds[kind] = kinds.get(kind, 0) + 1
                    if getattr(e, "retryable", True) is False:
                        # 无权限/已删除：重试也没用，记为跳过，不计入熔断
                        entry.update(status="skipped", reason=str(e)[:300], kind=kind)
                        log(f"  -- 跳过 {p.title[:30]}（帖子 {p.post_id}）：{e}")
                    else:
                        fails += 1
                        entry.update(status="failed", error=str(e)[:300], kind=kind)
                        log(f"  !! 失败 {p.title[:30]}（帖子 {p.post_id}）：{e}")
            state[key] = entry
            save_state(out_dir, state)  # 增量落盘
            apply_state({name: [p]}, state)
            log(f"  [{i}/{len(todo)}] {entry['status']:<7} {p.title[:36]}"
                + (f"（{len(entry.get('comments', []))} 条评论）" if entry["status"] == "done" else ""))
        if fetcher:
            rep["requests"] = fetcher.requests
            rep["notes"] = fetcher.notes
            if kinds:
                rep["notes"].append("未成功的原因统计：" + "、".join(f"{k}×{n}" for k, n in kinds.items()))
            if fails >= BREAKER:
                rep["notes"].append("连续失败触发熔断，剩余帖子未抓取，可用 --resume 重试")

    for name in report:
        statuses = [state.get(f"{p.platform}:{p.post_id}", {}).get("status") for p in cands_by_name[name]]
        report[name].update({s: statuses.count(s) for s in ("done", "failed", "skipped")})
    return report
