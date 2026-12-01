from __future__ import annotations

import re
from datetime import timezone

from ..http import Fetcher, from_ts, parse_iso, strip_html
from ..issues import classify, status_of
from ..resonance import extract_repos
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
            self.dropped_count = self.title_dropped
            if self.title_dropped:
                self.notes.append(f"标题黑名单（求职/招聘/推广）过滤了 {self.title_dropped} 条")

    def add(self, post: Post):
        """同一个帖子可能同时来自 sov2ex 和官方节点接口。官方的回复数是实时的，sov2ex 的是索引快照（常常偏低甚至为 0），
        所以官方数据优先，不能再按“回复数大的留下”来合并。"""
        old = self.posts.get(post.post_id)
        if old is not None:
            if old.extra.get("replies_exact") and not post.extra.get("replies_exact"):
                return
            if post.extra.get("replies_exact") and not old.extra.get("replies_exact"):
                self.posts[post.post_id] = post
                return
        super().add(post)

    def refresh(self, posts: list[Post]):
        """用官方接口 topics/show.json?id= 校准 sov2ex 来的帖子的回复数和最后活跃时间，一帖一次请求。

        只校准已通过关键词和黑名单筛选的帖子（不是所有抓到的），数量有上限，失败时保留原值并记入问题日志。
        """
        todo = [p for p in posts if not p.extra.get("replies_exact")]
        if not todo:
            return
        # 从新到旧：最新的帖子回复数变化最快，也最可能出现在“新上榜/飙升”里
        todo.sort(key=lambda p: p.published_at, reverse=True)
        limit = self.cfg.get("refresh_replies_max", 30)
        floor = self.cfg.get("refresh_min_remaining", 20)
        official = self.fetchers[0]
        before = official.requests
        ok = fails = 0
        remaining = None
        stop_reason = ""
        for p in todo[:limit]:
            if fails >= 3:  # 连续失败多半是网络问题，继续只会更慢
                stop_reason = "连续 3 次失败"
                break
            try:
                r = official.get("https://www.v2ex.com/api/topics/show.json", params={"id": p.post_id})
                rem = r.headers.get("x-rate-limit-remaining")
                remaining = int(rem) if rem and rem.isdigit() else remaining
                if r.status_code == 429:
                    stop_reason = "遇到 429 限流"
                    break
                data = r.json() if r.status_code == 200 else None
                if not isinstance(data, list) or not data:
                    raise RuntimeError(f"HTTP {r.status_code} {r.text[:120]}")
                t = data[0]
                p.comments_count = int(t.get("replies", p.comments_count))
                if t.get("last_touched"):
                    p.updated_at = from_ts(t["last_touched"])
                p.extra["replies_exact"] = True
                ok += 1
                fails = 0
            except Exception as e:
                fails += 1
                self.issues.add("v2ex", "回复数校准", "警告", classify(e), title=p.title, url=p.url,
                                status=status_of(str(e)), detail=str(e), key=f"v2ex:{p.post_id}:replies")
            if remaining is not None and remaining <= floor:
                stop_reason = f"剩余额度 {remaining} 次，已降到 {floor} 次以下"
                break
        self.requests += official.requests - before
        left = len(todo) - ok
        self.log(f"  v2ex 回复数校准：成功 {ok} 条，未校准 {left} 条（共 {len(todo)} 条来自 sov2ex）"
                 + (f"，剩余额度 {remaining}" if remaining is not None else ""))
        if stop_reason:
            msg = f"提前中止：{stop_reason}，把剩余额度留给评论阶段；已校准 {ok} 条，其余沿用 sov2ex 的回复数（偏低）"
            self.notes.append(msg)
            self.issues.add("v2ex", "回复数校准", "警告", "提前中止（保护额度）", detail=msg + (f"。X-Rate-Limit-Remaining={remaining}" if remaining is not None else ""))
        elif left:
            reason = f"超过上限 {limit} 条" if len(todo) > limit else "部分请求失败"
            self.notes.append(f"{left} 条帖子的回复数没能校准（{reason}），沿用 sov2ex 的数值（偏低）")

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
            self.issues.add("v2ex", "列表抓取", "警告", classify(e), title="节点名映射 nodes/all.json",
                            status=status_of(str(e)), detail=str(e))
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
                        extra={"node": node, "author": s.get("member"), "via": "sov2ex",
                               "gh_links": extract_repos(s.get("content") or "")},  # 主帖完整正文里的 GitHub 链接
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
            extra={"node": node, "author": (t.get("member") or {}).get("username"), "via": "node",
                   "replies_exact": True,   # 官方节点接口的回复数是实时的
                   "gh_links": extract_repos((t.get("content") or "") + "\n" + (t.get("content_rendered") or ""))},
        )

    def _nodes_v1(self, f: Fetcher, c: dict):
        for node in c["nodes"]:
            if node in self.blocked:
                continue
            r = f.get("https://www.v2ex.com/api/topics/show.json", params={"node_name": node})
            data = r.json()
            if not isinstance(data, list):
                self.notes.append(f"节点 {node} 不存在或不可用")
                self.issues.add("v2ex", "列表抓取", "警告", "节点不可用", title=f"节点 {node}",
                                url=f"https://www.v2ex.com/go/{node}", status=str(r.status_code), detail=str(data)[:200])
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
                    self.issues.add("v2ex", "列表抓取", "警告", f"HTTP {r.status_code}", title=f"节点 {node}",
                                    status=str(r.status_code), detail=r.text[:200])
                    break
                topics = r.json().get("result", [])
                for t in topics:
                    p = self._topic_post(t, node)
                    if p:
                        self.add(p)
                self.log(f"  v2ex/node v2 [{node}] p{page}: {len(topics)} 条")
                if not topics or all((t.get("last_touched") or t["created"]) < start_ts for t in topics):
                    break
