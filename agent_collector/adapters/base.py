from __future__ import annotations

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

    @property
    def proxy(self):
        return self.env.get("PROXY_URL") or None if self.cfg.get("use_proxy") else None

    def add(self, post: Post):
        old = self.posts.get(post.post_id)
        if old is None or (post.comments_count, post.views) > (old.comments_count, old.views):
            self.posts[post.post_id] = post

    def run(self):
        raise NotImplementedError
