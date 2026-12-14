"""集群总览：把模拟集群的实时状态整理成"一个值班工程师看到的东西"。

## 为什么要有这一层

裸的 kubectl 输出是**给排查用的**，不是给"建立现场感"用的。
值班工程师打开 Grafana 看到的不是表格，而是：
"哪些服务不健康、影响面多大、什么时候开始的、谁在报障"。

所以这里把集群状态翻译成三个视角：

1. **健康总览**：每个服务一行，副本数、就绪数、状态——一眼看出谁有问题；
2. **影响面**：故障服务的下游依赖者（谁会跟着挂），以及上游（谁把它拖挂的）；
3. **告警与时间**：这个故障在什么时候被发现的、影响多久。

这层数据不是关卡 YAML 里写死的，是**从模拟集群实时算出来的**，
所以玩家做任何操作之后它都会跟着变。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import fakek8s

import cluster_base


def _pod_summary(ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """按 Deployment 归组 Pod，返回每个副本的状态摘要。"""
    pods = ns_data.get("resources", {}).get("pods", {})
    out: Dict[str, List[Dict[str, Any]]] = {}
    for name, pod in sorted(pods.items()):
        owner = pod.get("metadata", {}).get("ownerDeployment")
        if not owner:
            owner = name.rsplit("-", 1)[0]
        st = fakek8s.pod_status_text(cfg, pod)
        out.setdefault(owner, []).append({
            "name": name,
            "ready": "%d/%d" % (st["readyCount"], st["totalCount"]),
            "status": st["phase"],
            "reason": st.get("reason", ""),
            "restarts": st.get("restartCount", 0),
            "node": pod.get("spec", {}).get("nodeName", ""),
            "ip": st.get("podIP", ""),
        })
    return out


def service_health(ns_data: Dict[str, Any], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """每个服务的健康状态一行。

    这是"集群总览"的主表。玩家第一眼该看到的是：
    一堆绿，中间有一行红的。
    """
    pods_by_dep = _pod_summary(ns_data, cfg)
    services = ns_data.get("resources", {}).get("services", {})
    deployments = ns_data.get("resources", {}).get("deployments", {})
    statefulsets = ns_data.get("resources", {}).get("statefulsets", {})
    endpoints = ns_data.get("resources", {}).get("endpoints", {})

    catalog = cluster_base.service_catalog()
    names: List[str] = []
    for bucket in (deployments, statefulsets):
        names.extend(bucket.keys())
    for name in services.keys():
        if name not in names:
            names.append(name)
    names.sort()

    rows: List[Dict[str, Any]] = []
    for name in names:
        pods = pods_by_dep.get(name, [])
        ready = sum(1 for p in pods if p["ready"] == "1/1")
        total = len(pods)
        states = {p["status"] for p in pods}
        health = "healthy"
        if total and ready < total:
            health = "degraded"
        elif not total:
            health = "unknown"
        if any(s != "Running" for s in states):
            health = "failed"

        # Service 端点为空是另一类问题：Pod 活着但接不到流量
        ep = endpoints.get(name) or {}
        subsets = ep.get("subsets") or []
        ep_empty = bool(subsets) and not any(
            sub.get("addresses") for sub in subsets)
        if health == "healthy" and ep_empty:
            health = "no-endpoints"

        svc = services.get(name) or {}
        meta = catalog.get(name, {})
        rows.append({
            "name": name,
            "ready": "%d/%d" % (ready, total),
            "replicas": total,
            "ready_count": ready,
            "health": health,
            "statuses": sorted(states),
            "restarts": sum(p["restarts"] for p in pods),
            "role": meta.get("role", ""),
            "depends": list(meta.get("depends") or []),
            "has_service": bool(svc),
            "service_type": (svc.get("spec") or {}).get("type", ""),
        })
    return rows


def impact_graph(ns_data: Dict[str, Any], cfg: Dict[str, Any],
                 rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """谁坏了、谁会跟着坏。

    "坏"从两个来源判断：
      1. 集群里真的不健康的服务（健康总览算出来的）；
      2. 故障声明里的 target_deployment（即使它表现为静默故障，
         比如端点为空，Pod 层面还是绿的，但业务上它就是坏的）。

    rows 是已经算好的健康总览。传入它可以避免把 service_health
    重算一遍——之前 cluster_snapshot 调 service_health 一次、
    impact_graph 内部又调一次，整套遍历要跑两趟。
    """
    if rows is None:
        rows = service_health(ns_data, cfg)
    by_name = {r["name"]: r for r in rows}
    unhealthy = {r["name"] for r in rows if r["health"] != "healthy"}

    target = cfg.get("target_deployment") or cfg.get("target_service") or ""
    if target and target in by_name and by_name[target]["health"] == "healthy":
        # 静默故障：Pod 层面健康但业务坏了
        unhealthy.add(target)

    catalog = cluster_base.service_catalog()
    depends_on: List[str] = []   # 故障目标依赖的上游
    depended_by: List[str] = []  # 依赖故障目标的下游（真正受影响的）
    indirect: List[str] = []
    for name in unhealthy:
        for dep in catalog.get(name, {}).get("depends", []) or []:
            if dep in by_name and dep not in unhealthy:
                depends_on.append(dep)
        # 谁依赖它
        for other, meta in catalog.items():
            if name in (meta.get("depends") or []) and other not in unhealthy:
                depended_by.append(other)
    depends_on = sorted(set(depends_on))
    direct = sorted(set(depended_by))

    seen = set(direct) | unhealthy
    frontier = list(direct)
    for _ in range(3):
        nxt = []
        for cur in frontier:
            for other, meta in catalog.items():
                if cur in (meta.get("depends") or []) and other not in seen:
                    seen.add(other)
                    nxt.append(other)
        if not nxt:
            break
        indirect.extend(nxt)
        frontier = nxt

    return {
        "root_cause": target,
        "unhealthy": sorted(unhealthy),
        "direct_impact": direct,
        "depends_on": depends_on,
        "indirect_impact": sorted(set(indirect)),
    }


def event_summary(ns_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把事件流整理成"告警列表"。

    真实值班看的是告警看板，不是事件表——
    这里按 reason 归类并计数，让"全是同一个 reason"这件事一眼可见。
    """
    events = ns_data.get("resources", {}).get("events", {})
    by_reason: Dict[str, Dict[str, Any]] = {}
    for name, ev in sorted(events.items()):
        reason = ev.get("reason", "")
        typ = ev.get("type", "")
        row = by_reason.setdefault(reason, {
            "reason": reason, "type": typ, "count": 0,
            "objects": [], "message": ev.get("message", ""),
        })
        row["count"] += 1
        obj = ev.get("involvedObject", {}) or {}
        row["objects"].append(obj.get("name", ""))
    out = list(by_reason.values())
    # Warning 优先，其次按出现次数
    out.sort(key=lambda r: (0 if r["type"] == "Warning" else 1, -r["count"]))
    return out


def cluster_snapshot(ns: str = cluster_base.NS,
                     cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """集群总览面板的完整数据。

    非 k8s 的关卡（stack: linux / mysql / redis / kafka / jvm / net）
    没有 Kubernetes 集群，**改用模拟世界**：
    Linux 主机、数据库实例这些照样要出现在同一张总览表里，
    否则玩家在"环境总览"面板上什么也看不到。
    """
    snapshot = _sim_snapshot()
    if snapshot is not None:
        return snapshot
    ns_data = fakek8s.load_namespace(ns)
    if cfg is None:
        meta = fakek8s.load_meta()
        cfg = meta.get("fault", {}) or {}
    rows = service_health(ns_data, cfg)
    impact = impact_graph(ns_data, cfg, rows)
    events = event_summary(ns_data)

    healthy = sum(1 for r in rows if r["health"] == "healthy")
    total = len(rows)
    return {
        "namespace": ns,
        "services": rows,
        "summary": {
            "total": total,
            "healthy": healthy,
            "degraded": sum(1 for r in rows if r["health"] == "degraded"),
            "failed": sum(1 for r in rows if r["health"] == "failed"),
            "no_endpoints": sum(1 for r in rows if r["health"] == "no-endpoints"),
        },
        "impact": impact,
        "events": events,
    }


def _sim_snapshot() -> Optional[Dict[str, Any]]:
    """模拟世界的环境总览。没有模拟世界就返回 None。

    形状与 k8s 的 cluster_snapshot **完全一致**——
    前端那套表格渲染代码因此不用分叉。
    """
    try:
        import sim.state
    except ImportError:  # pragma: no cover - sim 包缺失
        return None
    try:
        world = sim.state.load_world()
    except Exception:
        return None
    if not world or not world.get("hosts") and not world.get("services"):
        return None
    return sim.state.snapshot(world)


def catalog_list() -> List[Dict[str, Any]]:
    """服务目录（架构说明），供"集群架构"面板用。"""
    return [
        {
            "name": s["name"],
            "role": s["role"],
            "replicas": s["replicas"],
            "depends": list(s.get("depends") or []),
            "kind": s.get("kind", "Deployment"),
        }
        for s in cluster_base.SERVICES + cluster_base.STATEFUL + cluster_base.SUPPORT
    ]
