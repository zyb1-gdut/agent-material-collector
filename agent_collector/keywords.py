from __future__ import annotations

import re


class KeywordMatcher:
    def __init__(self, keywords, exclude_title=(), keyword_regex=(), exclude_title_regex=(),
                 exclude_text_regex=()):
        self.patterns = []
        for k in keywords:
            if k.isascii():
                # 前后都要词边界，只允许尾部带复数 s：MCP4017、mcpxyz 不再误命中 mcp，agents、skills 仍能命中
                # 不用 \b，因为“MCP协议”里汉字也算 \w，\b 会把它挡掉
                pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(k) + r"(?:e?s)?(?![A-Za-z0-9])", re.I)
            else:
                # 中英文混排的词（如 "Google 收录"、"GEO 优化"）也要忽略英文大小写，否则 Google/google 会对不上
                pat = re.compile(re.escape(k), re.I)
            self.patterns.append((k, pat))
        # 正则词条：需要上下文的词（如英文 GEO 必须和 SEO/AI 等同现）。支持 {label, pattern} 或 [label, pattern] 或纯字符串
        for item in keyword_regex or ():
            if isinstance(item, dict):
                label, pat = item.get("label") or item.get("pattern"), item["pattern"]
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                label, pat = item
            else:
                label = pat = item
            self.patterns.append((label, re.compile(pat, re.I)))
        self.exclude = [e.lower() for e in exclude_title]
        # 标题黑名单：只看标题，挡广告/招聘这类一眼能认的
        self.exclude_rx = [re.compile(p, re.I) for p in (exclude_title_regex or ())]
        # 标题+摘要黑名单：有些软广标题正常、厂商名只在摘要或正文里（服务商推荐、盾码无界这类）
        self.exclude_text_rx = [re.compile(p, re.I) for p in (exclude_text_regex or ())]

    def match(self, *texts: str) -> list[str]:
        text = "\n".join(t for t in texts if t)
        # 去重：英文 GEO 有两条方向相反的正则，同一段文本可能同时命中，表格里就会出现 "GEO, GEO"
        return list(dict.fromkeys(k for k, p in self.patterns if p.search(text)))

    def why_excluded(self, title: str, text: str = "") -> str | None:
        """被哪条黑名单挡住，返回命中的规则（导出到 dropped.json 用）；没命中返回 None。"""
        t = (title or "").lower()
        for e in self.exclude:
            if e in t:
                return f"标题含「{e}」"
        for rx in self.exclude_rx:
            if rx.search(title or ""):
                return f"标题正则 {rx.pattern}"
        if self.exclude_text_rx:
            full = (title or "") + "\n" + (text or "")
            for rx in self.exclude_text_rx:
                if rx.search(full):
                    return f"标题/摘要正则 {rx.pattern}"
        return None

    def excluded(self, title: str, text: str = "") -> bool:
        """title 参与标题黑名单；text（摘要/正文片段）只参与标题+摘要黑名单。"""
        return self.why_excluded(title, text) is not None
