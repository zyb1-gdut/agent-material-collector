from __future__ import annotations

from datetime import datetime, timezone

import re

from ..http import Fetcher, from_ts, strip_html, to_int
from ..issues import KindError, classify, status_of
from ..models import TZ, Post
from .base import Adapter


class CSDN(Adapter):
    name = "csdn"

    def run(self):
        c = self.cfg
        f = Fetcher(proxy=self.proxy, headers={"Referer": "https://so.csdn.net/"}, delay=(1.0, 2.0))
        age_days = (datetime.now(timezone.utc) - self.window.start).total_seconds() / 86400
        tm = 1 if age_days <= 1.2 else 2 if age_days <= 7.5 else 3 if age_days <= 31 else 4
        start_date = self.window.start.astimezone(TZ).date()
        try:
            for kw in c["queries"]:
                for page in range(1, c["max_pages"] + 1):
                    r = f.get("https://so.csdn.net/api/v3/search", params={
                        "q": kw, "t": "blog", "p": page, "s": 1, "tm": tm, "lv": -1, "ft": 0, "ct": -1,
                        "pnt": -1, "ry": -1, "ss": -1, "dct": -1, "vco": -1, "cc": -1, "sc": -1, "akt": -1,
                        "art": -1, "ca": -1, "ecc": -1, "ebc": -1, "ia": 1, "cl": -1, "scl": -1, "tcl": -1,
                        "platform": "pc",
                    })
                    if r.status_code != 200:
                        raise RuntimeError(f"CSDN 搜索失败 HTTP {r.status_code}: {r.text[:200]}")
                    items = [x for x in r.json().get("result_vos") or [] if x.get("type") == "blog"]
                    for x in items:
                        self._add(x)
                    self.log(f"  csdn [{kw}] p{page}: {len(items)} 条")
                    dates = [x.get("create_time_str") for x in items if x.get("create_time_str")]
                    if not items or (dates and all(d < start_date.isoformat() for d in dates)):
                        break
        finally:
            self.requests = f.requests

    _DESC_PREFIX = re.compile(r"^文章浏览阅读[\d.,万]+次[，,]?(?:点赞[\d.,万]+次[，,]?)?(?:收藏[\d.,万]+次[，,]?)?[。.]?")
    _META_DESC = re.compile(r'<meta[^>]+name="description"[^>]+content="([^"]*)"|<meta[^>]+content="([^"]*)"[^>]+name="description"')
    _DATE_PUB = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')

    def enrich(self, posts):
        """搜索接口对发布一两天以上的文章只给日期（00:00）、摘要为空。入选后逐篇读文章页的 meta description 和
        datePublished 补上；每篇一次请求，数量有上限，连续失败就停止，失败的保留原值并记入问题日志。"""
        todo = [p for p in posts if not p.summary or p.published_at.astimezone(TZ).strftime("%H:%M") == "00:00"]
        limit = self.cfg.get("enrich_max", 50)
        if not todo:
            return
        f = Fetcher(proxy=self.proxy, headers={"Referer": "https://so.csdn.net/"}, delay=(1.5, 3.0), retries=0, timeout=15)
        ok = fails = 0
        for p in todo[:limit]:
            if fails >= 2:  # 防护一旦触发，继续请求只会让封锁更久
                self.notes.append("CSDN 文章页补全连续失败，已停止，剩余文章没有摘要和精确时间（多半是文章页的防护验证，稍后重试或换个网络）")
                self.issues.add("csdn", "详情补全", "警告", "连续失败已停止", detail="连续 2 次失败，剩余文章未补全")
                break
            try:
                r = f.get(p.url)
                if r.status_code == 521 or (r.status_code == 200 and "window.onload=setTimeout" in r.text[:600]):
                    raise KindError("CSDN 防护验证(521)", f"HTTP {r.status_code}：文章页返回了 JavaScript 验证页，不是文章内容")
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                h = r.text
                m = self._META_DESC.search(h)
                desc = strip_html((m.group(1) or m.group(2)) if m else "")
                desc = self._DESC_PREFIX.sub("", desc).strip()
                if desc and not p.summary:
                    p.summary = desc[:300]
                d = self._DATE_PUB.search(h)
                if d:
                    dt = datetime.fromisoformat(d.group(1))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=TZ)
                    p.published_at = dt
                    p.extra["time_exact"] = True
                if not desc and not d:
                    raise RuntimeError("页面里没有找到 description 和 datePublished（页面结构可能变了，或遇到了验证页）")
                ok += 1
                fails = 0
            except Exception as e:
                fails += 1
                self.issues.add("csdn", "详情补全", "警告", classify(e), title=p.title, url=p.url,
                                status=status_of(str(e)), detail=str(e), key=f"csdn:{p.post_id}:detail")
        self.requests += f.requests
        self.log(f"  csdn 文章页补全：成功 {ok}/{min(len(todo), limit)} 篇")
        if ok < len(todo):
            self.notes.append(f"CSDN {len(todo) - ok} 篇没能补全摘要或精确时间（上限 {limit} 篇或请求失败）")

    def _add(self, x: dict):
        title = strip_html(x.get("title"))
        desc = strip_html(x.get("description") or x.get("digest"))
        created = from_ts(to_int(x["create_time"]) // 1000)
        upd = x.get("update_time") or x.get("create_time_str")
        try:
            updated = datetime.fromisoformat(upd).replace(tzinfo=TZ)
        except (TypeError, ValueError):
            updated = created
        self.add(Post(
            platform="csdn",
            post_id=str(x.get("articleid") or x.get("id")),
            title=title,
            url=(x.get("url") or x.get("url_location") or "").split("?")[0],
            published_at=created,
            updated_at=updated,
            views=to_int(x.get("view") or x.get("viewcount")),
            likes=to_int(x.get("digg") or x.get("diggcount")),
            comments_count=to_int(x.get("commentcount") or x.get("comment")),
            stars_or_collects=to_int(x.get("collections")),
            summary=desc,
            matched_keywords=self.matcher.match(title, desc),
            extra={"author": x.get("nickname") or x.get("author"), "author_id": x.get("username") or x.get("author"),
                   "tags": x.get("categoryTags")},
            day_precision=True,
        ))
