from __future__ import annotations

import re


class KeywordMatcher:
    def __init__(self, keywords, exclude_title=()):
        self.patterns = []
        for k in keywords:
            if k.isascii():
                # 前后都要词边界，只允许尾部带复数 s：MCP4017、mcpxyz 不再误命中 mcp，agents、skills 仍能命中
                # 不用 \b，因为“MCP协议”里汉字也算 \w，\b 会把它挡掉
                pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(k) + r"(?:e?s)?(?![A-Za-z0-9])", re.I)
            else:
                pat = re.compile(re.escape(k))
            self.patterns.append((k, pat))
        self.exclude = [e.lower() for e in exclude_title]

    def match(self, *texts: str) -> list[str]:
        text = "\n".join(t for t in texts if t)
        return [k for k, p in self.patterns if p.search(text)]

    def excluded(self, title: str) -> bool:
        t = title.lower()
        return any(e in t for e in self.exclude)
