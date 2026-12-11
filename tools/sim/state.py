"""模拟世界：一个会话里的整个环境。

## 世界是什么

k8s 那条路的状态是"一个 namespace 里的一堆资源"。非 k8s 的技术栈没有
namespace，所以需要一个更宽的容器来装下整个现场：

    世界
    ├── hosts     主机：Linux 机器，有 CPU/内存/磁盘/进程/文件句柄
    ├── services  实例：MySQL/Redis/Kafka/JVM 这样的服务实例
    ├── links     依赖关系：谁调谁（用来算影响面）
    └── fault     当前故障状态

## 为什么要存成 JSON 文本而不是 Python 对象

与 fakek8s 的内存状态同一个理由：**load 就是 parse、save 就是 dump**，
落盘与内存两条路语义完全一致，读出来是新对象、改了要显式 save，
不会出现"内存模式改了自动生效、落盘模式改了丢掉"的行为分叉。

## 世界什么时候被建立

建会话的时候，由关卡 YAML 的 `environment` 段 + `fault` 段推导出来。
之后玩家的每条命令都在这份世界上执行，可能改变它。
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, List, Optional

import fakek8s

WORLD_BLOB = "sim_world.json"


# --------------------------------------------------------------------------
# 构建
# --------------------------------------------------------------------------

def build_world(level: Any) -> Dict[str, Any]:
    """按关卡声明构建一个模拟世界。

    关卡 YAML 里的形状：

        environment:
          hosts:
            - name: app-node-03
              role: application
              os: "CentOS 7.9"
              services: [order-service]
          links:
            - [app-node-03, mysql-order-01]
          baseline:
            load: [1.2, 1.4, 1.3]
            mem_used_pct: 42
            disk_used_pct: 61
        fault:
          type: linux_io_wait
          target_host: app-node-03
          params:
            io_util_pct: 95
            await_ms: 220
    """
    raw = getattr(level, "raw", {}) or {}
    env = raw.get("environment") or {}
    fault = raw.get("fault") or {}

    world: Dict[str, Any] = {
        "stack": str(raw.get("stack") or "k8s"),
        "hosts": {},
        "services": {},
        "links": [],
        "fault": {},
    }

    for host in env.get("hosts") or []:
        if not isinstance(host, dict):
            continue
        name = str(host.get("name") or "")
        if not name:
            continue
        world["hosts"][name] = _make_host(host)

    for svc in env.get("services") or []:
        if not isinstance(svc, dict):
            continue
        name = str(svc.get("name") or "")
        if not name:
            continue
        world["services"][name] = _make_service(svc)

    for link in env.get("links") or []:
        if isinstance(link, (list, tuple)) and len(link) >= 2:
            world["links"].append([str(link[0]), str(link[1])])

    # 云栈与 SRE 能力轴栈：整段决策世界原样带入，命令在其上 CRUD。
    for _k in ("cloud", "obs", "ic", "res", "release", "dep", "arch", "chaos", "mech"):
        world[_k] = copy.deepcopy(env.get(_k) or {})

    world["fault"] = _make_fault(fault, world)
    return world


def _make_host(spec: Dict[str, Any]) -> Dict[str, Any]:
    """把关卡里的主机声明展开成一份完整的主机状态。"""
    baseline = spec.get("baseline") or {}
    return {
        "name": str(spec.get("name") or ""),
        "role": str(spec.get("role") or "application"),
        "os": str(spec.get("os") or "CentOS 7.9"),
        "services": list(spec.get("services") or []),
        "cpu_cores": int(spec.get("cpu_cores") or 8),
        # 三个可观测口径，与 uptime/top 的 load average 对齐
        "load": list(baseline.get("load") or [0.4, 0.5, 0.5]),
        "cpu_used_pct": int(baseline.get("cpu_used_pct") or 12),
        "iowait_pct": int(baseline.get("iowait_pct") or 1),
        "mem_total_mb": int(baseline.get("mem_total_mb") or 16384),
        "mem_used_mb": int(baseline.get("mem_used_mb") or 4096),
        "swap_total_mb": int(baseline.get("swap_total_mb") or 2048),
        "swap_used_mb": int(baseline.get("swap_used_mb") or 0),
        "disk_total_gb": int(baseline.get("disk_total_gb") or 200),
        "disk_used_gb": int(baseline.get("disk_used_gb") or 61),
        "fd_limit": int(baseline.get("fd_limit") or 65536),
        "fd_used": int(baseline.get("fd_used") or 1200),
        "proc_limit": int(baseline.get("proc_limit") or 32768),
        "proc_count": int(baseline.get("proc_count") or 320),
        "net_rx_kbps": int(baseline.get("net_rx_kbps") or 1200),
        "net_tx_kbps": int(baseline.get("net_tx_kbps") or 900),
        "tcp_retrans_pct": float(baseline.get("tcp_retrans_pct") or 0.02),
        "clock_offset_ms": int(baseline.get("clock_offset_ms") or 0),
        "processes": list(spec.get("processes") or []),
        "mounts": copy.deepcopy(spec.get("mounts") or []),
        "kernel_errors": list(spec.get("kernel_errors") or []),
        "logs": list(spec.get("logs") or []),
    }


def _make_service(spec: Dict[str, Any]) -> Dict[str, Any]:
    """把关卡里的实例声明展开成一份完整的服务状态。"""
    baseline = spec.get("baseline") or {}
    return {
        "name": str(spec.get("name") or ""),
        "kind": str(spec.get("kind") or "service"),
        "host": str(spec.get("host") or ""),
        "port": int(spec.get("port") or 0),
        "role": str(spec.get("role") or ""),
        "healthy": bool(spec.get("healthy", True)),
        "state": str(spec.get("state") or "running"),
        "metrics": dict(baseline.get("metrics") or {}),
        "detail": dict(spec.get("detail") or {}),
    }


def _make_fault(fault: Dict[str, Any], world: Dict[str, Any]) -> Dict[str, Any]:
    """把故障声明落到具体对象上。

    故障声明是"哪台机器出了什么问题"，落到世界之后是"这台机器现在的
    指标是多少"。前者是作者的意图，后者是玩家能观察到的现象——
    两者必须能对上，否则玩家看到的现象和关卡声明的根因就不一致。
    """
    out: Dict[str, Any] = {
        "type": str(fault.get("type") or ""),
        "target": str(fault.get("target_host") or fault.get("target_service") or ""),
        "params": dict(fault.get("params") or {}),
        "resolved": False,
    }
    if not out["type"]:
        return out
    from . import faults
    faults.apply_fault(out, world)
    return out


# --------------------------------------------------------------------------
# 存取
# --------------------------------------------------------------------------

def load_world() -> Dict[str, Any]:
    """读出当前状态目录里的模拟世界。没有就返回空世界。"""
    text = fakek8s.load_state_blob(WORLD_BLOB)
    if not text:
        return {"stack": "k8s", "hosts": {}, "services": {}, "links": [],
                "fault": {}}
    try:
        world = json.loads(text)
    except ValueError:
        return {"stack": "k8s", "hosts": {}, "services": {}, "links": [],
                "fault": {}}
    if not isinstance(world, dict):
        return {"stack": "k8s", "hosts": {}, "services": {}, "links": [],
                "fault": {}}
    return world


def save_world(world: Dict[str, Any]) -> None:
    """把模拟世界写回状态目录。"""
    fakek8s.save_state_blob(
        WORLD_BLOB, json.dumps(world, ensure_ascii=False, sort_keys=True))


def reset_world(level: Any) -> Dict[str, Any]:
    """按关卡重建模拟世界并存盘。建会话时调用。"""
    world = build_world(level)
    save_world(world)
    return world


# --------------------------------------------------------------------------
# 给前端看的环境总览
# --------------------------------------------------------------------------

def snapshot(world: Dict[str, Any]) -> Dict[str, Any]:
    """把世界整理成前端能直接渲染的环境总览。

    字段形状与 k8s 的 /api/cluster 保持一致（name/ready/health/role/depends），
    这样前端那套表格渲染代码对所有技术栈都能用，不用分叉。
    """
    rows: List[Dict[str, Any]] = []
    for name, host in sorted(world.get("hosts", {}).items()):
        rows.append({
            "name": name,
            "ready": _host_ready(host),
            "replicas": 1,
            "ready_count": 1 if _host_ready(host) == "1/1" else 0,
            "health": _host_health(host),
            "statuses": [_host_status(host)],
            "restarts": 0,
            "role": host.get("role", ""),
            "depends": _depends_of(world, name),
            "kind": "Host",
        })
    for name, svc in sorted(world.get("services", {}).items()):
        rows.append({
            "name": name,
            "ready": "1/1" if svc.get("healthy") else "0/1",
            "replicas": 1,
            "ready_count": 1 if svc.get("healthy") else 0,
            "health": "healthy" if svc.get("healthy") else "failed",
            "statuses": [str(svc.get("state") or "")],
            "restarts": 0,
            "role": svc.get("role", ""),
            "depends": _depends_of(world, name),
            "kind": str(svc.get("kind") or "Service"),
        })

    rows.extend(_cloud_rows(world))
    rows.extend(_decision_rows(world))

    unhealthy = [r["name"] for r in rows if r["health"] != "healthy"]
    catalog = []
    for name, host in sorted(world.get("hosts", {}).items()):
        catalog.append({"name": name, "role": host.get("role", ""),
                        "replicas": 1, "depends": _depends_of(world, name),
                        "kind": "Host"})
    for name, svc in sorted(world.get("services", {}).items()):
        catalog.append({"name": name, "role": svc.get("role", ""),
                        "replicas": 1, "depends": _depends_of(world, name),
                        "kind": str(svc.get("kind") or "Service")})
    for r in _cloud_rows(world):
        catalog.append({"name": r["name"], "role": r["role"], "replicas": 1,
                        "depends": r["depends"], "kind": r["kind"]})
    for r in _decision_rows(world):
        catalog.append({"name": r["name"], "role": r["role"], "replicas": 1,
                        "depends": r["depends"], "kind": r["kind"]})
    return {
        "namespace": world.get("stack", ""),
        "services": rows,
        "summary": {
            "total": len(rows),
            "healthy": sum(1 for r in rows if r["health"] == "healthy"),
            "degraded": sum(1 for r in rows if r["health"] == "degraded"),
            "failed": sum(1 for r in rows if r["health"] == "failed"),
            "no_endpoints": 0,
        },
        "impact": {
            "root_cause": world.get("fault", {}).get("target", "") or _cloud_fault_target(world),
            "unhealthy": sorted(unhealthy),
            "direct_impact": sorted({
                dep for name in unhealthy
                for dep in _depends_of(world, name) if dep not in unhealthy}),
            "indirect_impact": [],
        },
        "events": [],
        "catalog": catalog,
    }


def _depends_of(world: Dict[str, Any], name: str) -> List[str]:
    """谁依赖 name。links 是 [依赖方, 被依赖方]。"""
    return sorted({src for src, dst in world.get("links", []) if dst == name})


def _host_ready(host: Dict[str, Any]) -> str:
    fd_limit = max(int(host.get("fd_limit") or 1), 1)
    if int(host.get("fd_used") or 0) >= fd_limit:
        return "0/1"
    if int(host.get("disk_used_gb") or 0) >= int(host.get("disk_total_gb") or 1):
        return "0/1"
    return "1/1"


def _host_health(host: Dict[str, Any]) -> str:
    fd_limit = max(int(host.get("fd_limit") or 1), 1)
    if int(host.get("fd_used") or 0) >= fd_limit:
        return "failed"
    if int(host.get("disk_used_gb") or 0) >= int(host.get("disk_total_gb") or 1):
        return "failed"
    if int(host.get("mem_used_mb") or 0) >= int(host.get("mem_total_mb") or 1):
        return "failed"
    return "healthy"


def _host_status(host: Dict[str, Any]) -> str:
    if _host_health(host) != "healthy":
        return "Degraded"
    return "Running"


def clone(world: Dict[str, Any]) -> Dict[str, Any]:
    return copy.deepcopy(world)

CLOUD_KINDS = [
    ("vpcs", "Vpc", "id"), ("vswitches", "VSwitch", "id"), ("sgs", "SecurityGroup", "id"),
    ("instances", "ECS", "id"), ("slbs", "SLB", "id"), ("rds", "RDS", "id"),
    ("ess", "ESS", "id"), ("oss", "OSS", "bucket"), ("nats", "NAT", "id"),
    ("snats", "SNAT", "id"), ("acks", "ACK", "id"), ("cdns", "CDN", "domain"),
]


def _cloud_fault_target(world: Dict[str, Any]) -> str:
    p = (world.get("fault") or {}).get("params") or {}
    for key in ("sg", "slb", "rds", "instance", "bucket", "domain", "cluster", "asg", "nat", "vswitch"):
        if p.get(key):
            return str(p[key])
    return ""


def _decision_rows(world: Dict[str, Any]) -> List[Dict[str, Any]]:
    """决策类栈（arch/chaos/mech）的总览行：形状与 host/service 行一致。

    没有 hosts/services 的决策世界不能给玩家一张空表——
    设计关看决策点落没落、混沌关看事件止没止血、机制关看投没投。
    """
    rows: List[Dict[str, Any]] = []
    arch = world.get("arch") or {}
    if arch:
        decided = arch.get("decisions") or {}
        for did in sorted(arch.get("catalog") or {}):
            ok = did in decided
            rows.append({
                "name": did, "ready": "1/1" if ok else "0/1", "replicas": 1,
                "ready_count": 1 if ok else 0,
                "health": "healthy" if ok else "degraded",
                "statuses": [str(decided.get(did) or "未决策")],
                "restarts": 0, "role": "decision", "depends": [], "kind": "Design",
            })
    chaos = world.get("chaos") or {}
    if chaos:
        for name, it in sorted((chaos.get("incidents") or {}).items()):
            mitigated = bool(it.get("mitigated"))
            stage = int(it.get("stage") or 0)
            health = "healthy" if mitigated else ("failed" if stage >= 2 else "degraded")
            rows.append({
                "name": name, "ready": "1/1" if mitigated else "0/1", "replicas": 1,
                "ready_count": 1 if mitigated else 0, "health": health,
                "statuses": [str(it.get("kind") or "")],
                "restarts": 0, "role": str(it.get("kind") or ""),
                "depends": [str(it.get("link"))] if it.get("link") else [],
                "kind": "Incident",
            })
        for name, link in sorted((chaos.get("core_links") or {}).items()):
            h = int(link.get("health") or 0)
            rows.append({
                "name": name, "ready": "1/1" if h >= 60 else "0/1", "replicas": 1,
                "ready_count": 1 if h >= 60 else 0,
                "health": "healthy" if h >= 60 else "failed",
                "statuses": ["health=%d" % h],
                "restarts": 0, "role": "core-link", "depends": [], "kind": "CoreLink",
            })
    mech = world.get("mech") or {}
    if mech:
        invested = set(mech.get("investments") or [])
        for name, spec in sorted((mech.get("catalog") or {}).items()):
            ok = name in invested
            rows.append({
                "name": name, "ready": "1/1" if ok else "0/1", "replicas": 1,
                "ready_count": 1 if ok else 0,
                "health": "healthy" if ok else "degraded",
                "statuses": [str(spec.get("axis") or "")],
                "restarts": 0, "role": str(spec.get("axis") or ""),
                "depends": [], "kind": "Mechanism",
            })
    return rows


def _cloud_rows(world: Dict[str, Any]) -> List[Dict[str, Any]]:
    """云账号资源总览：形状与 host/service 行一致，前端表格不分叉。"""
    cloud = world.get("cloud") or {}
    if not cloud:
        return []
    fault = world.get("fault") or {}
    ftype = str(fault.get("type") or "")
    unresolved = ftype.startswith("cloud_") and not fault.get("resolved")
    target = _cloud_fault_target(world)
    design_open = unresolved and ftype in ("cloud_design_multi_az", "cloud_procurement_wrong", "cloud_deploy_incomplete")
    rows = []
    for coll, kind, idkey in CLOUD_KINDS:
        for o in cloud.get(coll) or []:
            name = str(o.get(idkey) or "")
            if design_open:
                health = "degraded"
            elif unresolved and target and name == target:
                health = "failed"
            else:
                health = "healthy"
            depends = []
            if kind == "ECS":
                depends = [str(o.get("vswitch"))] if o.get("vswitch") else []
            elif kind == "SLB":
                depends = [str(b.get("instance")) for b in o.get("backends") or []]
            elif kind == "SNAT":
                depends = [str(o.get("nat"))] if o.get("nat") else []
            rows.append({
                "name": name,
                "ready": "1/1" if health == "healthy" else "0/1",
                "replicas": 1,
                "ready_count": 1 if health == "healthy" else 0,
                "health": health,
                "statuses": [kind],
                "restarts": 0,
                "role": kind,
                "depends": depends,
                "kind": kind,
            })
    return rows
