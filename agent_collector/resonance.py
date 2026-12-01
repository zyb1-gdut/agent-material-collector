"""跨平台共振（第一档，纯规则）：找出同一个 GitHub 项目同时出现在多个平台的素材。

只用两类强信号把帖子和仓库连起来，再用并查集成组：
  1. 主帖或摘要里的 github.com/owner/repo 链接（不看评论区）
  2. 标题里的词（连续 1~3 个词拼起来）归一化后，等于某个已知仓库的名字

评论区里的链接是弱信号，绝不参与合并：有人在评论里提一嘴竞品，不能让两个无关的帖子粘成一组。
（调用方只会把主帖里取到的链接放进 extra["gh_links"]；本模块也不读 top_comments。）

组里涉及的不同平台数 >= 2 才算共振。第二档（没有仓库的产品靠标题专有名词重合）不在这里做。
"""
from __future__ import annotations

import re

DEFAULTS = {
    "enabled": True,
    "title_match_min_len": 5,     # 仓库名归一化后至少这么长才允许做标题匹配（orca、t3 这类太短，容易误撞）
    "max_links_per_post": 3,      # 一篇帖子里提到的不同仓库超过这个数，当作合集/周刊，不参与合并（HelloGitHub、awesome 列表）
    "stop_names": [               # 太通用、几乎每个标题都会出现的名字：即使恰好是某个仓库名也不做标题匹配
        "agent", "agents", "agentic", "skill", "skills", "claude", "claudecode", "codex", "cursor", "gemini",
        "openai", "anthropic", "copilot", "workflow", "workflows", "assistant", "framework", "toolkit", "plugin",
        "plugins", "tools", "memory", "browser", "studio", "local", "cloud", "python", "proxy", "gateway", "server",
        "client", "harness", "antigravity", "opencode", "awesome", "demo", "starter", "template", "examples",
        "example", "research", "builder", "runtime", "platform", "context", "prompt", "prompts", "model", "models",
        "desktop", "app", "apps", "chat", "coding", "tool", "cli", "sdk", "api", "llm", "gpt", "dev", "kit", "core",
        "hub", "web", "mcp", "rag", "ide", "code", "bot", "bots", "kimi", "deepseek", "qwen", "claw",
    ],
    # 名字能完全拆成上面这些通用词（如 agent_skills、claude-desktop、coding-agent），也视为通用名，不做标题匹配
    "block_generic_compounds": True,
}

# 域名后第一段不是用户名的路径，不能当仓库
_NOT_OWNER = {
    "topics", "features", "sponsors", "marketplace", "settings", "orgs", "about", "pricing", "login", "trending",
    "collections", "explore", "apps", "enterprise", "readme", "search", "site", "notifications", "pulls", "issues",
    "new", "users", "security", "customer-stories", "solutions", "resources", "events", "user-attachments", "assets",
    "login", "join", "contact", "careers", "premium-support", "copilot", "mobile", "downloads", "gist",
}
# (?<![\w.-]) 挡掉 gist.github.com、xxx-github.com；允许可选的 www.
_LINK = re.compile(r"(?<![\w.-])(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9_.-]*)/([A-Za-z0-9_.-]+)", re.I)


def extract_repos(text: str) -> list[str]:
    """从文本里提取 owner/repo（小写、去重、保序）。"""
    out: list[str] = []
    for owner, repo in _LINK.findall(text or ""):
        repo = re.sub(r"\.git$", "", repo).rstrip(".-_")
        owner = owner.rstrip(".-_")
        if not owner or not repo or owner.lower() in _NOT_OWNER:
            continue
        key = f"{owner}/{repo}".lower()
        if key not in out:
            out.append(key)
    return out


def _generic(name: str, stop: set[str]) -> bool:
    """name 能不能完全拆成停用词。'agentskills' = agent + skills → True；'tarobird' → False。"""
    ok = [False] * (len(name) + 1)
    ok[0] = True
    for i in range(1, len(name) + 1):
        ok[i] = any(ok[j] and name[j:i] in stop for j in range(max(0, i - 12), i))
    return ok[len(name)]


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def title_candidates(title: str) -> list[str]:
    """标题里连续 1~3 个英文/数字词拼起来的归一化字符串：'T3 Code' → t3, code, t3code。中文会把词切开。"""
    toks = re.findall(r"[A-Za-z0-9]+", (title or "").lower())
    out = []
    for n in (1, 2, 3):
        for i in range(len(toks) - n + 1):
            c = "".join(toks[i:i + n])
            if c not in out:
                out.append(c)
    return out


class _UF:
    def __init__(self):
        self.p: dict = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def annotate(results: dict, cfg: dict | None = None) -> dict:
    """给每条素材写入 extra["resonance"]（只有共振的才有），返回统计。可重复调用：每次先清掉上次的结果。

    results: {来源: [Post]}。GitHub 来源的素材是仓库本身（post_id 就是 owner/repo）。
    """
    c = dict(DEFAULTS, **(cfg or {}))
    for posts in results.values():
        for p in posts:
            p.extra.pop("resonance", None)
    stats = {"groups": 0, "posts": 0, "roundups": 0, "ambiguous": 0, "link_edges": 0, "title_edges": 0}
    if not c["enabled"]:
        return stats

    stop = {norm_name(x) for x in c["stop_names"]}
    min_len = c["title_match_min_len"]
    uf = _UF()
    evidence: dict[tuple, list[str]] = {}       # 帖子 -> 连到仓库的依据
    repo_stars: dict[str, int] = {}
    all_posts = [p for ps in results.values() for p in ps]

    # 1) 仓库节点：GitHub 来源的素材；再加上别的帖子主帖链接里提到的仓库
    repos: set[str] = set()
    for p in results.get("github", []):
        r = p.post_id.lower()
        repos.add(r)
        repo_stars[r] = p.stars_or_collects
        uf.union(("p", p.platform, p.post_id), ("r", r))

    # 2) 强信号 A：主帖/摘要里的 GitHub 链接。GitHub 来源自己的摘要（README）不算，那是仓库自己在介绍别的东西
    linked: dict[tuple, list[str]] = {}
    for p in all_posts:
        if p.platform == "github":
            continue
        found = list(p.extra.get("gh_links") or [])          # 适配器从主帖完整正文/HTML 里取的
        for r in extract_repos(f"{p.title}\n{p.summary_orig or p.summary}"):  # 兜底：标题和摘要文本里直接写出来的
            if r not in found:
                found.append(r)
        if not found:
            continue
        if len(found) > c["max_links_per_post"]:
            stats["roundups"] += 1
            p.extra["resonance_skip"] = f"提到 {len(found)} 个仓库，视为合集，不参与共振"
            continue
        p.extra.pop("resonance_skip", None)
        linked[(p.platform, p.post_id)] = found
        for r in found:
            repos.add(r)
            uf.union(("p", p.platform, p.post_id), ("r", r))
            evidence.setdefault((p.platform, p.post_id), []).append(f"主帖链接 → {r}")
            stats["link_edges"] += 1

    # 3) 强信号 B：标题归一化后等于某个已知仓库的名字
    by_name: dict[str, set[str]] = {}
    for r in repos:
        n = norm_name(r.split("/", 1)[1])
        if len(n) >= min_len and n not in stop and not (c["block_generic_compounds"] and _generic(n, stop)):
            by_name.setdefault(n, set()).add(r)
    for p in all_posts:
        if p.platform == "github":
            continue
        for cand in title_candidates(p.title):
            hit = by_name.get(cand)
            if not hit:
                continue
            if len(hit) > 1:   # 不同作者的同名仓库，分不清是哪个，宁可不连
                stats["ambiguous"] += 1
                continue
            r = next(iter(hit))
            if (p.platform, p.post_id) in linked and r not in linked[(p.platform, p.post_id)]:
                continue       # 这帖已经明确链接到了别的仓库，标题里的同名词多半只是巧合
            uf.union(("p", p.platform, p.post_id), ("r", r))
            ev = f"标题含「{cand}」≈ {r}"
            if ev not in evidence.setdefault((p.platform, p.post_id), []):
                evidence[(p.platform, p.post_id)].append(ev)
            stats["title_edges"] += 1
            break

    # 4) 成组：同一个连通分量里的帖子；不同平台数 >= 2 才算共振
    comps: dict = {}
    for p in all_posts:
        k = ("p", p.platform, p.post_id)
        if k in uf.p:
            comps.setdefault(uf.find(k), []).append(p)
    gid = 0
    for root, members in comps.items():
        plats = sorted({p.platform for p in members})
        # 只有仓库本身、或只有一个平台的帖子，不算共振
        if len(plats) < 2:
            continue
        group_repos = sorted({n[1:][0] for n in uf.p if n[0] == "r" and uf.find(n) == root})
        topic = max(group_repos, key=lambda r: repo_stars.get(r, 0)) if group_repos else members[0].title
        gid += 1
        for p in members:
            p.extra["resonance"] = {
                "gid": gid, "n": len(plats), "platforms": plats, "topic": topic, "repos": group_repos,
                "members": len(members), "evidence": evidence.get((p.platform, p.post_id), []),
            }
        stats["posts"] += len(members)
    stats["groups"] = gid
    return stats


def label(p) -> str:
    r = p.extra.get("resonance")
    return f"跨{r['n']}站共振" if r else ""


def topics(results: dict) -> list[dict]:
    """按共振组汇总成话题列表：平台数多的在前，同样多按总评论数。供导出使用。"""
    groups: dict[int, dict] = {}
    for ps in results.values():
        for p in ps:
            r = p.extra.get("resonance")
            if not r:
                continue
            g = groups.setdefault(r["gid"], {"gid": r["gid"], "topic": r["topic"], "n": r["n"], "platforms": r["platforms"],
                                             "repos": r["repos"], "posts": []})
            g["posts"].append(p)
    out = list(groups.values())
    for g in out:
        g["comments"] = sum(p.comments_count for p in g["posts"] if p.platform != "github")
    out.sort(key=lambda g: (-g["n"], -g["comments"], g["topic"]))
    return out
