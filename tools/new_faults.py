"""新增故障类型：真实电商集群里常见、但原有 17 种覆盖不到的故障。

## 为什么要加

原来的故障类型集中在**单服务、单对象**的层面：
CrashLoopBackOff、OOMKilled、探针写错、selector 不匹配……
这些是"某个服务自己坏了"。

但真实生产里更常见、更难查的是**跨对象、跨层**的故障：
NetworkPolicy 把流量挡了（Pod 全绿但连不上）、
Ingress 路由指向了不存在的后端（外部 404 但集群内正常）、
PDB 把发布卡住（副本明明够但驱逐不掉）、
亲和性冲突（副本全 Pending）、
HPA 抖动（副本反复扩缩，流量一会儿好一会儿坏）、
优雅停机没生效（Pod 被杀了但请求还在进来，返回 502）、
节点磁盘满（突然大量 Pod 进入 ContainerCreating）、
证书过期（TLS 握手失败，表现为 502 而不是明确报错）。

这些故障有一个共同特征：**容器层面往往全绿**。
所以它们训练的是"Pod 没问题，那问题在哪一层"这条判断，
这是原有类型覆盖不到的。

## 每个类型的三件事

1. **症状怎么表现**（状态、事件、日志）；
2. **怎么判定修好了**（落在成因上，不是落在结果上）；
3. **怎么观察**（哪些命令能看到它）。

这三条都要有，否则玩家修好了却不知道自己是靠什么修好的，
或者修好了却拿不到分。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import fakek8s


# ---------------------------------------------------------------------
# 1. network_policy_denied：NetworkPolicy 把流量挡了
#
# 症状：Pod 全绿，但跨命名空间访问超时（不是 refused，是 timeout）。
# 为什么难查：超时比拒绝更模糊，超时可能是网络问题、
# DNS 问题、Service 问题、也可能是策略问题。
# 判据：超时（不是 refused） + Pod 全绿 + Service 端点正常
#      -> 问题在网络策略层
# ---------------------------------------------------------------------

NETWORK_POLICY_LABELS = {
    "network_policy_denied": "NetworkPolicy 拦截了流量",
    "ingress_no_backend": "Ingress 后端不存在",
    "pdb_blocks_eviction": "PodDisruptionBudget 卡住驱逐",
    "affinity_unsatisfiable": "亲和性规则无法满足",
    "hpa_thrashing": "HPA 在反复扩缩",
    "graceful_termination_failed": "优雅停机未生效",
    "node_disk_full": "节点磁盘写满",
    "tls_certificate_expired": "TLS 证书过期",
}


def register_labels(labels: Dict[str, str]) -> None:
    """把新类型的叙事并入 FAULT_TYPE_LABELS。"""
    fakek8s.FAULT_TYPE_LABELS.update(labels)


def is_resolved(cfg: Dict[str, Any], ns_data: Dict[str, Any]) -> Tuple[bool, str]:
    """判断新故障是否已修好。判据全部落在**成因**上。"""
    ftype = cfg.get("type", "")

    # ---- NetworkPolicy：策略必须真的放行目标流量 ------------------
    if ftype == "network_policy_denied":
        target = cfg.get("target_policy") or ""
        if not target:
            return False, "未声明 target_policy，无法判定"
        policies = ns_data.get("resources", {}).get("networkpolicies", {})
        pol = policies.get(target)
        if pol is None:
            return False, "NetworkPolicy %s 不存在" % target
        spec = pol.get("spec", {}) or {}
        # 判据：入向规则里出现了允许该端口的规则
        # （真实修法是加一条 ingress 规则放行，或删掉那条 deny 策略）
        allowed_ports = set(cfg.get("allowed_ports", []) or [])
        for rule in spec.get("ingress", []) or []:
            for p in rule.get("ports", []) or []:
                port = p.get("port")
                if port is None or port in allowed_ports or str(port) == str(
                        next(iter(allowed_ports), "")):
                    return True, "NetworkPolicy %s 已放行目标流量" % target
        return False, "NetworkPolicy %s 仍未放行目标端口" % target

    # ---- Ingress：后端 Service 必须真的能选到 Pod ------------------
    if ftype == "ingress_no_backend":
        ing_name = cfg.get("target_ingress") or ""
        ing = ns_data.get("resources", {}).get("ingresses", {}).get(ing_name)
        if ing is None:
            return False, "Ingress %s 不存在" % ing_name
        spec = ing.get("spec", {}) or {}
        rules = spec.get("rules", []) or []
        services = ns_data.get("resources", {}).get("services", {})
        pods = ns_data.get("resources", {}).get("pods", {})
        for rule in rules:
            http = rule.get("http", {}) or {}
            for path in http.get("paths", []) or []:
                backend = (path.get("backend", {}) or {}).get("service", {}) or {}
                svc_name = backend.get("name", "")
                svc = services.get(svc_name)
                if svc is None:
                    continue
                sel = (svc.get("spec", {}) or {}).get("selector") or {}
                matched = [p for p in pods.values()
                           if fakek8s.match_labels(
                               (p.get("metadata", {}) or {}).get("labels", {}) or {},
                               fakek8s._selector_to_string(sel))]
                if matched:
                    return True, "Ingress %s 的后端 %s 已能选到 Pod" % (ing_name, svc_name)
        return False, "Ingress %s 的后端仍然选不到任何 Pod" % ing_name

    # ---- PDB：minAvailable 必须降到当前副本数以下 ------------------
    if ftype == "pdb_blocks_eviction":
        pdb_name = cfg.get("target_pdb") or ""
        pdb = ns_data.get("resources", {}).get("poddisruptionbudgets", {}).get(pdb_name)
        if pdb is None:
            return False, "PodDisruptionBudget %s 不存在" % pdb_name
        spec = pdb.get("spec", {}) or {}
        min_avail = spec.get("minAvailable")
        if min_avail is None:
            # 用了百分比写法，按比例算
            pct = spec.get("maxUnavailable")
            if pct is None:
                return False, "PDB %s 既没有 minAvailable 也没有 maxUnavailable" % pdb_name
            return False, "PDB %s 仍限制 maxUnavailable=%s" % (pdb_name, pct)
        # 目标工作负载的副本数
        dep = fakek8s._target_deployment(cfg, ns_data)
        replicas = int(dep.get("spec", {}).get("replicas", 1) or 1) if dep else 1
        if int(min_avail) < replicas:
            return True, "PDB %s 的 minAvailable=%s 已低于副本数 %d，驱逐不再被卡住" % (
                pdb_name, min_avail, replicas)
        return False, "PDB %s 的 minAvailable=%s 仍不低于副本数 %d" % (
            pdb_name, min_avail, replicas)

    # ---- 亲和性：约束必须改到能满足 ------------------------------
    if ftype == "affinity_unsatisfiable":
        dep = fakek8s._target_deployment(cfg, ns_data)
        if dep is None:
            return False, "找不到目标 Deployment"
        tmpl = (dep.get("spec", {}) or {}).get("template", {}) or {}
        spec = tmpl.get("spec", {}) or {}
        affinity = spec.get("affinity", {}) or {}
        node_aff = (affinity.get("nodeAffinity", {}) or {})
        required = ((node_aff.get("requiredDuringSchedulingIgnoredDuringExecution", {}) or {})
                    .get("nodeSelectorTerms", []) or [])
        # 判据：required 亲和性被移除，或改成了能匹配上的宽松条件
        if not required:
            return True, "强制节点亲和性已移除，调度不再被卡住"
        return False, "强制节点亲和性仍在，调度继续被卡住"

    # ---- HPA：必须稳定下来，而不是反复扩缩 ----------------------
    if ftype == "hpa_thrashing":
        hpa_name = cfg.get("target_hpa") or ""
        hpa = ns_data.get("resources", {}).get("horizontalpodautoscalers", {}).get(hpa_name)
        if hpa is None:
            return False, "HPA %s 不存在" % hpa_name
        spec = hpa.get("spec", {}) or {}
        # 判据：稳定窗口与冷却窗口拉大到合理范围
        # （真实修法是调 stabilizationWindowSeconds / 把 behavior 改成
        #   scaleDown 的 stabilizationWindowSeconds 足够长）
        min_stab = int(spec.get("minReplicas", 1) or 1)
        behavior = spec.get("behavior", {}) or {}
        down = (behavior.get("scaleDown", {}) or {})
        down_stab = int(down.get("stabilizationWindowSeconds", 0) or 0)
        if down_stab >= 300:
            return True, "HPA %s 的缩容稳定窗口已放大到 %ds，抖动已收敛" % (
                hpa_name, down_stab)
        return False, "HPA %s 的缩容稳定窗口仍是 %ds，抖动会继续" % (hpa_name, down_stab)

    # ---- 优雅停机：preStop 钩子必须真的生效 ----------------------
    if ftype == "graceful_termination_failed":
        dep = fakek8s._target_deployment(cfg, ns_data)
        if dep is None:
            return False, "找不到目标 Deployment"
        tmpl = (dep.get("spec", {}) or {}).get("template", {}) or {}
        spec = tmpl.get("spec", {}) or {}
        grace = int(spec.get("terminationGracePeriodSeconds", 30) or 30)
        has_hook = False
        for c in spec.get("containers", []) or []:
            if c.get("lifecycle", {}).get("preStop"):
                has_hook = True
        if has_hook and grace >= 60:
            return True, "已配置 preStop 钩子且优雅停机窗口为 %ds" % grace
        return False, "preStop 钩子缺失或优雅停机窗口过短（当前 %ds）" % grace

    # ---- 节点磁盘满：必须扩容量或清理，节点要恢复可用 ------------
    if ftype == "node_disk_full":
        node_name = cfg.get("target_node") or ""
        nodes = ns_data.get("resources", {}).get("nodes", {})
        node = nodes.get(node_name)
        if node is None:
            return False, "找不到节点 %s" % node_name
        status = node.get("status", {}) or {}
        if status.get("diskPressure") is False:
            return True, "节点 %s 的 DiskPressure 已解除" % node_name
        return False, "节点 %s 仍处于 DiskPressure 状态" % node_name

    # ---- TLS 证书过期：证书有效期必须延到当前之后 ----------------
    if ftype == "tls_certificate_expired":
        sec_name = cfg.get("target_secret") or ""
        secret = ns_data.get("resources", {}).get("secrets", {}).get(sec_name)
        if secret is None:
            return False, "Secret %s 不存在" % sec_name
        data = secret.get("data", {}) or {}
        tls = data.get("tls.crt", "")
        if not tls:
            return False, "Secret %s 里没有 tls.crt" % sec_name
        # 模拟里用 not_after 字段表达有效期
        meta = secret.get("metadata", {}) or {}
        expires = meta.get("annotations", {}).get("kubernetes.io/tls-expiry", "")
        if expires and str(expires) > str(fakek8s.SIM_EPOCH_DATE):
            return True, "Secret %s 的证书有效期已延到 %s" % (sec_name, expires)
        return False, "Secret %s 的证书仍在有效期内（%s）" % (sec_name, expires or "未知")

    return False, "未知故障类型：%s" % ftype


def event_lines(cfg: Dict[str, Any], pod_name: str,
                namespace: str = "ecommerce-prod") -> List[Dict[str, Any]]:
    """新故障类型产生的事件。

    **事件对象的结构必须和引擎里其它故障类型一致**：
    用 involvedObject（kind + name + namespace），
    不是自己定义的 "object" 字段。
    早前这里用了 "object"，导致 kubectl get events 的 OBJECT 列全是空的，
    玩家看不到事件挂在谁身上——而那恰恰是最关键的信息。
    """
    ftype = cfg.get("type", "")
    out: List[Dict[str, Any]] = []

    def obj(kind: str, name: str) -> Dict[str, Any]:
        return {"kind": kind, "name": name, "namespace": namespace}

    if ftype == "network_policy_denied":
        out.append({
            "type": "Warning", "reason": "NetworkPolicyDenied",
            "involvedObject": obj("Pod", pod_name),
            "message": "connection timed out: traffic to port %s denied by NetworkPolicy %s" % (
                cfg.get("denied_port", 8080), cfg.get("target_policy", "default-deny")),
        })
    elif ftype == "ingress_no_backend":
        out.append({
            "type": "Warning", "reason": "NoBackend",
            "involvedObject": obj("Ingress", cfg.get("target_ingress", "ingress")),
            "message": "no endpoints available for backend service %s" % (
                cfg.get("backend_service", "")),
        })
    elif ftype == "pdb_blocks_eviction":
        out.append({
            "type": "Warning", "reason": "EvictionBlocked",
            "involvedObject": obj("PodDisruptionBudget", cfg.get("target_pdb", "pdb")),
            "message": "Cannot evict pod as it would violate the pod's disruption budget",
        })
    elif ftype == "affinity_unsatisfiable":
        out.append({
            "type": "Warning", "reason": "FailedScheduling",
            "involvedObject": obj("Pod", pod_name),
            "message": "0/%s nodes are available: node(s) didn't match Pod's node affinity" % (
                cfg.get("node_count", 3)),
        })
    elif ftype == "hpa_thrashing":
        out.append({
            "type": "Normal", "reason": "ScalingReplicaSet",
            "involvedObject": obj("HorizontalPodAutoscaler", cfg.get("target_hpa", "hpa")),
            "message": "Scaled up replica set to %d" % cfg.get("thrash_max", 8),
        })
        out.append({
            "type": "Normal", "reason": "ScalingReplicaSet",
            "involvedObject": obj("HorizontalPodAutoscaler", cfg.get("target_hpa", "hpa")),
            "message": "Scaled down replica set to %d" % cfg.get("thrash_min", 2),
        })
    elif ftype == "graceful_termination_failed":
        out.append({
            "type": "Warning", "reason": "Unhealthy",
            "involvedObject": obj("Pod", pod_name),
            "message": "Readiness probe failed: connection refused during termination",
        })
    elif ftype == "node_disk_full":
        out.append({
            "type": "Warning", "reason": "FailedCreate",
            "involvedObject": obj("Pod", pod_name),
            "message": "Failed to create pod sandbox: rpc error: code = ResourceExhausted "
                       "desc = write /var/lib/kubelet/pods: no space left on device",
        })
    elif ftype == "tls_certificate_expired":
        out.append({
            "type": "Warning", "reason": "Failed",
            "involvedObject": obj("Pod", pod_name),
            "message": "TLS handshake failed: certificate has expired or is not yet valid",
        })
    return out


def log_lines(cfg: Dict[str, Any], pod_name: str) -> List[str]:
    """新故障类型的容器日志。"""
    ftype = cfg.get("type", "")
    now = fakek8s.now_stamp
    out: List[str] = []
    if ftype == "network_policy_denied":
        out.append("[%s] WARN  upstream request timeout after 3000ms" % now(-60))
        out.append("[%s] WARN  retrying upstream call, attempt 2" % now(-58))
        out.append("[%s] ERROR upstream unavailable: context deadline exceeded" % now(-55))
    elif ftype == "tls_certificate_expired":
        out.append("[%s] INFO  starting app, config loaded" % now(-120))
        out.append("[%s] ERROR SSL handshake failed: certificate expired on %s" % (
            now(-115), cfg.get("cert_expiry", "2025-06-01")))
    elif ftype == "graceful_termination_failed":
        out.append("[%s] INFO  received SIGTERM, shutting down" % now(-30))
        out.append("[%s] WARN  still processing %d in-flight requests" % (
            now(-28), cfg.get("in_flight_requests", 12)))
        out.append("[%s] ERROR forced kill after grace period, %d requests dropped" % (
            now(-2), cfg.get("dropped_requests", 37)))
    return out
