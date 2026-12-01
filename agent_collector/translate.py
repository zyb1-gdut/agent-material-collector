"""GitHub 英文内容的免费谷歌翻译（translate.googleapis.com 的 gtx 接口，不消耗任何 Token）。

规则：
- 只翻「摘要」和「代表评论」；原文保留在 summary_orig / content_orig，网页里可以展开看
- 中文占比超过阈值（默认 20%）、或几乎没有英文字母的文本不翻
- 翻译结果按原文哈希缓存进 history.db，同一段文字永远只翻一次
- 单条失败或超时：保留原文、记入问题日志，不阻塞；连续失败达到上限就停止，避免被限流后还一条条等超时
"""
from __future__ import annotations

import re

from .http import Fetcher
from .issues import classify, status_of

ENDPOINT = "https://translate.googleapis.com/translate_a/single"
_URL = re.compile(r"https?://\S+")
_CJK = re.compile(r"[一-鿿㐀-䶿]")
_LATIN = re.compile(r"[A-Za-z]")


def chinese_ratio(text: str) -> float:
    """中文字符 /（中文字符 + 英文字母），不算数字、标点、空白和链接。没有任何文字时返回 0。"""
    t = _URL.sub("", text or "")
    cjk, latin = len(_CJK.findall(t)), len(_LATIN.findall(t))
    return cjk / (cjk + latin) if cjk + latin else 0.0


def needs_translation(text: str, max_ratio: float = 0.2) -> bool:
    t = _URL.sub("", text or "")
    return len(_LATIN.findall(t)) >= 4 and chinese_ratio(text) <= max_ratio


def same_text(a: str, b: str) -> bool:
    """忽略空白、大小写和标点后是否一样。谷歌对专有名词、中英混排的文本常常原样返回。"""
    norm = lambda t: re.sub(r"[\s\W_]+", "", (t or "").lower())
    return norm(a) == norm(b)


def parse_response(j) -> str:
    """gtx 返回 [[["译文","原文",...], ...], ..., "en"]，把各段译文拼起来。"""
    if not isinstance(j, list) or not j or not isinstance(j[0], list):
        raise ValueError(f"返回结构不对：{str(j)[:80]}")
    return "".join(seg[0] for seg in j[0] if isinstance(seg, list) and seg and isinstance(seg[0], str))


class TranslateError(Exception):
    def __init__(self, kind: str, msg: str, status: str = ""):
        super().__init__(msg)
        self.kind, self.status = kind, status


class Translator:
    def __init__(self, cfg: dict, env: dict, history=None, issues=None, log=print, fetcher=None):
        self.cfg, self.history, self.issues, self.log = cfg, history, issues, log
        self.max_ratio = cfg.get("max_chinese_ratio", 0.2)
        self.limit_fail = cfg.get("max_consecutive_failures", 4)
        proxy = (env.get("PROXY_URL") or None) if cfg.get("use_proxy", True) else None
        self.f = fetcher or Fetcher(proxy=proxy, delay=tuple(cfg.get("delay", [0.3, 0.8])), timeout=cfg.get("timeout", 10),
                                    retries=0, retry_statuses=())
        self.stats = {"translated": 0, "cached": 0, "skipped": 0, "failed": 0, "not_tried": 0, "unchanged": 0}
        self.fails = 0
        self.stopped = False

    # ---------- 单段文本 ----------
    def _request(self, text: str) -> str:
        try:
            r = self.f.get(ENDPOINT, params={"client": "gtx", "sl": "auto", "tl": "zh-CN", "dt": "t", "q": text[:1800]})
        except Exception as e:
            raise TranslateError(classify(e), str(e)[:200])
        if r.status_code != 200:
            kind = "被限流(429)" if r.status_code == 429 else f"HTTP {r.status_code}"
            body = re.sub(r"<[^>]+>|\s+", " ", r.text[:300]).strip()[:160]
            raise TranslateError(kind, f"HTTP {r.status_code} {body}", str(r.status_code))
        try:
            zh = parse_response(r.json())
        except Exception as e:
            raise TranslateError("返回无法解析", str(e)[:200], "200")
        if not zh.strip():
            raise TranslateError("译文为空", "接口返回了空译文", "200")
        return zh.strip()

    def translate(self, text: str, *, source: str = "github", title: str = "", url: str = "", key: str = "") -> str | None:
        """返回中文译文；不需要翻或失败时返回 None（调用方保留原文）。"""
        if not needs_translation(text, self.max_ratio):
            self.stats["skipped"] += 1
            return None
        if self.history:
            hit = self.history.get_translation(text)
            if hit:
                self.stats["cached"] += 1
                return hit
        if self.stopped:
            self.stats["not_tried"] += 1   # 已经因连续失败停止，这条没有发请求，不算“失败”
            return None
        try:
            zh = self._request(text)
        except TranslateError as e:
            self.fails += 1
            self.stats["failed"] += 1
            if self.issues is not None:
                if key:
                    self.issues.drop(key, "翻译")
                self.issues.add(source, "翻译", "失败", e.kind, title=title, url=url, status=e.status or status_of(str(e)),
                                detail=str(e), key=key)
                self.issues.collapse("翻译")   # 同一个仓库的摘要和几条评论失败原因相同，合并成一行
            if self.fails >= self.limit_fail:
                self.stopped = True
                self.log(f"  翻译连续失败 {self.fails} 次，已停止翻译（剩余文本保留原文）。国内通常需要代理，检查 PROXY_URL")
                if self.issues is not None:
                    self.issues.add(source, "翻译", "警告", "连续失败已停止", detail=f"连续 {self.fails} 次失败，之后的文本没有尝试翻译")
            return None
        self.fails = 0
        if key and self.issues is not None:
            self.issues.drop(key, "翻译")
        if self.history:
            self.history.save_translation(text, zh)
        self.stats["translated"] += 1
        return zh

    # ---------- 套用到素材 ----------
    def apply(self, posts: list) -> dict:
        """对一批 GitHub 素材翻译摘要和代表评论。幂等：已翻译过的以 *_orig 里的原文为准重新套用。"""
        for p in posts:
            src = p.summary_orig or p.summary
            zh = self.translate(src, source=p.platform, title=p.title, url=p.url, key=f"{p.platform}:{p.post_id}:摘要")
            if zh and same_text(zh, src):
                zh = None
                self.stats["unchanged"] += 1   # 译文和原文一样，等于没翻
            if zh:
                p.summary_orig, p.summary = src, zh
            for i, c in enumerate(p.top_comments):
                src = c.get("content_orig") or c["content"]
                zh = self.translate(src, source=p.platform, title=p.title, url=c.get("url") or p.url,
                                    key=f"{p.platform}:{p.post_id}:评论{i}")
                if zh and same_text(zh, src):
                    zh = None
                    self.stats["unchanged"] += 1
                if zh:
                    c["content_orig"], c["content"] = src, zh
        return self.stats
