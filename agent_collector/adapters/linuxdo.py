from __future__ import annotations

from .. import cfbrowser
from ..http import Fetcher, parse_iso, strip_html, strip_linuxdo_promo
from ..models import Post
from .base import Adapter


class LinuxDo(Adapter):
    name = "linux_do"

    def run(self):
        c = self.cfg
        headers = {}
        cookie = self.env.get("LINUXDO_COOKIE")
        if cookie:
            headers["Cookie"] = cookie
            if self.env.get("LINUXDO_UA"):
                headers["User-Agent"] = self.env["LINUXDO_UA"]
            else:
                self.notes.append("已配置 LINUXDO_COOKIE 但没配 LINUXDO_UA：cf_clearance 绑定浏览器 UA，建议一并填写")
        else:
            self.notes.append("未配置 LINUXDO_COOKIE：本机若被 Cloudflare 验证拦截（cf-mitigated=challenge）则无法读取")
        self.cf = cfbrowser.from_source_cfg(c, self.proxy, self.log)   # 遇 Cloudflare 质询时才会真正启动 Chrome
        f = Fetcher(proxy=self.proxy, headers=headers, impersonate=True, delay=tuple(c["delay"]),
                    retry_statuses=(403, 429, 500, 502, 503, 504), backoff=60, retries=2, fallback=self.cf)
        try:
            feeds = [f"/c/{x}.json" for x in c["categories"]] or ["/latest.json"]
            for feed in feeds:
                self._scan(f, feed, c)
        finally:
            self.requests = f.requests
            self._drain_cf()

    def _drain_cf(self):
        """把浏览器兜底的事件（启用、过盾耗时、失败原因）写进问题日志和运行提示。"""
        for level, kind, detail in (self.cf.drain() if getattr(self, "cf", None) else []):
            self.issues.add("linux_do", "Cloudflare 浏览器兜底", level, kind, detail=detail)
            self.notes.append(f"{kind}：{detail}")

    def _scan(self, f: Fetcher, feed: str, c: dict):
        created_mode = self.window.mode == "created"
        start = self.window.start
        for page in range(c["max_pages"]):
            params = {"page": page}
            if created_mode:
                params["order"] = "created"
            r = f.get("https://linux.do" + feed, params=params)
            if r.status_code != 200:
                raise RuntimeError(
                    f"LINUX DO {feed} HTTP {r.status_code} cf-mitigated={r.headers.get('cf-mitigated')} "
                    f"body={r.text[:80]!r}")
            topics = r.json().get("topic_list", {}).get("topics", [])
            if not topics:
                break
            fresh = 0
            for t in topics:
                created = parse_iso(t["created_at"])
                updated = parse_iso(t.get("last_posted_at") or t["created_at"])
                if not t.get("pinned") and (created if created_mode else updated) >= start:
                    fresh += 1
                tags = [x["name"] if isinstance(x, dict) else x for x in t.get("tags", [])]
                excerpt = strip_linuxdo_promo(strip_html(t.get("excerpt")))
                kws = self.matcher.match(t["title"], " ".join(tags), excerpt)
                if not kws:
                    continue
                self.add(Post(
                    platform="linux_do",
                    post_id=str(t["id"]),
                    title=t["title"],
                    url=f"https://linux.do/t/topic/{t['id']}",
                    published_at=created,
                    updated_at=updated,
                    views=t.get("views", 0),
                    likes=t.get("like_count", 0),
                    comments_count=max(t.get("posts_count", 1) - 1, 0),
                    summary=excerpt,
                    matched_keywords=kws,
                    extra={"category_id": t.get("category_id"), "tags": tags},
                ))
            self.log(f"  linux_do {feed} p{page}: {len(topics)} 条，窗口内 {fresh} 条")
            if fresh == 0:
                break
            if page == c["max_pages"] - 1:
                self.notes.append(f"{feed} 翻到 {c['max_pages']} 页上限时仍在窗口内，可能未取全，可调大 max_pages")
