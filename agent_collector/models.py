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
            "top_comments": [],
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
