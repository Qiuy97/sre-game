#!/usr/bin/env python3
"""fakek8s —— 一个用 Python 模拟 kubectl 子集的工具。

目标
----
让 Kubernetes 排障游戏在**完全离线**的机器上也能完整运行。
本工具把 kubectl 的常用子集实现成一个确定性的模拟器：集群状态是磁盘上的
JSON 文件，故障行为由关卡声明的 fault 推导，因此同样的输入永远得到同样的输出。

为什么是模拟集群而不是真实集群
--------------------------------
这是一个刻意的设计决策，不是能力不足或临时妥协。理由有四：

1. 起环境慢。真集群要拉镜像、等节点就绪、等控制面选举，常常比练习本身还长。
2. 依赖 Docker。kind 需要容器运行时，在服务器或受限环境里往往装不上。
3. 环境状态不可控。上一次练习留下的 Deployment、Event、Pod 会污染下一次，
   玩家看到的东西因机器而异，题目也不再可复现。
4. 故障注入必须真的破坏环境。模拟真实集群去制造 CrashLoopBackOff 或
   OOMKilled，代价大且不精确。

排障训练的核心是**可重复**：同一个故障能重放十遍，每次得到完全相同的观察
结果，肌肉记忆才可能形成。真集群做不到这一点，模拟集群可以。

确定性
------
所有模拟行为（CrashLoopBackOff 退避、ImagePullBackOff、探针失败、OOMKilled、
Pending/unschedulable、Service 无后端）都由 fault 声明推导。输出中**不含随机数，
也不含真实墙钟时间**：时间戳全部基于固定的模拟时刻 SIM_EPOCH，因此同一关卡
的同一状态在任何机器、任何时刻都给出逐字节相同的输出。

用法
----
    python3 tools/fakek8s.py get pods -n default
    python3 tools/fakek8s.py describe pod/web-1 -n default
    python3 tools/fakek8s.py logs web-1 -n default
    python3 tools/fakek8s.py apply -f manifests.yaml
    python3 tools/fakek8s.py set image deployment/web web=nginx:1.2
    python3 tools/fakek8s.py rollout undo deployment/web
    python3 tools/fakek8s.py scale deployment/web --replicas=3
    python3 tools/fakek8s.py patch deployment/web -p '{"spec":{"replicas":2}}'

状态目录
--------
默认 ``lab/state/``。每个命名空间一个 JSON 文件，加上根目录的 ``_meta.json``。
可用环境变量 ``FAKEK8S_STATE_DIR`` 覆盖。
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from engine import EngineError, load_yaml_file, parse_minimal_yaml  # type: ignore
except Exception:  # pragma: no cover - 兜底，允许单独运行 fakek8s
    EngineError = Exception  # type: ignore

    def load_yaml_file(path: str):  # type: ignore
        raise EngineError("engine.py 缺失，无法加载 YAML")

    def parse_minimal_yaml(text: str):  # type: ignore
        raise EngineError("engine.py 缺失，无法解析 YAML")


STATE_DIR_ENV = "FAKEK8S_STATE_DIR"

# 模拟时刻基准点（UTC）。所有时间戳都由它加固定偏移得到，保证输出确定性。
SIM_EPOCH = 1767225600.0  # 2026-01-01T00:00:00Z

# now_stamp 的结果缓存。偏移量 -> 时间戳字符串。
_STAMP_CACHE: Dict[float, str] = {}

RESOURCE_KINDS = (
    "pods",
    "deployments",
    "services",
    "events",
    "nodes",
    "namespaces",
    "configmaps",
    "secrets",
    "endpoints",
    "replicasets",
    "pvc",
    "persistentvolumeclaims",
    "resourcequotas",
    # Lease 是 leader election 的载体。协调类故障（脑裂）唯一的可观测信号
    # 就在 Lease 对象上——集群层的 Pod、Service、事件全是健康的。
    "leases",
    # StorageClass 是存储供给侧的集群级对象。PVC 绑定失败排查时要能
    # kubectl get storageclass 确认供应者存在（L09 的 standard 供给方）。
    "storageclasses",
)

# 每种资源的缩写（kubectl 常用）
SHORT_NAMES = {
    "po": "pods",
    "pod": "pods",
    "deploy": "deployments",
    "deployment": "deployments",
    "svc": "services",
    "service": "services",
    "ev": "events",
    "event": "events",
    "no": "nodes",
    "node": "nodes",
    "ns": "namespaces",
    "namespace": "namespaces",
    "cm": "configmaps",
    "configmap": "configmaps",
    "secret": "secrets",
    "ep": "endpoints",
    "endpoint": "endpoints",
    "endpointslice": "endpoints",
    "rs": "replicasets",
    "replicaset": "replicasets",
    "sts": "statefulsets",
    "statefulset": "statefulsets",
    "pvc": "pvc",
    "quota": "resourcequotas",
    "resourcequota": "resourcequotas",
    "lease": "leases",
    "sc": "storageclasses",
    "storageclass": "storageclasses",
    "storageclasses": "storageclasses",
}

# 渲染器按固定键名取对象（item["pod"] / item["dep"] / item["ep"] ...）。
# 这些键名不是简单的复数去 s，必须显式映射，否则 endpoints、deployments 等会 KeyError。
_RENDER_ITEM_KEY = {
    "pods": "pod",
    "deployments": "dep",
    "statefulsets": "dep",
    "services": "svc",
    "events": "event",
    "nodes": "node",
    "namespaces": "ns",
    "configmaps": "cm",
    "secrets": "secret",
    "endpoints": "ep",
    "replicasets": "rs",
    "pvc": "pvc",
    "resourcequotas": "quota",
    "leases": "lease",
    "storageclasses": "sc",
}

# 单具名资源 -o yaml/json 时补全的 apiVersion/kind（存储条目里不带这两个字段，
# 真实 kubectl 的单对象输出顶层有它们）。
_SINGLE_OBJECT_GVK = {
    "pods": ("v1", "Pod"),
    "services": ("v1", "Service"),
    "configmaps": ("v1", "ConfigMap"),
    "secrets": ("v1", "Secret"),
    "endpoints": ("v1", "Endpoints"),
    "namespaces": ("v1", "Namespace"),
    "nodes": ("v1", "Node"),
    "resourcequotas": ("v1", "ResourceQuota"),
    "pvc": ("v1", "PersistentVolumeClaim"),
    "events": ("v1", "Event"),
    "deployments": ("apps/v1", "Deployment"),
    "statefulsets": ("apps/v1", "StatefulSet"),
    "replicasets": ("apps/v1", "ReplicaSet"),
    "networkpolicies": ("networking.k8s.io/v1", "NetworkPolicy"),
    "ingresses": ("networking.k8s.io/v1", "Ingress"),
    "leases": ("coordination.k8s.io/v1", "Lease"),
    "poddisruptionbudgets": ("policy/v1", "PodDisruptionBudget"),
    "horizontalpodautoscalers": ("autoscaling/v2", "HorizontalPodAutoscaler"),
    "storageclasses": ("storage.k8s.io/v1", "StorageClass"),
}

DEFAULT_NAMESPACE = "default"


# --------------------------------------------------------------------------
# 状态读写
# --------------------------------------------------------------------------

# 当前线程使用的状态目录。
#
# 为什么不用环境变量：状态目录之前靠进程级的 os.environ 传递，
# 而 HTTP 服务是多线程的——两个玩家同时玩同一关时，
# 后一个请求把 os.environ 指走，前一个请求就读到了别人的集群。
# 原来的解法是一把**全局锁**把所有涉及集群读写的操作串起来，
# 代价是所有玩家排队。
#
# 改成线程局部之后，每个请求线程各自持有自己的状态目录，
# 互不干扰，全局锁就不需要了。
#
# 命令行版（tools/game.py）不设这个值，走环境变量或默认目录，行为不变。
_STATE_DIR_LOCAL = threading.local()

# 内存状态存储。
#
# 为什么要它：状态每次变更都要落盘，而落盘里的 fsync 极贵。
# 实测（本地）：写一个 88KB 的命名空间 JSON + fsync 要 5.9ms，
# 建一次会话要落盘两次（meta + namespace），光落盘就 6.3ms——
# 占了整个建会话耗时的 70%。而一条命令只是把状态读出来、改一改、写回去。
#
# 网页版是"每个会话一份状态、状态只活在内存里"的场景：
# 进程重启就清空本来就是刻意的（README 里写了"这是练习工具，不是账号系统"）。
# 所以网页版把状态放内存，命令行版继续落盘——
# 命令行版的 lab/state/L01/ 这些文件是要给人看的，行为不变。
#
# 存的是 **JSON 文本**而不是 Python 对象：
# 这样 load 就是 json.loads、save 就是 json.dumps，
# 与落盘路径的语义完全一致（读出来是新对象，改了要显式 save），
# 不会出现"内存模式改一下就自动生效、落盘模式改一下就丢"的行为分叉。
# （实测 deepcopy 比 json.loads 慢 4 倍，所以这里必须存文本而不是对象。）
_MEMORY_STATES: Dict[str, Dict[str, Any]] = {}
_MEMORY_LOCK = threading.Lock()


def use_state_dir(path: Optional[str]) -> None:
    """把当前线程的状态目录设为 path。传 None 表示回到默认行为。"""
    _STATE_DIR_LOCAL.path = path


def enable_memory_state(path: str) -> None:
    """让某个状态目录改用内存存储，不再落盘。

    与 use_state_dir 分开是因为两件事的时机不同：
    目录是**每个请求**都要设的（长连接下同一线程会处理多个请求），
    而内存存储是**每个会话建一次**就固定的。
    """
    with _MEMORY_LOCK:
        _MEMORY_STATES.setdefault(os.path.abspath(path), {
            "meta": None, "namespaces": {}})


def _memory_store() -> Optional[Dict[str, Any]]:
    """返回当前状态目录对应的内存存储；没开内存模式就返回 None。"""
    local = getattr(_STATE_DIR_LOCAL, "path", None)
    if not local:
        return None
    return _MEMORY_STATES.get(os.path.abspath(local))


def is_memory_state(path: str) -> bool:
    """这个状态目录是不是走内存存储。"""
    with _MEMORY_LOCK:
        return os.path.abspath(path) in _MEMORY_STATES


def state_root() -> str:
    """返回状态根目录。

    优先级：线程局部 > 环境变量 > 默认目录 lab/state。
    """
    local = getattr(_STATE_DIR_LOCAL, "path", None)
    if local:
        return os.path.abspath(local)
    env = os.environ.get(STATE_DIR_ENV)
    if env:
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    return os.path.join(root, "lab", "state")


def _meta_path() -> str:
    return os.path.join(state_root(), "_meta.json")


def _ns_path(namespace: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", namespace)
    return os.path.join(state_root(), "ns_%s.json" % safe)


def load_meta() -> Dict[str, Any]:
    """读取全局元数据（含 fault 声明）。"""
    store = _memory_store()
    if store is not None:
        text = store.get("meta")
        if not text:
            return {"fault": {}, "namespaces": [], "created_at": SIM_EPOCH}
        try:
            return json.loads(text)
        except ValueError:
            return {"fault": {}, "namespaces": [], "created_at": SIM_EPOCH}
    path = _meta_path()
    if not os.path.isfile(path):
        return {"fault": {}, "namespaces": [], "created_at": SIM_EPOCH}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"fault": {}, "namespaces": [], "created_at": SIM_EPOCH}


def save_meta(meta: Dict[str, Any]) -> None:
    """写入全局元数据（原子写）。"""
    store = _memory_store()
    if store is not None:
        with _MEMORY_LOCK:
            store["meta"] = json.dumps(meta, ensure_ascii=False)
        return
    os.makedirs(state_root(), exist_ok=True)
    _atomic_write_json(_meta_path(), meta)


def load_namespace(namespace: str) -> Dict[str, Any]:
    """读取某个命名空间的所有资源。"""
    store = _memory_store()
    if store is not None:
        text = store.get("namespaces", {}).get(namespace)
        if not text:
            return {"namespace": namespace, "resources": {}}
        try:
            return json.loads(text)
        except ValueError:
            return {"namespace": namespace, "resources": {}}
    path = _ns_path(namespace)
    if not os.path.isfile(path):
        return {"namespace": namespace, "resources": {}}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"namespace": namespace, "resources": {}}


def save_namespace(namespace: str, data: Dict[str, Any]) -> None:
    """写入某个命名空间的所有资源（原子写）。"""
    store = _memory_store()
    if store is not None:
        with _MEMORY_LOCK:
            store.setdefault("namespaces", {})[namespace] = json.dumps(
                data, ensure_ascii=False)
        return
    os.makedirs(state_root(), exist_ok=True)
    _atomic_write_json(_ns_path(namespace), data)


def _atomic_write_json(path: str, payload: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _atomic_write_text(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# 附属状态
#
# 除了集群本身（_meta.json 与 ns_*.json），一个状态目录还可以挂别的
# 附属状态——目前只有模拟世界（sim 的 world.json）。
#
# 为什么要单独开一组接口：模拟世界不是 k8s 资源，不该塞进 namespace 里；
# 但它又必须和集群状态**共享同一套生命周期**（同一会话、同一状态目录、
# 同样的内存/落盘两种模式），否则就会出现"两个玩家共用一个世界"的串味。
# --------------------------------------------------------------------------

def state_blob_path(name: str) -> str:
    return os.path.join(state_root(), name)


def load_state_blob(name: str) -> Optional[str]:
    """读一个附属状态，返回文本。没有就返回 None。"""
    store = _memory_store()
    if store is not None:
        return store.get("blobs", {}).get(name)
    path = state_blob_path(name)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def save_state_blob(name: str, text: str) -> None:
    """写一个附属状态。"""
    store = _memory_store()
    if store is not None:
        with _MEMORY_LOCK:
            store.setdefault("blobs", {})[name] = text
        return
    os.makedirs(state_root(), exist_ok=True)
    _atomic_write_text(state_blob_path(name), text)


def list_namespaces() -> List[str]:
    """列出状态里出现过的所有命名空间。"""
    meta = load_meta()
    names = list(meta.get("namespaces", []))
    store = _memory_store()
    if store is not None:
        for ns in store.get("namespaces", {}):
            if ns not in names:
                names.append(ns)
        return names
    root = state_root()
    if os.path.isdir(root):
        for entry in sorted(os.listdir(root)):
            if entry.startswith("ns_") and entry.endswith(".json"):
                ns = entry[3:-5]
                if ns not in names:
                    names.append(ns)
    return names


# --------------------------------------------------------------------------
# 资源模型工具
# --------------------------------------------------------------------------

def resource_map(ns_data: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """取某个 kind 的资源字典。"""
    res = ns_data.setdefault("resources", {})
    return res.setdefault(kind, {})


def now_stamp(offset_seconds: float = 0.0) -> str:
    """生成一个**确定性**的时间戳字符串。

    刻意不使用真实墙钟时间：同一故障必须每次得到完全相同的观察结果，
    否则"重放十遍形成肌肉记忆"就不成立。SIM_EPOCH 是一个固定的模拟时刻，
    所有偏移量都是相对于它的常数。
    """
    # 结果按偏移量缓存。
    # 一次 `kubectl get pods` 要给 39 个 Pod 各算一次 AGE，
    # 连同事件流一共要调 400 次上下——每次都是 strftime + gmtime。
    # 偏移量取自有限的常数集合，缓存命中率接近 100%，
    # 而这个函数是纯函数，缓存不改变任何结果。
    key = round(offset_seconds, 3)
    hit = _STAMP_CACHE.get(key)
    if hit is not None:
        return hit
    base = SIM_EPOCH + offset_seconds
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base))
    _STAMP_CACHE[key] = stamp
    return stamp


def _lease_age_text(renew_time: str, duration_seconds: int) -> str:
    """把 Lease 的续期时间算成一句可断言的话。

    脑裂故障的判据是"租约已经过期但实例仍在自己续期之前的旧认知里"，
    所以这里要明确说出两件事：距离上次续期过了多久，
    以及租约的有效期是多少。
    """
    try:
        # 用 UTC 解析：time.mktime 把字符串当本地时间，在非 UTC 时区会凭空
        # 差出时区偏移，"15 秒前续期"会被算成"8 小时前续期"。
        stamp = calendar.timegm(time.strptime(renew_time, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return "<unknown>"
    elapsed = int(SIM_EPOCH - stamp)
    if elapsed < 0:
        elapsed = 0
    if elapsed > int(duration_seconds):
        return "%ds ago (expired, lease duration %ds)" % (elapsed, int(duration_seconds))
    return "%ds ago (lease duration %ds)" % (elapsed, int(duration_seconds))


def resolve_kind(kind: str) -> str:
    """把 kubectl 的资源缩写解析成内部 kind 名。"""
    k = kind.lower()
    if k in RESOURCE_KINDS:
        return k
    if k in SHORT_NAMES:
        return SHORT_NAMES[k]
    raise EngineError("不支持的资源类型：%s" % kind)


def match_labels(labels: Dict[str, str], selector: Optional[str]) -> bool:
    """判断资源标签是否满足 label selector。

    支持 "a=b"、"a==b"、"a!=b"、"a"（存在）、"a in (x,y)" 的常见子集。
    """
    if not selector:
        return True
    labels = labels or {}
    for clause in _split_selector(selector):
        clause = clause.strip()
        if not clause:
            continue
        if "!=" in clause:
            key, _, val = clause.partition("!=")
            if labels.get(key.strip()) == val.strip():
                return False
        elif "==" in clause:
            key, _, val = clause.partition("==")
            if labels.get(key.strip()) != val.strip():
                return False
        elif "=" in clause:
            key, _, val = clause.partition("=")
            if labels.get(key.strip()) != val.strip():
                return False
        elif " in " in clause:
            key, _, val = clause.partition(" in ")
            key = key.strip()
            values = [v.strip() for v in val.strip().strip("()").split(",")]
            if labels.get(key) not in values:
                return False
        else:
            if clause not in labels:
                return False
    return True


def _split_selector(selector: str) -> List[str]:
    """按逗号切分 selector，但保护 in (...) 里的逗号。"""
    parts: List[str] = []
    depth = 0
    buf = []
    for ch in selector:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def parse_selector_map(text: str) -> Dict[str, str]:
    """把 "a=b,c=d" 解析成字典。"""
    out: Dict[str, str] = {}
    for clause in _split_selector(text or ""):
        clause = clause.strip()
        if not clause:
            continue
        if "=" in clause:
            key, _, val = clause.partition("=")
            out[key.strip()] = val.strip()
        else:
            out[clause] = ""
    return out


# events 的 field-selector 支持的字段（真实 kubectl 的事件字段选择器子集）。
_EVENT_FIELD_KEYS = {
    "reason", "type", "source", "reportingComponent", "reportingInstance",
    "involvedObject.kind", "involvedObject.name", "involvedObject.namespace",
    "involvedObject.uid", "involvedObject.apiVersion", "involvedObject.resourceVersion",
    "involvedObject.fieldPath", "metadata.namespace", "metadata.name",
}


def _event_field_value(obj: Dict[str, Any], key: str) -> Any:
    """按字段路径取事件对象的值（支持 involvedObject.kind 这类点路径）。"""
    cur: Any = obj
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _looks_like_event_field_selector(text: str) -> bool:
    """判断一个字符串是不是事件字段选择器（reason=X / type!=Normal）。

    事件名是 DNS 子域名，不含 "="；含 "=" 且键是已知事件字段的，
    只可能是被 game.py 丢弃 --field-selector 后落到 name 上的选择器值。
    """
    if not text or "=" not in text:
        return False
    for clause in _split_selector(text):
        clause = clause.strip()
        if not clause:
            continue
        key = re.split(r"!=|==|=", clause, 1)[0].strip()
        if key not in _EVENT_FIELD_KEYS:
            return False
    return True


def _event_matches_field_selector(obj: Dict[str, Any], selector: str) -> bool:
    """事件是否满足 field-selector（逗号分隔的多条取 AND，支持 = / == / !=）。"""
    for clause in _split_selector(selector or ""):
        clause = clause.strip()
        if not clause:
            continue
        if "!=" in clause:
            key, _, val = clause.partition("!=")
            if str(_event_field_value(obj, key.strip()) or "") == val.strip():
                return False
        elif "==" in clause:
            key, _, val = clause.partition("==")
            if str(_event_field_value(obj, key.strip()) or "") != val.strip():
                return False
        elif "=" in clause:
            key, _, val = clause.partition("=")
            if str(_event_field_value(obj, key.strip()) or "") != val.strip():
                return False
        else:
            # 纯键名表示存在性
            if _event_field_value(obj, clause) in (None, ""):
                return False
    return True


# --------------------------------------------------------------------------
# 故障模拟
# --------------------------------------------------------------------------

# 支持的故障类型及其叙事
# 故障类型及其叙事。类型集合由 engine 统一维护，避免两边不一致。
FAULT_TYPE_LABELS = {
    "none": "已修复（无故障）",
    "image_pull_backoff": "镜像拉取失败",
    "crash_loop_backoff": "容器反复崩溃",
    "oom_killed": "内存超限被杀死",
    "readiness_probe_failure": "就绪探针失败",
    "liveness_probe_failure": "存活探针失败",
    "pending_unschedulable": "调度失败无法分配节点",
    "pending_insufficient_cpu": "节点 CPU 资源不足",
    "pending_insufficient_memory": "节点内存资源不足",
    "pending_pvc_pending": "存储卷一直处于 Pending",
    "service_no_endpoints": "Service 没有可用后端",
    "configmap_missing": "ConfigMap 不存在",
    "secret_missing": "Secret 不存在",
    "wrong_port": "容器端口与 Service 端口不匹配",
    "node_not_ready": "节点 NotReady",
    "quota_exceeded": "资源配额超限",
    "dns_failure": "DNS 解析失败",
    "leader_election_split_brain": "领导者选举脑裂（两个实例同时在处理）",
}

try:
    import new_resources
    new_resources.register_kinds()
    # 脚本直跑（python3 tools/fakek8s.py）时本模块名是 __main__，而
    # new_resources 内部的 `import fakek8s` 会再加载出一份模块副本，并把
    # netpol/ing/pdb/hpa 等新资源注册到那份副本上，本进程真正使用的全局表
    # 反而没被更新——于是 CLI 下 get/patch hpa 等会报"不支持的资源类型"。
    # 这里把副本里注册好的表同步回当前模块，保证两种入口行为一致。
    _fk_copy = sys.modules.get("fakek8s")
    if _fk_copy is not None and _fk_copy is not sys.modules.get(__name__):
        RESOURCE_KINDS = _fk_copy.RESOURCE_KINDS
        SHORT_NAMES.update(_fk_copy.SHORT_NAMES)
        _RENDER_ITEM_KEY.update(_fk_copy._RENDER_ITEM_KEY)
except Exception:  # pragma: no cover
    pass

try:
    import new_faults
    FAULT_TYPE_LABELS.update(new_faults.NETWORK_POLICY_LABELS)
    NEW_FAULT_TYPES = set(new_faults.NETWORK_POLICY_LABELS)
except Exception:  # pragma: no cover
    NEW_FAULT_TYPES = set()

try:
    FAULT_TYPES = {k: FAULT_TYPE_LABELS[k] for k in engine._known_fault_types()}
except Exception:  # pragma: no cover - engine 缺失时的兜底
    FAULT_TYPES = dict(FAULT_TYPE_LABELS)


def _target_pod_objects(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取出受故障影响的 Pod 对象列表。"""
    pods = ns_data.get("resources", {}).get("pods", {})
    target = cfg.get("target_pod") or ""
    out = []
    for pod in pods.values():
        if target and pod.get("metadata", {}).get("name") == target:
            out.append(pod)
        elif not target and _fault_applies_to_pod(cfg, pod):
            out.append(pod)
    return out


def _target_deployment(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """取出故障作用的那个 Deployment 对象。

    优先用 fault.target_deployment 显式指定。
    没指定时回退到"拥有受影响 Pod 的那个 Deployment"——
    否则故障判定会拿到空的模板列表，导致"明明修好了却判定没修好"。
    """
    deployments = ns_data.get("resources", {}).get("deployments", {}) or {}
    name = cfg.get("target_deployment") or ""
    if name and name in deployments:
        return deployments[name]
    if name:
        return None
    # 回退：找拥有受影响 Pod 的 Deployment
    pods = ns_data.get("resources", {}).get("pods", {}) or {}
    affected = _target_pod_objects(cfg, ns_data)
    owners = {p.get("metadata", {}).get("ownerDeployment") for p in affected}
    owners.discard(None)
    if len(owners) == 1:
        return deployments.get(next(iter(owners)))
    # 多个 owner 时，取副本数最多的那个（通常是故障主角）
    if owners:
        candidates = [deployments[o] for o in owners if o in deployments]
        if candidates:
            candidates.sort(key=lambda d: int(d.get("spec", {}).get("replicas", 1) or 1))
            return candidates[-1]
    # 命名空间里只有一个 Deployment 时直接用它
    if len(deployments) == 1:
        return next(iter(deployments.values()))
    # 仍然没有：取副本最多的那个
    if deployments:
        candidates = sorted(deployments.values(),
                            key=lambda d: int(d.get("spec", {}).get("replicas", 1) or 1))
        return candidates[-1]
    return None


def _template_containers(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """取出故障作用的那个 Deployment 模板里的容器列表。"""
    dep = _target_deployment(cfg, ns_data)
    if not dep:
        return []
    containers = dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []) or []
    target = cfg.get("target_container") or ""
    if target:
        return [c for c in containers if c.get("name") == target] or containers
    return containers


def _required_env_keys(fault: Dict[str, Any]) -> set:
    """从故障描述里提取"启动所必需但当前缺失"的环境变量名。

    识别形如 DATABASE_URL 的全大写下划线标识符，以及引号里的
    "缺少 DATABASE_URL"、"DATABASE_URL 被移除" 等中文描述。
    """
    text = " ".join(
        str(fault.get(k, "") or "")
        for k in ("description", "expected_symptom", "applied_where", "missing_env")
    )
    if not text:
        return set()
    found = set()
    # 只在"缺失/缺少/移除/漏掉"语境下才算必需变量
    for m in re.finditer(r"([A-Z][A-Z0-9_]{2,})\s*(?:被移除|缺失|漏掉|被覆盖)", text):
        found.add(m.group(1))
    for m in re.finditer(r"(?:缺少|缺失|漏掉)\s*([A-Z][A-Z0-9_]{2,})", text):
        found.add(m.group(1))
    for m in re.finditer(r"(?:缺少|缺失|漏掉)[^\w]{0,4}([A-Z][A-Z0-9_]{2,})\b", text):
        found.add(m.group(1))
    # 英文语境
    for m in re.finditer(r"missing\s+([A-Z][A-Z0-9_]{2,})", text):
        found.add(m.group(1))
    return found


def fault_is_resolved(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> Tuple[bool, str]:
    """判断故障是否已经被玩家修好。

    每种故障类型有各自的"修好"判据，判据全部是对**集群当前状态**的检查，
    而不是对某条命令的检查。这样玩家的修复路径是开放的：不管用 apply、
    patch、set env、scale 还是别的方式，只要把集群改对了就算修好。

    返回 (是否已修好, 说明)。
    """
    ftype = cfg.get("type", "")
    if ftype == "none":
        return True, "无故障"

    # 新增故障类型（跨对象、跨层的真实场景）由 new_faults 统一判定，
    # 避免主函数被塞得越来越长。
    if ftype in NEW_FAULT_TYPES:
        return new_faults.is_resolved(cfg, ns_data)

    containers = _template_containers(cfg, ns_data)
    pods = _target_pod_objects(cfg, ns_data)

    # ---- 镜像类：模板里的镜像已经不是拉不下来的那个 --------------------
    if ftype == "image_pull_backoff":
        bad = cfg.get("bad_image") or ""
        if not bad:
            return False, "未声明 bad_image，无法判定"
        images = [c.get("image", "") for c in containers]
        if images and all(img != bad for img in images):
            return True, "模板镜像已从 %s 换成可拉取的镜像" % bad
        return False, "模板镜像仍是 %s" % bad

    # ---- 环境变量缺失类：描述里点名的必需变量已出现在模板 env 中 --------
    if ftype in ("crash_loop_backoff", "dns_failure"):
        required = _required_env_keys(cfg)
        if not required:
            # 没点名具体变量时，退化为"容器必须已就绪"
            if pods and all(_pod_ready(cfg, p) for p in pods):
                return True, "全部副本已就绪"
            return False, "仍有副本未就绪"
        present = {e.get("name") for c in containers for e in (c.get("env") or [])}
        missing = required - present
        if not missing:
            return True, "必需环境变量 %s 已补齐" % "、".join(sorted(required))
        return False, "仍缺少环境变量 %s" % "、".join(sorted(missing))

    # ---- 内存超限类：内存上限已提高，或 env 里补了变量 -------------------
    if ftype == "oom_killed":
        required = _required_env_keys(cfg)
        present = {e.get("name") for c in containers for e in (c.get("env") or [])}
        if required and required.issubset(present):
            return True, "必需环境变量 %s 已补齐" % "、".join(sorted(required))
        # 内存上限必须高于故障发生时的上限。
        # 判据来自声明的 memory_limit_bytes（或 manifest 里的初始上限）。
        old = cfg.get("memory_limit_bytes")
        limits = []
        for c in containers:
            lim = (c.get("resources", {}) or {}).get("limits", {}) or {}
            limits.append(_parse_memory(lim.get("memory", "0")))
        if old is not None:
            if limits and all(lim > int(old) for lim in limits):
                return True, "内存上限已从 %d 提高到 %d 字节以上" % (int(old), min(limits))
            return False, "内存上限仍是 %s 字节，未超过故障时的 %d" % (
                limits[0] if limits else "0", int(old))
        # 没声明基准值时，只要内存上限存在且不小于初始声明值，也算改过
        base = cfg.get("initial_memory_limit_bytes")
        if base is not None:
            if limits and all(lim > int(base) for lim in limits):
                return True, "内存上限已提高"
            return False, "内存上限未提高"
        return False, "未声明 memory_limit_bytes，无法判定是否修好"

    # ---- 协调类：租约续期恢复，或只剩一个处理者 ----------------------
    # 脑裂的成因是租约续期失败，导致两个实例同时在处理。
    # 判据落在成因上，不能用"业务不再重复"（业务层不可观测），
    # 也不能用"Pod 是否就绪"（就绪状态本身由故障推导，循环依赖）。
    # 两条修复路径都认：
    #   1. Lease 的 renewTime 被更新（续期恢复）；
    #   2. 副本数降到 1（只剩一个实例有处理权，不再可能重复）。
    if ftype == "leader_election_split_brain":
        lease_name = cfg.get("target_lease") or cfg.get("lease_name") or "leader-election-lease"
        lease = ns_data.get("resources", {}).get("leases", {}).get(lease_name)
        dep = _target_deployment(cfg, ns_data)
        replicas = int(dep.get("spec", {}).get("replicas", 1) or 1) if dep is not None else 1
        if cfg.get("split_brain_mode") == "double_write":
            # 双写脑裂：renewTime 本来就是近期的（两个实例都在写），不能用它判定。
            # 唯一能在 kubectl 层落地的止血是把副本降到 1，让处理权结构上唯一。
            if dep is not None and replicas <= 1:
                return True, "副本数已降为 1，只剩一个处理者，双写脑裂在结构上不可能"
            return False, "仍有 %d 个实例在双写 Lease，脑裂窗口未关闭" % replicas
        # 旧模型（selftest 合成用例）：续期恢复，或只剩一个处理者。
        if lease is not None:
            spec = lease.get("spec", {}) or {}
            renew = str(spec.get("renewTime", "") or "")
            duration = int(spec.get("leaseDurationSeconds", 15) or 15)
            if renew:
                try:
                    stamp = calendar.timegm(time.strptime(renew, "%Y-%m-%dT%H:%M:%SZ"))
                except (ValueError, TypeError):
                    stamp = 0
                if SIM_EPOCH - stamp <= duration:
                    return True, "Lease %s 的续期已恢复（最后续期在有效期内）" % lease_name
        if dep is not None and replicas == 1:
            return True, "副本数已降为 1，只剩一个处理者，不会再重复"
        if lease is None:
            return False, "找不到 Lease %s，无法判定" % lease_name
        return False, "Lease %s 的续期仍停滞在过去，租约已过期" % lease_name

    # ---- 探针类：探针配置已被改正 --------------------------------------
    # 不能用"Pod 是否就绪"来判定：就绪状态本身是由故障推导出来的，
    # 故障还在时永远不可能就绪，那样就成了循环依赖。
    # 判据是探针配置本身：故障注入时探针是坏的，修好之后探针被改对了。
    if ftype in ("liveness_probe_failure", "readiness_probe_failure"):
        probe_kind = "livenessProbe" if ftype == "liveness_probe_failure" else "readinessProbe"
        for c in containers:
            probe = c.get(probe_kind)
            if not probe:
                return False, "容器 %s 仍没有 %s" % (c.get("name"), probe_kind)
            # 故障注入时的坏探针特征：超时过短 / 路径不对 / 端口不对
            expected = cfg.get("expected_probe") or {}
            if expected:
                if "path" in expected:
                    path = (probe.get("httpGet") or {}).get("path")
                    if path != expected["path"]:
                        return False, "%s 的探测路径仍是 %s，应为 %s" % (
                            probe_kind, path, expected["path"])
                if "port" in expected:
                    port = (probe.get("httpGet") or {}).get("port")
                    if str(port) != str(expected["port"]):
                        return False, "%s 的探测端口仍是 %s，应为 %s" % (
                            probe_kind, port, expected["port"])
                if "periodSeconds" in expected:
                    period = probe.get("periodSeconds")
                    if period is not None and period < int(expected["periodSeconds"]):
                        return False, "%s 的探测间隔 %s 秒过短" % (probe_kind, period)
            else:
                # 没声明期望值时，用一个通用判据：探针参数看起来被改过
                if not (probe.get("httpGet") or probe.get("exec") or probe.get("tcpSocket")):
                    return False, "%s 配置不完整" % probe_kind
        return True, "%s 配置已改正" % probe_kind

    # ---- 端口不匹配类：容器端口与 Service 目标端口一致 -------------------
    if ftype == "wrong_port":
        svc_name = cfg.get("target_service") or ""
        svc = ns_data.get("resources", {}).get("services", {}).get(svc_name)
        if not svc:
            return False, "找不到 Service %s" % svc_name
        spec = svc.get("spec") or {}
        ports = spec.get("ports") or []
        if not ports:
            return False, "Service 没有端口定义"
        target_port = ports[0].get("targetPort", ports[0].get("port"))
        container_ports = []
        for c in containers:
            for p in c.get("ports", []) or []:
                container_ports.append(p.get("containerPort"))
        if not container_ports:
            return False, "容器没有声明端口"
        try:
            target_port = int(target_port)
        except (TypeError, ValueError):
            return False, "Service targetPort 不是数字"
        if all(int(cp) == target_port for cp in container_ports):
            return True, "容器端口已与 Service 目标端口 %d 一致" % target_port
        return False, "容器端口 %s 与 Service 目标端口 %s 不一致" % (container_ports, target_port)

    # ---- ConfigMap / Secret 缺失类：目标资源已存在 ---------------------
    if ftype in ("configmap_missing", "secret_missing"):
        key = "configmaps" if ftype == "configmap_missing" else "secrets"
        want = cfg.get("target_configmap") if ftype == "configmap_missing" else cfg.get("target_secret")
        if not want:
            return False, "未声明要检查的 %s 名称" % key
        if want in ns_data.get("resources", {}).get(key, {}):
            return True, "%s %s 已存在" % (key[:-1], want)
        return False, "%s %s 仍不存在" % (key[:-1], want)

    # ---- 调度类：调度条件已被改正 --------------------------------------
    # 与探针类同理，不能用"Pod 是否已调度"判定：调度状态本身由故障推导，
    # 故障还在时永远不可能调度成功，那样就成了循环依赖。
    # 判据是声明的调度条件是否已被满足。
    if ftype == "pending_unschedulable":
        # toleration 写在 Pod 模板的 spec 上（与 containers 同级）
        dep = _target_deployment(cfg, ns_data)
        template_spec = dep.get("spec", {}).get("template", {}).get("spec", {}) if dep else {}
        tolerations = template_spec.get("tolerations") or []
        if not tolerations:
            for c in containers:
                tolerations.extend(c.get("tolerations") or [])
        if not tolerations:
            return False, "Pod 模板仍未声明任何 toleration"
        return True, "已声明 toleration，Pod 可以调度到被污染的节点"

    if ftype in ("pending_insufficient_cpu", "pending_insufficient_memory"):
        # 节点资源不足：上限是**单个 Pod** 能占用的量（节点容量）。
        # 判据是单个容器的 requests <= 节点容量。
        key = "cpu" if ftype.endswith("cpu") else "memory"
        limit = cfg.get("request_limit_" + key)
        if limit is None:
            return False, "未声明 request_limit_%s，无法判定" % key
        requests = []
        for c in containers:
            req = (c.get("resources", {}) or {}).get("requests", {}) or {}
            raw = req.get(key, "")
            requests.append(_parse_cpu(raw) if key == "cpu" else _parse_memory(raw))
        if requests and all(r <= int(limit) for r in requests):
            return True, "%s requests 已降到节点容量 %d（毫核/字节）以内" % (key, limit)
        return False, "%s requests 仍为 %s，超过节点容量 %d" % (key, requests, limit)

    if ftype == "quota_exceeded":
        # 命名空间配额是准入控制：判据是"背景账本 used + 目标副本 requests 之和
        # <= hard"。两条修复路径都认：降 Pod requests，或调高 quota 的 hard。
        # 有 ResourceQuota 对象时按账本判定；没有时退化为 request_limit_cpu
        # （兼容 selftest 合成用例）。_quota_fits 同时驱动准入拒绝渲染。
        return _quota_fits(cfg, ns_data)

    if ftype == "pending_pvc_pending":
        want = cfg.get("target_pvc") or "data"
        pvc = ns_data.get("resources", {}).get("pvc", {}).get(want)
        if pvc is None:
            return False, "PersistentVolumeClaim %s 仍不存在" % want
        phase = (pvc.get("status") or {}).get("phase", "Bound")
        if phase == "Bound":
            return True, "PersistentVolumeClaim %s 已绑定" % want
        return False, "PersistentVolumeClaim %s 仍处于 %s" % (want, phase)

    if ftype == "node_not_ready":
        dep = _target_deployment(cfg, ns_data)
        # 副本数被调到 0，故障的影响面自然消失（真实集群里这也是一种规避，
        # 但会触发可用性告警，属于"走弯路"，由红线检查负责扣分）
        if dep is not None and int(dep.get("spec", {}).get("replicas", 1) or 0) == 0:
            return True, "副本数已降为 0，受影响节点上不再有副本"
        if not pods:
            return False, "找不到受影响的 Pod"
        if all(p.get("spec", {}).get("nodeName") for p in pods):
            return True, "全部副本已调度到健康节点"
        node_name = cfg.get("target_node") or ""
        if node_name:
            node = ns_data.get("resources", {}).get("nodes", {}).get(node_name)
            if node:
                for cond in (node.get("status", {}) or {}).get("conditions", []) or []:
                    if cond.get("type") == "Ready" and cond.get("status") == "True":
                        return True, "节点 %s 已恢复 Ready" % node_name
        return False, "仍有副本未调度"

    # ---- Service 无后端类：selector 已经能选到 Pod ---------------------
    # 判据不能是"端点是否有地址"：端点是由故障本身推导出来的，
    # 故障还在时端点必然是空的，用它判定就成了循环依赖。
    # 真正的判据是故障的成因——Service 的 selector 选不中工作负载。
    if ftype == "service_no_endpoints":
        svc_name = cfg.get("target_service") or ""
        svc = ns_data.get("resources", {}).get("services", {}).get(svc_name)
        if not svc:
            return False, "找不到 Service %s" % svc_name
        selector = svc.get("spec", {}).get("selector") or {}
        if not selector:
            return False, "Service %s 没有 selector" % svc_name
        pods = ns_data.get("resources", {}).get("pods", {})
        matched = [
            p for p in pods.values()
            if match_labels(p.get("metadata", {}).get("labels", {}),
                            _selector_to_string(selector))
        ]
        if matched:
            return True, "Service %s 的 selector 已能选中 %d 个副本" % (svc_name, len(matched))
        return False, "Service %s 的 selector %s 仍选不中任何副本" % (
            svc_name, _selector_to_string(selector))

    return False, "该故障类型没有定义修复判据"


def _pod_ready(cfg: Dict[str, Any], pod: Dict[str, Any]) -> bool:
    """Pod 是否已就绪（容器全部 Ready 且 Pod 不在 Pending）。"""
    st = pod_status_text(cfg, pod)
    return st["phase"] == "Running" and st["readyCount"] == st["totalCount"] and st["totalCount"] > 0


def _parse_cpu(text: str) -> int:
    """把 '500m' 这样的 CPU 字符串转成毫核数。"""
    s = str(text).strip()
    if s.endswith("m"):
        try:
            return int(float(s[:-1]))
        except ValueError:
            return 0
    try:
        return int(float(s) * 1000)
    except ValueError:
        return 0


def fault_config(fault: Dict[str, Any]) -> Dict[str, Any]:
    """把 fault 声明规范化成带默认值的字典。"""
    cfg = dict(fault or {})
    ftype = str(cfg.get("type", "")).strip()
    if not ftype:
        raise EngineError("fault.type 不能为空")
    if ftype not in FAULT_TYPES:
        raise EngineError(
            "未知的故障类型：%s。可用类型：%s"
            % (ftype, "、".join(sorted(FAULT_TYPES)))
        )
    cfg.setdefault("target_pod", "")
    cfg.setdefault("target_deployment", "")
    cfg.setdefault("target_container", "")
    cfg.setdefault("namespace", DEFAULT_NAMESPACE)
    cfg.setdefault("message", "")
    cfg.setdefault("bad_image", "")
    cfg.setdefault("target_service", "")
    cfg.setdefault("target_node", "")
    cfg.setdefault("replicas", 1)
    cfg.setdefault("backoff_seconds", 300)
    cfg.setdefault("restart_count", 6)
    cfg.setdefault("exit_code", 1)
    cfg.setdefault("log_lines", 20)
    # 以下字段用于判定"故障是否已被修好"，按故障类型选用：
    cfg.setdefault("target_configmap", "")
    cfg.setdefault("target_secret", "")
    cfg.setdefault("target_pvc", "")
    cfg.setdefault("memory_limit_bytes", None)
    cfg.setdefault("initial_memory_limit_bytes", None)
    cfg.setdefault("request_limit_cpu", None)
    cfg.setdefault("request_limit_memory", None)
    cfg.setdefault("expected_probe", None)
    cfg.setdefault("target_lease", "")
    cfg.setdefault("lease_name", "")
    cfg.setdefault("lease_duration_seconds", 15)
    cfg.setdefault("lease_holder", "")
    # 稳定 Pod 名：StatefulSet 风格的有序名（workload-0、workload-1……）。
    # leader election 这类关卡需要它——holderIdentity 写的就是 Pod 名，
    # 玩家要能按名字分别观察各个实例，断言才写得出来。
    cfg.setdefault("stable_pod_names", False)
    # 脑裂故障里"同时宣称自己是 leader"的实例序号（从 0 开始）。
    # 只有这些实例的日志里会出现 acquired leadership。
    cfg.setdefault("leader_instances", [])
    # 重复消费到的订单批次号，出现在各 leader 实例的日志里。
    cfg.setdefault("duplicate_batch", "2026-12-08-batch-0071")
    # 消费主题名，出现在 leader 实例的日志里。
    cfg.setdefault("consumer_topic", "order-events")
    # 脑裂机制：stale_renewal（续期停滞、租约过期，旧模型）或
    # double_write（两个实例都写 Lease、holder 落在最后写入者、renewTime 近期）。
    cfg.setdefault("split_brain_mode", "stale_renewal")
    cfg.setdefault("lease_transitions", 47)
    # 配额准入：命名空间账本的背景用量（常驻服务+批处理），与 hard 一起决定准入。
    cfg.setdefault("quota_used_cpu", None)
    cfg.setdefault("quota_used_memory", None)
    cfg.setdefault("quota_used_pods", None)
    # 关卡级对象年龄覆盖（秒）：{"networkpolicy/default-deny": 1440, ...}，
    # 未声明的对象保持默认 AGE 12m。见 _apply_object_ages。
    cfg.setdefault("object_ages", {})
    # DNS 故障：被解析的上游名字与应用回退使用的解析器（缺 DNS_RESOLVER_CONF 时）。
    cfg.setdefault("dns_lookup_name", "db.default.svc.cluster.local")
    cfg.setdefault("dns_fallback_resolver", "")
    # CrashLoop 故障：自定义错误日志行（替换默认的 connection refused + NPE）。
    cfg.setdefault("crash_error_lines", None)
    # 挂载类故障：缺失对象对应的卷名（构建时从模板派生）。
    cfg.setdefault("volume_name", "")
    # 发布历史：本次发布之前的镜像（rollout history 要能看到前一版本，L10）。
    # 声明后构建时种两条 revision：rev1=旧镜像模板，rev2=当前模板。
    cfg.setdefault("previous_image", "")

    # ---- leader election 故障的默认约定 ------------------------------
    # leader election 这一类故障有两条硬性要求，关卡不写也得满足：
    #   1. Pod 必须有**稳定标识**（order-processor-0/1/2），因为 holderIdentity
    #      就是 Pod 名，玩家要能按名字分别观察各个实例并写出可复现的断言；
    #   2. holderIdentity 的分隔符要与 Pod 名一致（连字符）。
    # 不满足的话，"对比不同实例的日志"这个核心排查动作根本做不了。
    if ftype == "leader_election_split_brain":
        if not cfg.get("stable_pod_names"):
            cfg["stable_pod_names"] = True
        holder = str(cfg.get("lease_holder") or "")
        if holder and "_" in holder:
            # order-processor_0 -> order-processor-0
            # holderIdentity 在真实集群里就是持有者的 Pod 名，
            # 分隔符必须与 Pod 名一致，玩家才对得上。
            #
            # 关卡可以用 lease_holder_format: keep 保留原样，
            # 但那样渲染出来的名字会和 Pod 名对不上，除非关卡自己保证一致。
            if cfg.get("lease_holder_format", "pod_name") != "keep":
                cfg["lease_holder"] = re.sub(r"_(?=\d+$)", "-", holder)
        if not cfg.get("lease_holder"):
            cfg["lease_holder"] = "%s-0" % (cfg.get("target_deployment") or "app")
        if not cfg.get("leader_instances"):
            # 默认：序号 0 是失去租约的旧 leader，序号 1、2 因脑裂也自称 leader
            cfg["leader_instances"] = [1, 2]
    # ---- 单位归一化 --------------------------------------------------
    # request_limit_* 是关卡里写给作者看的，习惯用 kubectl 的写法
    # （"500m"、"2"、""1Gi""）。这里统一换算成引擎内部使用的单位：
    # cpu -> 毫核，memory -> 字节。之后所有比较都用同一单位，
    # 不会再出现"500m <= 2"这种量纲不一致的判断。
    cfg["request_limit_cpu"] = _normalize_cpu_limit(cfg.get("request_limit_cpu"))
    cfg["request_limit_memory"] = _normalize_memory_limit(cfg.get("request_limit_memory"))
    return cfg


def _normalize_cpu_limit(value: Any) -> Optional[int]:
    """把 cpu 上限归一化成毫核数。

    "500m" -> 500, "2" -> 2000, 500 -> 500000。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(float(value) * 1000)
    text = str(value).strip()
    if not text:
        return None
    return _parse_cpu(text)


def _normalize_memory_limit(value: Any) -> Optional[int]:
    """把内存上限归一化成字节数。

    "1Gi" -> 1073741824, "512Mi" -> 536870912。
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    return _parse_memory(text)


def _fault_applies_to_pod(cfg: Dict[str, Any], pod: Dict[str, Any]) -> bool:
    """判断故障是否作用于某个 Pod。"""
    target = cfg.get("target_pod") or ""
    if target:
        return pod.get("metadata", {}).get("name") == target
    dep = cfg.get("target_deployment") or ""
    if dep:
        owner = pod.get("metadata", {}).get("ownerDeployment") or ""
        if owner == dep:
            return True
        # Deployment 的 ReplicaSet 派生 Pod
        labels = pod.get("metadata", {}).get("labels", {})
        return labels.get("app") == dep
    return True


def _fault_applies_to_container(cfg: Dict[str, Any], container_name: str) -> bool:
    target = cfg.get("target_container") or ""
    if target:
        return container_name == target
    return True


def pod_phase_for(cfg: Dict[str, Any], pod: Dict[str, Any]) -> str:
    """推导 Pod 的 phase。"""
    if cfg.get("type") == "none":
        return "Running"
    if not _fault_applies_to_pod(cfg, pod):
        return "Running"
    ftype = cfg["type"]
    if ftype in ("pending_unschedulable", "pending_insufficient_cpu",
                 "pending_insufficient_memory", "pending_pvc_pending", "quota_exceeded"):
        return "Pending"
    if ftype == "node_not_ready":
        return "Pending"
    if ftype == "affinity_unsatisfiable":
        # 亲和性冲突也是调度不上，Pod 必然停在 Pending。
        # 不归到 Pending 的话，玩家会看到 Pod 全是 Running 1/1，
        # 与事件里的 FailedScheduling 自相矛盾。
        return "Pending"
    return "Running"


def container_state_for(cfg: Dict[str, Any], pod: Dict[str, Any],
                        container: Dict[str, Any]) -> Dict[str, Any]:
    """推导单个容器的 state / lastState / restartCount。

    返回 {"state": {...}, "lastState": {...}, "restartCount": int, "ready": bool}
    """
    cname = container.get("name", "")
    name = pod.get("metadata", {}).get("name", "")
    image = container.get("image", "")
    if cfg.get("type") == "none":
        return {
            "state": {"running": {"startedAt": now_stamp(-3600)}},
            "lastState": {},
            "restartCount": 0,
            "ready": True,
        }
    applies = _fault_applies_to_pod(cfg, pod) and _fault_applies_to_container(cfg, cname)
    ftype = cfg["type"]

    idle = {
        "state": {"running": {"startedAt": now_stamp(-3600)}},
        "lastState": {},
        "restartCount": 0,
        "ready": True,
    }

    if not applies:
        return idle

    if ftype == "leader_election_split_brain":
        # 脑裂故障的集群层是**完全健康**的：Pod Running、READY 1/1、RESTARTS 0。
        # 这正是这一类故障的教学价值——集群层没有任何异常信号，
        # 唯一可观测的异常在 Lease 对象与业务层。
        # 所以这里刻意返回 idle（健康态），不能顺带加一个探针失败或事件，
        # 否则会把玩家的排查方向从协调层引到容器层。
        return idle

    if ftype == "image_pull_backoff":
        bad = cfg.get("bad_image") or ""
        if bad and bad not in image:
            return idle
        return {
            "state": {
                "waiting": {
                    "reason": "ImagePullBackOff",
                    "message": cfg.get("message")
                    or ("Back-off pulling image %s" % image),
                }
            },
            "lastState": {},
            "restartCount": 0,
            "ready": False,
        }

    # 挂载类故障：ConfigMap / Secret 不存在时容器起不来，
    # 停在 ContainerCreating，Pod 也随之不就绪、Service 端点为空。
    if ftype in ("configmap_missing", "secret_missing"):
        kind = "configmap" if ftype == "configmap_missing" else "secret"
        want = (cfg.get("target_configmap") if ftype == "configmap_missing"
                else cfg.get("target_secret")) or "app-config"
        vol = cfg.get("volume_name") or kind
        return {
            "state": {
                "waiting": {
                    "reason": "ContainerCreating",
                    "message": "MountVolume.SetUp failed for volume \"%s\" : %s \"%s\" not found"
                               % (vol, kind, want),
                }
            },
            "lastState": {},
            "restartCount": 0,
            "ready": False,
        }

    # Service 无后端：Pod 本身健康，但不被 Service 选中为后端。
    # 症状落在 Service 端点为空、请求 503，而不是 Pod 不健康。
    if ftype == "service_no_endpoints":
        return idle

    if ftype == "crash_loop_backoff":
        exit_code = int(cfg.get("exit_code", 1))
        return {
            "state": {
                "waiting": {
                    "reason": "CrashLoopBackOff",
                    "message": cfg.get("message")
                    or ("back-off 5m0s restarting failed container=%s pod=%s" % (cname, name)),
                }
            },
            "lastState": {
                "terminated": {
                    "exitCode": exit_code,
                    "reason": "Error",
                    "startedAt": now_stamp(-600),
                    "finishedAt": now_stamp(-590),
                }
            },
            "restartCount": int(cfg.get("restart_count", 6)),
            "ready": False,
        }

    if ftype == "oom_killed":
        return {
            "state": {
                "waiting": {
                    "reason": "CrashLoopBackOff",
                    "message": cfg.get("message")
                    or ("back-off 5m0s restarting failed container=%s pod=%s" % (cname, name)),
                }
            },
            "lastState": {
                "terminated": {
                    "exitCode": 137,
                    "reason": "OOMKilled",
                    "startedAt": now_stamp(-300),
                    "finishedAt": now_stamp(-290),
                }
            },
            "restartCount": int(cfg.get("restart_count", 4)),
            "ready": False,
        }

    if ftype in ("readiness_probe_failure", "liveness_probe_failure"):
        reason = "CrashLoopBackOff" if ftype == "liveness_probe_failure" else "Running"
        state: Dict[str, Any]
        if reason == "CrashLoopBackOff":
            state = {
                "waiting": {
                    "reason": "CrashLoopBackOff",
                    "message": cfg.get("message")
                    or ("back-off 5m0s restarting failed container=%s pod=%s" % (cname, name)),
                }
            }
            last = {
                "terminated": {
                    # 探针失败时 kubelet 发的是 SIGTERM，退出码 143（128+15）。
                    # 写成 1 会把"被探针杀掉"与"应用自己崩溃"混为一谈，
                    # 而这两者的排查路径完全不同。
                    "exitCode": int(cfg.get("exit_code", 143) or 143)
                    if ftype == "liveness_probe_failure" else 1,
                    "reason": "Error",
                    "startedAt": now_stamp(-420),
                    "finishedAt": now_stamp(-410),
                }
            }
            restarts = int(cfg.get("restart_count", 3))
        else:
            state = {"running": {"startedAt": now_stamp(-900)}}
            last = {}
            restarts = 0
        return {
            "state": state,
            "lastState": last,
            "restartCount": restarts,
            "ready": False,
        }

    if ftype == "dns_failure":
        return {
            "state": {
                "waiting": {
                    "reason": "CrashLoopBackOff",
                    "message": cfg.get("message")
                    or ("back-off 5m0s restarting failed container=%s pod=%s" % (cname, name)),
                }
            },
            "lastState": {
                "terminated": {
                    "exitCode": 2,
                    "reason": "Error",
                    "startedAt": now_stamp(-180),
                    "finishedAt": now_stamp(-175),
                }
            },
            "restartCount": int(cfg.get("restart_count", 5)),
            "ready": False,
        }

    # Pending 类故障：容器还没启动。调度失败的具体措辞在 Conditions 与 Events 里，
    # 容器状态本身只是 ContainerCreating（未创建），不带挂载阶段的 not found 消息。
    if pod_phase_for(cfg, pod) == "Pending":
        state = {"waiting": {"reason": "ContainerCreating", "message": ""}}
        return {"state": state, "lastState": {}, "restartCount": 0, "ready": False}

    return idle


def pod_status_text(cfg: Dict[str, Any], pod: Dict[str, Any]) -> Dict[str, Any]:
    """推导 Pod 的 status 段落。"""
    phase = pod_phase_for(cfg, pod)
    containers = pod.get("spec", {}).get("containers", [])
    statuses = []
    for c in containers:
        sim = container_state_for(cfg, pod, c)
        statuses.append(
            {
                "name": c.get("name", ""),
                "image": c.get("image", ""),
                "ready": sim["ready"],
                "restartCount": sim["restartCount"],
                "state": sim["state"],
                "lastState": sim["lastState"],
            }
        )
    ready_count = sum(1 for s in statuses if s["ready"])
    total = len(statuses) or 1

    status: Dict[str, Any] = {
        "phase": phase,
        "podIP": "",
        "hostIP": "",
        "conditions": [],
        "containerStatuses": statuses,
        "readyCount": ready_count,
        "totalCount": total,
    }

    if phase == "Pending":
        reason = "Unschedulable"
        message = "0/3 nodes are available: 3 Insufficient cpu."
        if cfg["type"] == "pending_insufficient_memory":
            message = "0/3 nodes are available: 3 Insufficient memory."
        elif cfg["type"] == "pending_pvc_pending":
            # 真实调度器条件 reason 是 Unschedulable，措辞是 unbound immediate
            # PersistentVolumeClaims；PVCNotBound 是自造 reason（审计 E6/L09）。
            message = "0/3 nodes are available: 3 pod has unbound immediate PersistentVolumeClaims."
        elif cfg["type"] == "quota_exceeded":
            message = "0/3 nodes are available: 3 exceeded quota."
        elif cfg["type"] == "node_not_ready":
            reason = "NodeNotReady"
            message = "node(s) were not ready: %s" % (cfg.get("target_node") or "node-1")
        elif cfg["type"] == "pending_unschedulable":
            message = "0/3 nodes are available: 3 node(s) had untolerated taint {special: true}."
        if cfg.get("failed_scheduling_message"):
            message = cfg["failed_scheduling_message"]
        status["reason"] = reason
        status["message"] = message
        status["conditions"] = [
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": reason,
                "message": message,
                "lastTransitionTime": now_stamp(-120),
            },
            {
                "type": "Initialized",
                "status": "True",
                "lastTransitionTime": now_stamp(-130),
            },
            {
                "type": "Ready",
                "status": "False",
                "lastTransitionTime": now_stamp(-130),
            },
            {
                "type": "ContainersReady",
                "status": "False",
                "lastTransitionTime": now_stamp(-130),
            },
        ]
    else:
        status["podIP"] = "10.244.0.%d" % _ip_suffix(pod)
        status["hostIP"] = _node_ip(pod.get("spec", {}).get("nodeName", ""))
        ready_status = "True" if ready_count == total else "False"
        reason = ""
        message = ""
        if ready_count != total:
            reason = "ContainersNotReady"
            message = "containers with unready status: [%s]" % ", ".join(
                s["name"] for s in statuses if not s["ready"]
            )
        status["conditions"] = [
            {
                "type": "PodScheduled",
                "status": "True",
                "lastTransitionTime": now_stamp(-150),
            },
            {
                "type": "Initialized",
                "status": "True",
                "lastTransitionTime": now_stamp(-140),
            },
            {
                "type": "ContainersReady",
                "status": ready_status,
                "reason": reason,
                "message": message,
                "lastTransitionTime": now_stamp(-130),
            },
            {
                "type": "Ready",
                "status": ready_status,
                "reason": reason,
                "message": message,
                "lastTransitionTime": now_stamp(-130),
            },
        ]

    # Service 无后端时，把 Pod 标记为不参与 Service
    return status


def _ip_suffix(pod: Dict[str, Any]) -> int:
    """由 Pod 名派生一个稳定的 IP 后缀。"""
    name = pod.get("metadata", {}).get("name", "")
    h = 0
    for ch in name:
        h = (h * 31 + ord(ch)) % 200
    return 3 + h


def _node_ip(node_name: str) -> str:
    """由节点名派生稳定的 InternalIP（node-N -> 172.18.0.(N+1)）。"""
    m = re.search(r"(\d+)$", node_name or "")
    return "172.18.0.%d" % (int(m.group(1)) + 1) if m else "172.18.0.2"


def _cluster_node_names(cluster: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for ns_data in (cluster.get("namespaces", {}) or {}).values():
        for n in (ns_data.get("resources", {}).get("nodes", {}) or {}):
            if n not in names:
                names.append(n)
    return sorted(names)


def _all_node_names() -> List[str]:
    """从当前状态的所有命名空间收集节点名（节点是集群级对象）。"""
    names: List[str] = []
    for ns in list_namespaces():
        for n in (load_namespace(ns).get("resources", {}).get("nodes", {}) or {}):
            if n not in names:
                names.append(n)
    return sorted(names)


def _ensure_nodes(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """没有任何 Node 对象时补三个默认 Ready 节点。

    运行中的 Pod 必须绑定节点（审计 E1）：describe pod 的 Node 不能是 <none>，
    且 get nodes 要能列出这些节点，二者才一致。关卡自带 Node 清单时不覆盖。
    """
    if _cluster_node_names(cluster):
        return
    ns = cfg.get("namespace") or next(iter(cluster.get("namespaces", {})), DEFAULT_NAMESPACE)
    ns_data = cluster["namespaces"].setdefault(ns, {"namespace": ns, "resources": {}})
    nodes = ns_data.setdefault("resources", {}).setdefault("nodes", {})
    for i, name in enumerate(["node-1", "node-2", "node-3"]):
        nodes[name] = {
            "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name}},
            "spec": {},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "addresses": [{"type": "InternalIP", "address": _node_ip(name)}],
                "capacity": {"cpu": "8", "memory": "32Gi", "pods": "110"},
                "allocatable": {"cpu": "8", "memory": "32Gi", "pods": "110"},
            },
        }


def _assign_pod_nodes(ns_data: Dict[str, Any], cfg: Dict[str, Any],
                      node_names: List[str]) -> None:
    """给已调度（非 Pending）的 Pod 补 nodeName。Pending Pod 保持空。"""
    if not node_names:
        return
    for pod in (ns_data.get("resources", {}).get("pods", {}) or {}).values():
        if pod.get("spec", {}).get("nodeName"):
            continue
        if pod_phase_for(cfg, pod) == "Pending":
            continue
        name = pod.get("metadata", {}).get("name", "")
        h = sum(ord(c) for c in name)
        pod.setdefault("spec", {})["nodeName"] = node_names[h % len(node_names)]


# --------------------------------------------------------------------------
# 事件（events）模拟
# --------------------------------------------------------------------------

def build_events(cfg: Dict[str, Any], namespace: str,
                 pod: Optional[str] = None) -> List[Dict[str, Any]]:
    """根据故障类型生成事件列表。

    pod 指定时，事件的 involvedObject 指向该 Pod；否则用故障声明里的目标
    推导一个默认 Pod 名。
    """
    events: List[Dict[str, Any]] = []
    ftype = cfg["type"]
    if ftype == "none":
        return events
    if ftype in NEW_FAULT_TYPES:
        return new_faults.event_lines(cfg, pod or "", namespace)

    if ftype == "leader_election_split_brain":
        # 脑裂故障**不产生任何事件**。
        # 这是刻意的：协调类故障的集群层是健康的，
        # 事件流里出现任何 Unhealthy / Killing / FailedScheduling 都会把玩家
        # 带到"容器或节点有问题"的错误方向，而真正的成因在 Lease 续期上。
        # selftest 里有断言锁住这个契约。
        return events
    ns = namespace or cfg.get("namespace", DEFAULT_NAMESPACE)
    target_pod = cfg.get("target_pod") or ""
    target_dep = cfg.get("target_deployment") or ""

    def pod_name() -> str:
        if pod:
            return pod
        if target_pod:
            return target_pod
        if target_dep:
            return "%s-%s-x2k4p" % (target_dep, _pod_template_hash(target_dep))
        return "app-%s-x2k4p" % _pod_template_hash("app")

    def ev(name: str, reason: str, message: str, kind: str = "Normal",
           count: int = 1, age_min: int = 5) -> Dict[str, Any]:
        return {
            "metadata": {"name": name, "namespace": ns},
            "type": kind,
            "reason": reason,
            "message": message,
            "count": count,
            "firstTimestamp": now_stamp(-age_min * 60),
            "lastTimestamp": now_stamp(-age_min * 60),
            "source": "kubelet" if kind != "Normal" else "deployment-controller",
            "involvedObject": {"kind": "Pod", "name": pod_name(), "namespace": ns},
        }

    if ftype == "image_pull_backoff":
        events.append(ev("Failed", "Failed", "Failed to pull image \"%s\": rpc error: code = NotFound desc = failed to pull and unpack image"
                         % (cfg.get("bad_image") or "app:v2"), "Warning", 3))
        events.append(ev("BackOff", "BackOff", "Back-off pulling image \"%s\""
                         % (cfg.get("bad_image") or "app:v2"), "Warning", 6, 3))
        events.append(ev("Pulled", "Pulled", "Container image \"%s\" already present on machine"
                         % (cfg.get("bad_image") or "app:v2"), "Normal", 1, 12))
    elif ftype == "crash_loop_backoff":
        events.append(ev("BackOff", "BackOff",
                         "Back-off restarting failed container %s in pod %s"
                         % (cfg.get("target_container") or "app", pod_name()), "Warning", 12, 2))
        events.append(ev("Failed", "Failed",
                         "Error: application exited with exit code %s" % cfg.get("exit_code", 1),
                         "Warning", 12, 2))
        events.append(ev("Started", "Started", "Started container %s" % (cfg.get("target_container") or "app"),
                         "Normal", 12, 2))
    elif ftype == "oom_killed":
        events.append(ev("BackOff", "BackOff",
                         "Back-off restarting failed container %s in pod %s"
                         % (cfg.get("target_container") or "app", pod_name()), "Warning", 9, 2))
        events.append(ev("OOMKilling", "OOMKilling",
                         "Memory cgroup out of memory: Killed process 4213 (java) "
                         "total-vm:3216896kB, anon-rss:1638400kB, file-rss:0kB, shmem-rss:0kB",
                         "Warning", 9, 2))
        events.append(ev("Failed", "Failed", "Error: exit code 137", "Warning", 9, 2))
    elif ftype == "readiness_probe_failure":
        events.append(ev("Unhealthy", "Unhealthy",
                         "Readiness probe failed: HTTP probe failed with statuscode: 503", "Warning", 7, 1))
        events.append(ev("Started", "Started", "Started container %s" % (cfg.get("target_container") or "app"),
                         "Normal", 1, 20))
    elif ftype == "liveness_probe_failure":
        # 探针路径写错时应用仍在监听，探测返回 404（不是 connection refused）。
        # 真实 kubelet 措辞是 HTTP probe failed with statuscode: 404（审计 C14/L06）。
        events.append(ev("Unhealthy", "Unhealthy",
                         "Liveness probe failed: HTTP probe failed with statuscode: 404",
                         "Warning", 8, 1))
        events.append(ev("Killing", "Killing", "Container %s failed liveness probe, will be restarted"
                         % (cfg.get("target_container") or "app"), "Warning", 8, 1))
    elif ftype == "pending_unschedulable":
        msg = cfg.get("failed_scheduling_message") or (
            "0/3 nodes are available: 3 node(s) had untolerated taint {special: true}.")
        events.append(ev("FailedScheduling", "FailedScheduling", msg, "Warning", 30, 25))
    elif ftype == "pending_insufficient_cpu":
        events.append(ev("FailedScheduling", "FailedScheduling",
                         "0/3 nodes are available: 3 Insufficient cpu. " + cfg.get("message", ""),
                         "Warning", 30, 25))
    elif ftype == "pending_insufficient_memory":
        events.append(ev("FailedScheduling", "FailedScheduling",
                         "0/3 nodes are available: 3 Insufficient memory. " + cfg.get("message", ""),
                         "Warning", 30, 25))
    elif ftype == "pending_pvc_pending":
        # 真实调度器卷绑定轮的措辞是 unbound immediate PersistentVolumeClaims，
        # 不是 "persistentvolumeclaim not found"（后者是 kubelet 挂载阶段，审计 L09）。
        msg = cfg.get("failed_scheduling_message") or (
            "0/3 nodes are available: 3 pod has unbound immediate PersistentVolumeClaims.")
        events.append(ev("FailedScheduling", "FailedScheduling", msg, "Warning", 20, 30))
    elif ftype == "quota_exceeded":
        if cfg.get("quota_admission_blocked"):
            # 准入拒绝：Pod 不被创建，ReplicaSet 报 FailedCreate/exceeded quota。
            quota_name = cfg.get("quota_name") or "ecommerce-prod-quota"
            dep_name = cfg.get("target_deployment") or "app"
            rs_name = "%s-%s" % (dep_name, _pod_template_hash(dep_name))
            msg = ("Error creating: pods \"%s-\" is forbidden: exceeded quota: %s, "
                   "requested: requests.cpu=%s, used: requests.cpu=%s, limited: requests.cpu=%s"
                   % (rs_name, quota_name, cfg.get("quota_requested_cpu", "500m"),
                      cfg.get("quota_used_cpu_display", "7"), cfg.get("quota_hard_cpu", "8")))
            events.append(ev("FailedCreate", "FailedCreate", msg, "Warning", 15, 20))
            events[-1]["involvedObject"] = {"kind": "ReplicaSet", "name": rs_name, "namespace": ns}
            events[-1]["source"] = "replicaset-controller"
        else:
            events.append(ev("FailedScheduling", "FailedScheduling",
                             "0/3 nodes are available: 3 exceeded quota. " + cfg.get("message", ""),
                             "Warning", 15, 20))
    elif ftype == "node_not_ready":
        node = cfg.get("target_node") or "node-1"
        events.append(ev("NodeNotReady", "NodeNotReady",
                         "Node %s status is now: NodeNotReady" % node, "Warning", 45, 40))
    elif ftype == "service_no_endpoints":
        # 真实上游对"selector 选不中 Pod / 端点为空"不发任何 Event——
        # 端点控制器只是安静地什么都不做（这正是 L03 的教学点）。
        # 早前自造 NoEndpoints 事件并被关卡当成真实判据（审计 E6/L03），移除。
        pass
    elif ftype == "configmap_missing":
        vol = cfg.get("volume_name") or "config"
        events.append(ev("FailedMount", "FailedMount",
                         "MountVolume.SetUp failed for volume \"%s\" : configmap \"%s\" not found"
                         % (vol, cfg.get("target_configmap") or "app-config"), "Warning", 10, 15))
    elif ftype == "secret_missing":
        vol = cfg.get("volume_name") or "secret"
        events.append(ev("FailedMount", "FailedMount",
                         "MountVolume.SetUp failed for volume \"%s\" : secret \"%s\" not found"
                         % (vol, cfg.get("target_secret") or "app-secret"), "Warning", 10, 15))
    elif ftype == "wrong_port":
        # kubelet 探针直连 Pod IP，从不经过 Service；targetPort 错配不可能
        # 导致 readiness 探针失败。移除自造的 Unhealthy readiness 事件（审计 C15）。
        pass
    elif ftype == "dns_failure":
        # DNS 解析失败表现为 CrashLoopBackOff：容器起来→解析失败→退出→重启→退避。
        # 真实现场与 crash_loop_backoff 一样是 BackOff/Failed/Started 三件套，
        # 只是 Failed 的消息是解析错误而不是通用退出码（参照 L01 三件套）。
        events.append(ev("BackOff", "BackOff",
                         "Back-off restarting failed container %s in pod %s"
                         % (cfg.get("target_container") or "app", pod_name()), "Warning", 6, 2))
        events.append(ev("Failed", "Failed",
                         "Error: failed to resolve upstream address (lookup %s: no such host)"
                         % (cfg.get("dns_lookup_name") or "db.default.svc.cluster.local"),
                         "Warning", 6, 3))
        events.append(ev("Started", "Started",
                         "Started container %s" % (cfg.get("target_container") or "app"),
                         "Normal", 6, 2))
    return events


# --------------------------------------------------------------------------
# 日志模拟
# --------------------------------------------------------------------------

def _leader_election_log_lines(cfg: Dict[str, Any], pod_name: str,
                               pod: Dict[str, Any]) -> List[str]:
    """生成 leader election 场景的容器日志。

    正常实例：尝试获取租约、没拿到、继续等待。
    leader 实例：尝试获取租约、拿到、开始消费订单。

    脑裂的表现是**有多个实例拿到了 leader**，而且它们消费的是同一批订单。
    """
    lease_name = cfg.get("target_lease") or cfg.get("lease_name") or "leader-election-lease"
    topic = cfg.get("consumer_topic") or "order-events"
    batch = cfg.get("duplicate_batch") or "2026-12-08-batch-0071"

    # 判断当前 Pod 是不是"脑裂的那个 leader"：
    # 优先用故障配置里的 leader_instances（实例序号），
    # 没配的话退化为按 Pod 名后缀判断（order-processor-1、-2 这类）。
    leaders = cfg.get("leader_instances")
    if leaders:
        instance = _instance_index(pod_name)
        is_leader = instance in [int(i) for i in leaders]
    else:
        is_leader = pod_name not in _non_leader_pods(cfg, pod)

    lines: List[str] = []
    lines.append("[%s] INFO  attempting to acquire lease %s" % (now_stamp(-900), lease_name))
    if is_leader:
        lines.append("[%s] INFO  acquired leadership of lease %s" % (now_stamp(-898), lease_name))
        lines.append("[%s] INFO  starting to consume orders from topic %s" % (now_stamp(-895), topic))
        lines.append("[%s] INFO  consumed order batch %s" % (now_stamp(-880), batch))
        lines.append("[%s] INFO  triggering payment deduction for batch %s" % (now_stamp(-875), batch))
    else:
        lines.append("[%s] INFO  lease %s is held by another instance, waiting" % (now_stamp(-897), lease_name))
        lines.append("[%s] INFO  standby, waiting for leadership handover" % now_stamp(-890))
    return lines


def _instance_index(pod_name: str) -> int:
    """从 order-processor-2 这样的 Pod 名里取实例序号。"""
    m = re.search(r"-(\d+)$", pod_name or "")
    if not m:
        return -1
    return int(m.group(1))


def _non_leader_pods(cfg: Dict[str, Any], pod: Dict[str, Any]) -> List[str]:
    """没拿到 leader 的 Pod 名列表。

    没配 leader_instances 时，默认只有序号 0 的实例是"曾经合法的 leader"，
    它在事故后失去了租约；序号 1、2 因为脑裂也宣称自己是 leader。
    """
    holder = cfg.get("lease_holder") or ""
    if holder:
        return [holder]
    return []


_SERVICE_REQUEST_PATHS = {
    "order-service": "/api/orders",
    "checkout-service": "/api/checkout/submit",
    "payment-service": "/api/payment/callback",
    "product-page-service": "/api/product/detail",
    "inventory-service": "/api/inventory/query",
    "order-processor": "/api/orders/process",
    "nginx-gateway": "/api/gateway/route",
}


def _request_path(pod: Dict[str, Any]) -> str:
    """按服务名给出贴合的业务请求路径（审计 E5：checkout 不该打 /api/orders）。"""
    meta = pod.get("metadata", {}) or {}
    app = (meta.get("labels", {}) or {}).get("app") or meta.get("ownerDeployment") or ""
    return _SERVICE_REQUEST_PATHS.get(app, "/")


def _business_lines(pod: Dict[str, Any], count: int, start: int,
                    port: int = 8080) -> List[str]:
    """统一格式的健康业务日志：一行启动 + 若干请求处理行，全部带时间戳与级别。"""
    path = _request_path(pod)
    out = ["[%s] INFO  app started, listening on port %d" % (now_stamp(start), port)]
    for i in range(max(count - 1, 1)):
        out.append("[%s] INFO  request handled GET %s 200 in %dms"
                   % (now_stamp(start + 1 + i), path, 12 + i))
    return out


def build_logs(cfg: Dict[str, Any], pod: Dict[str, Any], container: Dict[str, Any],
               previous: bool = False) -> str:
    """生成容器日志文本。"""
    ftype = cfg["type"]
    name = pod.get("metadata", {}).get("name", "")
    cname = container.get("name", "")
    lines: List[str] = []
    count = int(cfg.get("log_lines", 20))

    if not _fault_applies_to_pod(cfg, pod) or not _fault_applies_to_container(cfg, cname):
        return "\n".join(_business_lines(pod, count, -300))

    # 新增故障类型有各自的日志形态（超时、握手失败、优雅停机被打断）。
    # 早前只接了事件没接日志，导致这些类型的容器日志一律是默认的
    # "request handled 200"，诊断证据拿不到。
    if ftype in NEW_FAULT_TYPES:
        custom = new_faults.log_lines(cfg, name)
        if custom:
            return "\n".join(custom)

    if ftype == "image_pull_backoff":
        # 容器根本没起来，日志为空（真实行为）
        return ""

    if ftype == "crash_loop_backoff":
        # 默认错误行是"连数据库被拒 + 空指针"（L01 缺 DATABASE_URL）；
        # 关卡可用 crash_error_lines 覆盖成贴合自身根因的错误（L11 缺新配置）。
        err_lines = cfg.get("crash_error_lines") or [
            "ERROR Failed to connect to database: connection refused",
            "ERROR NullPointerException at com.shop.App.main(App.java:42)",
        ]
        if previous:
            for i in range(min(count, 6)):
                lines.append("[%s] INFO  starting app, config loaded" % now_stamp(-120 + i))
            for j, msg in enumerate(err_lines):
                lines.append("[%s] %s" % (now_stamp(-115 + j), msg))
            return "\n".join(lines)
        for i in range(min(count, 8)):
            lines.append("[%s] INFO  starting app, config loaded" % now_stamp(-60 + i))
        for j, msg in enumerate(err_lines):
            lines.append("[%s] %s" % (now_stamp(-55 + j), msg))
        lines.append("[%s] INFO  shutting down" % now_stamp(-53 + len(err_lines)))
        return "\n".join(lines)

    if ftype == "oom_killed":
        # cgroup 超限是内核直接 SIGKILL，JVM 没机会抛 OutOfMemoryError，
        # 日志里只有正常业务记录然后戛然而止（审计 C14：不能出现 Java heap OOM）。
        return "\n".join(_business_lines(pod, count, -300 if previous else -120))

    if ftype == "readiness_probe_failure":
        lines.append("[%s] INFO  app started, listening on 8080" % now_stamp(-600))
        lines.append("[%s] WARN  readiness check failed: dependency 'db' not ready" % now_stamp(-590))
        lines.append("[%s] WARN  readiness check failed: dependency 'db' not ready" % now_stamp(-580))
        lines.append("[%s] INFO  /healthz returned 503" % now_stamp(-575))
        return "\n".join(lines)

    if ftype == "liveness_probe_failure":
        # 探针路径写错杀的是健康应用：日志全是正常启动与业务请求，
        # 没有异常堆栈（审计 C14：previous 不能出现"主线程卡死/healthz 超时"）。
        return "\n".join(_business_lines(pod, count, -700 if previous else -300))

    if ftype == "dns_failure":
        lookup = cfg.get("dns_lookup_name") or "db.default.svc.cluster.local"
        fallback = cfg.get("dns_fallback_resolver") or ""
        lines.append("[%s] INFO  resolving upstream %s" % (now_stamp(-240), lookup))
        if fallback:
            lines.append("[%s] WARN  DNS_RESOLVER_CONF not set, falling back to resolver %s"
                         % (now_stamp(-238), fallback))
        lines.append("[%s] ERROR failed to resolve upstream address (lookup %s: no such host)"
                     % (now_stamp(-235), lookup))
        lines.append("[%s] ERROR retrying in 5s" % now_stamp(-234))
        return "\n".join(lines)

    if ftype in ("configmap_missing", "secret_missing"):
        # 容器从未创建（卡在 ContainerCreating 的 FailedMount），没有任何日志。
        # 真实集群里 kubectl logs 会报 container is waiting to start（见 cmd_logs），
        # 这里返回空，不再渲染历史业务日志把玩家带偏（L05）。
        return ""

    if ftype in ("pending_unschedulable", "pending_insufficient_cpu",
                 "pending_insufficient_memory", "pending_pvc_pending", "quota_exceeded"):
        return ""

    if ftype == "wrong_port":
        # 容器在 9090 上正常监听并处理请求；应用无从知道 Service 的 targetPort，
        # 日志里不该出现"service expects port 8080"这种全知视角（审计 C15/E5）。
        return "\n".join(_business_lines(pod, count, -400, port=9090))

    if ftype == "leader_election_split_brain":
        # 脑裂故障的日志是这一关**唯一**能看出异常的观察点：
        # 集群层全绿（Pod 健康、事件干净、端点正常），
        # 异常只落在业务日志里——两个实例都打印了接管 leader 的记录。
        #
        # 日志要能区分三件事：
        #   1. 谁尝试获取租约（每个实例都有这行）
        #   2. 谁宣称自己拿到了 leader（只有脑裂的那几个实例有）
        #   3. 两个 leader 消费了**同一批**订单（批次号相同）
        # 第 3 点尤其有用：批次号一样直接说明处理的是同一批订单，
        # 玩家不需要自己推理"重复扣款"是怎么发生的。
        return "\n".join(_leader_election_log_lines(cfg, name, pod))

    if ftype == "service_no_endpoints":
        # Pod 本身健康，正常处理业务请求；问题在 Service 选不中它。
        return "\n".join(_business_lines(pod, count, -500))

    # 默认健康
    return "\n".join(_business_lines(pod, count, -600))


# --------------------------------------------------------------------------
# 集群构建
# --------------------------------------------------------------------------

def build_cluster(manifests: List[Dict[str, Any]], fault: Dict[str, Any],
                  namespaces: Optional[List[str]] = None) -> Dict[str, Any]:
    """根据 manifest 列表和 fault 构建整个集群状态。

    返回 {"namespaces": {ns: ns_data}, "meta": {...}}
    """
    cfg = fault_config(fault)
    ns_namespaces: List[str] = list(namespaces or [])
    cluster: Dict[str, Any] = {"namespaces": {}, "meta": {"fault": cfg, "namespaces": ns_namespaces}}

    default_ns = cfg.get("namespace", DEFAULT_NAMESPACE)

    for manifest in manifests:
        kind = str(manifest.get("kind", "")).strip()
        if not kind:
            continue
        api = str(manifest.get("apiVersion", "v1")).strip()
        metadata = manifest.get("metadata") or {}
        name = str(metadata.get("name", "")).strip()
        namespace = str(metadata.get("namespace") or default_ns)
        if namespace not in ns_namespaces:
            ns_namespaces.append(namespace)
        ns_data = cluster["namespaces"].setdefault(
            namespace, {"namespace": namespace, "resources": {}}
        )
        _materialize(cluster, ns_data, kind, api, name, manifest, cfg)

    # 所有 manifest 都物化完之后，再注入需要"看到全部资源"才能判断的故障。
    #
    # service_no_endpoints 就属于这一类：它要判断 Service 的 selector 能不能
    # 选到 Pod，而 Pod 是 Deployment 在物化时才派生出来的。放在物化过程中做，
    # Service 先于 Deployment 被处理时还看不到 Pod，会误判成"selector 本来
    # 就选不中"，把作者在 manifest 里刻意设计的故障点覆盖掉。
    for namespace in list(cluster["namespaces"].keys()):
        _inject_service_fault(cluster["namespaces"][namespace], cfg)
    _inject_node_taint(cluster, cfg)
    _inject_lease_fault(cluster, cfg)
    _inject_quota_fault(cluster, cfg)
    _derive_fault_volume(cluster, cfg)
    _ensure_nodes(cluster, cfg)
    node_names = _cluster_node_names(cluster)

    # 事件与 Endpoints 是派生产物
    for namespace in list(cluster["namespaces"].keys()):
        ns_data = cluster["namespaces"][namespace]
        _assign_pod_nodes(ns_data, cfg, node_names)
        emap: Dict[str, Any] = {}
        pods = ns_data.get("resources", {}).get("pods", {})
        # 事件是按 Pod 生成的：每个受影响的副本各有一份。
        # 没有匹配 Pod 时，只有当命名空间里确实有工作负载（Deployment/RS/StatefulSet）
        # 才退化成一条 cluster 级事件——配额准入拒绝（Pod 没被创建、RS 报 FailedCreate）
        # 就属于这种。纯辅助对象（内联 ConfigMap/StorageClass）的构建里没有工作负载，
        # 不该凭空生成一条 cluster 事件，否则合并进主集群后会多出一条重复事件。
        res = ns_data.get("resources", {})
        has_workload = bool(pods or res.get("deployments") or res.get("statefulsets")
                            or res.get("replicasets"))
        event_pods = [p for p in pods.values() if _fault_applies_to_pod(cfg, p)]
        if not event_pods and has_workload:
            event_pods = [None]
        for pod_obj in event_pods:
            pod_name = pod_obj["metadata"]["name"] if pod_obj else None
            for e in build_events(cfg, namespace, pod=pod_name):
                # key 必须唯一：同一对象上 reason 相同的多条事件要都留下。
                # HPA 抖动的"扩容"与"缩容"两条都是 ScalingReplicaSet，
                # 用 (对象, reason) 做 key 会互相覆盖，玩家只看得到后一条。
                key = "%s.%s" % (pod_name or "cluster", e["reason"])
                if key in emap:
                    n = 2
                    while "%s#%d" % (key, n) in emap:
                        n += 1
                    key = "%s#%d" % (key, n)
                emap[key] = e
        if emap:
            ns_data.setdefault("resources", {})["events"] = emap
        _sync_endpoints(cluster, ns_data, cfg)
        _sync_deployments(cluster, ns_data, cfg)

    cluster["meta"]["namespaces"] = ns_namespaces
    _apply_object_ages(cluster, cfg)
    _seed_revision_history(cluster, cfg)
    return cluster


def _revision_key(ns: str, dep_name: str) -> str:
    return "%s/%s" % (ns, dep_name)


def _template_fingerprint(template: Dict[str, Any]) -> str:
    """模板的确定性指纹，用于判断模板是否变化（要不要新增 revision）。"""
    return json.dumps(template or {}, ensure_ascii=False, sort_keys=True)


def _seed_revision_history(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """按模板变更历史种下 Deployment 的 revision 记录。

    真实 rollout history 读的是带 deployment.kubernetes.io/revision 注解的
    ReplicaSet 列表。模拟器把这份历史存在 meta（不污染对象本身的 get/describe
    输出），渲染时按 revision 升序列出。声明了 previous_image 的关卡（L10）
    种两条：rev1=旧镜像模板、rev2=当前模板，玩家能看到本次发布与前一版本。
    """
    history: Dict[str, Any] = cluster["meta"].setdefault("revision_history", {})
    previous_image = cfg.get("previous_image") or ""
    target_dep = cfg.get("target_deployment") or ""
    for ns, ns_data in cluster.get("namespaces", {}).items():
        for dep_name, dep in (ns_data.get("resources", {}).get("deployments", {}) or {}).items():
            template = (dep.get("spec", {}) or {}).get("template", {}) or {}
            change_cause = ((dep.get("metadata", {}) or {}).get("annotations", {}) or {}).get(
                "kubernetes.io/change-cause", "") or "<none>"
            entries: List[Dict[str, Any]] = []
            if previous_image and dep_name == target_dep:
                old_template = json.loads(_template_fingerprint(template))
                for c in (old_template.get("spec", {}) or {}).get("containers", []) or []:
                    c["image"] = previous_image
                entries.append({"revision": 1, "change_cause": "<none>",
                                "template": old_template})
                entries.append({"revision": 2, "change_cause": change_cause,
                                "template": json.loads(_template_fingerprint(template))})
            else:
                entries.append({"revision": 1, "change_cause": change_cause,
                                "template": json.loads(_template_fingerprint(template))})
            history[_revision_key(ns, dep_name)] = entries


def _record_template_revisions(ns_data: Dict[str, Any], ns: str) -> None:
    """模板变更后追加 revision（set image / set env / patch / apply 都会触发）。

    只有模板真的变了才新增一条，副本数变化不算模板变更。
    """
    meta = load_meta()
    history = meta.setdefault("revision_history", {})
    changed = False
    for dep_name, dep in (ns_data.get("resources", {}).get("deployments", {}) or {}).items():
        key = _revision_key(ns, dep_name)
        template = (dep.get("spec", {}) or {}).get("template", {}) or {}
        fp = _template_fingerprint(template)
        entries = history.get(key) or []
        if entries and _template_fingerprint(entries[-1].get("template", {})) == fp:
            continue
        change_cause = ((dep.get("metadata", {}) or {}).get("annotations", {}) or {}).get(
            "kubernetes.io/change-cause", "") or "<none>"
        rev = (entries[-1]["revision"] + 1) if entries else 1
        entries.append({"revision": rev, "change_cause": change_cause,
                        "template": json.loads(fp)})
        history[key] = entries
        changed = True
    if changed:
        save_meta(meta)


def _apply_object_ages(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """按关卡声明的对象年龄设置 creationTimestamp（per-level AGE 覆盖）。

    默认所有对象 AGE 恒 12m（_age_of 的兜底）。时间线跨度长的关卡
    （如 L14 的 29 分钟事故）可以在 fault 段声明 object_ages，
    让对象年龄与叙事时间线一致：

        object_ages:
          networkpolicy/default-deny: 1440   # T+05 上线、T+29 交接 -> 24m
          pods-of/checkout-service: 1080     # T+11 滚动重建 -> 18m

    键是 "<kind>/<name>"（kind 用 kubectl 单数形式）；特殊键
    "pods-of/<deployment>" 把该 Deployment 名下的 Pod 与 ReplicaSet
    一起设龄（滚动更新重建的是 RS 与 Pod，Deployment 对象本身不变）。
    service 设龄时同名 endpoints 一并设龄。未声明的对象不受影响，
    其它关卡的 12m 期望保持不变。
    """
    ages = cfg.get("object_ages") or {}
    if not isinstance(ages, dict) or not ages:
        return
    for ns_data in cluster.get("namespaces", {}).values():
        res = ns_data.get("resources", {}) or {}
        for key, seconds in ages.items():
            try:
                seconds = int(seconds)
            except (TypeError, ValueError):
                continue
            kind, _, name = str(key).partition("/")
            if not name:
                continue
            stamp = now_stamp(-seconds)
            if kind == "pods-of":
                for pod in (res.get("pods", {}) or {}).values():
                    if (pod.get("metadata", {}) or {}).get("ownerDeployment") == name:
                        pod.setdefault("metadata", {})["creationTimestamp"] = stamp
                for rs_name, rs in (res.get("replicasets", {}) or {}).items():
                    if rs_name.startswith(name + "-"):
                        rs.setdefault("metadata", {})["creationTimestamp"] = stamp
                continue
            rkind = _kind_key(kind, "")
            obj = (res.get(rkind, {}) or {}).get(name)
            if obj is not None:
                obj.setdefault("metadata", {})["creationTimestamp"] = stamp
            if rkind == "services":
                ep = (res.get("endpoints", {}) or {}).get(name)
                if ep is not None:
                    ep.setdefault("metadata", {})["creationTimestamp"] = stamp


def _regenerate_events(ns_data: Dict[str, Any], cfg: Dict[str, Any],
                       namespace: str) -> None:
    """按当前故障配置重新生成命名空间里的事件。

    事件是派生产物：故障还在时才有 FailedScheduling / ErrImagePull 这类事件，
    故障清除后它们必须随之消失。少了这一步，玩家修好故障后
    kubectl get events 仍会看到旧事件，误判成"没修好"。
    """
    resources = ns_data.setdefault("resources", {})
    events = resources.get("events", {}) or {}
    # 先把旧事件清掉，再按当前故障重新生成
    events.clear()
    pods = resources.get("pods", {}) or {}
    event_pods = [p for p in pods.values() if _fault_applies_to_pod(cfg, p)] or [None]
    for pod_obj in event_pods:
        pod_name = pod_obj["metadata"]["name"] if pod_obj else None
        for e in build_events(cfg, namespace, pod=pod_name):
            # 事件 key 必须唯一。早前只用 (pod, reason) 做 key，
            # 于是同一个 Pod 上 reason 相同的多条事件会互相覆盖——
            # HPA 抖动的"扩容到 8"和"缩容到 2"两条都是 ScalingReplicaSet，
            # 结果只剩后一条，玩家看不到扩容记录。
            # 现在加上序号保证每条事件都在。
            key = "%s.%s" % (pod_name or "cluster", e["reason"])
            if key in events:
                n = 2
                while "%s#%d" % (key, n) in events:
                    n += 1
                key = "%s#%d" % (key, n)
            events[key] = e
    resources["events"] = events


def _materialize(cluster: Dict[str, Any], ns_data: Dict[str, Any], kind: str, api: str,
                 name: str, manifest: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """把一个 manifest 转成集群状态里的资源条目。"""
    res = ns_data.setdefault("resources", {})
    kind_key = _kind_key(kind, api)
    labels = dict((manifest.get("metadata") or {}).get("labels") or {})

    if kind == "Pod":
        pod = _build_pod(name, manifest, ns_data["namespace"], cfg, labels)
        res.setdefault("pods", {})[name] = pod
    elif kind in ("NetworkPolicy", "Ingress", "PodDisruptionBudget",
                  "HorizontalPodAutoscaler"):
        new_resources.materialize(cluster, ns_data, kind, api, name, manifest, cfg)
    elif kind == "StatefulSet":
        # StatefulSet 与 Deployment 的关键差别是**稳定标识**：
        # Pod 名字是 workload-0、workload-1……，重建后名字不变。
        # 有状态服务（数据库、缓存、消息队列）必须这样，
        # 否则"哪个实例是主"这类问题就没法表达。
        # 所以这里固定用 stable=True 生成有序名。
        dep = _build_deployment(name, manifest, ns_data["namespace"], cfg, labels)
        dep.setdefault("spec", {})["serviceName"] = (
            manifest.get("spec", {}) or {}).get("serviceName", name)
        # status 要跟着 Pod 实际状态走，否则表格里会出现
        # "0/3 ready" 但 Pod 全是 1/1 Running 的自相矛盾。
        dep.setdefault("status", {}).update({
            "replicas": int(manifest.get("spec", {}).get("replicas", 1)),
            "readyReplicas": int(manifest.get("spec", {}).get("replicas", 1)),
            "updatedReplicas": int(manifest.get("spec", {}).get("replicas", 1)),
            "availableReplicas": int(manifest.get("spec", {}).get("replicas", 1)),
        })
        res.setdefault("statefulsets", {})[name] = dep
        replicas = int(manifest.get("spec", {}).get("replicas", 1))
        for i in range(replicas):
            pod_name = _pod_name_for(name, i, True)
            pod = _build_pod(
                pod_name,
                {"metadata": {"name": pod_name},
                 "spec": (manifest.get("spec", {}) or {})
                 .get("template", {}).get("spec", {})},
                ns_data["namespace"], cfg, labels)
            pod["metadata"]["ownerDeployment"] = name
            pod["metadata"]["labels"]["controller-revision-hash"] = _pod_template_hash(name)
            res.setdefault("pods", {})[pod_name] = pod
    elif kind == "Deployment":
        dep = _build_deployment(name, manifest, ns_data["namespace"], cfg, labels)
        res.setdefault("deployments", {})[name] = dep
        # Deployment 自动派生 ReplicaSet 与 Pod
        rs_name = "%s-%s" % (name, _pod_template_hash(name))
        replicas = int(manifest.get("spec", {}).get("replicas", 1))
        rs_labels = dict(labels)
        rs_labels["pod-template-hash"] = _pod_template_hash(name)
        rs = {
            "metadata": {
                "name": rs_name,
                "namespace": ns_data["namespace"],
                "labels": rs_labels,
            },
            "spec": {"replicas": replicas},
            "status": {"replicas": replicas, "readyReplicas": replicas},
        }
        res.setdefault("replicasets", {})[rs_name] = rs
        for i in range(replicas):
            pod_name = _pod_name_for(name, i, bool(cfg.get("stable_pod_names")))
            # Deployment 的 Pod 模板在 spec.template.spec，这里取的是 Pod 的 spec，
            # 而不是 Deployment 自身的 spec（后者没有 containers 字段）。
            pod_template = ((manifest.get("spec") or {}).get("template") or {})
            pod_spec = pod_template.get("spec") or {}
            pod_manifest = {
                "metadata": {"name": pod_name, "labels": labels},
                "spec": pod_spec,
            }
            pod = _build_pod(pod_name, pod_manifest, ns_data["namespace"], cfg, labels)
            pod["metadata"]["ownerDeployment"] = name
            pod["metadata"]["labels"]["pod-template-hash"] = _pod_template_hash(name)
            res.setdefault("pods", {})[pod_name] = pod
    elif kind == "Service":
        svc = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
            },
            "spec": dict(manifest.get("spec", {}) or {}),
            "status": {"loadBalancer": {}},
        }
        res.setdefault("services", {})[name] = svc
    elif kind == "ConfigMap":
        cm = {
            "metadata": {"name": name, "namespace": ns_data["namespace"], "labels": labels},
            "data": manifest.get("data") or {},
            "binaryData": manifest.get("binaryData") or {},
        }
        res.setdefault("configmaps", {})[name] = cm
    elif kind == "Secret":
        secret = {
            "metadata": {"name": name, "namespace": ns_data["namespace"], "labels": labels},
            "type": manifest.get("type", "Opaque"),
            "data": manifest.get("data") or {},
            "stringData": manifest.get("stringData") or {},
        }
        res.setdefault("secrets", {})[name] = secret
    elif kind == "Lease":
        # Lease 是 leader election 的载体。它与其它资源的关键差别在于：
        # 它有自己的时间语义（leaseDurationSeconds / renewTime），
        # 脑裂故障的判据全在这个对象上。
        spec = manifest.get("spec", {}) or {}
        lease = {
            "metadata": {"name": name, "namespace": ns_data["namespace"], "labels": labels},
            "spec": {
                "holderIdentity": spec.get("holderIdentity", ""),
                "leaseDurationSeconds": int(spec.get("leaseDurationSeconds", 15) or 15),
                "acquireTime": spec.get("acquireTime", ""),
                "renewTime": spec.get("renewTime", ""),
                "leaseTransitions": int(spec.get("leaseTransitions", 0) or 0),
            },
        }
        res.setdefault("leases", {})[name] = lease
    elif kind == "PersistentVolumeClaim":
        pvc = {
            "metadata": {"name": name, "namespace": ns_data["namespace"], "labels": labels},
            "spec": manifest.get("spec", {}),
            "status": {"phase": "Bound"},
        }
        res.setdefault("pvc", {})[name] = pvc
    elif kind == "ResourceQuota":
        # 配额是命名空间级的准入控制对象。
        # 配额型故障（quota_exceeded）下 used 要显示已经触顶，
        # 这样玩家 kubectl get quota 时才能确认是配额卡住而不是节点资源不足。
        # 注意 used 必须小于 hard（用量小于上限），否则"放宽配额"这个修复动作
        # 会被判定成"还是触顶"，故障永远解不掉。
        spec = manifest.get("spec", {}) or {}
        hard = spec.get("hard", {}) or {}
        quota_name = name
        declared_used = spec.get("used") or {}
        if declared_used:
            # 清单显式声明了账本用量（常驻服务+批处理的背景账本），原样采用。
            used = {key: str(declared_used.get(key, "0")) for key in hard}
        elif cfg.get("type") == "quota_exceeded" and cfg.get("quota_used_cpu") is not None:
            used = {}
            for key in hard:
                if key == "requests.cpu":
                    used[key] = str(cfg.get("quota_used_cpu"))
                elif key == "requests.memory":
                    used[key] = str(cfg.get("quota_used_memory") or "0")
                elif key == "pods":
                    used[key] = str(cfg.get("quota_used_pods") or "0")
                else:
                    used[key] = "0"
        elif cfg.get("type") == "quota_exceeded":
            # 未声明账本时退化为上限的七成五（兼容旧合成用例）。
            used = {}
            for key, value in hard.items():
                if key == "pods":
                    used[key] = str(max(int(value or 0) - 1, 0))
                elif key.endswith("cpu"):
                    cores = float(str(value or "0").rstrip("m") or 0)
                    if str(value or "").endswith("m"):
                        cores = float(str(value)[:-1]) / 1000.0
                    used[key] = str(round(cores * 0.75, 3))
                else:
                    used[key] = value
        else:
            used = {key: "0" for key in hard}
        quota = {
            "metadata": {"name": quota_name, "namespace": ns_data["namespace"], "labels": labels},
            "spec": {"hard": hard, "used": used},
            "status": {"hard": hard, "used": used},
        }
        res.setdefault("resourcequotas", {})[quota_name] = quota
    elif kind == "Node":
        node = {
            "metadata": {"name": name, "labels": labels},
            "spec": manifest.get("spec", {}) or {"status": {"conditions": []}},
            "status": manifest.get("status", {})
            or {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        res.setdefault("nodes", {})[name] = node
    elif kind == "Namespace":
        res.setdefault("namespaces", {})[name] = {
            "metadata": {"name": name, "labels": labels},
            "status": {"phase": "Active"},
        }
    elif kind == "StorageClass":
        # StorageClass 的字段在顶层（provisioner/reclaimPolicy/...），不在 spec 下。
        # 它是集群级对象，与 Node 一样按命名空间桶存放、get 时跨命名空间聚合。
        annotations = dict((manifest.get("metadata") or {}).get("annotations") or {})
        sc = {
            "metadata": {"name": name, "labels": labels, "annotations": annotations},
            "provisioner": manifest.get("provisioner", "kubernetes.io/no-provisioner"),
            "reclaimPolicy": manifest.get("reclaimPolicy", "Delete"),
            "volumeBindingMode": manifest.get("volumeBindingMode", "Immediate"),
            "allowVolumeExpansion": bool(manifest.get("allowVolumeExpansion", False)),
            "parameters": dict(manifest.get("parameters") or {}),
            "mountOptions": list(manifest.get("mountOptions") or []),
        }
        res.setdefault("storageclasses", {})[name] = sc
    else:
        # 其它资源原样保存，get 时仍可列出
        res.setdefault(kind_key, {})[name] = {
            "metadata": {"name": name, "namespace": ns_data["namespace"], "labels": labels},
            "spec": manifest.get("spec", {}),
        }


def _kind_key(kind: str, api: str) -> str:
    """把 kind 映射到内部存储键。"""
    lower = kind.lower()
    if lower == "persistentvolumeclaim":
        return "pvc"
    if lower == "deployment":
        return "deployments"
    if lower == "statefulset":
        return "statefulsets"
    if lower == "networkpolicy":
        return "networkpolicies"
    if lower == "ingress":
        return "ingresses"
    if lower == "poddisruptionbudget":
        return "poddisruptionbudgets"
    if lower == "horizontalpodautoscaler":
        return "horizontalpodautoscalers"
    if lower == "service":
        return "services"
    if lower == "configmap":
        return "configmaps"
    if lower == "secret":
        return "secrets"
    if lower == "node":
        return "nodes"
    if lower == "namespace":
        return "namespaces"
    if lower == "replicaset":
        return "replicasets"
    if lower == "pod":
        return "pods"
    if lower == "endpoints":
        return "endpoints"
    if lower == "event":
        return "events"
    if lower == "storageclass":
        return "storageclasses"
    return lower + "s"


def _pod_template_hash(workload: str) -> str:
    """每个 Deployment/StatefulSet 独立的 pod-template-hash。

    真实集群里每个 ReplicaSet 的 hash 由 Pod 模板算出，互不相同；
    早前全集群共享 7c9d4f6b8，导致跨服务 Pod 后缀复用、describe 里
    所有 Deployment 的 RS 同名（审计 E4）。这里按工作负载名派生稳定 hash。

    兼容约束：selftest 与 levels_api 的 COMMON_CHOICES 冻结引用了
    web-7c9d4f6b8-* 与 checkout-service-7c9d4f6b8-*，这两个名字保留旧 hash，
    其余工作负载各得其所。二者不会出现在同一个集群里，不构成真实冲突。
    """
    legacy = {"web": "7c9d4f6b8", "checkout-service": "7c9d4f6b8"}
    if workload in legacy:
        return legacy[workload]
    import hashlib
    return hashlib.md5(("pod-template:" + workload).encode("utf-8")).hexdigest()[:9]


def _pod_suffix(index: int) -> str:
    """生成稳定的 Pod 后缀（模仿 ReplicaSet 随机后缀）。"""
    suffixes = ["x2k4p", "m9z7q", "b3v8t", "h7n2w", "r4c6y", "k1d9s"]
    return suffixes[index % len(suffixes)]


def _pod_name_for(workload: str, index: int, stable: bool = False) -> str:
    """生成 Pod 名。

    stable=True 时用 StatefulSet 风格的有序名（workload-0、workload-1……），
    否则用 ReplicaSet 风格的随机后缀名。

    区别不只是好看：StatefulSet 给每个实例一个**稳定标识**，同一个实例重建后
    名字不变。leader election 这类场景正是靠稳定标识区分实例的
    （holderIdentity 写的就是 Pod 名），所以这类关卡必须用有序名，
    否则玩家没法按名字分别观察各个实例，也写不出可复现的断言。
    """
    if stable:
        return "%s-%d" % (workload, index)
    return "%s-%s-%s" % (workload, _pod_template_hash(workload), _pod_suffix(index))


def _fill_pods(ns_data: Dict[str, Any], ns: str, dep: Dict[str, Any],
               cfg: Dict[str, Any], stable: Optional[bool] = None) -> None:
    """控制器 reconcile：把 Pod 补齐到 spec.replicas。

    删 Pod 之后控制器重建、scale 扩容，走的都是同一条收敛逻辑。
    名字按序号生成但**跳过已占用的名字**——删掉中间一个 Pod 再重建时，
    按 len(owned) 直接取名会撞上幸存 Pod 的名字，把幸存 Pod 覆盖掉。
    """
    name = dep["metadata"]["name"]
    # 配额准入正在拒绝目标 Pod 时不创建（RS 报 FailedCreate，Pod 不存在）。
    if (cfg.get("target_deployment") == name
            and _quota_admission_blocked(cfg, ns_data)):
        return
    pods = ns_data.setdefault("resources", {}).setdefault("pods", {})
    desired = int(dep["spec"].get("replicas", 1))
    owned = [p for p in pods.values()
             if p.get("metadata", {}).get("ownerDeployment") == name]
    template = dep["spec"]["template"]
    if stable is None:
        stable = bool(cfg.get("stable_pod_names"))
    i = 0
    while len(owned) < desired:
        pod_name = _pod_name_for(name, i, stable)
        i += 1
        if pod_name in pods:
            continue
        pod = _build_pod(
            pod_name,
            {"metadata": {"name": pod_name}, "spec": template.get("spec", {})},
            ns, cfg,
            dict((template.get("metadata") or {}).get("labels") or {}),
        )
        pod["metadata"]["ownerDeployment"] = name
        pod["metadata"]["labels"]["pod-template-hash"] = _pod_template_hash(name)
        # 重建/扩容出的新副本：creationTimestamp 归零，AGE 从 0s 起算。
        pod["metadata"]["creationTimestamp"] = now_stamp(0)
        pods[pod_name] = pod
        owned.append(pod)


def _build_pod(name: str, manifest: Dict[str, Any], namespace: str, cfg: Dict[str, Any],
               labels: Dict[str, str]) -> Dict[str, Any]:
    """构造一个 Pod 资源条目。

    与 _build_deployment 一样，容器配置整段保留，只补默认值。
    理由相同：探针、挂载、容忍这些字段本身就是某些故障的成因，
    丢掉它们会让 describe pod 看不到根因。
    """
    spec = manifest.get("spec", {}) or {}
    containers = []
    for c in spec.get("containers", []) or []:
        container = dict(c)  # 整段保留
        container.setdefault("name", "app")
        container.setdefault("image", "")
        container.setdefault("ports", [])
        container.setdefault("env", [])
        container.setdefault("resources", {})
        containers.append(container)
    pod_spec = dict(spec)
    pod_spec["containers"] = containers
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": dict(labels),
            "ownerDeployment": "",
            "creationTimestamp": now_stamp(-720),
        },
        "spec": pod_spec,
        "status": {},
    }


def _build_deployment(name: str, manifest: Dict[str, Any], namespace: str, cfg: Dict[str, Any],
                      labels: Dict[str, str]) -> Dict[str, Any]:
    """构造一个 Deployment 资源条目。

    容器与 Pod 模板的配置**整段保留**，只补上引擎自己需要的默认值。

    早先这里只挑了 name/image/ports/env/resources 五个字段，结果 manifest 里
    写的 livenessProbe、readinessProbe、volumes、volumeMounts、tolerations、
    nodeSelector 全部丢失。后果是：
      - describe deployment 里看不到探针配置，玩家无法从"路径写错了"这个
        真正的成因去理解故障，只能从 Killing 事件倒推；
      - 关卡里凡是断言探针、挂载、容忍配置的检查都必然落空。

    保留整段还有一个额外好处：玩家 patch 探针时，改的是 manifest 里原有的
    那个探针对象，改完立刻能在 describe 里看到，语义与真实集群一致。
    """
    spec = manifest.get("spec", {}) or {}
    template = spec.get("template", {}) or {}
    template_spec = template.get("spec", {}) or {}

    containers = []
    for c in template_spec.get("containers", []) or []:
        container = dict(c)  # 整段保留
        container.setdefault("name", "app")
        container.setdefault("image", "")
        container.setdefault("ports", [])
        container.setdefault("env", [])
        container.setdefault("resources", {})
        containers.append(container)

    # Pod 模板的 spec 也整段保留（volumes、tolerations、nodeSelector 等）
    pod_spec = dict(template_spec)
    pod_spec["containers"] = containers

    return {
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels)},
        "spec": {
            "replicas": int(spec.get("replicas", 1)),
            "selector": spec.get("selector", {}) or {},
            "template": {
                "metadata": dict(template.get("metadata") or {}),
                "spec": pod_spec,
            },
            "strategy": spec.get("strategy", {}) or {},
        },
        "status": {
            "replicas": int(spec.get("replicas", 1)),
            "readyReplicas": 0,
            "availableReplicas": 0,
            "updatedReplicas": int(spec.get("replicas", 1)),
        },
    }


def _sync_deployments(cluster: Dict[str, Any], ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """根据 Pod 的实际状态同步 Deployment 的 readyReplicas。"""
    pods = ns_data.get("resources", {}).get("pods", {})
    for dep in ns_data.get("resources", {}).get("deployments", {}).values():
        owned = [p for p in pods.values() if p.get("metadata", {}).get("ownerDeployment") == dep["metadata"]["name"]]
        ready = 0
        for pod in owned:
            st = pod_status_text(cfg, pod)
            if st["phase"] == "Running" and st["readyCount"] == st["totalCount"]:
                ready += 1
        dep["status"]["readyReplicas"] = ready
        dep["status"]["availableReplicas"] = ready
        dep["status"]["replicas"] = len(owned)
        # 模拟器里所有存量 Pod 都属当前模板，updatedReplicas 跟随实际 Pod 数。
        # 配额准入拒绝时 Pod 不存在 → updated 0（而不是恒等于期望副本数）。
        dep["status"]["updatedReplicas"] = len(owned)


def _sync_endpoints(cluster: Dict[str, Any], ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """根据 Service 与 Pod 状态同步 Endpoints。"""
    pods = ns_data.get("resources", {}).get("pods", {})
    services = ns_data.get("resources", {}).get("services", {})
    endpoints = ns_data.setdefault("resources", {}).setdefault("endpoints", {})

    for svc in services.values():
        svc_name = svc["metadata"]["name"]
        selector = (svc.get("spec") or {}).get("selector") or {}
        port = _service_target_port(svc)
        subsets: List[Dict[str, Any]] = []
        addresses: List[Dict[str, Any]] = []
        for pod in pods.values():
            labels = pod.get("metadata", {}).get("labels", {})
            if not selector or not match_labels(labels, _selector_to_string(selector)):
                continue
            st = pod_status_text(cfg, pod)
            if st["phase"] != "Running" or st["readyCount"] != st["totalCount"]:
                continue
            addresses.append(
                {
                    "ip": st["podIP"],
                    "nodeName": pod.get("spec", {}).get("nodeName", "") or "node-1",
                    "targetRef": {"kind": "Pod", "name": pod["metadata"]["name"]},
                }
            )
        if addresses:
            subsets.append({"addresses": addresses, "ports": [{"port": port, "protocol": "TCP"}]})
        endpoints[svc_name] = {
            "metadata": {"name": svc_name, "namespace": ns_data["namespace"]},
            "subsets": subsets,
        }


def _inject_lease_fault(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """leader_election_split_brain 故障：让租约过期。

    脑裂的成因是**租约续期失败**：持有者以为自己还是 leader，
    但租约早已过期、另一个实例已经接管，两边同时在处理。
    这个成因唯一的可观测信号就在 Lease 对象上：
    renewTime 停滞在过去、且已经超过 leaseDurationSeconds。

    判据不能是"业务不再重复"（业务层不可观测），
    也不能是"Pod 是否就绪"（那是循环依赖）。
    修复判据落在两个成因上：
      1. 租约的 renewTime 被更新（续期恢复）；
      2. 或者副本数降到 1（只剩一个实例有处理权）。
    """
    if cfg.get("type") != "leader_election_split_brain":
        return
    lease_name = cfg.get("target_lease") or cfg.get("lease_name") or "leader-election-lease"
    duration = int(cfg.get("lease_duration_seconds", 15) or 15)
    mode = cfg.get("split_brain_mode", "stale_renewal")
    for ns_data in cluster.get("namespaces", {}).values():
        leases = ns_data.setdefault("resources", {}).setdefault("leases", {})
        lease = leases.get(lease_name)
        if lease is None:
            lease = {
                "metadata": {"name": lease_name, "namespace": ns_data["namespace"],
                             "labels": {}},
                "spec": {},
            }
            leases[lease_name] = lease
        spec = lease.setdefault("spec", {})
        spec["leaseDurationSeconds"] = duration
        if mode == "double_write":
            # 真实双写脑裂：两个实例都认为自己持有租约、都在周期性写 Lease，
            # holderIdentity 落在最后一个写入者上，renewTime 是近期的（租约看起来
            # 仍有效），leaseTransitions 因来回翻转而异常偏高。这与"无人续期、
            # 租约过期"是两种不同机制——后者与"已有实例接管"互斥（审计 C13）。
            holders = _double_write_holders(cfg, ns_data)
            spec["holderIdentity"] = holders[-1] if holders else (
                cfg.get("lease_holder") or "%s-0" % (cfg.get("target_deployment") or "app"))
            spec["acquireTime"] = now_stamp(-8)
            spec["renewTime"] = now_stamp(-3)
            spec["leaseTransitions"] = int(cfg.get("lease_transitions", 47) or 47)
        else:
            # 旧模型（仅 selftest 合成用例使用）：续期停滞、租约过期。
            spec["holderIdentity"] = cfg.get("lease_holder") or (
                "%s-0" % (cfg.get("target_deployment") or "app"))
            spec["acquireTime"] = now_stamp(-(duration * 4))
            spec["renewTime"] = now_stamp(-(duration * 3))
            spec["leaseTransitions"] = int(spec.get("leaseTransitions", 0) or 0) + 1


def _double_write_holders(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> List[str]:
    """双写脑裂里宣称持有租约的实例 Pod 名（按序号），最后一个是当前 holder。"""
    dep = cfg.get("target_deployment") or "app"
    leaders = cfg.get("leader_instances") or [1, 2]
    pods = ns_data.get("resources", {}).get("pods", {}) or {}
    names = []
    for i in sorted(int(x) for x in leaders):
        pname = "%s-%d" % (dep, i)
        if pname in pods:
            names.append(pname)
    if not names:
        holder = cfg.get("lease_holder") or ""
        if holder:
            names.append(re.sub(r"_(?=\d+$)", "-", holder))
    return names


def _quota_fits(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> Tuple[bool, str]:
    """配额账本能否容纳目标 Deployment 的全部副本（准入判据）。

    used 是命名空间的背景账本（常驻服务+批处理，静态声明），target 的 requests
    乘以副本数单独叠加。没有 ResourceQuota 对象时退化为 request_limit_cpu 判据
    （兼容 selftest 的合成用例）。
    """
    dep = _target_deployment(cfg, ns_data)
    containers = _template_containers(cfg, ns_data)
    replicas = int(dep.get("spec", {}).get("replicas", 1) or 1) if dep is not None else 1
    req_cpu = sum(_parse_cpu((c.get("resources", {}) or {}).get("requests", {}).get("cpu", ""))
                  for c in containers) * max(replicas, 1)
    req_mem = sum(_parse_memory((c.get("resources", {}) or {}).get("requests", {}).get("memory", ""))
                  for c in containers) * max(replicas, 1)
    quotas = ns_data.get("resources", {}).get("resourcequotas", {}) or {}
    if not quotas:
        limit = cfg.get("request_limit_cpu")
        if limit is None:
            return False, "未声明 request_limit_cpu 且无 ResourceQuota，无法判定"
        if req_cpu <= int(limit):
            return True, "cpu requests 总量 %d 已降到上限 %d 以内" % (req_cpu, int(limit))
        return False, "cpu requests 总量 %d 超过上限 %d" % (req_cpu, int(limit))
    for quota in quotas.values():
        spec = quota.get("spec", {}) or {}
        hard = spec.get("hard", {}) or {}
        used = spec.get("used", {}) or {}
        if "requests.cpu" in hard:
            hard_cpu = _parse_cpu(hard.get("requests.cpu", ""))
            used_cpu = _parse_cpu(used.get("requests.cpu", "0"))
            if used_cpu + req_cpu > hard_cpu:
                return False, "requests.cpu 用量 %d + 新增 %d 超过配额 %d" % (used_cpu, req_cpu, hard_cpu)
        if "requests.memory" in hard:
            hard_mem = _parse_memory(hard.get("requests.memory", ""))
            used_mem = _parse_memory(used.get("requests.memory", "0"))
            if used_mem + req_mem > hard_mem:
                return False, "requests.memory 超配额"
        if "pods" in hard:
            try:
                hard_pods = int(hard.get("pods", "0"))
                used_pods = int(used.get("pods", "0"))
            except (TypeError, ValueError):
                hard_pods = used_pods = 0
            if used_pods + replicas > hard_pods:
                return False, "pods 用量 %d + 新增 %d 超过配额 %d" % (used_pods, replicas, hard_pods)
    return True, "配额账本可容纳 %d 个副本（requests.cpu 新增 %d 毫核）" % (replicas, req_cpu)


def _quota_admission_blocked(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> bool:
    """配额准入是否正在拒绝目标 Pod 的创建（有配额对象且账本放不下）。"""
    if cfg.get("type") != "quota_exceeded":
        return False
    if not (ns_data.get("resources", {}).get("resourcequotas", {}) or {}):
        return False
    fits, _ = _quota_fits(cfg, ns_data)
    return not fits


def _inject_quota_fault(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """配额准入拒绝：目标 Pod 根本不被创建，RS 报 FailedCreate（审计 C11）。

    真实 ResourceQuota 是准入控制：超限时 Pod 不被创建，ReplicaSet 报
    FailedCreate/exceeded quota，而不是先创建出 Pending Pod 再 FailedScheduling。
    """
    if cfg.get("type") != "quota_exceeded":
        return
    for ns_data in cluster.get("namespaces", {}).values():
        if not _quota_admission_blocked(cfg, ns_data):
            continue
        cfg["quota_admission_blocked"] = True
        # 从配额对象与模板派生 FailedCreate 消息所需字段，保证读数自洽。
        quotas = ns_data.get("resources", {}).get("resourcequotas", {}) or {}
        for qname, quota in quotas.items():
            qspec = quota.get("spec", {}) or {}
            hard = qspec.get("hard", {}) or {}
            used = qspec.get("used", {}) or {}
            if "requests.cpu" in hard:
                cfg["quota_name"] = qname
                cfg["quota_hard_cpu"] = str(hard.get("requests.cpu"))
                cfg["quota_used_cpu_display"] = str(used.get("requests.cpu", "0"))
                break
        containers = _template_containers(cfg, ns_data)
        if containers:
            req = (containers[0].get("resources", {}) or {}).get("requests", {}) or {}
            cfg["quota_requested_cpu"] = str(req.get("cpu", "500m"))
        dep = _target_deployment(cfg, ns_data)
        if dep is None:
            continue
        name = dep["metadata"]["name"]
        pods = ns_data.get("resources", {}).get("pods", {}) or {}
        for pn in list(pods):
            if pods[pn].get("metadata", {}).get("ownerDeployment") == name:
                del pods[pn]
        for rs in (ns_data.get("resources", {}).get("replicasets", {}) or {}).values():
            if rs.get("metadata", {}).get("name", "").startswith(name + "-"):
                rs["status"] = {"replicas": 0, "readyReplicas": 0}


def _reconcile_quota_pods(ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """改动后按准入状态收敛目标 Pod：仍被拒则移除，已修好则补齐。"""
    if cfg.get("type") == "quota_exceeded" and _quota_admission_blocked(cfg, ns_data):
        dep = _target_deployment(cfg, ns_data)
        if dep is not None:
            name = dep["metadata"]["name"]
            pods = ns_data.get("resources", {}).get("pods", {}) or {}
            for pn in list(pods):
                if pods[pn].get("metadata", {}).get("ownerDeployment") == name:
                    del pods[pn]
    elif cfg.get("type") == "none":
        for dep in (ns_data.get("resources", {}).get("deployments", {}) or {}).values():
            _fill_pods(ns_data, ns_data.get("namespace", DEFAULT_NAMESPACE), dep, cfg)


def _derive_fault_volume(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """挂载类故障：从模板卷里派生缺失对象对应的卷名（审计 B5 卷名一致）。"""
    if cfg.get("type") not in ("configmap_missing", "secret_missing"):
        return
    want = (cfg.get("target_configmap") if cfg["type"] == "configmap_missing"
            else cfg.get("target_secret")) or ""
    key = "configMap" if cfg["type"] == "configmap_missing" else "secret"
    for ns_data in cluster.get("namespaces", {}).values():
        dep = _target_deployment(cfg, ns_data)
        if dep is None:
            continue
        volumes = dep.get("spec", {}).get("template", {}).get("spec", {}).get("volumes", []) or []
        for vol in volumes:
            src = vol.get(key) or {}
            if src.get("name") == want:
                cfg["volume_name"] = vol.get("name", "")
                return


def _inject_node_taint(cluster: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """pending_unschedulable 故障：给节点打上污点。

    污点是调度类故障的成因，玩家必须能在 ``kubectl get nodes`` 里直接看到
    "哪台节点被标了什么"，否则只看到 Pending 与 untolerated taint 的事件，
    却不知道该加什么容忍、对应哪个 key 与 effect。

    节点用 fault.target_node 指定；没指定时用 node-1。
    污点的 key/value/effect 可以在 fault 里覆盖，默认是
    special=true:NoSchedule。
    """
    if cfg.get("type") != "pending_unschedulable":
        return
    node_name = cfg.get("target_node") or "node-1"
    taint = {
        "key": cfg.get("taint_key") or "special",
        "value": cfg.get("taint_value") or "true",
        "effect": cfg.get("taint_effect") or "NoSchedule",
    }
    for ns_data in cluster.get("namespaces", {}).values():
        nodes = ns_data.get("resources", {}).get("nodes", {}) or {}
        if not nodes:
            # 没有 Node 对象时补一个，让 get nodes 能看到污点
            node = {
                "metadata": {"name": node_name, "labels": {"kubernetes.io/hostname": node_name}},
                "spec": {"taints": [taint]},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }
            ns_data.setdefault("resources", {})["nodes"] = {node_name: node}
            continue
        target = nodes.get(node_name)
        if target is None:
            target = next(iter(nodes.values()))
        spec = target.setdefault("spec", {})
        taints = list(spec.get("taints") or [])
        if not any(t.get("key") == taint["key"] and t.get("effect") == taint["effect"]
                   for t in taints):
            taints.append(taint)
        spec["taints"] = taints


def _inject_service_fault(ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> None:
    """service_no_endpoints 故障：确保 Service 的 selector 选不中任何 Pod。

    优先相信 manifest：如果 manifest 里写的 selector 本来就选不中 Pod
    （关卡作者刻意设计的故障点，比如 version 写成 v1.3 而 Pod 标签是 v1.3.0），
    就原样保留，不要再改一次——改了会把作者设计的故障点覆盖成引擎自己编的
    故障，症状就与关卡描述对不上了。

    只有当 manifest 的 selector 本来能选 Pod 时，才由引擎把它改坏，
    这样关卡作者不必在 manifest 里动手脚。
    """
    if cfg.get("type") != "service_no_endpoints":
        return
    svc_name = cfg.get("target_service") or ""
    for name, svc in ns_data.get("resources", {}).get("services", {}).items():
        if svc_name and svc_name != name:
            continue
        spec = svc.get("spec") or {}
        if not _selector_selects_any_pod(spec, ns_data):
            # manifest 的 selector 已经选不中 Pod：保持原样
            continue
        broken = dict(spec.get("selector") or {})
        broken["app"] = str(broken.get("app", "app")) + "-canary"
        spec["selector"] = broken
        svc["spec"] = spec


def _probe_lines(pod: Dict[str, Any], container_name: str,
                 indent: str = "    ") -> List[str]:
    """渲染容器的探针配置，格式对齐 kubectl describe。

    探针配置必须渲染出来：探针路径写错、阈值过严这类故障的成因就在这里，
    玩家要能直接看到，而不是只从 Killing 事件倒推。
    """
    container = _container_spec(pod, container_name)
    lines: List[str] = []
    for probe_key, probe_label in (("livenessProbe", "Liveness Probe"),
                                   ("readinessProbe", "Readiness Probe"),
                                   ("startupProbe", "Startup Probe")):
        probe = container.get(probe_key)
        if not probe:
            continue
        lines.append("%s%s:" % (indent, probe_label))
        http_get = probe.get("httpGet") or {}
        if http_get:
            lines.append("%s  HTTP GET:  %s (port %s)"
                         % (indent, http_get.get("path", "/"), http_get.get("port", "")))
        elif probe.get("tcpSocket"):
            sock = probe["tcpSocket"]
            lines.append("%s  TCP Socket:  port %s" % (indent, sock.get("port", "")))
        elif probe.get("exec"):
            lines.append("%s  Exec:  %s" % (indent, (probe["exec"] or {}).get("command", "")))
        for field, label in (("initialDelaySeconds", "Initial Delay"),
                             ("periodSeconds", "Period"),
                             ("timeoutSeconds", "Timeout"),
                             ("successThreshold", "Success Threshold"),
                             ("failureThreshold", "Failure Threshold")):
            if probe.get(field) is not None:
                lines.append("%s  %-17s  %s" % (indent, label + ":", probe[field]))
    return lines


def _selector_selects_any_pod(svc_spec: Dict[str, Any], ns_data: Dict[str, Any]) -> bool:
    """Service 的 selector 能否选到当前命名空间里的某个 Pod。

    用于判断"故障点是不是已经写在 manifest 里了"：如果 manifest 里的
    selector 本来就选不中 Pod，说明关卡作者已经刻意设计了故障，引擎不该
    再改一次。
    """
    selector = (svc_spec or {}).get("selector") or {}
    if not selector:
        return False
    pods = ns_data.get("resources", {}).get("pods", {})
    selector_str = _selector_to_string(selector)
    for pod in pods.values():
        labels = pod.get("metadata", {}).get("labels", {}) or {}
        if match_labels(labels, selector_str):
            return True
    return False


def _selector_to_string(selector: Dict[str, str]) -> str:
    return ",".join("%s=%s" % (k, v) for k, v in (selector or {}).items())


def _selector_text(selector: Any) -> str:
    """把 Deployment 的 selector 渲染成 kubectl 的纯文本 app=x 形式（审计 E3）。

    Deployment 的 spec.selector 是 {matchLabels: {...}, matchExpressions: [...]}，
    早前直接对顶层 dict 做 k=v 拼接，渲染出 Python dict repr
    （matchLabels={'app': 'x'}）。真实 kubectl 显示的是 app=x。
    Service 的 selector 是扁平 map，两种都要兼容。
    """
    sel = selector or {}
    if not isinstance(sel, dict):
        return str(sel)
    parts: List[str] = []
    match_labels = sel.get("matchLabels")
    if isinstance(match_labels, dict):
        parts.extend("%s=%s" % (k, v) for k, v in match_labels.items())
    for expr in sel.get("matchExpressions") or []:
        key = expr.get("key", "")
        op = expr.get("operator", "")
        vals = expr.get("values") or []
        if op == "In":
            parts.append("%s in (%s)" % (key, ",".join(vals)))
        elif op == "NotIn":
            parts.append("%s notin (%s)" % (key, ",".join(vals)))
        elif op == "Exists":
            parts.append(key)
        elif op == "DoesNotExist":
            parts.append("!%s" % key)
    if not parts:
        # 扁平 map（Service selector）或空
        parts.extend("%s=%s" % (k, v) for k, v in sel.items()
                     if k not in ("matchLabels", "matchExpressions"))
    return ",".join(parts)


def _service_target_port(svc: Dict[str, Any]) -> int:
    """取 Service 的目标端口。"""
    spec = svc.get("spec") or {}
    ports = spec.get("ports") or []
    if not ports:
        return 80
    p = ports[0]
    tp = p.get("targetPort", p.get("port", 80))
    try:
        return int(tp)
    except (TypeError, ValueError):
        return 80


def write_cluster(cluster: Dict[str, Any]) -> None:
    """把构建好的集群状态写入状态存储。

    内存模式下写内存，落盘模式下写磁盘——语义一致，只是快得多。
    """
    meta = cluster.get("meta", {})
    namespaces = cluster.get("namespaces", {}) or {}
    # 记录命名空间清单，便于 get namespaces 列出
    meta["namespaces"] = list(namespaces.keys()) or meta.get("namespaces", [])
    store = _memory_store()
    if store is not None:
        with _MEMORY_LOCK:
            store["meta"] = json.dumps(meta, ensure_ascii=False)
            store["namespaces"] = {
                ns: json.dumps(ns_data, ensure_ascii=False)
                for ns, ns_data in namespaces.items()
            }
        return
    root = state_root()
    os.makedirs(root, exist_ok=True)
    save_meta(meta)
    for namespace, ns_data in namespaces.items():
        save_namespace(namespace, ns_data)


def load_manifests_from_paths(paths: Sequence[str]) -> List[Dict[str, Any]]:
    """从文件读取 manifest（支持单文件与 -f 多次）。"""
    manifests: List[Dict[str, Any]] = []
    for path in paths:
        if not os.path.isfile(path):
            raise EngineError("manifest 文件不存在：%s" % path)
        data = load_yaml_file(path)
        if data is None:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict):
                manifests.append(item)
    return manifests


# --------------------------------------------------------------------------
# 渲染：表格 / YAML / JSON / jsonpath
# --------------------------------------------------------------------------

def render_table(kind: str, items: List[Dict[str, Any]], cfg: Dict[str, Any],
                 wide: bool = False, namespace: str = DEFAULT_NAMESPACE,
                 show_labels: bool = False) -> str:
    """渲染 kubectl 风格的表格输出。"""
    rows: List[List[str]] = []
    # NetworkPolicy 表格在本地渲染：AGE 走 _age_of（支持关卡级对象年龄），
    # new_resources.render_table 的 AGE 是硬编码 12m。
    if kind == "networkpolicies":
        header: List[str] = ["NAME", "POD-SELECTOR", "AGE"]
        for item in items:
            obj = item.get("netpol") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            rows.append([
                obj.get("metadata", {}).get("name", ""),
                _selector_text(spec.get("podSelector", {}) or {}),
                _age_of(obj),
            ])
        if not rows:
            return "No resources found"
        return format_rows(header, rows)
    # 其余新资源（Ingress / PDB / HPA）由 new_resources 渲染，
    # 它们的表格形态与 kubectl 一致但字段是这些资源特有的。
    if kind in ("ingresses", "poddisruptionbudgets",
                "horizontalpodautoscalers"):
        header = []
        new_resources.render_table(kind, items, rows, header)
        if not rows:
            return "No resources found"
        return format_rows(header, rows)
    if kind == "pods":
        header = ["NAME", "READY", "STATUS", "RESTARTS", "AGE"]
        if wide:
            header += ["IP", "NODE", "NOMINATED NODE", "READINESS GATES"]
        if show_labels:
            header += ["LABELS"]
        for item in items:
            pod = item["pod"]
            st = pod_status_text(cfg, pod)
            row = [
                pod["metadata"]["name"],
                "%d/%d" % (st["readyCount"], st["totalCount"]),
                _pod_status_short(cfg, pod, st),
                str(_sum_restarts(st)),
                _age_of(pod),
            ]
            if wide:
                row += [st["podIP"] or "<none>", pod.get("spec", {}).get("nodeName", "") or "<none>",
                        "<none>", "<none>"]
            if show_labels:
                labels = pod.get("metadata", {}).get("labels", {}) or {}
                row.append(",".join("%s=%s" % (k, v) for k, v in labels.items()) or "<none>")
            rows.append(row)
    elif kind in ("deployments", "statefulsets"):
        # StatefulSet 的表格形态与 Deployment 相同。
        # 真实 kubectl 的 STATEFULSET 表头也是 NAME/READY/UP-TO-DATE/AVAILABLE。
        header = ["NAME", "READY", "UP-TO-DATE", "AVAILABLE"]
        if wide:
            header += ["CONTAINERS", "IMAGES", "SELECTOR"]
        for item in items:
            dep = item["dep"]
            spec = dep["spec"]
            status = dep["status"]
            containers = spec["template"]["spec"]["containers"]
            rows.append(
                [
                    dep["metadata"]["name"],
                    "%d/%d" % (status.get("readyReplicas", 0), status.get("replicas", 0)),
                    str(status.get("updatedReplicas", 0)),
                    str(status.get("availableReplicas", 0)),
                ]
                + ([
                    ",".join(c["name"] for c in containers),
                    ",".join(c["image"] for c in containers),
                    _selector_text(spec.get("selector")),
                ] if wide else [])
            )
    elif kind == "services":
        header = ["NAME", "TYPE", "CLUSTER-IP", "EXTERNAL-IP", "PORT(S)", "AGE"]
        for item in items:
            svc = item["svc"]
            spec = svc.get("spec") or {}
            ports = spec.get("ports") or []
            port_s = ",".join(
                "%d/%s" % (p.get("port", 80), p.get("protocol", "TCP")) for p in ports
            )
            rows.append(
                [
                    svc["metadata"]["name"],
                    spec.get("type", "ClusterIP"),
                    spec.get("clusterIP", "10.96.0.1"),
                    "<none>",
                    port_s or "<none>",
                    _age_of(svc),
                ]
            )
    elif kind == "events":
        header = ["LAST SEEN", "TYPE", "REASON", "OBJECT", "MESSAGE"]
        for item in items:
            e = item["event"]
            obj = e.get("involvedObject", {})
            rows.append(
                [
                    _short_age(e.get("lastTimestamp", "")),
                    e.get("type", "Normal"),
                    e.get("reason", ""),
                    "%s/%s" % (obj.get("kind", ""), obj.get("name", "")),
                    e.get("message", ""),
                ]
            )
    elif kind == "nodes":
        header = ["NAME", "STATUS", "ROLES", "AGE", "VERSION"]
        # 真实 kubectl 的 get nodes 会带 TAINTS 列。污点是调度类故障的成因，
        # 玩家必须能直接看到"哪台节点被标了什么"，否则无从判断 Pod 为什么排不上。
        show_taints = any((item["node"].get("spec", {}) or {}).get("taints") for item in items)
        if show_taints:
            header.append("TAINTS")
        # 节点标签同样要能直接看到。亲和性故障的判据是
        # "模板要求的标签在集群里没有"，玩家必须能自己比对，
        # 否则只能靠事件措辞猜。
        show_labels_col = show_labels or any(
            (item["node"].get("metadata", {}) or {}).get("labels") for item in items)
        if show_labels_col:
            header.append("LABELS")
        for item in items:
            node = item["node"]
            status = node.get("status", {}) or {}
            conditions = status.get("conditions", []) or []
            ready = "Ready"
            for c in conditions:
                if c.get("type") == "Ready":
                    ready = "Ready" if c.get("status") == "True" else "NotReady"
            row = [node["metadata"]["name"], ready, "<none>", _age_of(node), "v1.31.0"]
            if show_taints:
                taints = (node.get("spec", {}) or {}).get("taints") or []
                row.append(",".join(
                    "%s=%s:%s" % (t.get("key", ""), t.get("value", ""), t.get("effect", ""))
                    for t in taints) or "<none>")
            if show_labels_col:
                labels = (node.get("metadata", {}) or {}).get("labels", {}) or {}
                row.append(",".join(
                    "%s=%s" % (k, v) for k, v in sorted(labels.items())) or "<none>")
            rows.append(row)
    elif kind == "namespaces":
        header = ["NAME", "STATUS", "AGE"]
        for item in items:
            ns = item["ns"]
            rows.append([ns["metadata"]["name"], ns.get("status", {}).get("phase", "Active"), _age_of(ns)])
    elif kind == "configmaps":
        header = ["NAME", "DATA", "AGE"]
        for item in items:
            cm = item["cm"]
            rows.append([cm["metadata"]["name"], str(len(cm.get("data", {}) or {})), _age_of(cm)])
    elif kind == "secrets":
        header = ["NAME", "TYPE", "DATA", "AGE"]
        for item in items:
            s = item["secret"]
            rows.append(
                [
                    s["metadata"]["name"],
                    s.get("type", "Opaque"),
                    str(len(s.get("data", {}) or {})),
                    _age_of(s),
                ]
            )
    elif kind == "endpoints":
        header = ["NAME", "ENDPOINTS", "AGE"]
        for item in items:
            ep = item["ep"]
            subsets = ep.get("subsets", []) or []
            rendered = []
            for subset in subsets:
                for addr in subset.get("addresses", []) or []:
                    for port in subset.get("ports", []) or []:
                        rendered.append("%s:%s" % (addr.get("ip", ""), port.get("port", "")))
            rows.append([ep["metadata"]["name"], ",".join(rendered) if rendered else "<none>", _age_of(ep)])
    elif kind == "replicasets":
        header = ["NAME", "DESIRED", "CURRENT", "READY", "AGE"]
        for item in items:
            rs = item["rs"]
            desired = int((rs.get("spec") or {}).get("replicas", 0))
            status = rs.get("status", {}) or {}
            current = int(status.get("replicas", desired))
            ready = int(status.get("readyReplicas", 0))
            rows.append([rs["metadata"]["name"], str(desired), str(current), str(ready), _age_of(rs)])
    elif kind == "pvc":
        header = ["NAME", "STATUS", "VOLUME", "CAPACITY", "ACCESS MODES", "STORAGECLASS", "AGE"]
        for item in items:
            pvc = item["pvc"]
            spec = pvc.get("spec") or {}
            rows.append(
                [
                    pvc["metadata"]["name"],
                    (pvc.get("status") or {}).get("phase", "Bound"),
                    spec.get("volumeName", "pv-001"),
                    spec.get("resources", {}).get("requests", {}).get("storage", "1Gi"),
                    ",".join(spec.get("accessModes", []) or ["ReadWriteOnce"]),
                    spec.get("storageClassName", "standard"),
                    _age_of(pvc),
                ]
            )
    elif kind == "leases":
        # 真实 kubectl get lease 的列是 NAME / HOLDER / AGE，AGE 是对象年龄，
        # 不是 renewTime 的过期文案（审计 B30：AGE 带 expired 是自造字段）。
        # 续期是否近期要 describe lease 看 Renew Time。旧模型保留过期文案兼容 selftest。
        header = ["NAME", "HOLDER", "AGE"]
        for item in items:
            lease = item.get("lease") or item.get("obj", {})
            meta = lease.get("metadata", {}) or {}
            spec = lease.get("spec", {}) or {}
            renew = spec.get("renewTime", "") or ""
            if cfg.get("split_brain_mode") == "double_write":
                age = _age_of(lease)
            elif renew:
                age = _lease_age_text(renew, spec.get("leaseDurationSeconds", 15))
            else:
                age = "<none>"
            rows.append([
                meta.get("name", ""),
                spec.get("holderIdentity", "") or "<none>",
                age,
            ])
    elif kind == "resourcequotas":
        # 真实 kubectl get quota 的列是 NAME/AGE/REQUEST/LIMIT
        # （k8s printers.go printResourceQuota）：每个资源以
        # "资源名: used/hard" 形式并入单元格、按资源名字母序排列、", " 分隔；
        # limits.* 前缀的资源进 LIMIT 列，其余（含 pods/count/pods 计数配额）
        # 全部进 REQUEST 列。没有 PODS 独立列。
        header = ["NAME", "AGE", "REQUEST", "LIMIT"]
        for item in items:
            quota = item.get("quota") or item.get("obj", {})
            status = quota.get("status") or {}
            spec = quota.get("spec") or {}
            hard = status.get("hard") or spec.get("hard", {}) or {}
            used = status.get("used") or spec.get("used", {}) or {}
            request_entries: List[str] = []
            limit_entries: List[str] = []
            for res_name in sorted(hard):
                entry = "%s: %s/%s" % (res_name, used.get(res_name, "0"), hard[res_name])
                pieces = str(res_name).split(".")
                if len(pieces) > 1 and pieces[0] == "limits":
                    limit_entries.append(entry)
                else:
                    request_entries.append(entry)
            rows.append(
                [
                    quota.get("metadata", {}).get("name", ""),
                    _age_of(quota),
                    ", ".join(request_entries),
                    ", ".join(limit_entries),
                ]
            )
    elif kind == "storageclasses":
        # 真实 kubectl get sc 的列：NAME PROVISIONER RECLAIMPOLICY
        # VOLUMEBINDINGMODE ALLOWVOLUMEEXPANSION AGE（printers.go printStorageClass）。
        # 默认存储类在 NAME 后带 "(default)" 后缀。
        header = ["NAME", "PROVISIONER", "RECLAIMPOLICY", "VOLUMEBINDINGMODE",
                  "ALLOWVOLUMEEXPANSION", "AGE"]
        for item in items:
            sc = item.get("sc") or item.get("obj", {})
            meta = sc.get("metadata", {}) or {}
            annotations = meta.get("annotations", {}) or {}
            name = meta.get("name", "")
            if str(annotations.get("storageclass.kubernetes.io/is-default-class", "")).lower() == "true":
                name += " (default)"
            rows.append([
                name,
                sc.get("provisioner", ""),
                sc.get("reclaimPolicy", "Delete"),
                sc.get("volumeBindingMode", "Immediate"),
                "true" if sc.get("allowVolumeExpansion") else "false",
                _age_of(sc),
            ])
    else:
        header = ["NAME", "AGE"]
        for item in items:
            obj = item.get("obj", {})
            rows.append([obj.get("metadata", {}).get("name", ""), _age_of(obj)])

    return format_rows(header, rows)


def format_rows(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """把表头与行渲染成 kubectl 风格的等宽表格。

    单元格统一转成字符串再计算宽度，避免整型等非字符串类型触发 TypeError。
    """
    strs = [[str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in header]
    for row in strs:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
            else:
                widths.append(len(cell))

    def fmt(row: Sequence[str]) -> str:
        parts = []
        for i, cell in enumerate(row):
            if i == len(row) - 1:
                parts.append(cell)
            else:
                parts.append(cell.ljust(widths[i]))
        return "   ".join(parts).rstrip()

    out = [fmt(header)] + [fmt(r) for r in strs]
    return "\n".join(out)


def _sum_restarts(status: Dict[str, Any]) -> int:
    return sum(int(s.get("restartCount", 0)) for s in status.get("containerStatuses", []))


def _pod_status_short(cfg: Dict[str, Any], pod: Dict[str, Any], st: Dict[str, Any]) -> str:
    """生成 kubectl get pods 里的 STATUS 短描述。

    对齐真实 kubectl：调度失败的 Pod，STATUS 列显示的是 phase（Pending），
    FailedScheduling 这类 reason 出现在 describe 与 events 里。
    早前这里把 reason 直接填进 STATUS 列，与真实行为不一致，
    玩家按 STATUS 列去判断"是 Pending 还是 CrashLoop"会形成错误习惯。
    """
    phase = st["phase"]
    if phase == "Pending":
        return "Pending"
    statuses = st.get("containerStatuses", [])
    waiting = []
    for s in statuses:
        w = (s.get("state") or {}).get("waiting")
        if w:
            waiting.append(w.get("reason", "Waiting"))
    if waiting:
        return waiting[0]
    if st["readyCount"] != st["totalCount"]:
        return "Running"
    return "Running"


def _format_age(seconds: int) -> str:
    """把秒数渲染成 kubectl 风格的 AGE（0s / 5s / 12m / 3h / 2d）。"""
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    if seconds < 86400:
        return "%dh" % (seconds // 3600)
    return "%dd" % (seconds // 86400)


def _age_of(obj: Dict[str, Any]) -> str:
    """AGE 字符串。有 creationTimestamp 时按模拟时刻动态计算，否则恒 12m。

    Pod 带 creationTimestamp：初始副本建于 12 分钟前（AGE 12m），被删除后
    控制器重建的新副本 creationTimestamp 归零（AGE 0s）——这给"删了被重建"
    一个可观测、可在删除前 FAIL 的信号（K01 教学点）。其它对象无时间戳，恒 12m。
    """
    ts = (obj.get("metadata", {}) or {}).get("creationTimestamp", "")
    if ts:
        try:
            stamp = calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
            return _format_age(int(SIM_EPOCH - stamp))
        except (ValueError, TypeError):
            pass
    return "12m"


def _short_age(ts: str) -> str:
    return "5m"


def render_yaml(payload: Any) -> str:
    """把对象渲染成 YAML 文本（用 pyyaml；无 pyyaml 时退化为简易输出）。"""
    try:
        import yaml  # type: ignore

        return yaml.safe_dump(payload, default_flow_style=False, sort_keys=False, allow_unicode=True)
    except Exception:
        return json.dumps(payload, ensure_ascii=False, indent=2)


def jsonpath_eval(obj: Any, expr: str) -> Any:
    """支持 kubectl 常见 jsonpath 表达式子集。

    支持：{.a.b}、{.a[0].b}、{.a[*].b}、{.items[*].metadata.name}、{.a.b[?(@.x=="y")].z}
    """
    expr = expr.strip()
    if expr.startswith("{") and expr.endswith("}"):
        expr = expr[1:-1]
    if expr.startswith("."):
        expr = expr[1:]
    results: List[Any] = []

    def walk(current: Any, path: str) -> None:
        path = path.strip()
        if path == "":
            results.append(current)
            return
        # 过滤表达式 ?(@.k=="v")：既支持字段过滤，也支持整段 [?(...)] 形式。
        fm = re.match(r'^\[\?\(\s*@\.([A-Za-z0-9_.\-]+)\s*==\s*["\']?([^"\']*)["\']?\s*\)\]$', path)
        if not fm:
            fm2 = re.match(r'^\?\(\s*@\.([A-Za-z0-9_.\-]+)\s*==\s*["\']?([^"\']*)["\']?\s*\)$', path)
            if fm2:
                fm = fm2
        if fm:
            key, want = fm.group(1), fm.group(2)
            if isinstance(current, list):
                for item in current:
                    if isinstance(item, dict) and str(item.get(key)) == want:
                        walk(item, "")
                return
            if isinstance(current, dict):
                for item in current.values():
                    if isinstance(item, dict) and str(item.get(key)) == want:
                        walk(item, "")
            return
        while path.startswith("."):
            path = path[1:]
            break
        parts = _split_path(path)
        if not parts:
            results.append(current)
            return
        head, rest = parts[0], parts[1:]
        if head == "*":
            seq = current if isinstance(current, list) else [current]
            for item in seq:
                walk(item, ".".join(rest))
            return
        if head.endswith("[*]"):
            key = head[:-3]
            base = _lookup_key(current, key) if isinstance(current, dict) else None
            if base is None and isinstance(current, list):
                for item in current:
                    walk(item, ".".join(rest))
                return
            seq = base if isinstance(base, list) else [base]
            for item in seq:
                walk(item, ".".join(rest))
            return
        # 形如 key[?(@.x=="y")] 或 key['quoted.key'] 的复合头
        filt_m = re.match(r"^([A-Za-z0-9_.\-]*)\[\?\((.*)\)\]$", head)
        if filt_m:
            key, cond = filt_m.group(1), filt_m.group(2)
            base = _lookup_key(current, key) if isinstance(current, dict) else None
            seq = base if isinstance(base, list) else ([] if base is None else [base])
            cm = re.match(r'^\s*@\.([A-Za-z0-9_.\-]+)\s*==\s*["\']?([^"\']*)["\']?\s*$', cond)
            if cm:
                ckey, cwant = cm.group(1), cm.group(2)
                for item in seq:
                    if isinstance(item, dict) and str(item.get(ckey)) == cwant:
                        walk(item, ".".join(rest))
            return
        # 形如 key['quoted.key'] 或 key["quoted.key"]
        # 必须要求真的带引号，否则 containers[0] 会被误判成"引号包裹的键名"。
        quote_m = re.match(r"^([A-Za-z0-9_.\-]*)\[(['\"])(.+)\2\]$", head)
        if quote_m and isinstance(current, dict):
            key, sub = quote_m.group(1), quote_m.group(3)
            base = _lookup_key(current, key)
            if isinstance(base, dict) and sub in base:
                walk(base[sub], ".".join(rest))
            return
        idx_m = re.match(r"^([A-Za-z0-9_.\-]*)\[(\d+)\]$", head)
        if idx_m:
            key, idx = idx_m.group(1), int(idx_m.group(2))
            base = _lookup_key(current, key) if (key and isinstance(current, dict)) else current
            if isinstance(base, list) and idx < len(base):
                walk(base[idx], ".".join(rest))
            return
        if isinstance(current, dict):
            value = _lookup_key(current, head)
            if value is not None or head in current:
                walk(value, ".".join(rest))
            return
        if isinstance(current, list):
            for item in current:
                walk(item, ".".join(rest))

    walk(obj, expr)
    if not results:
        return ""
    if len(results) == 1:
        return results[0]
    return results


def _lookup_key(container: Dict[str, Any], key: str) -> Any:
    """按键取值，支持反斜杠转义的点号与引号包裹的键名。

    kubectl 的 jsonpath 里 ``requests\\.cpu`` 与 ``['requests.cpu']``
    都表示"键名本身含点"，直接用 dict.get 会取不到。
    """
    if not isinstance(container, dict) or not key:
        return None
    if key in container:
        return container[key]
    unescaped = key.replace("\\.", ".")
    if unescaped in container:
        return container[unescaped]
    stripped = key.strip("'\"")
    if stripped in container:
        return container[stripped]
    return None


def _split_path(path: str) -> List[str]:
    """按 '.' 切分路径，但保留 [] 语法。

    需要特别处理三种情况，否则 kubectl 常见的 jsonpath 写法会取不到值：

    - 过滤表达式里的点号：``conditions[?(@.type=="X")]`` 中的 ``@.type``
      不能被当成路径分隔符切碎，所以切分时跳过方括号内的内容；
    - 转义点号：``requests\\.cpu`` 表示键名本身含点，要保留反斜杠；
    - 方括号里用引号包起来的键：``used['requests.cpu']``。
    """
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    quote: Optional[str] = None
    escaped = False
    for ch in path:
        if escaped:
            # 反斜杠转义的点号不是路径分隔符，保留转义标记交给 _lookup_key 处理
            buf.append("\\")
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            continue
        if ch == "[":
            depth += 1
            buf.append(ch)
            continue
        if ch == "]":
            depth -= 1
            buf.append(ch)
            continue
        if ch == "." and depth == 0:
            if buf:
                parts.append("".join(buf))
                buf = []
            continue
        buf.append(ch)
    if escaped:
        buf.append("\\")
    if buf:
        parts.append("".join(buf))
    return parts


def format_jsonpath_value(value: Any) -> str:
    """按 kubectl 习惯格式化 jsonpath 结果。"""
    if isinstance(value, list):
        return " ".join(format_jsonpath_value(v) for v in value)
    if value is None:
        return "<none>"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# --------------------------------------------------------------------------
# describe
# --------------------------------------------------------------------------

def describe_pod(pod: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    """生成 kubectl describe pod 的完整输出。"""
    meta = pod["metadata"]
    st = pod_status_text(cfg, pod)
    lines: List[str] = []
    lines.append("Name:             %s" % meta["name"])
    lines.append("Namespace:        %s" % meta.get("namespace", DEFAULT_NAMESPACE))
    labels = meta.get("labels", {}) or {}
    if labels:
        lines.append("Labels:           %s" % ", ".join("%s=%s" % (k, v) for k, v in labels.items()))
    else:
        lines.append("Labels:           <none>")
    annotations = meta.get("annotations", {}) or {}
    if annotations:
        lines.append("Annotations:      %s" % ", ".join("%s=%s" % (k, v) for k, v in annotations.items()))
    lines.append("Status:           %s" % st["phase"])
    lines.append("IP:               %s" % (st["podIP"] or "<none>"))
    owner = meta.get("ownerDeployment") or ""
    if owner:
        # 真实 kubectl 的 Controlled By 带控制器层：Deployment 的 Pod 由
        # ReplicaSet 认领（ReplicaSet/<dep>-<hash>），StatefulSet 的 Pod
        # 由 StatefulSet 认领。早前直接写 Deployment 名，缺了 RS 层（审计 E2）。
        if "controller-revision-hash" in labels:
            controlled = "StatefulSet/%s" % owner
        else:
            controlled = "ReplicaSet/%s-%s" % (owner, _pod_template_hash(owner))
    else:
        controlled = "<none>"
    lines.append("Controlled By:    %s" % controlled)
    node = pod.get("spec", {}).get("nodeName", "")
    lines.append("Node:             %s" % (node or "<none>"))
    lines.append("QoS Class:        %s" % _qos_class(pod))
    lines.append("")
    lines.append("Containers:")
    for cs in st["containerStatuses"]:
        lines.append("  %s:" % cs["name"])
        lines.append("    Image:          %s" % cs["image"])
        lines.extend(_container_state_lines("State", cs.get("state", {}) or {}))
        last_state = cs.get("lastState", {}) or {}
        if last_state.get("terminated"):
            lines.extend(_container_state_lines("Last State", last_state))
        else:
            # 真实 kubectl 在没有上次终止状态时不输出 Last State 行；
            # 模拟器保留 <none> 占位行，健康 Pod 的"没退出过"读法有落点
            # （Z05/L19 的判据与 selftest 的段存在性检查依赖它）。
            lines.append("    Last State:     <none>")
        lines.append("    Ready:          %s" % ("True" if cs.get("ready") else "False"))
        lines.append("    Restart Count:  %d" % cs.get("restartCount", 0))
        limits = _container_limits(pod, cs["name"])
        if limits:
            lines.append("    Limits:")
            lines.append("      cpu:            %s" % limits.get("cpu", "0"))
            lines.append("      memory:         %s" % limits.get("memory", "0"))
        # 真实 kubectl describe pod 在 Limits 之后还有 Requests 段
        # （describe.go describeContainers 先 Limits 后 Requests）。
        requests = _container_requests(pod, cs["name"])
        if requests:
            lines.append("    Requests:")
            lines.append("      cpu:            %s" % requests.get("cpu", "0"))
            lines.append("      memory:         %s" % requests.get("memory", "0"))
        lines.append("    Environment:")
        env_lines = _container_env_lines(pod, cs["name"])
        if env_lines:
            lines.extend(env_lines)
        else:
            lines.append("      <none>")
        # 探针配置同样要渲染：真实 kubectl 的 describe pod 会在容器段落里
        # 列出 Liveness/Readiness Probe，玩家要能在这里直接看到探针路径
        # 写错、阈值过严这类真正的成因，而不只是从 Killing 事件倒推。
        lines.extend(_probe_lines(pod, cs["name"]))
    lines.append("")
    lines.append("Conditions:")
    lines.append("  Type           Status")
    for cond in st["conditions"]:
        lines.append("  %-14s %s" % (cond["type"], cond.get("status", "Unknown")))
    lines.append("")
    lines.append("Events:")
    lines.append("  Type     Reason     Age                 From               Message")
    lines.append("  ----     ------     ----                ----               -------")
    evs = _events_for(meta.get("name", ""), cfg, meta.get("namespace", DEFAULT_NAMESPACE))
    if not evs:
        lines.append("  <none>")
    for e in evs:
        lines.append(
            "  %-8s %-10s %-19s %-18s %s"
            % (
                e.get("type", "Normal"),
                e.get("reason", ""),
                _short_age(e.get("lastTimestamp", "")),
                e.get("source", "kubelet"),
                e.get("message", ""),
            )
        )
    return "\n".join(lines)


def _container_limits(pod: Dict[str, Any], container_name: str) -> Dict[str, str]:
    """取容器的资源上限。"""
    for c in pod.get("spec", {}).get("containers", []) or []:
        if c.get("name") == container_name:
            res = c.get("resources", {}) or {}
            return res.get("limits", {}) or {}
    return {}


def _container_requests(pod: Dict[str, Any], container_name: str) -> Dict[str, str]:
    """取容器的资源请求（describe pod 的 Requests 段）。"""
    for c in pod.get("spec", {}).get("containers", []) or []:
        if c.get("name") == container_name:
            res = c.get("resources", {}) or {}
            return res.get("requests", {}) or {}
    return {}


def _container_spec(pod: Dict[str, Any], container_name: str) -> Dict[str, Any]:
    """取容器的完整 spec。"""
    for c in pod.get("spec", {}).get("containers", []) or []:
        if c.get("name") == container_name:
            return c
    return {}


def _container_env_lines(pod: Dict[str, Any], container_name: str) -> List[str]:
    """渲染容器的环境变量列表，格式对齐 kubectl describe 的 Environment 段落。

    这里必须渲染真实的 env，因为"env 里少了一项配置"本身就是某些关卡的根因，
    玩家要能在 describe 输出里直接看出哪一项缺失。
    """
    spec = _container_spec(pod, container_name)
    lines: List[str] = []
    for item in spec.get("env", []) or []:
        name = item.get("name", "")
        if not name:
            continue
        if "value" in item:
            lines.append("      %s:  %s" % (name, item.get("value")))
            continue
        source = item.get("valueFrom", {}) or {}
        if "configMapKeyRef" in source:
            ref = source.get("configMapKeyRef") or {}
            lines.append(
                "      %s:  <set to the key '%s' in config map '%s'>  Optional: false"
                % (name, ref.get("key", ""), ref.get("name", ""))
            )
        elif "secretKeyRef" in source:
            ref = source.get("secretKeyRef") or {}
            lines.append(
                "      %s:  <set to the key '%s' in secret '%s'>  Optional: false"
                % (name, ref.get("key", ""), ref.get("name", ""))
            )
        elif "fieldRef" in source:
            ref = source.get("fieldRef") or {}
            lines.append(
                "      %s:  <set to the field '%s'>  Optional: false"
                % (name, ref.get("fieldPath", ""))
            )
        else:
            lines.append("      %s:  <set from an unrecognized source>  Optional: false" % name)
    for src in spec.get("envFrom", []) or []:
        if "configMapRef" in src:
            lines.append(
                "      <set from the config map '%s'>  Optional: false"
                % ((src.get("configMapRef") or {}).get("name", ""))
            )
        elif "secretRef" in src:
            lines.append(
                "      <set from the secret '%s'>  Optional: false"
                % ((src.get("secretRef") or {}).get("name", ""))
            )
    return lines


def _qos_class(pod: Dict[str, Any]) -> str:
    """按 requests/limits 判定 QoS 等级。

    Guaranteed：每个容器的 requests 与 limits 在 cpu 和 memory 上都相等且都已设置；
    Burstable：至少有一个设置了 request，但不满足 Guaranteed；
    BestEffort：所有容器都没有设置任何 request 或 limit。
    """
    containers = pod.get("spec", {}).get("containers", []) or []
    if not containers:
        return "BestEffort"
    any_request = False
    guaranteed = True
    for c in containers:
        res = c.get("resources", {}) or {}
        requests = res.get("requests", {}) or {}
        limits = res.get("limits", {}) or {}
        if requests or limits:
            any_request = True
        for res_name in ("cpu", "memory"):
            req = requests.get(res_name)
            lim = limits.get(res_name)
            if req is None or lim is None or str(req) != str(lim):
                guaranteed = False
    if not any_request:
        return "BestEffort"
    return "Guaranteed" if guaranteed else "Burstable"


_RFC1123_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RFC1123_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                   "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _rfc1123z(ts: str) -> str:
    """把模拟时间戳渲染成 kubectl describe 的 RFC1123Z 时间格式。

    真实 kubectl 的 Started/Finished 用 time.RFC1123Z
    （如 Wed, 31 Dec 2025 23:50:00 +0000）。 weekday/月份名固定英文，
    不依赖运行环境 locale。
    """
    try:
        t = time.gmtime(calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, TypeError):
        return ts
    return "%s, %02d %s %04d %02d:%02d:%02d +0000" % (
        _RFC1123_WEEKDAYS[t.tm_wday], t.tm_mday, _RFC1123_MONTHS[t.tm_mon - 1],
        t.tm_year, t.tm_hour, t.tm_min, t.tm_sec)


def _container_state_lines(label: str, state: Dict[str, Any]) -> List[str]:
    """按真实 kubectl describe 的多行块格式渲染 State / Last State。

    对应 kubectl describe.go 的 describeStatus：状态名单独一行，
    Reason/Message/Exit Code/Signal/Started/Finished 缩进一层逐行输出，
    而不是压成 "Terminated (Exit Code: 1, Reason: Error)" 单行。
    值列对齐到第 20 列，与 Ready/Restart Count 等既有字段一致。
    """
    pad = "    %s:" % label
    head = pad + " " * (20 - len(pad))
    sub = "      "
    lines: List[str] = []
    if state.get("running"):
        lines.append(head + "Running")
        started = state["running"].get("startedAt", "")
        if started:
            lines.append(sub + "Started:" + " " * 6 + _rfc1123z(started))
    elif state.get("waiting"):
        lines.append(head + "Waiting")
        reason = state["waiting"].get("reason", "")
        if reason:
            lines.append(sub + "Reason:" + " " * 7 + reason)
    elif state.get("terminated"):
        t = state["terminated"]
        lines.append(head + "Terminated")
        reason = t.get("reason", "")
        if reason:
            lines.append(sub + "Reason:" + " " * 7 + reason)
        message = t.get("message", "")
        if message:
            lines.append(sub + "Message:" + " " * 6 + message)
        lines.append(sub + "Exit Code:" + " " * 4 + str(t.get("exitCode", 0)))
        signal = int(t.get("signal", 0) or 0)
        if signal > 0:
            lines.append(sub + "Signal:" + " " * 7 + str(signal))
        started = t.get("startedAt", "")
        finished = t.get("finishedAt", "")
        if started:
            lines.append(sub + "Started:" + " " * 6 + _rfc1123z(started))
        if finished:
            lines.append(sub + "Finished:" + " " * 5 + _rfc1123z(finished))
    else:
        lines.append(head + "<none>")
    return lines


def _events_for(pod_name: str, cfg: Dict[str, Any], namespace: str) -> List[Dict[str, Any]]:
    """取某个 Pod 相关的事件。

    事件是按 Pod 维度生成的，因此直接用当前 Pod 名生成一份，
    这样每个副本的事件都能对上号。
    """
    if cfg.get("type") == "none":
        return []
    return build_events(cfg, namespace, pod=pod_name)


def describe_deployment(dep: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    """生成 kubectl describe deployment 的输出。"""
    meta = dep["metadata"]
    spec = dep["spec"]
    status = dep["status"]
    lines: List[str] = []
    lines.append("Name:                   %s" % meta["name"])
    lines.append("Namespace:              %s" % meta.get("namespace", DEFAULT_NAMESPACE))
    labels = meta.get("labels", {}) or {}
    lines.append("Labels:                 %s" % (", ".join("%s=%s" % (k, v) for k, v in labels.items()) or "<none>"))
    lines.append("Selector:               %s" % (_selector_text(spec.get("selector")) or "<none>"))
    lines.append("Replicas:               %d desired | %d updated | %d total | %d ready | %d available"
                 % (
                     spec.get("replicas", 0),
                     status.get("updatedReplicas", 0),
                     status.get("replicas", 0),
                     status.get("readyReplicas", 0),
                     status.get("availableReplicas", 0),
                 ))
    strategy = spec.get("strategy") or {}
    stype = strategy.get("type", "RollingUpdate")
    lines.append("StrategyType:           %s" % stype)
    if stype == "RollingUpdate":
        ru = strategy.get("rollingUpdate") or {}
        max_unavail = ru.get("maxUnavailable", "25%")
        max_surge = ru.get("maxSurge", "25%")
        lines.append("RollingUpdateStrategy:   %s max unavailable, %s max surge"
                     % (max_unavail, max_surge))
    lines.append("")
    lines.append("Pod Template:")
    lines.append("  Labels:  %s" % (", ".join("%s=%s" % (k, v) for k, v in labels.items()) or "<none>"))
    lines.append("  Containers:")
    for c in spec["template"]["spec"]["containers"]:
        lines.append("   %s:" % c["name"])
        lines.append("    Image:  %s" % c["image"])
        # 真实 kubectl describe deployment 的容器段有 Port/Ports 行
        # （describeContainerBasicInfo）：单端口是 Port: 8080/TCP，
        # 多端口是 Ports: 逗号分隔，未声明端口是 Port: <none>。
        cports = c.get("ports", []) or []
        port_strs = ["%s/%s" % (p.get("containerPort", ""), p.get("protocol", "TCP"))
                     for p in cports]
        if len(port_strs) > 1:
            lines.append("    Ports:  %s" % ", ".join(port_strs))
        else:
            lines.append("    Port:   %s" % (port_strs[0] if port_strs else "<none>"))
        requests = (c.get("resources", {}) or {}).get("requests", {}) or {}
        if requests:
            lines.append("    Requests:")
            for k, v in requests.items():
                lines.append("      %-6s  %s" % (k, v))
        limits = (c.get("resources", {}) or {}).get("limits", {}) or {}
        if limits:
            lines.append("    Limits:")
            for k, v in limits.items():
                lines.append("      %-6s  %s" % (k, v))
        # 环境变量必须列出来：某些关卡的根因就是"env 列表里少了一项配置"，
        # 玩家要在 describe deployment 的输出里直接看出缺了什么。
        env_lines = _container_env_lines({"spec": {"containers": [c]}}, c["name"])
        if env_lines:
            lines.append("    Environment:")
            lines.extend(env_lines)
        # 探针配置同样必须列出来：探针路径写错、阈值过严这类故障，
        # 玩家要能在这里直接看到 path、port、timeoutSeconds、failureThreshold。
        lines.extend(_probe_lines({"spec": {"containers": [c]}}, c["name"], indent="    "))
        # 卷挂载也要列出来：ConfigMap 缺失这类故障能从这里看到引用了哪个对象。
        for mount in c.get("volumeMounts", []) or []:
            lines.append("    Mounts:  %s -> %s (%s)"
                         % (mount.get("name", ""), mount.get("mountPath", ""),
                            "read-only" if mount.get("readOnly") else "read-write"))
    # 调度约束也要列出来：污点/容忍是调度类故障的成因与解法，
    # 玩家要能在 describe deployment 里确认 toleration 有没有配对。
    template_spec = spec.get("template", {}).get("spec", {}) or {}
    tolerations = template_spec.get("tolerations") or []
    if tolerations:
        lines.append("    Tolerations:")
        for t in tolerations:
            lines.append("      %s: %s operator: %s effect: %s"
                         % (t.get("key", ""), t.get("value", ""),
                            t.get("operator", "Equal"), t.get("effect", "")))
    node_selector = template_spec.get("nodeSelector") or {}
    if node_selector:
        lines.append("    Node Selector:")
        for k, v in node_selector.items():
            lines.append("      %s: %s" % (k, v))
    affinity = template_spec.get("affinity")
    if affinity:
        lines.append("    Affinity:  %s" % ", ".join(sorted(affinity.keys())))
    lines.append("")
    lines.append("Events:")
    lines.append("  Type     Reason     Age   From               Message")
    lines.append("  ----     ------     ----  ----               -------")
    lines.append("  Normal   ScalingReplicaSet  12m  deployment-controller  Scaled up replica set %s-%s to %d"
                 % (meta["name"], _pod_template_hash(meta["name"]), spec.get("replicas", 1)))
    return "\n".join(lines)


def _format_label_selector(sel: Dict[str, Any]) -> str:
    """按 metav1.FormatLabelSelector 的形态渲染标签选择器（键排序）。"""
    sel = sel or {}
    if not isinstance(sel, dict):
        return str(sel)
    parts: List[str] = []
    match_labels = sel.get("matchLabels") or {}
    parts.extend("%s=%s" % (k, v) for k, v in sorted(match_labels.items()))
    for expr in sel.get("matchExpressions") or []:
        key = expr.get("key", "")
        op = expr.get("operator", "")
        vals = ",".join(expr.get("values") or [])
        if op == "In":
            parts.append("%s in (%s)" % (key, vals))
        elif op == "NotIn":
            parts.append("%s notin (%s)" % (key, vals))
        elif op == "Exists":
            parts.append(key)
        elif op == "DoesNotExist":
            parts.append("!%s" % key)
    if not parts:
        parts.extend("%s=%s" % (k, v) for k, v in sorted(sel.items())
                     if k not in ("matchLabels", "matchExpressions"))
    return ",".join(parts)


def _netpol_rule_lines(rules: List[Dict[str, Any]], direction: str) -> List[str]:
    """渲染 ingress/egress 规则块（printNetworkPolicySpecIngressFrom/EgressTo）。

    每条规则先列 To Port（端口/协议），再列 From/To（来源/目的选择器）；
    空规则列表渲染成 <none> (Selected pods are isolated for ... connectivity)。
    """
    if not rules:
        return ["    <none> (Selected pods are isolated for %s connectivity)" % direction]
    out: List[str] = []
    ingress = direction == "ingress"
    for i, rule in enumerate(rules):
        ports = rule.get("ports") or []
        if not ports:
            out.append("    To Port: <any> (traffic allowed to all ports)")
        else:
            for p in ports:
                proto = p.get("protocol") or "TCP"
                port = p.get("port", "")
                end_port = p.get("endPort")
                if end_port:
                    out.append("    To Port Range: %s-%s/%s" % (port, end_port, proto))
                else:
                    out.append("    To Port: %s/%s" % (port, proto))
        peers = (rule.get("from") if ingress else rule.get("to")) or []
        if not peers:
            out.append("    From: <any> (traffic not restricted by source)" if ingress
                       else "    To: <any> (traffic not restricted by destination)")
        else:
            for peer in peers:
                out.append("    From:" if ingress else "    To:")
                pod_sel = peer.get("podSelector")
                ns_sel = peer.get("namespaceSelector")
                if pod_sel is not None and ns_sel is not None:
                    out.append("      NamespaceSelector: %s" % _format_label_selector(ns_sel))
                    out.append("      PodSelector: %s" % _format_label_selector(pod_sel))
                elif pod_sel is not None:
                    out.append("      PodSelector: %s" % _format_label_selector(pod_sel))
                elif ns_sel is not None:
                    out.append("      NamespaceSelector: %s" % _format_label_selector(ns_sel))
                elif peer.get("ipBlock"):
                    ipb = peer.get("ipBlock") or {}
                    out.append("      IPBlock:")
                    out.append("        CIDR: %s" % ipb.get("cidr", ""))
                    out.append("        Except: %s" % ", ".join(ipb.get("except") or []))
        if i != len(rules) - 1:
            out.append("    ----------")
    return out


def describe_networkpolicy(obj: Dict[str, Any]) -> str:
    """真实 kubectl describe netpol 格式（kubectl describe.go describeNetworkPolicy）。

    Spec 段不是 YAML 清单体：PodSelector 是一行标签文本，
    ingress/egress 渲染成 Allowing ... traffic 规则块，
    未声明的方向渲染 Not affecting ... traffic，末行 Policy Types。
    """
    meta = obj.get("metadata", {}) or {}
    spec = obj.get("spec", {}) or {}
    lines: List[str] = []
    lines.append("Name:         %s" % meta.get("name", ""))
    lines.append("Namespace:    %s" % meta.get("namespace", DEFAULT_NAMESPACE))
    created = meta.get("creationTimestamp") or now_stamp(-720)
    lines.append("Created on:   %s" % created)
    labels = meta.get("labels", {}) or {}
    lines.append("Labels:       %s" % (",".join(
        "%s=%s" % (k, v) for k, v in sorted(labels.items())) or "<none>"))
    annotations = meta.get("annotations", {}) or {}
    lines.append("Annotations:  %s" % (",".join(
        "%s=%s" % (k, v) for k, v in sorted(annotations.items())) or "<none>"))
    lines.append("Spec:")
    sel_text = _format_label_selector(spec.get("podSelector", {}) or {})
    if sel_text:
        lines.append("  PodSelector:     %s" % sel_text)
    else:
        lines.append("  PodSelector:     <none> (Allowing the specific traffic to all pods in this namespace)")
    policy_types = spec.get("policyTypes") or ["Ingress"]
    if "Ingress" in policy_types:
        lines.append("  Allowing ingress traffic:")
        lines.extend(_netpol_rule_lines(spec.get("ingress") or [], "ingress"))
    else:
        lines.append("  Not affecting ingress traffic")
    if "Egress" in policy_types:
        lines.append("  Allowing egress traffic:")
        lines.extend(_netpol_rule_lines(spec.get("egress") or [], "egress"))
    else:
        lines.append("  Not affecting egress traffic")
    lines.append("  Policy Types: %s" % ", ".join(policy_types))
    return "\n".join(lines)


def describe_node(node: Dict[str, Any]) -> str:
    """生成 kubectl describe node 的输出。

    节点标签必须渲染出来——亲和性故障的判据是
    "模板要求的标签在集群里没有"，玩家要能在 describe 里直接看到。
    """
    meta = node.get("metadata", {}) or {}
    spec = node.get("spec", {}) or {}
    status = node.get("status", {}) or {}
    labels = meta.get("labels", {}) or {}
    lines: List[str] = []
    lines.append("Name:               %s" % meta.get("name", ""))
    lines.append("Roles:              %s" % (meta.get("labels", {}) or {}).get("node-role", "<none>"))
    lines.append("Labels:             %s" % (", ".join(
        "%s=%s" % (k, v) for k, v in sorted(labels.items())) or "<none>"))
    lines.append("ProviderID:         %s" % spec.get("providerID", ""))
    taints = spec.get("taints") or []
    if taints:
        lines.append("Taints:             %s" % ", ".join(
            "%s=%s:%s" % (t.get("key", ""), t.get("value", ""), t.get("effect", ""))
            for t in taints))
    else:
        lines.append("Taints:             <none>")
    lines.append("Conditions:")
    for c in status.get("conditions", []) or []:
        lines.append("  %-16s %s" % (c.get("type", ""), c.get("status", "")))
    alloc = status.get("allocatable", {}) or {}
    cap = status.get("capacity", {}) or {}
    if not cap:
        cap = {"cpu": "8", "memory": "32Gi", "pods": "110"}
    if not alloc:
        alloc = dict(cap)
    lines.append("Capacity:")
    for k, v in sorted(cap.items()):
        lines.append("  %-14s %s" % (k, v))
    lines.append("Allocatable:")
    for k, v in sorted(alloc.items()):
        lines.append("  %-14s %s" % (k, v))
    lines.append("Events:             <none>")
    return "\n".join(lines)


def describe_lease(lease: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    """生成 kubectl describe lease 的输出。

    协调类故障（脑裂）的全部可观测信号都在这个对象上。双写模型按真实 kubectl
    的 Spec 段渲染（Holder Identity / Lease Duration Seconds / Renew Time /
    Lease Transitions），不含自造的 Lease State 行（审计 B30/E6）。
    """
    meta = lease.get("metadata", {}) or {}
    spec = lease.get("spec", {}) or {}
    duration = int(spec.get("leaseDurationSeconds", 15) or 15)
    renew = spec.get("renewTime", "") or ""
    lines: List[str] = []
    lines.append("Name:              %s" % meta.get("name", ""))
    lines.append("Namespace:         %s" % meta.get("namespace", DEFAULT_NAMESPACE))
    lines.append("Labels:            %s" % (", ".join(
        "%s=%s" % (k, v) for k, v in (meta.get("labels") or {}).items()) or "<none>"))
    lines.append("Annotations:       %s" % (", ".join(
        "%s=%s" % (k, v) for k, v in (meta.get("annotations") or {}).items()) or "<none>"))
    if cfg.get("split_brain_mode") == "double_write":
        lines.append("Spec:")
        lines.append("  Acquire Time:            %s" % (spec.get("acquireTime", "") or "<none>"))
        lines.append("  Holder Identity:         %s" % (spec.get("holderIdentity", "") or "<none>"))
        lines.append("  Lease Duration Seconds:  %d" % duration)
        lines.append("  Lease Transitions:       %s" % spec.get("leaseTransitions", 0))
        lines.append("  Renew Time:              %s" % (renew or "<none>"))
        lines.append("Events:            <none>")
        return "\n".join(lines)
    # 旧模型（仅 selftest 合成用例）：保留 Lease State 行以兼容既有断言。
    lines.append("Status:")
    lines.append("  Holder Identity:  %s" % (spec.get("holderIdentity", "") or "<none>"))
    lines.append("  Lease Duration:   %ds" % duration)
    lines.append("  Acquire Time:     %s" % (spec.get("acquireTime", "") or "<none>"))
    lines.append("  Renew Time:       %s" % (renew or "<none>"))
    if renew:
        lines.append("  Lease State:      %s" % _lease_age_text(renew, duration))
    lines.append("  Lease Transitions: %s" % spec.get("leaseTransitions", 0))
    lines.append("Events:            <none>")
    return "\n".join(lines)


def describe_replicaset(rs: Dict[str, Any], cfg: Dict[str, Any], namespace: str) -> str:
    """生成 kubectl describe replicaset 的输出。

    配额准入拒绝时 FailedCreate 事件挂在 ReplicaSet 上（不是 Pod，Pod 根本没被
    创建），玩家要能 describe rs 看到这条事件（审计 C11）。
    """
    meta = rs.get("metadata", {}) or {}
    spec = rs.get("spec", {}) or {}
    status = rs.get("status", {}) or {}
    labels = meta.get("labels", {}) or {}
    selector = {k: v for k, v in labels.items() if k != "pod-template-hash"}
    lines: List[str] = []
    lines.append("Name:           %s" % meta.get("name", ""))
    lines.append("Namespace:      %s" % meta.get("namespace", namespace))
    lines.append("Selector:       %s" % (_selector_text(selector) or "<none>"))
    lines.append("Labels:         %s" % (", ".join("%s=%s" % (k, v) for k, v in labels.items()) or "<none>"))
    lines.append("Replicas:       %d current / %d desired" % (
        int(status.get("replicas", 0)), int(spec.get("replicas", 0))))
    lines.append("Pods Status:    %d Running / %d Waiting / %d Succeeded / %d Failed" % (
        int(status.get("readyReplicas", 0)), 0, 0, 0))
    lines.append("Events:")
    lines.append("  Type     Reason        Age   From                    Message")
    lines.append("  ----     ------        ----  ----                    -------")
    evs = [e for e in build_events(cfg, namespace, pod=None)
           if (e.get("involvedObject", {}) or {}).get("name") == meta.get("name")]
    if not evs:
        lines.append("  <none>")
    for e in evs:
        lines.append("  %-8s %-13s %-5s %-23s %s" % (
            e.get("type", "Normal"), e.get("reason", ""),
            _short_age(e.get("lastTimestamp", "")), e.get("source", ""),
            e.get("message", "")))
    return "\n".join(lines)


def describe_service(svc: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    """生成 kubectl describe service 的输出。"""
    meta = svc["metadata"]
    spec = svc.get("spec") or {}
    lines: List[str] = []
    lines.append("Name:              %s" % meta["name"])
    lines.append("Namespace:         %s" % meta.get("namespace", DEFAULT_NAMESPACE))
    lines.append("Selector:          %s" % _selector_to_string(spec.get("selector") or {}))
    lines.append("Type:              %s" % spec.get("type", "ClusterIP"))
    # 端口必须渲染出来：Service 的 targetPort 与容器实际监听的端口对不上，
    # 是"Pod 全绿但流量进不来"这类故障的关键判据。
    # 玩家要在 describe svc 里直接看到 port 与 targetPort 两个数字，
    # 再和 describe deployment 的 containerPort 对照。
    ports = spec.get("ports", []) or []
    if ports:
        lines.append("Ports:")
        for p in ports:
            lines.append("  Port:        %s/%s -> %s (protocol %s)" % (
                p.get("name", ""), p.get("port", ""),
                p.get("targetPort", p.get("port", "")),
                p.get("protocol", "TCP")))
    else:
        lines.append("Ports:            <none>")
    lines.append("IP Family Policy:  SingleStack")
    lines.append("IP Families:       IPv4")
    lines.append("Session Affinity:  None")
    lines.append("Events:")
    lines.append("  <none>")
    return "\n".join(lines)


# 访问模式全称到 kubectl describe pvc 缩写（printers.go 的 shortAccessMode）。
_ACCESS_MODE_SHORT = {
    "ReadWriteOnce": "RWO",
    "ReadOnlyMany": "ROX",
    "ReadWriteMany": "RWX",
    "ReadWriteOncePod": "RWOP",
}


def _find_storageclass(name: str) -> Optional[Dict[str, Any]]:
    """跨命名空间找一个 StorageClass（集群级对象）。"""
    if not name:
        return None
    for ns in list_namespaces():
        sc = load_namespace(ns).get("resources", {}).get("storageclasses", {}).get(name)
        if sc is not None:
            return sc
    return None


def describe_pvc(pvc: Dict[str, Any], cfg: Dict[str, Any], namespace: str,
                 ns_data: Dict[str, Any]) -> str:
    """生成 kubectl describe pvc 的输出，含供应者 Events 段。

    PVC 绑定失败的排查落在 describe pvc 的 Events：存储类找不到、供应者报错、
    访问模式冲突都写在这里。Bound 的 PVC 渲染 ProvisioningSucceeded（供应者
    成功创建了卷），供应者名取自对应 StorageClass 的 provisioner。
    """
    meta = pvc.get("metadata", {}) or {}
    spec = pvc.get("spec", {}) or {}
    status = pvc.get("status", {}) or {}
    name = meta.get("name", "")
    sc_name = spec.get("storageClassName", "") or ""
    sc = _find_storageclass(sc_name)
    provisioner = (sc or {}).get("provisioner", "") if sc else ""
    phase = status.get("phase", "Bound")
    volume = spec.get("volumeName", "") or status.get("volumeName", "")
    if not volume and phase == "Bound":
        # 与 get pvc 表格一致：Bound 的 PVC 默认绑到 pv-001（模拟器口径）。
        volume = "pv-001"
    capacity = ((spec.get("resources", {}) or {}).get("requests", {}) or {}).get("storage", "")
    modes = spec.get("accessModes", []) or []
    mode_short = ",".join(_ACCESS_MODE_SHORT.get(m, m) for m in modes)
    labels = meta.get("labels", {}) or {}

    lines: List[str] = []
    lines.append("Name:          %s" % name)
    lines.append("Namespace:     %s" % meta.get("namespace", namespace))
    lines.append("StorageClass:  %s" % (sc_name or "<none>"))
    lines.append("Status:        %s" % phase)
    lines.append("Volume:        %s" % (volume or "<none>"))
    lines.append("Labels:        %s" % (", ".join("%s=%s" % (k, v) for k, v in labels.items()) or "<none>"))
    # Bound 的 PVC 带绑定完成注解与供应者注解（真实集群由控制器写入）。
    annotations = dict(meta.get("annotations", {}) or {})
    if phase == "Bound":
        annotations.setdefault("pv.kubernetes.io/bind-completed", "yes")
        annotations.setdefault("pv.kubernetes.io/bound-by-controller", "yes")
        if provisioner:
            annotations.setdefault("volume.beta.kubernetes.io/storage-provisioner", provisioner)
    if annotations:
        items = sorted(annotations.items())
        lines.append("Annotations:   %s: %s" % items[0])
        for k, v in items[1:]:
            lines.append("               %s: %s" % (k, v))
    else:
        lines.append("Annotations:   <none>")
    lines.append("Finalizers:    [kubernetes.io/pvc-protection]")
    lines.append("Capacity:      %s" % (capacity or "<none>"))
    lines.append("Access Modes:  %s" % (mode_short or "<none>"))
    lines.append("VolumeMode:    %s" % spec.get("volumeMode", "Filesystem"))
    # Used By：引用这个 PVC 的 Pod（按卷的 claimName 匹配）。
    used_by: List[str] = []
    for pod in (ns_data.get("resources", {}).get("pods", {}) or {}).values():
        for vol in (pod.get("spec", {}).get("volumes", []) or []):
            claim = (vol.get("persistentVolumeClaim", {}) or {}).get("claimName", "")
            if claim == name:
                used_by.append(pod.get("metadata", {}).get("name", ""))
                break
    lines.append("Used By:       %s" % (", ".join(sorted(used_by)) if used_by else "<none>"))
    lines.append("Events:")
    lines.append("  Type    Reason                 Age   From                              Message")
    lines.append("  ----    ------                 ----  ----                              -------")
    if phase == "Bound" and provisioner:
        lines.append("  Normal  ProvisioningSucceeded  %s   %s   Successfully provisioned volume %s"
                     % (_age_of(pvc), provisioner, volume or "pv-001"))
    elif phase == "Bound":
        lines.append("  Normal  ProvisioningSucceeded  %s   persistentvolume-controller   Successfully assigned volume %s"
                     % (_age_of(pvc), volume or "pv-001"))
    else:
        lines.append("  Normal  ExternalProvisioning   %s   persistentvolume-controller   Waiting for a volume to be created, either by external provisioner \"%s\" or manually created by system administrator"
                     % (_age_of(pvc), provisioner or "<none>"))
    return "\n".join(lines)


def describe_storageclass(sc: Dict[str, Any]) -> str:
    """生成 kubectl describe storageclass 的输出。"""
    meta = sc.get("metadata", {}) or {}
    annotations = meta.get("annotations", {}) or {}
    is_default = str(annotations.get("storageclass.kubernetes.io/is-default-class", "")).lower() == "true"
    params = sc.get("parameters", {}) or {}
    mount_opts = sc.get("mountOptions", []) or []
    lines: List[str] = []
    lines.append("Name:                  %s" % meta.get("name", ""))
    lines.append("IsDefaultClass:        %s" % ("Yes" if is_default else "No"))
    if annotations:
        items = sorted(annotations.items())
        lines.append("Annotations:           %s=%s" % items[0])
        for k, v in items[1:]:
            lines.append("                       %s=%s" % (k, v))
    else:
        lines.append("Annotations:           <none>")
    lines.append("Provisioner:           %s" % sc.get("provisioner", ""))
    lines.append("Parameters:            %s" % (", ".join("%s=%s" % (k, v) for k, v in sorted(params.items())) or "<none>"))
    lines.append("AllowVolumeExpansion:  %s" % ("true" if sc.get("allowVolumeExpansion") else "false"))
    lines.append("MountOptions:          %s" % (", ".join(mount_opts) or "<none>"))
    lines.append("ReclaimPolicy:         %s" % sc.get("reclaimPolicy", "Delete"))
    lines.append("VolumeBindingMode:     %s" % sc.get("volumeBindingMode", "Immediate"))
    lines.append("Events:                <none>")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 命令实现
# --------------------------------------------------------------------------

class FakeK8s:
    """kubectl 子集模拟器。"""

    def __init__(self, stdout=None, stderr=None):
        # 注意：不能用 `stdout or sys.stdout`——空的 StringIO 是 falsy 的，
        # 会静默回退到 sys.stdout，导致调用方拿不到输出（Web 后端就是这样中招的）。
        # 这里必须显式判断 None。
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr

    # -- 辅助 ------------------------------------------------------------
    def _out(self, text: str) -> None:
        if text:
            self.stdout.write(text.rstrip("\n") + "\n")

    def _err(self, text: str) -> int:
        self.stderr.write(text.rstrip("\n") + "\n")
        return 1

    def _cfg(self) -> Dict[str, Any]:
        meta = load_meta()
        return fault_config(meta.get("fault", {}) or {"type": "crash_loop_backoff"})

    # -- get -------------------------------------------------------------
    def cmd_get(self, kind: str, namespace: Optional[str], selector: Optional[str],
                output: Optional[str], name: Optional[str], all_namespaces: bool,
                show_labels: bool = False, field_selector: Optional[str] = None) -> int:
        rkind = resolve_kind(kind)
        cfg = self._cfg()
        # events 的 field-selector：真实 kubectl 用 --field-selector reason=X 过滤。
        # 经 game.py 路由时该 flag 会被丢弃、其值 "reason=X" 落到 name 上，
        # 所以这里对 events 额外认 name 里的字段选择器写法（含 "=" 且键是事件字段）。
        if rkind == "events":
            if not field_selector and name and _looks_like_event_field_selector(name):
                field_selector = name
                name = None
        if rkind == "namespaces":
            ns_data = {"namespace": "", "resources": {"namespaces": {}}}
            meta = load_meta()
            for ns in meta.get("namespaces", []) or list_namespaces():
                ns_data["resources"]["namespaces"][ns] = {
                    "metadata": {"name": ns},
                    "status": {"phase": "Active"},
                }
            items = [{"ns": v} for v in ns_data["resources"]["namespaces"].values()]
            if name:
                items = [it for it in items if it["ns"]["metadata"]["name"] == name]
                if not items:
                    return self._err('Error from server (NotFound): namespaces "%s" not found' % name)
            return self._render(rkind, items, cfg, output, namespace, show_labels,
                                single=bool(name))
        if rkind == "nodes":
            nodes: Dict[str, Any] = {}
            for ns in list_namespaces():
                nd = load_namespace(ns)
                nodes.update(nd.get("resources", {}).get("nodes", {}))
            items = [{"node": v} for v in nodes.values()]
            if name:
                items = [it for it in items if it["node"]["metadata"]["name"] == name]
                if not items:
                    return self._err('Error from server (NotFound): nodes "%s" not found' % name)
            return self._render(rkind, items, cfg, output, namespace, show_labels,
                                single=bool(name))
        if rkind == "storageclasses":
            # 集群级对象：跨命名空间聚合（与 Node 同）。
            scs: Dict[str, Any] = {}
            for ns in list_namespaces():
                nd = load_namespace(ns)
                scs.update(nd.get("resources", {}).get("storageclasses", {}))
            items = [{"sc": v} for v in scs.values()]
            if name:
                items = [it for it in items if it["sc"]["metadata"]["name"] == name]
                if not items:
                    return self._err('Error from server (NotFound): storageclasses.storage.k8s.io "%s" not found' % name)
            return self._render(rkind, items, cfg, output, namespace, show_labels,
                                single=bool(name))

        namespaces = list_namespaces() if all_namespaces else [namespace or DEFAULT_NAMESPACE]
        collected: Dict[str, Any] = {}
        for ns in namespaces:
            ns_data = load_namespace(ns)
            bucket = ns_data.get("resources", {}).get(rkind, {})
            for key, obj in bucket.items():
                collected["%s/%s" % (ns, key)] = (ns, obj)

        if name:
            matched = []
            for ns in namespaces:
                ns_data = load_namespace(ns)
                obj = ns_data.get("resources", {}).get(rkind, {}).get(name)
                if obj is not None:
                    matched.append((ns, obj))
            if not matched:
                return self._err('Error from server (NotFound): %s "%s" not found' % (rkind, name))
            collected = {"%s/%s" % (ns, name): (ns, obj) for ns, obj in matched}

        items = []
        for key, (ns, obj) in sorted(collected.items()):
            labels = (obj.get("metadata", {}) or {}).get("labels", {}) or {}
            if not match_labels(labels, selector):
                continue
            if rkind == "events" and field_selector and not _event_matches_field_selector(obj, field_selector):
                continue
            items.append({"ns": ns, "obj": obj, _RENDER_ITEM_KEY.get(rkind, rkind): obj})
        if rkind == "pods":
            # Pod 的 status 是模拟推导出来的，存盘时是空的。
            # 输出 json/yaml/jsonpath 之前必须把推导出的 status 填进去，
            # 否则 kubectl get pod -o jsonpath='{.items[*].status.phase}' 会拿到空。
            for item in items:
                item["obj"]["status"] = pod_status_text(cfg, item["obj"])
        return self._render(rkind, items, cfg, output, namespace, show_labels,
                            single=bool(name))

    def _render(self, rkind: str, items: List[Dict[str, Any]], cfg: Dict[str, Any],
                output: Optional[str], namespace: Optional[str],
                show_labels: bool = False, single: bool = False) -> int:
        # 表格渲染按 kind 取固定键名（item["node"] / item["pod"]……），
        # 但 yaml/json 分支读的是 item["obj"]。两边不一致的话，
        # 节点这类资源渲染出来就是空的 {}。
        # 所以这里先补齐 obj 键，两条路径就一致了。
        for item in items:
            if "obj" not in item:
                for key in ("node", "pod", "dep", "svc", "cm", "secret", "ep",
                            "rs", "pvc", "quota", "lease", "netpol", "ing",
                            "pdb", "hpa", "ns", "event", "sc"):
                    if key in item:
                        item["obj"] = item[key]
                        break
        if not items:
            if output in ("json", "yaml"):
                self._out(render_yaml({"apiVersion": "v1", "items": []}) if output == "yaml"
                          else json.dumps({"apiVersion": "v1", "items": []}, ensure_ascii=False, indent=2))
            elif output and output.startswith("jsonpath"):
                self._out("")
            else:
                self._out("No resources found")
            return 0

        if output in ("json", "yaml"):
            # 真实 kubectl：指定 name 取单个对象时，-o yaml/json 顶层直接是
            # 对象本身（data/spec 在顶层），不包 kind: List/items；
            # 不带 name 的复数查询才返回 List。
            if single and len(items) == 1:
                obj = dict(items[0].get("obj", {}))
                api, kind_name = _SINGLE_OBJECT_GVK.get(rkind, ("v1", rkind))
                obj.setdefault("apiVersion", api)
                obj.setdefault("kind", kind_name)
                if output == "json":
                    payload = {"kind": obj.pop("kind"), "apiVersion": obj.pop("apiVersion")}
                    payload.update(obj)
                    self._out(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    # kubectl -o yaml 的键按字母序输出（apiVersion/data/kind/metadata）。
                    payload = {k: obj[k] for k in sorted(obj)}
                    self._out(render_yaml(payload))
                return 0
            payload = {
                "apiVersion": "v1",
                "kind": "List",
                "items": [item.get("obj", {}) for item in items],
            }
            if output == "json":
                self._out(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                self._out(render_yaml(payload))
            return 0
        if output and output.startswith("jsonpath"):
            expr = output.split("=", 1)[1] if "=" in output else output[len("jsonpath"):]
            payload = {
                "apiVersion": "v1",
                "kind": "List",
                "items": [item.get("obj", {}) for item in items],
            }
            value = jsonpath_eval(payload, expr)
            # 真实 kubectl 对单个具名资源用 -o jsonpath='{.spec.x}' 时，
            # 表达式是相对该对象本身求值的，不带 items 前缀。
            # 这里对 List 包装做兼容：表达式不以 .items 开头时，逐个对象求值并合并。
            stripped = expr.strip().lstrip("{").lstrip()
            if not stripped.startswith(".items") and (value is None or value == "" or value == []):
                merged: List[Any] = []
                for obj in payload["items"]:
                    sub = jsonpath_eval(obj, expr)
                    if isinstance(sub, list):
                        merged.extend(sub)
                    elif sub not in (None, ""):
                        merged.append(sub)
                value = merged
            self._out(format_jsonpath_value(value))
            return 0
        if output == "wide":
            self._out(render_table(rkind, items, cfg, wide=True,
                                   namespace=namespace or DEFAULT_NAMESPACE,
                                   show_labels=show_labels))
            return 0
        if output in ("name",):
            for item in items:
                self._out(item.get("obj", {}).get("metadata", {}).get("name", ""))
            return 0
        self._out(render_table(rkind, items, cfg, wide=False,
                               namespace=namespace or DEFAULT_NAMESPACE,
                               show_labels=show_labels))
        return 0

    # -- describe --------------------------------------------------------
    def cmd_describe(self, kind: str, name: str, namespace: Optional[str]) -> int:
        cfg = self._cfg()
        ns = namespace or DEFAULT_NAMESPACE
        rkind = resolve_kind(kind)
        if rkind == "pods":
            pod = load_namespace(ns).get("resources", {}).get("pods", {}).get(name)
            if pod is None:
                pod = self._find_in_namespaces("pods", name)
            if pod is None:
                return self._err('Error from server (NotFound): pods "%s" not found' % name)
            self._out(describe_pod(pod, cfg))
            return 0
        if rkind == "deployments":
            dep = load_namespace(ns).get("resources", {}).get("deployments", {}).get(name)
            if dep is None:
                dep = self._find_in_namespaces("deployments", name)
            if dep is None:
                return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
            self._out(describe_deployment(dep, cfg))
            return 0
        if rkind == "services":
            svc = load_namespace(ns).get("resources", {}).get("services", {}).get(name)
            if svc is None:
                svc = self._find_in_namespaces("services", name)
            if svc is None:
                return self._err('Error from server (NotFound): services "%s" not found' % name)
            self._out(describe_service(svc, cfg))
            return 0
        if rkind == "nodes":
            nodes = load_namespace(ns).get("resources", {}).get("nodes", {})
            node = nodes.get(name)
            if node is None:
                for cand_ns in list_namespaces():
                    cand = load_namespace(cand_ns).get("resources", {}).get("nodes", {}).get(name)
                    if cand is not None:
                        node = cand
                        break
            if node is None:
                return self._err('Error from server (NotFound): nodes "%s" not found' % name)
            self._out(describe_node(node))
            return 0
        if rkind == "networkpolicies":
            obj = load_namespace(ns).get("resources", {}).get(rkind, {}).get(name)
            if obj is None:
                obj = self._find_in_namespaces(rkind, name)
            if obj is None:
                return self._err('Error from server (NotFound): networkpolicies.networking.k8s.io "%s" not found' % name)
            self._out(describe_networkpolicy(obj))
            return 0
        if rkind in ("ingresses", "poddisruptionbudgets",
                     "horizontalpodautoscalers"):
            obj = load_namespace(ns).get("resources", {}).get(rkind, {}).get(name)
            if obj is None:
                obj = self._find_in_namespaces(rkind, name)
            if obj is None:
                return self._err('Error from server (NotFound): "%s" not found' % name)
            self._out(new_resources.describe(obj, rkind))
            return 0
        if rkind == "leases":
            lease = load_namespace(ns).get("resources", {}).get("leases", {}).get(name)
            if lease is None:
                lease = self._find_in_namespaces("leases", name)
            if lease is None:
                return self._err('Error from server (NotFound): coordination.k8s.io "%s" not found' % name)
            self._out(describe_lease(lease, cfg))
            return 0
        if rkind == "replicasets":
            rs = load_namespace(ns).get("resources", {}).get("replicasets", {}).get(name)
            if rs is None:
                rs = self._find_in_namespaces("replicasets", name)
            if rs is None:
                return self._err('Error from server (NotFound): replicasets.apps "%s" not found' % name)
            self._out(describe_replicaset(rs, cfg, ns))
            return 0
        if rkind == "pvc":
            ns_data = load_namespace(ns)
            pvc = ns_data.get("resources", {}).get("pvc", {}).get(name)
            if pvc is None:
                pvc = self._find_in_namespaces("pvc", name)
                if pvc is not None:
                    ns_data = load_namespace(pvc.get("metadata", {}).get("namespace", ns))
            if pvc is None:
                return self._err('Error from server (NotFound): persistentvolumeclaims "%s" not found' % name)
            self._out(describe_pvc(pvc, cfg, ns, ns_data))
            return 0
        if rkind == "storageclasses":
            sc = _find_storageclass(name)
            if sc is None:
                return self._err('Error from server (NotFound): storageclasses.storage.k8s.io "%s" not found' % name)
            self._out(describe_storageclass(sc))
            return 0
        return self._err("describe 暂不支持资源类型：%s" % kind)

    def _find_in_namespaces(self, rkind: str, name: str) -> Optional[Dict[str, Any]]:
        """在所有命名空间里找一个资源。"""
        for ns in list_namespaces():
            obj = load_namespace(ns).get("resources", {}).get(rkind, {}).get(name)
            if obj is not None:
                return obj
        return None

    # -- logs ------------------------------------------------------------
    def cmd_logs(self, pod: str, namespace: Optional[str], container: Optional[str],
                 previous: bool, tail: Optional[int], all_containers: bool,
                 selector: Optional[str] = None) -> int:
        """查看容器日志。

        支持按标签选择器批量查看：``kubectl logs -l app=web``。
        真实 kubectl 会把所有匹配 Pod 的日志依次打印出来，这里同样处理。
        """
        cfg = self._cfg()
        ns = namespace or DEFAULT_NAMESPACE

        # 按 selector 批量取日志
        if selector and not pod:
            pods = load_namespace(ns).get("resources", {}).get("pods", {})
            matched = [
                p for p in pods.values()
                if match_labels(p.get("metadata", {}).get("labels", {}) or {}, selector)
            ]
            if not matched:
                return self._err("No resources found")
            chunks = []
            for pod_obj in sorted(matched, key=lambda p: p["metadata"]["name"]):
                containers = pod_obj.get("spec", {}).get("containers", []) or []
                if container:
                    containers = [c for c in containers if c.get("name") == container]
                if not containers:
                    continue
                text = "\n".join(build_logs(cfg, pod_obj, c, previous) for c in containers)
                if text.strip():
                    chunks.append(text)
            self._out("\n".join(chunks))
            return 0

        pod_obj = load_namespace(ns).get("resources", {}).get("pods", {}).get(pod)
        if pod_obj is None:
            pod_obj = self._find_in_namespaces("pods", pod)
        if pod_obj is None:
            return self._err('Error from server (NotFound): pods "%s" not found' % pod)
        containers = pod_obj.get("spec", {}).get("containers", []) or []
        if container:
            containers = [c for c in containers if c.get("name") == container]
            if not containers:
                return self._err(
                    'Error from server (BadRequest): container "%s" is not valid for pod "%s"'
                    % (container, pod)
                )
        # 挂载类故障（ConfigMap/Secret 缺失）：容器从未创建，停在 ContainerCreating。
        # 真实 kubelet 对从未启动的容器取日志会报 waiting to start（kubelet_pods.go），
        # API server 包成 BadRequest。这里如实返回错误，而不是渲染历史业务日志。
        if cfg.get("type") in ("configmap_missing", "secret_missing") and _fault_applies_to_pod(cfg, pod_obj):
            for c in containers:
                if not _fault_applies_to_container(cfg, c.get("name", "")):
                    continue
                st = container_state_for(cfg, pod_obj, c)
                waiting = (st.get("state", {}) or {}).get("waiting", {}) or {}
                if waiting.get("reason"):
                    return self._err(
                        'Error from server (BadRequest): container "%s" in pod "%s" is waiting to start: %s'
                        % (c.get("name", ""), pod_obj.get("metadata", {}).get("name", pod), waiting["reason"])
                    )
        text = "\n".join(build_logs(cfg, pod_obj, c, previous) for c in containers)
        if tail is not None and tail >= 0:
            lines = text.splitlines()
            text = "\n".join(lines[-tail:]) if tail else ""
        self._out(text)
        return 0

    # -- exec ------------------------------------------------------------
    def cmd_exec(self, pod: str, namespace: Optional[str], container: Optional[str],
                 command: List[str]) -> int:
        """模拟 exec：只支持少量可验证的命令。"""
        cfg = self._cfg()
        ns = namespace or DEFAULT_NAMESPACE
        pod_obj = load_namespace(ns).get("resources", {}).get("pods", {}).get(pod)
        if pod_obj is None:
            pod_obj = self._find_in_namespaces("pods", pod)
        if pod_obj is None:
            return self._err('Error from server (NotFound): pods "%s" not found' % pod)
        cmd = " ".join(command).strip()
        if cmd == "cat /etc/hosts":
            self._out("127.0.0.1\tlocalhost")
            self._out("::1\tlocalhost")
            return 0
        if cmd == "cat /etc/resolv.conf":
            # 真实集群里的 resolv.conf：集群 DNS 地址与搜索域。
            # 搜索域是 <ns>.svc.cluster.local svc.cluster.local cluster.local
            # （早前第一域重复、缺 svc.cluster.local，审计 C16）。
            self._out("nameserver 10.96.0.10")
            self._out("search %s.svc.cluster.local svc.cluster.local cluster.local" % ns)
            self._out("options ndots:5")
            return 0
        if cmd in ("env", "printenv"):
            for c in pod_obj.get("spec", {}).get("containers", []) or []:
                for e in c.get("env", []) or []:
                    if "name" in e and "value" in e:
                        self._out("%s=%s" % (e["name"], e["value"]))
            return 0
        if cmd == "hostname":
            self._out(pod_obj["metadata"]["name"])
            return 0
        if cmd.startswith("cat "):
            path = cmd.split(None, 1)[1].strip()
            if path.endswith(("app-config", "config")) and cfg["type"] == "configmap_missing":
                self._err("cat: %s: No such file or directory" % path)
                return 1
            self._out("(模拟输出) 文件 %s 的内容" % path)
            return 0
        if cmd.split()[0] in ("curl", "wget"):
            # 主动探测：镜像里的 curl 打健康端点。容器没在跑则 exec 建不起连接。
            st = pod_status_text(cfg, pod_obj)
            if int(st.get("readyCount", 0)) <= 0:
                return self._err(
                    'error: unable to upgrade connection: container not running ("%s")'
                    % (pod_obj.get("spec", {}).get("containers", [{}])[0].get("name", "app"))
                )
            url = cmd.split()[-1]
            if "health" in url:
                self._out('{"status":"UP"}')
            else:
                self._out("(模拟) HTTP 200")
            return 0
        return self._err(
            "模拟 exec 不支持该命令：%s。可用命令：cat /etc/hosts、cat /etc/resolv.conf、env、hostname、cat <路径>、curl -s <url>"
            % cmd
        )

    # -- apply -----------------------------------------------------------
    def cmd_apply(self, filename: str, namespace: Optional[str]) -> int:
        """apply -f：把 manifest 合并进集群状态，并重新派生事件与 Endpoints。"""
        if not os.path.isfile(filename):
            return self._err('error: the path "%s" does not exist' % filename)
        try:
            manifests = load_manifests_from_paths([filename])
        except EngineError as exc:
            return self._err("error: %s" % exc)
        if not manifests:
            return self._err("error: 文件 %s 中没有可用的 manifest" % filename)

        meta = load_meta()
        cfg = fault_config(meta.get("fault", {}) or {"type": "crash_loop_backoff"})
        cluster = {"namespaces": {}, "meta": meta}
        # 先装载现有状态
        for ns in list_namespaces():
            cluster["namespaces"][ns] = load_namespace(ns)
        for manifest in manifests:
            kind = str(manifest.get("kind", "")).strip()
            name = str((manifest.get("metadata") or {}).get("name", "")).strip()
            if not kind or not name:
                continue
            ns = str((manifest.get("metadata") or {}).get("namespace") or namespace or DEFAULT_NAMESPACE)
            ns_data = cluster["namespaces"].setdefault(
                ns, {"namespace": ns, "resources": {}}
            )
            _materialize(cluster, ns_data, kind, str(manifest.get("apiVersion", "v1")), name, manifest, cfg)
        # 重新派生
        for ns in list(cluster["namespaces"].keys()):
            ns_data = cluster["namespaces"][ns]
            _sync_endpoints(cluster, ns_data, cfg)
            _sync_deployments(cluster, ns_data, cfg)
        # apply 也可能修好故障（例如提交了修正后的 Deployment 或补齐的 ConfigMap）
        meta["namespaces"] = list(cluster["namespaces"].keys())
        write_cluster(cluster)
        for ns in list(cluster["namespaces"].keys()):
            self._after_mutation(cluster["namespaces"][ns], ns)
        for manifest in manifests:
            name = str((manifest.get("metadata") or {}).get("name", "")).strip()
            self._out('%s/%s configured' % (str(manifest.get("kind", "")).lower(), name))
        return 0

    def _reevaluate_fault(self, ns_data: Dict[str, Any], ns: str) -> Optional[str]:
        """改动集群之后重新判定故障是否已被修好。

        这是引擎里**唯一**清除故障的入口。所有会改动集群的命令（apply、patch、
        set image、set env、scale、rollout undo 等）在改完之后都调用它，
        由故障类型自己的判据来决定是否修好。

        这样做的原因：修复路径必须是开放的。玩家用 apply 提交修正后的
        Deployment、用 patch 改 probes、用 scale 调整副本数，只要最终把集群
        改对了，就应该算修好——而不是绑定在某一条命令上。

        返回修复说明；未修好时返回 None。
        """
        meta = load_meta()
        fault = meta.get("fault", {}) or {}
        if not fault.get("type") or fault.get("type") == "none":
            return None
        cfg = fault_config(fault)
        resolved, reason = fault_is_resolved(cfg, ns_data)
        if not resolved:
            return None
        # 记下原始类型，rollout undo 要靠它把故障恢复回来
        fault["original_type"] = fault.get("type")
        fault["type"] = "none"
        fault["resolved_reason"] = reason
        meta["fault"] = fault
        save_meta(meta)
        return reason

    def _after_mutation(self, ns_data: Dict[str, Any], ns: str) -> None:
        """改动集群后的统一收尾。

        顺序很重要：
          1. 先判定故障是否已修好（判据是改完之后的集群状态）；
          2. 再用**最新**的故障配置重新派生就绪状态与 Service 后端；
          3. 重新生成事件——故障清除后旧的 FailedScheduling 事件必须消失，
             否则玩家修好了却还看到旧事件，会误判成"没修好"；
          4. 最后落盘。

        第 2 步必须用新配置，否则故障已清除时仍会按旧故障算出
        "Pod 未就绪、Service 无后端"。
        """
        self._reevaluate_fault(ns_data, ns)
        cfg = self._cfg()
        # 配额准入：故障还在时目标 Pod 不被创建；修好后补齐到期望副本数。
        _reconcile_quota_pods(ns_data, cfg)
        _assign_pod_nodes(ns_data, cfg, _all_node_names())
        _sync_deployments({"namespaces": {}}, ns_data, cfg)
        _sync_endpoints({"namespaces": {}}, ns_data, cfg)
        _regenerate_events(ns_data, cfg, ns)
        _record_template_revisions(ns_data, ns)
        save_namespace(ns, ns_data)

    # -- set image -------------------------------------------------------
    def cmd_set_image(self, target: str, image_spec: str, namespace: Optional[str]) -> int:
        """set image deployment/NAME CONTAINER=IMAGE"""
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        # 只加载一次：dep 必须与后面保存的 ns_data 是同一个对象
        ns_data = load_namespace(ns)
        dep = ns_data.get("resources", {}).get("deployments", {}).get(name)
        if dep is None:
            for candidate_ns in list_namespaces():
                candidate = load_namespace(candidate_ns)
                found = candidate.get("resources", {}).get("deployments", {}).get(name)
                if found is not None:
                    ns_data = candidate
                    ns = candidate_ns
                    dep = found
                    break
        if dep is None:
            return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        if "=" not in image_spec:
            return self._err('error: invalid image format "%s", expected container=image' % image_spec)
        container, _, image = image_spec.partition("=")
        containers = dep["spec"]["template"]["spec"]["containers"]
        found = False
        for c in containers:
            if c["name"] == container:
                c["image"] = image
                found = True
        if not found:
            return self._err('error: unable to find container named "%s" in deployment %s' % (container, name))
        # 更新派生 Pod 的镜像
        for pod in ns_data.get("resources", {}).get("pods", {}).values():
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                for c in pod.get("spec", {}).get("containers", []) or []:
                    if c["name"] == container:
                        c["image"] = image
        # 新镜像生效后，交给统一的故障判定逻辑决定是否已修好
        self._reevaluate_fault(ns_data, ns)
        # 故障可能已清除，必须用新配置重新同步就绪状态与 Service 后端
        self._after_mutation(ns_data, ns)
        self._out('deployment.apps/%s image updated' % name)
        return 0

    # -- set env --------------------------------------------------------
    def cmd_set_env(self, target: str, assignments: Sequence[str],
                    namespace: Optional[str]) -> int:
        """set env deployment/NAME KEY=VALUE ...

        支持三种写法：
            KEY=VALUE
            KEY-                      （从当前 env 里删除该变量）
            KEY-=VALUE                 （语法错误，kubectl 也不接受）
        还支持 --from=configmap/NAME 与 --from=secret/NAME。
        """
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        # 只加载一次：dep 必须是 ns_data 里的同一个对象，否则修改不会落盘
        ns_data = load_namespace(ns)
        dep = ns_data.get("resources", {}).get("deployments", {}).get(name)
        if dep is None:
            dep = self._find_in_namespaces("deployments", name)
            if dep is not None:
                # 跨命名空间命中：把该命名空间整体载入，保证后续保存写回同一个地方
                for candidate_ns in list_namespaces():
                    candidate = load_namespace(candidate_ns)
                    found = candidate.get("resources", {}).get("deployments", {}).get(name)
                    if found is not None:
                        ns_data = candidate
                        ns = candidate_ns
                        dep = found
                        break
        if dep is None:
            return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)

        containers = dep["spec"]["template"]["spec"]["containers"]
        if not containers:
            return self._err('error: deployment "%s" has no containers' % name)

        changed: List[str] = []
        for assignment in assignments:
            text = assignment.strip()
            # kubectl 的删除语法是 KEY-（不带等号）
            if text.endswith("-") and "=" not in text:
                target_key = text[:-1].strip()
                if not target_key:
                    return self._err('error: invalid env format "%s", expected KEY=VALUE or KEY-' % assignment)
                for c in containers:
                    env_list = c.setdefault("env", [])
                    before = len(env_list)
                    c["env"] = [e for e in env_list if e.get("name") != target_key]
                    if len(c["env"]) != before:
                        changed.append("%s-" % target_key)
                continue
            if "=" not in text:
                return self._err('error: invalid env format "%s", expected KEY=VALUE or KEY-' % assignment)
            key, _, value = text.partition("=")
            key = key.strip()
            if not key:
                return self._err('error: invalid env format "%s", expected KEY=VALUE or KEY-' % assignment)
            if value.endswith("-"):
                # KEY=- 也是 kubectl 认可的删除写法
                target_key = value[:-1]
                for c in containers:
                    env_list = c.setdefault("env", [])
                    before = len(env_list)
                    c["env"] = [e for e in env_list if e.get("name") != target_key]
                    if len(c["env"]) != before:
                        changed.append("%s-" % target_key)
                continue
            for c in containers:
                env_list = c.setdefault("env", [])
                for e in env_list:
                    if e.get("name") == key:
                        e["value"] = value
                        break
                else:
                    env_list.append({"name": key, "value": value})
                changed.append(key)

        # 同步到已存在的 Pod（kubectl 实际上需要 Pod 重建才生效，这里模拟重建）
        for pod in ns_data.get("resources", {}).get("pods", {}).values():
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                for c in pod.get("spec", {}).get("containers", []) or []:
                    template_c = None
                    for tc in containers:
                        if tc["name"] == c["name"]:
                            template_c = tc
                            break
                    if template_c is not None:
                        c["env"] = [dict(e) for e in template_c.get("env", [])]

        cfg = self._cfg()

        # 改动之后交给统一的故障判定逻辑决定是否已修好。
        # 判定依据是集群状态而不是具体命令，所以玩家用 apply / patch 等
        # 其它方式改对了，同样能修好故障。
        self._after_mutation(ns_data, ns)

        self._out("deployment.apps/%s env updated" % name)
        return 0

    def cmd_set_env_from(self, target: str, source: str, namespace: Optional[str],
                         prefix: Optional[str] = None) -> int:
        """set env deployment/NAME --from=configmap/NAME"""
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        dep = load_namespace(ns).get("resources", {}).get("deployments", {}).get(name)
        if dep is None:
            dep = self._find_in_namespaces("deployments", name)
        if dep is None:
            return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        if "/" not in source:
            return self._err('error: invalid --from format "%s", expected configmap/NAME' % source)
        skind, _, sname = source.partition("/")
        skind = skind.lower()
        ns_data = load_namespace(ns)
        resources = ns_data.get("resources", {})
        if skind in ("configmap", "cm"):
            obj = resources.get("configmaps", {}).get(sname)
            data = (obj or {}).get("data", {}) or {}
        elif skind in ("secret",):
            obj = resources.get("secrets", {}).get(sname)
            data = (obj or {}).get("stringData", {}) or {}
            if not data:
                data = {k: "<base64>" for k in ((obj or {}).get("data", {}) or {})}
        else:
            return self._err('error: unsupported --from source "%s"' % source)
        if not obj:
            return self._err('Error from server (NotFound): %s "%s" not found' % (skind, sname))

        containers = dep["spec"]["template"]["spec"]["containers"]
        for c in containers:
            env_list = c.setdefault("env", [])
            for key, value in data.items():
                env_key = ("%s_%s" % (prefix, key)) if prefix else key
                for e in env_list:
                    if e.get("name") == env_key:
                        e["value"] = str(value)
                        break
                else:
                    env_list.append({"name": env_key, "value": str(value)})

        for pod in resources.get("pods", {}).values():
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                for c in pod.get("spec", {}).get("containers", []) or []:
                    for tc in containers:
                        if tc["name"] == c["name"]:
                            c["env"] = [dict(e) for e in tc.get("env", [])]

        self._after_mutation(ns_data, ns)
        self._out("deployment.apps/%s env updated" % name)
        return 0

    # -- rollout undo ----------------------------------------------------
    def cmd_rollout_undo(self, target: str, namespace: Optional[str], to_revision: Optional[int]) -> int:
        """rollout undo deployment/NAME：回滚模板改动，并恢复故障状态。

        回滚是"撤销修复"，因此它必须让故障回来：如果故障已经被修掉（type=none），
        这里要把它恢复成原始类型，玩家才能看到"回滚不是解法"。
        """
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        ns_data = load_namespace(ns)
        dep = ns_data.get("resources", {}).get("deployments", {}).get(name)
        if dep is None:
            for candidate_ns in list_namespaces():
                candidate = load_namespace(candidate_ns)
                found = candidate.get("resources", {}).get("deployments", {}).get(name)
                if found is not None:
                    ns_data = candidate
                    ns = candidate_ns
                    dep = found
                    break
        if dep is None:
            return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        containers = dep["spec"]["template"]["spec"]["containers"]
        old_images = (dep.get("status") or {}).get("previousImages") or {}
        # previousImages 为空时，从 revision 历史取回滚目标的镜像
        # （--to-revision 指定版本，否则回到上一个 revision）。
        if not old_images:
            history = (load_meta().get("revision_history", {}) or {}).get(_revision_key(ns, name)) or []
            target_entry = None
            if to_revision is not None:
                for e in history:
                    if e.get("revision") == to_revision:
                        target_entry = e
                        break
            elif len(history) >= 2:
                target_entry = sorted(history, key=lambda e: e.get("revision", 0))[-2]
            if target_entry:
                for c in (target_entry.get("template", {}).get("spec", {}) or {}).get("containers", []) or []:
                    if c.get("name") and c.get("image"):
                        old_images[c["name"]] = c["image"]
        for c in containers:
            prev = old_images.get(c["name"])
            if prev:
                c["image"] = prev
        dep.setdefault("status", {}).pop("previousImages", None)
        for pod in ns_data.get("resources", {}).get("pods", {}).values():
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                for c in pod.get("spec", {}).get("containers", []) or []:
                    prev = old_images.get(c["name"])
                    if prev:
                        c["image"] = prev

        # 回滚是撤销修复：把已清除的故障恢复成原始类型
        meta = load_meta()
        fault = meta.get("fault", {}) or {}
        original = fault.get("original_type")
        if fault.get("type") == "none" and original:
            fault["type"] = original
            fault.pop("resolved_reason", None)
            meta["fault"] = fault
            save_meta(meta)

        self._after_mutation(ns_data, ns)
        self._out('deployment.apps/%s rolled back' % name)
        return 0

    # -- scale -----------------------------------------------------------
    def cmd_scale(self, target: str, replicas: int, namespace: Optional[str]) -> int:
        """scale deployment/NAME --replicas=N"""
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        cfg = self._cfg()
        # 只加载一次：dep 必须与后面保存的 ns_data 是同一个对象
        ns_data = load_namespace(ns)
        dep = ns_data.get("resources", {}).get("deployments", {}).get(name)
        if dep is None:
            for candidate_ns in list_namespaces():
                candidate = load_namespace(candidate_ns)
                found = candidate.get("resources", {}).get("deployments", {}).get(name)
                if found is not None:
                    ns_data = candidate
                    ns = candidate_ns
                    dep = found
                    break
        if dep is None:
            return self._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        dep["spec"]["replicas"] = replicas
        pods = ns_data.get("resources", {}).get("pods", {})
        owned = [p for p in pods.values() if p.get("metadata", {}).get("ownerDeployment") == name]
        owned.sort(key=lambda p: p["metadata"]["name"])
        if replicas < len(owned):
            for pod in owned[replicas:]:
                pods.pop(pod["metadata"]["name"], None)
        else:
            _fill_pods(ns_data, ns, dep, cfg)
        self._after_mutation(ns_data, ns)
        self._out('deployment.apps/%s scaled' % name)
        return 0

    # -- delete ----------------------------------------------------------
    def cmd_delete(self, kind: str, name: Optional[str], namespace: Optional[str]) -> int:
        """delete pod NAME / delete deployment NAME。

        删 Pod 不是破坏而是触发 reconcile：父控制器还在，就会按期望副本
        重建回来；删 Deployment 则沿所有权树级联回收 ReplicaSet 与 Pod。
        这两个行为的差异正是控制器原理关（K01/K02）的教学点。
        """
        if "/" in kind and not name:
            kind, name = kind.split("/", 1)
        if not name:
            return self._err("error: 用法为 delete <kind> <name>")
        rkind = resolve_kind(kind)
        if rkind not in ("pods", "deployments"):
            return self._err("error: delete 暂不支持资源类型 %s" % kind)
        ns = namespace or DEFAULT_NAMESPACE
        ns_data = load_namespace(ns)
        res = ns_data.get("resources", {})
        if name not in res.get(rkind, {}):
            for candidate_ns in list_namespaces():
                candidate = load_namespace(candidate_ns)
                if name in candidate.get("resources", {}).get(rkind, {}):
                    ns_data = candidate
                    ns = candidate_ns
                    res = candidate.get("resources", {})
                    break
        bucket = res.get(rkind, {})
        if name not in bucket:
            return self._err('Error from server (NotFound): %s "%s" not found' % (kind, name))
        cfg = self._cfg()
        if rkind == "pods":
            pod = bucket.pop(name)
            owner = pod.get("metadata", {}).get("ownerDeployment") or ""
            dep = res.get("deployments", {}).get(owner) if owner else None
            stable = None
            if dep is None and owner:
                dep = res.get("statefulsets", {}).get(owner)
                stable = True
            if dep is not None:
                _fill_pods(ns_data, ns, dep, cfg, stable)
            self._after_mutation(ns_data, ns)
            self._out('pod "%s" deleted' % name)
            return 0
        # Deployment：级联回收。ReplicaSet 没有 ownerDeployment 字段，
        # 按命名约定（<dep>-<hash>）与名字前缀匹配。
        bucket.pop(name)
        for rs_name in list(res.get("replicasets", {})):
            if rs_name.startswith(name + "-"):
                res["replicasets"].pop(rs_name, None)
        for pod_name, pod in list(res.get("pods", {}).items()):
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                res["pods"].pop(pod_name, None)
        self._after_mutation(ns_data, ns)
        self._out('deployment.apps "%s" deleted' % name)
        return 0

    # -- patch -----------------------------------------------------------
    def cmd_patch(self, target: str, patch: Dict[str, Any], namespace: Optional[str],
                 patch_type: str = "strategic") -> int:
        """patch deployment/NAME -p '...'

        也支持 service/NAME、configmap/NAME、secret/NAME 等其它资源，
        因为有些故障的修复动作就是改这些对象（例如 Service 的 selector）。
        """
        rkind, name = _split_target(target)
        ns = namespace or DEFAULT_NAMESPACE
        # 只加载一次：对象必须与后面保存的 ns_data 是同一个
        ns_data = load_namespace(ns)
        rkind_key = resolve_kind(rkind)
        obj = ns_data.get("resources", {}).get(rkind_key, {}).get(name)
        if obj is None:
            for candidate_ns in list_namespaces():
                candidate = load_namespace(candidate_ns)
                found = candidate.get("resources", {}).get(rkind_key, {}).get(name)
                if found is not None:
                    ns_data = candidate
                    ns = candidate_ns
                    obj = found
                    break
        if obj is None:
            return self._err('Error from server (NotFound): %s "%s" not found' % (rkind_key, name))
        _deep_merge(obj, patch)

        # Deployment 专属：副本数变了要同步 Pod 数量
        if rkind_key != "deployments":
            self._after_mutation(ns_data, ns)
            self._out('%s/%s patched' % (rkind_key, name))
            return 0

        dep = obj
        # 副本数变了要同步 Pod 数量
        desired = int(dep.get("spec", {}).get("replicas", 1) or 1)
        pods = ns_data.get("resources", {}).get("pods", {})
        owned = sorted(
            (p for p in pods.values()
             if p.get("metadata", {}).get("ownerDeployment") == name),
            key=lambda p: p["metadata"]["name"],
        )
        template = dep.get("spec", {}).get("template", {})
        while len(owned) < desired and not _quota_admission_blocked(self._cfg(), ns_data):
            pod_name = _pod_name_for(name, len(owned),
                                     bool(self._cfg().get("stable_pod_names")))
            pod = _build_pod(
                pod_name,
                {"metadata": {"name": pod_name}, "spec": template.get("spec", {})},
                ns,
                self._cfg(),
                dict((template.get("metadata") or {}).get("labels") or {}),
            )
            pod["metadata"]["ownerDeployment"] = name
            pod["metadata"]["labels"]["pod-template-hash"] = _pod_template_hash(name)
            pod["metadata"]["creationTimestamp"] = now_stamp(0)
            pods[pod_name] = pod
            owned.append(pod)
        while len(owned) > desired:
            pods.pop(owned.pop()["metadata"]["name"], None)
        # 同步容器配置到 Pod
        for pod in pods.values():
            if pod.get("metadata", {}).get("ownerDeployment") == name:
                for c in pod.get("spec", {}).get("containers", []) or []:
                    for tc in dep["spec"]["template"]["spec"]["containers"]:
                        if tc["name"] == c["name"]:
                            c["image"] = tc["image"]
                            c["env"] = [dict(e) for e in tc.get("env", [])]
                            c["resources"] = tc.get("resources", c.get("resources", {}))
        self._after_mutation(ns_data, ns)
        self._out('deployment.apps/%s patched' % name)
        return 0

    # -- top -------------------------------------------------------------
    def cmd_top(self, namespace: Optional[str] = None, kind: str = "pods") -> int:
        """top pods / top nodes：给出确定性的资源占用数据。

        数值是模拟的（没有接 metrics-server），但口径与真实 kubectl 对齐：
        CPU 用毫核（%vm）、内存用 Mi（%vMi，metrics_printer.go printSingleResourceUsage），
        top nodes 额外给 CPU(%) / MEMORY(%)（用量占可分配资源的百分比，向下取整）。
        """
        k = (kind or "pods").lower()
        if k in ("node", "nodes", "no"):
            return self._top_nodes()
        if k in ("pod", "pods", "po"):
            return self._top_pods(namespace)
        return self._err("error: 不支持的 top 资源类型：%s" % kind)

    def _top_pods(self, namespace: Optional[str]) -> int:
        ns = namespace or DEFAULT_NAMESPACE
        ns_data = load_namespace(ns)
        pods = ns_data.get("resources", {}).get("pods", {})
        if not pods:
            self._out("No resources found")
            return 0
        self._out("NAME                       CPU(cores)   MEMORY(bytes)")
        for name in sorted(pods):
            cpu_m, mem_b = _pod_resource_usage(pods[name])
            self._out("%-26s %-12s %s" % (name, "%dm" % cpu_m, "%dMi" % (mem_b // (1024 * 1024))))
        return 0

    def _top_nodes(self) -> int:
        # 节点是集群级对象：跨命名空间收集节点，并把落在各节点上的 Pod 用量聚合上去。
        nodes: Dict[str, Any] = {}
        for ns in list_namespaces():
            nodes.update(load_namespace(ns).get("resources", {}).get("nodes", {}))
        if not nodes:
            self._out("No resources found")
            return 0
        # 每个节点的 Pod 用量（按 spec.nodeName 归属）。
        per_node: Dict[str, List[int]] = {n: [0, 0] for n in nodes}
        for ns in list_namespaces():
            for pod in load_namespace(ns).get("resources", {}).get("pods", {}).values():
                node_name = pod.get("spec", {}).get("nodeName", "")
                if node_name in per_node:
                    cpu_m, mem_b = _pod_resource_usage(pod)
                    per_node[node_name][0] += cpu_m
                    per_node[node_name][1] += mem_b
        self._out("NAME      CPU(cores)   CPU(%)   MEMORY(bytes)   MEMORY(%)")
        for name in sorted(nodes):
            node = nodes[name]
            status = node.get("status", {}) or {}
            cap = status.get("capacity", {}) or {}
            alloc = status.get("allocatable", {}) or cap
            cap_cpu = _parse_cpu(alloc.get("cpu", "8") or "8")
            cap_mem = _parse_memory(alloc.get("memory", "32Gi") or "32Gi")
            # 系统开销（kubelet/系统进程）基线：模拟常量，让空闲 Ready 节点也有合理水位。
            cpu_m = per_node[name][0] + _NODE_BASELINE_CPU_MILLI
            mem_b = per_node[name][1] + _NODE_BASELINE_MEM_BYTES
            cpu_pct = int(cpu_m / cap_cpu * 100) if cap_cpu else 0
            mem_pct = int(mem_b / cap_mem * 100) if cap_mem else 0
            self._out("%-9s %-12s %-8s %-15s %s" % (
                name, "%dm" % cpu_m, "%d%%" % cpu_pct,
                "%dMi" % (mem_b // (1024 * 1024)), "%d%%" % mem_pct))
        return 0


# top 的模拟用量口径。CPU 是确定性常量；内存优先取 request（Pod 通常用在水位
# 附近），没有 request 时取 limit 的一半，再没有则 64Mi——不把 limit 当用量
# （那会让健康 Pod 看起来一直顶在限额上）。节点另加一份系统开销基线。
_NODE_BASELINE_CPU_MILLI = 250
_NODE_BASELINE_MEM_BYTES = 1024 * 1024 * 1024


def _pod_resource_usage(pod: Dict[str, Any]) -> Tuple[int, int]:
    """返回 Pod 的模拟 (CPU 毫核, 内存字节)。"""
    cpu_m = 13
    mem_b = 64 * 1024 * 1024
    for c in pod.get("spec", {}).get("containers", []) or []:
        res = c.get("resources", {}) or {}
        req = res.get("requests", {}) or {}
        lim = res.get("limits", {}) or {}
        if req.get("memory"):
            mem_b = _parse_memory(req["memory"])
            break
        if lim.get("memory"):
            mem_b = _parse_memory(lim["memory"]) // 2
            break
    return cpu_m, mem_b


def _parse_memory(text: str) -> int:
    """把 '512Mi' 之类的内存字符串转成字节数。"""
    m = re.match(r"^\s*([0-9.]+)\s*([KMG]i?|B)?\s*$", str(text))
    if not m:
        return 64 * 1024 * 1024
    num = float(m.group(1))
    unit = (m.group(2) or "Mi").rstrip("i") or "M"
    factor = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "B": 1}.get(unit, 1024 ** 2)
    return int(num * factor)


def _split_target(target: str, name: Optional[str] = None) -> Tuple[str, str]:
    """拆分 kind/name。

    真实 kubectl 接受两种写法：``describe pod/web-1`` 与 ``describe pod web-1``。
    这里两种都要支持，否则玩家最常用的 ``kubectl describe pod <name>`` 会直接失败。
    name 非空时视为第二段式写法的资源名。
    """
    target = (target or "").strip()
    if "/" in target:
        kind, _, rest = target.partition("/")
        return kind.strip(), rest.strip()
    if name:
        return target, name.strip()
    raise EngineError(
        "目标格式应为 kind/name 或 kind name，实际为：%s" % target
    )


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并 patch 到 base。

    列表按**合并键**合并，而不是整体替换——这与 kubectl 的 strategic merge
    patch 语义一致。以 name 为合并键的列表（containers、env、ports、volumes）
    会按 name 逐项合并，其它列表整体替换。

    没有这条规则，`kubectl patch deployment/x -p '{"spec":{"template":{"spec":
    {"containers":[{"name":"web","resources":{...}}]}}}}'` 会把整个容器条目换成
    patch 里的那一小块，image、ports 等字段全部丢失，随后渲染时因缺 image 而崩溃。
    """
    for key, value in (patch or {}).items():
        current = base.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            _deep_merge(current, value)
        elif isinstance(value, list) and isinstance(current, list) and _merge_key_for(key):
            _merge_list(current, value, _merge_key_for(key))
        else:
            base[key] = value
    return base


# 以 name 为合并键的列表字段
_MERGE_BY_NAME_KEYS = ("containers", "env", "ports", "volumes", "volumeMounts",
                       "initContainers", "imagePullSecrets", "tolerations")


def _merge_key_for(key: str) -> str:
    """返回该列表字段的合并键；不需要按名合并时返回空串。"""
    return "name" if key in _MERGE_BY_NAME_KEYS else ""


def _merge_list(base: List[Any], patch: List[Any], merge_key: str) -> List[Any]:
    """按 merge_key 合并两个列表，patch 中的项覆盖 base 中的同名项。"""
    if not merge_key:
        return list(patch)
    index = {}
    for i, item in enumerate(base):
        if isinstance(item, dict) and merge_key in item:
            index[item[merge_key]] = i
    for item in patch:
        if isinstance(item, dict) and merge_key in item and item[merge_key] in index:
            target = base[index[item[merge_key]]]
            if isinstance(target, dict):
                _deep_merge(target, item)
                continue
        base.append(item)
    return base


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """构造 argparse 解析器。"""
    parser = argparse.ArgumentParser(
        prog="fakek8s",
        description="模拟 kubectl 子集，用于在没有真实集群时进行 Kubernetes 排障演练。",
    )
    sub = parser.add_subparsers(dest="command")

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("-n", "--namespace", default=None, help="命名空间")
        p.add_argument("-A", "--all-namespaces", action="store_true", help="所有命名空间")

    p_get = sub.add_parser("get", help="获取资源")
    p_get.add_argument("kind", help="资源类型，如 pods/deployments/services")
    p_get.add_argument("name", nargs="?", default=None, help="资源名（可选）")
    p_get.add_argument("-l", "--selector", default=None, help="标签选择器")
    p_get.add_argument("--field-selector", dest="field_selector", default=None,
                       help="字段选择器（events 支持 reason=X / type=Warning）")
    p_get.add_argument("-o", "--output", default=None, help="输出格式：wide/json/yaml/jsonpath=...")
    p_get.add_argument("--show-labels", dest="show_labels", action="store_true",
                       help="额外显示对象的标签")
    add_common(p_get)

    p_describe = sub.add_parser("describe", help="描述资源详情")
    p_describe.add_argument("target", help="kind/NAME 或 kind NAME")
    p_describe.add_argument("name", nargs="?", default=None,
                            help="资源名（当使用 'kind NAME' 两段式写法时使用）")
    add_common(p_describe)

    p_logs = sub.add_parser("logs", help="查看容器日志")
    # pod 位置参数在用 -l 时可以省略，所以设为可选。
    # 真实 kubectl 的两种写法都要支持：
    #   kubectl logs <pod>            查单个 Pod
    #   kubectl logs -l app=web       按标签批量查
    p_logs.add_argument("pod", nargs="?", default=None, help="Pod 名")
    p_logs.add_argument("-l", "--selector", default=None, help="标签选择器，批量查看")
    p_logs.add_argument("-c", "--container", default=None, help="容器名")
    p_logs.add_argument("--previous", action="store_true", help="上一个容器实例的日志")
    p_logs.add_argument("--tail", type=int, default=None, help="只显示最后 N 行")
    p_logs.add_argument("-a", "--all-containers", action="store_true", help="所有容器")
    add_common(p_logs)

    p_exec = sub.add_parser("exec", help="在容器内执行命令（有限支持）")
    p_exec.add_argument("pod", help="Pod 名")
    p_exec.add_argument("-c", "--container", default=None, help="容器名")
    # 容器内命令不走 argparse 的位置参数收集：REMAINDER 一旦遇到第一个位置参数
    # 就开始贪婪收集，会把后面的 -n/--namespace 一起吃掉，导致命名空间解析成 None。
    # 命令部分在 main() 里从 argv 手工切出来，见 main 中的预处理。
    #
    # 关键：这里不能把属性名叫 "command"——顶层 subparser 用 dest="command"
    # 记录子命令名，exec 自己再定义一个同名属性会把子命令名覆盖掉，
    # 导致 main() 里 cmd 拿到的不是 "exec" 而是命令内容，最后落到 print_help。
    p_exec.add_argument("exec_args", nargs="*", default=[], help="要在容器内执行的命令")
    add_common(p_exec)

    p_apply = sub.add_parser("apply", help="应用 manifest")
    p_apply.add_argument("-f", "--filename", required=True, help="manifest 文件路径")
    add_common(p_apply)

    p_setimage = sub.add_parser("set", help="修改镜像、环境变量等")
    p_setimage.add_argument("subcommand", choices=["image", "env"], help="子命令")
    p_setimage.add_argument("target", help="deployment/NAME")
    p_setimage.add_argument("args", nargs="*", help="CONTAINER=IMAGE 或 KEY=VALUE ...")
    p_setimage.add_argument("--from", dest="from_source", default=None,
                            help="从 configmap/NAME 或 secret/NAME 导入环境变量")
    p_setimage.add_argument("--prefix", default=None, help="导入时给变量名加的前缀")
    add_common(p_setimage)

    p_rollout = sub.add_parser("rollout", help="滚动更新管理")
    p_rollout.add_argument("subcommand", choices=["undo", "history", "status"], help="子命令")
    p_rollout.add_argument("target", nargs="?", default=None, help="deployment/NAME 或 deployment NAME")
    p_rollout.add_argument("name", nargs="?", default=None,
                           help="资源名（两段式写法 deployment NAME 时使用）")
    p_rollout.add_argument("--to-revision", type=int, default=None, help="回滚到指定版本")
    add_common(p_rollout)

    p_scale = sub.add_parser("scale", help="扩缩容")
    p_scale.add_argument("target", help="deployment/NAME")
    p_scale.add_argument("--replicas", type=int, required=True, help="目标副本数")
    add_common(p_scale)

    p_delete = sub.add_parser("delete", help="删除资源（删 Pod 触发控制器重建，删 Deployment 级联回收）")
    p_delete.add_argument("kind", help="资源类型，如 pod / deployment，也支持 pod/NAME 写法")
    p_delete.add_argument("name", nargs="?", default=None, help="资源名")
    add_common(p_delete)

    p_patch = sub.add_parser("patch", help="打补丁")
    p_patch.add_argument("target", help="deployment/NAME 或 deployment NAME")
    p_patch.add_argument("name", nargs="?", default=None,
                         help="资源名（两段式写法 kind NAME 时使用，如 patch hpa NAME）")
    p_patch.add_argument("-p", "--patch", required=True, help="补丁内容（JSON）")
    p_patch.add_argument("--type", dest="patch_type", default="strategic", help="补丁类型")
    add_common(p_patch)

    p_top = sub.add_parser("top", help="资源占用")
    p_top.add_argument("kind", nargs="?", default="pods", help="资源类型")
    add_common(p_top)

    p_version = sub.add_parser("version", help="版本信息")
    p_version.add_argument("--client", action="store_true", help="只显示客户端版本")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口。返回进程退出码。"""
    parser = build_parser()
    # argv 为 None 时 argparse 会去读 sys.argv[1:]，
    # 但下面要对 argv 做预处理，所以先把它取出来。
    if argv is None:
        argv = list(sys.argv[1:])
    # set env 的 KEY=VALUE 常常写在 -n/--namespace 之后
    # （例如 set env deployment/x -n prod KEY=VALUE）。
    # argparse 的 nargs="*" 位置参数不会跨过可选参数继续收集，
    # 所以这里用 parse_known_args，把剩余的位置参数并回 args.args。
    #
    # exec 的 "--" 分隔符在这里统一处理。
    # 做法：把 "exec" 之后、"--" 之前的部分交给 argparse（解析 Pod 名与 -n/-c），
    # "--" 之后的内容作为容器内命令单独保存。
    # 不这么做的话，argparse 的位置参数会贪婪收集，
    # 把 -n/--namespace 一起吞进命令里，命名空间就丢了。
    exec_command: List[str] = []
    if argv and "exec" in argv:
        try:
            exec_idx = argv.index("exec")
        except ValueError:
            exec_idx = -1
        if exec_idx >= 0:
            tail = list(argv[exec_idx + 1:])
            if "--" in tail:
                cut = tail.index("--")
                head_part = list(argv[:exec_idx + 1]) + tail[:cut]
                exec_command = tail[cut + 1:]
                argv = head_part
    args, leftover = parser.parse_known_args(argv)
    if leftover:
        setattr(args, "args", list(getattr(args, "args", []) or []) + list(leftover))
    if exec_command:
        setattr(args, "exec_args", exec_command)
    else:
        # 没有 "--" 分隔符时，位置参数就是命令本身
        setattr(args, "exec_args", list(getattr(args, "exec_args", None) or []))
    cli = FakeK8s()
    cfg_holder = cli._cfg  # noqa: SLF001

    try:
        cmd = args.command
        if cmd == "get":
            return cli.cmd_get(
                args.kind, args.namespace, args.selector, args.output, args.name,
                args.all_namespaces, getattr(args, "show_labels", False),
                getattr(args, "field_selector", None)
            )
        if cmd == "describe":
            if args.name:
                rkind, name = args.target.strip(), args.name.strip()
            else:
                rkind, name = _split_target(args.target)
            return cli.cmd_describe(rkind, name, args.namespace)
        if cmd == "logs":
            # -l/--selector 要透传，否则 "kubectl logs -l app=web" 会被当成
            # 一个名叫 "app=web" 的 Pod，命令直接报 NotFound。
            return cli.cmd_logs(
                args.pod, args.namespace, args.container, args.previous, args.tail,
                args.all_containers, getattr(args, "selector", None)
            )
        if cmd == "exec":
            command = list(getattr(args, "exec_args", None) or [])
            if command and command[0] == "--":
                command = command[1:]
            return cli.cmd_exec(args.pod, args.namespace, args.container, command)
        if cmd == "apply":
            return cli.cmd_apply(args.filename, args.namespace)
        if cmd == "set":
            if len(args.args) < 1:
                return cli._err("error: 用法为 set image deployment/NAME CONTAINER=IMAGE "
                                "或 set env deployment/NAME KEY=VALUE")
            if args.subcommand == "image":
                # set image 只需要一个参数：CONTAINER=IMAGE。
                # 早前这里写成 len(args.args) < 2，把合法用法判成用法错误。
                if len(args.args) < 1:
                    return cli._err("error: 用法为 set image deployment/NAME CONTAINER=IMAGE")
                return cli.cmd_set_image(args.target, args.args[0], args.namespace)
            if args.subcommand == "env":
                if args.from_source:
                    return cli.cmd_set_env_from(args.target, args.from_source, args.namespace, args.prefix)
                if not args.args:
                    return cli._err("error: 用法为 set env deployment/NAME KEY=VALUE")
                return cli.cmd_set_env(args.target, args.args, args.namespace)
            return cli._err("error: 不支持的 set 子命令：%s" % args.subcommand)
        if cmd == "rollout":
            # 两段式写法 rollout history deployment NAME 归一成 deployment/NAME。
            rollout_target = args.target
            if rollout_target and getattr(args, "name", None) and "/" not in rollout_target:
                rollout_target = "%s/%s" % (rollout_target, args.name)
            if args.subcommand == "undo":
                if not rollout_target:
                    return cli._err("error: rollout undo 需要指定 deployment/NAME")
                return cli.cmd_rollout_undo(rollout_target, args.namespace, args.to_revision)
            if args.subcommand == "history":
                _out_rollout_history(cli, rollout_target, args.namespace)
                return 0
            if args.subcommand == "status":
                _out_rollout_status(cli, rollout_target, args.namespace)
                return 0
            return cli._err("error: 不支持的 rollout 子命令")
        if cmd == "scale":
            return cli.cmd_scale(args.target, args.replicas, args.namespace)
        if cmd == "delete":
            return cli.cmd_delete(args.kind, args.name, args.namespace)
        if cmd == "patch":
            try:
                patch = json.loads(args.patch)
            except ValueError as exc:
                return cli._err("error: 补丁不是合法 JSON：%s" % exc)
            # 两段式写法 patch hpa NAME 归一成 hpa/NAME（与 game.py 对齐）。
            patch_target = args.target
            if getattr(args, "name", None) and "/" not in patch_target:
                patch_target = "%s/%s" % (patch_target, args.name)
            return cli.cmd_patch(patch_target, patch, args.namespace, args.patch_type)
        if cmd == "top":
            return cli.cmd_top(args.namespace, getattr(args, "kind", "pods"))
        if cmd == "version":
            cli._out("Client Version: v1.31.0-fakek8s")
            return 0
        parser.print_help()
        return 0
    except EngineError as exc:
        sys.stderr.write("错误：%s\n" % exc)
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("\n已中断。\n")
        return 130
    except Exception as exc:  # pragma: no cover - 兜底，不向玩家抛 traceback
        sys.stderr.write("内部错误：%s\n" % exc)
        return 1


def _out_rollout_history(cli: FakeK8s, target: Optional[str], namespace: Optional[str]) -> None:
    """rollout history 输出：按模板变更历史列出多条 revision。

    真实 kubectl 读带 revision 注解的 ReplicaSet 列表，按 revision 升序输出
    REVISION / CHANGE-CAUSE 两列（CHANGE-CAUSE 取自 kubernetes.io/change-cause
    注解，没有则 <none>）。模拟器从 meta 的 revision_history 渲染同样的形态。
    """
    if not target:
        cli._err("error: rollout history 需要指定 deployment/NAME")
        return
    rkind, name = _split_target(target)
    ns = namespace or DEFAULT_NAMESPACE
    dep = load_namespace(ns).get("resources", {}).get("deployments", {}).get(name)
    if dep is None:
        for cand_ns in list_namespaces():
            cand = load_namespace(cand_ns).get("resources", {}).get("deployments", {}).get(name)
            if cand is not None:
                dep, ns = cand, cand_ns
                break
    if dep is None:
        cli._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        return
    history = (load_meta().get("revision_history", {}) or {}).get(_revision_key(ns, name)) or []
    if not history:
        # 没有历史记录（旧状态）时退化为当前模板一条 revision 1。
        change_cause = ((dep.get("metadata", {}) or {}).get("annotations", {}) or {}).get(
            "kubernetes.io/change-cause", "") or "<none>"
        history = [{"revision": 1, "change_cause": change_cause}]
    cli._out("deployment.apps/%s" % name)
    cli._out("%-12s%s" % ("REVISION", "CHANGE-CAUSE"))
    for entry in sorted(history, key=lambda e: e.get("revision", 0)):
        cli._out("%-12s%s" % (entry.get("revision", 1), entry.get("change_cause", "<none>") or "<none>"))


def _out_rollout_status(cli: FakeK8s, target: Optional[str], namespace: Optional[str]) -> None:
    """rollout status 输出。"""
    if not target:
        cli._err("error: rollout status 需要指定 deployment/NAME")
        return
    rkind, name = _split_target(target)
    ns = namespace or DEFAULT_NAMESPACE
    dep = load_namespace(ns).get("resources", {}).get("deployments", {}).get(name)
    if dep is None:
        dep = cli._find_in_namespaces("deployments", name)
    if dep is None:
        cli._err('Error from server (NotFound): deployments.apps "%s" not found' % name)
        return
    status = dep.get("status", {})
    ready = status.get("readyReplicas", 0)
    total = status.get("replicas", 0)
    if ready >= total and total > 0:
        cli._out('deployment "%s" successfully rolled out' % name)
    else:
        cli._out('Waiting for deployment "%s" rollout to finish: %d of %d updated replicas are available...'
                 % (name, ready, total))


if __name__ == "__main__":
    sys.exit(main())
