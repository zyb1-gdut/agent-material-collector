from __future__ import annotations

from ..http import Fetcher, from_ts, strip_html, to_int
from ..models import Post
from .base import Adapter

FEED = "https://api.juejin.cn/recommend_api/v1/article/recommend_tag_feed"
TAG_LIST = "https://api.juejin.cn/tag_api/v1/query_tag_list"
SEARCH = "https://api.juejin.cn/search_api/v1/search"


class Juejin(Adapter):
    name = "juejin"

    def run(self):
        c = self.cfg
        f = Fetcher(proxy=self.proxy, headers={"Content-Type": "application/json", "Origin": "https://juejin.cn"},
                    delay=(0.8, 1.6))
        start_ts = self.window.start.timestamp()
        try:
            for kw in c.get("queries") or []:
                self._search(f, kw, c, start_ts)
            for tag in c.get("tags") or []:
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
                    arts = [self._split(x) for x in j.get("data") or []]
                    arts = [(a, au) for a, au in arts if a]
                    for a, au in arts:
                        self._add(a, author=au)
                    self.log(f"  juejin 标签[{tag}] p{page + 1}: {len(arts)} 条")
                    # 标签流按发布时间严格倒序，整页都早于窗口起点即可停止
                    if not j.get("has_more") or not arts or all(int(a["ctime"]) < start_ts for a, _ in arts):
                        break
                    cursor = j["cursor"]
        finally:
            self.requests = f.requests

    def _search(self, f: Fetcher, kw: str, c: dict, start_ts: float):
        """关键词检索。搜索接口的排序不如标签流严格，所以不靠“整页都更早”来省请求，
        固定翻 query_pages 页，按 ctime 在后续阶段统一按时间窗口过滤。"""
        cursor = "0"
        got = 0
        for page in range(c.get("query_pages", 3)):
            r = f.post(SEARCH, json={"key_word": kw, "id_type": 2, "cursor": cursor, "limit": 20,
                                     "search_type": 0, "sort_type": 1, "period_type": 0})
            j = r.json()
            if r.status_code != 200 or j.get("err_no") != 0:
                raise RuntimeError(f"掘金搜索失败 HTTP {r.status_code}: {r.text[:200]}")
            arts = [self._split(x.get("result_model") or {}) for x in j.get("data") or []]
            arts = [(a, au) for a, au in arts if a]
            for a, au in arts:
                self._add(a, via="search", author=au)
            got += len(arts)
            self.log(f"  juejin 搜索[{kw}] p{page + 1}: {len(arts)} 条")
            if not j.get("has_more") or not arts:
                break
            cursor = j.get("cursor") or "0"

    def _tag_id(self, f: Fetcher, tag: str) -> str | None:
        r = f.post(TAG_LIST, json={"cursor": "0", "key_word": tag, "limit": 10, "sort_type": 1})
        for t in r.json().get("data") or []:
            info = t.get("tag") or {}
            if info.get("tag_name", "").lower() == tag.lower():
                return str(t["tag_id"])
        return None

    @staticmethod
    def _split(x: dict) -> tuple[dict, dict]:
        """掘金两个接口的嵌套不一样：搜索结果在 result_model 下，标签流可能直接平铺，也可能塞进 item_info。"""
        node = x.get("item_info") or x
        return node.get("article_info") or {}, node.get("author_user_info") or {}

    def _add(self, a: dict, via: str = "tag", author: dict | None = None):
        title = strip_html(a["title"])
        brief = strip_html(a.get("brief_content"))
        author = author or {}
        # 作者是主题里 max_per_author（同作者限额）的依据，掘金代理商矩阵号靠这个挡
        author_id = str(author.get("user_id") or a.get("user_id") or "")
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
            extra={"read_time": a.get("read_time"), "via": via,
                   "author_id": author_id, "author": author.get("user_name") or ""},
        ))
