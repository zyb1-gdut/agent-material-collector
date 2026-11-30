from __future__ import annotations

from datetime import datetime, timezone

from ..http import Fetcher, parse_iso
from ..models import Post
from .base import Adapter


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHub(Adapter):
    name = "github"

    def run(self):
        c = self.cfg
        token = self.env.get("GITHUB_TOKEN")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        else:
            self.notes.append("未配置 GITHUB_TOKEN，搜索限流为 10 次/分钟，已自动放慢")
        f = Fetcher(proxy=self.proxy, headers=headers, delay=(2.2, 3.0) if token else (6.5, 7.5), backoff=20)
        try:
            self._search(f, c)
        finally:
            self.requests = f.requests

    def _search(self, f: Fetcher, c: dict):
        created_mode = self.window.mode == "created"
        field = "created" if created_mode else "pushed"
        min_stars = c["min_stars_created"] if created_mode else c["min_stars_active"]
        rng = f"{_iso_z(self.window.start)}..{_iso_z(self.window.end)}"
        per_page = 50
        now = datetime.now(timezone.utc)
        for kw in c["queries"]:
            term = f'"{kw}"' if " " in kw else kw
            q = f"{term} in:name,description,topics {field}:{rng} stars:>={min_stars}"
            for page in range(1, c["pages"] + 1):
                r = f.get(
                    "https://api.github.com/search/repositories",
                    params={"q": q, "sort": "stars", "order": "desc", "per_page": per_page, "page": page},
                )
                if r.status_code != 200:
                    raise RuntimeError(f"GitHub 搜索失败 HTTP {r.status_code}: {r.text[:200]}")
                items = r.json().get("items", [])
                for it in items:
                    created = parse_iso(it["created_at"])
                    age_days = max((now - created).total_seconds() / 86400, 0.5)
                    text = " ".join([it["full_name"], it.get("description") or "", " ".join(it.get("topics", []))])
                    self.add(Post(
                        platform="github",
                        post_id=it["full_name"],
                        title=it["full_name"],
                        url=it["html_url"],
                        published_at=created,
                        updated_at=parse_iso(it["pushed_at"]),
                        comments_count=it.get("open_issues_count", 0),
                        stars_or_collects=it["stargazers_count"],
                        summary=it.get("description") or "",
                        matched_keywords=self.matcher.match(text),
                        extra={
                            "forks": it["forks_count"],
                            "language": it.get("language"),
                            "topics": it.get("topics", []),
                            "stars_per_day": round(it["stargazers_count"] / age_days, 1),
                        },
                    ))
                self.log(f"  github [{kw}] p{page}: {len(items)} 条")
                if len(items) < per_page:
                    break
