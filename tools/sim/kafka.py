"""Kafka 模拟器。

## 覆盖的排查方向

    消费滞后              → lag 涨了，但消费者是活的还是死的要分开看
    重平衡风暴            → 消费者被踢出组，offset 反复回退
    分区不均              → 生产端 key 写死，一个分区吃掉全部流量
    重复消费              → 处理完还没提交 offset 就崩了，重启后重放
    消息积压反压数据库    → 消费端疯狂写库，把数据库连接打满
    消息丢失              → acks 与 min.insync.replicas 跟副本数不匹配

## 输出形态

Kafka 的脚本输出是表格，判断全在列上：

    GROUP  TOPIC  PARTITION  CURRENT-OFFSET  LOG-END-OFFSET  LAG  CONSUMER-ID

LAG = LOG-END-OFFSET - CURRENT-OFFSET。
**LAG 大不等于有问题**——要看消费者还在不在动：
CURRENT-OFFSET 每隔一会儿还在涨，说明只是处理得慢；
不涨了，说明消费者已经卡死或被反复踢出组。

反过来也成立：**LAG 小不等于没丢数据**。acks=1 时 broker 挂了仍然会回 ack，
副本没同步的数据直接消失，LAG 依然可以是 0。

## 这个模拟器管的命令

    kafka-consumer-groups.sh   --describe / --state / --members / --list
                              --reset-offsets / --delete
    kafka-topics.sh            --list / --describe / --describe --config / --alter
    kafka-run-class.sh         kafka.tools.GetOffsetShell
                              kafka.tools.DumpLogSegments
    kafka-configs.sh           --describe / --alter（topic 与 group 两类实体）
    cat/tail/grep             /var/log/kafka/ 下的日志
    sed -i                     /opt/app 下的应用配置、/etc/prometheus/rules 下的规则
    systemctl                  消费实例（<group>-consumer@N）与生产端（<group>-producer）

日志文件是**从世界状态渲染出来的**，所以任何一条改动世界状态的命令，
刷新日志后都能看出差别——这是这一套模拟器的判别力来源。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from . import faults
from . import state as sim_state

# 消费者实例的 client-id 后缀，按实例序号取
_SUFFIXES = ["abc123", "def456", "ghi789", "jkl012", "mno345", "pqr678", "stu901", "vwx234"]


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------

def _flag(argv: List[str], name: str, default: Optional[str] = None) -> Optional[str]:
    """取 --flag value 或 --flag=value 形式的参数值。"""
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return default


def _has(argv: List[str], name: str) -> bool:
    return any(arg == name for arg in argv)


def _save(world: Dict[str, Any]) -> None:
    sim_state.save_world(world)


def _kafka_service(world: Dict[str, Any]) -> Dict[str, Any]:
    """找到 Kafka 实例。

    先按 kind 找，再退回故障目标——一个关卡里可能同时有 kafka 和 mysql
    实例，而故障目标未必是 kafka 那个。
    """
    services = world.get("services", {})
    for name in sorted(services):
        if services[name].get("kind") == "kafka":
            return services[name]
    target = str((world.get("fault") or {}).get("target") or "")
    if target in services:
        return services[target]
    for name in sorted(services):
        return services[name]
    return {}


def _mysql_service(world: Dict[str, Any]) -> Dict[str, Any]:
    services = world.get("services", {})
    for name in sorted(services):
        if services[name].get("kind") == "mysql":
            return services[name]
    return {}


def _detail(svc: Dict[str, Any]) -> Dict[str, Any]:
    return svc.setdefault("detail", {})


def _groups(svc: Dict[str, Any]) -> List[Dict[str, Any]]:
    return _detail(svc).get("consumer_groups") or []


def _group(svc: Dict[str, Any], name: Optional[str] = None) -> Dict[str, Any]:
    groups = _groups(svc)
    if name:
        for group in groups:
            if str(group.get("group")) == name:
                return group
        return {}
    return groups[0] if groups else {}


def _topic(svc: Dict[str, Any], name: Optional[str] = None) -> Dict[str, Any]:
    topics = _detail(svc).get("topics") or []
    if name:
        for topic in topics:
            if str(topic.get("name")) == name:
                return topic
        return {}
    return topics[0] if topics else {}


def _partitions(group: Dict[str, Any]) -> List[Dict[str, Any]]:
    return group.get("partitions") or []


def _assign_partitions(group: Dict[str, Any]) -> None:
    """按实例数重新分配分区。

    Kafka 的规则是"一个分区同一时刻只归一个消费者实例"，
    实例多的时候轮转分配，实例少的时候一个实例要扛多个分区——
    这正是"消费者活着但追不上"的形态来源。
    """
    instances = max(int(group.get("instances") or 1), 1)
    name = str(group.get("group") or "consumer")
    for i, part in enumerate(_partitions(group)):
        idx = i % instances
        part["consumer"] = "%s-%d-%s" % (name, idx + 1,
                                        _SUFFIXES[idx % len(_SUFFIXES)])
        part["host"] = "/10.20.3.%d" % (11 + idx)
        part["client"] = "%s-%d" % (name, idx + 1)


def _members(group: Dict[str, Any]) -> List[Dict[str, Any]]:
    """消费组成员表。

    成员按实例数列全——包括一个分区都没领到的实例，
    真实 Kafka 的 --members 就是这样：#PARTITIONS 那一列会显示 0。
    少了这些空实例，"多起了一个实例"这件事就看不出来了。
    """
    instances = max(int(group.get("instances") or 1), 1)
    name = str(group.get("group") or "consumer")
    members: Dict[str, Dict[str, Any]] = {}
    for i in range(instances):
        cid = "%s-%d-%s" % (name, i + 1, _SUFFIXES[i % len(_SUFFIXES)])
        members[cid] = {
            "consumer": cid,
            "host": "/10.20.3.%d" % (11 + i),
            "client": "%s-%d" % (name, i + 1),
            "partitions": [],
        }
    for part in _partitions(group):
        cid = str(part.get("consumer") or "")
        if cid in members:
            members[cid]["partitions"].append(part.get("partition"))
    return [members[k] for k in sorted(members)]


def _served(group: Dict[str, Any]) -> List[Dict[str, Any]]:
    """有消费者在服务的分区。"""
    return [p for p in _partitions(group)
            if str(p.get("consumer") or "-") != "-"]


def _drain(group: Dict[str, Any], target_lag: int) -> None:
    """有消费者的分区把积压追平；没人管的分区原样留着。

    模拟器不跑时间轴，只把"处置完成之后"的稳态水位写进状态。
    """
    for part in _partitions(group):
        if str(part.get("consumer") or "-") == "-":
            continue
        end = int(part.get("end") or 0)
        lag = min(int(part.get("lag") or 0), target_lag)
        part["lag"] = lag
        part["current"] = end - lag


def _worst_lag(group: Dict[str, Any]) -> int:
    worst = 0
    for part in _partitions(group):
        worst = max(worst, int(part.get("lag") or 0))
    return worst


def _apply_progress(group: Dict[str, Any]) -> None:
    """消费者追不追得上，取决于并行度够不够。

    实例数少于分区数时，Kafka 只能让一个实例串行扛多个分区，
    并行度不够就追不上——这是"消费者活着但一直落后"的物理原因。
    """
    parts = _partitions(group)
    if int(group.get("instances") or 1) < len(parts):
        return
    if group.get("storm"):
        return
    if group.get("catch_up_blocked"):
        return
    _drain(group, int(group.get("drain_lag") or 240))


def _consumer_config(svc: Dict[str, Any]) -> str:
    """消费端的应用配置文件内容。"""
    files = _detail(svc).get("files") or {}
    for path, text in files.items():
        if path.startswith("/opt/app/") and "consumer" in path:
            return text
    return ""


def _apply_consumer_effects(world: Dict[str, Any], svc: Dict[str, Any],
                            group: Dict[str, Any]) -> None:
    """重启消费进程之后，重新按配置推演它对下游的影响。

    - 写库改成幂等：下游的重复行被合并掉
    - 连接池调小：数据库的连接数回落，写库速率回到库能吃下的水位
    """
    content = _consumer_config(svc)
    if re.search(r"^\s*write-mode:\s*upsert\s*$", content, re.M):
        mysql = _mysql_service(world)
        if mysql:
            mysql.setdefault("detail", {})["select_result"] = "Empty set (0.00 sec)"
    m = re.search(r"^\s*maximum-pool-size:\s*(\d+)\s*$", content, re.M)
    if m and group.get("write_rate"):
        pool = int(m.group(1))
        instances = int(group.get("instances") or 1)
        group["db_pool_size"] = pool
        group["write_rate"] = pool * 16 * instances
        mysql = _mysql_service(world)
        if mysql:
            mm = mysql.setdefault("metrics", {})
            max_conn = int(mm.get("max_connections") or 150)
            other = int(group.get("db_other_connections") or 0)
            total = pool * instances
            mm["threads_connected"] = str(min(total + other, max_conn - 2))
            mm["threads_running"] = str(max(min(total, max_conn) // 5, 1))
            mm["max_used_connections"] = str(min(total + other, max_conn - 2))
            mm["active_transactions"] = str(max(min(total, max_conn) // 3, 1))
    _apply_progress(group)


def _producer(svc: Dict[str, Any]) -> Dict[str, Any]:
    return _detail(svc).setdefault("producer", {})


def _restart_producer(svc: Dict[str, Any]) -> None:
    """重启生产端：重新读取配置文件里的生效项。

    配置文件改了不重启是不会生效的——这一条要如实模拟，
    否则玩家会以为改完就万事大吉。
    """
    producer = _producer(svc)
    files = _detail(svc).get("files") or {}
    for path, content in files.items():
        if not path.startswith("/opt/app/"):
            continue
        m = re.search(r"^\s*acks:\s*(\S+)\s*$", content, re.M)
        if m:
            producer["acks"] = m.group(1)
        m = re.search(r"^\s*message-key:\s*(\S+)\s*$", content, re.M)
        if m:
            producer["key"] = m.group(1)
    producer["restarted_at"] = "03:18:40"


def _spread_traffic(svc: Dict[str, Any]) -> None:
    """key 改成按订单号之后，新流量均匀落到各分区。

    倾斜的成因消掉了，历史积压不会凭空消失——这一段只改 end offset。
    """
    producer = _producer(svc)
    spread = int(producer.get("spread_per_partition") or 0)
    if not spread:
        return
    group = _group(svc)
    for part in _partitions(group):
        old_end = int(part.get("end") or 0)
        part["end"] = old_end + spread
        part["current"] = old_end
        part["lag"] = int(part.get("end") or 0) - int(part.get("current") or 0)
    total = sum(int(v) for v in (producer.get("distribution") or {}).values()) or 0
    count = len(_partitions(group)) or 1
    producer["distribution"] = {str(i): total // count for i in range(count)}
    producer["key"] = producer.get("key") or "order_id"


# --------------------------------------------------------------------------
# 命令实现
# --------------------------------------------------------------------------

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
        joined = " ".join(argv)
        # kafka 自己的日志目录
        if cmd in ("cat", "tail", "head", "grep", "wc") and "/var/log/kafka/" in joined:
            return True
        # 应用配置与告警规则文件
        if cmd in ("cat", "tail", "head", "grep", "wc", "sed") and (
                "/opt/app/" in joined or "/etc/prometheus/" in joined):
            return True
        # 消费实例与生产端的 systemd 单元
        if cmd == "systemctl" and re.search(r"-(consumer(@\d+)?|producer)\b", joined):
            return True
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        if cmd == "kafka-consumer-groups.sh":
            return self._consumer_groups(argv, world)
        if cmd == "kafka-topics.sh":
            return self._topics(argv, world)
        if cmd == "kafka-run-class.sh":
            return self._run_class(argv, world)
        if cmd == "kafka-configs.sh":
            return self._configs(argv, world)
        if cmd == "systemctl":
            return self._systemctl(argv, world)
        if cmd == "sed":
            return self._sed(argv, world)
        if cmd in ("cat", "tail", "head", "grep", "wc"):
            return self._file_command(argv, world)
        return ("", "bash: %s: command not found\n" % cmd, 127)

    # -- 消费组 ------------------------------------------------------
    def _consumer_groups(self, argv: List[str],
                         world: Dict[str, Any]) -> Tuple[str, str, int]:
        svc = _kafka_service(world)
        group_name = _flag(argv, "--group")
        if _has(argv, "--list"):
            return self._groups_list(svc), "", 0
        if _has(argv, "--delete"):
            return self._delete_group(svc, group_name, world), "", 0
        if _has(argv, "--reset-offsets"):
            return self._reset_offsets(argv, svc, group_name, world)
        group = _group(svc, group_name)
        if not group:
            return ("Consumer group '%s' does not exist.\n" % (group_name or ""), "", 1)
        if _has(argv, "--state"):
            return self._groups_state(group), "", 0
        if _has(argv, "--members"):
            return self._groups_members(group), "", 0
        return self._groups_describe(group), "", 0

    def _groups_describe(self, group: Dict[str, Any]) -> str:
        lines = ["GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG "
                 "CONSUMER-ID HOST CLIENT-ID"]
        for part in _partitions(group):
            lines.append("%s %s %s %s %s %s %s %s %s" % (
                group.get("group", ""), group.get("topic", ""),
                part.get("partition", 0), part.get("current", 0),
                part.get("end", 0), part.get("lag", 0),
                part.get("consumer", "-"), part.get("host", "-"),
                part.get("client", "-")))
        return "\n".join(lines) + "\n"

    def _groups_state(self, group: Dict[str, Any]) -> str:
        state = str(group.get("state") or "Stable")
        lines = ["GROUP TOPIC PARTITION STATE"]
        for part in _partitions(group):
            if str(part.get("consumer") or "-") == "-":
                part_state = "Empty"
            else:
                part_state = state
            lines.append("%s %s %s %s" % (group.get("group", ""),
                                          group.get("topic", ""),
                                          part.get("partition", 0), part_state))
        return "\n".join(lines) + "\n"

    def _groups_members(self, group: Dict[str, Any]) -> str:
        lines = ["CONSUMER-ID HOST CLIENT-ID #PARTITIONS"]
        for member in _members(group):
            lines.append("%s %s %s %s" % (member["consumer"], member["host"],
                                          member["client"],
                                          len(member["partitions"])))
        return "\n".join(lines) + "\n"

    def _groups_list(self, svc: Dict[str, Any]) -> str:
        lines = ["GROUP TOPIC PARTITION LAG"]
        for group in _groups(svc):
            for part in _partitions(group):
                lines.append("%s %s %s %s" % (group.get("group", ""),
                                              group.get("topic", ""),
                                              part.get("partition", 0),
                                              part.get("lag", 0)))
        return "\n".join(lines) + "\n"

    def _delete_group(self, svc: Dict[str, Any], group_name: Optional[str],
                      world: Dict[str, Any]) -> str:
        """删掉消费组：offset 一起没了，下次从最早的重新消费。

        这是"看着最狠、实际最糟"的动作——它会让积压瞬间归零，
        代价是全量重放一遍。
        """
        detail = _detail(svc)
        groups = detail.get("consumer_groups") or []
        for group in list(groups):
            if group_name and str(group.get("group")) != group_name:
                continue
            groups.remove(group)
        detail["consumer_groups"] = groups
        _save(world)
        return ""

    def _reset_offsets(self, argv: List[str], svc: Dict[str, Any],
                       group_name: Optional[str],
                       world: Dict[str, Any]) -> Tuple[str, str, int]:
        """重置消费组的 offset。

        --to-earliest 往回挪：全量重放，重复消费。
        --to-latest   往前挪：跳过没消费的消息，数据丢了。
        两种都是红线的动作，改完状态要能看出来。
        """
        group = _group(svc, group_name)
        if not group:
            return ("Consumer group '%s' does not exist.\n" % (group_name or ""), "", 1)
        target = "earliest" if _has(argv, "--to-earliest") else "latest"
        if _has(argv, "--dry-run"):
            lines = ["Group %s topic %s" % (group.get("group"), group.get("topic"))]
            for part in _partitions(group):
                new_offset = 0 if target == "earliest" else int(part.get("end") or 0)
                lines.append("  partition %s: current offset %s -> %s"
                             % (part.get("partition"), part.get("current"), new_offset))
            return ("\n".join(lines) + "\n", "", 0)
        if not _has(argv, "--execute"):
            return ("ERROR: Please confirm that you understand the implications of "
                    "modifying the offsets. Use --execute to proceed.\n", "", 1)
        for part in _partitions(group):
            end = int(part.get("end") or 0)
            if target == "earliest":
                part["current"] = 0
                part["lag"] = end
            else:
                part["current"] = end
                part["lag"] = 0
        group.setdefault("offset_ops", []).append({
            "op": "reset-%s" % target,
            "at": "03:20:11",
        })
        _save(world)
        return ("", "", 0)

    # -- topic -------------------------------------------------------
    def _topics(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        svc = _kafka_service(world)
        if _has(argv, "--list"):
            names = [str(t.get("name")) for t in (_detail(svc).get("topics") or [])]
            return ("\n".join(names) + "\n", "", 0)
        topic_name = _flag(argv, "--topic")
        if _has(argv, "--alter"):
            return self._topics_alter(argv, svc, topic_name, world)
        topic = _topic(svc, topic_name)
        if not topic:
            return ("Error while executing topic command : Topic '%s' does not exist.\n"
                    % (topic_name or ""), "", 1)
        if _has(argv, "--config"):
            return "\n".join(_topic_config_lines(topic)) + "\n", "", 0
        lines = ["Topic: %s\tPartitionCount: %d\tReplicationFactor: %d"
                 % (topic.get("name"), int(topic.get("partitions") or 0),
                    int(topic.get("replicas") or 0))]
        for part in topic.get("partition_detail") or []:
            lines.append("  Topic: %s Partition: %d Leader: %s\t"
                         "Replicas: %s\tIsr: %s"
                         % (topic.get("name"), part.get("partition"),
                            part.get("leader", "1"), part.get("replicas", "1"),
                            part.get("isr", "1")))
        return "\n".join(lines) + "\n", "", 0

    def _topics_alter(self, argv: List[str], svc: Dict[str, Any],
                      topic_name: Optional[str],
                      world: Dict[str, Any]) -> Tuple[str, str, int]:
        """改分区数或副本数。"""
        topic = _topic(svc, topic_name)
        if not topic:
            return ("Error while executing topic command : Topic '%s' does not exist.\n"
                    % (topic_name or ""), "", 1)
        changed = False
        new_parts = _flag(argv, "--partitions")
        if new_parts:
            want = int(new_parts)
            have = int(topic.get("partitions") or 0)
            if want < have:
                return ("Error while executing topic command : "
                        "Topic '%s' currently has %d partitions, which is higher "
                        "than the requested %d.\n" % (topic.get("name"), have, want),
                        "", 1)
            detail = topic.get("partition_detail") or []
            replicas = detail[0].get("replicas", "1,2,3") if detail else "1,2,3"
            while len(detail) < want:
                idx = len(detail)
                detail.append({"partition": idx, "leader": detail[0].get("leader", "1")
                               if detail else "1",
                               "replicas": replicas, "isr": replicas})
            topic["partition_detail"] = detail
            topic["partitions"] = want
            changed = True
        new_rf = _flag(argv, "--replication-factor")
        if new_rf:
            want = int(new_rf)
            brokers = len(_detail(svc).get("brokers") or [])
            if brokers and want > brokers:
                return ("Error while executing topic command : Replication factor: %d "
                        "larger than available brokers: %d.\n" % (want, brokers),
                        "", 1)
            topic["replicas"] = want
            changed = True
        if changed:
            _save(world)
        return ("", "", 0)

    # -- kafka-run-class ---------------------------------------------
    def _run_class(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        joined = " ".join(argv)
        svc = _kafka_service(world)
        if "GetOffsetShell" in joined:
            topic_name = _flag(argv, "--topic")
            topic = _topic(svc, topic_name)
            lines = []
            for part in topic.get("partition_detail") or []:
                idx = int(part.get("partition", 0))
                lines.append("%s:%s:%s" % (topic.get("name"), idx,
                                           _partition_end(svc, idx)))
            return ("\n".join(lines) + "\n", "", 0)
        if "DumpLogSegments" in joined:
            return _dump_segments(svc, argv), "", 0
        return ("", "Error: no main class found\n", 1)

    # -- kafka-configs ------------------------------------------------
    def _configs(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        svc = _kafka_service(world)
        entity_type = _flag(argv, "--entity-type", "topics")
        entity_name = _flag(argv, "--entity-name")
        if _has(argv, "--alter"):
            return self._configs_alter(argv, svc, entity_type, entity_name, world)
        if entity_type == "groups":
            group = _group(svc, entity_name)
            if not group:
                return ("Error while executing config command : "
                        "Group '%s' does not exist.\n" % (entity_name or ""), "", 1)
            return ("\n".join(_group_config_lines(group)) + "\n", "", 0)
        topic = _topic(svc, entity_name)
        if not topic:
            return ("Error while executing config command : "
                    "Topic '%s' does not exist.\n" % (entity_name or ""), "", 1)
        return ("\n".join(_topic_config_lines(topic)) + "\n", "", 0)

    def _configs_alter(self, argv: List[str], svc: Dict[str, Any], entity_type: str,
                       entity_name: Optional[str],
                       world: Dict[str, Any]) -> Tuple[str, str, int]:
        """改配置。

        group 的动态配置（session.timeout.ms / max.poll.interval.ms）改完
        立刻对消费者组生效；topic 的 min.insync.replicas 同理。
        """
        add = _flag(argv, "--add-config", "") or ""
        pairs = []
        for item in add.split(","):
            if "=" not in item:
                continue
            key, value = item.split("=", 1)
            pairs.append((key.strip(), value.strip()))
        if not pairs:
            return ("Error while executing config command : "
                    "No configs to add.\n", "", 1)
        if entity_type == "groups":
            group = _group(svc, entity_name)
            if not group:
                return ("Error while executing config command : "
                        "Group '%s' does not exist.\n" % (entity_name or ""), "", 1)
            for key, value in pairs:
                if key == "session.timeout.ms":
                    group["session_timeout_ms"] = int(value)
                elif key == "max.poll.interval.ms":
                    group["max_poll_interval_ms"] = int(value)
                elif key == "max.poll.records":
                    group["max_poll_records"] = int(value)
                else:
                    group.setdefault("dynamic_config", {})[key] = value
            # 会话超时一旦盖过单条消息的处理耗时，消费者就不会再被踢出组
            processing = int(group.get("processing_ms") or 0)
            if processing and int(group.get("session_timeout_ms") or 0) > processing:
                group["storm"] = False
                group["state"] = "Stable"
                group["rebalance_count"] = 0
                _apply_progress(group)
            _save(world)
            return ("Dynamic config for group %s is: %s\n"
                    % (group.get("group"), add), "", 0)
        topic = _topic(svc, entity_name)
        if not topic:
            return ("Error while executing config command : "
                    "Topic '%s' does not exist.\n" % (entity_name or ""), "", 1)
        config = topic.setdefault("config", {})
        for key, value in pairs:
            config[key] = value
        _save(world)
        return ("Dynamic config for topic %s is: %s\n" % (topic.get("name"), add), "", 0)

    # -- 文件与日志 ---------------------------------------------------
    def _file_command(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """cat / tail / grep / wc 读 kafka 的日志与应用配置。"""
        svc = _kafka_service(world)
        files = _detail(svc).get("files") or {}
        path = _first_path(argv)
        if path is None:
            return ("", "cat: missing operand\n", 1)
        if path.startswith("/var/log/kafka/"):
            content = _render_log(svc, path)
        elif path in files:
            content = files[path]
        else:
            return ("cat: %s: No such file or directory\n" % path, "", 1)
        if argv[0] == "cat":
            return (content, "", 0)
        return _text_pipeline(argv, path, content, world)

    def _sed(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """sed -i 's/old/new/' <file>：改应用配置或告警规则。"""
        svc = _kafka_service(world)
        files = _detail(svc).setdefault("files", {})
        expr = ""
        path = ""
        for arg in argv[1:]:
            if arg == "-i" or arg.startswith("-i"):
                continue
            if arg.startswith("s") and "/" in arg:
                expr = arg
            elif not path:
                path = arg
        if not expr or not path:
            return ("", "sed: missing argument\n", 1)
        if path not in files:
            return ("sed: can't read %s: No such file or directory\n" % path, "", 1)
        m = re.match(r"^s(.)(.*?)\1(.*?)\1([gI]*)$", expr)
        if not m:
            return ("", "sed: -e expression #1, char 0: unknown option: %s\n" % expr, "", 1)
        old, new, flags = m.group(2), m.group(3), m.group(4)
        count = 0 if "g" in flags else 1
        pattern = re.compile(re.escape(old))
        files[path], hits = pattern.subn(new, files[path], count=count)
        if not hits:
            return ("", "sed: no match for %s\n" % old, 0)
        _save(world)
        return ("", "", 0)

    # -- systemd ------------------------------------------------------
    def _systemctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """管理消费实例与生产端。

        消费实例用 systemd 模板单元 <group>-consumer@N 管理，
        扩容就是 start 更多实例；改完配置要 restart 才会生效。
        """
        if len(argv) < 3:
            return ("", "systemctl: 缺少参数\n", 1)
        action = argv[1]
        if action not in ("start", "stop", "restart"):
            return ("Unsupported operation %s\n" % action, 1)
        svc = _kafka_service(world)
        units = [a for a in argv[2:] if not a.startswith("-")]
        changed = False
        for unit in units:
            m = re.match(r"^(?P<prefix>.+)-consumer@(?P<n>\d+)$", unit)
            if m:
                group = _group(svc, m.group("prefix"))
                if not group:
                    continue
                n = int(m.group("n"))
                if action in ("start", "restart"):
                    if n > int(group.get("instances") or 1):
                        group["instances"] = n
                        _assign_partitions(group)
                        _apply_progress(group)
                        changed = True
                    elif action == "restart":
                        _apply_consumer_effects(world, svc, group)
                        changed = True
                elif action == "stop":
                    if n < int(group.get("instances") or 1):
                        group["instances"] = n
                        _assign_partitions(group)
                        changed = True
                continue
            m = re.match(r"^(?P<prefix>.+)-producer$", unit)
            if m:
                if action in ("start", "restart"):
                    before = _producer(svc).get("key")
                    _restart_producer(svc)
                    if str(_producer(svc).get("key")) != str(before):
                        _spread_traffic(svc)
                    changed = True
                continue
        if changed:
            _save(world)
        return ("", "", 0)


# --------------------------------------------------------------------------
# 渲染辅助
# --------------------------------------------------------------------------

def _first_path(argv: List[str]) -> Optional[str]:
    for arg in argv[1:]:
        if arg.startswith("-"):
            continue
        if "/" in arg:
            return arg
    return None


def _producer_yml(acks: str = "1", key: str = "constant") -> str:
    """生产端的应用配置文件。"""
    return ("spring:\n"
            "  kafka:\n"
            "    producer:\n"
            "      bootstrap-servers: kafka-1:9092\n"
            "      acks: %s\n"
            "      retries: 0\n"
            "      batch-size: 65536\n"
            "      linger-ms: 5\n"
            "  app:\n"
            "    message-key: %s\n" % (acks, key))


def _consumer_yml(write_mode: str = "insert", commit_mode: str = "after",
                  pool_size: int = 200, max_poll_records: int = 5000) -> str:
    """消费端的应用配置文件。"""
    return ("spring:\n"
            "  kafka:\n"
            "    consumer:\n"
            "      group-id: order-processor\n"
            "      enable-auto-commit: false\n"
            "      max-poll-records: %d\n"
            "  datasource:\n"
            "    hikari:\n"
            "      maximum-pool-size: %d\n"
            "  app:\n"
            "    write-mode: %s\n"
            "    commit-mode: %s\n"
            % (max_poll_records, pool_size, write_mode, commit_mode))


def _lag_alert_yml(group_name: str) -> str:
    """消费组滞后的 Prometheus 告警规则。

    调高这个阈值是这一关最常见的错误处置：告警不响了，
    但消费者照样被踢出组。模拟器把规则文件也纳入 Kafka 领域，
    因为它监控的就是消费组滞后。
    """
    return ("groups:\n"
            "  - name: kafka-consumer-lag\n"
            "    rules:\n"
            "      - alert: KafkaConsumerLagHigh\n"
            "        expr: sum by (group) (kafka_consumergroup_lag{group=\"%s\"}) > 50000\n"
            "        for: 10m\n"
            "        labels:\n"
            "          severity: warning\n"
            "        annotations:\n"
            "          summary: \"Kafka 消费组 %s 积压超过 50000 条\"\n"
            % (group_name, group_name))


def _duplicate_table(rows: Any) -> str:
    """下游库里按订单号分组出来的重复行。"""
    if not rows:
        return "Empty set (0.00 sec)"
    header = ("order_no", "kafka_offset", "cnt")
    widths = (18, 12, 3)

    def row_text(cells: Any) -> str:
        return "| " + " | ".join(str(c).ljust(w)
                                 for c, w in zip(cells, widths)) + " |"

    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines = [sep, row_text(header), sep]
    for row in rows:
        lines.append(row_text(row))
    lines.append(sep)
    lines.append("%d rows in set (0.00 sec)" % len(rows))
    return "\n".join(lines)


def _insert_processlist(count: int) -> List[Dict[str, Any]]:
    """数据库进程列表：全是消费端灌进来的 INSERT。"""
    rows: List[Dict[str, Any]] = []
    for i in range(min(count, 40)):
        rows.append({
            "id": 300 + i,
            "command": "Query",
            "time": 0,
            "state": "Sending data",
            "info": "INSERT INTO orders (order_no, amount, created_at) "
                    "VALUES ('B20261110000921', 199.00, now())",
        })
    return rows


def _text_pipeline(argv: List[str], path: str, content: str,
                   world: Dict[str, Any]) -> Tuple[str, str, int]:
    """把 linux 模拟器的文本处理命令接到一段已经渲染好的文本上。"""
    from .linux import LinuxSystem
    args = [argv[0]]
    for arg in argv[1:]:
        if arg == path:
            continue
        args.append(arg)
    return LinuxSystem()._run_one(args, world, content)


def _partition_end(svc: Dict[str, Any], index: int) -> int:
    """某个分区的 log end offset。"""
    group = _group(svc)
    for part in _partitions(group):
        if int(part.get("partition", -1)) == index:
            return int(part.get("end") or 0)
    return 0


def _topic_config_lines(topic: Dict[str, Any]) -> List[str]:
    config = topic.get("config") or {}
    lines = ["Dynamic configs for topic %s are:" % topic.get("name")]
    for key in sorted(config):
        value = config[key]
        lines.append("  %s=%s sensitive=false synonyms={DYNAMIC_TOPIC_CONFIG:%s=%s, "
                     "DEFAULT_CONFIG:%s=%s}" % (key, value, key, value, key, value))
    return lines


def _group_config_lines(group: Dict[str, Any]) -> List[str]:
    config = {
        "session.timeout.ms": group.get("session_timeout_ms", 10000),
        "max.poll.interval.ms": group.get("max_poll_interval_ms", 300000),
        "max.poll.records": group.get("max_poll_records", 500),
    }
    lines = ["Dynamic configs for group %s are:" % group.get("group")]
    for key in sorted(config):
        value = config[key]
        lines.append("  %s=%s sensitive=false synonyms={GROUP_CONFIG:%s=%s, "
                     "DEFAULT_CONFIG:%s=%s}" % (key, value, key, value, key, value))
    for key, value in sorted((group.get("dynamic_config") or {}).items()):
        lines.append("  %s=%s sensitive=false synonyms={GROUP_CONFIG:%s=%s}"
                     % (key, value, key, value))
    return lines


def _dump_segments(svc: Dict[str, Any], argv: List[str]) -> str:
    """DumpLogSegments：把日志段里真实存在的 offset 打印出来。

    副本没同步过去的消息在段文件里根本不存在，
    所以这里打印出来的 offset 是断的——这就是丢消息的现场证据。
    """
    path = _flag(argv, "--files", "") or ""
    segments = _detail(svc).get("segments") or {}
    entries = segments.get(path) or []
    lines = [path] if path else []
    for offset, position, note in entries:
        lines.append("offset: %s position: %s islog: true%s"
                     % (offset, position, ("  " + note) if note else ""))
    if not entries:
        lines.append("offset: 0 position: 0 islog: true")
    return "\n".join(lines)


def _render_log(svc: Dict[str, Any], path: str) -> str:
    """按路径渲染日志。日志内容全部由世界状态推导。"""
    if path.endswith("kafka-server.log"):
        return "\n".join(_broker_log(svc))
    if "/consumer-" in path:
        return "\n".join(_consumer_log(svc))
    if "/producer-" in path:
        return "\n".join(_producer_log(svc))
    return ""


def _broker_log(svc: Dict[str, Any]) -> List[str]:
    detail = _detail(svc)
    lines: List[str] = []
    for broker in detail.get("brokers") or []:
        if str(broker.get("state")) != "alive":
            lines.append("Dec 10 03:12:02 kafka-node-01 kafka-server[1234]: "
                         "ERROR [Broker id=%s] Fatal error, shutting down: "
                         "java.io.IOException: Failed to write to log directory "
                         "/var/lib/kafka/data" % broker.get("id"))
            lines.append("Dec 10 03:12:03 kafka-node-01 kafka-server[1234]: "
                         "WARN [Controller] Broker %s is no longer available, "
                         "triggering leader election" % broker.get("id"))
    for group in _groups(svc):
        name = group.get("group")
        storms = int(group.get("rebalance_count") or 0)
        for i in range(min(storms, 4)):
            lines.append("Dec 10 03:1%d:%02d kafka-node-01 kafka-server[1234]: "
                         "INFO [GroupCoordinator] Preparing rebalance for group %s"
                         % (1 + i, 12 + i * 7, name))
            lines.append("Dec 10 03:1%d:%02d kafka-node-01 kafka-server[1234]: "
                         "INFO [GroupCoordinator] Completed rebalance for group %s "
                         "with generation %d" % (1 + i, 14 + i * 7, name, 40 + i))
        if group.get("storm"):
            lines.append("Dec 10 03:12:26 kafka-node-01 kafka-server[1234]: "
                         "WARN [GroupCoordinator] Member %s-1-%s was removed from "
                         "the group because its heartbeat expired"
                         % (name, _SUFFIXES[0]))
        for part in _served(group)[:2]:
            current = int(part.get("current") or 0)
            topic = str(group.get("topic") or "")
            if group.get("storm"):
                # 消费者被踢出组之后，提交的 offset 反复回退
                trail = [current + 640, current]
            else:
                trail = [max(current - 120, 0), current]
            for offset in trail:
                lines.append("Dec 10 03:12:45 kafka-node-01 kafka-server[1234]: "
                             "INFO [Consumer client id=%s] Commit offsets "
                             "{%s-%s=%s} to broker 1"
                             % (part.get("client"), topic, part.get("partition"),
                                offset))
        for op in group.get("offset_ops") or []:
            lines.append("Dec 10 %s kafka-node-01 kafka-server[1234]: "
                         "WARN [GroupCoordinator] Offsets for group %s were reset "
                         "to %s by operator"
                         % (op.get("at", "03:20:11"), name,
                            op.get("op", "reset-earliest").replace("reset-", "")))
    return lines


def _consumer_log(svc: Dict[str, Any]) -> List[str]:
    group = _group(svc)
    name = str(group.get("group") or "consumer")
    lines: List[str] = []
    for member in _members(group):
        parts = ", ".join("%s-%s" % (group.get("topic"), p)
                          for p in member["partitions"])
        lines.append("Dec 10 03:10:01 app-node-03 %s-consumer[5501]: INFO  "
                     "[ConsumerCoordinator] Assigned partitions [%s] to member %s"
                     % (name, parts, member["consumer"]))
    processing = int(group.get("processing_ms") or 0)
    if processing >= 1000:
        lines.append("Dec 10 03:12:24 app-node-03 %s-consumer[5501]: WARN  "
                     "[Consumer] single message took %d ms to process "
                     "(downstream rpc)" % (name, processing))
    for part in _served(group):
        lines.append("Dec 10 03:12:41 app-node-03 %s-consumer[5501]: INFO  "
                     "[Consumer] Commit succeeded {%s-%s=%s}"
                     % (name, group.get("topic"), part.get("partition"),
                        part.get("current")))
    if group.get("storm"):
        lines.append("Dec 10 03:12:24 app-node-03 %s-consumer[5501]: WARN  "
                     "[AbstractCoordinator] Heartbeat failed: "
                     "CoordinatorNotAvailableException: Group coordinator not "
                     "available" % name)
        lines.append("Dec 10 03:12:26 app-node-03 %s-consumer[5501]: INFO  "
                     "[AbstractCoordinator] Member %s sending LeaveGroup request "
                     "to the coordinator"
                     % (name, "%s-1-%s" % (name, _SUFFIXES[0])))
        lines.append("Dec 10 03:12:26 app-node-03 %s-consumer[5501]: INFO  "
                     "[ConsumerCoordinator] Revoking previously assigned partitions "
                     "{%s-0}" % (name, group.get("topic")))
    if group.get("crashed"):
        lines.append("Dec 10 03:12:41 app-node-03 %s-consumer[5501]: ERROR "
                     "[Consumer] Interrupted while writing batch: "
                     "java.lang.OutOfMemoryError: Java heap space" % name)
        lines.append("Dec 10 03:12:42 app-node-03 %s-consumer[5502]: INFO  "
                     "[Consumer] Starting consumer, group=%s, resuming from "
                     "committed offset %s"
                     % (name, name, group.get("crash_offset", 0)))
    if group.get("write_rate"):
        lines.append("Dec 10 03:12:45 app-node-03 %s-consumer[5501]: WARN  "
                     "[DbWriter] write rate %s rows/s, db pool size %s, "
                     "batch size %s"
                     % (name, group.get("write_rate"), group.get("db_pool_size"),
                        group.get("max_poll_records")))
        lines.append("Dec 10 03:12:45 app-node-03 %s-consumer[5501]: WARN  "
                     "[DbWriter] connection pool exhausted, waited 4200ms for a "
                     "free connection" % name)
    return lines


def _producer_log(svc: Dict[str, Any]) -> List[str]:
    producer = _producer(svc)
    lines: List[str] = []
    lines.append("Dec 10 03:10:01 kafka-node-01 %s[7710]: INFO  [ProducerConfig] "
                 "ProducerConfig values: bootstrap.servers=kafka-1:9092, "
                 "acks=%s, retries=%s, batch.size=65536, linger.ms=5"
                 % (producer.get("client_id", "order-producer"),
                    producer.get("acks", "1"), producer.get("retries", "0")))
    topic = str(producer.get("topic") or "order-events")
    key = str(producer.get("key") or "CONSTANT")
    distribution = producer.get("distribution") or {}
    first = "0"
    if distribution:
        first = sorted(distribution, key=lambda x: int(x))[0]
    lines.append("Dec 10 03:12:40 kafka-node-01 %s[7710]: INFO  [Producer] "
                 "Sending to %s-%s key=%s partition=%s"
                 % (producer.get("client_id", "order-producer"), topic, first,
                    key, first))
    if distribution:
        total = sum(int(v) for v in distribution.values())
        if len(distribution) == 1:
            only = list(distribution.keys())[0]
            text = "%s-%s=%s" % (topic, only, distribution[only])
        else:
            text = ", ".join("%s-%s=%s" % (topic, k, distribution[k])
                             for k in sorted(distribution, key=lambda x: int(x)))
        lines.append("Dec 10 03:12:40 kafka-node-01 %s[7710]: INFO  [Producer] "
                     "Produced %s msgs in the last 60s, partition distribution: %s"
                     % (producer.get("client_id", "order-producer"), total, text))
    if producer.get("acked_offset"):
        lines.append("Dec 10 03:12:01 kafka-node-01 %s[7710]: INFO  [Producer] "
                     "Batch sent to %s-0, last offset %s, acked by broker 1"
                     % (producer.get("client_id", "order-producer"), topic,
                        producer.get("acked_offset")))
    return lines


# --------------------------------------------------------------------------
# 故障类型：消费滞后
# --------------------------------------------------------------------------

@faults.register_injector("kafka_consumer_lag")
def _inject_lag(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"消费滞后"落到 broker 上。

    现象要能互相印证：
      - LAG 一列很大
      - 但 CURRENT-OFFSET 还在缓慢增长（消费者活着，只是慢）
      - 一个实例扛着全部分区（成员表里 #PARTITIONS 很大）
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 6)
    instances = int(params.get("instances") or 1)
    end = int(params.get("log_end_offset") or 1400000)
    current = int(params.get("current_offset") or (end - int(params.get("lag") or 380000)))
    detail["topics"] = [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": int(params.get("replicas") or 3),
        "partition_detail": [
            {"partition": i, "leader": "1", "replicas": "1,2,3", "isr": "1,2,3"}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }]
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "Stable",
        "rebalance_count": int(params.get("rebalance_count") or 2),
        "session_timeout_ms": int(params.get("session_timeout_ms") or 30000),
        "max_poll_interval_ms": int(params.get("max_poll_interval_ms") or 300000),
        "max_poll_records": int(params.get("max_poll_records") or 500),
        "processing_ms": int(params.get("processing_ms") or 120),
        "drain_lag": int(params.get("drain_lag") or 240),
        "offset_ops": [],
        "partitions": [
            {
                "partition": i,
                "current": current,
                "end": end,
                "lag": end - current,
                "consumer": "-",
                "host": "-",
                "client": "-",
            }
            for i in range(partitions)
        ],
    }]
    _assign_partitions(detail["consumer_groups"][0])
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_consumer_lag")
def _resolved_lag(world: Dict[str, Any]) -> Tuple[bool, str]:
    """消费滞后解决了吗？

    判据：所有分区的滞后都降到阈值以内。
    不是"消息被消费完了"——那要等生产端停下来才算，
    排障时需要的是一个"追得上"的判据。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    group = _group(svc)
    if not group:
        return False, "找不到消费组"
    worst = _worst_lag(group)
    threshold = int((world.get("fault") or {}).get("params", {}).get(
        "lag_threshold") or 1000)
    if worst <= threshold:
        return True, "消费滞后已降到 %d（阈值 %d）" % (worst, threshold)
    return False, "消费滞后仍是 %d，超过阈值 %d" % (worst, threshold)


# --------------------------------------------------------------------------
# 故障类型：消费组重平衡风暴
# --------------------------------------------------------------------------

@faults.register_injector("kafka_rebalance_storm")
def _inject_rebalance_storm(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"重平衡风暴"落到消费者组上。

    现象要能互相印证：
      - 会话超时与拉取间隔上限都小于处理单条消息的耗时
      - 成员表里的实例数看着正常，但提交记录在反复回退
      - 分区状态卡在 PreparingRebalance，不是 Stable
    """
    params = fault.get("params") or {}
    svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 3)
    instances = int(params.get("instances") or partitions)
    end = int(params.get("log_end_offset") or 1400000)
    current = int(params.get("current_offset") or 1020000)
    detail.setdefault("topics", [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": int(params.get("replicas") or 3),
        "partition_detail": [
            {"partition": i, "leader": "1", "replicas": "1,2,3", "isr": "1,2,3"}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }])
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "PreparingRebalance",
        "storm": True,
        "rebalance_count": int(params.get("rebalance_count") or 47),
        "session_timeout_ms": int(params.get("session_timeout_ms") or 10000),
        "max_poll_interval_ms": int(params.get("max_poll_interval_ms") or 12000),
        "max_poll_records": int(params.get("max_poll_records") or 500),
        "processing_ms": int(params.get("processing_ms") or 15000),
        "drain_lag": int(params.get("drain_lag") or 240),
        "offset_ops": [],
        "partitions": [
            {
                "partition": i,
                "current": current,
                "end": end,
                "lag": end - current,
                "consumer": "-",
                "host": "-",
                "client": "-",
            }
            for i in range(partitions)
        ],
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["files"] = {
        "/etc/prometheus/rules/kafka_consumer_lag.yml": _lag_alert_yml(group_name),
    }
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_rebalance_storm")
def _resolved_rebalance_storm(world: Dict[str, Any]) -> Tuple[bool, str]:
    """重平衡风暴解除了吗？

    判据：会话超时盖过了单条消息的处理耗时——这是被踢出组的成因；
    顺带看滞后是否真的开始下降。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    group = _group(svc)
    if not group:
        return False, "找不到消费组"
    processing = int(group.get("processing_ms") or 0)
    session = int(group.get("session_timeout_ms") or 0)
    if session <= processing:
        return False, ("会话超时 %dms 仍然小于单条消息处理耗时 %dms，"
                       "消费者还会被踢出组" % (session, processing))
    if group.get("storm"):
        return False, "消费组仍在反复重平衡"
    worst = _worst_lag(group)
    threshold = int((world.get("fault") or {}).get("params", {}).get(
        "lag_threshold") or 1000)
    if worst > threshold:
        return False, "重平衡停了，但消费滞后仍是 %d" % worst
    return True, "消费者不再被踢出组，消费滞后降到 %d" % worst


# --------------------------------------------------------------------------
# 故障类型：分区倾斜
# --------------------------------------------------------------------------

@faults.register_injector("kafka_partition_skew")
def _inject_partition_skew(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"分区倾斜"落到 topic 与生产端上。

    现象要能互相印证：
      - 一个分区的 LAG 巨大，其它分区是 0
      - 各分区的 log end offset 差距悬殊
      - 生产端的分区键写死成一个常量，全部流量落在一个分区
    """
    params = fault.get("params") or {}
    svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 6)
    instances = int(params.get("instances") or 3)
    skew = int(params.get("skew_partition") or 0)
    skew_end = int(params.get("skew_log_end_offset") or 4200000)
    skew_current = int(params.get("skew_current_offset") or 1000000)
    idle_end = int(params.get("idle_log_end_offset") or 40000)
    parts = []
    for i in range(partitions):
        if i == skew:
            parts.append({"partition": i, "current": skew_current, "end": skew_end,
                          "lag": skew_end - skew_current})
        else:
            parts.append({"partition": i, "current": idle_end, "end": idle_end,
                          "lag": 0})
    detail["topics"] = [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": int(params.get("replicas") or 3),
        "partition_detail": [
            {"partition": i, "leader": "1", "replicas": "1,2,3", "isr": "1,2,3"}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }]
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "Stable",
        "rebalance_count": 2,
        "session_timeout_ms": 30000,
        "max_poll_interval_ms": 300000,
        "max_poll_records": 500,
        "processing_ms": 120,
        "drain_lag": int(params.get("drain_lag") or 240),
        "offset_ops": [],
        "partitions": parts,
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["producer"] = {
        "client_id": str(params.get("client_id") or "order-producer"),
        "topic": topic_name,
        "key": str(params.get("key") or "CONSTANT"),
        "acks": str(params.get("acks") or "1"),
        "retries": "0",
        "distribution": {str(skew): int(params.get("produce_rate") or 12600)},
        "spread_per_partition": int(params.get("spread_per_partition") or 63000),
    }
    detail["files"] = {
        "/opt/app/order-producer/application.yml": _producer_yml(
            acks=str(params.get("acks") or "1"),
            key=str(params.get("key") or "constant")),
    }
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_partition_skew")
def _resolved_partition_skew(world: Dict[str, Any]) -> Tuple[bool, str]:
    """分区倾斜解决了吗？

    判据：生产端不再用常量分区键——这是倾斜的成因；
    各分区的 log end offset 差距收敛到同一量级。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    producer = _producer(svc)
    key = str(producer.get("key") or "")
    if not key or key.upper() == "CONSTANT":
        return False, "生产端仍然用常量分区键，新消息还会全落在一个分区"
    group = _group(svc)
    ends = [int(p.get("end") or 0) for p in _partitions(group)]
    if not ends:
        return False, "找不到分区"
    spread = max(ends) - min(ends)
    limit = int((world.get("fault") or {}).get("params", {}).get(
        "spread_limit") or 100000)
    if spread > limit:
        return False, "各分区 log end offset 仍相差 %d，倾斜没有消除" % spread
    return True, "生产端分区键改为 %s，各分区写入已经均匀" % key


# --------------------------------------------------------------------------
# 故障类型：重复消费
# --------------------------------------------------------------------------

@faults.register_injector("kafka_duplicate_consume")
def _inject_duplicate_consume(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"重复消费"落到消费者组与下游库上。

    现象要能互相印证：
      - 消费者处理到一半崩了，重启后从已提交的 offset 重新消费
      - 下游库里同一张订单出现多行，且行上的 offset 大于已提交 offset
      - 已提交 offset 停在崩溃前的位置，一直没往前走
    """
    params = fault.get("params") or {}
    svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 3)
    instances = int(params.get("instances") or partitions)
    end = int(params.get("log_end_offset") or 1400000)
    committed = int(params.get("committed_offset") or 1020000)
    parts = [
        {
            "partition": i,
            "current": committed,
            "end": end,
            "lag": end - committed,
            "consumer": "-",
            "host": "-",
            "client": "-",
        }
        for i in range(partitions)
    ]
    detail.setdefault("topics", [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": int(params.get("replicas") or 3),
        "partition_detail": [
            {"partition": i, "leader": "1", "replicas": "1,2,3", "isr": "1,2,3"}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }])
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "Stable",
        "rebalance_count": 3,
        "session_timeout_ms": 30000,
        "max_poll_interval_ms": 300000,
        "max_poll_records": int(params.get("max_poll_records") or 500),
        "processing_ms": 120,
        "drain_lag": int(params.get("drain_lag") or 240),
        "crashed": True,
        "crash_offset": committed,
        "offset_ops": [],
        "partitions": parts,
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["files"] = {
        "/opt/app/order-consumer/application.yml": _consumer_yml(
            write_mode=str(params.get("write_mode") or "insert"),
            commit_mode=str(params.get("commit_mode") or "after")),
    }
    # 下游库里的重复数据
    mysql = _mysql_service(world)
    if mysql:
        mysql.setdefault("detail", {})["select_result"] = _duplicate_table(
            params.get("duplicates") or [])
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_duplicate_consume")
def _resolved_duplicate_consume(world: Dict[str, Any]) -> Tuple[bool, str]:
    """重复消费解决了吗？

    判据：下游库里的重复行没有了——这是重复消费的结果；
    顺带确认写库已经改成幂等，不然下一次崩溃还会重来一遍。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    mysql = _mysql_service(world)
    if not mysql:
        return False, "找不到下游数据库"
    result = str((mysql.get("detail") or {}).get("select_result") or "")
    if "Empty set" not in result:
        return False, "下游库里仍有重复订单行，重复消费还在继续"
    files = _detail(svc).get("files") or {}
    content = ""
    for path, text in files.items():
        if path.startswith("/opt/app/") and "consumer" in path:
            content = text
    if not re.search(r"^\s*write-mode:\s*upsert\s*$", content, re.M):
        return False, "写库仍不是幂等的，下一次崩溃还会产生重复订单"
    return True, "下游库已无重复订单，写库已改成幂等"


# --------------------------------------------------------------------------
# 故障类型：消息积压反压数据库
# --------------------------------------------------------------------------

@faults.register_injector("kafka_backpressure_db")
def _inject_backpressure_db(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"积压反压数据库"落到消费者与数据库两侧。

    现象要能互相印证：
      - 消费端的写库速率远高于数据库能吃的速率
      - 数据库连接数贴着上限，活跃连接堆到九十几个
      - 进程列表里全是消费端灌进来的 INSERT
    """
    params = fault.get("params") or {}
    svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 3)
    instances = int(params.get("instances") or partitions)
    end = int(params.get("log_end_offset") or 4000000)
    current = int(params.get("current_offset") or 1600000)
    pool = int(params.get("db_pool_size") or 200)
    detail.setdefault("topics", [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": int(params.get("replicas") or 3),
        "partition_detail": [
            {"partition": i, "leader": "1", "replicas": "1,2,3", "isr": "1,2,3"}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }])
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "Stable",
        "rebalance_count": 2,
        "session_timeout_ms": 30000,
        "max_poll_interval_ms": 300000,
        "max_poll_records": int(params.get("max_poll_records") or 5000),
        "processing_ms": 120,
        "drain_lag": int(params.get("drain_lag") or 240),
        "write_rate": int(params.get("write_rate") or 4200),
        "db_pool_size": pool,
        "db_other_connections": int(params.get("db_other_connections") or 6),
        "catch_up_blocked": True,
        "offset_ops": [],
        "partitions": [
            {
                "partition": i,
                "current": current,
                "end": end,
                "lag": end - current,
                "consumer": "-",
                "host": "-",
                "client": "-",
            }
            for i in range(partitions)
        ],
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["files"] = {
        "/opt/app/order-consumer/application.yml": _consumer_yml(
            pool_size=pool,
            max_poll_records=int(params.get("max_poll_records") or 5000)),
    }
    # 数据库一侧：连接数被打满
    mysql = _mysql_service(world)
    if mysql:
        mm = mysql.setdefault("metrics", {})
        mm["threads_connected"] = str(params.get("db_threads_connected") or 148)
        mm["threads_running"] = str(params.get("db_threads_running") or 96)
        mm["max_connections"] = str(params.get("db_max_connections") or 150)
        mm["max_used_connections"] = str(params.get("db_threads_connected") or 148)
        mm["slow_queries"] = str(params.get("db_slow_queries") or 4821)
        mm["innodb_row_lock_waits"] = str(params.get("db_lock_waits") or 12043)
        mm["innodb_row_lock_time"] = str(params.get("db_lock_time") or 884120)
        mm["active_transactions"] = str(params.get("db_active_tx") or 64)
        mysql.setdefault("detail", {})["processlist"] = _insert_processlist(
            int(params.get("db_threads_running") or 96))
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_backpressure_db")
def _resolved_backpressure_db(world: Dict[str, Any]) -> Tuple[bool, str]:
    """反压解除了吗？

    判据：消费端的写并发被压回数据库吃得下的水位——
    池子太大时连接数会先打满，库一慢消费更慢，积压更大。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    group = _group(svc)
    pool = int(group.get("db_pool_size") or 0)
    instances = int(group.get("instances") or 1)
    limit = int((world.get("fault") or {}).get("params", {}).get(
        "max_pool_size") or 50)
    if pool * instances > limit:
        return False, ("消费端连接池 %d x %d 个实例仍然超过数据库能承受的 %d"
                       % (pool, instances, limit))
    mysql = _mysql_service(world)
    if not mysql:
        return False, "找不到下游数据库"
    connected = int((mysql.get("metrics") or {}).get("threads_connected") or 0)
    max_conn = int((mysql.get("metrics") or {}).get("max_connections") or 150)
    if connected >= max_conn:
        return False, "数据库连接数仍是 %d/%d，没有降下来" % (connected, max_conn)
    return True, "消费端写并发已降到库能承受的水位，数据库连接数回落到 %d" % connected


# --------------------------------------------------------------------------
# 故障类型：消息丢失
# --------------------------------------------------------------------------

@faults.register_injector("kafka_message_loss")
def _inject_message_loss(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"消息丢失"落到 topic、broker 与生产端上。

    现象要能互相印证：
      - 生产端已经拿到 ack 的 offset，比 broker 上的 log end offset 还大
      - 副本里少了一个 broker，ISR 短了
      - acks=1 且 min.insync.replicas=1，没有任何约束拦得住这次丢失
    """
    params = fault.get("params") or {}
    svc = _kafka_service(world)
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    group_name = str(params.get("group") or "order-processor")
    topic_name = str(params.get("topic") or "order-events")
    partitions = int(params.get("partitions") or 3)
    instances = int(params.get("instances") or 2)
    end = int(params.get("log_end_offset") or 1020000)
    other_end = int(params.get("other_log_end_offset") or end)
    acked = int(params.get("acked_offset") or 1021240)
    down = str(params.get("down_broker") or "1")
    replicas = int(params.get("replicas") or 3)
    broker_ids = [str(b) for b in (params.get("brokers") or ["1", "2", "3", "4"])]
    replica_ids = broker_ids[:replicas]
    isr_ids = [b for b in replica_ids if b != down] or replica_ids
    detail["brokers"] = [
        {"id": b, "state": "alive" if b != down else "down"} for b in broker_ids]
    detail["topics"] = [{
        "name": topic_name,
        "partitions": partitions,
        "replicas": replicas,
        "partition_detail": [
            {"partition": i,
             "leader": isr_ids[i % len(isr_ids)],
             "replicas": ",".join(replica_ids),
             "isr": ",".join(isr_ids)}
            for i in range(partitions)
        ],
        "config": {
            "cleanup.policy": "delete",
            "min.insync.replicas": str(params.get("min_insync_replicas") or 1),
            "retention.ms": "604800000",
        },
    }]
    detail["consumer_groups"] = [{
        "group": group_name,
        "topic": topic_name,
        "instances": instances,
        "state": "Stable",
        "rebalance_count": 2,
        "session_timeout_ms": 30000,
        "max_poll_interval_ms": 300000,
        "max_poll_records": 500,
        "processing_ms": 120,
        "drain_lag": int(params.get("drain_lag") or 240),
        "offset_ops": [],
        "partitions": [
            {
                "partition": i,
                "current": (end if i else int(params.get("committed_offset") or end)),
                "end": (other_end if i else end),
                "lag": 0,
                "consumer": "-",
                "host": "-",
                "client": "-",
            }
            for i in range(partitions)
        ],
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["producer"] = {
        "client_id": str(params.get("client_id") or "order-producer"),
        "topic": topic_name,
        "key": "order_id",
        "acks": str(params.get("acks") or "1"),
        "retries": "0",
        "acked_offset": acked,
        "distribution": {},
    }
    detail["files"] = {
        "/opt/app/order-producer/application.yml": _producer_yml(
            acks=str(params.get("acks") or "1"), key="order_id"),
    }
    detail["segments"] = {
        "/var/lib/kafka/data/%s-0/00000000000000000000.log" % topic_name: [
            (end - 2, 0, ""),
            (end - 1, 12, ""),
            (end, 24, ""),
        ],
    }
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_message_loss")
def _resolved_message_loss(world: Dict[str, Any]) -> Tuple[bool, str]:
    """消息丢失的成因消除了吗？

    判据：acks 改成 all，min.insync.replicas 提到副本数的一半以上——
    这两项配上，broker 挂掉时才会拒写而不是假装写成功。
    已经丢掉的消息找不回来，这一关防的是下一次。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    producer = _producer(svc)
    acks = str(producer.get("acks") or "")
    if acks not in ("all", "-1"):
        return False, "生产端 acks 仍然是 %s，broker 挂掉时照样会丢消息" % acks
    topic = _topic(svc)
    min_isr = int((topic.get("config") or {}).get("min.insync.replicas") or 1)
    replicas = int(topic.get("replicas") or 1)
    if min_isr < 2:
        return False, ("min.insync.replicas 仍然是 %d，副本掉一个就允许继续写"
                       % min_isr)
    return True, "acks=%s 且 min.insync.replicas=%d（副本数 %d），下一轮不会再丢" % (
        acks, min_isr, replicas)
