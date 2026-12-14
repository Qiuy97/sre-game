"""新关卡需要的资源类型：NetworkPolicy、Ingress、PDB、HPA、节点等。

原有模拟器只覆盖了 Deployment/Service/ConfigMap/Secret/Endpoints/PVC 这几类。
新关卡要考的故障全在更上一层——网络策略、入口路由、可用性约束、
弹性策略——所以这里把它们加进来。

## 为什么要加"看起来只是配置"的对象

因为这些对象**自己不会报错**。
一个 NetworkPolicy 写错了，Pod 照常起来、照常 Ready，
只是流量进不来；一个 PDB 写得太严，Pod 照常跑，
只是驱逐不掉。故障全部表现为"别的地方不对"。

这正是它们作为教学素材的价值：
玩家必须意识到"东西看起来都正常"本身就是一条线索。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List

import fakek8s

# 需要新增的资源种类
NEW_KINDS = (
    "networkpolicies",
    "ingresses",
    "poddisruptionbudgets",
    "horizontalpodautoscalers",
)


def register_kinds() -> None:
    """把新资源种类注册进模拟器的资源表。"""
    for kind in NEW_KINDS:
        if kind not in fakek8s.RESOURCE_KINDS:
            fakek8s.RESOURCE_KINDS = fakek8s.RESOURCE_KINDS + (kind,)

    fakek8s.SHORT_NAMES.update({
        "netpol": "networkpolicies",
        "networkpolicy": "networkpolicies",
        "netpols": "networkpolicies",
        "ing": "ingresses",
        "ingress": "ingresses",
        "pdb": "poddisruptionbudgets",
        "poddisruptionbudget": "poddisruptionbudgets",
        "hpa": "horizontalpodautoscalers",
        "horizontalpodautoscaler": "horizontalpodautoscalers",
    })

    fakek8s._RENDER_ITEM_KEY.update({
        "networkpolicies": "netpol",
        "ingresses": "ing",
        "poddisruptionbudgets": "pdb",
        "horizontalpodautoscalers": "hpa",
    })


def _kind_key(kind: str, api: str) -> str:
    lower = kind.lower()
    mapping = {
        "networkpolicy": "networkpolicies",
        "ingress": "ingresses",
        "poddisruptionbudget": "poddisruptionbudgets",
        "horizontalpodautoscaler": "horizontalpodautoscalers",
    }
    return mapping.get(lower, fakek8s._kind_key(kind, api))


def materialize(cluster: Dict[str, Any], ns_data: Dict[str, Any], kind: str,
                api: str, name: str, manifest: Dict[str, Any],
                cfg: Dict[str, Any]) -> None:
    """把新资源物化进集群状态。"""
    res = ns_data.setdefault("resources", {})
    labels = dict((manifest.get("metadata") or {}).get("labels") or {})
    spec = manifest.get("spec", {}) or {}

    if kind == "NetworkPolicy":
        obj = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
            },
            "spec": {
                "podSelector": spec.get("podSelector", {}) or {},
                "policyTypes": spec.get("policyTypes", []) or ["Ingress"],
                "ingress": spec.get("ingress", []) or [],
                "egress": spec.get("egress", []) or [],
            },
        }
        res.setdefault("networkpolicies", {})[name] = obj

    elif kind == "Ingress":
        obj = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
                "annotations": (manifest.get("metadata") or {}).get("annotations", {}) or {},
            },
            "spec": {
                "ingressClassName": spec.get("ingressClassName", "nginx"),
                "rules": spec.get("rules", []) or [],
                "tls": spec.get("tls", []) or [],
            },
            "status": {"loadBalancer": {"ingress": [{"ip": "10.64.0.10"}]}},
        }
        res.setdefault("ingresses", {})[name] = obj

    elif kind == "PodDisruptionBudget":
        spec_min = spec.get("minAvailable")
        spec_max = spec.get("maxUnavailable")
        current = int(spec.get("currentHealthy", 3) or 3)
        expected = int(spec.get("expectedPods", 3) or 3)
        desired = _pdb_desired_healthy(spec_min, spec_max, current)
        obj = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
            },
            "spec": {
                "minAvailable": spec_min,
                "maxUnavailable": spec_max,
                "selector": spec.get("selector", {}) or {},
            },
            "status": {
                "currentHealthy": current,
                "desiredHealthy": desired,
                "disruptionsAllowed": max(0, current - desired),
                "expectedPods": expected,
            },
        }
        res.setdefault("poddisruptionbudgets", {})[name] = obj

    elif kind == "HorizontalPodAutoscaler":
        obj = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
            },
            "spec": {
                "scaleTargetRef": spec.get("scaleTargetRef", {}) or {},
                "minReplicas": spec.get("minReplicas", 2),
                "maxReplicas": spec.get("maxReplicas", 10),
                "metrics": spec.get("metrics", []) or [],
                "behavior": spec.get("behavior", {}) or {},
            },
            "status": {
                "currentReplicas": spec.get("currentReplicas", 2),
                "desiredReplicas": spec.get("desiredReplicas", 2),
                "currentMetrics": spec.get("currentMetrics", []) or [],
            },
        }
        res.setdefault("horizontalpodautoscalers", {})[name] = obj


# ---------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------

def _selector_text(sel: Dict[str, Any]) -> str:
    """把 label selector 渲染成真实 kubectl 的 POD-SELECTOR 写法。

    真实 kubectl 对 matchLabels 输出 app=xxx（逗号连接），
    不是 Python dict 的 repr。matchExpressions 输出 key in (a,b) 形态。
    """
    if not sel:
        return "<none>"
    parts: List[str] = []
    for k, v in (sel.get("matchLabels", {}) or {}).items():
        parts.append("%s=%s" % (k, v))
    for expr in sel.get("matchExpressions", []) or []:
        key = expr.get("key", "")
        op = str(expr.get("operator", "")).lower()
        values = expr.get("values", []) or []
        if op in ("in", "notin"):
            parts.append("%s %s (%s)" % (key, op, ",".join(str(v) for v in values)))
        elif op in ("exists", "doesnotexist"):
            parts.append(key if op == "exists" else "!%s" % key)
        elif op in ("gt", "lt"):
            parts.append("%s %s %s" % (key, op, values[0] if values else ""))
    return ",".join(parts) or "<none>"


def _pdb_percent(value: Any, base: int) -> int:
    """把 PDB 的百分比写法换算成副本数（向上取整，与控制器一致）。

    真实 PDB 控制器（pkg/controller/disruption/disruption.go）对
    minAvailable 与 maxUnavailable 的百分比都调用
    intstr.GetScaledValueFromIntOrPercent(..., roundUp=true)：
      - minAvailable 百分比向上取整，可用性下限更严格
        （3 副本的 50% 是 2 而不是 1）；
      - maxUnavailable 百分比同样向上取整，desiredHealthy =
        当前健康数 - 取整后的 maxUnavailable。
    向下取整会在边界水位上算错（把 50% 的 3 副本算成只需保 1 个）。
    """
    text = str(value).strip()
    if text.endswith("%"):
        try:
            return int(math.ceil(base * float(text[:-1]) / 100.0))
        except ValueError:
            return 0
    try:
        return int(text)
    except (TypeError, ValueError):
        return 0


def _pdb_desired_healthy(min_avail: Any, max_unavail: Any, current: int) -> int:
    """按 spec 实时计算 desiredHealthy。

    真实 PDB 控制器：
      - 设了 minAvailable：desiredHealthy = minAvailable（百分比按当前健康数换算）；
      - 设了 maxUnavailable：desiredHealthy = 当前健康数 - maxUnavailable。
    不能把 minAvailable 缺省当成 3 写死——对照组 coupon-service-pdb 用的是
    maxUnavailable: 1，写死会让它的 ALLOWED 恒为 0，对照证据就观察不到了。
    """
    if min_avail is not None:
        return _pdb_percent(min_avail, current)
    if max_unavail is not None:
        return max(0, current - _pdb_percent(max_unavail, current))
    return current


def _pdb_allowed(obj: Dict[str, Any]) -> int:
    spec = obj.get("spec", {}) or {}
    status = obj.get("status", {}) or {}
    current = int(status.get("currentHealthy", 0) or 0)
    desired = _pdb_desired_healthy(spec.get("minAvailable"),
                                   spec.get("maxUnavailable"), current)
    return max(0, current - desired)


def _hpa_targets_text(spec: Dict[str, Any], status: Dict[str, Any]) -> str:
    """真实 kubectl get hpa 的 TARGETS 列形态：cpu: 当前值/目标值。

    模拟集群没有接 metrics-server，当前利用率拿不到，按真实 kubectl 的
    写法显示 <unknown>；目标值从 spec.metrics 读。多条指标用逗号连接。
    """
    current_by_name: Dict[str, Any] = {}
    for m in status.get("currentMetrics", []) or []:
        res = m.get("resource", {}) or {}
        name = res.get("name", "")
        cur = (res.get("current", {}) or {})
        val = cur.get("averageUtilization")
        if val is None:
            val = cur.get("averageValue")
        if name and val is not None:
            current_by_name[name] = val
    parts: List[str] = []
    for m in spec.get("metrics", []) or []:
        if m.get("type") != "Resource":
            parts.append("<unknown>")
            continue
        res = m.get("resource", {}) or {}
        name = res.get("name", "cpu")
        target = res.get("target", {}) or {}
        if target.get("type") == "Utilization":
            goal = "%s%%" % target.get("averageUtilization", "?")
            cur = current_by_name.get(name)
            cur_txt = "%s%%" % cur if cur is not None else "<unknown>"
            parts.append("%s: %s/%s" % (name, cur_txt, goal))
        else:
            parts.append("%s: <unknown>" % name)
    return ", ".join(parts) or "<none>"


def render_table(kind: str, items: List[Dict[str, Any]],
                 out_rows: List[List[str]], header: List[str]) -> None:
    """渲染新资源的表格。列形态与真实 kubectl 对齐。"""
    if kind == "networkpolicies":
        # 真实 kubectl get netpol 只有 NAME / POD-SELECTOR / AGE 三列，
        # 没有 TYPES 与 INGRESS-RULES——规则有无要 describe 看 spec.ingress。
        header.extend(["NAME", "POD-SELECTOR", "AGE"])
        for item in items:
            obj = item.get("netpol") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                _selector_text(spec.get("podSelector", {}) or {}),
                "12m",
            ])
    elif kind == "ingresses":
        header.extend(["NAME", "CLASS", "HOSTS", "ADDRESS", "PORTS"])
        for item in items:
            obj = item.get("ing") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            rules = spec.get("rules", []) or []
            hosts = []
            ports = []
            for r in rules:
                host = r.get("host", "")
                if host:
                    hosts.append(host)
                http = r.get("http", {}) or {}
                for p in http.get("paths", []) or []:
                    b = (p.get("backend", {}) or {}).get("service", {}) or {}
                    ports.append("%s:%s" % (b.get("name", "?"), b.get("port", {}).get("number", "?")))
            status = obj.get("status", {}) or {}
            lb = (status.get("loadBalancer", {}) or {}).get("ingress", []) or []
            addr = lb[0].get("ip", "") if lb else "<pending>"
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                spec.get("ingressClassName", "nginx"),
                ",".join(hosts) or "*",
                addr,
                ",".join(ports) or "-",
            ])
    elif kind == "poddisruptionbudgets":
        # 真实 kubectl get pdb 的列：NAME / MIN AVAILABLE / MAX UNAVAILABLE /
        # ALLOWED DISRUPTIONS / AGE。没有 CURRENT / DESIRED / SELECTOR 列。
        # 未设置的一侧显示 N/A。ALLOWED DISRUPTIONS 实时按 spec 算。
        header.extend(["NAME", "MIN AVAILABLE", "MAX UNAVAILABLE",
                       "ALLOWED DISRUPTIONS", "AGE"])
        for item in items:
            obj = item.get("pdb") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            min_avail = spec.get("minAvailable")
            max_unavail = spec.get("maxUnavailable")
            allowed = _pdb_allowed(obj)
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                str(min_avail) if min_avail is not None else "N/A",
                str(max_unavail) if max_unavail is not None else "N/A",
                str(allowed),
                "12m",
            ])
    elif kind == "horizontalpodautoscalers":
        header.extend(["NAME", "REFERENCE", "TARGETS", "MINPODS", "MAXPODS", "REPLICAS", "AGE"])
        for item in items:
            obj = item.get("hpa") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            status = obj.get("status", {}) or {}
            ref = spec.get("scaleTargetRef", {}) or {}
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                "%s/%s" % (ref.get("kind", "Deployment"), ref.get("name", "")),
                _hpa_targets_text(spec, status),
                str(spec.get("minReplicas", 1)),
                str(spec.get("maxReplicas", 10)),
                str(status.get("currentReplicas", 0)),
                "12m",
            ])


def describe(obj: Dict[str, Any], kind: str) -> str:
    """describe 新资源。

    Spec 段用 yaml 形态渲染（模拟器的简化写法，真实 kubectl 是首字母大写
    的键值排版）；PDB 额外渲染 Status 段——disruptionsAllowed 是修复证据，
    必须能实时观察到。
    """
    import yaml
    meta = obj.get("metadata", {}) or {}
    spec = obj.get("spec", {}) or {}
    lines: List[str] = []
    lines.append("Name:              %s" % meta.get("name", ""))
    lines.append("Namespace:         %s" % meta.get("namespace", ""))
    lines.append("Labels:            %s" % (", ".join(
        "%s=%s" % (k, v) for k, v in (meta.get("labels") or {}).items()) or "<none>"))
    lines.append("Spec:")
    for line in yaml.safe_dump(spec, allow_unicode=True,
                               sort_keys=False, default_flow_style=False).rstrip().split("\n"):
        lines.append("  " + line)
    if kind in ("PodDisruptionBudget", "poddisruptionbudgets"):
        status = obj.get("status", {}) or {}
        current = int(status.get("currentHealthy", 0) or 0)
        desired = _pdb_desired_healthy(spec.get("minAvailable"),
                                       spec.get("maxUnavailable"), current)
        status_view = {
            "currentHealthy": current,
            "desiredHealthy": desired,
            "disruptionsAllowed": max(0, current - desired),
            "expectedPods": int(status.get("expectedPods", current) or current),
        }
        lines.append("Status:")
        for line in yaml.safe_dump(status_view, allow_unicode=True,
                                   sort_keys=False, default_flow_style=False).rstrip().split("\n"):
            lines.append("  " + line)
    elif kind in ("HorizontalPodAutoscaler", "horizontalpodautoscalers"):
        status = obj.get("status", {}) or {}
        status_view = {
            "currentReplicas": status.get("currentReplicas", 0),
            "desiredReplicas": status.get("desiredReplicas", 0),
        }
        lines.append("Status:")
        for line in yaml.safe_dump(status_view, allow_unicode=True,
                                   sort_keys=False, default_flow_style=False).rstrip().split("\n"):
            lines.append("  " + line)
    lines.append("Events:            <none>")
    return "\n".join(lines)
