"""本地历史库：记录每条素材首次出现的时间和每次运行时的热度快照，用来给素材打“动态”标签。

只用标准库 sqlite3。三张表：
- items          每条素材一行：首次/最近出现时间、出现次数
- snapshots      每次运行一行热度快照（浏览、点赞、评论、Star），主键含 run_id，重复写入不会产生重复行
- comments_cache 最近一次成功抓到的代表评论，老面孔直接复用，不再发请求
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from .models import TZ

def dynamic_label(p) -> str:
    """「动态」列文字：飙升带上真实增量，如 📈 热度飙升 (+260★)；新上榜、老面孔只显示标签（老面孔的增量放悬停/详情里）。"""
    base = DYNAMIC_LABEL.get(p.dynamic, "-")
    return f"{base} ({p.dynamic_short})" if p.dynamic == "surge" and getattr(p, "dynamic_short", "") else base


DYNAMIC_LABEL = {"new": "🆕 新上榜", "surge": "📈 热度飙升", "old": "老面孔", "": "-"}
DYNAMIC_RANK = {"surge": 0, "new": 0, "": 0, "old": 1}  # 评论配额优先级：数字越小越优先；无对比时不降权

DEFAULTS = {
    "path": "history.db",
    "min_gap_hours": 12,        # 对比基线必须是至少这么久之前的快照，同一天重复跑不会把刚看过的全标成老面孔
    "comments_cache_days": 14,  # 历史评论缓存的有效期
    "surge": {
        "github": {"min_delta": 100, "min_growth": 0.10, "daily_delta": 800},
        "linux_do": {"replies": 10, "likes": 10},
        "v2ex": {"replies": 6},
        "juejin": {"likes_collects": 15, "replies": 5},
        "csdn": {"likes_collects": 15, "replies": 5},
    },
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    platform TEXT NOT NULL, post_id TEXT NOT NULL, title TEXT,
    first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, times_seen INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (platform, post_id));
CREATE TABLE IF NOT EXISTS snapshots (
    platform TEXT NOT NULL, post_id TEXT NOT NULL, run_id TEXT NOT NULL, at INTEGER NOT NULL,
    views INTEGER, likes INTEGER, comments INTEGER, stars INTEGER,
    exact INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (platform, post_id, run_id));
CREATE INDEX IF NOT EXISTS idx_snapshots_lookup ON snapshots (platform, post_id, at);
CREATE TABLE IF NOT EXISTS comments_cache (
    platform TEXT NOT NULL, post_id TEXT NOT NULL, at INTEGER NOT NULL, comments TEXT NOT NULL, summary TEXT,
    PRIMARY KEY (platform, post_id));
CREATE TABLE IF NOT EXISTS translations (
    h TEXT PRIMARY KEY, src TEXT NOT NULL, zh TEXT NOT NULL, at INTEGER NOT NULL);
"""


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def key_id(platform: str, post_id: str) -> str:
    """GitHub 仓库名大小写不敏感，统一小写，避免 Foo/Bar 与 foo/bar 被当成两条。"""
    return post_id.lower() if platform == "github" else post_id


class History:
    def __init__(self, path: Path, cfg: dict | None = None, record: bool = True):
        self.cfg = _merge(DEFAULTS, cfg or {})
        self.record_enabled = record
        self.conn = sqlite3.connect(str(path))
        self.conn.executescript(SCHEMA)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(snapshots)")]
        if "links" not in [r[1] for r in self.conn.execute("PRAGMA table_info(comments_cache)")]:
            self.conn.execute("ALTER TABLE comments_cache ADD COLUMN links TEXT")   # 主帖里的 GitHub 链接（共振的强信号）
        if "exact" not in cols:
            # 迁移：早期 V2EX 的回复数来自 sov2ex 的索引快照（常常偏低甚至为 0），不能当对比基线，统一标成不精确
            self.conn.execute("ALTER TABLE snapshots ADD COLUMN exact INTEGER NOT NULL DEFAULT 1")
            self.conn.execute("UPDATE snapshots SET exact=0 WHERE platform='v2ex'")
        self.conn.commit()

    def close(self):
        self.conn.commit()
        self.conn.close()

    # ---------- 标签 ----------
    def _baseline_at(self, platform: str, cutoff: int, run_id: str):
        """该来源最近一次可用作对比的快照时间（秒级时间戳）；没有则返回 None。只认精确快照。"""
        return self.conn.execute(
            "SELECT MAX(at) FROM snapshots WHERE platform=? AND at<=? AND run_id!=? AND exact=1",
            (platform, cutoff, run_id)).fetchone()[0]

    def _baseline(self, platform: str, post_id: str, cutoff: int, run_id: str):
        return self.conn.execute(
            "SELECT views, likes, comments, stars, at FROM snapshots "
            "WHERE platform=? AND post_id=? AND at<=? AND run_id!=? AND exact=1 ORDER BY at DESC LIMIT 1",
            (platform, key_id(platform, post_id), cutoff, run_id)).fetchone()

    def _judge(self, p, base, now_ts: int) -> tuple[bool, str, str]:
        """对比基线，返回 (是否飙升, 详细变化, 简短变化如 +260★)。阈值全部来自配置。"""
        prev_views, prev_likes, prev_comments, prev_stars, prev_at = (x or 0 for x in base)
        th = self.cfg["surge"].get(p.platform, {})
        # 数值不会真的变少（偶发的下降来自删帖或口径波动），一律按没增长处理，避免出现“-15 回复”
        d_comments = max(p.comments_count - prev_comments, 0)
        d_likes = max(p.likes - prev_likes, 0)
        parts, short = [], []
        if p.platform == "github":
            d = max(p.stars_or_collects - prev_stars, 0)
            days = max((now_ts - prev_at) / 86400, 0.5)
            growth = d / max(prev_stars, 1)
            surge = (d >= th["min_delta"] and growth >= th["min_growth"]) or d / days >= th["daily_delta"]
            # 顺带得到真实的涨星数，比“总星数除以仓库年龄”准确
            p.extra["stars_gain"] = {"gain": d, "days": round(days, 1), "per_day": round(d / days, 1)}
            if d:
                parts.append(f"{d:+d} 星（{growth:+.0%}）")
            return surge, "；".join(parts), (f"{d:+d}★" if d else "")
        if p.platform == "linux_do":
            surge = d_comments >= th["replies"] or d_likes >= th["likes"]
        elif p.platform == "v2ex":
            surge = d_comments >= th["replies"]
        else:  # juejin、csdn
            d_lc = max((p.likes + p.stars_or_collects) - (prev_likes + prev_stars), 0)
            surge = d_lc >= th["likes_collects"] or d_comments >= th["replies"]
            if d_lc:
                parts.append(f"{d_lc:+d} 赞藏")
                short.append(f"{d_lc:+d}赞藏")
        if d_comments:
            parts.insert(0, f"{d_comments:+d} 回复")
            short.insert(0, f"{d_comments:+d}评")
        if d_likes and p.platform == "linux_do":
            parts.append(f"{d_likes:+d} 赞")
            short.append(f"{d_likes:+d}赞")
        return surge, "；".join(parts), " ".join(short)

    def annotate(self, results: dict, run_id: str, now_ts: int | None = None) -> dict:
        """给每条素材写入 dynamic / dynamic_detail，返回各来源的统计。必须在 record() 之前调用。"""
        now_ts = now_ts or int(time.time())
        cutoff = now_ts - int(self.cfg["min_gap_hours"] * 3600)
        report = {}
        for platform, posts in results.items():
            bat = self._baseline_at(platform, cutoff, run_id)
            rep = {"new": 0, "surge": 0, "old": 0, "baseline": bat is not None, "baseline_at": bat}
            report[platform] = rep
            for p in posts:
                if bat is None:
                    p.dynamic, p.dynamic_detail = "", "无对比基线"
                    continue
                base = self._baseline(platform, p.post_id, cutoff, run_id)
                if base is not None and p.platform == "v2ex" and not p.extra.get("replies_exact"):
                    # 这次的回复数没能用官方接口校准，拿它和精确的历史值比会得到假的增量
                    p.dynamic, p.dynamic_detail = "old", "回复数未校准，未比较"
                elif base is None:
                    seen = self.conn.execute(
                        "SELECT first_seen FROM items WHERE platform=? AND post_id=? AND first_seen<?",
                        (platform, key_id(platform, p.post_id), now_ts)).fetchone()
                    if seen:
                        # 见过，但只出现在 12 小时以内（同一天重复跑留下的）：没有可比的基线，既不算新上榜也算不出变化
                        p.dynamic, p.dynamic_detail = "old", "已见过，暂无可比基线"
                    else:
                        p.dynamic, p.dynamic_detail = "new", "首次出现"
                else:
                    surge, detail, short = self._judge(p, base, now_ts)
                    p.dynamic, p.dynamic_detail, p.dynamic_short = ("surge" if surge else "old"), detail, short
                rep[p.dynamic] += 1
        return report

    # ---------- 写入 ----------
    def record(self, results: dict, run_id: str, now_ts: int | None = None) -> int:
        if not self.record_enabled:
            return 0
        now_ts = now_ts or int(time.time())
        n = 0
        with self.conn:
            for posts in results.values():
                for p in posts:
                    exact = 0 if p.platform == "v2ex" and not p.extra.get("replies_exact") else 1
                    n += self._write_snapshot(p.platform, p.post_id, p.title, run_id, now_ts,
                                              p.views, p.likes, p.comments_count, p.stars_or_collects, exact)
        return n

    def _write_snapshot(self, platform, post_id, title, run_id, at, views, likes, comments, stars, exact=1) -> int:
        pid = key_id(platform, post_id)
        exists = self.conn.execute("SELECT 1 FROM snapshots WHERE platform=? AND post_id=? AND run_id=?",
                                   (platform, pid, run_id)).fetchone()
        self.conn.execute(
            "INSERT OR REPLACE INTO snapshots (platform, post_id, run_id, at, views, likes, comments, stars, exact) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (platform, pid, run_id, at, views, likes, comments, stars, exact))
        if exists:
            return 1
        self.conn.execute(
            "INSERT INTO items (platform, post_id, title, first_seen, last_seen, times_seen) VALUES (?,?,?,?,?,1) "
            "ON CONFLICT(platform, post_id) DO UPDATE SET last_seen=MAX(last_seen, excluded.last_seen), "
            "times_seen=times_seen+1, title=excluded.title",
            (platform, pid, title, at, at))
        return 1

    # ---------- 评论缓存 ----------
    def save_comments(self, platform: str, post_id: str, comments: list, summary: str | None, at_ts: int | None = None,
                      links: list | None = None):
        """comments 为空列表也要存：表示“已经抓过，确认没有符合条件的评论”，下次老面孔不再重复请求。"""
        if not self.record_enabled:
            return
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO comments_cache (platform, post_id, at, comments, summary, links) VALUES (?,?,?,?,?,?)",
                              (platform, key_id(platform, post_id), at_ts or int(time.time()),
                               json.dumps(comments or [], ensure_ascii=False), summary,
                               json.dumps(links or [], ensure_ascii=False)))

    def get_cached_comments(self, platform: str, post_id: str, now_ts: int | None = None):
        """返回 (评论列表, 摘要, 缓存时间戳, 主帖 GitHub 链接列表)；没有或已过期返回 None。"""
        now_ts = now_ts or int(time.time())
        row = self.conn.execute("SELECT at, comments, summary, links FROM comments_cache WHERE platform=? AND post_id=?",
                                (platform, key_id(platform, post_id))).fetchone()
        if not row or now_ts - row[0] > self.cfg["comments_cache_days"] * 86400:
            return None
        return json.loads(row[1]), row[2], row[0], json.loads(row[3] or "[]")

    # ---------- 翻译缓存（内容寻址，和历史对比无关，所以试运行也会写，避免重复请求） ----------
    @staticmethod
    def _th(text: str) -> str:
        import hashlib
        return hashlib.sha1(text.encode("utf-8")).hexdigest()

    def get_translation(self, text: str):
        row = self.conn.execute("SELECT zh FROM translations WHERE h=?", (self._th(text),)).fetchone()
        return row[0] if row else None

    def save_translation(self, text: str, zh: str):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO translations VALUES (?,?,?,?)",
                              (self._th(text), text, zh, int(time.time())))

    # ---------- 用已有输出打底 ----------
    def seed(self, dirs: list[Path]) -> dict:
        """把以前跑出来的 output/<运行ID>/ 导入历史。时间取目录名里的运行时间。"""
        runs = items = cached = 0
        skipped = []
        with self.conn:
            for d in sorted(dirs):
                pj = d / "posts.json"
                try:
                    at = int(datetime.strptime(d.name, "%Y%m%d_%H%M%S").replace(tzinfo=TZ).timestamp())
                    posts = json.loads(pj.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    skipped.append(d.name)
                    continue
                runs += 1
                for x in posts:
                    m = x.get("metrics", {})
                    items += self._write_snapshot(x["platform"], x["post_id"], x["title"], d.name, at,
                                                  m.get("views", 0), m.get("likes", 0),
                                                  m.get("comments_count", 0), m.get("stars_or_collects", 0),
                                                  0 if x["platform"] == "v2ex" and not x.get("extra", {}).get("replies_exact") else 1)
                    if x.get("top_comments"):
                        # 只在比现有缓存更新时才覆盖，避免旧运行把新缓存冲掉
                        self.conn.execute(
                            "INSERT INTO comments_cache (platform, post_id, at, comments, summary) VALUES (?,?,?,?,NULL) ON CONFLICT(platform, post_id) "
                            "DO UPDATE SET at=excluded.at, comments=excluded.comments, summary=NULL "
                            "WHERE excluded.at > comments_cache.at",
                            (x["platform"], key_id(x["platform"], x["post_id"]), at,
                             json.dumps([dict(c, content=c.get("content_orig", c["content"])) for c in x["top_comments"]],
                                        ensure_ascii=False)))   # 缓存里始终放原文，翻译在导出前重新套用
                        cached += 1
        return {"runs": runs, "snapshots": items, "comments_cached": cached, "skipped": skipped}

    def stats(self) -> dict:
        q = lambda sql: self.conn.execute(sql).fetchone()[0]
        return {"items": q("SELECT COUNT(*) FROM items"), "snapshots": q("SELECT COUNT(*) FROM snapshots"),
                "runs": q("SELECT COUNT(DISTINCT run_id) FROM snapshots"),
                "comments_cached": q("SELECT COUNT(*) FROM comments_cache"),
                "translations": q("SELECT COUNT(*) FROM translations")}
