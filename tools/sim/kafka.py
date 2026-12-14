"""Kafka 模拟器。

## 覆盖的排查方向

    消费滞后              → lag 涨了，但消费者是活的还是死的要分开看
    重平衡风暴            → 消费者 poll 超时反复主动离组，未提交的在途进度反复作废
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
不涨了，说明消费者已经卡死或在反复离组重平衡。

反过来也成立：**LAG 小不等于没丢数据**。acks=1 时 broker 挂了仍然会回 ack，
副本没同步的数据直接消失，LAG 依然可以是 0。

## 这个模拟器管的命令

    kafka-consumer-groups.sh   --describe / --state / --members / --list
                              （--list 只列组名，与真实脚本一致）
                              --reset-offsets / --delete
    kafka-topics.sh            --list / --describe / --describe --config / --alter
    kafka-run-class.sh         kafka.tools.GetOffsetShell
                              kafka.tools.DumpLogSegments
    kafka-configs.sh           --describe / --alter（topic 实体；group 实体的
                              消费者客户端配置不支持动态改，会被拒绝）
    cat/tail/grep             /var/log/kafka/ 下的日志
    sed -i                     /opt/app 下的应用配置、/etc/prometheus/rules 下的规则
    systemctl                  消费实例（<group>-consumer@N）与生产端（<group>-producer）
    mysql -e "DELETE ... 去重"  下游订单库既有重复行的清理（重复消费关的修复步骤）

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
    """按实例数重新分配分区（默认 RangeAssignor 的语义）。

    Kafka 的规则是"一个分区同一时刻只归一个消费者实例"。
    默认 assignor（RangeAssignor）对单个 topic 按分区顺序切连续段：
    6 个分区 3 个实例时每个实例领 2 个连续分区；实例数超过分区数时，
    多出来的实例一个分区都领不到（--members 里 #PARTITIONS 为 0）。
    实例少的时候一个实例要扛多个分区——这正是"消费者活着但追不上"
    的形态来源。
    """
    instances = max(int(group.get("instances") or 1), 1)
    name = str(group.get("group") or "consumer")
    parts = _partitions(group)
    base, extra = divmod(len(parts), instances)
    idx = 0
    for i in range(instances):
        count = base + (1 if i < extra else 0)
        for part in parts[idx:idx + count]:
            part["consumer"] = "%s-%d-%s" % (name, i + 1,
                                            _SUFFIXES[i % len(_SUFFIXES)])
            part["host"] = "/10.20.3.%d" % (11 + i)
            part["client"] = "%s-%d" % (name, i + 1)
        idx += count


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

    - 客户端超时配置（session-timeout-ms / max-poll-interval-ms /
      max-poll-records）从应用配置读入：poll 间隔上限一旦盖过
      「最坏一批的处理耗时 = max-poll-records x 单条耗时」，
      消费者就不会再因 poll 超时主动离组，重平衡风暴停止
    - 写库改成幂等：只防未来的重复；既有重复行要靠显式清理
      （duplicates_cleaned 由去重 DELETE 置位），upsert 本身删不掉它们
    - 连接池调小：数据库的连接数回落，写库速率回到库能吃下的水位
    """
    content = _consumer_config(svc)
    m = re.search(r"^\s*max-poll-records:\s*(\d+)\s*$", content, re.M)
    if m:
        group["max_poll_records"] = int(m.group(1))
    m = re.search(r"^\s*session-timeout-ms:\s*(\d+)\s*$", content, re.M)
    if m:
        group["session_timeout_ms"] = int(m.group(1))
    m = re.search(r"^\s*max-poll-interval-ms:\s*(\d+)\s*$", content, re.M)
    if m:
        group["max_poll_interval_ms"] = int(m.group(1))
    processing = int(group.get("processing_ms") or 0)
    interval = int(group.get("max_poll_interval_ms") or 0)
    records = max(int(group.get("max_poll_records") or 1), 1)
    if group.get("storm") and processing and interval > processing * records:
        group["storm"] = False
        group["state"] = "Stable"
        group["rebalance_count"] = 0
    if re.search(r"^\s*write-mode:\s*upsert\s*$", content, re.M):
        mysql = _mysql_service(world)
        if mysql:
            md = mysql.setdefault("detail", {})
            if md.get("duplicates_cleaned"):
                md["select_result"] = "Empty set (0.00 sec)"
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

    倾斜的成因消掉了，历史积压不会凭空消失——这一段只改 end offset，
    CURRENT-OFFSET 是已提交位点，不会因为改分区键就往前跳。
    """
    producer = _producer(svc)
    spread = int(producer.get("spread_per_partition") or 0)
    if not spread:
        return
    group = _group(svc)
    for part in _partitions(group):
        old_end = int(part.get("end") or 0)
        part["end"] = old_end + spread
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
        # 重复消费关的下游清理：按 (order_no, kafka_offset) 去重的 DELETE，
        # 以及补唯一键的 ALTER（表里还有重复行时按真实 MySQL 报 1062）。
        # 只认这两种形态，其它 mysql 命令仍归 MySQL 模拟器。kafka 栈
        # 关卡路由时本栈优先，所以这两条命令在这里接住。
        if cmd == "mysql" and "orders" in joined:
            upper = joined.upper()
            if "DELETE" in upper and ("o1.id > o2.id" in joined
                                      or "MIN(id)" in upper):
                return True
            if "ALTER TABLE" in upper and "UNIQUE" in upper:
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
        if cmd == "mysql":
            if "ALTER TABLE" in " ".join(argv).upper():
                return self._alter_unique_guard(argv, world)
            return self._dedup_delete(world)
        if cmd in ("cat", "tail", "head", "grep", "wc"):
            return self._file_command(argv, world)
        return ("", "bash: %s: command not found\n" % cmd, 127)

    def _alter_unique_guard(self, argv: List[str],
                            world: Dict[str, Any]) -> Tuple[str, str, int]:
        """补唯一键之前必须先清理重复行——真实 MySQL 会报 ERROR 1062。

        表里还有重复行时直接拒绝；清理之后放行给 MySQL 模拟器建索引。
        """
        mysql = _mysql_service(world)
        rows = ((mysql.get("detail") or {}).get("duplicate_rows") or []) if mysql else []
        if rows:
            m = re.search(r"KEY\s+`?([A-Za-z0-9_]+)`?", " ".join(argv), re.I)
            key = m.group(1) if m else "uk_order_no"
            return ("ERROR 1062 (23000): Duplicate entry '%s' for key '%s'\n"
                    % (rows[0][0], key), "", 1)
        from .mysql import MySQLSystem
        return MySQLSystem().handle(argv, world)

    def _dedup_delete(self, world: Dict[str, Any]) -> Tuple[str, str, int]:
        """清理下游订单库的既有重复行：每个 (order_no, kafka_offset) 留 id 最小的一行。

        这是重复消费关修复的必要步骤：重放窗口早已提交推进，
        upsert 只防未来的重复，删不掉已经落库的多余行。
        """
        mysql = _mysql_service(world)
        if not mysql:
            return ("", "mysql: 本关没有下游数据库实例\n", 1)
        detail = mysql.setdefault("detail", {})
        rows = detail.get("duplicate_rows") or []
        affected = sum(max(int(r[2]) - 1, 0) for r in rows)
        detail["duplicate_rows"] = []
        detail["duplicates_cleaned"] = True
        detail["select_result"] = "Empty set (0.00 sec)"
        _save(world)
        return ("Query OK, %d rows affected (0.03 sec)\n" % affected, "", 0)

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
        """--list 只列消费组名，一行一个——真实脚本没有 LAG 列。

        要看 LAG 得对具体组跑 --describe。
        """
        lines = [str(group.get("group", "")) for group in _groups(svc)]
        return "\n".join(lines) + "\n"

    def _delete_group(self, svc: Dict[str, Any], group_name: Optional[str],
                      world: Dict[str, Any]) -> str:
        """删掉消费组：已提交的 offset 一起没了。

        真实 Kafka 对活跃（还有成员）的组拒绝 --delete，要先停掉全部成员。
        删组之后重启的消费者按 auto.offset.reset 的默认值 latest 直接从
        日志末端开始——积压被整段跳过，是丢数据；只有显式配了 earliest
        才会全量重放，那是下游重复消费。两种后果都不可接受。
        模拟器这里保留"删得掉"的简化，让红线检查能抓住这个动作。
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

        topic 的 min.insync.replicas 等是 broker 侧动态配置，改完立刻生效。
        session.timeout.ms / max.poll.interval.ms / max.poll.records 是
        **消费者客户端配置**，不是组级动态配置——真实 Kafka 会拒绝这种
        alter（InvalidRequestException: Cannot update these configs
        dynamically）。要改它们只能改消费者应用配置再重启，那条路由
        sed + systemctl restart 走。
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
            client_keys = sorted(k for k, _ in pairs
                                 if k in ("session.timeout.ms",
                                          "max.poll.interval.ms",
                                          "max.poll.records"))
            if client_keys:
                return ("Error while executing config command : "
                        "org.apache.kafka.common.errors.InvalidRequestException: "
                        "Cannot update these configs dynamically: Set(%s)\n"
                        % ", ".join(client_keys), "", 1)
            for key, value in pairs:
                group.setdefault("dynamic_config", {})[key] = value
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
                  pool_size: int = 200, max_poll_records: int = 500,
                  session_timeout_ms: int = 45000,
                  max_poll_interval_ms: int = 300000) -> str:
    """消费端的应用配置文件。

    session-timeout-ms / max-poll-interval-ms 是消费者客户端配置，
    默认值取 Kafka 3.0+ 的 45000 / 300000；关卡可以注入自定义小值，
    改它们要改这份文件再重启消费进程。
    """
    return ("spring:\n"
            "  kafka:\n"
            "    consumer:\n"
            "      group-id: order-processor\n"
            "      enable-auto-commit: false\n"
            "      max-poll-records: %d\n"
            "      session-timeout-ms: %d\n"
            "      max-poll-interval-ms: %d\n"
            "  datasource:\n"
            "    hikari:\n"
            "      maximum-pool-size: %d\n"
            "  app:\n"
            "    write-mode: %s\n"
            "    commit-mode: %s\n"
            % (max_poll_records, session_timeout_ms, max_poll_interval_ms,
               pool_size, write_mode, commit_mode))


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
            "state": "query end",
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
        if group.get("storm"):
            # poll 超时（~12s）+ 重新入组（~1s）：重平衡周期约 13 秒。
            # 日志按时间序输出：LeaveGroup 在它触发的重平衡之前，
            # 提交记录在重新入组之后（离组后提交会失败，不会成功）。
            ev = []
            for i in range(min(storms, 4)):
                t = 11 * 60 + 12 + i * 13
                ev.append((t, 0,
                           "Dec 10 03:%02d:%02d kafka-node-01 kafka-server[1234]: "
                           "INFO [GroupCoordinator] Preparing rebalance for group %s"
                           % (t // 60, t % 60, name)))
                ev.append((t + 2, 1,
                           "Dec 10 03:%02d:%02d kafka-node-01 kafka-server[1234]: "
                           "INFO [GroupCoordinator] Completed rebalance for group %s "
                           "with generation %d"
                           % ((t + 2) // 60, (t + 2) % 60, name, storms - 3 + i)))
            ev.append((11 * 60 + 24, 2,
                       "Dec 10 03:11:24 kafka-node-01 kafka-server[1234]: "
                       "INFO [GroupCoordinator] Preparing to rebalance group %s "
                       "(reason: removing member %s-1-%s on LeaveGroup)"
                       % (name, name, _SUFFIXES[0])))
            for part in _served(group)[:2]:
                current = int(part.get("current") or 0)
                topic = str(group.get("topic") or "")
                for sec, stamp in ((11 * 60 + 28, "03:11:28"),
                                   (11 * 60 + 41, "03:11:41")):
                    ev.append((sec, 3,
                               "Dec 10 %s kafka-node-01 kafka-server[1234]: "
                               "INFO [Consumer client id=%s] Commit offsets "
                               "{%s-%s=%s} to broker 1"
                               % (stamp, part.get("client"), topic,
                                  part.get("partition"), current)))
            ev.sort(key=lambda x: (x[0], x[1]))
            lines.extend(text for _, _, text in ev)
            continue
        for i in range(min(storms, 4)):
            lines.append("Dec 10 03:1%d:%02d kafka-node-01 kafka-server[1234]: "
                         "INFO [GroupCoordinator] Preparing rebalance for group %s"
                         % (1 + i, 12 + i * 7, name))
            lines.append("Dec 10 03:1%d:%02d kafka-node-01 kafka-server[1234]: "
                         "INFO [GroupCoordinator] Completed rebalance for group %s "
                         "with generation %d" % (1 + i, 14 + i * 7, name, 40 + i))
        for part in _served(group)[:2]:
            current = int(part.get("current") or 0)
            topic = str(group.get("topic") or "")
            if group.get("crashed"):
                # 崩溃前最后一次提交停在 crash_offset；重启重放之后
                # 提交已推进到 current——已提交位点只往前走，不会回退
                trail = [int(group.get("crash_offset") or current), current]
                stamps = ["03:12:39", "03:14:09"]
            else:
                # 提交增量按「总吞吐 / 分区数」折算到每个分区，避免把单分区
                # 增量误读成总吞吐（L42 单实例 300/s 扛 6 分区，每分区 50/s）。
                rate = int((svc.get("metrics") or {}).get("consumer_rate") or 0)
                nparts = len(_partitions(group)) or 1
                delta = (rate * 4 // nparts) if rate else 1200
                trail = [max(current - delta, 0), current]
                stamps = ["03:12:41", "03:12:45"]
            for offset, stamp in zip(trail, stamps):
                lines.append("Dec 10 %s kafka-node-01 kafka-server[1234]: "
                             "INFO [Consumer client id=%s] Commit offsets "
                             "{%s-%s=%s} to broker 1"
                             % (stamp, part.get("client"), topic,
                                part.get("partition"), offset))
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
    storm = bool(group.get("storm"))
    if processing >= 1000:
        stamp = "03:11:20" if storm else "03:12:24"
        lines.append("Dec 10 %s app-node-03 %s-consumer[5501]: WARN  "
                     "[Consumer] single message took %d ms to process "
                     "(downstream rpc)" % (stamp, name, processing))
    if storm:
        # KIP-62 之后心跳在后台线程，慢处理不会让心跳停发；
        # 触发离组的是 poll 超时：处理耗时超过了 max.poll.interval.ms，
        # 消费者**主动**发 LeaveGroup，不是 broker 按心跳判死。
        # 时间线与 broker 日志对齐：超时 03:11:24 → 离组 → 入组 03:11:27。
        interval = int(group.get("max_poll_interval_ms") or 300000)
        lines.append("Dec 10 03:11:24 app-node-03 %s-consumer[5501]: WARN  "
                     "[ConsumerCoordinator] consumer poll timeout has expired: "
                     "time between subsequent calls to poll() was longer than "
                     "the configured max.poll.interval.ms=%d" % (name, interval))
        lines.append("Dec 10 03:11:24 app-node-03 %s-consumer[5501]: INFO  "
                     "[AbstractCoordinator] Member %s-1-%s sending LeaveGroup "
                     "request to the coordinator due to consumer poll timeout "
                     "has expired"
                     % (name, name, _SUFFIXES[0]))
        lines.append("Dec 10 03:11:24 app-node-03 %s-consumer[5501]: INFO  "
                     "[ConsumerCoordinator] Revoking previously assigned partitions "
                     "{%s-0}" % (name, group.get("topic")))
        served = _served(group)
        if served:
            committed = int(served[0].get("current") or 0)
            records = max(int(group.get("max_poll_records") or 1), 1)
            # 一个 poll 周期内来得及处理完的条数 = 时限 / 单条耗时，
            # 不超过一批的上限；这些写完库但没提交的在途进度会被作废。
            inflight = min(records, interval // processing) if processing > 0 else 0
            if inflight > 0:
                lines.append("Dec 10 03:11:24 app-node-03 %s-consumer[5501]: WARN  "
                             "[DbWriter] processed %d records beyond last committed "
                             "offset %d (up to %d) but could not commit before poll "
                             "timeout; these records will be re-delivered after "
                             "rebalance"
                             % (name, inflight, committed, committed + inflight))
            else:
                lines.append("Dec 10 03:11:24 app-node-03 %s-consumer[5501]: WARN  "
                             "[DbWriter] fetched %d records but processed 0 before "
                             "poll timeout; the whole batch will be re-delivered "
                             "after rebalance" % (name, records))
        lines.append("Dec 10 03:11:27 app-node-03 %s-consumer[5501]: INFO  "
                     "[ConsumerCoordinator] (Re-)joining group %s" % (name, name))
    if not group.get("crashed"):
        # 提交记录在入组之后：离组后提交会收 UNKNOWN_MEMBER_ID，不会成功。
        stamp = "03:11:28" if storm else "03:12:41"
        for part in _served(group):
            lines.append("Dec 10 %s app-node-03 %s-consumer[5501]: INFO  "
                         "[Consumer] Commit succeeded {%s-%s=%s}"
                         % (stamp, name, group.get("topic"), part.get("partition"),
                            part.get("current")))
    if group.get("crashed"):
        # 内核 memcg OOM kill（SIGKILL）：进程没机会抛 Java 异常，
        # 日志停在写库途中，紧接着是重启记录。两次崩溃对应
        # 921/922 各两份、923 三份的重复形态。
        crash = int(group.get("crash_offset") or 0)
        second = int(group.get("second_crash_offset") or crash)
        served = _served(group)
        current = int(served[0].get("current") or 0) if served else crash
        oe = group.get("order_event_offsets") or [second, second]
        topic = group.get("topic")
        lines.append("Dec 10 03:12:39 app-node-03 %s-consumer[5501]: INFO  "
                     "[Consumer] Commit succeeded {%s-0=%s}"
                     % (name, topic, crash))
        lines.append("Dec 10 03:12:40 app-node-03 %s-consumer[5501]: INFO  "
                     "[DbWriter] writing batch: %d records, offsets %d-%d "
                     "(order-created events: %d-%d)"
                     % (name, second - crash + 1, crash, second, oe[0], oe[-1]))
        lines.append("Dec 10 03:12:44 app-node-03 %s-consumer[5502]: INFO  "
                     "[Consumer] Starting consumer, group=%s, resuming from "
                     "committed offset %s" % (name, name, crash))
        lines.append("Dec 10 03:14:03 app-node-03 %s-consumer[5502]: INFO  "
                     "[Consumer] Commit succeeded {%s-0=%s}"
                     % (name, topic, second))
        lines.append("Dec 10 03:14:04 app-node-03 %s-consumer[5502]: INFO  "
                     "[DbWriter] writing batch: 1 records, offsets %d-%d"
                     % (name, second, second))
        lines.append("Dec 10 03:14:08 app-node-03 %s-consumer[5503]: INFO  "
                     "[Consumer] Starting consumer, group=%s, resuming from "
                     "committed offset %s" % (name, name, second))
        lines.append("Dec 10 03:14:09 app-node-03 %s-consumer[5503]: INFO  "
                     "[Consumer] Commit succeeded {%s-0=%s}"
                     % (name, topic, current))
    if group.get("write_rate"):
        lines.append("Dec 10 03:12:45 app-node-03 %s-consumer[5501]: WARN  "
                     "[DbWriter] write rate %s rows/s, db pool size %s, "
                     "batch size %s"
                     % (name, group.get("write_rate"), group.get("db_pool_size"),
                        group.get("max_poll_records")))
        # 连接池耗尽只在「池总需求仍超数据库上限」时渲染：修复缩池后
        # （3 实例 x 20 = 60 < 150）不再耗尽，不能修复后仍报 exhausted。
        pool_total = int(group.get("db_pool_size") or 0) * int(group.get("instances") or 1)
        if pool_total > 150:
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
        "session_timeout_ms": int(params.get("session_timeout_ms") or 45000),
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

    机制（KIP-62 之后）：心跳在后台线程，慢处理不会让心跳停发；
    触发离组的是 poll 超时——一批消息的处理总耗时超过了
    max.poll.interval.ms，消费者**主动**发 LeaveGroup 离组，
    coordinator 随之重平衡。已提交位点持久化在 __consumer_offsets，
    不会回退；作废的是未提交的在途进度，重平衡后被重复消费。

    现象要能互相印证：
      - 应用配置里 max.poll.interval.ms 是自定义小值，盖不住最坏一批的处理耗时
      - broker 日志里重平衡反复出现，成员按 LeaveGroup 被移出
      - 提交记录反复停在同一个 offset，消费端日志有 poll timeout 与在途进度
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
        "/opt/app/order-consumer/application.yml": _consumer_yml(
            max_poll_records=int(params.get("max_poll_records") or 500),
            session_timeout_ms=int(params.get("session_timeout_ms") or 10000),
            max_poll_interval_ms=int(params.get("max_poll_interval_ms") or 12000)),
        "/etc/prometheus/rules/kafka_consumer_lag.yml": _lag_alert_yml(group_name),
    }
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_rebalance_storm")
def _resolved_rebalance_storm(world: Dict[str, Any]) -> Tuple[bool, str]:
    """重平衡风暴解除了吗？

    判据：max.poll.interval.ms 盖过最坏一批的处理耗时
    （max.poll.records x 单条耗时）——这是消费者主动离组的成因；
    顺带看重平衡是否停了、滞后是否真的开始下降。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    group = _group(svc)
    if not group:
        return False, "找不到消费组"
    processing = int(group.get("processing_ms") or 0)
    interval = int(group.get("max_poll_interval_ms") or 0)
    records = max(int(group.get("max_poll_records") or 1), 1)
    if interval <= processing * records:
        return False, ("max.poll.interval.ms=%d 仍盖不住最坏一批的处理耗时 "
                       "%dms（%d 条 x %dms），消费者还会因 poll 超时主动离组"
                       % (interval, processing * records, records, processing))
    if group.get("storm"):
        return False, "消费组仍在反复重平衡"
    worst = _worst_lag(group)
    threshold = int((world.get("fault") or {}).get("params", {}).get(
        "lag_threshold") or 1000)
    if worst > threshold:
        return False, "重平衡停了，但消费滞后仍是 %d" % worst
    return True, "重平衡停止，消费者不再因 poll 超时离组，消费滞后降到 %d" % worst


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

    判据：生产端不再用常量分区键，且新写入真的散到了每个分区。
    注意不能拿各分区 log end offset 的差距当判据——历史积压不会
    凭空消失，热分区的 end 永远领先，收敛的是**写入分布**。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    producer = _producer(svc)
    key = str(producer.get("key") or "")
    if not key or key.upper() == "CONSTANT":
        return False, "生产端仍然用常量分区键，新消息还会全落在一个分区"
    group = _group(svc)
    parts = _partitions(group)
    if not parts:
        return False, "找不到分区"
    distribution = producer.get("distribution") or {}
    if len(distribution) < len(parts):
        return False, ("写入仍集中在 %d 个分区，其它分区没有新消息"
                       % len(distribution))
    values = [int(v) for v in distribution.values()]
    total = sum(values)
    if max(values) - min(values) > max(1, total // 10):
        return False, "各分区写入量仍相差悬殊，倾斜没有消除"
    return True, "生产端分区键改为 %s，写入已均匀散到 %d 个分区" % (key, len(parts))


# --------------------------------------------------------------------------
# 故障类型：重复消费
# --------------------------------------------------------------------------

@faults.register_injector("kafka_duplicate_consume")
def _inject_duplicate_consume(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"重复消费"落到消费者组与下游库上。

    机制：内核 memcg OOM kill（SIGKILL）打在「写完库」与「提交 offset」
    之间，进程没机会抛 Java 异常；重启后从已提交位点重放，insert 写入
    长出重复行。崩溃可以不止一次：第二次崩溃落在重放途中，就会让
    窗口尾部的订单出现第三份。

    现象要能互相印证：
      - 下游库里同一张订单出现多行，行上的 offset 落在崩溃时的已提交位点之后
      - 消费端日志停在 writing batch，随后是 resuming from committed offset
      - 重放完成后提交已推进越过窗口（current_offset），LAG 在缓慢下降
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
    current = int(params.get("current_offset") or committed)
    duplicates = params.get("duplicates") or []
    order_offsets = sorted({int(r[1]) for r in duplicates}) or [committed, committed]
    parts = [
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
        "second_crash_offset": int(params.get("second_crash_offset") or committed),
        "order_event_offsets": order_offsets,
        "offset_ops": [],
        "partitions": parts,
    }]
    _assign_partitions(detail["consumer_groups"][0])
    detail["files"] = {
        "/opt/app/order-consumer/application.yml": _consumer_yml(
            write_mode=str(params.get("write_mode") or "insert"),
            commit_mode=str(params.get("commit_mode") or "after"),
            max_poll_records=int(params.get("max_poll_records") or 500)),
    }
    # 下游库里的重复数据
    mysql = _mysql_service(world)
    if mysql:
        md = mysql.setdefault("detail", {})
        md["select_result"] = _duplicate_table(duplicates)
        md["duplicate_rows"] = duplicates
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_duplicate_consume")
def _resolved_duplicate_consume(world: Dict[str, Any]) -> Tuple[bool, str]:
    """重复消费解决了吗？

    判据有三条，缺一不可：
      - 既有重复行已清理（重放窗口早已提交推进，upsert 删不掉它们）
      - orders 表补上了 order_no 唯一键（upsert 的冲突目标）
      - 写库改成幂等，下一次崩溃重放不再产生重复
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    mysql = _mysql_service(world)
    if not mysql:
        return False, "找不到下游数据库"
    md = mysql.get("detail") or {}
    result = str(md.get("select_result") or "")
    if "Empty set" not in result:
        return False, "下游库里仍有既有重复订单行，要先显式清理"
    files = _detail(svc).get("files") or {}
    content = ""
    for path, text in files.items():
        if path.startswith("/opt/app/") and "consumer" in path:
            content = text
    if not re.search(r"^\s*write-mode:\s*upsert\s*$", content, re.M):
        return False, "写库仍不是幂等的，下一次崩溃还会产生重复订单"
    indexes = ((md.get("table") or {}).get("indexes") or md.get("indexes") or [])
    if not any(idx.get("unique") and "order_no" in (idx.get("cols") or [])
               for idx in indexes):
        return False, "orders 表还没有 order_no 唯一键，upsert 没有可依赖的冲突目标"
    return True, "既有重复行已清理，order_no 唯一键 + upsert 就位，重放不再产生重复"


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
        mysql.setdefault("detail", {})["processlist"] = _insert_processlist(
            int(params.get("db_threads_running") or 96))
    metrics["topic"] = topic_name
    metrics["group"] = group_name


@faults.register("kafka_backpressure_db")
def _resolved_backpressure_db(world: Dict[str, Any]) -> Tuple[bool, str]:
    """反压解除了吗？

    判据：消费端的连接总数（池 x 实例数）被压回写并发预算之内——
    池子太大时连接数会先打满，库一慢消费更慢，积压更大。
    预算按数据库上限留余量标定（本关 150 上限、其它服务 6 条，
    消费端预算 70，修复后 20x3=60 在预算内）。
    """
    svc = _kafka_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    group = _group(svc)
    pool = int(group.get("db_pool_size") or 0)
    instances = int(group.get("instances") or 1)
    limit = int((world.get("fault") or {}).get("params", {}).get(
        "max_pool_size") or 70)
    if pool * instances > limit:
        return False, ("消费端连接总数 %d x %d 仍超过写并发预算 %d"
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
        "session_timeout_ms": 45000,
        "max_poll_interval_ms": 300000,
        "max_poll_records": 500,
        "processing_ms": 120,
        "drain_lag": int(params.get("drain_lag") or 240),
        "offset_ops": [],
        "partitions": [
            {
                "partition": i,
                # LEO 是「下一条待写」的位置：日志里实际存在的是 end-1 及之前。
                # 0 号分区已提交位点与 LEO 一致（LAG 0）；其它分区消费追平，
                # current 必须等于各自的 end，LAG 才真的是 0。
                "current": (other_end if i else int(params.get("committed_offset") or end)),
                "end": (other_end if i else end),
                "lag": (0 if i else end - int(params.get("committed_offset") or end)),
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
            (end - 3, 0, ""),
            (end - 2, 12, ""),
            (end - 1, 24, ""),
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
