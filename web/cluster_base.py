"""电商集群底座：一套完整的、真实形态的电商微服务拓扑。

## 为什么需要它

之前每关的集群里只有**故障服务本身**。这在技术上说得通（好定位），
但丢掉了排障最真实的一部分：**在几十个服务里找出出问题的那一个**。

真实电商集群里，一个命名空间跑着十几个服务：
网关、订单、支付、库存、优惠券、购物车、搜索、推荐、消息中心……
它们绝大多数是健康的，但它们**互相调用**。
checkout-service 挂了，payment-service 的错误率也会跟着抖；
payment-service 挂了，order-service 会出现超时。

所以底座要提供两件事：
1. **可信的对照**：一堆健康服务，让你看到"别人都是好的，就它有问题"；
2. **真实的依赖链**：让"影响面"（哪些服务受影响）成为可推导的，
   而不是关卡 YAML 里写死的一句话。

## 拓扑

    nginx-gateway
      ├── product-page-service      商品详情页
      ├── order-service             订单
      │     ├── inventory-service   库存
      │     ├── payment-service     支付
      │     └── coupon-service      优惠券
      ├── search-service            搜索
      └── user-profile-service      用户中心

    支撑组件（所有服务都依赖）：
      ├── mysql-order / mysql-product   有状态
      ├── redis-cache                   缓存
      ├── kafka-events                  消息队列
      └── config-center

## 规模与性能

底座是**静态的**（健康服务的 Pod 状态恒定），
只有故障服务受关卡的 fault 影响。所以生成一次、缓存复用即可，
不会拖慢每一关的判定。

集群底座共 14 个服务、约 30 个 Pod。
"""

from __future__ import annotations

import copy
import os
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(_ROOT, "tools") not in sys.path:
    sys.path.insert(0, os.path.join(_ROOT, "tools"))

import engine  # noqa: E402

# 命名空间
NS = "ecommerce-prod"

# ---------------------------------------------------------------------
# 服务拓扑定义
#
# 每个服务：
#   name        部署名
#   replicas    副本数
#   port        容器端口
#   image       镜像
#   cpu/mem     requests 与 limits
#   depends     它依赖谁（用于推导影响面）
#   role        在架构里的角色，用于"哪些服务应该健康"的说明
# ---------------------------------------------------------------------
SERVICES: List[Dict[str, Any]] = [
    {
        "name": "nginx-gateway", "replicas": 2, "port": 80,
        "image": "registry.internal.ecommerce-prod/nginx-gateway:v4.1.0",
        "cpu": ("200m", "1"), "mem": ("256Mi", "512Mi"),
        "depends": [], "role": "南北向入口，所有外部流量先过它",
    },
    {
        "name": "product-page-service", "replicas": 3, "port": 8080,
        "image": "registry.internal.ecommerce-prod/product-page-service:v2.8.1",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["mysql-product", "redis-cache"], "role": "商品详情页聚合服务",
    },
    {
        "name": "order-service", "replicas": 3, "port": 8080,
        "image": "registry.internal.ecommerce-prod/order-service:v3.4.0",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["mysql-order", "redis-cache", "kafka-events"],
        "role": "订单主链路，下单、查单、取消都在这里",
    },
    {
        "name": "checkout-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/checkout-service:v3.2.0",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["order-service", "mysql-order", "redis-cache"],
        "role": "下单结算编排，调订单、算优惠、发起支付",
    },
    {
        "name": "payment-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/payment-service:v1.9.3",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["mysql-order"], "role": "支付网关对接与对账",
    },
    {
        "name": "order-processor", "replicas": 3, "port": 9090,
        "image": "registry.internal.ecommerce-prod/order-processor:v4.2.0",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["kafka-events", "mysql-order"],
        "role": "订单事件消费者组，异步处理订单流转",
    },
    {
        "name": "inventory-service", "replicas": 3, "port": 8080,
        "image": "registry.internal.ecommerce-prod/inventory-service:v1.6.2",
        "cpu": ("300m", "1"), "mem": ("768Mi", "1536Mi"),
        "depends": ["mysql-product"], "role": "库存扣减与回补",
    },
    {
        "name": "coupon-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/coupon-service:v1.2.0",
        "cpu": ("300m", "1"), "mem": ("512Mi", "1Gi"),
        "depends": ["mysql-order"], "role": "优惠券核销",
    },
    {
        "name": "cart-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/cart-service:v2.1.4",
        "cpu": ("300m", "1"), "mem": ("768Mi", "1536Mi"),
        "depends": ["redis-cache"], "role": "购物车",
    },
    {
        "name": "search-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/search-service:v5.0.1",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["mysql-product"], "role": "站内搜索",
    },
    {
        "name": "recommend-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/recommend-service:v1.4.7",
        "cpu": ("500m", "2"), "mem": ("1Gi", "2Gi"),
        "depends": ["mysql-product", "kafka-events"], "role": "首页与详情页推荐",
    },
    {
        "name": "user-profile-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/user-profile-service:v1.5.2",
        "cpu": ("300m", "1"), "mem": ("512Mi", "1Gi"),
        "depends": ["mysql-order"], "role": "用户中心与收货地址",
    },
    {
        "name": "message-center", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/message-center:v2.2.1",
        "cpu": ("300m", "1"), "mem": ("512Mi", "1Gi"),
        "depends": ["kafka-events"], "role": "站内信与推送",
    },
    {
        "name": "settlement-service", "replicas": 2, "port": 8080,
        "image": "registry.internal.ecommerce-prod/settlement-service:v1.1.0",
        "cpu": ("300m", "1"), "mem": ("768Mi", "1536Mi"),
        "depends": ["mysql-order", "kafka-events"], "role": "商家对账与结算",
    },
]

# 有状态支撑组件
STATEFUL: List[Dict[str, Any]] = [
    {
        "name": "mysql-order", "replicas": 1, "port": 3306,
        "image": "registry.internal.ecommerce-prod/mysql:8.0.36",
        "cpu": ("1", "4"), "mem": ("2Gi", "8Gi"),
        "kind": "StatefulSet", "role": "订单与支付数据库",
    },
    {
        "name": "mysql-product", "replicas": 1, "port": 3306,
        "image": "registry.internal.ecommerce-prod/mysql:8.0.36",
        "cpu": ("1", "4"), "mem": ("2Gi", "8Gi"),
        "kind": "StatefulSet", "role": "商品与库存数据库",
    },
]

# 无状态支撑组件
SUPPORT: List[Dict[str, Any]] = [
    {
        "name": "redis-cache", "replicas": 2, "port": 6379,
        "image": "registry.internal.ecommerce-prod/redis:7.2.4",
        "cpu": ("500m", "2"), "mem": ("2Gi", "4Gi"),
        "kind": "StatefulSet", "role": "会话与热点数据缓存",
    },
    {
        "name": "kafka-events", "replicas": 3, "port": 9092,
        "image": "registry.internal.ecommerce-prod/kafka:3.7.0",
        "cpu": ("1", "4"), "mem": ("2Gi", "8Gi"),
        "kind": "StatefulSet", "role": "领域事件总线",
    },
]


def _dep_of(name: str) -> List[str]:
    for svc in SERVICES:
        if svc["name"] == name:
            return list(svc.get("depends") or [])
    return []


def dependents_of(name: str) -> List[str]:
    """谁直接依赖 name。

    用来推导"这个服务挂了，谁会受影响"——
    这是关卡里"业务影响"那一段的依据，不该是手写的。
    """
    out = []
    for svc in SERVICES:
        if name in (svc.get("depends") or []):
            out.append(svc["name"])
    return out


def impact_chain(name: str) -> List[List[str]]:
    """受影响的服务链（广度优先）。

    返回 [[直接受影响], [间接受影响], ...]。
    """
    seen = {name}
    frontier = [name]
    levels: List[List[str]] = []
    for _ in range(4):
        nxt: List[str] = []
        for cur in frontier:
            for dep in dependents_of(cur):
                if dep not in seen:
                    seen.add(dep)
                    nxt.append(dep)
        if not nxt:
            break
        levels.append(sorted(nxt))
        frontier = nxt
    return levels


def _deployment_manifest(svc: Dict[str, Any], stable: bool = False) -> Dict[str, Any]:
    """把服务定义转成 Deployment 清单。"""
    name = svc["name"]
    req_cpu, lim_cpu = svc["cpu"]
    req_mem, lim_mem = svc["mem"]
    kind = svc.get("kind", "Deployment")
    metadata: Dict[str, Any] = {
        "name": name,
        "namespace": NS,
        "labels": {"app": name, "component": name.split("-")[0]},
    }
    spec: Dict[str, Any] = {
        "replicas": svc["replicas"],
        "selector": {"matchLabels": {"app": name}},
        "template": {
            "metadata": {"labels": {"app": name}},
            "spec": {
                "containers": [{
                    "name": name,
                    "image": svc["image"],
                    "imagePullPolicy": "IfNotPresent",
                    "ports": [{"name": "http", "containerPort": svc["port"]}],
                    "env": [
                        {"name": "SPRING_PROFILES_ACTIVE", "value": "prod"},
                        {"name": "SERVICE_NAME", "value": name},
                    ],
                    "resources": {
                        "requests": {"cpu": req_cpu, "memory": req_mem},
                        "limits": {"cpu": lim_cpu, "memory": lim_mem},
                    },
                    "readinessProbe": {
                        "httpGet": {"path": "/actuator/health/readiness",
                                    "port": svc["port"]},
                        "initialDelaySeconds": 10,
                        "periodSeconds": 5,
                        "timeoutSeconds": 2,
                        "failureThreshold": 3,
                    },
                    "livenessProbe": {
                        "httpGet": {"path": "/actuator/health/liveness",
                                    "port": svc["port"]},
                        "initialDelaySeconds": 30,
                        "periodSeconds": 10,
                        "timeoutSeconds": 3,
                        "failureThreshold": 3,
                    },
                }],
            },
        },
    }
    if kind == "StatefulSet":
        metadata["labels"]["role"] = "stateful"
        spec["serviceName"] = name
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": metadata, "spec": spec}


def _service_manifest(svc: Dict[str, Any]) -> Dict[str, Any]:
    name = svc["name"]
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": name,
            "namespace": NS,
            "labels": {"app": name},
        },
        "spec": {
            "type": "ClusterIP",
            "selector": {"app": name},
            "ports": [{"name": "http", "port": 80, "targetPort": svc["port"]}],
        },
    }


def base_manifests(skip: Optional[set] = None) -> List[Dict[str, Any]]:
    """生成整个电商集群的清单。

    这些是**健康**的服务。关卡自己的清单会在它之上覆盖同名对象，
    所以关卡可以自由地"把某个服务弄坏"，而其它服务保持正常。

    **skip**：关卡自己定义了的服务要从底座里排除。
    这不是可选优化，是必需的——Deployment 派生的 Pod 名是确定性的
    （workload-7c9d4f6b8-xxxx），底座和关卡都定义同一个服务时，
    两次派生的 Pod 会**同名合并**，副本数变成两者之和。
    真实集群里一个服务只有一份 Deployment，所以这里必须让关卡的定义生效、
    底座的让位。
    """
    skip = skip or set()
    out: List[Dict[str, Any]] = []
    for svc in SERVICES + STATEFUL + SUPPORT:
        if svc["name"] in skip:
            continue
        out.append(_deployment_manifest(svc))
        out.append(_service_manifest(svc))
    return out


def base_configmaps(skip: Optional[set] = None) -> List[Dict[str, Any]]:
    """支撑组件的配置对象。

    skip 同样生效：L05 的故障是"order-service-config 不存在"，
    底座要是把这个对象建出来，故障就不成立了。
    """
    skip = skip or set()
    out = []
    for svc in SERVICES:
        if svc["name"] in skip:
            continue
        out.append({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "%s-config" % svc["name"],
                "namespace": NS,
                "labels": {"app": svc["name"]},
            },
            "data": {
                "application.properties": (
                    "server.port=%d\\nspring.profiles.active=prod\\n"
                    "management.endpoints.web.exposure.include=health,info"
                    % svc["port"]
                ),
            },
        })
    return out


def level_service_names(level: Any) -> set:
    """从关卡自己的清单里取出它定义了哪些服务。

    这些服务要从底座里排除，让关卡的定义生效。

    清单解析走 engine.load_yaml_file_all（按 mtime+size 缓存）：
    之前每次调用都 open + safe_load_all，而建会话时每关都要调一次，
    是 /api/session 的固定开销。
    """
    names = set()
    raw = getattr(level, "raw", {}) or {}
    fault = raw.get("fault", {}) or {}
    for key in ("target_deployment", "target_service"):
        v = fault.get(key)
        if v:
            names.add(v)
    # 关卡自己的 manifest 里显式声明的 Deployment/StatefulSet/Service 名。
    # 路径是相对项目根的（如 lab/manifests/L05/deployment.yaml），
    # 所以要用绝对路径去读，不能依赖当前工作目录。
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for entry in (raw.get("lab", {}) or {}).get("manifests", []) or []:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        full = path if os.path.isabs(path) else os.path.join(root, path)
        try:
            docs = engine.load_yaml_file_all(full)
        except Exception:
            continue
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if doc.get("kind") in ("Deployment", "StatefulSet", "Service"):
                name = ((doc.get("metadata") or {}).get("name"))
                if name:
                    names.add(name)
    return names


def cluster_overview() -> Dict[str, Any]:
    """给"集群总览"面板用的一张表。

    网页版首页与排查页都要用这张表：
    让玩家一眼看到集群里有哪些服务、谁健康、谁不健康。
    """
    rows = []
    for svc in SERVICES:
        rows.append({
            "name": svc["name"],
            "replicas": svc["replicas"],
            "role": svc["role"],
            "depends": list(svc.get("depends") or []),
            "kind": "Deployment",
        })
    for svc in STATEFUL + SUPPORT:
        rows.append({
            "name": svc["name"],
            "replicas": svc["replicas"],
            "role": svc["role"],
            "depends": [],
            "kind": svc.get("kind", "StatefulSet"),
        })
    return {"namespace": NS, "services": rows}


_CATALOG_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def service_catalog() -> Dict[str, Dict[str, Any]]:
    """按名字索引的服务目录，供关卡查询（比如算影响面）。

    结果缓存：底座是静态的，但这个函数被每次 /api/cluster 调用好几次
    （service_health 一次、impact_graph 一次、impact_section 一次），
    每次都重建整张字典纯属浪费。
    """
    global _CATALOG_CACHE
    if _CATALOG_CACHE is not None:
        return _CATALOG_CACHE
    catalog: Dict[str, Dict[str, Any]] = {}
    for svc in SERVICES + STATEFUL + SUPPORT:
        catalog[svc["name"]] = svc
    _CATALOG_CACHE = catalog
    return catalog


def clone(obj: Any) -> Any:
    """深拷贝，避免底座被关卡改动污染。"""
    return copy.deepcopy(obj)
