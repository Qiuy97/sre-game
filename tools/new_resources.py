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
        obj = {
            "metadata": {
                "name": name,
                "namespace": ns_data["namespace"],
                "labels": labels,
            },
            "spec": {
                "minAvailable": spec.get("minAvailable"),
                "maxUnavailable": spec.get("maxUnavailable"),
                "selector": spec.get("selector", {}) or {},
            },
            "status": {
                "currentHealthy": spec.get("currentHealthy", 3),
                "desiredHealthy": spec.get("minAvailable", 3),
                "disruptionsAllowed": 0,
                "expectedPods": spec.get("expectedPods", 3),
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

def render_table(kind: str, items: List[Dict[str, Any]],
                 out_rows: List[List[str]], header: List[str]) -> None:
    """渲染新资源的表格。"""
    if kind == "networkpolicies":
        header.extend(["NAME", "POD-SELECTOR", "TYPES", "INGRESS-RULES"])
        for item in items:
            obj = item.get("netpol") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            sel = spec.get("podSelector", {}) or {}
            sel_txt = ",".join("%s=%s" % (k, v) for k, v in sel.items()) or "<none>"
            rules = spec.get("ingress", []) or []
            rule_txt = "%d rule(s)" % len(rules) if rules else "deny-all"
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                sel_txt,
                ",".join(spec.get("policyTypes", []) or []),
                rule_txt,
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
        header.extend(["NAME", "MIN-AVAILABLE", "ALLOWED", "CURRENT", "DESIRED", "SELECTOR"])
        for item in items:
            obj = item.get("pdb") or item.get("obj", {})
            spec = obj.get("spec", {}) or {}
            status = obj.get("status", {}) or {}
            sel = spec.get("selector", {}) or {}
            sel_txt = ",".join("%s=%s" % (k, v) for k, v in sel.items()) or "<none>"
            # ALLOWED（disruptionsAllowed）必须实时算，不能写死 0。
            # 真实语义是"现在还能安全驱逐几个"：
            #   当前健康数 - 期望健康数
            # minAvailable 等于副本数时算出来是 0（一个都不能驱逐），
            # 调低之后才会变成正数——这正是这一关的修复证据。
            current = int(status.get("currentHealthy", 0) or 0)
            desired = int(status.get("desiredHealthy", 0) or 0)
            allowed = max(0, current - desired)
            out_rows.append([
                obj.get("metadata", {}).get("name", ""),
                str(spec.get("minAvailable", "-")),
                str(allowed),
                str(current),
                str(desired),
                sel_txt,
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
                str(len(spec.get("metrics", []) or [])),
                str(spec.get("minReplicas", 1)),
                str(spec.get("maxReplicas", 10)),
                "%s/%s" % (status.get("currentReplicas", 0), status.get("desiredReplicas", 0)),
                "12m",
            ])


def describe(obj: Dict[str, Any], kind: str) -> str:
    """describe 新资源。"""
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
    lines.append("Events:            <none>")
    return "\n".join(lines)
