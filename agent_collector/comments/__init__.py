from __future__ import annotations

import json
import os
from datetime import datetime

from ..http import Track
from ..issues import IssueLog, classify, status_of
from ..models import TZ
from .fetchers import FETCHERS

STATE_FILE = "comments_state.json"
BREAKER = 3  # 同一来源连续失败这么多次就停止该来源，剩余留给 --resume
DONE = ("done", "skipped", "cached")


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
            if s.get("gh_links"):
                p.extra["gh_links"] = s["gh_links"]


def run_comments(results: dict, cfg: dict, env: dict, window, out_dir, log, history=None, issues=None) -> dict:
    """对每个来源抓代表评论。返回 {来源: {done, failed, skipped, cached, requests, notes}}。

    名额分配：🆕 新上榜和 📈 热度飙升优先，不够再用老面孔补；已有历史评论缓存的老面孔直接复用，
    不发请求也不占名额。
    """
    issues = issues if issues is not None else IssueLog()
    ccfg = cfg.get("comments", {})
    quotas = ccfg.get("quota", {})
    state = load_state(out_dir)
    report, considered = {}, {}
    # --resume 时问题日志可能不全（上次中途中断），按状态文件把失败/无权限的条目补回去
    have = {i.get("key") for i in issues.items if i["stage"] == "评论抓取"}
    for k, e in state.items():
        if e.get("kind") and e["status"] in ("failed", "skipped") and k not in have:
            issues.add(k.split(":", 1)[0], "评论抓取", "失败" if e["status"] == "failed" else "跳过", e["kind"],
                       title=e.get("title", ""), url=e.get("url", ""), status=e.get("code", ""),
                       detail=e.get("detail", ""), key=k)

    for name in ccfg.get("never", []):  # 永久不采集评论的来源（如 CSDN）
        for p in results.get(name, []):
            p.comments_status = "disabled"
    apply_state(results, state)

    for name, quota in quotas.items():
        posts = results.get(name)
        if posts is None:
            continue
        # 每个来源内部仍按站内热度排序；GitHub 取前 N，其它来源只在“有评论”的帖子里取，避免名额浪费在零评论帖上
        pool = posts if name == "github" else [p for p in posts if p.comments_count > 0]

        # 先把老面孔的历史缓存落进状态（只做一次，--resume 时已在状态里）
        cached = []
        for p in pool:
            key = f"{p.platform}:{p.post_id}"
            if state.get(key, {}).get("status") == "cached":
                cached.append(p)
            elif p.dynamic == "old" and history and key not in state:
                hit = history.get_cached_comments(p.platform, p.post_id)
                if hit:
                    comments, summary, at, links = hit
                    state[key] = {"at": datetime.now(TZ).isoformat(), "title": p.title, "status": "cached",
                                  "comments": comments, "cached_at": datetime.fromtimestamp(at, TZ).isoformat(),
                                  **({"summary": summary} if summary else {}), **({"gh_links": links} if links else {})}
                    cached.append(p)
        if cached:
            save_state(out_dir, state)
            apply_state({name: cached}, state)

        # 名额：新上榜/飙升优先（按热度从高到低）；剩余名额才用没有缓存的老面孔补，
        # 且老面孔要评论数达到门槛（GitHub 不限），不够就不硬凑；缓存复用的不占名额
        min_c = ccfg.get("old_fill_min_comments", 3)
        cached_keys = {id(p) for p in cached}
        # 跨平台共振的素材也算“值得优先看”，和新上榜、飙升同等对待
        hot = lambda p: p.dynamic != "old" or bool(p.extra.get("resonance"))
        fresh_list = [p for p in pool if id(p) not in cached_keys and hot(p)]
        old_list = [p for p in pool if id(p) not in cached_keys and not hot(p)
                    and (name == "github" or p.comments_count >= min_c)]
        cands = (fresh_list + old_list)[:quota]
        skipped_cold = sum(1 for p in pool if id(p) not in cached_keys and not hot(p)
                           and name != "github" and p.comments_count < min_c)
        todo = [p for p in cands if state.get(f"{p.platform}:{p.post_id}", {}).get("status") not in DONE]
        rep = {"requests": 0, "notes": []}
        report[name] = rep
        considered[name] = cands + cached
        fresh = sum(1 for p in cands if hot(p))
        log(f"\n[评论·{name}] 抓取候选 {len(cands)}/{quota} 条（新上榜/飙升/共振 {fresh} 条，老面孔补位 {len(cands) - fresh} 条），"
            f"复用历史缓存 {len(cached)} 条，待处理 {len(todo)} 条")
        if skipped_cold:
            rep["notes"].append(f"{skipped_cold} 条老面孔评论数不足 {min_c}，未补位")
        fetcher, fails, kinds = None, 0, {}
        with Track() as tk:
            for i, p in enumerate(todo, 1):
                key = f"{p.platform}:{p.post_id}"
                entry = {"at": datetime.now(TZ).isoformat(), "title": p.title, "url": p.url}
                issues.drop(key, "评论抓取")  # 这一条重新处理了，先清掉它以前的记录（--resume 重试成功后不再残留）
                if fails >= BREAKER:
                    entry.update(status="failed", error="同来源连续失败，已熔断未尝试，可用 --resume 继续", kind="熔断未尝试")
                    issues.add(name, "评论抓取", "失败", "熔断未尝试", title=p.title, url=p.url, key=key,
                               detail="同来源连续失败 3 次，之后的帖子没有尝试，可用 --resume 继续")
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
                        if p.extra.get("gh_links") and name == "linux_do":   # 主帖链接，供共振使用；复用缓存时也要带上
                            entry["gh_links"] = p.extra["gh_links"]
                        fails = 0
                    except Exception as e:  # 单条失败不影响其它
                        kind = classify(e)
                        kinds[kind] = kinds.get(kind, 0) + 1
                        code = getattr(e, "status", "") or status_of(str(e))
                        detail = getattr(e, "summary", "") or str(e)
                        if getattr(e, "retryable", True) is False:
                            # 无权限/已删除：重试也没用，记为跳过，不计入熔断
                            entry.update(status="skipped", reason=str(e)[:300], kind=kind, code=code, detail=detail[:500])
                            issues.add(name, "评论抓取", "跳过", kind, title=p.title, url=p.url, status=code,
                                       detail=detail, key=key)
                            log(f"  -- 跳过 {p.title[:30]}（帖子 {p.post_id}）：{e}")
                        else:
                            fails += 1
                            entry.update(status="failed", error=str(e)[:300], kind=kind, code=code, detail=detail[:500])
                            issues.add(name, "评论抓取", "失败", kind, title=p.title, url=p.url, status=code,
                                       detail=detail, key=key)
                            log(f"  !! 失败 {p.title[:30]}（帖子 {p.post_id}）：{e}")
                state[key] = entry
                save_state(out_dir, state)  # 增量落盘
                apply_state({name: [p]}, state)
                if history and entry["status"] in ("done", "skipped") and entry.get("kind") is None:
                    # 成功抓到、或抓到了但确认没有合格评论，都写进缓存；无权限/失败不缓存（下次值得重试）
                    history.save_comments(p.platform, p.post_id, entry.get("comments", []), entry.get("summary"),
                                          links=entry.get("gh_links"))
                log(f"  [{i}/{len(todo)}] {entry['status']:<7} {p.title[:36]}"
                    + (f"（{len(entry.get('comments', []))} 条评论）" if entry["status"] == "done" else ""))
        rep["timing"] = tk.as_dict()
        for level, kind, detail in (fetcher.drain_events() if fetcher and hasattr(fetcher, "drain_events") else []):
            issues.add(name, "Cloudflare 浏览器兜底", level, kind, detail=detail)
            rep["notes"].append(f"{kind}：{detail}")
        if fetcher:
            rep["requests"] = fetcher.requests
            rep["notes"] += fetcher.notes
            if kinds:
                rep["notes"].append("未成功的原因统计：" + "、".join(f"{k}×{n}" for k, n in kinds.items()))
            if fails >= BREAKER:
                rep["notes"].append("连续失败触发熔断，剩余帖子未抓取，可用 --resume 重试")
        if cached:
            rep["notes"].append(f"{len(cached)} 条老面孔复用了历史评论缓存，未发请求")

    for name in report:
        statuses = [state.get(f"{p.platform}:{p.post_id}", {}).get("status") for p in considered[name]]
        report[name].update({s: statuses.count(s) for s in ("done", "failed", "skipped", "cached")})
    return report
