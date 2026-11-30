from __future__ import annotations

import re
from datetime import timezone

from ..http import Fetcher, from_ts, parse_iso, strip_html
from ..models import Post
from .base import Adapter


class V2EX(Adapter):
    name = "v2ex"

    def run(self):
        c = self.cfg
        token = self.env.get("V2EX_TOKEN")
        self.blocked = set(c.get("blocked_nodes", []))
        self.title_block = [re.compile(p, re.I) for p in c.get("exclude_title_regex", [])]
        self.title_dropped = 0
        self.fetchers = []
        # v2ex 官方接口，按配置走代理
        official = Fetcher(proxy=self.proxy, headers={"Authorization": f"Bearer {token}"} if token else None,
                           delay=(1.0, 2.0))
        # sov2ex 是第三方搜索服务，国内可直连
        search = Fetcher(delay=(1.0, 2.0))
        self.fetchers = [official, search]
        try:
            self.node_names = self._load_node_names(official)
            self._sov2ex(search, c)
            if token:
                self._nodes_v2(official, c)
            else:
                self.notes.append("未配置 V2EX_TOKEN：官方节点列表只能取每节点最新 10 条，深度翻页需要 Token")
                self._nodes_v1(official, c)
        finally:
            self.requests = sum(f.requests for f in self.fetchers)
            if self.title_dropped:
                self.notes.append(f"标题黑名单（求职/招聘/推广）过滤了 {self.title_dropped} 条")

    def _title_blocked(self, title: str) -> bool:
        if any(rx.search(title) for rx in self.title_block):
            self.title_dropped += 1
            return True
        return False

    def _load_node_names(self, f: Fetcher) -> dict:
        try:
            r = f.get("https://www.v2ex.com/api/nodes/all.json")
            return {n["id"]: n["name"] for n in r.json()}
        except Exception as e:
            self.notes.append(f"节点名映射加载失败，sov2ex 结果无法按节点屏蔽: {e}")
            return {}

    def _sov2ex(self, f: Fetcher, c: dict):
        gte, lte = int(self.window.start.timestamp()), int(self.window.end.timestamp())
        size = 50
        for kw in c["search_queries"]:
            for page in range(c["search_pages"]):
                r = f.get("https://www.sov2ex.com/api/search", params={
                    "q": kw, "from": page * size, "size": size, "sort": "created", "order": 0,
                    "gte": gte, "lte": lte,
                })
                if r.status_code != 200:
                    raise RuntimeError(f"sov2ex HTTP {r.status_code}: {r.text[:200]}")
                hits = r.json().get("hits", [])
                for h in hits:
                    s = h["_source"]
                    node = self.node_names.get(s.get("node"), str(s.get("node")))
                    if node in self.blocked or self._title_blocked(s["title"]):
                        continue
                    created = parse_iso(s["created"]).replace(tzinfo=timezone.utc)
                    text = strip_html(s.get("content"))
                    self.add(Post(
                        platform="v2ex",
                        post_id=str(s["id"]),
                        title=s["title"],
                        url=f"https://www.v2ex.com/t/{s['id']}",
                        published_at=created,
                        updated_at=created,
                        comments_count=s.get("replies", 0),
                        summary=text[:300],
                        matched_keywords=self.matcher.match(s["title"], text),
                        extra={"node": node, "author": s.get("member"), "via": "sov2ex"},
                    ))
                self.log(f"  v2ex/sov2ex [{kw}] p{page + 1}: {len(hits)} 条")
                if len(hits) < size:
                    break

    def _topic_post(self, t: dict, node: str) -> Post | None:
        if self._title_blocked(t["title"]):
            return None
        text = strip_html(t.get("content"))
        kws = self.matcher.match(t["title"], text)
        if not kws:
            return None
        return Post(
            platform="v2ex",
            post_id=str(t["id"]),
            title=t["title"],
            url=f"https://www.v2ex.com/t/{t['id']}",
            published_at=from_ts(t["created"]),
            updated_at=from_ts(t.get("last_touched") or t["created"]),
            comments_count=t.get("replies", 0),
            summary=text[:300],
            matched_keywords=kws,
            extra={"node": node, "via": "node"},
        )

    def _nodes_v1(self, f: Fetcher, c: dict):
        for node in c["nodes"]:
            if node in self.blocked:
                continue
            r = f.get("https://www.v2ex.com/api/topics/show.json", params={"node_name": node})
            data = r.json()
            if not isinstance(data, list):
                self.notes.append(f"节点 {node} 不存在或不可用")
                continue
            for t in data:
                p = self._topic_post(t, node)
                if p:
                    self.add(p)
            self.log(f"  v2ex/node v1 [{node}]: {len(data)} 条")

    def _nodes_v2(self, f: Fetcher, c: dict):
        start_ts = self.window.start.timestamp()
        for node in c["nodes"]:
            if node in self.blocked:
                continue
            for page in range(1, c["node_pages"] + 1):
                r = f.get(f"https://www.v2ex.com/api/v2/nodes/{node}/topics", params={"p": page})
                if r.status_code != 200:
                    self.notes.append(f"节点 {node} v2 接口 HTTP {r.status_code}: {r.text[:120]}")
                    break
                topics = r.json().get("result", [])
                for t in topics:
                    p = self._topic_post(t, node)
                    if p:
                        self.add(p)
                self.log(f"  v2ex/node v2 [{node}] p{page}: {len(topics)} 条")
                if not topics or all((t.get("last_touched") or t["created"]) < start_ts for t in topics):
                    break
