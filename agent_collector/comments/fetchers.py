"""各来源的评论抓取。每个 fetcher 的 fetch(post) 返回 (代表评论列表, 可选的 summary 补充)。

约定：每个帖子的请求数固定且很少（LINUX DO 1 次、V2EX 1 次、掘金 1 次、GitHub 3 次）。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .. import cfbrowser
from ..http import Fetcher, clean_text, parse_iso, strip_linuxdo_promo
from ..resonance import extract_repos
from . import filters as F


class CommentFetcher:
    name = ""
    has_likes = True

    def __init__(self, src_cfg: dict, env: dict, window, ccfg: dict, log):
        self.src_cfg, self.env, self.window, self.ccfg, self.log = src_cfg, env, window, ccfg, log
        self.notes: list[str] = []

    @property
    def proxy(self):
        return (self.env.get("PROXY_URL") or None) if self.src_cfg.get("use_proxy") else None

    @property
    def requests(self) -> int:
        return self.f.requests

    def _select(self, comments):
        return F.select(comments, top_n=self.ccfg.get("top_n", 5), has_likes=self.has_likes,
                        min_chars=self.ccfg.get("min_chars", 15))

    def fetch(self, post):
        raise NotImplementedError


class FetchError(Exception):
    """kind 用于汇总失败原因；retryable=False 表示重试也没用（如无权限），记为 skipped 而不是 failed。"""

    def __init__(self, kind: str, msg: str, retryable: bool = True, status: str = "", summary: str = ""):
        super().__init__(msg)
        self.kind, self.retryable = kind, retryable
        self.status, self.summary = status, summary   # 状态码、响应摘要（进问题日志）


def classify_discourse(r) -> FetchError:
    cf = r.headers.get("cf-mitigated")
    head = r.text[:600]
    err_type, errors = None, ""
    try:
        j = r.json()
        err_type, errors = j.get("error_type"), "; ".join(j.get("errors") or [])[:100]
    except Exception:
        pass
    if cf or "Just a moment" in head:
        kind, retry = "Cloudflare 拦截", True
    elif r.status_code == 429:
        kind, retry = "被限流(429)", True
    elif r.status_code in (403, 404, 410) and err_type in ("invalid_access", "not_found", "not_logged_in") or r.status_code in (404, 410):
        kind, retry = f"无权限或已删除({err_type or r.status_code})", False
    elif r.status_code >= 500:
        kind, retry = "服务端错误", True
    else:
        kind, retry = f"HTTP {r.status_code}", True
    detail = (f"HTTP {r.status_code} {kind} | cf-mitigated={cf} retry-after={r.headers.get('retry-after')} "
             f"error_type={err_type} | {errors or head[:80].replace(chr(10), ' ')}")
    h = r.headers
    body_text = errors or re.sub(r"<[^>]+>|\s+", " ", head).strip()
    summary = (f"cf-mitigated={cf}; retry-after={h.get('retry-after')}; server={h.get('server')}; "
               f"content-type={h.get('content-type')}; error_type={err_type}; body={body_text[:160]}")
    return FetchError(kind, detail, retry, status=str(r.status_code), summary=summary)


class LinuxDoComments(CommentFetcher):
    name = "linux_do"

    def __init__(self, *a):
        super().__init__(*a)
        headers = {}
        if self.env.get("LINUXDO_COOKIE"):
            headers["Cookie"] = self.env["LINUXDO_COOKIE"]
            if self.env.get("LINUXDO_UA"):
                headers["User-Agent"] = self.env["LINUXDO_UA"]
        self.cf = cfbrowser.from_source_cfg(self.src_cfg, self.proxy, self.log)
        self.f = Fetcher(proxy=self.proxy, headers=headers, impersonate=True, delay=tuple(self.src_cfg["delay"]),
                         retry_statuses=(429, 500, 502, 503, 504), backoff=60, retries=1, fallback=self.cf)

    def drain_events(self):
        return self.cf.drain() if self.cf else []

    def fetch(self, post):
        # 回复不超过 20 楼：普通接口一次就能拿全；更大的帖子用 summary 精选热门回复。每帖只发 1 次请求。
        big = post.comments_count + 1 > 20
        r = self.f.get(f"https://linux.do/t/{post.post_id}.json", params={"filter": "summary"} if big else None)
        if r.status_code != 200:
            raise classify_discourse(r)
        out, body = [], None
        for p in r.json()["post_stream"]["posts"]:
            if p["post_number"] == 1:
                # 主帖正文就在这次响应里，顺手取前 300 字做摘要，不增加请求
                cooked = re.sub(r'<div class="meta">.*?</div>', "", p["cooked"], flags=re.S)  # 图片灯箱的文件名/尺寸
                body = F.shorten(strip_linuxdo_promo(F.html_to_text(cooked)), 300) or None  # 先剥推广声明模板再截断
                # 共振的强信号：主帖里的 GitHub 链接。只取主帖，评论区的链接是弱信号，不参与（resonance 模块也不读评论）
                post.extra["gh_links"] = extract_repos(" ".join(re.findall(r'href="([^"]+)"', p["cooked"])) + " " + F.html_to_text(cooked))
                continue
            if p.get("post_type", 1) != 1 or p.get("hidden"):
                continue
            text = F.html_to_text(F.strip_quotes(p["cooked"]))  # 先剥引用块，再算字数
            likes = next((a["count"] for a in p.get("actions_summary", []) if a["id"] == 2), 0)
            out.append({"author": p["username"], "likes": likes, "replies": p.get("reply_count", 0),
                        "content": text, "floor": p["post_number"], "type": "reply",
                        "url": f"https://linux.do/t/topic/{post.post_id}/{p['post_number']}"})
        if big:
            self.notes.append(f"{post.post_id} 回复较多，使用 summary 精选模式")
        return self._select(out), body


class V2EXComments(CommentFetcher):
    name = "v2ex"
    has_likes = False  # 接口无点赞字段，用被 @ 次数代替

    def __init__(self, *a):
        super().__init__(*a)
        self.f = Fetcher(proxy=self.proxy, delay=(1.0, 2.0))

    def fetch(self, post):
        r = self.f.get("https://www.v2ex.com/api/replies/show.json", params={"topic_id": post.post_id})
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        rows = r.json()
        if not isinstance(rows, list):
            raise RuntimeError(f"返回异常：{str(rows)[:80]}")
        if len(rows) >= 100:
            self.notes.append(f"{post.post_id} 回复超过 100 条，只分析了前 100 条")
        out = []
        for i, row in enumerate(rows):
            author, text = row["member"]["username"], row["content"]
            # 后续楼层 @ 了该作者的次数，近似“这条回复引发了多少讨论”
            pat = re.compile(r"@" + re.escape(author) + r"(?![\w\-])", re.I)
            mentions = sum(1 for later in rows[i + 1:] if pat.search(later["content"]))
            out.append({"author": author, "likes": 0, "replies": mentions, "content": text,
                        "floor": i + 1, "type": "reply"})
        return self._select(out), None


class JuejinComments(CommentFetcher):
    name = "juejin"

    def __init__(self, *a):
        super().__init__(*a)
        self.f = Fetcher(proxy=self.proxy, headers={"Content-Type": "application/json", "Origin": "https://juejin.cn"},
                         delay=(0.8, 1.6))

    def fetch(self, post):
        r = self.f.post("https://api.juejin.cn/interact_api/v1/comment/list", json={
            "client_type": 2608, "item_id": post.post_id, "item_type": 2, "cursor": "0", "limit": 20, "sort": 1})
        j = r.json()
        if r.status_code != 200 or j.get("err_no") != 0:
            raise RuntimeError(f"HTTP {r.status_code} {j.get('err_msg')}")
        out = []
        for i, x in enumerate(j.get("data") or []):
            ci = x["comment_info"]
            out.append({"author": x["user_info"]["user_name"], "likes": int(ci["digg_count"]),
                        "replies": int(ci["reply_count"]), "content": ci["comment_content"],
                        "floor": i + 1, "type": "reply", "hot": bool(x.get("is_hot"))})
        return self._select(out), None


class GitHubComments(CommentFetcher):
    name = "github"
    API = "https://api.github.com/repos/"

    def __init__(self, *a):
        super().__init__(*a)
        token = self.env.get("GITHUB_TOKEN")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.f = Fetcher(proxy=self.proxy, headers=headers, delay=(0.6, 1.2))
        self.has_token = bool(token)
        self.limit = None
        if not token:
            self.notes.append("未配置 GITHUB_TOKEN：每仓库 3 次请求，未认证额度只有 60 次/小时，建议配置")

    def _get(self, path, **kw):
        r = self.f.get(self.API + path, **kw)
        if self.limit is None and r.headers.get("x-ratelimit-limit"):
            self.limit = int(r.headers["x-ratelimit-limit"])
            self.log(f"  github 评论请求额度：{self.limit} 次/小时（{'已认证' if self.limit > 60 else '未认证'}），"
                     f"剩余 {r.headers.get('x-ratelimit-remaining')}")
        if r.status_code == 403 and r.headers.get("x-ratelimit-remaining") == "0":
            raise RuntimeError("GitHub 额度用尽")
        return r

    @staticmethod
    def readme_snippet(md: str, limit: int = 500) -> str:
        lines, in_code, got = [], False, 0
        for raw in md.splitlines():
            line = raw.strip()
            if line.startswith("```"):
                in_code = not in_code
                continue
            if in_code or not line or line[0] in "|<!>-=*" and not line.startswith("**") and not line.startswith("- "):
                continue
            if line.startswith("[!["):
                continue
            line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)          # 图片
            line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)        # 链接保留文字
            line = clean_text(line)                                    # 实体解码 + 标签/属性残渣
            line = re.sub(r"^[#>\-\*\s]+", "", line).replace("**", "").replace("`", "").strip()
            if len(line) < 15 or line.count("·") >= 2 or line.count("|") >= 2:  # 太短或是导航栏
                continue
            lines.append(line)
            got += len(line)
            if got >= limit:
                break
        return " ".join(lines)[:limit]

    def fetch(self, post):
        repo = post.post_id
        out, summary = [], None

        r = self._get(f"{repo}/readme", headers={"Accept": "application/vnd.github.raw+json"})
        if r.status_code == 200:
            snip = self.readme_snippet(r.text)
            if snip:
                summary = (post.summary + "\n" if post.summary else "") + "README：" + snip

        now = datetime.now(timezone.utc)
        stale_days = self.src_cfg.get("release_stale_days", 60)
        recent_days = self.src_cfg.get("issue_recent_days", 30)

        # 先取最新 Release，用它的新旧决定 Issue 的时间范围（请求数不变，仍是每仓库 3 次）
        release = None
        r = self._get(f"{repo}/releases", params={"per_page": 1})
        if r.status_code == 200:
            release = next((x for x in r.json()[:1] if not x.get("draft")), None)
        stale = False
        if release and release.get("published_at"):
            stale = (now - parse_iso(release["published_at"])).days > stale_days

        # Release 过期：只看近 recent_days 天有更新的 Issue；否则沿用所选时间窗口的起点
        since_dt = now - timedelta(days=recent_days) if stale else self.window.start.astimezone(timezone.utc)
        since = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        issues_out = []
        r = self._get(f"{repo}/issues", params={"sort": "comments", "state": "all", "per_page": 20, "since": since})
        if r.status_code == 200:
            issues = [i for i in r.json() if "pull_request" not in i]
            for i in issues:
                i["_score"] = i["comments"] + i["reactions"]["total_count"] * 2
            for i in sorted(issues, key=lambda i: i["_score"], reverse=True)[:4]:
                if i["comments"] < 2 and i["reactions"]["total_count"] < 3:
                    continue  # 不够“高互动”
                body = F.html_to_text(i.get("body") or "")
                issues_out.append({"author": i["user"]["login"], "likes": i["reactions"]["total_count"],
                                   "replies": i["comments"], "content": F.shorten(clean_text(f"{i['title']}：{body}"), 300),
                                   "floor": i["number"], "type": "issue", "url": i["html_url"],
                                   "tags": ["Issue" if i["state"] == "open" else "Issue(已关闭)"]})
        out.extend(issues_out)

        # Release 新鲜：照常展示；过期：只有近期没有活跃 Issue 时才退回展示它
        if release and (not stale or not issues_out):
            body = F.html_to_text(release.get("body") or "")
            label = f"{release.get('name') or release['tag_name']}（{(release.get('published_at') or '')[:10]}）"
            out.append({"author": (release.get("author") or {}).get("login", ""), "likes": 0, "replies": 0,
                        "content": F.shorten(clean_text(f"{label}：{body}"), 300),
                        "floor": 0, "type": "release", "url": release["html_url"],
                        "tags": ["Release（较旧）"] if stale else ["Release"]})
        return out, summary


FETCHERS = {"linux_do": LinuxDoComments, "v2ex": V2EXComments, "juejin": JuejinComments, "github": GitHubComments}
