"""主题档案：一个主题 = 一份关键词表 + 各来源的检索词覆盖。

放在 topics/<名字>.yaml，用 --topic <名字> 选取；不指定时沿用 config.yaml（默认主题 agent）。
主题文件里写什么就覆盖什么，没写的继承 config.yaml，所以公共部分（评论配额、翻译、共振、历史库结构）不用重复。

历史库按主题分开（history.<主题>.db）：不同主题的“上次见过”混在一起，会让热度飙升跨主题比较。
"""
from __future__ import annotations

from pathlib import Path

import yaml

DEFAULT = "agent"


def _merge(base, over):
    """深合并：字典逐键合并；黑名单类列表（exclude_*）父配置在前、主题追加；其余列表直接覆盖。

    exclude_* 不能覆盖，否则主题里少写一条就会把父配置的招聘/广告黑名单整段冲掉。
    """
    if not isinstance(base, dict):
        return over
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _merge(base[k], v)
        elif isinstance(v, list) and isinstance(base.get(k), list) and str(k).startswith("exclude_"):
            out[k] = list(base[k]) + [x for x in v if x not in base[k]]
        else:
            out[k] = v
    return out


def topics_dir(root: Path) -> Path:
    return root / "topics"


def list_topics(root: Path) -> dict[str, dict]:
    """{名字: {title, description, default_sources}}，按名字排序；默认主题单独标出来。"""
    out = {DEFAULT: {"title": "AI Agent（默认）", "description": "config.yaml 里的通用 Agent 主题",
                     "default_sources": []}}
    d = topics_dir(root)
    for f in sorted(d.glob("*.yaml")) if d.is_dir() else []:
        try:
            cfg = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            continue
        out[f.stem] = {"title": cfg.get("title") or f.stem, "description": cfg.get("description", ""),
                       "default_sources": list(cfg.get("default_sources") or [])}
    return out


def load(root: Path, topic: str | None, base_file: str = "config.yaml") -> tuple[dict, str]:
    """返回 (合并后的配置, 主题名)。主题不存在时抛 FileNotFoundError。"""
    cfg = yaml.safe_load((root / base_file).read_text(encoding="utf-8"))
    if not topic or topic == DEFAULT:
        cfg = _clean(cfg)
        cfg.setdefault("topic", {})
        cfg["topic"].update({"name": DEFAULT, "title": "AI Agent（默认）"})
        return cfg, DEFAULT
    f = topics_dir(root) / f"{topic}.yaml"
    if not f.exists():
        raise FileNotFoundError(f"没有这个主题：{topic}（可用：{', '.join(list_topics(root))}）")
    t = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    merged = _merge(cfg, {k: v for k, v in t.items() if k not in ("title", "description")})
    merged = _clean(merged)
    merged.setdefault("topic", {})
    merged["topic"].update({"name": topic, "title": t.get("title") or topic,
                            "description": t.get("description", "")})
    # 历史库按主题分开；主题文件里显式写了 history.path 就尊重它
    if not (t.get("history") or {}).get("path"):
        merged.setdefault("history", {})["path"] = f"history.{topic}.db"
    return merged, topic


def _clean(cfg: dict) -> dict:
    """去掉主题文件里的标题类字段，保证不会污染业务配置。"""
    for k in ("title", "description"):
        cfg.pop(k, None)
    return cfg


def label(cfg: dict) -> str:
    """文件名里用的主题名，默认主题返回空串（保持原来的文件命名）。"""
    t = cfg.get("topic") or {}
    name = t.get("name") or DEFAULT
    title = t.get("title") or name
    return "" if name == DEFAULT else f"{title} "
