from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from . import resonance
from .history import DYNAMIC_LABEL, dynamic_label
from .issues import IssueLog
from .models import TZ

NAMES = {"github": "GitHub", "linux_do": "LINUX DO", "v2ex": "V2EX", "juejin": "掘金", "csdn": "CSDN"}
COLS = [  # 表头, 取值函数, 列宽
    ("来源", lambda p: NAMES.get(p.platform, p.platform), 10),
    ("动态", lambda p: dynamic_label(p), 22),
    ("共振", lambda p: resonance.label(p), 11),
    ("标题", lambda p: p.title, 52),
    ("备注", lambda p: note(p), 18),
    ("链接", lambda p: p.url, 14),
    ("发布时间", lambda p: p.published_at.astimezone(TZ).replace(tzinfo=None), 17),
    ("最近更新", lambda p: p.updated_at.astimezone(TZ).replace(tzinfo=None), 17),
    ("浏览", lambda p: p.views, 8),
    ("点赞", lambda p: p.likes, 8),
    ("评论/回复", lambda p: p.comments_count, 10),
    ("收藏/Star", lambda p: p.stars_or_collects, 10),
    ("日均涨星(估)", lambda p: p.extra.get("stars_per_day", ""), 12),
    ("GitHub轨道", lambda p: gh_tracks(p), 22),
    ("命中关键词", lambda p: ", ".join(p.matched_keywords), 22),
    ("摘要", lambda p: p.summary.replace("\n", " ")[:400], 60),
    ("代表评论", lambda p: xlsx_comments(p), 70),
    ("评论状态", lambda p: STATUS.get(p.comments_status, ""), 10),
]

STATUS = {"done": "已抓取", "failed": "失败", "skipped": "跳过", "cached": "复用历史", "disabled": "不采集"}


def note(p) -> str:
    parts = []
    n = p.extra.get("reposts")
    if n:
        parts.append(f"同作者重发 {n} 次（已合并）")
    if (p.summary_orig and p.summary_orig != p.summary) or any(
            c.get("content_orig") and c["content_orig"] != c["content"] for c in p.top_comments):
        parts.append("已翻译（英文原文见网页）")
    return "；".join(parts)


def dynamic_text(p) -> str:
    """Markdown 里用：标签加变化，如 '📈 热度飙升 +230 星（+12%）'。"""
    return dynamic_label(p)


def gh_tracks(p) -> str:
    """如 'Trending日榜 +1221；新项目'。非 GitHub 来源为空。"""
    if p.platform != "github":
        return ""
    t = p.extra.get("trending", {})
    parts = []
    for track in p.extra.get("tracks", []):
        if track == "Trending日榜" and "daily" in t:
            parts.append(f"{track} +{t['daily']}")
        elif track == "Trending周榜" and "weekly" in t:
            parts.append(f"{track} +{t['weekly']}")
        else:
            parts.append(track)
    return "；".join(parts)


def _label(c: dict) -> str:
    t = c.get("type", "reply")
    if t == "issue":
        return f"Issue·{c['replies']}评论" + ("·已关闭" if "已关闭" in "".join(c.get("tags", [])) else "")
    if t == "release":
        return "Release"
    bits = ([f"赞{c['likes']}"] if c.get("likes") else []) + c.get("tags", [])
    return "·".join(bits) or "评论"


def xlsx_comments(p, n: int = 3, width: int = 120) -> str:
    """Excel 只放前 3 条、单条约 120 字，完整评论看网页和 Markdown。"""
    rows = []
    for c in p.top_comments[:n]:
        text = re.sub(r"\s+", " ", re.sub(r"https?://\S+", "[链接]", c["content"])).strip()
        text = text if len(text) <= width else text[:width].rstrip() + "…"
        rows.append(f"[{_label(c)}] {c['author']}：{text}")
    return "\n".join(rows)


def output_stem(window, label: str = "") -> str:
    """输出文件名（不含扩展名）：采集时间范围 + 主题 + 「技术素材采集」，如 11-27~11-30 技术素材采集；
    起止同一天只写一个日期；非默认主题会带上主题名，如 11-27~11-30 SEO Agent 技术素材采集。"""
    a, b = window.start.astimezone(TZ), window.end.astimezone(TZ)
    span = f"{a:%m-%d}" if a.date() == b.date() else f"{a:%m-%d}~{b:%m-%d}"
    safe_label = label.translate(str.maketrans({"/": "-", "\\": "-", ":": "-", "*": "-", "?": "-", '"': "-", "<": "-", ">": "-", "|": "-"})).strip()
    return f"{span} {safe_label + ' ' if safe_label else ''}技术素材采集"


def find_output(out_dir: Path, ext: str) -> Path | None:
    """找某次运行的导出文件；兼容改名之前生成的 result.xlsx / result.md。"""
    hits = sorted(out_dir.glob(f"* 技术素材采集.{ext}"))
    if hits:
        return hits[0]
    old = out_dir / f"result.{ext}"
    return old if old.exists() else None


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def write_markdown(path: Path, window, results: dict, stats: list):
    L = ["# Agent 素材采集结果", "",
         f"- 时间窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{'新发布' if window.mode == 'created' else '有更新'}）",
         "", "## 运行情况", "", "| 来源 | 请求数 | 抓取 | 窗口内 | 动态 | 状态 |", "|---|---|---|---|---|---|"]
    for s in stats:
        d = s.get("dynamic")
        dyn = "-" if not d else (f"🆕{d['new']} 📈{d['surge']} 老面孔{d['old']}" if d["baseline"] else "无对比基线")
        L.append(f"| {NAMES.get(s['source'], s['source'])} | {s['requests']} | {s['fetched']} | {s['kept']} | {dyn} | {_cell(s['status'])} |")
    for s in stats:
        for n in s["notes"] + (s.get("comments") or {}).get("notes", []):
            L.append(f"\n> {NAMES.get(s['source'])}：{n}")
    tps = resonance.topics(results)
    if tps:
        L += ["", "## 跨平台共振话题", "",
              "同一个 GitHub 项目同时出现在多个平台。只用强信号判断：主帖或摘要里的 GitHub 链接、标题里的项目名；评论区的链接不参与。", ""]
        for g in tps:
            L += [f"### {g['topic']}（跨{g['n']}站共振：{'、'.join(NAMES.get(x, x) for x in g['platforms'])}）", ""]
            for p in sorted(g["posts"], key=lambda p: ORDER.index(p.platform) if p.platform in ORDER else 99):
                ev = "；".join(p.extra["resonance"]["evidence"]) or "仓库本身"
                L.append(f"- **{NAMES.get(p.platform, p.platform)}** [{_cell(p.title)}]({p.url})，评论 {p.comments_count}，依据：{_cell(ev)}")
            L.append("")
    head = ["动态", "共振", "标题", "发布时间", "浏览", "点赞", "评论/回复", "收藏/Star", "命中关键词", "摘要"]
    for name, posts in results.items():
        L += ["", f"## {NAMES.get(name, name)}（{len(posts)} 条）", ""]
        if not posts:
            L.append("本次没有符合条件的素材。")
            continue
        L += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
        for p in posts:
            title = f"[{_cell(p.title)}]({p.url})" + (f"（{note(p)}）" if note(p) else "")
            L.append("| " + " | ".join([
                _cell(dynamic_text(p)), resonance.label(p) or "-", title, f"{p.published_at.astimezone(TZ):%m-%d %H:%M}",
                str(p.views), str(p.likes), str(p.comments_count), str(p.stars_or_collects),
                _cell(", ".join(p.matched_keywords)), _cell(p.summary[:150])]) + " |")
        for p in posts:
            if not p.top_comments:
                continue
            L += ["", f"#### 代表评论：[{_cell(p.title)}]({p.url})", ""]
            for c in p.top_comments:
                body = re.sub(r"\s+", " ", c["content"]).strip()
                where = f"（[原文]({c['url']})）" if c.get("url") else ""
                L.append(f"- **[{_label(c)}] {c['author']}**{where}：{body}")
    path.write_text("\n".join(L), encoding="utf-8")


ARIAL = "Arial"
GREEN = "1F5C4D"
ORDER = ["github", "linux_do", "v2ex", "juejin", "csdn"]


def _f(**kw):
    return Font(name=ARIAL, size=kw.pop("size", 10), **kw)


def _fmt_ts(ts) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%m-%d %H:%M") if ts else ""


def _fmt_duration(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 60} 分 {sec % 60} 秒" if sec >= 60 else f"{sec} 秒"


def star_ranking(posts: list, n: int = 5) -> list[dict]:
    """纯规则的“本期涨星 Top n”：只看 GitHub，按日均涨星排序，并标明数字口径。

    口径优先级：对比历史快照的实测增量 > Trending 榜单里的涨星 > 总星数除以仓库年龄的估算。
    估算和实测混排会让新仓库占优，所以每一行都写明口径，由你判断。
    """
    rows = []
    for p in posts:
        if p.platform != "github":
            continue
        x = p.extra
        g = x.get("stars_gain")
        t = x.get("trending", {})
        if g and g.get("gain", 0) > 0:
            rows.append((g["per_day"], g["gain"], "实测（对比上次快照）", p))
        elif t.get("daily") or t.get("weekly"):
            d, w = t.get("daily", 0), t.get("weekly", 0)
            if d >= w / 7:
                rows.append((d, d, "Trending 日榜", p))
            else:
                rows.append((round(w / 7, 1), w, "Trending 周榜", p))
        elif x.get("stars_per_day") and not p.dynamic == "old" and x.get("tracks") == ["新项目"]:
            # 只有“近 30 天内新建”的仓库，总星数÷年龄才接近真实日均；老仓库的这个数是历史均值，不代表现在，不参与排名
            rows.append((x["stars_per_day"], None, "估算（新仓库：总星数÷年龄）", p))
    rows.sort(key=lambda r: (r[2].startswith("估算"), -r[0]))  # 实测和 Trending 在前，估算只补空位
    return [{"post": p, "per_day": pd, "gain": gain, "basis": basis} for pd, gain, basis, p in rows[:n]]


def surge_list(results: dict) -> list:
    out = []
    for name in ORDER:
        out += [p for p in results.get(name, []) if p.dynamic == "surge"]
    return out


def _summary_sheet(ws, window, results, stats, issues, meta):
    hfill = PatternFill("solid", fgColor=GREEN)
    thin = Side(style="thin", color="D6DBD9")
    widths = {"A": 12, **{c: 11 for c in "BCDEFGHIJ"}, "K": 62}
    for c, w in widths.items():
        ws.column_dimensions[c].width = w
    row = 1

    def put(r, c, v, **kw):
        cell = ws.cell(r, c, v)
        cell.font = kw.pop("font", _f())
        cell.alignment = Alignment(vertical="top", wrap_text=kw.pop("wrap", False), horizontal=kw.pop("h", None))
        for k, val in kw.items():
            setattr(cell, k, val)
        return cell

    def section(title):
        nonlocal row
        row += 1
        for c in range(1, 12):
            ws.cell(row, c).border = Border(bottom=Side(style="medium", color=GREEN))
        put(row, 1, title, font=_f(bold=True, size=12, color=GREEN))
        row += 1

    def header(cols):
        nonlocal row
        for i, h in enumerate(cols, 1):
            put(row, i, h, font=_f(bold=True, color="FFFFFF"), fill=hfill, wrap=True, h="center")
        row += 1

    put(row, 1, "技术素材采集汇总", font=_f(bold=True, size=14))
    row += 1

    # ① 运行基本信息
    section("① 本次运行")
    span = f"{window.start.astimezone(TZ):%Y-%m-%d %H:%M} ~ {window.end.astimezone(TZ):%Y-%m-%d %H:%M}"
    base_parts = []
    for s in stats:
        d = s.get("dynamic") or {}
        base_parts.append(f"{NAMES.get(s['source'], s['source'])} " + (_fmt_ts(d.get("baseline_at")) if d.get("baseline") else "无对比基线"))
    tr = meta.get("translate")
    by = {lv: sum(1 for i in issues if i["level"] == lv) for lv in ("失败", "跳过", "警告")}
    info = [
        ("采集时间范围", f"{span}（{'新发布' if window.mode == 'created' else '有更新'}）"),
        ("运行方式", "试运行（没有写入历史库）" if meta.get("dry_run") else "正式运行（已写入历史库）"),
        ("开始时间", (meta.get("started_at") or "").replace("T", " ")),
        ("耗时", _fmt_duration(meta.get("duration_sec")) + ("（含断点续跑）" if meta.get("resumed") else "")
                 + (f"；其中抓列表阶段 {_fmt_duration(meta['list_wall_sec'])}（各来源并行）" if meta.get("list_wall_sec") else "")),
        ("对比基线时间", "；".join(base_parts) or "-"),
        ("翻译", (f"新翻译 {tr['translated']}，缓存 {tr['cached']}，无需翻译 {tr['skipped']}，失败 {tr['failed']}"
                  + (f"，因连续失败未尝试 {tr['not_tried']}" if tr.get("not_tried") else "")
                  if tr else "未启用或未执行")),
        ("跨平台共振", (f"{(meta.get('resonance') or {}).get('groups', 0)} 个话题、{(meta.get('resonance') or {}).get('posts', 0)} 条素材，明细见「共振话题」页"
                        if (meta.get("resonance") or {}).get("groups") else "没有发现（只用强信号：主帖 GitHub 链接 + 标题匹配仓库名）")),
        ("问题日志", f"失败 {by['失败']}、跳过 {by['跳过']}、警告 {by['警告']}，明细见最后一页" if issues else "没有失败或警告"),
    ]
    for k, v in info:
        put(row, 1, k, font=_f(bold=True))
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=11)
        put(row, 2, v, wrap=True)
        row += 1

    # ② 各社区统计
    section("② 各社区统计")
    header(["来源", "总收录", "🆕 新上榜", "📈 热度飙升", "老面孔", "过滤/去重", "评论成功", "评论复用", "评论跳过", "评论失败", "过滤明细（含按热度截断，不计入左侧“过滤/去重”）"])
    first = row
    for s in sorted(stats, key=lambda s: ORDER.index(s["source"]) if s["source"] in ORDER else 99):
        d, c = s.get("dynamic") or {}, s.get("comments")
        has_base = bool(d.get("baseline"))
        flt = s.get("filters") or {}
        vals = [NAMES.get(s["source"], s["source"]), s["kept"],
                d["new"] if has_base else "-", d["surge"] if has_base else "-", d["old"] if has_base else "-",
                sum(v for k, v in flt.items() if k not in ("按热度截断", "窗口/关键词/标题过滤", "窗口外")),
                c.get("done", 0) if c else "-", c.get("cached", 0) if c else "-",
                c.get("skipped", 0) if c else "-", c.get("failed", 0) if c else "-",
                "；".join(f"{k} {v}" for k, v in flt.items()) or ("没有过滤" if s["status"] == "ok" else s["status"])]
        for i, v in enumerate(vals, 1):
            put(row, i, v, h="center" if 2 <= i <= 10 else None, wrap=(i == 11), number_format="#,##0" if isinstance(v, int) else "General")
        if s["status"] != "ok":
            ws.cell(row, 1).font = _f(color="A6342B", bold=True)
        row += 1
    if row > first:  # 合计用公式，改了上面的数字会跟着变；“-”是文字，SUM 会忽略
        put(row, 1, "合计", font=_f(bold=True))
        for i in range(2, 11):
            col = get_column_letter(i)
            put(row, i, f"=SUM({col}{first}:{col}{row - 1})", font=_f(bold=True), h="center", number_format="#,##0")
        for i in range(1, 12):
            ws.cell(row, i).border = Border(top=thin)
        row += 1
    put(row, 1, "过滤/去重 = 黑名单与反刷星、同作者重发合并、同作者限额；窗口/关键词不匹配和按热度截断只是没入选，不算在内，见右侧明细。“-”表示没有对比基线或该来源不采评论。",
        font=_f(color="8A94A0", size=9))
    row += 1

    # ③ 本期涨星 Top 5
    section("③ 本期涨星 Top 5（GitHub，纯规则）")
    top = star_ranking([p for ps in results.values() for p in ps])
    header(["排名", "仓库", "", "", "", "", "总星数", "涨星", "日均涨星", "动态", "数字口径"])
    ws.merge_cells(start_row=row - 1, start_column=2, end_row=row - 1, end_column=6)
    if not top:
        put(row, 1, "本次没有可用的 GitHub 涨星数据（没有 GitHub 结果，或还没有对比基线和 Trending 命中）。")
        row += 1
    for i, t in enumerate(top, 1):
        p = t["post"]
        put(row, 1, i, h="center")
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=6)
        put(row, 2, p.title, font=_f(color="0563C1", underline="single")).hyperlink = p.url
        put(row, 7, p.stars_or_collects, h="center", number_format="#,##0")
        put(row, 8, t["gain"] if t["gain"] is not None else "-", h="center", number_format="#,##0")
        put(row, 9, t["per_day"], h="center", number_format="#,##0")
        put(row, 10, DYNAMIC_LABEL.get(p.dynamic, "-").replace("热度飙升", "飙升"), h="center", wrap=True)
        put(row, 11, t["basis"])
        row += 1

    # ④ 本期飙升清单
    section("④ 本期飙升清单（所有来源）")
    header(["来源", "标题", "", "", "", "", "增量", "", "", "", "较上次"])
    ws.merge_cells(start_row=row - 1, start_column=2, end_row=row - 1, end_column=6)
    ws.merge_cells(start_row=row - 1, start_column=7, end_row=row - 1, end_column=10)
    ups = surge_list(results)
    if not ups:
        put(row, 1, "本次没有热度飙升的素材（没有对比基线的来源不会标注）。")
        row += 1
    for p in ups:
        put(row, 1, NAMES.get(p.platform, p.platform))
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=6)
        put(row, 2, p.title, wrap=True, font=_f(color="0563C1", underline="single")).hyperlink = p.url
        ws.merge_cells(start_row=row, start_column=7, end_row=row, end_column=10)
        put(row, 7, p.dynamic_short or "-", h="center", font=_f(bold=True, color="B45309"))
        put(row, 11, p.dynamic_detail, wrap=True)
        ws.row_dimensions[row].height = 30 if len(p.title) > 26 else 15
        row += 1

    # ⑤ 各阶段耗时
    phases = meta.get("phases") or []
    if phases:
        section("⑤ 各阶段耗时（抓列表阶段各来源并行，所以下表耗时相加会大于实际用时）")
        header(["阶段", "耗时", "请求数", "间隔等待", "重试退避", "网络耗时", "重试次数", "请求异常", "", "", "说明"])
        top = max(phases, key=lambda x: x["sec"])
        for ph in phases:
            slow = ph is top and ph["sec"] >= 60
            vals = [ph["name"], _fmt_duration(ph["sec"]), ph["requests"], _fmt_duration(ph.get("wait")),
                    _fmt_duration(ph.get("backoff")), _fmt_duration(ph.get("net")), ph.get("retries", 0), ph.get("errors", 0)]
            for i, v in enumerate(vals, 1):
                put(row, i, v, h="center" if i > 1 else None, font=_f(bold=slow))
            if slow:
                share = ph.get("backoff", 0) / ph["sec"] if ph["sec"] else 0
                hint = "最慢的阶段"
                if share >= 0.3:
                    hint += f"；{share:.0%} 的时间花在失败重试的退避上，通常是被限流或网络不稳"
                elif ph.get("wait", 0) / ph["sec"] >= 0.6:
                    hint += "；主要是请求之间的礼貌间隔（为防封控），不是网络慢"
                put(row, 11, hint, wrap=True)
            if ph.get("browser"):
                put(row, 11, f"{ph['browser']} 次请求走了 Chrome 兜底（遇到 Cloudflare 质询）" + (f"；{hint}" if slow else ""), wrap=True)
            row += 1
    ws.sheet_view.showGridLines = False


def _resonance_sheet(ws, results: dict):
    cols = [("话题（项目）", 30), ("共振", 11), ("涉及平台", 26), ("来源", 10), ("标题", 54), ("链接", 8),
            ("发布时间", 17), ("评论/回复", 10), ("收藏/Star", 10), ("动态", 20), ("依据（强信号）", 46)]
    hfill = PatternFill("solid", fgColor=GREEN)
    ws.append([c[0] for c in cols])
    for i, (_, w) in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
        ws.cell(1, i).font, ws.cell(1, i).fill = _f(bold=True, color="FFFFFF"), hfill
    tps = resonance.topics(results)
    if not tps:
        ws.append(["本次没有发现跨平台共振的话题。只用强信号判断：主帖或摘要里的 GitHub 链接、标题里的项目名；评论区的链接不参与。"])
        ws.cell(2, 1).font = _f()
        return
    shade = [PatternFill("solid", fgColor="F1F6F4"), PatternFill(fill_type=None)]
    for gi, g in enumerate(tps):
        plats = "、".join(NAMES.get(x, x) for x in g["platforms"])
        for p in sorted(g["posts"], key=lambda p: ORDER.index(p.platform) if p.platform in ORDER else 99):
            ws.append([g["topic"], f"跨{g['n']}站共振", plats, NAMES.get(p.platform, p.platform), p.title, "打开",
                       p.published_at.astimezone(TZ).replace(tzinfo=None), p.comments_count, p.stars_or_collects,
                       dynamic_label(p), "；".join(p.extra["resonance"]["evidence"]) or "仓库本身"])
            r = ws.max_row
            for c in range(1, len(cols) + 1):
                cell = ws.cell(r, c)
                cell.font = _f()
                cell.fill = shade[gi % 2]
                cell.alignment = Alignment(vertical="top", wrap_text=c in (1, 3, 5, 10, 11))
            ws.cell(r, 1).font = _f(bold=True)
            ws.cell(r, 7).number_format = "yyyy-mm-dd hh:mm"
            ws.cell(r, 6).hyperlink = p.url
            ws.cell(r, 6).font = _f(color="0563C1", underline="single")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def _issues_sheet(ws, issues: list):
    cols = [("时间", 18), ("来源", 10), ("阶段", 18), ("级别", 7), ("目标（标题 / 链接）", 48), ("错误分类", 22),
            ("状态码", 8), ("响应摘要（cf-mitigated、retry-after、响应片段等）", 90)]
    hfill = PatternFill("solid", fgColor=GREEN)
    ws.append([c[0] for c in cols])
    for i, (_, w) in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
        ws.cell(1, i).font, ws.cell(1, i).fill = _f(bold=True, color="FFFFFF"), hfill
    if not issues:
        ws.append(["本次运行没有失败或警告。"])
        ws.cell(2, 1).font = _f()
        return
    rank = {n: i for i, n in enumerate(ORDER)}
    colors = {"失败": "A6342B", "警告": "B45309", "跳过": "6B7280"}
    for it in sorted(issues, key=lambda i: (rank.get(i["source"], 99), i["stage"], i["at"])):
        try:
            at = datetime.fromisoformat(it["at"]).replace(tzinfo=None)
        except ValueError:
            at = it["at"]
        ws.append([at, NAMES.get(it["source"], it["source"]), it["stage"], it["level"], it["title"] or "-",
                   it["kind"], it["status"] or "-", IssueLog.detail_text(it)])
        r = ws.max_row
        for c in range(1, len(cols) + 1):
            cell = ws.cell(r, c)
            cell.font = _f()
            cell.alignment = Alignment(vertical="top", wrap_text=c in (5, 8))
        ws.cell(r, 1).number_format = "yyyy-mm-dd hh:mm:ss"
        ws.cell(r, 4).font = _f(bold=True, color=colors.get(it["level"], "000000"))
        if it.get("url"):
            ws.cell(r, 5).hyperlink = it["url"]
            ws.cell(r, 5).font = _f(color="0563C1", underline="single")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def write_xlsx(path: Path, window, results: dict, stats: list | None = None, issues: list | None = None,
               meta: dict | None = None):
    wb = Workbook()
    font = Font(name="Arial", size=10)
    hfont = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    hfill = PatternFill("solid", fgColor=GREEN)

    def sheet(ws, posts, with_source):
        cols = COLS if with_source else COLS[1:]
        ws.append([c[0] for c in cols])
        for p in posts:
            ws.append([c[1](p) for c in cols])
        for i, c in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = c[2]
            ws.cell(1, i).font, ws.cell(1, i).fill = hfont, hfill
        for row, p in zip(ws.iter_rows(min_row=2), posts):
            old = p.dynamic == "old"
            for cell in row:
                cell.font = font
                cell.alignment = Alignment(vertical="top", wrap_text=cols[cell.column - 1][0] in ("标题", "摘要", "代表评论", "备注"))
                if cols[cell.column - 1][0] in ("发布时间", "最近更新"):
                    cell.number_format = "yyyy-mm-dd hh:mm"
                if cols[cell.column - 1][0] == "链接":
                    cell.hyperlink, cell.value = cell.value, "打开"
                    cell.font = Font(name="Arial", size=10, color="0563C1", underline="single")
                if cols[cell.column - 1][0] == "动态" and p.dynamic_detail and p.dynamic != "new":
                    cell.comment = Comment(f"较上次：{p.dynamic_detail}", "采集器")
                if cols[cell.column - 1][0] == "共振" and p.extra.get("resonance"):
                    rz = p.extra["resonance"]
                    cell.comment = Comment(f"话题：{rz['topic']}\n涉及：{'、'.join(NAMES.get(x, x) for x in rz['platforms'])}\n依据：" + ("；".join(rz["evidence"]) or "仓库本身"), "采集器")
                    cell.font = Font(name="Arial", size=10, bold=True, color="7C3AED")
                if old and not (cols[cell.column - 1][0] == "共振" and p.extra.get("resonance")):
                    # 老面孔整行灰字，一眼就能跳过；仍保留在表里，可按「动态」列筛选。共振标记例外，保持醒目
                    cell.font = Font(name="Arial", size=10, color="9AA0A6", underline=cell.font.underline)
                elif p.dynamic in ("new", "surge") and cols[cell.column - 1][0] == "动态":
                    cell.font = Font(name="Arial", size=10, bold=True, color=GREEN if p.dynamic == "new" else "B45309")
        ws.freeze_panes = "A2"
        if posts:
            ws.auto_filter.ref = ws.dimensions

    with_report = stats is not None
    if with_report:
        ws = wb.active
        ws.title = "汇总"
        _summary_sheet(ws, window, results, stats, issues or [], meta or {})
        _resonance_sheet(wb.create_sheet("共振话题"), results)
        ws = wb.create_sheet("全部")
    else:
        ws = wb.active
        ws.title = "全部"
    # 排序：共振 > 飙升 > 新上榜/无对比 > 老面孔；同档保持原来的来源顺序和站内热度顺序
    res_n = lambda p: (p.extra.get("resonance") or {}).get("n", 0)
    dyn_rank = {"surge": 0, "new": 1, "": 1, "old": 2}
    flat = [(si, i, p) for si, ps in enumerate(results.values()) for i, p in enumerate(ps)]
    flat.sort(key=lambda t: (-res_n(t[2]), dyn_rank.get(t[2].dynamic, 1), t[0], t[1]))
    sheet(ws, [t[2] for t in flat], True)
    for name, posts in results.items():
        # 各来源自己的页：共振的排在前面，其余保持站内热度顺序
        sheet(wb.create_sheet(NAMES.get(name, name)), sorted(posts, key=lambda p: -res_n(p)), False)
    if with_report:
        _issues_sheet(wb.create_sheet("问题日志"), issues or [])
    wb.save(path)
