"""评论清洗与筛选：剥离引用块、过滤水评、按点赞/回复/转折词挑代表评论。"""
from __future__ import annotations

import html
import re

# Discourse 引用块：<aside class="quote ..."> ... </aside>，可能嵌套，由内向外反复剥离
_QUOTE = re.compile(r'<aside[^>]*class="[^"]*\bquote\b[^"]*"[^>]*>(?:(?!<aside).)*?</aside>', re.S | re.I)
_URL = re.compile(r"https?://\S+")
_MENTION = re.compile(r"@[\w\-.]+(?:\s+#\d+)?")

NOISE_WORDS = [
    "感谢分享", "谢谢分享", "谢谢楼主", "感谢楼主", "谢谢", "感谢", "学习了", "学习", "收藏了", "收藏", "支持",
    "前排", "沙发", "板凳", "占位", "围观", "插眼", "蹲", "mark", "马克", "+1", "加一", "同问", "分母", "顶",
    "牛逼", "牛", "强", "好", "厉害", "666", "哈哈", "路过", "打卡", "来了", "先赞后看", "太强了", "不错",
]
_NOISE = re.compile("|".join(re.escape(w) for w in sorted(NOISE_WORDS, key=len, reverse=True)), re.I)

# 转折、负面、踩坑信号：选题价值常在分歧里。英文词加词边界避免命中 button 之类
_CONTRAST_CN = ["但是", "但", "不过", "然而", "踩坑", "不建议", "翻车", "弃坑", "劝退", "后悔", "失望",
                "不如", "没用", "智商税", "吹过", "坑", "崩", "卡死", "太慢", "太贵", "不靠谱", "幻觉"]
_CONTRAST_EN = ["however", "but", "unfortunately", "regret", "broken", "doesn't work", "bug", "overrated"]
_CONTRAST = re.compile("|".join(map(re.escape, _CONTRAST_CN)) + r"|\b(?:" + "|".join(map(re.escape, _CONTRAST_EN)) + r")\b", re.I)


def strip_quotes(cooked: str) -> str:
    prev = None
    while prev != cooked:
        prev, cooked = cooked, _QUOTE.sub("", cooked)
    return cooked


def html_to_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"[ \t ]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


def body_len(text: str) -> int:
    """去掉链接、@提及、标点和空白后的有效字数。"""
    t = _MENTION.sub("", _URL.sub("", text))
    return len(re.sub(r"[\s\W_]+", "", t))


def is_noise(text: str, min_chars: int = 15) -> bool:
    if body_len(text) < min_chars:
        return True
    rest = _NOISE.sub("", _MENTION.sub("", _URL.sub("", text)))
    return len(re.sub(r"[\s\W_]+", "", rest)) < 8


def has_contrast(text: str) -> bool:
    return bool(_CONTRAST.search(text))


def shorten(text: str, n: int) -> str:
    text = _URL.sub("[链接]", text).strip()
    return text if len(text) <= n else text[:n].rstrip() + "…"


def select(comments: list[dict], top_n: int = 5, has_likes: bool = True,
           min_chars: int = 15, cap: int = 8, max_chars: int = 600) -> list[dict]:
    """comments 每项需含 author/likes/replies/content/floor。返回带 tags 的代表评论。

    - 有点赞的平台：按点赞取前 top_n
    - 没点赞的平台（V2EX）：用被 @ 次数 + 字数 + 转折词综合排序
    - 额外保留：回复最多的一条、含转折词的至多 2 条
    """
    pool = []
    for c in comments:
        if is_noise(c["content"], min_chars):
            continue
        c = dict(c, contrast=has_contrast(c["content"]), tags=[])
        pool.append(c)

    def key(c):
        if has_likes:
            return (c["likes"], c["replies"], body_len(c["content"]))
        return (c["replies"] * 3 + (2 if c["contrast"] else 0) + min(body_len(c["content"]), 300) / 100,)

    ranked = sorted(pool, key=key, reverse=True)
    chosen: list[dict] = []

    def take(c, tag):
        if c not in chosen:
            chosen.append(c)
        if tag not in c["tags"]:
            c["tags"].append(tag)

    for c in ranked[:top_n]:
        if has_likes:
            if c["likes"] >= 3:
                take(c, "高赞")
            else:
                take(c, "靠前")
        else:
            take(c, f"被@{c['replies']}次" if c["replies"] else "靠前")
    most = max(pool, key=lambda c: c["replies"], default=None)
    if most and most["replies"] > 0:
        take(most, "多回复" if has_likes else f"被@{most['replies']}次")
    for c in [c for c in ranked if c["contrast"]][:2]:
        take(c, "转折")
    for c in chosen:
        if c["contrast"] and "转折" not in c["tags"]:
            c["tags"].append("转折")

    chosen = sorted(chosen, key=key, reverse=True)[:cap]
    out = []
    for c in chosen:
        c.pop("contrast", None)
        c["content"] = c["content"][:max_chars]
        out.append(c)
    return out
