"""Kafka 模拟器。

## 覆盖的排查方向

    消费滞后              → lag 涨了，但消费者是活的还是死的要分开看
    重复消费              → 消费组在 rebalance 时重复投递
    分区不均              → 某个分区积压，其它分区闲着
    消息积压反压数据库    → 消费太慢 → 写库变慢 → 库再变慢
    消费组重平衡风暴      → 每次 rebalance 都丢一批 offset
    消息丢失              → acks 配置与副本数

## 输出形态

Kafka 的脚本输出是表格，判断全在列上：

    GROUP  TOPIC  PARTITION  CURRENT-OFFSET  LOG-END-OFFSET  LAG  CONSUMER-ID

LAG = LOG-END-OFFSET - CURRENT-OFFSET。
**LAG 大不等于有问题**——要看消费者还在不在动：
CURRENT-OFFSET 每隔一会儿还在涨，说明只是处理得慢；
不涨了，说明消费者已经卡死或反复 rebalance。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class KafkaSystem:
    """Kafka 运维脚本相关的命令。"""

    name = "kafka"

    COMMANDS = ("kafka-consumer-groups.sh", "kafka-topics.sh",
                "kafka-run-class.sh", "kafka-configs.sh")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd in self.COMMANDS:
            return True
        # kafka-run-class.sh kafka.tools.GetOffsetShell 也是一个整体
        if cmd == "kafka-run-class.sh":
            return True
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        joined = " ".join(argv)
        if "consumer-groups" in joined:
            return self._consumer_groups(argv, world)
        if "topics" in joined:
            return self._topics(argv, world)
        if "GetOffsetShell" in joined:
            return self._offset_shell(argv, world)
        if "configs" in joined:
            return self._configs(argv, world)
        return ("", "bash: %s: command not found\n" % cmd, 127)

    # -- 实例 ------------------------------------------------------
    def _instance(self, world: Dict[str, Any]) -> Dict[str, Any]:
        services = world.get("services", {})
        target = str((world.get("fault") or {}).get("target") or "")
        if target and target in services:
            return services[target]
        for name in sorted(services):
            if services[name].get("kind") == "kafka":
                return services[name]
        for name in sorted(services):
            return services[name]
        return {}

    # -- 命令 ------------------------------------------------------
    def _consumer_groups(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        inst = self._instance(world)
        detail = inst.get("detail") or {}
        groups = list(detail.get("consumer_groups") or [])
        if not groups:
            groups = [{
                "group": "order-processor",
                "topic": "order-events",
                "partitions": [{
                    "partition": 0, "current": 1024000, "end": 1024000, "lag": 0,
                    "consumer": "order-processor-1-abc123"},
                    {"partition": 1, "current": 1024000, "end": 1024000, "lag": 0,
                    "consumer": "order-processor-1-abc123"},
                ],
            }]
        lines = ["GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG "
                 "CONSUMER-ID HOST CLIENT-ID"]
        for group in groups:
            for p in group.get("partitions", []):
                lines.append("%s %s %s %s %s %s %s %s /10.20.3.11 %s"
                             % (group.get("group", ""), group.get("topic", ""),
                                p.get("partition", 0), p.get("current", 0),
                                p.get("end", 0), p.get("lag", 0),
                                p.get("consumer", "-"), p.get("host", "10.20.3.11"),
                                p.get("consumer", "-")))
        lines.append("")
        return "\n".join(lines), "", 0

    def _topics(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        inst = self._instance(world)
        detail = inst.get("detail") or {}
        topics = list(detail.get("topics") or [])
        if not topics:
            topics = [{"name": "order-events", "partitions": 3, "replicas": 1}]
        lines = ["Topic: %s\tPartitionCount: %d\tReplicationFactor: %d"
                 % (t.get("name"), t.get("partitions", 3), t.get("replicas", 1))
                 for t in topics]
        for t in topics:
            for p in t.get("partition_detail", []) or []:
                lines.append("  Topic: %s Partition: %d Leader: %s "
                             "Replicas: %s Isr: %s"
                             % (t.get("name"), p.get("partition"),
                                p.get("leader", "1"), p.get("replicas", "1"),
                                p.get("isr", "1")))
        return "\n".join(lines), "", 0

    def _offset_shell(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        inst = self._instance(world)
        metrics = inst.get("metrics") or {}
        return ("%s:1024000\n" % metrics.get("topic", "order-events"), "", 0)

    def _configs(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        inst = self._instance(world)
        metrics = inst.get("metrics") or {}
        items = [
            ("cleanup.policy", metrics.get("cleanup_policy", "delete")),
            ("retention.ms", metrics.get("retention_ms", "604800000")),
            ("min.insync.replicas", metrics.get("min_insync_replicas", "1")),
        ]
        return "\n".join("%s = %s" % (k, v) for k, v in items), "", 0


# --------------------------------------------------------------------------
# 故障类型：消费滞后
# --------------------------------------------------------------------------

@faults.register_injector("kafka_consumer_lag")
def _inject_lag(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"消费滞后"落到 broker 上。

    现象要能互相印证：
      - LAG 一列很大
      - 但 CURRENT-OFFSET 还在缓慢增长（消费者活着，只是慢）
      - 某个分区明显比其它分区滞后（数据倾斜）或者所有分区都滞后（消费者慢）
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    partitions = int(params.get("partitions") or 3)
    lag = int(params.get("lag") or 380000)
    skew = bool(params.get("skew"))
    end = int(params.get("log_end_offset") or 1400000)
    current = end - lag
    detail["consumer_groups"] = [{
        "group": str(params.get("group") or "order-processor"),
        "topic": str(params.get("topic") or "order-events"),
        "partitions": [
            {
                "partition": i,
                "current": current if not skew else (end - lag),
                "end": end,
                "lag": lag if (not skew or i == 0) else 0,
                "consumer": "%s-1-abc123" % str(params.get("group") or "order-processor"),
                "host": "10.20.3.11",
            }
            for i in range(partitions)
        ],
    }]
    metrics["topic"] = str(params.get("topic") or "order-events")


@faults.register("kafka_consumer_lag")
def _resolved_lag(world: Dict[str, Any]) -> Tuple[bool, str]:
    """消费滞后解决了吗？

    判据：滞后降到阈值以内。
    不是"消息被消费完了"——那要等到生产端停下来才算，
    排障时需要的是一个"追得上"的判据。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    groups = detail.get("consumer_groups") or []
    worst = 0
    for group in groups:
        for p in group.get("partitions", []):
            worst = max(worst, int(p.get("lag") or 0))
    threshold = int((world.get("fault") or {}).get("params", {}).get("lag_threshold") or 1000)
    if worst <= threshold:
        return True, "消费滞后已降到 %d（阈值 %d）" % (worst, threshold)
    return False, "消费滞后仍是 %d，超过阈值 %d" % (worst, threshold)
