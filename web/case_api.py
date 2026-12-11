"""面试叙事案例库：把 knowledge/cases.yaml 暴露给网页版案例工坊。

## 与知识库的分工

知识库（topics）教判据：是什么/为什么/怎么查。
案例库（cases）教叙事：一起真实故障的时间线、判断依据、弯路、机制改进，
以及**模拟面试官追问链**——高级面试考的是「讲一个你处理过的故障」加上
层层追问，不是名词解释。

## 判分在服务端

case_detail 下发时**剥离 followups 的 answer/explain**（与 _public_step
剥离 correct 同一哲学）：前端只拿题目与选项，判分走 /api/case/answer。
练习进度存前端 localStorage，服务端无状态。

## 素材边界

公开复盘（source.kind=public）零脱敏直接结构化；内部案例必须先经
tools/anonymize_cases.py 脱敏并经用户过目才进 cases.yaml（N 开头）。
泄漏门禁 tools/scan_leaks.py 在部署前扫全仓与线上。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CASES_PATH = os.path.join(ROOT, "knowledge", "cases.yaml")

_CACHE: Optional[List[Dict[str, Any]]] = None
_META: Optional[Dict[str, Any]] = None
_FP: Optional[Tuple[Any, ...]] = None


def fingerprint() -> Tuple[Any, ...]:
    try:
        st = os.stat(CASES_PATH)
        return (st.st_mtime, st.st_size)
    except OSError:
        return (0, 0)


def load_cases() -> List[Dict[str, Any]]:
    """读全部案例。(mtime,size) 缓存：文件一改自动失效。"""
    global _CACHE, _META, _FP
    fp = fingerprint()
    if _CACHE is not None and _FP == fp:
        return _CACHE
    items: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {}
    try:
        with open(CASES_PATH, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception:
        data = None
    if isinstance(data, dict):
        items = data.get("cases") or []
        meta = data.get("meta") or {}
    elif isinstance(data, list):
        items = data
    _META = meta if isinstance(meta, dict) else {}
    _CACHE = [c for c in items if isinstance(c, dict)]
    _FP = fp
    return _CACHE


def group_order() -> List[str]:
    load_cases()
    return [str(g) for g in (_META or {}).get("group_order") or []]


def index_view() -> Dict[str, Any]:
    cases = load_cases()
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for c in cases:
        buckets.setdefault(str(c.get("group") or "未分组"), []).append(
            {"id": c.get("id"), "title": c.get("title"),
             "source_kind": ((c.get("source") or {}).get("kind")) or "public",
             "followups": len(c.get("followups") or [])})
    order = group_order()
    groups = [{"group": g, "count": len(buckets.get(g) or []),
               "cases": buckets.get(g) or []}
              for g in order if buckets.get(g)]
    for g, rows in buckets.items():
        if g not in order:
            groups.append({"group": g, "count": len(rows), "cases": rows})
    return {"total": len(cases), "groups": groups}


def _find(case_id: str) -> Optional[Dict[str, Any]]:
    for c in load_cases():
        if c.get("id") == case_id:
            return c
    return None


def case_detail(case_id: str) -> Optional[Dict[str, Any]]:
    """案例详情：followups 剥离 answer/explain 再下发。"""
    c = _find(case_id)
    if c is None:
        return None
    out = dict(c)
    out["followups"] = [
        {"q": f.get("q"), "options": f.get("options") or []}
        for f in (c.get("followups") or [])]
    return out


def answer(case_id: str, idx: int, choice: str) -> Optional[Dict[str, Any]]:
    """判分：字母比对（仿 exam.py cmd_quiz），返回判定+解析+下一问序号。"""
    c = _find(case_id)
    if c is None:
        return None
    fus = c.get("followups") or []
    if idx < 0 or idx >= len(fus):
        return None
    f = fus[idx]
    want = str(f.get("answer") or "").strip().upper()
    got = str(choice or "").strip().upper()
    return {"correct": got == want, "answer": want,
            "explain": f.get("explain") or "",
            "next_idx": idx + 1 if idx + 1 < len(fus) else None,
            "done": idx + 1 >= len(fus)}