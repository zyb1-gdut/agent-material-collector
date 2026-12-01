from __future__ import annotations

from ..issues import IssueLog
from ..keywords import KeywordMatcher
from ..models import Post, Window


class Adapter:
    name = ""

    def __init__(self, cfg: dict, env: dict, window: Window, matcher: KeywordMatcher, log):
        self.cfg = cfg
        self.env = env
        self.window = window
        self.matcher = matcher
        self.log = log
        self.posts: dict[str, Post] = {}
        self.requests = 0
        self.notes: list[str] = []
        self.issues = IssueLog()   # collect.py 会换成整次运行共用的那一份
        self.dropped_count = 0     # 在适配器内部就被丢掉的条数（黑名单、反刷星等），汇总页统计用

    def enrich(self, posts: list[Post]):
        """可选：在排序、去重、截断之后，只对最终入选的素材补全字段（如 CSDN 的摘要和精确发布时间）。默认什么都不做。"""

    def refresh(self, posts: list[Post]):
        """可选：对筛选后的素材做二次校准（如 V2EX 的回复数），默认什么都不做。"""

    @property
    def proxy(self):
        return self.env.get("PROXY_URL") or None if self.cfg.get("use_proxy") else None

    def add(self, post: Post):
        old = self.posts.get(post.post_id)
        if old is None or (post.comments_count, post.views) > (old.comments_count, old.views):
            self.posts[post.post_id] = post

    def run(self):
        raise NotImplementedError
