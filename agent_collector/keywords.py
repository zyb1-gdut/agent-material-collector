from __future__ import annotations

import re


class KeywordMatcher:
    def __init__(self, keywords, exclude_title=()):
        self.patterns = []
        for k in keywords:
            if k.isascii():
                pat = re.compile(r"(?<![A-Za-z])" + re.escape(k), re.I)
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
