"""问题日志：把列表抓取、评论抓取、翻译等环节的失败和警告集中记下来，导出到 Excel 的「问题日志」页。

每条记录带 key（如 "linux_do:3271698"），同一个目标重试成功后可以按 key 删掉旧记录，所以 --resume 之后日志不会残留已经解决的问题。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from .models import TZ

FILE = "issues.json"
LEVELS = ("失败", "跳过", "警告")


class KindError(Exception):
    """带“错误分类”的异常，classify() 会直接采用它的 kind。"""

    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


def status_of(text: str) -> str:
    """从错误文字里取 HTTP 状态码，如 'HTTP 403 ...' → '403'。取不到返回空。"""
    m = re.search(r"HTTP\s*(\d{3})", text or "")
    return m.group(1) if m else ""


def classify(e: Exception) -> str:
    """没有明确分类的异常，按特征归类，让问题日志里的“错误分类”列可读。"""
    kind = getattr(e, "kind", None)
    if kind:
        return kind
    msg = str(e)
    code = status_of(msg)
    if code:
        return f"HTTP {code}"
    if "No module named" in msg:
        return "缺少依赖"
    if "请求失败" in msg or "timed out" in msg.lower() or "timeout" in msg.lower() or "Connect" in msg:
        return "网络/超时"
    return "其它异常"


class IssueLog:
    def __init__(self, items: list | None = None):
        self.items: list[dict] = items or []

    @classmethod
    def load(cls, out_dir: Path) -> "IssueLog":
        f = out_dir / FILE
        try:
            return cls(json.loads(f.read_text(encoding="utf-8"))) if f.exists() else cls()
        except (ValueError, OSError):
            return cls()

    def save(self, out_dir: Path):
        f = out_dir / FILE
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, f)

    def drop(self, key: str, stage: str | None = None):
        self.items = [i for i in self.items if not (i.get("key") == key and (stage is None or i["stage"] == stage))]

    def add(self, source: str, stage: str, level: str, kind: str, *, title: str = "", url: str = "",
            status: str = "", detail: str = "", key: str = ""):
        self.items.append({
            "at": datetime.now(TZ).isoformat(timespec="seconds"), "source": source, "stage": stage,
            "level": level, "title": title, "url": url, "kind": kind, "status": status,
            "detail": (detail or "")[:500], "key": key,
        })

    def collapse(self, stage: str):
        """把同一来源、同一目标、同一阶段、同一错误分类的多条记录合并成一条；条数记在 count 字段，导出时写进详情。

        可以反复调用：已合并的记录自带 count，再并入新记录时累加。
        """
        seen: dict[tuple, dict] = {}
        out = []
        for i in self.items:
            if i["stage"] != stage:
                out.append(i)
                continue
            k = (i["source"], i["title"], i["kind"], i["level"])
            if k in seen:
                seen[k]["count"] = seen[k].get("count", 1) + i.get("count", 1)
                continue
            seen[k] = i
            out.append(i)
        self.items = out

    @staticmethod
    def detail_text(i: dict) -> str:
        n = i.get("count", 1)
        return f"×{n} 处（摘要/评论）| {i['detail']}" if n > 1 else i["detail"]

    def __len__(self):
        return len(self.items)
