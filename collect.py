#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from agent_collector.adapters import ADAPTERS
from agent_collector.comments import run_comments
from agent_collector.dedupe import dedupe_same_author
from agent_collector.export import output_stem, write_markdown, write_xlsx
from agent_collector.export import NAMES
from agent_collector.history import DYNAMIC_LABEL, History
from agent_collector.http import Track, check_proxy
from agent_collector.issues import IssueLog, classify, status_of
from agent_collector.keywords import KeywordMatcher
from agent_collector import cfbrowser, resonance, topics
from agent_collector.models import TZ, Post, Window
from agent_collector.translate import Translator

HEAT = {
    "github": lambda p: p.extra.get("heat_per_day", p.stars_or_collects),  # 日均涨星/Trending 涨星，避免老牌大仓库靠总星数霸榜
    "linux_do": lambda p: p.likes * 3 + p.comments_count,
    "v2ex": lambda p: p.comments_count,
    "juejin": lambda p: p.likes + p.stars_or_collects,
    "csdn": lambda p: p.likes + p.stars_or_collects,
}


def _fmt(sec) -> str:
    sec = int(round(sec or 0))
    return f"{sec // 60}分{sec % 60:02d}秒" if sec >= 60 else f"{sec}秒"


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


def build_window(args, cfg):
    end = parse_dt(args.end) if args.end else datetime.now(TZ)
    if args.start:
        start = parse_dt(args.start)
    elif args.hours:
        start = end - timedelta(hours=args.hours)
    else:
        days = args.days if args.days is not None else float(cfg.get("default_days") or 3)
        start = end - timedelta(days=days)
    return Window(start=start, end=end, mode=args.mode)


def save_all(out_dir: Path, run_id: str, window: Window, results: dict, stats: list, issues: IssueLog, meta: dict):
    now = datetime.now(TZ)
    meta["finished_at"] = now.isoformat(timespec="seconds")
    meta["duration_sec"] = round(meta.get("prior_sec", 0) + (time.time() - meta["_t0"]), 1)
    public_meta = {k: v for k, v in meta.items() if not k.startswith("_")}
    # 每条没收录的素材为什么被丢掉（窗口外/黑名单命中了哪条正则/关键词未命中/同作者限额），单独落一个文件，
    # 方便调完规则后核对“哪几篇被误杀”。第二次保存（评论阶段）时 stats 里已经没有这部分，不要覆盖掉。
    drops = [d for s in stats for d in (s.pop("dropped", None) or [])]
    if drops:
        (out_dir / "dropped.json").write_text(json.dumps(drops, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "stats.json").write_text(json.dumps({
        "run_id": run_id,
        "finished_at": meta["finished_at"],
        "window": {"start": window.start.isoformat(), "end": window.end.isoformat(), "mode": window.mode},
        "meta": public_meta,
        "stats": stats,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "posts.json").write_text(
        json.dumps([p.to_dict() for ps in results.values() for p in ps], ensure_ascii=False, indent=2),
        encoding="utf-8")
    issues.save(out_dir)
    for stale in list(out_dir.glob("* 技术素材采集.*")) + [out_dir / "result.md", out_dir / "result.xlsx"]:
        stale.unlink(missing_ok=True)  # --resume 时时间范围不变，但清掉旧命名的残留，避免同一目录里出现两份
    stem = output_stem(window, meta.get("topic_label", ""))
    write_markdown(out_dir / f"{stem}.md", window, results, stats)
    write_xlsx(out_dir / f"{stem}.xlsx", window, results, stats=stats, issues=issues.items, meta=public_meta)


def _matcher(cfg, name):
    """每个来源一个匹配器：主题/全局的关键词与黑名单打底，来源自己的配置再追加。

    require_title_match 和各来源的黑名单都只作用于该来源，不会串到别的来源上。
    """
    sc = cfg["sources"].get(name) or {}
    ex_t = list(cfg.get("exclude_title", [])) + list(sc.get("exclude_title", []))
    kw_rx = list(cfg.get("keyword_regex", [])) + list(sc.get("keyword_regex", []))
    ex_rx = list(cfg.get("exclude_title_regex", [])) + list(sc.get("exclude_title_regex", []))
    ex_tx = list(cfg.get("exclude_text_regex", [])) + list(sc.get("exclude_text_regex", []))
    return KeywordMatcher(cfg["keywords"], ex_t, kw_rx, ex_rx, ex_tx)


def _process_source(name, cfg, env, window, issues, phases):
    """一个来源的完整第一阶段：抓列表 → 校准 → 排序去重 → 截断 → 补全。在独立线程里运行，各来源互不等待。"""
    log(f"\n[{name}]")
    label = NAMES.get(name, name)
    matcher = _matcher(cfg, name)
    adapter = ADAPTERS[name](cfg["sources"][name], env, window, matcher, log)
    adapter.issues = issues
    status = "ok"
    with Track() as t_list:
        try:
            adapter.run()
        except Exception as e:
            detail = str(e)
            if "No module named" in detail:   # 常见于用错解释器：网页服务用的不是项目 .venv
                mod = detail.split("'")[1] if "'" in detail else "?"
                status = f"出错：缺少依赖 {mod}"
                detail += (f"｜当前 Python：{sys.executable}，缺 {mod}。网页触发的采集用的是启动 server.py 的解释器，"
                           f"请用项目 .venv 里的 python 启动它")
                log(f"  !! {status}（当前 Python 是 {sys.executable}）")
            else:
                status = f"出错：{e}"
                log(f"  !! {status}")
            issues.add(name, "列表抓取", "失败", classify(e), status=status_of(str(e)), detail=detail)
    phases.append({"name": f"{label}·抓取列表", **t_list.as_dict()})

    fetched = list(adapter.posts.values())
    # require_title_match：只认标题命中（长帖正文顺带提到关键词不算），用于 V2EX 这类有大量长文简历/推广帖的来源
    title_only = cfg["sources"][name].get("require_title_match")
    kept, dropped = [], []
    for p in fetched:
        if name != "github" and not window.contains(p):
            dropped.append((p, "窗口外", ""))
            continue
        why = matcher.why_excluded(p.title, p.summary_orig or p.summary)
        if why:
            dropped.append((p, "黑名单", why))
            continue
        if name != "github" and not (matcher.match(p.title) if title_only else p.matched_keywords):
            dropped.append((p, "关键词未命中", ""))
            continue
        kept.append(p)
    filters = {"黑名单/反刷星/标题过滤": adapter.dropped_count,
               "窗口外": sum(1 for _, r, _ in dropped if r == "窗口外"),
               "黑名单": sum(1 for _, r, _ in dropped if r == "黑名单"),
               "关键词未命中": sum(1 for _, r, _ in dropped if r == "关键词未命中")}
    log(f"  过滤：窗口外 {filters['窗口外']}，黑名单 {filters['黑名单']}，关键词未命中 {filters['关键词未命中']}"
        f"，来源内过滤 {filters['黑名单/反刷星/标题过滤']}")

    with Track() as t_fix:
        try:  # 二次校准（V2EX 的回复数）：必须在排序和去重之前，否则排名和“留评论最多的一条”都建立在过期数字上
            adapter.refresh(kept)
        except Exception as e:
            issues.add(name, "数据校准", "警告", classify(e), status=status_of(str(e)), detail=str(e))
            log(f"  !! 数据校准失败：{e}")
    if t_fix.requests:
        phases.append({"name": f"{label}·数据校准", **t_fix.as_dict()})

    kept.sort(key=lambda p: (HEAT[name](p), p.views), reverse=True)
    cap = cfg["sources"][name].get("max_per_author")
    thr = cfg["sources"][name].get("dedupe_same_author")
    if thr:  # 同作者重发的帖子只留评论最多的一条，必须在评论配额选择之前
        kept, merged = dedupe_same_author(kept, thr)
        filters["同作者重发合并"] = merged
        if merged:
            adapter.notes.append(f"同作者重复发帖已合并，去掉 {merged} 条")
    if cap:  # 已按热度排序，同作者只保留最热的前 cap 篇
        seen, out, n_cap = {}, [], 0
        for p in kept:
            a = p.extra.get("author_id") or p.extra.get("author")
            if a:
                seen[a] = seen.get(a, 0) + 1
                if seen[a] > cap:
                    n_cap += 1
                    dropped.append((p, "同作者限额", f"同一作者第 {seen[a]} 篇（上限 {cap}）"))
                    continue
            out.append(p)
        kept = out
        filters["同作者限额"] = n_cap
        if n_cap:
            adapter.notes.append(f"同一作者最多收录 {cap} 篇，丢弃了 {n_cap} 篇")
    mk = cfg["sources"][name].get("max_keep")
    if mk and len(kept) > mk:
        adapter.notes.append(f"按热度只保留前 {mk} 条，截掉了 {len(kept) - mk} 条")
        filters["按热度截断"] = len(kept) - mk
        for p in kept[mk:]:
            dropped.append((p, "按热度截断", f"排在 {mk} 名之后"))
        kept = kept[:mk]
    with Track() as t_enrich:  # 只对最终入选的素材补全（CSDN 的摘要和精确发布时间），避免对被截掉的几百篇白白发请求
        try:
            adapter.enrich(kept)
        except Exception as e:
            issues.add(name, "详情补全", "警告", classify(e), status=status_of(str(e)), detail=str(e))
            log(f"  !! 详情补全失败：{e}")
    if t_enrich.requests:
        phases.append({"name": f"{label}·详情补全", **t_enrich.as_dict()})

    stat = {"source": name, "requests": adapter.requests, "fetched": len(fetched),
            "kept": len(kept), "status": status, "notes": adapter.notes,
            "filters": {k: v for k, v in filters.items() if v},
            "dropped": [{"source": name, "reason": r, "rule": rule, "title": p.title,
                         "url": p.url,
                         "published_at": p.published_at.isoformat(timespec="seconds") if p.published_at else "",
                         "author": p.extra.get("author") or p.extra.get("author_id") or ""}
                        for p, r, rule in dropped[:600]]}
    return name, kept, stat


def proxy_preflight(cfg, env, names, log):
    """启动时先探一次代理，别等采集阶段每个请求各自重试 4 次才暴露。

    上过一次当：换成另一个代理客户端后 .env 的端口没改，7897 上还留着旧客户端，它收下 CONNECT
    却建不起隧道，于是 GitHub 和 V2EX 的每个请求都在 TLS 握手里断掉，白白烧掉 6 分半。
    """
    proxy = env.get("PROXY_URL")
    proxied = [n for n in names if cfg["sources"][n].get("use_proxy")]
    if not proxy or not proxied:
        return
    r = check_proxy(proxy, proxied)
    label = lambda p: NAMES.get(p["source"], p["source"])   # noqa: E731
    if r["ok"]:
        parts = [f"{label(p)} {('HTTP %s' % p['status']) if p['ok'] else '失败'}" for p in r["probes"]]
        log(f"代理预检通过（{r['elapsed']} 秒）：{proxy} → " + "，".join(parts))
        return
    log(f"!! 代理预检失败，已中止（用时 {r['elapsed']} 秒）：PROXY_URL={proxy}")
    if not r["tcp_ok"]:
        log(f"   {r['host']}:{r['port']} 连不上：{r['tcp_detail']}")
    else:
        log(f"   {r['host']}:{r['port']} 端口是通的，但建不起隧道：")
        for p in r["probes"]:
            log(f"     {label(p)}：{p['error']}")
    log("   常见原因：换过代理客户端，PROXY_URL 还指着旧端口（Clash Verge 混合端口 7897，v2rayN 是 10808）；")
    log("             或者旧客户端没退干净，两个代理在同一个出口上互相掐。")
    log("   处理：把代理客户端界面上写的「混合 / HTTP 端口」填进 .env 的 PROXY_URL 再重跑；")
    log("         如果本来就开了 TUN 全局接管，也可以本次直连：--no-proxy（或只让某几个来源直连 --direct github,v2ex）。")
    log("   想跳过预检：--no-proxy-check")
    sys.exit(2)


def stage1(args, cfg, env, window, issues: IssueLog, phases: list):
    names = [s.strip() for s in args.sources.split(",") if s.strip()]
    # 各来源访问的是不同的站点，互不影响，所以并行采集：总耗时取决于最慢的那个来源，而不是所有来源相加
    workers = max(1, min(int(cfg.get("parallel_sources", 5)), len(names)))
    t0 = time.time()
    if workers == 1:
        done = [_process_source(n, cfg, env, window, issues, phases) for n in names]
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            done = list(ex.map(lambda n: _process_source(n, cfg, env, window, issues, phases), names))
    wall = round(time.time() - t0, 1)
    results = {n: kept for n, kept, _ in done}
    stats = [st for _, _, st in done]
    return results, stats, wall


def load_run(out_dir: Path):
    """--resume：读回上次的帖子列表和时间窗口，只补做评论阶段。"""
    s = json.loads((out_dir / "stats.json").read_text(encoding="utf-8"))
    w = s["window"]
    window = Window(start=datetime.fromisoformat(w["start"]), end=datetime.fromisoformat(w["end"]), mode=w["mode"])
    results = {st["source"]: [] for st in s["stats"]}
    for d in json.loads((out_dir / "posts.json").read_text(encoding="utf-8")):
        results.setdefault(d["platform"], []).append(Post.from_dict(d))
    return window, results, s["stats"], s.get("meta", {})


def main():
    t0 = time.time()
    ap = argparse.ArgumentParser(description="AI Agent 素材采集（列表+热度，再抓代表评论）")
    ap.add_argument("--days", type=float, default=None,
                    help="从现在往前推的天数，默认 3；主题可以设 default_days 覆盖（seo_agent 是 30）")
    ap.add_argument("--hours", type=float)
    ap.add_argument("--start", help="起始时间，如 2026-11-20 或 2026-11-20T08:00（默认东八区）")
    ap.add_argument("--end", help="结束时间，默认现在")
    ap.add_argument("--mode", choices=["created", "active"], default="created",
                    help="created=窗口内新发布；active=窗口内有更新/回复")
    ap.add_argument("--sources", default=None,
                    help="逗号分隔：" + ",".join(ADAPTERS) + "；不填则用主题的 default_sources（没有就用全部）")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--topic", help="主题档案（topics/<名字>.yaml，如 seo_agent）；不填则用 config.yaml 里的默认 Agent 主题")
    ap.add_argument("--list-topics", action="store_true", help="列出可用主题后退出")
    ap.add_argument("--out", default="output")
    ap.add_argument("--top", type=int, default=15, help="（保留参数，已不影响输出）")
    ap.add_argument("--run-id", help="输出目录名，默认用当前时间；网页启动时由服务指定")
    ap.add_argument("--no-comments", action="store_true", help="只采集列表，不抓评论")
    ap.add_argument("--no-translate", action="store_true", help="不翻译 GitHub 的英文摘要和评论（也可在 config.yaml 的 translate.enabled 关掉）")
    ap.add_argument("--resume", metavar="RUN_ID", help="接着某次采集继续抓评论（只重试未完成和失败的）")
    ap.add_argument("--direct", metavar="来源", help="这次运行让指定来源直连、不走代理（逗号分隔，如 linux_do 或 linux_do,github），"
                    "相当于临时把它们的 use_proxy 设为 false；常用于代理出口 IP 被 Cloudflare 盯上时")
    ap.add_argument("--no-cf-browser", action="store_true",
                    help="这次运行关闭 LINUX DO 的 Cloudflare 浏览器兜底（相当于 cf_browser_fallback: false）")
    ap.add_argument("--cf-reset", action="store_true",
                    help="清空 Cloudflare 浏览器的持久 profile（Cookie 丢失、一直过不了盾时用），然后照常运行")
    ap.add_argument("--no-proxy", action="store_true", help="忽略 .env 里的 PROXY_URL（排查网络时用）")
    ap.add_argument("--no-proxy-check", action="store_true",
                    help="跳过启动时的代理预检（预检只发 1 个请求；通不过会直接中止，不再空转重试）")
    ap.add_argument("--no-record", action="store_true",
                    help="试运行：仍会对比历史打标签，但不把这次的结果写进历史库（也不更新评论缓存）")
    ap.add_argument("--seed-history", nargs="+", metavar="目录",
                    help="用以前的 output/<运行ID>/ 给历史库打底，然后退出，例如 --seed-history output/2026*")
    args = ap.parse_args()

    root = Path(__file__).parent
    if args.list_topics:
        for name, t in topics.list_topics(root).items():
            print(f"{name:<14} {t['title']}" + (f" — {t['description']}" if t.get("description") else ""))
            if t.get("default_sources"):
                print(f"{'':<14} 默认来源：{', '.join(t['default_sources'])}")
        return
    try:
        cfg, topic_name = topics.load(root, args.topic, args.config)
    except FileNotFoundError as e:
        sys.exit(str(e))
    if topic_name != topics.DEFAULT:
        log(f"主题：{cfg['topic']['title']}（{topic_name}）"
            + (f" — {cfg['topic']['description']}" if cfg["topic"].get("description") else ""))
    if not args.sources:  # 主题可以限定默认来源（如 seo_agent 只跑 github/v2ex/juejin）
        args.sources = ",".join(cfg.get("default_sources") or ADAPTERS)
        if cfg.get("default_sources"):
            log("来源：" + "，".join(NAMES.get(n, n) for n in cfg["default_sources"]) + "（主题默认）")
    unknown = [s.strip() for s in args.sources.split(",") if s.strip() and s.strip() not in ADAPTERS]
    if unknown:
        sys.exit(f"--sources 里有未知来源：{', '.join(unknown)}，可选：{', '.join(ADAPTERS)}")
    env = load_env(root / ".env")
    if args.no_proxy:
        env.pop("PROXY_URL", None)
    if args.no_cf_browser and "linux_do" in cfg["sources"]:
        cfg["sources"]["linux_do"]["cf_browser_fallback"] = False
    ld = cfg["sources"].get("linux_do") or {}
    if ld.get("cf_browser_profile_dir"):
        # 相对路径按项目根目录解析：网页服务和命令行的工作目录不同，不能各自解释成不同地方
        prof = Path(ld["cf_browser_profile_dir"]).expanduser()
        ld["cf_browser_profile_dir"] = str(prof if prof.is_absolute() else root / prof)
        if args.cf_reset:
            shutil.rmtree(ld["cf_browser_profile_dir"], ignore_errors=True)
            log(f"已清空 Cloudflare 浏览器的 profile：{ld['cf_browser_profile_dir']}（下次运行需要重新过盾）")
    for name in [s.strip() for s in (args.direct or "").split(",") if s.strip()]:
        if name not in cfg["sources"]:
            sys.exit(f"--direct 里的来源 {name!r} 不存在，可选：{', '.join(cfg['sources'])}")
        cfg["sources"][name]["use_proxy"] = False
    if not args.seed_history:
        picked = [s.strip() for s in args.sources.split(",") if s.strip()]
        state = {n: ("走代理" if env.get("PROXY_URL") and cfg["sources"][n].get("use_proxy") else "直连") for n in picked}
        log("网络：" + "，".join(f"{NAMES.get(n, n)} {v}" for n, v in state.items())
            + ("" if env.get("PROXY_URL") else "（.env 里没有 PROXY_URL，全部直连）"))
        if not args.no_proxy_check:
            proxy_preflight(cfg, env, picked, log)

    hcfg = cfg.get("history", {})
    hpath = root / hcfg.get("path", "history.db")
    if hpath.exists() and hpath.stat().st_size > 0 and not args.seed_history:
        # 正式运行前备份一份（滚动覆盖）：历史库是对比基线的唯一来源，误删或损坏后能直接拷回来
        shutil.copy2(hpath, hpath.with_name(hpath.name + ".bak"))
    history = History(hpath, hcfg, record=not (args.no_record or args.seed_history))

    if args.seed_history:
        dirs = [Path(p) for p in args.seed_history if Path(p).is_dir()]
        r = history.seed(dirs)
        log(f"已导入 {r['runs']} 次历史运行，{r['snapshots']} 条快照，{r['comments_cached']} 条评论缓存")
        if r["skipped"]:
            log(f"跳过了无法识别的目录：{', '.join(r['skipped'])}")
        log("提示：旧运行没有 max_keep 截断，里面排名靠后、当时并没展示给你的素材也被记成“见过”，"
            "它们以后出现会是老面孔而不是新上榜。V2EX 的旧数据回复数不精确，不会用作对比基线。")
        history.close()
        return

    meta = {"_t0": t0, "dry_run": bool(args.no_record), "resumed": bool(args.resume),
            "started_at": datetime.now(TZ).isoformat(timespec="seconds"), "phases": [],
            "topic": cfg.get("topic"), "topic_label": topics.label(cfg)}
    phases = meta["phases"]
    if args.resume:
        run_id = args.resume
        out_dir = root / args.out / run_id
        window, results, stats, old_meta = load_run(out_dir)
        meta.update({k: old_meta[k] for k in ("started_at", "dry_run") if k in old_meta})
        meta["prior_sec"] = old_meta.get("duration_sec", 0)
        meta["phases"] = phases = list(old_meta.get("phases", []))   # 续跑：保留上次已经记录的阶段耗时
        meta["resumed"] = True
        meta.setdefault("topic_label", "")
        issues = IssueLog.load(out_dir)
        log(f"继续 {run_id} 的评论采集，窗口 {window.start:%m-%d %H:%M} ~ {window.end:%m-%d %H:%M}")
        if not args.no_proxy_check:   # 续跑也要联网，但只探这次运行里真正有的来源
            proxy_preflight(cfg, env, [s["source"] for s in stats], log)
    else:
        window = build_window(args, cfg)
        if args.days is None and not args.hours and not args.start and cfg.get("default_days"):
            log(f"时间窗口：用主题默认的最近 {cfg['default_days']} 天（可用 --days 覆盖）")
        log(f"时间窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{window.mode}）")
        issues = IssueLog()
        results, stats, wall = stage1(args, cfg, env, window, issues, phases)
        meta["list_wall_sec"] = wall
        log(f"\n列表阶段完成，{len(stats)} 个来源并行，实际用时 {_fmt(wall)}")
        run_id = args.run_id or datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
        out_dir = root / args.out / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        # 先对比历史打标签（必须在写入本次快照之前），再落盘，最后才记入历史：
        # 这样输出写失败时，历史里不会留下“其实你没看到”的记录
        dyn = history.annotate(results, run_id)
        for s in stats:
            s["dynamic"] = dyn.get(s["source"])
        save_all(out_dir, run_id, window, results, stats, issues, meta)  # 列表阶段先落盘，评论阶段失败也不丢
        n = history.record(results, run_id)
        if args.no_record:
            log("试运行：本次结果没有写入历史库")
        elif n:
            log(f"已把 {n} 条素材的热度快照写入历史库")

    res_cfg = cfg.get("resonance", {})
    try:
        # 共振第一遍：只用列表阶段就有的强信号（V2EX 正文链接、各来源标题匹配仓库名），结果用来给评论名额排优先级
        rs = resonance.annotate(results, res_cfg)
        if not args.no_comments:
            report = run_comments(results, cfg, env, window, out_dir, log, history, issues)
            for s in stats:
                if s["source"] in report:
                    s["comments"] = report[s["source"]]
                    tm = report[s["source"]].get("timing")
                    if tm:
                        phases[:] = [x for x in phases if x["name"] != f"{NAMES.get(s['source'], s['source'])}·抓取评论"]
                        phases.append({"name": f"{NAMES.get(s['source'], s['source'])}·抓取评论", **tm})
        # 共振第二遍：评论阶段从 LINUX DO 主帖里取到了链接，补进去重新算（结果会覆盖第一遍）
        rs = resonance.annotate(results, res_cfg)
        meta["resonance"] = rs
        if rs["groups"]:
            log(f"\n[共振] 发现 {rs['groups']} 个跨平台话题，涉及 {rs['posts']} 条素材"
                f"（链接连接 {rs['link_edges']}，标题匹配 {rs['title_edges']}，合集帖忽略 {rs['roundups']}，同名仓库歧义跳过 {rs['ambiguous']}）")
        else:
            log("\n[共振] 本次没有发现跨平台话题")
        cfbrowser.close_all()   # LINUX DO 的列表和评论都做完了，关掉兜底用的 Chrome 并清理临时目录
        tcfg = cfg.get("translate", {})
        if tcfg.get("enabled") and not args.no_translate:
            posts = [p for src in tcfg.get("sources", ["github"]) for p in results.get(src, [])]
            if posts:
                log(f"\n[翻译] 对 {len(posts)} 条 GitHub 素材的英文摘要和代表评论做免费谷歌翻译")
                try:
                    with Track() as t_tr:
                        meta["translate"] = Translator(tcfg, env, history, issues, log).apply(posts)
                    phases.append({"name": "GitHub·翻译", **t_tr.as_dict()})
                    log(f"  翻译结果：{meta['translate']}")
                except Exception as e:  # 翻译是锦上添花，无论如何不能影响已经采到的数据
                    issues.add("github", "翻译", "失败", classify(e), detail=str(e))
                    log(f"  !! 翻译环节出错，保留原文：{e}")
    finally:
        cfbrowser.close_all()   # 无论怎样都要关：中途出错、Ctrl+C 也不能留下临时 Chrome
        save_all(out_dir, run_id, window, results, stats, issues, meta)
        history.close()

    log("\n===== 各阶段耗时（列表阶段是并行的，所以各来源耗时加起来会大于实际用时）=====")
    for ph in phases:
        extra = []
        if ph.get("wait"): extra.append(f"间隔等待 {_fmt(ph['wait'])}")
        if ph.get("backoff"): extra.append(f"重试退避 {_fmt(ph['backoff'])}")
        if ph.get("net"): extra.append(f"网络 {_fmt(ph['net'])}")
        if ph.get("retries"): extra.append(f"重试 {ph['retries']} 次")
        if ph.get("errors"): extra.append(f"请求异常 {ph['errors']} 次")
        if ph.get("browser"): extra.append(f"其中 {ph['browser']} 次走 Chrome 兜底")
        log(f"  {ph['name']:<14} {_fmt(ph['sec']):>8}  请求 {ph['requests']:<3} " + "，".join(extra))
    log("\n===== 汇总 =====")
    for s in stats:
        line = f"{s['source']:<9} 请求 {s['requests']:<3} 抓取 {s['fetched']:<4} 窗口内 {s['kept']:<4} {s['status']}"
        d = s.get("dynamic")
        if d:
            line += (f" | 🆕{d['new']} 📈{d['surge']} 老{d['old']}" if d["baseline"] else " | 无对比基线")
        c = s.get("comments")
        if c:
            line += (f" | 评论 成功{c.get('done', 0)} 复用{c.get('cached', 0)} "
                     f"失败{c.get('failed', 0)} 跳过{c.get('skipped', 0)}")
        log(line)
        for n in s["notes"] + (c["notes"] if c else []):
            log(f"          提示：{n}")
    if len(issues):
        by = {lv: sum(1 for i in issues.items if i["level"] == lv) for lv in ("失败", "跳过", "警告")}
        log(f"\n问题日志：失败 {by['失败']}、跳过 {by['跳过']}、警告 {by['警告']}，明细见 Excel 最后一页「问题日志」")
    log(f"\n输出目录：{out_dir}")


if __name__ == "__main__":
    main()
