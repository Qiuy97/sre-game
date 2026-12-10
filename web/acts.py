"""幕的定义。

幕是关卡的分组单位。原来只有四幕（Kubernetes），扩展到全技术栈后有十幕，
所以幕的标题与说明必须**由数据给出**，不能写死在前端里——
写死的话新加一幕，页面上就会少一组关卡，而且不报错，很难发现。

前端通过 /api/acts 取这份列表来渲染分组。
"""

from __future__ import annotations

from typing import Any, Dict, List

ACTS: List[Dict[str, Any]] = [
    {
        "no": 1,
        "title": "第一幕 · 基础观察",
        "desc": "读懂集群状态，分清 Pod、容器与 Deployment",
    },
    {
        "no": 2,
        "title": "第二幕 · 网络与配置",
        "desc": "流量为何到达、配置从哪来、探针如何杀进程",
    },
    {
        "no": 3,
        "title": "第三幕 · 调度与资源",
        "desc": "Pod 为何跑不动、资源为何被杀",
    },
    {
        "no": 4,
        "title": "第四幕 · 可靠性与恢复",
        "desc": "控制变更风险，在依赖失效时保持业务",
    },
    {
        "no": 5,
        "title": "第五幕 · 主机与系统",
        "desc": "CPU、内存、磁盘、文件句柄——机器本身的故障",
    },
    {
        "no": 6,
        "title": "第六幕 · 网络与接入",
        "desc": "DNS 解析、TLS 证书、502 与 504 的分层定位",
    },
    {
        "no": 7,
        "title": "第七幕 · 数据库与缓存",
        "desc": "慢查询、锁等待、主从延迟、大 key 与缓存击穿",
    },
    {
        "no": 8,
        "title": "第八幕 · 消息与中间件",
        "desc": "消费滞后、重复消费、消息积压引发的反压",
    },
    {
        "no": 9,
        "title": "第九幕 · 运行时与性能",
        "desc": "GC 频繁、线程池打满、连接池耗尽、慢接口劣化",
    },
    {
        "no": 10,
        "title": "第十幕 · 发布与变更",
        "desc": "配置漂移、依赖冲突、灰度不一致与回滚的代价",
    },
]


def acts_view() -> List[Dict[str, Any]]:
    """给前端的幕列表。"""
    return [{"no": a["no"], "title": a["title"], "desc": a["desc"]}
            for a in ACTS]
