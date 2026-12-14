"""新增故障类型：真实电商集群里常见、但原有 17 种覆盖不到的故障。

## 为什么要加

原来的故障类型集中在**单服务、单对象**的层面：
CrashLoopBackOff、OOMKilled、探针写错、selector 不匹配……
这些是"某个服务自己坏了"。

但真实生产里更常见、更难查的是**跨对象、跨层**的故障：
NetworkPolicy 把流量挡了（Pod 全绿但连不上）、
Ingress 路由指向了不存在的后端（外部 503 但集群内正常）、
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

import datetime
import math
from typing import Any, Dict, List, Tuple

import fakek8s


# 模拟当前日期（YYYY-MM-DD）。fakek8s 只暴露了 SIM_EPOCH（unix 秒），
# 没有 SIM_EPOCH_DATE 常量；这里从 SIM_EPOCH 推导，保持与模拟器时钟一致。
# 二期可由 fakek8s 统一暴露 SIM_EPOCH_DATE 后改为直接引用。
SIM_EPOCH_DATE = datetime.datetime.fromtimestamp(
    fakek8s.SIM_EPOCH, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------
# 1. network_policy_denied：NetworkPolicy 把流量挡了
#
# 症状：Pod 全绿，但跨服务访问超时（不是 refused，是 timeout）。
# 为什么难查：超时比拒绝更模糊，超时可能是网络问题、
# DNS 问题、Service 问题、也可能是策略问题。
# 判据：超时（不是 refused） + Pod 全绿 + Service 端点正常
#      + 有一条选中目标 Pod 却没有放行规则的策略 -> 问题在网络策略层
#
# 语义要点（真实 K8s）：NetworkPolicy 是 additive 的——任一策略选中 Pod
# 即隔离该方向，但所有选中策略的放行规则取并集，任一策略放行即通。
# 空 ingress 规则 = 默认拒绝，再由其它策略补放行。
#
# 保真度披露：上游 K8s 对 netpol 丢包不发任何 Event（静默丢弃）。
# 下面的 NetworkPolicyDenied 事件是模拟器注入的教学信号，关卡文本必须
# 披露这一点；生产判据靠 CNI 流日志 / Hubble drop / 抓包。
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

    # ---- Ingress：每条路径的后端 Service 都必须真的能选到 Pod ----------
    # 判据必须落在**全部路径**上，不能"任一路径能选到 Pod 就算修好"：
    # 故障态里 /api -> shop-api 本来就是健康的，若按"任一"判定，
    # 玩家对 shop-api 做一次无关的 scale 就会把故障态清除，
    # 而真正断掉的 /promotion 仍指向不存在的 Service。
    if ftype == "ingress_no_backend":
        ing_name = cfg.get("target_ingress") or ""
        ing = ns_data.get("resources", {}).get("ingresses", {}).get(ing_name)
        if ing is None:
            return False, "Ingress %s 不存在" % ing_name
        spec = ing.get("spec", {}) or {}
        rules = spec.get("rules", []) or []
        services = ns_data.get("resources", {}).get("services", {})
        pods = ns_data.get("resources", {}).get("pods", {})
        paths = [path
                 for rule in rules
                 for path in ((rule.get("http", {}) or {}).get("paths", []) or [])]
        if not paths:
            return False, "Ingress %s 没有声明任何路径，无法判定" % ing_name
        for path in paths:
            path_name = path.get("path", "") or "/"
            backend = (path.get("backend", {}) or {}).get("service", {}) or {}
            svc_name = backend.get("name", "")
            svc = services.get(svc_name)
            if svc is None:
                return False, "Ingress %s 路径 %s 的后端 Service %s 不存在" % (
                    ing_name, path_name, svc_name or "<空>")
            sel = (svc.get("spec", {}) or {}).get("selector") or {}
            matched = [p for p in pods.values()
                       if fakek8s.match_labels(
                           (p.get("metadata", {}) or {}).get("labels", {}) or {},
                           fakek8s._selector_to_string(sel))]
            if not matched:
                return False, "Ingress %s 路径 %s 的后端 %s 仍选不到任何 Pod" % (
                    ing_name, path_name, svc_name)
        return True, "Ingress %s 的每条路径后端都能选到 Pod" % ing_name

    # ---- PDB：预算必须重新放行至少一个驱逐 --------------------------
    # 两条等价修法都要认：
    #   1. minAvailable 降到副本数以下；
    #   2. 去掉 minAvailable、改用 maxUnavailable >= 1。
    # disruptionsAllowed = 当前健康数 - desiredHealthy，只要 >= 1 就算修好。
    if ftype == "pdb_blocks_eviction":
        pdb_name = cfg.get("target_pdb") or ""
        pdb = ns_data.get("resources", {}).get("poddisruptionbudgets", {}).get(pdb_name)
        if pdb is None:
            return False, "PodDisruptionBudget %s 不存在" % pdb_name
        spec = pdb.get("spec", {}) or {}
        dep = fakek8s._target_deployment(cfg, ns_data)
        replicas = int(dep.get("spec", {}).get("replicas", 1) or 1) if dep else 1
        min_avail = spec.get("minAvailable")
        max_unavail = spec.get("maxUnavailable")

        def _to_count(value: Any, base: int) -> int:
            text = str(value).strip()
            if text.endswith("%"):
                try:
                    # 真实 PDB 控制器对百分比用 GetScaledValueFromIntOrPercent
                    # 的 roundUp=true：minAvailable 与 maxUnavailable 的百分比
                    # 换算都向上取整（minAvailable 取整后更严格，maxUnavailable
                    # 取整后 desiredHealthy 更低）。向下取整会算错边界水位。
                    return int(math.ceil(base * float(text[:-1]) / 100.0))
                except ValueError:
                    return 0
            try:
                return int(text)
            except (TypeError, ValueError):
                return 0

        if min_avail is not None:
            desired = _to_count(min_avail, replicas)
            if desired < replicas:
                return True, "PDB %s 的 minAvailable=%s 已低于副本数 %d，驱逐不再被卡住" % (
                    pdb_name, min_avail, replicas)
            return False, "PDB %s 的 minAvailable=%s 仍不低于副本数 %d" % (
                pdb_name, min_avail, replicas)
        if max_unavail is not None:
            allowed = _to_count(max_unavail, replicas)
            if allowed >= 1:
                return True, "PDB %s 的 maxUnavailable=%s 允许同时驱逐 %d 个，预算已放行" % (
                    pdb_name, max_unavail, allowed)
            return False, "PDB %s 的 maxUnavailable=%s 仍不允许任何驱逐" % (
                pdb_name, max_unavail)
        return False, "PDB %s 既没有 minAvailable 也没有 maxUnavailable" % pdb_name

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
        # 判据：缩容稳定窗口拉大到合理范围（>= 300s，Kubernetes 默认值）。
        # 稳定窗口的语义是两个方向都取保守值：缩容取窗口内最大建议、
        # 扩容取窗口内最小建议。窗口太短，波谷里的低建议值就会立刻生效。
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
        if not expires:
            return False, "Secret %s 没有声明证书有效期，无法判定" % sec_name
        if str(expires) > SIM_EPOCH_DATE:
            return True, "Secret %s 的证书有效期已延到 %s" % (sec_name, expires)
        return False, "Secret %s 的证书已过期（有效期 %s，不晚于模拟当前日期 %s）" % (
            sec_name, expires, SIM_EPOCH_DATE)

    return False, "未知故障类型：%s" % ftype


def event_lines(cfg: Dict[str, Any], pod_name: str,
                namespace: str = "ecommerce-prod") -> List[Dict[str, Any]]:
    """新故障类型产生的事件。

    **事件对象的结构必须和引擎里其它故障类型一致**：
    用 involvedObject（kind + name + namespace），
    不是自己定义的 "object" 字段。
    早前这里用了 "object"，导致 kubectl get events 的 OBJECT 列全是空的，
    玩家看不到事件挂在谁身上——而那恰恰是最关键的信息。

    保真度披露（关卡文本必须同步说明）：
    - NetworkPolicyDenied：上游 K8s 对 netpol 丢包不发 Event，这是教学信号；
    - EvictionBlocked：真实形态是 Eviction API 的 429 响应体 / drain 报错，
      不是 Event，这里渲染成 Warning 便于在事件流里观察；
    - NoBackend：真实 ingress-nginx 把后端解析失败记在 controller 日志里，
      事件流不保证有同名事件，这里是教学信号；
    - "during termination" 后缀：真实 kubelet 的 Unhealthy 消息没有这个
      限定词，是模拟器加的教学辅助。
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
        # 真实调度器的措辞带节点计数后缀与 affinity/selector 并列：
        # "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector."
        # （kube-scheduler nodeaffinity 插件的 ErrReasonPod，事件框架按原因统计节点数）。
        node_count = cfg.get("node_count", 3)
        out.append({
            "type": "Warning", "reason": "FailedScheduling",
            "involvedObject": obj("Pod", pod_name),
            "message": "0/%s nodes are available: %s node(s) didn't match Pod's node affinity/selector." % (
                node_count, node_count),
        })
    elif ftype == "hpa_thrashing":
        # 真实集群里两类事件各挂各的对象：
        #   - HPA 控制器发 SuccessfulRescale，挂在 HPA 对象上；
        #   - deployment-controller 发 ScalingReplicaSet，挂在 Deployment 上。
        # 早前把 ScalingReplicaSet 挂到 HPA 对象上是错的。
        dep_name = cfg.get("target_deployment", "deployment")
        rs_name = "%s-%s" % (dep_name, fakek8s._pod_template_hash(dep_name))
        out.append({
            "type": "Normal", "reason": "SuccessfulRescale",
            "involvedObject": obj("HorizontalPodAutoscaler", cfg.get("target_hpa", "hpa")),
            "message": "New size: %d; reason: cpu resource utilization (percentage of request) above target" % cfg.get("thrash_max", 8),
        })
        out.append({
            "type": "Normal", "reason": "SuccessfulRescale",
            "involvedObject": obj("HorizontalPodAutoscaler", cfg.get("target_hpa", "hpa")),
            "message": "New size: %d; reason: All metrics below target" % cfg.get("thrash_min", 2),
        })
        out.append({
            "type": "Normal", "reason": "ScalingReplicaSet",
            "involvedObject": obj("Deployment", dep_name),
            "message": "Scaled up replica set %s to %d" % (rs_name, cfg.get("thrash_max", 8)),
        })
        out.append({
            "type": "Normal", "reason": "ScalingReplicaSet",
            "involvedObject": obj("Deployment", dep_name),
            "message": "Scaled down replica set %s to %d" % (rs_name, cfg.get("thrash_min", 2)),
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
        # 被挡的是目标服务（pricing-service）：请求根本进不来，所以它的日志
        # 里没有事故期间的业务处理记录，也没有 ERROR——只有事故开始前的
        # 历史业务记录和最近的探针访问。超时错误发生在调用方（checkout-service）
        # 那一侧，不在被挡的目标上。
        out.append("[%s] INFO  app started, listening on port 8080" % now(-900))
        out.append("[%s] INFO  request handled GET /api/pricing 200 in 14ms" % now(-895))
        out.append("[%s] INFO  request handled GET /api/pricing 200 in 12ms" % now(-890))
        out.append("[%s] INFO  request handled GET /api/pricing 200 in 15ms" % now(-885))
        out.append("[%s] INFO  GET /actuator/health 200 in 1ms" % now(-120))
        out.append("[%s] INFO  GET /actuator/health 200 in 1ms" % now(-60))
        out.append("[%s] INFO  GET /actuator/health 200 in 1ms" % now(-30))
    elif ftype == "tls_certificate_expired":
        out.append("[%s] INFO  starting app, config loaded" % now(-120))
        out.append("[%s] ERROR SSL handshake failed: certificate expired on %s" % (
            now(-115), cfg.get("cert_expiry", "2025-06-01")))
    elif ftype == "graceful_termination_failed":
        # 本关应用的死法是"收到 SIGTERM 就退，不等在途请求"：
        # 请求在 SIGTERM 那一刻被切断，不是宽限期耗尽后被 SIGKILL。
        # 另一种死法（应用不响应 SIGTERM、宽限期耗尽被 SIGKILL）不在本关发生。
        #
        # 保真度披露：这段 SIGTERM/shutdown 记录语义上属于**上一个实例**
        # （发布时被替换的旧副本），真实集群里要用 kubectl logs --previous
        # 才能看到，当前实例（Running 1/1）的日志是正常的。模拟器没有按
        # previous/当前区分渲染（log_lines 不接收 previous 参数），把终止
        # 记录渲染进了当前日志；关卡文本（L19 symptoms）必须披露这一点。
        out.append("[%s] INFO  received SIGTERM, shutting down" % now(-30))
        out.append("[%s] WARN  still processing %d in-flight requests" % (
            now(-29), cfg.get("in_flight_requests", 12)))
        out.append("[%s] INFO  shutdown complete, in-flight requests not drained" % now(-28))
    return out
