from __future__ import annotations

from ..http import Fetcher, from_ts, strip_html, to_int
from ..models import Post
from .base import Adapter

FEED = "https://api.juejin.cn/recommend_api/v1/article/recommend_tag_feed"
TAG_LIST = "https://api.juejin.cn/tag_api/v1/query_tag_list"


class Juejin(Adapter):
    name = "juejin"

    def run(self):
        c = self.cfg
        f = Fetcher(proxy=self.proxy, headers={"Content-Type": "application/json", "Origin": "https://juejin.cn"},
                    delay=(0.8, 1.6))
        start_ts = self.window.start.timestamp()
        try:
            for tag in c["tags"]:
                tag_id = self._tag_id(f, tag)
                if not tag_id:
                    self.notes.append(f"掘金未找到标签「{tag}」，已跳过")
                    self.issues.add("juejin", "列表抓取", "警告", "标签不存在", title=f"标签 {tag}", detail="config.yaml 的 tags 里有掘金不存在的标签")
                    continue
                cursor = "0"
                for page in range(c["max_pages"]):
                    r = f.post(FEED, json={"id_type": 2, "sort_type": 300, "tag_ids": [tag_id],
                                           "cursor": cursor, "limit": 20, "client_type": 2608})
                    j = r.json()
                    if r.status_code != 200 or j.get("err_no") != 0:
                        raise RuntimeError(f"掘金标签流失败 HTTP {r.status_code}: {r.text[:200]}")
                    arts = [a for a in ((x.get("item_info") or {}).get("article_info") or x.get("article_info")
                                        for x in j.get("data") or []) if a]
                    for a in arts:
                        self._add(a)
                    self.log(f"  juejin 标签[{tag}] p{page + 1}: {len(arts)} 条")
                    # 标签流按发布时间严格倒序，整页都早于窗口起点即可停止
                    if not j.get("has_more") or not arts or all(int(a["ctime"]) < start_ts for a in arts):
                        break
                    cursor = j["cursor"]
        finally:
            self.requests = f.requests

    def _tag_id(self, f: Fetcher, tag: str) -> str | None:
        r = f.post(TAG_LIST, json={"cursor": "0", "key_word": tag, "limit": 10, "sort_type": 1})
        for t in r.json().get("data") or []:
            info = t.get("tag") or {}
            if info.get("tag_name", "").lower() == tag.lower():
                return str(t["tag_id"])
        return None

    def _add(self, a: dict):
        title = strip_html(a["title"])
        brief = strip_html(a.get("brief_content"))
        self.add(Post(
            platform="juejin",
            post_id=str(a["article_id"]),
            title=title,
            url=f"https://juejin.cn/post/{a['article_id']}",
            published_at=from_ts(a["ctime"]),
            updated_at=from_ts(a.get("mtime") or a["ctime"]),
            views=to_int(a.get("view_count")),
            likes=to_int(a.get("digg_count")),
            comments_count=to_int(a.get("comment_count")),
            stars_or_collects=to_int(a.get("collect_count")),
            summary=brief,
            matched_keywords=self.matcher.match(title, brief),
            extra={"read_time": a.get("read_time")},
        ))
