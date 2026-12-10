"""知识库：把 knowledge/topics.yaml 的 38 个知识点暴露给网页版。

## 为什么要上网页

原来 38 个知识点只在终端版能看（`./k8s.sh learn`）。
但网页版的用户是**来学习的**，他们要能：
  - 按主题查（"我想搞懂 PDB"）；
  - 按关卡反查（"L13 涉及哪些知识点，我要不要先复习"）；
  - 读完整的四层说明（是什么 / 为什么这样设计 / 故障表现 / 排查判据）；
  - 看面试问法与答题要点。

## 数据的四层结构

每个知识点都是四层，这是课程设计的核心：
  what    是什么
  why     为什么这样设计（不这样设计会付出什么代价）
  failure_signs  常见故障表现
  diagnostics    排查路径与判据
再加上 interview（面试问法与答题要点）。

**"why" 这一层是最容易被省略、也最有价值的**：
只讲"是什么"的是文档，能讲清"不这样设计会怎样"的是老师。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOPICS_PATH = os.path.join(ROOT, "knowledge", "topics.yaml")

_CACHE: Optional[List[Dict[str, Any]]] = None
_META: Optional[Dict[str, Any]] = None


def load_topics() -> List[Dict[str, Any]]:
    """读出全部知识点。缓存一次，因为它是静态的。"""
    global _CACHE, _META
    if _CACHE is not None:
        return _CACHE
    items: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {}
    try:
        with open(TOPICS_PATH, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception:
        data = None
    if isinstance(data, dict):
        items = data.get("topics") or []
        meta = data.get("meta") or {}
    elif isinstance(data, list):
        items = data
    _META = meta if isinstance(meta, dict) else {}
    _CACHE = [t for t in items if isinstance(t, dict)]
    return _CACHE


def group_order() -> List[str]:
    """分类的展示顺序：技术栈学习 progression，单一数据源在 topics.yaml meta。"""
    load_topics()
    order = (_META or {}).get("group_order") or []
    return [str(g) for g in order]


def groups() -> List[Dict[str, Any]]:
    """按分类分组，返回 [{group, count, topics:[id...]}]，顺序按 meta.group_order。"""
    buckets: Dict[str, List[str]] = {}
    titles: Dict[str, str] = {}
    for t in load_topics():
        g = str(t.get("group", "其他"))
        buckets.setdefault(g, []).append(str(t.get("id", "")))
        titles[str(t.get("id", ""))] = str(t.get("title", ""))
    order = group_order()
    rank = {g: i for i, g in enumerate(order)}
    ordered = sorted(buckets.keys(), key=lambda g: (rank.get(g, len(order)), g))
    out = []
    for g in ordered:
        ids = buckets[g]
        out.append({
            "group": g,
            "count": len(ids),
            "topics": [{"id": i, "title": titles.get(i, "")} for i in ids],
        })
    return out


def index_view() -> Dict[str, Any]:
    """知识库首页：分类 + 概览。"""
    items = load_topics()
    return {
        "total": len(items),
        "groups": groups(),
        "level_map": level_map(),
    }


def level_map() -> Dict[str, List[Dict[str, str]]]:
    """关卡 -> 涉及哪些知识点。用来做"先复习再打"的前置提示。"""
    out: Dict[str, List[Dict[str, str]]] = {}
    for t in load_topics():
        for lid in t.get("levels", []) or []:
            out.setdefault(str(lid), []).append({
                "id": str(t.get("id", "")),
                "title": str(t.get("title", "")),
                "group": str(t.get("group", "")),
            })
    return out


def topic_detail(topic_id: str) -> Dict[str, Any]:
    """单个知识点的完整内容。"""
    for t in load_topics():
        if str(t.get("id")) == topic_id:
            return {
                "id": t.get("id"),
                "title": t.get("title"),
                "group": t.get("group"),
                "what": t.get("what", ""),
                "why": t.get("why", ""),
                "failure_signs": t.get("failure_signs", []) or [],
                "diagnostics": t.get("diagnostics", []) or [],
                "interview": t.get("interview", []) or [],
                "levels": t.get("levels", []) or [],
            }
    raise KeyError(topic_id)


def search(keyword: str) -> List[Dict[str, Any]]:
    """按关键词搜知识点（标题、正文、分类都搜）。"""
    kw = (keyword or "").strip().lower()
    if not kw:
        return []
    out = []
    for t in load_topics():
        hay = " ".join([
            str(t.get("title", "")), str(t.get("group", "")),
            str(t.get("what", "")), str(t.get("why", "")),
            " ".join(t.get("failure_signs", []) or []),
            " ".join(t.get("diagnostics", []) or []),
        ]).lower()
        if kw in hay:
            out.append({
                "id": t.get("id"),
                "title": t.get("title"),
                "group": t.get("group"),
                "levels": t.get("levels", []) or [],
            })
    return out
