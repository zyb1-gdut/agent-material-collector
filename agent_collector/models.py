from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class Post:
    platform: str
    post_id: str
    title: str
    url: str
    published_at: datetime
    updated_at: datetime
    views: int = 0
    likes: int = 0
    comments_count: int = 0
    stars_or_collects: int = 0
    summary: str = ""
    extra: dict = field(default_factory=dict)
    matched_keywords: list = field(default_factory=list)
    day_precision: bool = False
    top_comments: list = field(default_factory=list)
    comments_status: str = ""  # done | failed | skipped | 空=未处理

    @classmethod
    def from_dict(cls, d: dict) -> "Post":
        m = d.get("metrics", {})
        return cls(
            platform=d["platform"], post_id=d["post_id"], title=d["title"], url=d["url"],
            published_at=datetime.fromisoformat(d["published_at"]),
            updated_at=datetime.fromisoformat(d["updated_at"]),
            views=m.get("views", 0), likes=m.get("likes", 0),
            comments_count=m.get("comments_count", 0), stars_or_collects=m.get("stars_or_collects", 0),
            summary=d.get("summary", ""), extra=d.get("extra", {}),
            matched_keywords=d.get("matched_keywords", []),
            day_precision=d["platform"] == "csdn",
            top_comments=d.get("top_comments", []), comments_status=d.get("comments_status", ""),
        )

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "post_id": self.post_id,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "metrics": {
                "views": self.views,
                "likes": self.likes,
                "comments_count": self.comments_count,
                "stars_or_collects": self.stars_or_collects,
            },
            "summary": self.summary,
            "matched_keywords": self.matched_keywords,
            "extra": self.extra,
            "top_comments": self.top_comments,
            "comments_status": self.comments_status,
        }


@dataclass
class Window:
    start: datetime
    end: datetime
    mode: str = "created"  # created: 窗口内新发布 | active: 窗口内有更新

    def contains(self, p: Post) -> bool:
        t = p.published_at if self.mode == "created" else p.updated_at
        if p.day_precision:
            d = t.astimezone(TZ).date()
            return self.start.astimezone(TZ).date() <= d <= self.end.astimezone(TZ).date()
        return self.start <= t <= self.end
