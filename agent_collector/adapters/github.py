from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from ..http import Fetcher, clean_text, parse_iso, strip_html, to_int
from ..issues import classify, status_of
from ..models import Post
from .base import Adapter

TRACK_NEW = "新项目"
TRACK_BIG = "活跃大项目"
TRACK_TREND = {"daily": "Trending日榜", "weekly": "Trending周榜"}

_ARTICLE = re.compile(r'<article class="Box-row">(.*?)</article>', re.S)
_NAME = re.compile(r'<h2[^>]*>\s*<a[^>]*href="/([^"/]+/[^"/]+)"', re.S)
_DESC = re.compile(r'<p class="[^"]*col-9[^"]*">\s*(.*?)\s*</p>', re.S)
_PERIOD_STARS = re.compile(r"([\d,]+)\s+stars?\s+(?:today|this week|this month)")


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
        self.blacklist = [re.compile(p, re.I) for p in c.get("blacklist", [])]
        self.dropped: list[tuple[str, str]] = []
        search = Fetcher(proxy=self.proxy, headers=headers, delay=(2.2, 3.0) if token else (6.5, 7.5), backoff=20)
        core = Fetcher(proxy=self.proxy, headers=headers, delay=(0.6, 1.2) if token else (2.0, 3.0), backoff=20)
        web = Fetcher(proxy=self.proxy, delay=(1.5, 2.5))
        errors = []
        try:
            for label, fn, fetchers in (("Search", self._search, (search,)), ("Trending", self._trending, (web, core))):
                try:
                    fn(*fetchers)
                except Exception as e:  # 一条轨道失败不拖垮另一条
                    errors.append(f"{label} 失败：{e}")
                    self.issues.add("github", f"列表抓取·{label}", "失败", classify(e), status=status_of(str(e)),
                                    detail=str(e))
                    self.log(f"  !! {errors[-1]}")
        finally:
            self.requests = search.requests + core.requests + web.requests
        self.notes += errors
        self.dropped_count = len(self.dropped)
        if self.dropped:
            for name, why in self.dropped:
                self.log(f"  过滤 {name}（{why}）")
            sample = "；".join(f"{n}（{w}）" for n, w in self.dropped[:6])
            self.notes.append(f"反刷星/黑名单过滤了 {len(self.dropped)} 个仓库：{sample}" + ("……" if len(self.dropped) > 6 else ""))
        if not self.posts and errors:
            raise RuntimeError("；".join(errors))

    # ---------- 过滤 ----------
    def _spam_reason(self, it: dict) -> str | None:
        text = f"{it['full_name']} {it.get('description') or ''}"
        for rx in self.blacklist:
            if rx.search(text):
                return f"命中黑名单 {rx.pattern}"
        if (it["stargazers_count"] >= self.cfg.get("ghost_min_stars", 100)
                and it.get("forks_count", 0) == 0 and it.get("open_issues_count", 0) == 0):
            return f"{it['stargazers_count']} star 但 0 fork 0 issue"
        return None

    # ---------- 入库 ----------
    def _put(self, it: dict, track: str, trending: tuple[str, int] | None = None):
        full = it["full_name"]
        reason = self._spam_reason(it)
        if reason:
            if all(full != n for n, _ in self.dropped):
                self.dropped.append((full, reason))
            return
        text = " ".join([full, it.get("description") or "", " ".join(it.get("topics", []))])
        matched_keywords = self.matcher.match(text)
        if not matched_keywords:
            return
        now = datetime.now(timezone.utc)
        created = parse_iso(it["created_at"])
        age_days = max((now - created).total_seconds() / 86400, 0.5)
        per_day = round(it["stargazers_count"] / age_days, 1)
        post = self.posts.get(full)
        if post is None:
            post = Post(
                platform="github", post_id=full, title=full, url=it["html_url"],
                published_at=created, updated_at=parse_iso(it["pushed_at"]),
                comments_count=it.get("open_issues_count", 0), stars_or_collects=it["stargazers_count"],
                summary=clean_text(it.get("description")), matched_keywords=matched_keywords,
                extra={"forks": it["forks_count"], "language": it.get("language"), "topics": it.get("topics", []),
                       "stars_per_day": per_day, "tracks": [], "trending": {}},
            )
            self.posts[full] = post
        if track not in post.extra["tracks"]:
            post.extra["tracks"].append(track)
        if trending:
            period, n = trending
            post.extra["trending"][period] = n
        # 排序热度：Trending 榜内涨星折成日均，与新项目的日均涨星同口径。
        # 只靠“活跃大项目”入选的老仓库没有当日涨星数据，“总星数÷年龄”只是历史均值，不代表当下热度，所以降权
        t = post.extra["trending"]
        base = max(post.extra["stars_per_day"], t.get("daily", 0), t.get("weekly", 0) / 7)
        if any(x != TRACK_BIG for x in post.extra["tracks"]):
            post.extra["heat_per_day"] = round(base, 1)
        else:
            post.extra["heat_per_day"] = round(base * self.cfg.get("big_heat_discount", 0.1), 1)

    # ---------- 轨道一：Search（新项目 + 活跃大项目） ----------
    def _search(self, f: Fetcher):
        c = self.cfg
        w = self.window
        rng = f"{_iso_z(w.start)}..{_iso_z(w.end)}"
        created_from = (w.end - timedelta(days=c["new_created_days"])).strftime("%Y-%m-%d")
        tracks = [
            (TRACK_NEW, f"created:>={created_from} pushed:{rng} stars:>={c['new_min_stars']}", c["new_pages"]),
            (TRACK_BIG, f"pushed:{rng} stars:>={c['big_min_stars']}", c["big_pages"]),
        ]
        per_page = 50
        for kw in c["queries"]:
            term = f'"{kw}"' if " " in kw else kw
            for track, quals, pages in tracks:
                q = f"{term} in:name,description,topics {quals}"
                for page in range(1, pages + 1):
                    r = f.get("https://api.github.com/search/repositories",
                              params={"q": q, "sort": "stars", "order": "desc", "per_page": per_page, "page": page})
                    if r.status_code != 200:
                        raise RuntimeError(f"GitHub 搜索 HTTP {r.status_code}: {r.text[:200]}")
                    items = r.json().get("items", [])
                    for it in items:
                        self._put(it, track)
                    self.log(f"  github [{kw}] {track} p{page}: {len(items)} 条")
                    if len(items) < per_page:
                        break

    # ---------- 轨道二：Trending ----------
    @staticmethod
    def parse_trending(page: str) -> list[dict]:
        out = []
        for a in _ARTICLE.findall(page):
            name = _NAME.search(a)
            if not name:
                continue
            desc = _DESC.search(a)
            gained = _PERIOD_STARS.search(a)
            out.append({"name": name.group(1), "desc": strip_html(desc.group(1)) if desc else "",
                        "gained": to_int(gained.group(1).replace(",", "")) if gained else 0})
        return out

    def _trending(self, web: Fetcher, core: Fetcher):
        span_days = (self.window.end - self.window.start).total_seconds() / 86400
        for period in self.cfg.get("trending", ["daily", "weekly"]):
            if period == "weekly" and span_days <= 1.5:
                self.notes.append("时间窗口不到 2 天，已跳过 Trending 周榜")
                continue
            r = web.get("https://github.com/trending", params={"since": period})
            if r.status_code != 200:
                self.notes.append(f"Trending {period} HTTP {r.status_code}，已跳过")
                self.issues.add("github", "列表抓取·Trending", "警告", f"HTTP {r.status_code}",
                                title=f"Trending {period}", url="https://github.com/trending", status=str(r.status_code))
                continue
            items = self.parse_trending(r.text)
            if not items:
                self.notes.append(f"Trending {period} 解析到 0 个仓库，页面结构可能已变化")
                self.issues.add("github", "列表抓取·Trending", "警告", "解析到 0 个仓库", title=f"Trending {period}",
                                detail="页面结构可能已变化")
                continue
            hit = 0
            for t in items:
                if not self.matcher.match(t["name"], t["desc"]):
                    continue
                rr = core.get(f"https://api.github.com/repos/{t['name']}")
                if rr.status_code != 200:
                    self.notes.append(f"Trending 仓库 {t['name']} 详情 HTTP {rr.status_code}，已跳过")
                    self.issues.add("github", "列表抓取·Trending", "警告", f"HTTP {rr.status_code}", title=t["name"],
                                    url=f"https://github.com/{t['name']}", status=str(rr.status_code), detail=rr.text[:200])
                    continue
                self._put(rr.json(), TRACK_TREND[period], trending=(period, t["gained"]))
                hit += 1
            self.log(f"  github Trending {period}: 榜单 {len(items)} 个，命中 Agent 关键词 {hit} 个")
