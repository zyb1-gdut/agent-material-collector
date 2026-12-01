"""同作者重复发帖去重（纯规则）。

同一平台、同一作者、标题高度相似的帖子视为同一内容的重发，只保留评论最多的一条，
并在保留的那条上记录重发次数。必须在评论配额选择之前执行，否则配额会被重复帖占掉。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher


def _norm(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.lower())


def similarity(a: str, b: str) -> float:
    """SequenceMatcher 的结果和参数顺序有关，两个方向都算、取较小值：结果稳定，也更保守（宁可漏合并，不误杀）。"""
    return min(SequenceMatcher(None, a, b, autojunk=False).ratio(),
               SequenceMatcher(None, b, a, autojunk=False).ratio())


def dedupe_same_author(posts: list, threshold: float = 0.5) -> tuple[list, int]:
    """返回 (去重后的列表, 被合并掉的条数)。保持传入顺序（调用方已按热度排序）。"""
    by_author: dict[str, list[int]] = {}
    for i, p in enumerate(posts):
        a = (p.extra.get("author") or "").strip().lower()
        if a:
            by_author.setdefault(a, []).append(i)

    parent = list(range(len(posts)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    norm = {i: _norm(p.title) for i, p in enumerate(posts)}
    for idxs in by_author.values():
        for a in range(len(idxs)):
            for b in range(a + 1, len(idxs)):
                i, j = idxs[a], idxs[b]
                if similarity(norm[i], norm[j]) >= threshold:
                    parent[find(i)] = find(j)

    groups: dict[int, list[int]] = {}
    for i in range(len(posts)):
        groups.setdefault(find(i), []).append(i)

    drop = set()
    for members in groups.values():
        if len(members) < 2:
            continue
        # 评论最多的留下；一样多时留发布更新的
        keep = max(members, key=lambda i: (posts[i].comments_count, posts[i].published_at))
        posts[keep].extra["reposts"] = len(members) - 1
        posts[keep].extra["repost_ids"] = [posts[i].post_id for i in members if i != keep]
        drop.update(i for i in members if i != keep)
    return [p for i, p in enumerate(posts) if i not in drop], len(drop)
