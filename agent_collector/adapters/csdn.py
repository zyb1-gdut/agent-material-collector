from __future__ import annotations

from datetime import datetime, timezone

from ..http import Fetcher, from_ts, strip_html, to_int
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
