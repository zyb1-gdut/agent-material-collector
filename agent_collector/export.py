from __future__ import annotations

import re
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import TZ

NAMES = {"github": "GitHub", "linux_do": "LINUX DO", "v2ex": "V2EX", "juejin": "掘金", "csdn": "CSDN"}
COLS = [  # 表头, 取值函数, 列宽
    ("来源", lambda p: NAMES.get(p.platform, p.platform), 10),
    ("标题", lambda p: p.title, 52),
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

STATUS = {"done": "已抓取", "failed": "失败", "skipped": "跳过"}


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


def _cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def write_markdown(path: Path, window, results: dict, stats: list):
    L = ["# Agent 素材采集结果", "",
         f"- 时间窗口：{window.start:%Y-%m-%d %H:%M} ~ {window.end:%Y-%m-%d %H:%M}（{'新发布' if window.mode == 'created' else '有更新'}）",
         "", "## 运行情况", "", "| 来源 | 请求数 | 抓取 | 窗口内 | 状态 |", "|---|---|---|---|---|"]
    for s in stats:
        L.append(f"| {NAMES.get(s['source'], s['source'])} | {s['requests']} | {s['fetched']} | {s['kept']} | {_cell(s['status'])} |")
    for s in stats:
        for n in s["notes"] + (s.get("comments") or {}).get("notes", []):
            L.append(f"\n> {NAMES.get(s['source'])}：{n}")
    head = ["标题", "发布时间", "浏览", "点赞", "评论/回复", "收藏/Star", "命中关键词", "摘要"]
    for name, posts in results.items():
        L += ["", f"## {NAMES.get(name, name)}（{len(posts)} 条）", ""]
        if not posts:
            L.append("本次没有符合条件的素材。")
            continue
        L += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
        for p in posts:
            L.append("| " + " | ".join([
                f"[{_cell(p.title)}]({p.url})", f"{p.published_at.astimezone(TZ):%m-%d %H:%M}",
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


def write_xlsx(path: Path, window, results: dict):
    wb = Workbook()
    font = Font(name="Arial", size=10)
    hfont = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    hfill = PatternFill("solid", fgColor="1F5C4D")

    def sheet(ws, posts, with_source):
        cols = COLS if with_source else COLS[1:]
        ws.append([c[0] for c in cols])
        for p in posts:
            ws.append([c[1](p) for c in cols])
        for i, c in enumerate(cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = c[2]
            ws.cell(1, i).font, ws.cell(1, i).fill = hfont, hfill
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.font = font
                cell.alignment = Alignment(vertical="top", wrap_text=cols[cell.column - 1][0] in ("标题", "摘要", "代表评论"))
                if cols[cell.column - 1][0] in ("发布时间", "最近更新"):
                    cell.number_format = "yyyy-mm-dd hh:mm"
                if cols[cell.column - 1][0] == "链接":
                    cell.hyperlink, cell.value = cell.value, "打开"
                    cell.font = Font(name="Arial", size=10, color="0563C1", underline="single")
        ws.freeze_panes = "A2"
        if posts:
            ws.auto_filter.ref = ws.dimensions

    ws = wb.active
    ws.title = "全部"
    sheet(ws, [p for ps in results.values() for p in ps], True)
    for name, posts in results.items():
        sheet(wb.create_sheet(NAMES.get(name, name)), posts, False)
    wb.save(path)
