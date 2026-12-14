#!/usr/bin/env python3
"""共享核心：关卡加载/校验、expect 匹配器、评分、进度持久化。

本模块不直接运行，被 game.py 与 selftest.py 复用。

设计原则
--------
1. 关卡 YAML 是唯一的真相源。评分项、提示层级、检查命令、故障类型都从 YAML 读取，
   引擎里不硬编码任何关卡内容。
2. 进度文件用"临时文件 + rename"原子写入，任何时刻 progress.json 都不会是半截内容。
3. 一切异常都转成中文友好提示，绝不把 Python traceback 抛给玩家。
"""

from __future__ import annotations

import json
import os
import threading
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# 路径常量
# --------------------------------------------------------------------------

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(TOOLS_DIR)
LEVELS_DIR = os.path.join(ROOT_DIR, "levels")
LAB_DIR = os.path.join(ROOT_DIR, "lab")
STATE_DIR = os.path.join(LAB_DIR, "state")
PROGRESS_DIR = os.path.join(ROOT_DIR, "progress")
PROGRESS_FILE = os.path.join(PROGRESS_DIR, "progress.json")

# --------------------------------------------------------------------------
# YAML 读取：优先 pyyaml，缺失时退化为内置的最小子集解析器
# --------------------------------------------------------------------------

try:  # pragma: no cover - 环境相关
    import yaml  # type: ignore

    _HAVE_PYYAML = True
    _YAML_IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - 环境相关
    yaml = None  # type: ignore
    _HAVE_PYYAML = False
    _YAML_IMPORT_ERROR = str(exc)


# PyYAML 默认走纯 Python 的 SafeLoader，慢一个数量级。
#
# 线上机器实测（Python 3.8 + PyYAML 6.0.3，解析 levels/L19.yaml）：
#   yaml.safe_load(text)                       57.7 ms
#   yaml.load(text, Loader=yaml.CSafeLoader)     3.3 ms   ← 快 17 倍
#
# CSafeLoader 走 libyaml（C 扩展），需要 PyYAML 编译时带了 libyaml；
# 缺失时 PyYAML 不会导出这个符号，所以必须用 getattr 判断，
# 不能直接写 yaml.CSafeLoader（会 AttributeError）。
_SAFE_LOADER = None  # type: ignore
if _HAVE_PYYAML:
    _SAFE_LOADER = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader


class EngineError(Exception):
    """引擎层的可预期错误。调用方应捕获它并打印中文提示。"""


def yaml_backend_name() -> str:
    """返回当前使用的 YAML 后端名称，供 doctor 展示。

    三种取值：pyyaml-c（libyaml C 扩展，最快）/ pyyaml（纯 Python）/ builtin-minimal。
    """
    if not _HAVE_PYYAML:
        return "builtin-minimal"
    if _SAFE_LOADER is not getattr(yaml, "SafeLoader", None):
        return "pyyaml-c"
    return "pyyaml"


# YAML 解析结果缓存。
#
# 为什么不缓存：最初没缓存，网页版首页要列出全部关卡，
# 而 load_level 每找一关就要把所有关卡 YAML 都解析一遍找 id，
# parse_level 又要把关卡 YAML 和它引用的每个 manifest 清单再解析一遍。
# 19 关 × 20 个文件 = 380 次 yaml.safe_load，每次 25ms —— 首页要 16 秒。
#
# 缓存按 (路径, mtime, size) 做键：文件改了会自动失效，
# 不会读到过期内容。关卡文件在运行期是静态的，所以命中率极高。
_YAML_CACHE: Dict[Tuple[str, float, int], Any] = {}
_YAML_CACHE_LOCK = threading.Lock()


def load_yaml_file(path: str, use_cache: bool = True) -> Any:
    """读取 YAML 文件，返回 Python 对象。

    pyyaml 可用时使用 pyyaml；否则使用内置的最小 YAML 子集解析器。

    解析结果按 (路径, 修改时间, 字节数) 缓存。
    文件一改就自动失效，不需要手动清缓存。
    """
    if not os.path.isfile(path):
        raise EngineError("文件不存在：%s" % path)
    if not use_cache:
        return _parse_yaml_text(path, _read_text(path))
    try:
        st = os.stat(path)
    except OSError:
        return _parse_yaml_text(path, _read_text(path))
    key = (os.path.abspath(path), st.st_mtime, st.st_size)
    with _YAML_CACHE_LOCK:
        hit = _YAML_CACHE.get(key)
    if hit is not None:
        return hit
    value = _parse_yaml_text(path, _read_text(path))
    with _YAML_CACHE_LOCK:
        _YAML_CACHE[key] = value
    return value


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _parse_yaml_text(path: str, text: str) -> Any:
    if _HAVE_PYYAML:
        try:
            return yaml.load(text, Loader=_SAFE_LOADER)
        except Exception as exc:
            raise EngineError("YAML 解析失败（%s）：%s" % (path, exc))
    return parse_minimal_yaml(text)


def load_yaml_file_all(path: str, use_cache: bool = True) -> List[Any]:
    """读取一个可能含多份文档的 YAML 文件，返回文档列表。

    与 load_yaml_file 一样按 (路径, mtime, size) 缓存。
    关卡的 lab.manifests 引用的清单常是多文档 YAML，
    之前每次都重新 safe_load_all，是 /api/session 的一项固定开销。
    """
    if not os.path.isfile(path):
        raise EngineError("文件不存在：%s" % path)
    if not use_cache:
        return _parse_yaml_all_text(path, _read_text(path))
    try:
        st = os.stat(path)
    except OSError:
        return _parse_yaml_all_text(path, _read_text(path))
    key = (os.path.abspath(path) + "#all", st.st_mtime, st.st_size)
    with _YAML_CACHE_LOCK:
        hit = _YAML_CACHE.get(key)
    if hit is not None:
        return hit
    value = _parse_yaml_all_text(path, _read_text(path))
    with _YAML_CACHE_LOCK:
        _YAML_CACHE[key] = value
    return value


def _parse_yaml_all_text(path: str, text: str) -> List[Any]:
    if _HAVE_PYYAML:
        try:
            return list(yaml.load_all(text, Loader=_SAFE_LOADER))
        except Exception as exc:
            raise EngineError("YAML 解析失败（%s）：%s" % (path, exc))
    # 内置最小解析器不支持多文档，退化成单文档解析。
    return [parse_minimal_yaml(text)]


def clear_yaml_cache() -> None:
    """清空 YAML 与关卡缓存。改完关卡文件后如果想立刻生效可以调它。"""
    global _LEVEL_ID_INDEX
    with _YAML_CACHE_LOCK:
        _YAML_CACHE.clear()
        _LEVEL_CACHE.clear()
    _LEVEL_ID_INDEX = None


# --------------------------------------------------------------------------
# 最小 YAML 子集解析器（仅在 pyyaml 缺失时启用）
# --------------------------------------------------------------------------

def _strip_comment(line: str) -> str:
    """去掉行尾注释，但不动引号内的 # 。"""
    out = []
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out).rstrip()


def _scalar(text: str) -> Any:
    """把标量文本转成 Python 值。"""
    t = text.strip()
    if t == "":
        return None
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        return t[1:-1]
    low = t.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    if re.fullmatch(r"-?\d*\.\d+", t):
        return float(t)
    if t.startswith("[") and t.endswith("]"):
        inner = t[1:-1].strip()
        if not inner:
            return []
        return [_scalar(p) for p in inner.split(",")]
    if t.startswith("{") and t.endswith("}"):
        inner = t[1:-1].strip()
        out: Dict[str, Any] = {}
        if not inner:
            return out
        for part in inner.split(","):
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            out[_scalar(k)] = _scalar(v)
        return out
    return t


def parse_minimal_yaml(text: str) -> Any:
    """解析 YAML 的一个受限子集。

    支持：嵌套映射、列表（- 标量 / - 键: 值）、行内 [list] 与 {map}、引号字符串、
    布尔与数字、# 注释。不支持锚点、多文档、块标量（| 与 >）。
    """
    lines: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        no_comment = _strip_comment(raw)
        if not no_comment.strip():
            continue
        if no_comment.strip() == "---":
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        lines.append((indent, no_comment.strip()))

    pos = 0

    def parse_block(indent: int) -> Any:
        nonlocal pos
        if pos >= len(lines):
            return None
        cur_indent, cur = lines[pos]
        if cur.startswith("- "):
            return parse_list(indent)
        return parse_map(indent)

    def parse_list(indent: int) -> List[Any]:
        nonlocal pos
        items: List[Any] = []
        while pos < len(lines):
            cur_indent, cur = lines[pos]
            if cur_indent < indent or not cur.startswith("- "):
                break
            if cur_indent > indent:
                break
            body = cur[2:].strip()
            pos += 1
            if ":" in body and not body.startswith("{"):
                # 列表项本身是一个映射：- key: value
                sub_lines = [(indent + 2, body)]
                while pos < len(lines):
                    nxt_indent, nxt = lines[pos]
                    if nxt_indent <= indent:
                        break
                    sub_lines.append((nxt_indent, nxt))
                    pos += 1
                saved = lines[:]
                del lines[:]
                lines.extend(sub_lines)
                sub_pos = 0
                lines_backup = None
                items.append(_parse_map_from_lines(sub_lines, indent + 2))
                # 恢复外部游标（sub_lines 已全部消费）
                del lines[:]
                lines.extend(saved)
                _ = (sub_pos, lines_backup)
            else:
                items.append(_scalar(body))
        return items

    def parse_map(indent: int) -> Dict[str, Any]:
        nonlocal pos
        out: Dict[str, Any] = {}
        while pos < len(lines):
            cur_indent, cur = lines[pos]
            if cur_indent < indent:
                break
            if cur_indent > indent:
                raise EngineError("最小 YAML 解析器在缩进 %d 处遇到意外缩进：%s" % (cur_indent, cur))
            if cur.startswith("- "):
                break
            if ":" not in cur:
                raise EngineError("最小 YAML 解析器无法解析行：%s" % cur)
            key, _, rest = cur.partition(":")
            key = _scalar(key.strip())
            rest = rest.strip()
            pos += 1
            if rest == "":
                # 值在下一层（嵌套 map 或 list）
                if pos < len(lines) and lines[pos][0] > indent:
                    child_indent = lines[pos][0]
                    if lines[pos][1].startswith("- "):
                        out[key] = parse_list(child_indent)
                    else:
                        out[key] = parse_map(child_indent)
                else:
                    out[key] = None
            else:
                out[key] = _scalar(rest)
        return out

    def _parse_map_from_lines(sub_lines: List[Tuple[int, str]], indent: int) -> Dict[str, Any]:
        """解析列表项内部的映射（独立实现，避免与外层游标互相干扰）。"""
        out: Dict[str, Any] = {}
        i = 0
        while i < len(sub_lines):
            cur_indent, cur = sub_lines[i]
            if ":" not in cur:
                i += 1
                continue
            key, _, rest = cur.partition(":")
            key = _scalar(key.strip())
            rest = rest.strip()
            i += 1
            if rest == "":
                if i < len(sub_lines) and sub_lines[i][0] > cur_indent:
                    child_indent = sub_lines[i][0]
                    if sub_lines[i][1].startswith("- "):
                        child: List[Any] = []
                        while i < len(sub_lines) and sub_lines[i][0] == child_indent and sub_lines[i][1].startswith("- "):
                            child.append(_scalar(sub_lines[i][1][2:].strip()))
                            i += 1
                        out[key] = child
                    else:
                        nested: Dict[str, Any] = {}
                        while i < len(sub_lines) and sub_lines[i][0] >= child_indent:
                            nkey, _, nrest = sub_lines[i][1].partition(":")
                            nkey = _scalar(nkey.strip())
                            nrest = nrest.strip()
                            i += 1
                            if nrest == "":
                                if i < len(sub_lines) and sub_lines[i][0] > child_indent:
                                    gchild_indent = sub_lines[i][0]
                                    gchild: List[Any] = []
                                    if sub_lines[i][1].startswith("- "):
                                        while i < len(sub_lines) and sub_lines[i][0] == gchild_indent and sub_lines[i][1].startswith("- "):
                                            gchild.append(_scalar(sub_lines[i][1][2:].strip()))
                                            i += 1
                                    else:
                                        gmap: Dict[str, Any] = {}
                                        while i < len(sub_lines) and sub_lines[i][0] >= gchild_indent:
                                            gk, _, gv = sub_lines[i][1].partition(":")
                                            gk = _scalar(gk.strip())
                                            gv = gv.strip()
                                            i += 1
                                            gmap[gk] = _scalar(gv) if gv != "" else None
                                        gchild = gmap
                                    nested[nkey] = gchild
                                else:
                                    nested[nkey] = None
                            else:
                                nested[nkey] = _scalar(nrest)
                        out[key] = nested
                else:
                    out[key] = None
            else:
                out[key] = _scalar(rest)
        return out

    result = parse_block(lines[0][0] if lines else 0)
    return result if result is not None else {}


# --------------------------------------------------------------------------
# 期望匹配器
# --------------------------------------------------------------------------

MATCHER_OPS = (
    "contains",
    "not_contains",
    "equals",
    "not_equals",
    "exists",
    "not_exists",
    "count_gte",
    "count_lte",
    "count_equals",
    "regex",
)


@dataclass
class MatchOutcome:
    """一次 expect 的判定结果。"""

    passed: bool
    op: str
    expected: str
    reason: str = ""

    def describe(self) -> str:
        if self.passed:
            return "通过（%s %s）" % (self.op, self.expected)
        return "未通过（%s %s）：%s" % (self.op, self.expected, self.reason)


def parse_expectation(raw: str) -> Tuple[str, str]:
    """把 "contains:foo" 拆成 (op, value)。无前缀时默认 equals。

    裸关键字 "exists" / "not_exists" 也被识别为操作符，
    这样 YAML 里写 ``expect: exists`` 不必写成 ``expect: "exists:"``。
    """
    text = str(raw)
    if ":" in text:
        head, _, tail = text.partition(":")
        head = head.strip().lower()
        if head in MATCHER_OPS:
            return head, tail
    bare = text.strip().lower()
    if bare in ("exists", "not_exists"):
        return bare, ""
    return "equals", text


def match_expectation(raw: str, observed: str) -> MatchOutcome:
    """对单条 expect 做判定。

    observed 是命令输出文本（可能为空）。判定语义：

    - contains        输出包含子串
    - not_contains    输出不包含子串
    - equals          去除首尾空白后完全相等
    - not_equals      去除首尾空白后不相等
    - exists         输出非空（去掉空白后有内容）
    - not_exists      输出为空
    - count_gte:N     输出行数 >= N
    - count_lte:N     输出行数 <= N
    - count_equals:N  输出行数 == N
    - regex:PATTERN   输出整串匹配正则（多行用 DOTALL）
    """
    op, expected = parse_expectation(raw)
    observed = observed if observed is not None else ""

    if op == "contains":
        ok = expected in observed
        return MatchOutcome(ok, op, expected, "输出中未找到该内容")
    if op == "not_contains":
        ok = expected not in observed
        return MatchOutcome(ok, op, expected, "输出中出现了不该出现的内容")
    if op == "equals":
        ok = observed.strip() == expected.strip()
        return MatchOutcome(ok, op, expected, "实际输出为：%s" % _clip(observed))
    if op == "not_equals":
        ok = observed.strip() != expected.strip()
        return MatchOutcome(ok, op, expected, "实际输出与期望完全相同")
    if op == "exists":
        ok = observed.strip() != ""
        return MatchOutcome(ok, op, expected, "输出为空")
    if op == "not_exists":
        ok = observed.strip() == ""
        return MatchOutcome(ok, op, expected, "输出非空：%s" % _clip(observed))
    if op in ("count_gte", "count_lte", "count_equals"):
        want = _to_int(expected)
        if want is None:
            return MatchOutcome(False, op, expected, "计数阈值不是合法整数")
        lines = _count_lines(observed)
        n = len(lines)
        if op == "count_gte":
            ok = n >= want
            detail = "实际 %d 行，少于要求的 %d 行" % (n, want)
        elif op == "count_lte":
            ok = n <= want
            detail = "实际 %d 行，多于允许的 %d 行" % (n, want)
        else:
            ok = n == want
            detail = "实际 %d 行，期望恰好 %d 行" % (n, want)
        return MatchOutcome(ok, op, expected, detail)
    if op == "regex":
        try:
            pattern = re.compile(expected, re.DOTALL)
        except re.error as exc:
            return MatchOutcome(False, op, expected, "正则表达式非法：%s" % exc)
        ok = bool(pattern.search(observed))
        return MatchOutcome(ok, op, expected, "输出未匹配该正则")
    return MatchOutcome(False, op, expected, "未知的匹配方式")


def _count_lines(text: str) -> List[str]:
    """统计"有效行"：去掉空行与纯连字符分隔行。

    注意 kubectl 表头**计入**行数——count_gte 阈值按含表头校准
    （如 L01 两 Pod + 表头 = 3 行、L02 三 Pod + 表头 = 4 行）。
    不要照旧注释"去掉表头"改行为，会打破这些阈值。
    """
    lines = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        stripped = line.strip()
        if set(stripped) <= set("-"):
            continue
        lines.append(line)
    return lines


def _to_int(text: str) -> Optional[int]:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _clip(text: str, limit: int = 240) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + " ..."


# --------------------------------------------------------------------------
# 关卡模型
# --------------------------------------------------------------------------

@dataclass
class Check:
    """一条评分检查。"""

    id: str
    name: str
    command: str
    expect: List[str] = field(default_factory=list)
    weight: int = 0
    description: str = ""
    category: str = ""
    optional: bool = False
    # 决策时刻推理链（可选，作者化内容；缺省走 levels_api 兜底）
    why: str = ""
    read: str = ""
    knowledge: List[str] = field(default_factory=list)


@dataclass
class ScoreItem:
    """评分项定义。key/weight/label 全部来自关卡 YAML。"""

    key: str
    label: str
    weight: int
    description: str = ""
    required: bool = True


@dataclass
class Level:
    """一个关卡的完整定义。"""

    id: str
    title: str
    difficulty: str
    briefing: str
    theory: str
    fault: Dict[str, Any]
    manifests: List[str]
    checks: List[Check]
    score_items: List[ScoreItem]
    hints: Dict[int, str]
    solution: str
    lesson: str
    red_herrings: List[str]
    time_limit: Optional[int]
    path: str
    raw: Dict[str, Any]

    def score_total(self) -> int:
        return sum(item.weight for item in self.score_items)

    def check_by_id(self, check_id: str) -> Optional[Check]:
        for c in self.checks:
            if c.id == check_id:
                return c
        return None


REQUIRED_LEVEL_KEYS = ("id", "title", "briefing", "fault", "checks", "scoring")
OPTIONAL_LEVEL_KEYS = (
    "difficulty",
    "theory",
    "manifests",
    "hints",
    "solution",
    "lesson",
    "red_herrings",
    "time_limit",
    "tags",
)


# --------------------------------------------------------------------------
# 关卡形状规范化
# --------------------------------------------------------------------------
#
# 关卡 YAML 有两套等价的写法，引擎把它们都接受，规范化成同一个内部结构：
#
#   形状 A（引擎原生）
#     fault: {type: crash_loop_backoff, ...}
#     scoring: {diagnosis_correct: {label: ..., weight: 40}, ...}
#     checks: [{id, command, expect: [contains:xxx], category: fix}, ...]
#     briefing: "一段话"
#     solution: "一段话"
#
#   形状 B（课程同事的简写，语义等价）
#     lab:
#       namespace: ecommerce-prod
#       manifests: [{path: ..., purpose: ...}, ...]
#       injected_faults: [{id: missing_database_url_env, ...}]
#     incident: {symptoms: [...], red_herrings: [{what, why_wrong}], ...}
#     briefing: {theory: ..., mental_model: ..., tools_intro: [...], success_criteria: [...]}
#     solution: {fix_command: ..., explanation: ...}
#     score:
#       max_points: 100
#       breakdown: ["diagnosis_correct: 40", "fix_applied: 30"]
#     checks: [{id, description, command, expect: "contains:Running"}]
#
# 规范化只做一次，落在 Level.raw["_normalized"] 里，方便排查。


# 关卡 fault id -> 引擎 fault.type 的推导表（按 id 的小写子串匹配，顺序即优先级）
FAULT_ID_TYPE_RULES: List[Tuple[str, str]] = [
    ("missing_database_url_env", "crash_loop_backoff"),
    ("missing_env", "crash_loop_backoff"),
    ("env", "crash_loop_backoff"),
    ("crash_loop", "crash_loop_backoff"),
    ("crashloop", "crash_loop_backoff"),
    ("startup_fail", "crash_loop_backoff"),
    ("err_image_pull", "image_pull_backoff"),
    ("image_pull", "image_pull_backoff"),
    ("imagepull", "image_pull_backoff"),
    ("pull_fail", "image_pull_backoff"),
    ("oom", "oom_killed"),
    ("memory_limit", "oom_killed"),
    ("readiness", "readiness_probe_failure"),
    ("liveness", "liveness_probe_failure"),
    ("probe_fail", "readiness_probe_failure"),
    ("pending_insufficient_cpu", "pending_insufficient_cpu"),
    ("insufficient_cpu", "pending_insufficient_cpu"),
    ("pending_insufficient_memory", "pending_insufficient_memory"),
    ("insufficient_memory", "pending_insufficient_memory"),
    ("pending_unschedulable", "pending_unschedulable"),
    ("unschedulable", "pending_unschedulable"),
    ("taint", "pending_unschedulable"),
    ("pvc", "pending_pvc_pending"),
    ("volume_bind", "pending_pvc_pending"),
    ("no_endpoints", "service_no_endpoints"),
    ("service_no_endpoints", "service_no_endpoints"),
    ("dns", "dns_failure"),
    ("node_not_ready", "node_not_ready"),
    ("node", "node_not_ready"),
    ("quota", "quota_exceeded"),
    ("wrong_port", "wrong_port"),
    ("port_mismatch", "wrong_port"),
    ("configmap", "configmap_missing"),
    ("secret", "secret_missing"),
]


def derive_fault_type(fault_id: str, extra: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """根据 injected_fault 的 id 推导引擎的 fault.type。

    按小写子串匹配 FAULT_ID_TYPE_RULES，顺序即优先级（更具体的规则在前）。
    推导不出来时返回 None，由调用方给出明确的中文错误。
    """
    low = str(fault_id or "").lower()
    if not low:
        return None
    for token, ftype in FAULT_ID_TYPE_RULES:
        if token in low:
            return ftype
    # 退化尝试：extra 里若已带 type 字段则直接采用
    if extra and extra.get("type"):
        return str(extra["type"])
    return None


def _normalize_knowledge(value: Any) -> List[str]:
    """knowledge 允许单个 id 字符串或列表；字符串误写不能拆成字符。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        return [str(k) for k in value if k]
    return []


def _normalize_expect(value: Any) -> List[str]:
    """expect 允许单个字符串或列表，统一成列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _normalize_manifests(value: Any) -> List[str]:
    """manifests 允许字符串列表或 {path, purpose} 列表，统一成路径列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    out: List[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            path = item.get("path") or item.get("file") or item.get("name")
            if path:
                out.append(str(path))
    return out


def _normalize_score_breakdown(value: Any) -> Dict[str, Dict[str, Any]]:
    """score.breakdown 列表（"key: 数字"）转成 {key: {weight, label}}。"""
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(value, dict):
        for key, spec in value.items():
            if isinstance(spec, dict):
                out[str(key)] = dict(spec)
            else:
                out[str(key)] = {"weight": int(spec or 0), "label": str(key)}
        return out
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                key = str(item.get("key", "")).strip()
                if key:
                    out[key] = {
                        "weight": int(item.get("weight", 0) or 0),
                        "label": str(item.get("label", key)),
                    }
                continue
            text = str(item)
            if ":" in text:
                key, _, rest = text.partition(":")
                key = key.strip()
                try:
                    weight = int(rest.strip())
                except ValueError:
                    weight = 0
                if key:
                    out[key] = {"weight": weight, "label": key}
    return out


def _normalize_hints(value: Any) -> Dict[int, str]:
    """hints 允许列表或映射，统一成 {tier: text}。"""
    out: Dict[int, str] = {}
    if isinstance(value, list):
        for idx, item in enumerate(value):
            if isinstance(item, dict):
                tier = int(item.get("tier", idx + 1))
                text = str(item.get("text", "") or "")
            else:
                tier = idx + 1
                text = str(item)
            if text:
                out[tier] = text
    elif isinstance(value, dict):
        for tier, item in value.items():
            if isinstance(item, dict):
                text = str(item.get("text", "") or "")
            else:
                text = str(item)
            if text:
                out[int(tier)] = text
    return out


def _flatten_text(value: Any) -> str:
    """把嵌套结构拍平成可读文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = [_flatten_text(v) for v in value]
        return "\n".join(p for p in parts if p)
    if isinstance(value, dict):
        parts = []
        for k, v in value.items():
            text = _flatten_text(v)
            if text:
                parts.append("%s: %s" % (k, text))
        return "\n".join(parts)
    return str(value)


def normalize_level_doc(data: Dict[str, Any]) -> Dict[str, Any]:
    """把任意一种关卡形状规范化成引擎内部形状。

    返回新的顶层字典（浅拷贝 + 覆写关键字段），不修改入参。
    规范化后仍然缺必填字段时，由 parse_level 给出中文错误。
    """
    if not isinstance(data, dict):
        raise EngineError("关卡文件顶层必须是映射")

    norm = dict(data)
    lab = data.get("lab") if isinstance(data.get("lab"), dict) else {}
    incident = data.get("incident") if isinstance(data.get("incident"), dict) else {}

    # ---- fault --------------------------------------------------------
    fault: Dict[str, Any] = {}
    raw_fault = data.get("fault")
    if isinstance(raw_fault, dict):
        fault = dict(raw_fault)
    elif raw_fault is not None:
        raise EngineError("fault 必须是映射")

    if not fault.get("type"):
        injected = lab.get("injected_faults")
        first = None
        if isinstance(injected, list) and injected:
            first = injected[0]
        elif isinstance(injected, dict) and injected:
            first = list(injected.values())[0]
        if isinstance(first, dict):
            fault_id = str(first.get("id", "") or "")
            derived = derive_fault_type(fault_id, first)
            if not derived:
                raise EngineError(
                    "无法从 lab.injected_faults[0].id=%r 推导故障类型。"
                    "请改用顶层 fault: {type: ...} 显式声明，"
                    "或换一个引擎能识别的故障 id。可用故障类型见 tools/README.md。"
                    % fault_id
                )
            fault["type"] = derived
            # 保留注入点与预期症状，引擎忽略未知字段
            for key in ("applied_where", "expected_symptom", "description"):
                if first.get(key):
                    fault.setdefault(key, first[key])
            # 从描述里提取目标对象
            _enrich_fault_targets(fault, first)
        elif raw_fault is not None:
            # 顶层有 fault 字段但没写 type：这是明确的填写错误
            raise EngineError(
                "关卡的 fault.type 不能为空。可用故障类型见 tools/README.md，"
                "或改用 lab.injected_faults 中带可识别 id 的写法。"
            )
        else:
            raise EngineError(
                "关卡缺少故障声明：需要顶层 fault: {type: ...}，"
                "或 lab.injected_faults 中带可识别的 id"
            )

    # 命名空间：lab.namespace 优先
    ns = lab.get("namespace") or data.get("namespace")
    if ns:
        fault.setdefault("namespace", str(ns))

    # ---- manifests ----------------------------------------------------
    manifests = _normalize_manifests(data.get("manifests"))
    if not manifests:
        manifests = _normalize_manifests(lab.get("manifests"))
    norm["manifests"] = manifests

    # ---- checks -------------------------------------------------------
    raw_checks = data.get("checks")
    if isinstance(raw_checks, list):
        checks = []
        for item in raw_checks:
            if not isinstance(item, dict):
                continue
            checks.append(
                {
                    "id": item.get("id", ""),
                    "name": item.get("name") or item.get("description") or item.get("id", ""),
                    "description": item.get("description", ""),
                    "command": item.get("command", ""),
                    "expect": _normalize_expect(item.get("expect")),
                    "weight": item.get("weight", 0),
                    "category": item.get("category", ""),
                    "optional": item.get("optional", False),
                    "why": str(item.get("why", "") or ""),
                    "read": str(item.get("read", "") or ""),
                    "knowledge": _normalize_knowledge(item.get("knowledge")),
                }
            )
        norm["checks"] = checks

    # ---- scoring ------------------------------------------------------
    scoring = data.get("scoring")
    if not isinstance(scoring, dict) or not scoring:
        score_block = data.get("score") if isinstance(data.get("score"), dict) else {}
        scoring = _normalize_score_breakdown(score_block.get("breakdown"))
        if not scoring:
            scoring = _normalize_score_breakdown(score_block)
    norm["scoring"] = scoring

    # ---- briefing / theory --------------------------------------------
    briefing_raw = data.get("briefing")
    theory = str(data.get("theory", "") or "")
    if isinstance(briefing_raw, dict):
        briefing = str(briefing_raw.get("summary") or briefing_raw.get("text") or "")
        theory = theory or str(briefing_raw.get("theory", "") or "")
        mental = str(briefing_raw.get("mental_model", "") or "")
        if mental:
            theory = (theory + "\n\n" if theory else "") + "【心智模型】" + mental
        tools_intro = briefing_raw.get("tools_intro")
        if tools_intro:
            theory = (theory + "\n\n" if theory else "") + "【推荐命令】\n" + _flatten_text(tools_intro)
        criteria = briefing_raw.get("success_criteria")
        if criteria:
            briefing = (briefing + "\n\n" if briefing else "") + "【通关标准】\n" + _flatten_text(criteria)
        # 事故描述也是简报的一部分
        inc_title = str(incident.get("title", "") or "")
        if inc_title and not briefing:
            briefing = inc_title
        impact = str(incident.get("impact", "") or "")
        if impact:
            briefing = (briefing + "\n\n" if briefing else "") + "【业务影响】" + impact
        timeline = incident.get("timeline")
        if timeline:
            briefing = (briefing + "\n\n" if briefing else "") + "【时间线】\n" + _flatten_text(timeline)
    else:
        briefing = str(briefing_raw or "")
    if not briefing:
        briefing = str(incident.get("title", "") or "")
    norm["briefing"] = briefing
    norm["theory"] = theory

    # ---- solution -----------------------------------------------------
    solution_raw = data.get("solution")
    fix_command = ""
    if isinstance(solution_raw, dict):
        fix_command = str(solution_raw.get("fix_command", "") or "")
        solution = str(solution_raw.get("explanation", "") or "")
    else:
        solution = str(solution_raw or "")
    if fix_command:
        solution = (solution + "\n\n" if solution else "") + "参考修复命令：\n" + fix_command
    norm["solution"] = solution
    norm["fix_command"] = fix_command

    # ---- hints --------------------------------------------------------
    hints = _normalize_hints(data.get("hints"))
    if not hints:
        hints = _normalize_hints(incident.get("hints"))
    norm["hints"] = hints

    # ---- red herrings / lesson ----------------------------------------
    red_herrings: List[str] = []
    for raw_rh in (data.get("red_herrings"), incident.get("red_herrings")):
        if isinstance(raw_rh, list):
            for item in raw_rh:
                if isinstance(item, str):
                    red_herrings.append(item)
                elif isinstance(item, dict):
                    what = str(item.get("what", "") or "")
                    why = str(item.get("why_wrong", "") or "")
                    red_herrings.append("%s\n  为什么错：%s" % (what, why) if why else what)
        if red_herrings:
            break
    norm["red_herrings"] = red_herrings

    lesson = str(data.get("lesson", "") or "")
    if not lesson:
        lesson = str(incident.get("lesson", "") or "")
    if not lesson and data.get("concept"):
        lesson = str(data.get("concept"))
    norm["lesson"] = lesson

    # ---- 时限 ----------------------------------------------------------
    time_limit = data.get("time_limit")
    if time_limit is None and isinstance(data.get("incident"), dict):
        sla = data["incident"].get("sla_deadline_minutes")
        if sla:
            try:
                time_limit = int(sla) * 60
            except (TypeError, ValueError):
                time_limit = None
    norm["time_limit"] = time_limit

    # ---- 故障目标对象 --------------------------------------------------
    _enrich_fault_targets(fault, incident)

    norm["fault"] = fault
    norm["_normalized"] = True
    return norm


def _enrich_fault_targets(fault: Dict[str, Any], source: Dict[str, Any]) -> None:
    """从注入描述里尽力提取故障作用的目标对象名。

    只填默认值，不覆盖关卡显式声明的值。提取不到就留空，由模拟器用默认规则。
    """
    if not isinstance(source, dict):
        return
    text = " ".join(
        str(source.get(k, "") or "")
        for k in ("applied_where", "description", "expected_symptom")
    ).lower()

    def guess(field: str, patterns: Sequence[str]) -> None:
        """按 patterns 里的正则找出一个资源名，填进 fault[field]。"""
        if fault.get(field):
            return
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                fault[field] = m.group(1)
                return

    # deployment/checkout-service、deployment "checkout-service"、Deployment checkout-service
    guess("target_deployment", (
        r"deployment/([a-z0-9][a-z0-9-]*)",
        r"deployment\s+\"?([a-z0-9][a-z0-9-]*)\"?",
    ))
    guess("target_container", (
        r"container\s+\"?([a-z0-9][a-z0-9-]*)\"?",
    ))
    guess("target_pod", (
        r"pod/([a-z0-9][a-z0-9-]*)",
    ))
    guess("target_service", (
        r"service/([a-z0-9][a-z0-9-]*)",
        r"service\s+\"?([a-z0-9][a-z0-9-]*)\"?",
    ))
    # containers[0] 这种匹配出来的是下标，不是容器名，丢掉
    if fault.get("target_container", "").isdigit():
        fault.pop("target_container", None)
    if fault.get("target_deployment", "").isdigit():
        fault.pop("target_deployment", None)


def _as_str_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    raise EngineError("期望字符串列表，实际得到：%r" % (value,))


def is_sim_level(level: Any) -> bool:
    """这一关是不是非 k8s 技术栈的关卡。

    非 k8s 的关卡（stack: linux / mysql / redis / kafka / jvm / net）
    没有 Kubernetes 集群，模拟世界在 tools/sim 里。
    判定依据是关卡 YAML 顶层��� stack 字段，不填就是 k8s 关卡。
    """
    raw = getattr(level, "raw", {}) or {}
    return str(raw.get("stack") or "k8s").strip().lower() != "k8s"


def _is_sim_fault_type(fault_type: str) -> bool:
    """这个故障类型是不是非 k8s 技术栈自己注册的。

    非 k8s 的故障类型（linux_io_wait、mysql_lock_wait……）由
    tools/sim/faults.py 的注册表管理，不在 engine 的静态列表里。
    这里按需导入 sim 包查询——查不到就当不是，
    这样 engine 仍然不硬依赖 sim。
    """
    if not fault_type:
        return False
    try:
        import sim
    except Exception:
        return False
    try:
        return fault_type in sim.known_fault_types()
    except Exception:  # pragma: no cover - sim 包有问题时不该挡住 k8s 关卡
        return False


def _known_fault_types() -> Tuple[str, ...]:
    """返回模拟器支持的故障类型集合。

    定义放在 engine 里是为了让 engine 不必 import fakek8s（fakek8s 依赖 engine，
    反向 import 会成环）。fakek8s.FAULT_TYPES 由此派生。
    """
    return (
        "none",
        "image_pull_backoff",
        "crash_loop_backoff",
        "oom_killed",
        "readiness_probe_failure",
        "liveness_probe_failure",
        "pending_unschedulable",
        "pending_insufficient_cpu",
        "pending_insufficient_memory",
        "pending_pvc_pending",
        "service_no_endpoints",
        "configmap_missing",
        "secret_missing",
        "wrong_port",
        "node_not_ready",
        "quota_exceeded",
        "dns_failure",
        # 协调类：leader election 脑裂。
        # 这一类的特殊之处是**集群层指标全部健康**——
        # Pod Running、READY 1/1、无异常事件、Endpoints 正常。
        # 唯一异常的信号在 Lease 对象与业务层（重复处理），
        # 所以它训练的是"集群全绿但业务异常"这条排查路径。
        "leader_election_split_brain",
        # 跨对象、跨层的故障：容器层面往往全绿，
        # 问题在网络策略、Ingress 路由、PDB、亲和性、HPA 等更上一层。
        "network_policy_denied",
        "ingress_no_backend",
        "pdb_blocks_eviction",
        "affinity_unsatisfiable",
        "hpa_thrashing",
        "graceful_termination_failed",
        "node_disk_full",
        "tls_certificate_expired",
    )


def parse_level(path: str) -> Level:
    """加载并校验一个关卡 YAML，返回 Level 对象。

    结果按路径缓存。关卡文件在运行期是静态的，
    重复加载（网页版每次请求关卡详情都会加载）不该重复解析。
    """
    try:
        st = os.stat(path)
        key = (os.path.abspath(path), st.st_mtime, st.st_size)
    except OSError:
        key = None
    if key is not None:
        with _YAML_CACHE_LOCK:
            hit = _LEVEL_CACHE.get(key[0])
        if hit is not None:
            return hit
    level = _parse_level_uncached(path)
    if key is not None:
        with _YAML_CACHE_LOCK:
            _LEVEL_CACHE[key[0]] = level
    return level


def _parse_level_uncached(path: str) -> Level:
    """真正地解析关卡（不查缓存）。"""
    """加载并校验一个关卡 YAML，返回 Level 对象。

    先做一次形状规范化（见 normalize_level_doc），因此引擎原生形状与课程
    简写形状都能加载。错误信息全部中文。

    校验顺序：先查最基础的字段缺失（id / title / checks / scoring），
    再做规范化。这样"缺少必填字段"不会被"缺少故障声明"这类后续错误盖住，
    玩家看到的提示永远是最贴近问题本身的那一条。
    """
    raw = load_yaml_file(path)
    if not isinstance(raw, dict):
        raise EngineError("关卡文件顶层必须是映射：%s" % path)

    # ---- 第一步：基础字段检查（规范化之前）--------------------------
    # scoring 要单独判断：它可以藏在 score.breakdown 里，那是课程同事的简写形状，
    # 由规范化阶段负责转换，不能在这里就判为缺失。
    base_missing = [k for k in ("id", "title", "checks")
                    if k not in raw or raw.get(k) is None]
    has_scoring = isinstance(raw.get("scoring"), dict) and bool(raw.get("scoring"))
    has_breakdown = isinstance(raw.get("score"), dict)
    if not has_scoring and not has_breakdown:
        base_missing.append("scoring")
    if base_missing:
        raise EngineError("关卡 %s 缺少必填字段：%s" % (os.path.basename(path), "、".join(base_missing)))
    if not isinstance(raw.get("checks"), list) or not raw.get("checks"):
        raise EngineError("关卡 %s 的 checks 必须是非空列表" % os.path.basename(path))

    # ---- 第二步：形状规范化 -------------------------------------------
    data = normalize_level_doc(raw)

    missing = [k for k in REQUIRED_LEVEL_KEYS if k not in data or data.get(k) is None]
    if missing:
        raise EngineError("关卡 %s 缺少必填字段：%s" % (os.path.basename(path), "、".join(missing)))
    if not str(data.get("briefing", "")).strip():
        raise EngineError("关卡 %s 的 briefing 不能为空" % os.path.basename(path))

    level_id = str(data["id"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", level_id):
        raise EngineError("关卡 id 非法（只允许字母数字下划线连字符）：%r" % level_id)

    fault = data["fault"]
    if not isinstance(fault, dict):
        raise EngineError("关卡 %s 的 fault 必须是映射" % level_id)
    fault_type = str(fault.get("type", "")).strip()
    if not fault_type:
        raise EngineError("关卡 %s 的 fault.type 不能为空" % level_id)
    # 故障类型必须是模拟器认识的类型，否则关卡加载了也跑不出正确现象
    known_types = _known_fault_types()
    if fault_type not in known_types and not _is_sim_fault_type(fault_type):
        raise EngineError(
            "关卡 %s 的 fault.type=%r 不是已知故障类型。可用类型：%s"
            % (level_id, fault_type, "、".join(sorted(known_types)))
        )

    # 检查项
    raw_checks = data["checks"]
    if not isinstance(raw_checks, list) or not raw_checks:
        raise EngineError("关卡 %s 的 checks 必须是非空列表" % level_id)
    checks: List[Check] = []
    seen_ids = set()
    for idx, item in enumerate(raw_checks):
        if not isinstance(item, dict):
            raise EngineError("关卡 %s 第 %d 个检查不是映射" % (level_id, idx + 1))
        cid = str(item.get("id", "")).strip()
        if not cid:
            raise EngineError("关卡 %s 第 %d 个检查缺少 id" % (level_id, idx + 1))
        if cid in seen_ids:
            raise EngineError("关卡 %s 的检查 id 重复：%s" % (level_id, cid))
        seen_ids.add(cid)
        command = str(item.get("command", "")).strip()
        if not command:
            raise EngineError("关卡 %s 的检查 %s 缺少 command" % (level_id, cid))
        expects = _as_str_list(item.get("expect"))
        if not expects:
            raise EngineError("关卡 %s 的检查 %s 缺少 expect" % (level_id, cid))
        checks.append(
            Check(
                id=cid,
                name=str(item.get("name", cid)),
                command=command,
                expect=expects,
                weight=int(item.get("weight", 0) or 0),
                description=str(item.get("description", "") or ""),
                category=str(item.get("category", "") or ""),
                optional=bool(item.get("optional", False)),
                why=str(item.get("why", "") or ""),
                read=str(item.get("read", "") or ""),
                knowledge=_normalize_knowledge(item.get("knowledge")),
            )
        )

    # 评分项：从 scoring 映射读取，键名不硬编码在引擎里
    raw_scoring = data["scoring"]
    if not isinstance(raw_scoring, dict):
        raise EngineError("关卡 %s 的 scoring 必须是映射" % level_id)
    score_items: List[ScoreItem] = []
    for key, spec in raw_scoring.items():
        if isinstance(spec, dict):
            label = str(spec.get("label", key))
            weight = int(spec.get("weight", 0) or 0)
            desc = str(spec.get("description", "") or "")
            required = bool(spec.get("required", True))
        else:
            label = str(key)
            weight = int(spec or 0)
            desc = ""
            required = True
        score_items.append(
            ScoreItem(key=str(key), label=label, weight=weight, description=desc, required=required)
        )
    if not score_items:
        raise EngineError("关卡 %s 的 scoring 为空" % level_id)
    if all(item.weight <= 0 for item in score_items):
        raise EngineError("关卡 %s 的 scoring 所有权重都为 0" % level_id)

    # 提示（已在规范化阶段统一成 {tier: text}）
    hints: Dict[int, str] = {}
    raw_hints = data.get("hints") or []
    if isinstance(raw_hints, dict):
        for tier, text in raw_hints.items():
            hints[int(tier)] = str(text)
    elif not isinstance(raw_hints, list):
        raise EngineError("关卡 %s 的 hints 格式非法" % level_id)

    manifests = _as_str_list(data.get("manifests"))
    red_herrings = _as_str_list(data.get("red_herrings"))

    time_limit = data.get("time_limit")
    if time_limit is not None:
        try:
            time_limit = int(time_limit)
        except (TypeError, ValueError):
            raise EngineError("关卡 %s 的 time_limit 必须是整数" % level_id)

    return Level(
        id=level_id,
        title=str(data["title"]),
        difficulty=str(data.get("difficulty", "未标注")),
        briefing=str(data.get("briefing", "") or ""),
        theory=str(data.get("theory", "") or ""),
        fault=fault,
        manifests=manifests,
        checks=checks,
        score_items=score_items,
        hints=hints,
        solution=str(data.get("solution", "") or ""),
        lesson=str(data.get("lesson", "") or ""),
        red_herrings=red_herrings,
        time_limit=time_limit,
        path=path,
        raw=data,
    )


def list_level_files() -> List[str]:
    """返回 levels/ 下所有 .yaml 关卡文件，按文件名排序。"""
    if not os.path.isdir(LEVELS_DIR):
        return []
    names = [n for n in os.listdir(LEVELS_DIR) if n.endswith((".yaml", ".yml"))]
    return [os.path.join(LEVELS_DIR, n) for n in sorted(names)]


# 已解析的关卡缓存：路径 -> Level
_LEVEL_CACHE: Dict[str, Level] = {}
_LEVEL_ID_INDEX: Optional[Dict[str, List[str]]] = None


def _level_id_index() -> Dict[str, List[str]]:
    """关卡 id -> 文件路径列表。

    原�� load_level 每次都要把所有关卡 YAML 解析一遍才能找到目标 id，
    找一关就是 19 次解析。这里把 id 索引缓存下来，
    找关卡变成一次字典查找。
    """
    global _LEVEL_ID_INDEX
    if _LEVEL_ID_INDEX is not None:
        return _LEVEL_ID_INDEX
    index: Dict[str, List[str]] = {}
    for path in list_level_files():
        try:
            data = load_yaml_file(path)
        except EngineError:
            continue
        if isinstance(data, dict):
            lid = str(data.get("id", "")).strip()
            if lid:
                index.setdefault(lid, []).append(path)
    _LEVEL_ID_INDEX = index
    return index


def load_level(level_id: str) -> Level:
    """按 id 加载关卡；支持只给 id 前缀的唯一匹配。

    解析结果按文件缓存，所以重复加载同一关不会重复读盘解析。
    """
    candidates = list_level_files()
    if not candidates:
        raise EngineError("levels/ 目录下没有任何关卡文件")
    index = _level_id_index()
    exact = list(index.get(level_id, []))
    if len(exact) == 1:
        return parse_level(exact[0])
    if len(exact) > 1:
        raise EngineError("关卡 id 重复：%s" % level_id)
    # 前缀匹配
    pref = [p for p in candidates if os.path.basename(p).startswith(level_id)]
    if len(pref) == 1:
        return parse_level(pref[0])
    if len(pref) > 1:
        raise EngineError("关卡 id 前缀 %s 匹配到多个文件，请写完整 id" % level_id)
    raise EngineError("找不到关卡：%s" % level_id)


# --------------------------------------------------------------------------
# 命令执行
# --------------------------------------------------------------------------

@dataclass
class CommandResult:
    """一次命令执行的结果。"""

    command: str
    stdout: str
    stderr: str
    returncode: int
    duration: float
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def combined(self) -> str:
        """合并 stdout 与 stderr，供匹配器使用。"""
        if self.stdout and self.stderr:
            return self.stdout + ("\n" if not self.stdout.endswith("\n") else "") + self.stderr
        return self.stdout or self.stderr


def run_command(command: str, timeout: float = 30.0, cwd: Optional[str] = None,
               env: Optional[Dict[str, str]] = None) -> CommandResult:
    """安全地执行一条 shell 命令（仅允许管道与重定向，不允许命令替换与后台执行）。"""
    start = time.time()
    if not _is_safe_command(command):
        return CommandResult(
            command=command,
            stdout="",
            stderr="命令被安全策略拒绝：不允许命令替换、后台执行或重定向到文件。",
            returncode=126,
            duration=time.time() - start,
        )
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            env=full_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            text=True,
        )
        return CommandResult(
            command=command,
            stdout=proc.stdout,
            stderr=proc.stderr,
            returncode=proc.returncode,
            duration=time.time() - start,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return CommandResult(
            command=command,
            stdout=out,
            stderr=err or ("命令超时（超过 %.0f 秒）" % timeout),
            returncode=124,
            duration=time.time() - start,
            timed_out=True,
        )
    except Exception as exc:  # pragma: no cover - 兜底
        return CommandResult(
            command=command,
            stdout="",
            stderr="命令执行失败：%s" % exc,
            returncode=1,
            duration=time.time() - start,
        )


# 允许管道与重定向会引入任意命令执行的风险，游戏场景里也不需要，
# 因此这里采取白名单式的保守策略：只允许单条简单命令。
_FORBIDDEN_TOKENS = ("$(", "`", "&&", "||", ";", ">", "<", "|", "\n")


def _is_safe_command(command: str) -> bool:
    """检查命令是否包含危险的 shell 语法。"""
    for token in _FORBIDDEN_TOKENS:
        if token in command:
            return False
    return True


# --------------------------------------------------------------------------
# 评分
# --------------------------------------------------------------------------

@dataclass
class CheckOutcome:
    """一条检查的判定结果。"""

    check: Check
    result: CommandResult
    matches: List[MatchOutcome]

    @property
    def passed(self) -> bool:
        if self.check.optional:
            return True
        return all(m.passed for m in self.matches) and self.result.ok

    def failures(self) -> List[MatchOutcome]:
        return [m for m in self.matches if not m.passed]


@dataclass
class ScoreResult:
    """一次评分汇总。"""

    score: int
    max_score: int
    items: Dict[str, Dict[str, Any]]
    check_outcomes: List[CheckOutcome]
    detail: str = ""

    def item_rows(self) -> List[Tuple[str, str, str]]:
        """返回 (标签, 得分, 说明) 三元组列表，供展示。"""
        rows = []
        for key, info in self.items.items():
            rows.append((info.get("label", key), "%s/%s" % (info.get("earned", 0), info.get("possible", 0)),
                         info.get("note", "")))
        return rows


def execute_checks(level: Level, timeout: float = 30.0,
                   runner=None, history_lookup=None) -> List[CheckOutcome]:
    """执行关卡的所有检查命令，返回逐条判定结果。

    runner         执行检查命令的函数（默认使用 run_command）。
    history_lookup 可选，签名为 fn(command) -> List[str]，返回历史上执行同一条
                   命令时得到过的输出列表。

    关于诊断类检查
    --------------
    诊断类检查要针对"故障还没修好时"的观察结果，例如 CrashLoopBackOff 的
    exit code 是 1、env 里查不到 DATABASE_URL。玩家修好之后这些证据就消失了，
    在最终状态上判定诊断检查等于要求玩家在修复后再去"证明自己之前诊断对了"，
    这既不合理也无法操作。

    因此诊断类检查（category=diagnosis，或 id 以 diag 开头）在满足以下任一
    条件时判为通过：
      1. 当前状态下匹配成功；
      2. 历史上执行同一条命令时，输出曾匹配成功。

    修复类检查（category=fix）只看当前状态，这是修复是否生效的直接证据。
    """
    exec_fn = runner or (lambda cmd: run_command(cmd, timeout=timeout))
    outcomes: List[CheckOutcome] = []
    for check in level.checks:
        result = exec_fn(check.command)
        observed = result.combined()
        matches = [match_expectation(exp, observed) for exp in check.expect]

        is_diagnosis = (check.category == "diagnosis") or check.id.startswith("diag")
        if is_diagnosis and history_lookup is not None and not all(m.passed for m in matches):
            # 回看历史：玩家在修复之前是否用同样的命令观察到过正确现象
            for past in history_lookup(check.command):
                past_matches = [match_expectation(exp, past) for exp in check.expect]
                if all(m.passed for m in past_matches):
                    matches = past_matches
                    # 回看命中时，判定依据是那次历史观察而不是当前这次执行。
                    # 当前执行可能 NotFound（对象已被玩家删除，如 K02 删
                    # Deployment），不能拿它的返回码否定玩家曾经做对的观察。
                    result = CommandResult(command=check.command, stdout=past,
                                           stderr="", returncode=0, duration=0.0)
                    break

        outcomes.append(CheckOutcome(check=check, result=result, matches=matches))
    return outcomes


def compute_score(level: Level, outcomes: List[CheckOutcome],
                  extra: Optional[Dict[str, Any]] = None) -> ScoreResult:
    """按关卡 YAML 中的 scoring 定义计算分数。

    引擎不硬编码任何评分键。默认映射规则（可由 scoring 项的 from 字段覆盖）：

    - 键名以 diagnosis_ 开头  -> 由"诊断类"检查的结果决定
    - 键名以 fix_ 开头        -> 由"修复类"检查的结果决定
    - 键名以 no_red_herring 开头 -> 由"未触发红线"决定
    - 键名含 time_bonus      -> 由用时决定
    - 其他                    -> 由同名的 check id 或同名的 check category 决定

    scoring 项可用 from: <check_id | check category | builtin> 指定来源。
    """
    extra = extra or {}
    by_id = {o.check.id: o for o in outcomes}
    by_cat: Dict[str, List[CheckOutcome]] = {}
    for o in outcomes:
        if o.check.category:
            by_cat.setdefault(o.check.category, []).append(o)

    items: Dict[str, Dict[str, Any]] = {}
    earned_total = 0
    max_total = level.score_total()

    for item in level.score_items:
        spec = (level.raw.get("scoring") or {}).get(item.key) or {}
        source = str(spec.get("from", "")) if isinstance(spec, dict) else ""
        note = ""
        earned = 0
        possible = item.weight

        if source == "builtin" or _is_builtin_source(item.key, source):
            earned, note = _score_builtin(level, item, outcomes, extra)
        elif source:
            if source in by_id:
                earned = possible if by_id[source].passed else 0
                note = "依据检查 %s" % source
            elif source in by_cat:
                group = by_cat[source]
                passed = sum(1 for o in group if o.passed)
                earned = int(round(possible * passed / float(len(group))))
                note = "检查组 %s：%d/%d 通过" % (source, passed, len(group))
            else:
                earned = 0
                note = "scoring.from 指向了不存在的检查或分类：%s" % source
        else:
            # 无 from：按语义猜测
            if item.key.startswith("diagnosis"):
                group = [o for o in outcomes if o.check.category == "diagnosis"
                         or o.check.id.startswith("diag")]
                if group:
                    passed = sum(1 for o in group if o.passed)
                    earned = int(round(possible * passed / float(len(group))))
                    note = "诊断类检查 %d/%d 通过" % (passed, len(group))
                else:
                    earned = 0
                    note = "没有找到诊断类检查（category=diagnosis 或 id 以 diag 开头）"
            elif item.key.startswith("fix"):
                group = [o for o in outcomes if o.check.category == "fix"
                         or o.check.id.startswith("fix")]
                if group:
                    passed = sum(1 for o in group if o.passed)
                    earned = int(round(possible * passed / float(len(group))))
                    note = "修复类检查 %d/%d 通过" % (passed, len(group))
                else:
                    earned = 0
                    note = "没有找到修复类检查（category=fix 或 id 以 fix 开头）"
            elif item.key.startswith("no_red_herring"):
                triggered = extra.get("red_herring_triggered")
                if triggered:
                    earned = 0
                    note = "触发了红线动作：%s" % triggered
                else:
                    earned = possible
                    note = "未触发红线动作"
            elif "time_bonus" in item.key:
                earned, note = _score_time_bonus(level, item, extra)
            else:
                note = "未能确定该评分项的来源，请用 from 显式指定"

        earned = max(0, min(earned, possible))
        earned_total += earned
        items[item.key] = {
            "label": item.label,
            "earned": earned,
            "possible": possible,
            "note": note,
            "required": item.required,
        }

    score = max(0, min(earned_total, max_total))
    return ScoreResult(score=score, max_score=max_total, items=items, check_outcomes=outcomes)


_BUILTIN_SOURCES = ("builtin", "diagnostic", "builtin:diagnosis", "builtin:fix",
                    "builtin:red_herring", "builtin:time", "builtin:time_bonus")


def _is_builtin_source(key: str, source: str) -> bool:
    if source in _BUILTIN_SOURCES:
        return True
    if source.startswith("builtin:"):
        return True
    return False


def _score_builtin(level: Level, item: ScoreItem, outcomes: List[CheckOutcome],
                    extra: Dict[str, Any]) -> Tuple[int, str]:
    source = ""
    spec = (level.raw.get("scoring") or {}).get(item.key) or {}
    if isinstance(spec, dict):
        source = str(spec.get("from", "builtin"))
    kind = source.split(":", 1)[1] if ":" in source else ""
    if kind == "diagnosis":
        group = [o for o in outcomes if o.check.category == "diagnosis" or o.check.id.startswith("diag")]
        passed = sum(1 for o in group if o.passed)
        if not group:
            return 0, "没有找到诊断类检查"
        return int(round(item.weight * passed / float(len(group)))), "诊断类检查 %d/%d 通过" % (passed, len(group))
    if kind == "fix":
        group = [o for o in outcomes if o.check.category == "fix" or o.check.id.startswith("fix")]
        passed = sum(1 for o in group if o.passed)
        if not group:
            return 0, "没有找到修复类检查"
        return int(round(item.weight * passed / float(len(group)))), "修复类检查 %d/%d 通过" % (passed, len(group))
    if kind in ("red_herring", "no_red_herring"):
        return _score_builtin_kind("red_herring", item, outcomes, extra)
    if kind in ("time", "time_bonus"):
        return _score_time_bonus(level, item, extra)
    # 未指定具体 kind：按键名语义回落
    if item.key.startswith("diagnosis"):
        return _score_builtin_kind("diagnosis", item, outcomes, extra)
    if item.key.startswith("fix"):
        return _score_builtin_kind("fix", item, outcomes, extra)
    if item.key.startswith("no_red_herring"):
        return _score_builtin_kind("red_herring", item, outcomes, extra)
    if "time_bonus" in item.key:
        return _score_time_bonus(level, item, extra)
    return 0, "未能确定该评分项的来源，请用 from 显式指定"


def _score_builtin_kind(kind: str, item: ScoreItem, outcomes: List[CheckOutcome],
                        extra: Dict[str, Any]) -> Tuple[int, str]:
    if kind == "diagnosis":
        group = [o for o in outcomes if o.check.category == "diagnosis" or o.check.id.startswith("diag")]
        passed = sum(1 for o in group if o.passed)
        if not group:
            return 0, "没有找到诊断类检查"
        return int(round(item.weight * passed / float(len(group)))), "诊断类检查 %d/%d 通过" % (passed, len(group))
    if kind == "fix":
        group = [o for o in outcomes if o.check.category == "fix" or o.check.id.startswith("fix")]
        passed = sum(1 for o in group if o.passed)
        if not group:
            return 0, "没有找到修复类检查"
        return int(round(item.weight * passed / float(len(group)))), "修复类检查 %d/%d 通过" % (passed, len(group))
    # 红线：两种触发方式
    #   1) 引擎显式记录了玩家触发红线动作（extra 里的 red_herring_triggered）
    #   2) category=red_herring 的检查失败——这类检查本身就是"玩家有没有走弯路"
    #      的断言，失败即说明走了弯路。
    trig = extra.get("red_herring_triggered")
    if trig:
        return 0, "触发了红线动作：%s" % trig
    red_checks = [o for o in outcomes if o.check.category == "red_herring"]
    failed_red = [o for o in red_checks if not o.passed]
    if failed_red:
        names = "、".join(o.check.name or o.check.id for o in failed_red)
        return 0, "未走弯路检查未通过：%s" % names
    return item.weight, "未触发红线动作"


def _score_time_bonus(level: Level, item: ScoreItem, extra: Dict[str, Any]) -> Tuple[int, str]:
    """时间加分：用时越短分越高，但不低于 0。"""
    elapsed = extra.get("elapsed_seconds")
    limit = level.time_limit or 0
    if elapsed is None:
        return 0, "没有用时记录"
    if limit <= 0:
        # 没有时限：只要完成就拿满
        return item.weight, "已完成，用时 %.0f 秒" % elapsed
    if elapsed > limit:
        return 0, "用时 %.0f 秒，超过时限 %.0f 秒" % (elapsed, limit)
    ratio = 1.0 - (elapsed / float(limit))
    earned = int(round(item.weight * ratio))
    return max(0, earned), "用时 %.0f 秒 / 时限 %.0f 秒，获得 %d/%d 分" % (elapsed, limit, earned, item.weight)


# --------------------------------------------------------------------------
# 进度持久化
# --------------------------------------------------------------------------

def empty_progress() -> Dict[str, Any]:
    """构造空进度结构。"""
    return {"version": 1, "levels": {}, "updated_at": 0.0}


def progress_path() -> str:
    return PROGRESS_FILE


def load_progress() -> Dict[str, Any]:
    """读取进度文件；不存在或损坏时回退为空进度（绝不抛错给玩家）。"""
    if not os.path.isfile(PROGRESS_FILE):
        return empty_progress()
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return empty_progress()
    if not isinstance(data, dict):
        return empty_progress()
    data.setdefault("version", 1)
    data.setdefault("levels", {})
    if not isinstance(data["levels"], dict):
        data["levels"] = {}
    return data


def save_progress(data: Dict[str, Any]) -> None:
    """原子写进度文件：先写临时文件，再 rename 覆盖。"""
    os.makedirs(PROGRESS_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".progress-", suffix=".json", dir=PROGRESS_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, PROGRESS_FILE)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def level_progress(progress: Dict[str, Any], level_id: str) -> Dict[str, Any]:
    """取某关卡的进度条目（不存在则创建默认条目）。"""
    levels = progress.setdefault("levels", {})
    entry = levels.get(level_id)
    if not isinstance(entry, dict):
        entry = {
            "status": "not_started",
            "best_score": 0,
            "max_score": 0,
            "attempts": 0,
            "hints_used": [],
            "hints_revealed": [],
            "last_score": 0,
            "elapsed_seconds": 0,
            "solved": False,
        }
        levels[level_id] = entry
    return entry


def record_attempt(progress: Dict[str, Any], level_id: str, score: int, max_score: int,
                   elapsed: float, solved: bool, hints_used: List[int],
                   red_herring: Optional[str] = None) -> Dict[str, Any]:
    """记录一次尝试结果并落盘。"""
    entry = level_progress(progress, level_id)
    entry["attempts"] = int(entry.get("attempts", 0)) + 1
    entry["last_score"] = int(score)
    entry["max_score"] = int(max_score)
    entry["elapsed_seconds"] = round(float(elapsed), 2)
    entry["hints_used"] = sorted(set(list(entry.get("hints_used", [])) + list(hints_used)))
    if solved:
        entry["solved"] = True
        entry["status"] = "solved"
        prev_best = int(entry.get("best_score", 0))
        entry["best_score"] = max(prev_best, int(score))
    else:
        if entry.get("status") in ("not_started", "in_progress"):
            entry["status"] = "in_progress"
    if red_herring:
        entry["last_red_herring"] = red_herring
    progress["updated_at"] = time.time()
    save_progress(progress)
    return entry


# --------------------------------------------------------------------------
# 关卡状态目录（lab/state）
# --------------------------------------------------------------------------

def state_dir_for(level_id: str) -> str:
    """某个关卡对应的状态目录。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", level_id)
    return os.path.join(STATE_DIR, safe)


def reset_state(level_id: str) -> str:
    """清空并重建某关卡的状态目录，返回其路径。"""
    path = state_dir_for(level_id)
    if os.path.isdir(path):
        shutil.rmtree(path)
    os.makedirs(path, exist_ok=True)
    return path
