"""Redis 模拟器。

## 覆盖的排查方向

    大 key 阻塞            → 一个 key 几十 MB，删除或过期都要很久
    内存接近上限          → 触发淘汰，把热数据踢掉
    连接数打满            → maxclients + 客户端连接池
    缓存击穿              → 热点 key 过期瞬间，请求同时回源
    RDB fork 阻塞         → bgsave 时 copy-on-write 让内存翻倍
    慢命令                → KEYS *、大集合运算

## 输出形态

redis-cli 的输出有两种风格，要分清：

    > redis-cli INFO memory     # 键值对风格，":" 分隔
    > redis-cli --bigkeys       # 表格风格，列是名字/长度/占用

判别力全在字段上：used_memory 与 maxmemory 一比就知道离淘汰还有多远；
SLOWLOG 的 duration 与 command 两列说明是哪条命令慢、慢在哪一步。

## 这一版新增的能力

    DEL / UNLINK <key>      真的删 key（UNLINK 是异步删除，不阻塞事件循环）
    SET <key> <value> EX n  真的写入并带 TTL
    TTL / EXISTS / TYPE     key 的状态查询
    SCAN / --scan           遍历 keyspace
    CLIENT KILL USER/ADDR   清理泄漏的连接
    CONFIG SET / GET        真的改配置（所以"调大上限"这种红鲱鱼能被抓住）
    FLUSHALL / FLUSHDB      真的清空（所以"清空缓存"这种红鲱鱼有代价）
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


def _human_bytes(value: int) -> str:
    """把字节数写成 redis 的 human 形式（1.00G / 476.00M）。"""
    size = float(value)
    for unit in ("B", "K", "M", "G", "T"):
        if size < 1024 or unit == "T":
            return "%.2f%s" % (size, unit)
        size /= 1024
    return "%.2fT" % size


def _key_alive(detail: Dict[str, Any], key: str) -> bool:
    """key 此刻是否存在：keys 表优先，bigkey 兜底必须同步删除/清空状态。

    UNLINK/DEL 之后 bigkey 兜底不能再报它存在；FLUSHALL 之后所有兜底
    都失效——否则 EXISTS/MEMORY USAGE/TYPE/--bigkeys 会互相否定。
    删除后又 SET 重建的 key 以 keys 表为准，重新算存在。
    """
    keys = detail.get("keys") or {}
    if key in keys:
        return True
    if key and key == str(detail.get("bigkey_name") or ""):
        if detail.get("flushed"):
            return False
        if key in (detail.get("deleted_keys") or []):
            return False
        return True
    return False


class RedisSystem:
    """Redis 客户端相关的命令。"""

    name = "redis"

    COMMANDS = ("redis-cli", "redis-server", "redis-benchmark")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd in ("redis-cli", "redis-server", "redis-benchmark"):
            return True
        # 裸 redis 命令也归它
        if cmd.upper() in ("INFO", "DBSIZE", "KEYS", "GET", "SET", "DEL",
                           "SLOWLOG", "CONFIG", "CLIENT", "MEMORY", "SCAN",
                           "TTL", "TYPE", "LLEN", "SMEMBERS", "HGETALL",
                           "HSCAN", "SSCAN", "HLEN",
                           "UNLINK", "EXPIRE", "EXISTS", "OBJECT", "PING",
                           "FLUSHALL", "FLUSHDB", "SHUTDOWN"):
            return True
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        if cmd == "redis-server":
            return ("Redis is starting in standalone mode\n", "", 0)
        if cmd == "redis-benchmark":
            return ("====== SET ======\n"
                    "1000000 requests completed in 12.34 seconds\n", "", 0)
        if cmd == "redis-cli":
            return self._redis_cli(argv, world)
        return self._redis_cmd(argv, world)

    # -- 实例 ------------------------------------------------------
    def _instance(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        services = world.get("services", {})
        target = str((world.get("fault") or {}).get("target") or "")
        for i, arg in enumerate(argv):
            if arg in ("-h", "--host") and i + 1 < len(argv):
                name = argv[i + 1]
                if name in services:
                    return services[name]
                for sname in sorted(services):
                    svc = services[sname]
                    if svc.get("host") == name and svc.get("kind") == "redis":
                        return svc
                for sname in sorted(services):
                    svc = services[sname]
                    if svc.get("host") == name:
                        return svc
        if target and target in services and services[target].get("kind") == "redis":
            return services[target]
        for name in sorted(services):
            if services[name].get("kind") == "redis":
                return services[name]
        if target and target in services:
            return services[target]
        for name in sorted(services):
            return services[name]
        return {}

    def _redis_cli(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """redis-cli 的参数形态：子命令跟在 cli 后面。"""
        inst = self._instance(argv, world)
        # --bigkeys / --scan 是 redis-cli 的扫描模式，不带子命令
        if "--bigkeys" in argv:
            return self._bigkeys(inst), "", 0
        if "--scan" in argv:
            return self._scan(inst, argv), "", 0
        rest = []
        skip = False
        for i, arg in enumerate(argv[1:]):
            if skip:
                skip = False
                continue
            if arg in ("-h", "--host", "-p", "--port", "-a", "--auth", "-n"):
                skip = True
                continue
            if arg.startswith("-"):
                continue
            rest.append(arg)
        if not rest:
            return ("", "redis-cli: missing command\n", 1)
        # 实例要按整条命令来认：-h 指定的实例不能因为子命令被拆开就丢掉
        return self._redis_cmd(rest, world, inst)

    def _redis_cmd(self, argv: List[str], world: Dict[str, Any],
                    inst: Dict[str, Any] = None) -> Tuple[str, str, int]:
        if inst is None:
            inst = self._instance(argv, world)
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        sub = argv[0].upper()
        rest = argv[1:]

        if sub == "INFO":
            section = ""
            for arg in rest:
                if arg.lower() in ("memory", "clients", "stats", "keyspace",
                                   "persistence", "commandstats", "all", "server"):
                    section = arg.lower()
            return self._info(inst, section), "", 0
        if sub == "DBSIZE":
            return ("%d\n" % int(metrics.get("db_size") or 1280000)), "", 0
        if sub == "CONFIG":
            return self._config(inst, world, rest)
        if sub == "SLOWLOG":
            return self._slowlog(inst), "", 0
        if sub == "CLIENT":
            return self._client(inst, world, rest)
        if sub == "MEMORY":
            return self._memory_usage(inst, rest), "", 0
        if sub == "KEYS":
            # KEYS * 是生产禁用命令，返回很慢也是灾难的信号
            if detail.get("flushed"):
                return ("warning: KEYS is O(N) and blocks the event loop\n"
                        "(empty array)\n", "", 0)
            return ("warning: KEYS is O(N) and blocks the event loop\n"
                    "1) \"user:1001:profile\"\n2) \"user:1002:profile\"\n", "", 0)
        if sub == "TYPE":
            # 不存在的 key 真实返回 none，不是兜底猜一个类型
            return ("%s\n" % self._key_field(detail, self._key_arg(rest), "type",
                                              "none")), "", 0
        if sub == "OBJECT":
            # OBJECT ENCODING <key>
            return ("%s\n" % self._encoding(detail, self._key_arg(rest))), "", 0
        if sub == "TTL":
            return ("%d\n" % int(self._key_field(detail, self._key_arg(rest), "ttl",
                                                 -2))), "", 0
        if sub == "EXISTS":
            key = self._key_arg(rest)
            # key 存在与有没有 TTL 是两回事：没有 TTL 的 key 也存在；
            # 删除/清空之后兜底必须同步，FLUSHALL 后不能反而报 1
            return ("%d\n" % (1 if _key_alive(detail, key) else 0), "", 0)
        if sub == "HLEN":
            return ("%d\n" % int(self._key_field(detail, self._key_arg(rest),
                                                 "length", 0))), "", 0
        if sub == "LLEN":
            return ("%d\n" % int(self._key_field(detail, self._key_arg(rest),
                                                 "length", 0))), "", 0
        if sub == "SMEMBERS":
            # SMEMBERS 只作用于 set；对 hash 键真实 Redis 立刻返回 WRONGTYPE，
            # 不可能慢——大集合的全量读取会阻塞事件循环，慢日志里能看到它
            key = self._key_arg(rest)
            if not _key_alive(detail, key):
                return ("(empty array)\n", "", 0)
            ktype = str(self._key_field(detail, key, "type", "set"))
            if ktype != "set":
                return ("", "WRONGTYPE Operation against a key holding "
                            "the wrong kind of value\n", 1)
            length = int(self._key_field(detail, key, "length", 1200000))
            return ("1) %d) (integer) %d\n   2) \"member:%d\"\n"
                    % (1, length, length), "", 0)
        if sub == "HGETALL":
            # HGETALL 把 hash 的全部 field/value 一次性拉回客户端，
            # 百万 field 的大 key 会阻塞事件循环几百毫秒
            key = self._key_arg(rest)
            if not _key_alive(detail, key):
                return ("(empty array)\n", "", 0)
            ktype = str(self._key_field(detail, key, "type", "hash"))
            if ktype != "hash":
                return ("", "WRONGTYPE Operation against a key holding "
                            "the wrong kind of value\n", 1)
            length = int(self._key_field(detail, key, "length", 1200000))
            return ("1) \"follower:1\"\n2) \"1\"\n"
                    "3) \"follower:2\"\n4) \"1\"\n"
                    "... (共 %d 个 field 的全量返回，模拟器只列出前 2 对；"
                    "真实客户端要接收全部数据)\n" % length, "", 0)
        if sub in ("HSCAN", "SSCAN"):
            # 游标扫描：每次只返回一小批，不一次性拉全量，不长时间占住事件循环
            if sub == "HSCAN":
                return ("1) \"0\"\n2) 1) \"follower:1\"\n   2) \"1\"\n"
                        "   3) \"follower:2\"\n   4) \"1\"\n", "", 0)
            return ("1) \"0\"\n2) 1) \"member:1\"\n   2) \"member:2\"\n", "", 0)
        if sub == "SCAN":
            return self._scan(inst, rest), "", 0
        if sub == "PING":
            return ("PONG\n", "", 0)
        if sub == "DEL" or sub == "UNLINK":
            return self._delete(inst, world, rest, async_delete=(sub == "UNLINK"))
        if sub == "SET":
            return self._set(inst, world, rest)
        if sub == "EXPIRE":
            return self._expire(inst, world, rest)
        if sub in ("FLUSHALL", "FLUSHDB"):
            return self._flush(inst, world, sub)
        if sub == "SHUTDOWN":
            return ("", "ERR Fatal error, Redis is shutting down\n", 1)
        if sub == "GET":
            return ("\"{\\\"userId\\\":1001,\\\"level\\\":3}\"\n", "", 0)
        return ("OK\n", "", 0)

    # -- 各条命令的输出 ----------------------------------------------
    def _info(self, inst: Dict[str, Any], section: str) -> str:
        metrics = inst.get("metrics") or {}
        blocks = {
            "memory": [
                ("used_memory", metrics.get("used_memory", "1073741824")),
                ("used_memory_human", metrics.get(
                    "used_memory_human",
                    _human_bytes(int(metrics.get("used_memory") or 1073741824)))),
                ("used_memory_rss", metrics.get("used_memory_rss", "1181116006")),
                ("used_memory_peak", metrics.get("used_memory_peak", "1073741824")),
                ("maxmemory", metrics.get("maxmemory", "1073741824")),
                ("maxmemory_policy", metrics.get("maxmemory_policy", "noeviction")),
                ("mem_fragmentation_ratio", metrics.get("mem_fragmentation_ratio", "1.10")),
                ("allocator_frag_bytes", metrics.get("allocator_frag_bytes", "0")),
            ],
            "clients": [
                ("connected_clients", metrics.get("connected_clients", "10003")),
                ("blocked_clients", metrics.get("blocked_clients", "0")),
                ("maxclients", metrics.get("maxclients", "10000")),
            ],
            "stats": [
                ("total_connections_received", metrics.get("total_connections_received", "88231")),
                ("instantaneous_ops_per_sec", metrics.get("instantaneous_ops_per_sec", "0")),
                ("total_net_input_bytes", metrics.get("total_net_input_bytes", "10485760")),
                ("rejected_connections", metrics.get("rejected_connections", "231")),
                ("expired_keys", metrics.get("expired_keys", "0")),
                ("evicted_keys", metrics.get("evicted_keys", "0")),
                ("keyspace_hits", metrics.get("keyspace_hits", "4821330")),
                ("keyspace_misses", metrics.get("keyspace_misses", "982331")),
            ],
            "persistence": [
                ("rdb_last_bgsave_status", metrics.get("rdb_last_bgsave_status", "ok")),
                ("rdb_last_bgsave_time_sec", metrics.get("rdb_last_bgsave_time_sec", "3")),
                ("rdb_bgsave_in_progress", metrics.get("rdb_bgsave_in_progress", "0")),
                ("aof_enabled", metrics.get("aof_enabled", "0")),
            ],
            "keyspace": [
                ("db0", metrics.get("db0", "keys=1280000,expires=1200000,avg_ttl=0")),
            ],
        }
        if section in ("", "all"):
            parts = []
            for name, items in blocks.items():
                parts.append("# %s" % name)
                parts.extend("%s:%s" % (k, v) for k, v in items)
                parts.append("")
            return "\n".join(parts)
        items = blocks.get(section) or []
        return "\n".join("%s:%s" % (k, v) for k, v in items)

    def _config(self, inst: Dict[str, Any], world: Dict[str, Any],
                argv: List[str]) -> Tuple[str, str, int]:
        metrics = inst.setdefault("metrics", {})
        items = [
            ("maxmemory", metrics.get("maxmemory", "1073741824")),
            ("maxmemory-policy", metrics.get("maxmemory_policy", "noeviction")),
            ("maxclients", metrics.get("maxclients", "10000")),
            ("timeout", metrics.get("timeout", "0")),
            ("appendonly", metrics.get("aof_enabled", "0")),
            ("save", metrics.get("save", "3600 1 300 100 60 10000")),
        ]
        if len(argv) >= 2 and argv[0].upper() == "GET":
            wants = [w.lower() for w in argv[1:]]
            lines: List[str] = []
            for k, v in items:
                if any(w in k.lower() for w in wants):
                    lines.append(k)
                    lines.append(v)
            return ("\n".join(lines) + "\n" if lines else "", "", 0)
        if len(argv) >= 3 and argv[0].upper() == "SET":
            key = argv[1].lower()
            value = argv[2]
            mapping = {
                "maxmemory": "maxmemory",
                "maxmemory-policy": "maxmemory_policy",
                "maxclients": "maxclients",
                "timeout": "timeout",
                "appendonly": "aof_enabled",
            }
            target = mapping.get(key)
            if target:
                metrics[target] = value
                inst["metrics"] = metrics
                sim_state.save_world(world)
            return ("OK\n", "", 0)
        return "\n".join("%s %s" % (k, v) for k, v in items)

    def _slowlog(self, inst: Dict[str, Any]) -> str:
        """SLOWLOG GET：新条目在前，每条六个字段。

        真实 redis-cli 的条目形状：id、Unix 时间戳、耗时（微秒）、
        命令参数数组、客户端地址、客户端名字。世界时间是 2026-11-10，
        时间戳由注入器写入，不在这里硬编码。
        """
        detail = inst.get("detail") or {}
        entries = list(detail.get("slowlog") or [])
        if not entries:
            # 健康基线：没有超过 slowlog-log-slower-than 阈值的命令。
            # 真实 redis-cli 对空慢日志返回 (empty array)。
            return "(empty array)\n"
        entries.sort(key=lambda e: int(e.get("id") or 0), reverse=True)
        lines: List[str] = []
        for pos, e in enumerate(entries, 1):
            lines.append("%d) 1) (integer) %d" % (pos, e.get("id", pos)))
            lines.append("   2) (integer) %s" % e.get("time", "0"))
            lines.append("   3) (integer) %d" % e.get("duration_us", 0))
            args = str(e.get("cmd", "")).split()
            if args:
                lines.append("   4) 1) \"%s\"" % args[0])
                for i, a in enumerate(args[1:], 2):
                    lines.append("      %d) \"%s\"" % (i, a))
            else:
                lines.append("   4) (empty array)")
            lines.append("   5) \"%s\"" % e.get("client_addr", "10.20.3.11:52330"))
            lines.append("   6) \"%s\"" % e.get("client_name", ""))
        return "\n".join(lines) + "\n"

    def _client(self, inst: Dict[str, Any], world: Dict[str, Any],
                argv: List[str]) -> Tuple[str, str, int]:
        sub = argv[0].upper() if argv else ""
        if sub == "LIST":
            return self._client_list(inst), "", 0
        if sub == "KILL":
            return self._client_kill(inst, world, argv[1:])
        if sub == "INFO":
            return self._client_list(inst), "", 0
        return ("OK\n", "", 0)

    def _client_list(self, inst: Dict[str, Any]) -> str:
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        clients = detail.get("clients") or {}
        sample = list(clients.get("sample") or [])
        if not sample and not clients:
            # 没有任何连接状态（通用实例）：给一份默认样本
            count = int(metrics.get("connected_clients") or 10003)
            for i in range(min(count, 20)):
                sample.append({"id": 4100 + i, "addr": "10.20.3.9:%d" % (52000 + i),
                               "laddr": "10.20.3.9:6379", "fd": 8, "age": 300 + i,
                               "idle": 12 + i, "flags": "N", "db": 0, "cmd": "client",
                               "user": "app"})
        lines = []
        for c in sample:
            lines.append("id=%s addr=%s laddr=%s fd=%s age=%s idle=%s flags=%s "
                         "db=%s cmd=%s user=%s"
                         % (c.get("id"), c.get("addr"), c.get("laddr"), c.get("fd"),
                            c.get("age"), c.get("idle"), c.get("flags", "N"),
                            c.get("db", 0), c.get("cmd", "client"),
                            c.get("user", "app")))
        total = int(clients.get("total") or metrics.get("connected_clients") or 0)
        if total > len(sample):
            lines.append("# total connected clients: %d (此处只列出前 %d 条)"
                         % (total, len(sample)))
        return "\n".join(lines) + "\n"

    def _client_kill(self, inst: Dict[str, Any], world: Dict[str, Any],
                     argv: List[str]) -> Tuple[str, str, int]:
        """CLIENT KILL：清理泄漏的连接。

        ACL 用户是 Redis 6.0 引入的；6.2 给 CLIENT KILL 增加了 USER 过滤，
        从此可以一次清掉某个账号的全部连接。ADDR / ID / TYPE 是其余匹配方式。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        clients = detail.setdefault("clients", {})
        sample = list(clients.get("sample") or [])
        mode = ""
        value = ""
        for i, arg in enumerate(argv):
            if arg.upper() in ("ADDR", "USER", "ID", "TYPE") and i + 1 < len(argv):
                mode = arg.upper()
                value = argv[i + 1]
        killed = 0
        if mode == "USER":
            by_user = dict(clients.get("by_user") or {})
            # 一个账号的连接是一次性清干净的：CLIENT KILL USER 不限量
            killed = int(by_user.get(value) or 0)
            if not killed:
                killed = len([c for c in sample if c.get("user") == value])
            by_user[value] = 0
            clients["by_user"] = by_user
            sample = [c for c in sample if c.get("user") != value]
        elif mode == "ADDR":
            killed = len([c for c in sample if c.get("addr") == value])
            sample = [c for c in sample if c.get("addr") != value]
        elif mode == "ID":
            killed = len([c for c in sample if str(c.get("id")) == value])
            sample = [c for c in sample if str(c.get("id")) != value]
        elif mode == "TYPE":
            if value.lower() == "normal":
                killed = len(sample)
                sample = []
            else:
                killed = 0
        else:
            return ("ERR syntax error\n", "", 1)
        clients["sample"] = sample
        total = int(clients.get("total") or metrics.get("connected_clients") or 0)
        clients["total"] = max(0, total - killed)
        metrics["connected_clients"] = str(int(clients["total"]))
        if int(clients["total"]) < int(metrics.get("maxclients") or 10000):
            metrics["instantaneous_ops_per_sec"] = str(
                metrics.get("recovered_ops") or "8421")
        detail["clients"] = clients
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("(integer) %d\n" % killed, "", 0)

    def _memory_usage(self, inst: Dict[str, Any], argv: List[str]) -> str:
        detail = inst.get("detail") or {}
        # argv = ["USAGE", "<key>"]
        key = self._key_arg(argv[1:])
        # 不存在的 key 真实返回 (nil)：删掉之后不能再报它占着内存
        if not _key_alive(detail, key):
            return "(nil)\n"
        size = int(self._key_field(detail, key, "bytes", 1024))
        return "(integer) %d\n" % size

    def _bigkeys(self, inst: Dict[str, Any]) -> str:
        detail = inst.get("detail") or {}
        name = str(detail.get("bigkey_name") or "wechat:user:followers:8823")
        size = int(detail.get("bigkey_bytes") or 52428800)
        ktype = str(detail.get("bigkey_type") or "hash")
        length = int(detail.get("bigkey_length") or 1200000)
        # 真实 --bigkeys 按类型报元素数（hash 报 fields、set 报 members、
        # list 报 items），不报字节数；字节数要用 MEMORY USAGE 量。
        unit = {"hash": "fields", "set": "members", "list": "items",
                "zset": "members", "string": "bytes"}.get(ktype, "elements")
        lines = ["# Biggest keys found so far"]
        if _key_alive(detail, name):
            lines.extend([
                "# 注意: 真实 redis-cli --bigkeys 只报元素数(%s)，不报字节数；"
                "下面的 bytes 列是模拟器辅助显示，生产用 MEMORY USAGE 量字节"
                % unit,
                "[" + name + "]",
                "  type: %s" % ktype,
                "  length: %d %s" % (length, unit),
                "  bytes: %d" % size,
            ])
        else:
            # 大 key 已被删除/清空：扫描结果里不能再列它
            lines.append("# 未扫出大 key（最大 key 已被处理或库已清空）")
        lines.extend([
            "",
            "Key percent overhead is 0.00%",
            "Average biggest key length is 0 with a length of 0",
            ""])
        return "\n".join(lines)

    def _scan(self, inst: Dict[str, Any], argv: List[str]) -> str:
        detail = inst.get("detail") or {}
        keys = list((detail.get("keys") or {}).keys())
        big = str(detail.get("bigkey_name") or "")
        if big and _key_alive(detail, big) and big not in keys:
            keys.append(big)
        if not keys and "keys" not in detail and not detail.get("flushed"):
            keys = ["product:1001:detail", "report:sku:daily:20261110",
                    "user:1001:profile", "user:1002:profile"]
        lines = ["0"]
        lines.extend(keys)
        return "\n".join(lines) + "\n"

    # -- 会改变状态的命令 ----------------------------------------------
    def _delete(self, inst: Dict[str, Any], world: Dict[str, Any], argv: List[str],
                async_delete: bool = False) -> Tuple[str, str, int]:
        """DEL / UNLINK：真的删 key。

        两者的差别是这一关的核心：DEL 会**同步**释放内存，
        大 key 的删除要几十上百毫秒，整个事件循环被卡住；
        UNLINK 把内存释放放到后台线程，命令立刻返回。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        keys = detail.setdefault("keys", {})
        big = str(detail.get("bigkey_name") or "")
        deleted = 0
        for key in argv:
            if key in keys:
                deleted += 1
                keys.pop(key, None)
            elif key == big:
                deleted += 1
            if key == big:
                detail["bigkey_deleted"] = True
        if deleted:
            after = detail.get("after_used_memory")
            if after:
                metrics["used_memory"] = str(after)
                metrics["used_memory_human"] = _human_bytes(int(after))
            else:
                metrics["used_memory"] = str(
                    max(0, int(metrics.get("used_memory") or 0)))
                metrics["used_memory_human"] = _human_bytes(
                    int(metrics.get("used_memory") or 0))
            metrics["db_size"] = str(max(0, int(metrics.get("db_size") or 0) - deleted))
            if detail.get("bigkey_deleted"):
                metrics["instantaneous_ops_per_sec"] = str(
                    detail.get("after_ops") or "8421")
            detail["deleted_keys"] = list(detail.get("deleted_keys") or []) + list(argv)
        detail["keys"] = keys
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("(integer) %d\n" % deleted, "", 0)

    def _set(self, inst: Dict[str, Any], world: Dict[str, Any],
             argv: List[str]) -> Tuple[str, str, int]:
        """SET <key> <value> [EX <秒>]：真的写入并带上 TTL。

        缓存击穿那一关的修复动作就是把热点 key 用带 TTL 的新值重建起来；
        重建之后数据库那一侧的压力自然回落。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        keys = detail.setdefault("keys", {})
        if not argv:
            return ("ERR wrong number of arguments\n", "", 1)
        key = argv[0]
        value = argv[1] if len(argv) > 1 else ""
        ttl = -1
        for i, arg in enumerate(argv):
            if arg.upper() == "EX" and i + 1 < len(argv):
                try:
                    ttl = int(argv[i + 1])
                except ValueError:
                    ttl = -1
            if arg.upper() == "NX" and detail.get("key_exists"):
                return ("(nil)\n", "", 0)
        entry = {"type": "string", "ttl": ttl, "bytes": len(value) + 64,
                 "value": value}
        is_new = key not in keys
        keys[key] = entry
        detail["keys"] = keys
        # 覆盖已存在的 key 不改变 keyspace 数量，只有新 key 才 +1
        if is_new:
            metrics["db_size"] = str(int(metrics.get("db_size") or 0) + 1)
        # 热点 key 被重建之后，回源到数据库的请求就少了
        hot = str(detail.get("hot_key") or "")
        if hot and key == hot:
            detail["hot_key_rebuilt"] = True
            _relieve_db_pressure(world, detail)
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("OK\n", "", 0)

    def _expire(self, inst: Dict[str, Any], world: Dict[str, Any],
                argv: List[str]) -> Tuple[str, str, int]:
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        keys = detail.setdefault("keys", {})
        if len(argv) < 2:
            return ("ERR wrong number of arguments\n", "", 1)
        key = argv[0]
        try:
            ttl = int(argv[1])
        except ValueError:
            return ("ERR value is not an integer or out of range\n", "", 1)
        entry = keys.get(key)
        if entry is None:
            return ("(integer) 0\n", "", 0)
        entry["ttl"] = ttl
        keys[key] = entry
        detail["keys"] = keys
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("(integer) 1\n", "", 0)

    def _flush(self, inst: Dict[str, Any], world: Dict[str, Any],
               sub: str) -> Tuple[str, str, int]:
        """FLUSHALL / FLUSHDB：真的清空库。

        它能让内存水位立刻下来，代价是**所有热数据都没了**——
        缓存击穿那一关里，这是最贵的一个"看起来有效的操作"。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        detail.setdefault("keys", {}).clear()
        detail["flushed"] = True
        metrics["used_memory"] = str(detail.get("after_flush_memory") or "1048576")
        metrics["used_memory_human"] = _human_bytes(
            int(metrics["used_memory"]))
        metrics["db_size"] = "0"
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("OK\n", "", 0)

    # -- 小工具 ----------------------------------------------------
    def _key_arg(self, argv: List[str]) -> str:
        for arg in argv:
            if arg.upper() in ("USAGE", "ENCODING", "ID", "REFCOUNT", "FRELTIME"):
                continue
            return arg
        return ""

    def _key_field(self, detail: Dict[str, Any], key: str, field: str,
                   default: Any) -> Any:
        # 删除/清空之后所有兜底失效：不存在的 key 一律返回默认值
        # （TTL=-2、type=none、length=0），不能继续报 bigkey 的旧读数
        if not _key_alive(detail, key):
            return default
        keys = detail.get("keys") or {}
        entry = keys.get(key)
        if isinstance(entry, dict) and field in entry:
            return entry[field]
        if key == str(detail.get("bigkey_name") or "") and field == "bytes":
            return int(detail.get("bigkey_bytes") or 52428800)
        if key == str(detail.get("bigkey_name") or "") and field == "type":
            return str(detail.get("bigkey_type") or "hash")
        if key == str(detail.get("bigkey_name") or "") and field == "length":
            return int(detail.get("bigkey_length") or 1200000)
        return default

    def _encoding(self, detail: Dict[str, Any], key: str) -> str:
        if not _key_alive(detail, key):
            return "(nil)"
        kind = str(self._key_field(detail, key, "type", "string"))
        return {"hash": "hashtable", "list": "quicklist", "set": "intset",
                "string": "embstr", "zset": "skiplist"}.get(kind, "embstr")


def _relieve_db_pressure(world: Dict[str, Any], detail: Dict[str, Any]) -> None:
    """热点 key 重建之后，缓存重新命中，数据库那一侧的压力回落。

    这一步是"应用行为"而不是"玩家命令"：模拟器把它作为
    "成因被消除"的可观测后果——回源请求不再打到数据库上。
    """
    db_name = str(detail.get("db_service") or "")
    if not db_name:
        return
    svc = (world.get("services") or {}).get(db_name)
    if not svc:
        return
    metrics = svc.setdefault("metrics", {})
    metrics["threads_connected"] = str(detail.get("db_after_connected") or 62)
    metrics["threads_running"] = str(detail.get("db_after_running") or 8)
    metrics["aborted_connects"] = str(detail.get("db_after_aborted") or 321)
    metrics["slow_queries"] = str(detail.get("db_after_slow") or 982)
    svc["metrics"] = metrics
    svc_detail = svc.setdefault("detail", {})
    svc_detail["processlist"] = [
        {"id": 6101, "command": "Sleep", "time": 12, "state": "", "info": None,
         "user": "order_app", "host": "10.20.3.11:52330"},
    ]


# --------------------------------------------------------------------------
# 故障类型：大 key 阻塞
# --------------------------------------------------------------------------

@faults.register_injector("redis_bigkey_block")
def _inject_bigkey(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"大 key 阻塞"落到实例上。

    现象要能互相印证：
      - SLOWLOG 里有一条耗时几百毫秒的 DEL，和一条全量读
        （hash 是 HGETALL，set 才是 SMEMBERS——命令必须与键类型匹配）
      - MEMORY USAGE 报这个 key 有几十 MB
      - used_memory 与 maxmemory 的比值可读
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    detail["bigkey_name"] = str(params.get("bigkey_name")
                                or "wechat:user:followers:8823")
    detail["bigkey_type"] = str(params.get("bigkey_type") or "hash")
    detail["bigkey_length"] = int(params.get("bigkey_length") or 1200000)
    detail["bigkey_bytes"] = int(params.get("bigkey_bytes") or 52428800)
    detail.setdefault("keys", {})[detail["bigkey_name"]] = {
        "type": detail["bigkey_type"], "ttl": int(params.get("bigkey_ttl") or -1),
        "bytes": detail["bigkey_bytes"], "length": detail["bigkey_length"],
    }
    read_cmd = {"hash": "HGETALL %s", "set": "SMEMBERS %s",
                "list": "LRANGE %s 0 -1", "zset": "ZRANGE %s 0 -1"}.get(
                    detail["bigkey_type"], "HGETALL %s")
    # 慢日志时间戳落在世界时间 2026-11-10（UTC）：
    # HGETALL 全量读在前（03:12:14），预热任务的同步 DEL 在后（03:12:44），
    # id 递增；SLOWLOG GET 渲染时新条目在前，所以 DEL 排第一。
    detail["slowlog"] = [
        {"id": 1, "time": "1794280334",
         "duration_us": int(params.get("slowlog_us2") or 645000),
         "cmd": read_cmd % detail["bigkey_name"],
         "client_addr": "10.20.3.11:52401", "client_name": ""},
        {"id": 2, "time": "1794280364",
         "duration_us": int(params.get("slowlog_us") or 812000),
         "cmd": "DEL %s" % detail["bigkey_name"],
         "client_addr": "10.20.3.11:52330", "client_name": ""},
    ]
    used = int(params.get("used_memory") or 1073741824)
    detail["after_used_memory"] = str(int(params.get("after_used_memory")
                                           or used - detail["bigkey_bytes"]))
    detail["after_ops"] = str(params.get("after_ops") or 8421)
    metrics["used_memory"] = str(used)
    metrics["used_memory_human"] = _human_bytes(used)
    metrics["maxmemory"] = str(params.get("maxmemory") or 1073741824)
    metrics["maxmemory_policy"] = str(params.get("maxmemory_policy") or "noeviction")
    metrics["instantaneous_ops_per_sec"] = str(params.get("ops") or 0)
    metrics["db_size"] = str(params.get("db_size") or 1280000)
    metrics["keyspace_hits"] = str(params.get("keyspace_hits") or 4821330)
    metrics["keyspace_misses"] = str(params.get("keyspace_misses") or 982331)


@faults.register("redis_bigkey_block")
def _resolved_bigkey(world: Dict[str, Any]) -> Tuple[bool, str]:
    """大 key 处理掉了吗？

    判据：那个大 key 已经被删掉或改小。
    不是"接口不超时了"——那可能是缓存刚好没被命中。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    if detail.get("bigkey_deleted"):
        return True, "大 key 已处理，阻塞消失"
    return False, "大 key 仍然存在，事件循环还会被它卡住"


# --------------------------------------------------------------------------
# 故障类型：内存打满触发淘汰
# --------------------------------------------------------------------------

@faults.register_injector("redis_memory_pressure")
def _inject_memory_pressure(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"内存打满触发淘汰"落到实例上。

    现象要能互相印证：
      - used_memory 贴着 maxmemory（占比 98% 以上）
      - maxmemory-policy 是 allkeys-lru
      - evicted_keys 在涨：LRU 淘汰最久未使用的 key，但大 key 吃掉大半内存后
        剩余空间装不下工作集，温 key 也被淘汰
      - keyspace_misses 涨得比 hits 快，命中率在塌
      - 有一个 key 的体积大得离谱，而且没有 TTL
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    maxmemory = int(params.get("maxmemory") or 2147483648)
    used = int(params.get("used_memory") or 2109731839)
    hog_name = str(params.get("hog_key") or "report:sku:daily:20261110")
    hog_bytes = int(params.get("hog_bytes") or 1610612736)
    hot_key = str(params.get("hot_key") or "product:1001:detail")
    detail["hog_key"] = hog_name
    detail["hog_bytes"] = hog_bytes
    detail["after_used_memory"] = str(used - hog_bytes)
    detail["keys"] = {
        hog_name: {"type": "set", "ttl": -1, "bytes": hog_bytes,
                   "length": int(params.get("hog_length") or 8400000)},
        hot_key: {"type": "string", "ttl": int(params.get("hot_ttl") or 600),
                  "bytes": 2048, "value": '{"id":1001,"stock":42}'},
    }
    detail["bigkey_name"] = hog_name
    detail["bigkey_type"] = "set"
    detail["bigkey_length"] = int(params.get("hog_length") or 8400000)
    detail["bigkey_bytes"] = hog_bytes
    metrics["maxmemory"] = str(maxmemory)
    metrics["used_memory"] = str(used)
    metrics["used_memory_human"] = _human_bytes(used)
    metrics["maxmemory_policy"] = str(params.get("maxmemory_policy") or "allkeys-lru")
    metrics["evicted_keys"] = str(params.get("evicted_keys") or 18426)
    metrics["keyspace_hits"] = str(params.get("keyspace_hits") or 4821330)
    metrics["keyspace_misses"] = str(params.get("keyspace_misses") or 982331)
    metrics["expired_keys"] = str(params.get("expired_keys") or 1200000)
    metrics["db_size"] = str(params.get("db_size") or 1280000)
    metrics["instantaneous_ops_per_sec"] = str(params.get("ops") or 8421)
    metrics["db0"] = "keys=%s,expires=1200000,avg_ttl=0" % metrics["db_size"]


@faults.register("redis_memory_pressure")
def _resolved_memory_pressure(world: Dict[str, Any]) -> Tuple[bool, str]:
    """内存压力消除了吗？

    判据：吃掉内存的那个无界 key 没了，used_memory 掉回 maxmemory 的八成以下。
    加内存只是把上限往后推；清空缓存会把热数据一起清掉；
    改成 noeviction 则会直接报 OOM 让写请求失败。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    metrics = svc.get("metrics") or {}
    hog = str(detail.get("hog_key") or "")
    keys = detail.get("keys") or {}
    if hog and hog in keys:
        return False, "吃掉内存的那个 key 仍然存在，它还会继续涨"
    maxmemory = int(metrics.get("maxmemory") or 2147483648)
    used = int(metrics.get("used_memory") or 0)
    if used > maxmemory * 0.8:
        return False, "内存水位仍在上限的 %.0f%%（%d / %d）" % (
            100.0 * used / maxmemory, used, maxmemory)
    return True, "内存水位回落到上限的 %.0f%%（%d / %d）" % (
        100.0 * used / maxmemory, used, maxmemory)


# --------------------------------------------------------------------------
# 故障类型：连接数打满
# --------------------------------------------------------------------------

@faults.register_injector("redis_client_limit")
def _inject_client_limit(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"连接数打满"落到实例上。

    现象要能互相印证：
      - connected_clients 撞到 maxclients
      - rejected_connections 在涨（新的连接被拒绝）
      - CLIENT LIST 里大量连接来自同一个账号，age 大得离谱——
        建了连接不归还，就是泄漏
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    maxclients = int(params.get("maxclients") or 10000)
    leak_user = str(params.get("leak_user") or "app-cache")
    leak_count = int(params.get("leak_count") or 8000)
    healthy_user = str(params.get("healthy_user") or "app")
    healthy_count = int(params.get("healthy_count") or 2000)
    leak_age = int(params.get("leak_age") or 86400)
    sample: List[Dict[str, Any]] = []
    conn_id = 4102
    for i in range(14):
        sample.append({"id": conn_id + i, "addr": "10.20.3.17:%d" % (61000 + i),
                       "laddr": "10.20.3.9:6379", "fd": 8, "age": leak_age,
                       "idle": leak_age, "flags": "N", "db": 0, "cmd": "client",
                       "user": leak_user})
    for i in range(6):
        sample.append({"id": conn_id + 100 + i, "addr": "10.20.3.11:%d" % (52000 + i),
                       "laddr": "10.20.3.9:6379", "fd": 8, "age": 300 + i * 7,
                       "idle": 12 + i, "flags": "N", "db": 0, "cmd": "client",
                       "user": healthy_user})
    detail["clients"] = {"total": leak_count + healthy_count,
                          "by_user": {leak_user: leak_count,
                                      healthy_user: healthy_count},
                          "sample": sample}
    detail["leak_user"] = leak_user
    detail["after_clients"] = str(healthy_count)
    metrics["maxclients"] = str(maxclients)
    metrics["connected_clients"] = str(leak_count + healthy_count)
    metrics["blocked_clients"] = str(params.get("blocked_clients") or 0)
    metrics["rejected_connections"] = str(params.get("rejected_connections") or 231)
    metrics["total_connections_received"] = str(
        params.get("total_connections_received") or 88231)
    metrics["instantaneous_ops_per_sec"] = str(params.get("ops") or 12)
    metrics["recovered_ops"] = str(params.get("recovered_ops") or 8421)


@faults.register("redis_client_limit")
def _resolved_client_limit(world: Dict[str, Any]) -> Tuple[bool, str]:
    """连接数打满的成因消除了吗？

    判据：泄漏的那批连接已经不在了，连接数回到 maxclients 以下。
    调大 maxclients 只是把撞墙的时间往后推。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    metrics = svc.get("metrics") or {}
    clients = detail.get("clients") or {}
    leak_user = str(detail.get("leak_user") or "")
    by_user = clients.get("by_user") or {}
    if leak_user and int(by_user.get(leak_user) or 0) > 0:
        return False, "泄漏的连接还在（%d 条），连接数仍然顶在上限上" % int(
            by_user.get(leak_user) or 0)
    maxclients = int(metrics.get("maxclients") or 10000)
    connected = int(metrics.get("connected_clients") or 0)
    if connected >= maxclients:
        return False, "连接数 %d 仍然不小于 maxclients=%d" % (connected, maxclients)
    return True, "泄漏的连接已清理，连接数回落到 %d / %d" % (connected, maxclients)


# --------------------------------------------------------------------------
# 故障类型：缓存击穿
# --------------------------------------------------------------------------

@faults.register_injector("redis_cache_stampede")
def _inject_cache_stampede(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"缓存击穿"落到实例上。

    现象要能互相印证：
      - 热点 key 查不到（过期了），而且没有重建
      - keyspace_misses 涨得飞快
      - 数据库那一侧连接数暴涨，而且 Processlist 里全是同一条 SQL
        ——那正是热点 key 的回源请求
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    hot_key = str(params.get("hot_key") or "product:1001:detail")
    hot_ttl = int(params.get("hot_ttl") or 600)
    db_name = str(params.get("db_service") or "mysql-order-01")
    detail["hot_key"] = hot_key
    detail["hot_ttl"] = hot_ttl
    detail["db_service"] = db_name
    detail["db_after_connected"] = str(params.get("db_after_connected") or 62)
    detail["db_after_running"] = str(params.get("db_after_running") or 8)
    detail["keys"] = {
        "user:1001:profile": {"type": "string", "ttl": 300, "bytes": 1024},
    }
    metrics["maxmemory"] = str(params.get("maxmemory") or 1073741824)
    metrics["used_memory"] = str(params.get("used_memory") or 1073741824)
    metrics["used_memory_human"] = _human_bytes(int(metrics["used_memory"]))
    metrics["maxmemory_policy"] = str(params.get("maxmemory_policy") or "allkeys-lru")
    metrics["evicted_keys"] = str(params.get("evicted_keys") or 0)
    metrics["keyspace_hits"] = str(params.get("keyspace_hits") or 4821330)
    metrics["keyspace_misses"] = str(params.get("keyspace_misses") or 982331)
    metrics["instantaneous_ops_per_sec"] = str(params.get("ops") or 8421)
    metrics["db_size"] = str(params.get("db_size") or 1279998)

    # 数据库那一侧：回源请求把连接池打满了
    db = (world.get("services") or {}).get(db_name)
    if db:
        db_metrics = db.setdefault("metrics", {})
        db_detail = db.setdefault("detail", {})
        db_metrics["threads_connected"] = str(params.get("db_connected") or 148)
        db_metrics["threads_running"] = str(params.get("db_running") or 96)
        db_metrics["max_connections"] = str(params.get("db_max_connections") or 150)
        db_metrics["aborted_connects"] = str(params.get("db_aborted") or 321)
        db_metrics["slow_queries"] = str(params.get("db_slow") or 982)
        db_detail["processlist"] = [
            {"id": 6001 + i, "command": "Query", "time": 1 + i % 9,
             "state": "Sending data",
             "info": "SELECT * FROM products WHERE id = 1001",
             "user": "order_app", "host": "10.20.3.1%d:%d" % (i % 3, 52330 + i)}
            for i in range(30)
        ]


@faults.register("redis_cache_stampede")
def _resolved_cache_stampede(world: Dict[str, Any]) -> Tuple[bool, str]:
    """缓存击穿的成因消除了吗？

    判据两件事：
      1) 热点 key 重新存在，并且带上了 TTL（不是永不过期，也不是随手写个 0）；
      2) 数据库那一侧的连接数回落到正常水位——回源请求不再成群结队地打过去。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    metrics = svc.get("metrics") or {}
    hot_key = str(detail.get("hot_key") or "")
    hot_ttl = int(detail.get("hot_ttl") or 0)
    keys = detail.get("keys") or {}
    entry = keys.get(hot_key) or {}
    ttl = int(entry.get("ttl", -2))
    if not entry or ttl <= 0:
        return False, "热点 key 还没有被重建（或者重建时没有带上 TTL）"
    db_name = str(detail.get("db_service") or "")
    db = (world.get("services") or {}).get(db_name) or {}
    connected = int((db.get("metrics") or {}).get("threads_connected") or 0)
    if connected > 100:
        return False, "数据库连接数仍然是 %d，回源请求还在成群打过去" % connected
    return True, ("热点 key 已用 %d 秒的 TTL 重建，数据库连接数回落到 %d"
                   % (ttl, connected))
