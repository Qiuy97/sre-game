"""Redis 模拟器。

## 覆盖的排查方向

    大 key 阻塞            → 一个 key 几十 MB，删除或过期都要很久
    内存接近上限          → 触发淘汰，把热数据踢掉
    连接数打满            → maxclients + 客户端连接池
    RDB fork 阻塞         → bgsave 时 copy-on-write 让内存翻倍
    慢命令                → KEYS *、大集合运算

## 输出形态

redis-cli 的输出有两种风格，要分清：

    > redis-cli INFO memory     # 键值对风格，":" 分隔
    > redis-cli --bigkeys       # 表格风格，列是名字/长度/占用

判别力全在字段上：used_memory 与 maxmemory 一比就知道离淘汰还有多远；
SLOWLOG 的 duration 与 command 两列说明是哪条命令慢、慢在哪一步。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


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
                           "TTL", "TYPE", "LLEN", "SMEMBERS", "HLEN"):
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
        if target and target in services:
            return services[target]
        for name in sorted(services):
            if services[name].get("kind") == "redis":
                return services[name]
        for name in sorted(services):
            return services[name]
        return {}

    def _redis_cli(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """redis-cli 的参数形态：子命令跟在 cli 后面。"""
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
        return self._redis_cmd(rest, world)

    def _redis_cmd(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        inst = self._instance(argv, world)
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        sub = argv[0].upper()

        if sub == "INFO":
            section = ""
            for arg in argv[1:]:
                if arg.lower() in ("memory", "clients", "stats", "keyspace",
                                   "persistence", "commandstats", "all"):
                    section = arg.lower()
            return self._info(inst, section), "", 0
        if sub == "DBSIZE":
            return ("%d\n" % int(metrics.get("db_size") or 1280000)), "", 0
        if sub == "CONFIG":
            return self._config(inst, argv), "", 0
        if sub == "SLOWLOG":
            return self._slowlog(inst), "", 0
        if sub == "CLIENT":
            return self._client_list(inst), "", 0
        if sub == "MEMORY":
            return self._memory_usage(inst, argv), "", 0
        if sub == "KEYS":
            # KEYS * 是生产禁用命令，返回很慢也是灾难的信号
            return ("", "ERR unknown command 'KEYS *'\n", 0) if False else \
                ("warning: KEYS is O(N) and blocks the event loop\n"
                 "1) \"user:1001:profile\"\n2) \"user:1002:profile\"\n", "", 0)
        if sub == "TYPE":
            return ("hash\n", "", 0)
        if sub == "TTL":
            return ("-1\n", "", 0)
        if sub == "DEL":
            return ("(integer) 1\n", "", 0)
        if sub == "GET":
            return ("\"{\\\"userId\\\":1001,\\\"level\\\":3}\"\n", "", 0)
        return ("OK\n", "", 0)

    # -- 各条命令的输出 ----------------------------------------------
    def _info(self, inst: Dict[str, Any], section: str) -> str:
        metrics = inst.get("metrics") or {}
        blocks = {
            "memory": [
                ("used_memory", metrics.get("used_memory", "1073741824")),
                ("used_memory_human", metrics.get("used_memory_human", "1.00G")),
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

    def _config(self, inst: Dict[str, Any], argv: List[str]) -> str:
        metrics = inst.get("metrics") or {}
        items = [
            ("maxmemory", metrics.get("maxmemory", "1073741824")),
            ("maxmemory-policy", metrics.get("maxmemory_policy", "noeviction")),
            ("maxclients", metrics.get("maxclients", "10000")),
            ("timeout", metrics.get("timeout", "0")),
            ("appendonly", metrics.get("aof_enabled", "0")),
            ("save", metrics.get("save", "3600 1 300 100 60 10000")),
        ]
        if len(argv) >= 3 and argv[1].upper() == "GET":
            want = argv[2]
            for k, v in items:
                if k.lower() == want.lower():
                    return ('%s\n%s\n' % (k, v))
            return ""
        return "\n".join("%s %s" % (k, v) for k, v in items)

    def _slowlog(self, inst: Dict[str, Any]) -> str:
        detail = inst.get("detail") or {}
        entries = list(detail.get("slowlog") or [])
        if not entries:
            entries = [
                {"id": 1, "time": "1731210000", "duration_us": 812000,
                 "cmd": "DEL bigkey:session:9f2a"},
                {"id": 2, "time": "1731210030", "duration_us": 645000,
                 "cmd": "SMEMBERS wechat:user:followers:8823"},
            ]
        lines = ["1) 1) (integer) %d" % entries[0].get("id", 1),
                 "   2) %s" % entries[0].get("time", "0"),
                 "   3) %d" % entries[0].get("duration_us", 0),
                 "   4) 1) \"%s\"" % entries[0].get("cmd", "")]
        for e in entries[1:]:
            lines.append("2) 1) (integer) %d" % e.get("id", 2))
            lines.append("   2) %s" % e.get("time", "0"))
            lines.append("   3) %d" % e.get("duration_us", 0))
            lines.append("   4) 1) \"%s\"" % e.get("cmd", ""))
        return "\n".join(lines)

    def _client_list(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        count = int(metrics.get("connected_clients") or 10003)
        lines = ["id addr age idle cmd client"]
        for i in range(min(count, 20)):
            lines.append("%d 10.20.3.%d:52310 %d 0 client|list" % (i + 1, 10 + i, 300 + i))
        return "\n".join(lines)

    def _memory_usage(self, inst: Dict[str, Any], argv: List[str]) -> str:
        detail = inst.get("detail") or {}
        key = argv[2] if len(argv) > 2 else ""
        size = int(detail.get("bigkey_bytes") or 52428800)
        if key and detail.get("bigkey_name") and key != detail["bigkey_name"]:
            size = 1024
        return ("(integer) %d\n" % size, "", 0)

    def _bigkeys(self, inst: Dict[str, Any]) -> str:
        detail = inst.get("detail") or {}
        name = str(detail.get("bigkey_name") or "wechat:user:followers:8823")
        size = int(detail.get("bigkey_bytes") or 52428800)
        lines = ["# Biggest keys found so far",
                  "[" + name + "]",
                  "  type: %s" % str(detail.get("bigkey_type") or "hash"),
                  "  length: %d" % int(detail.get("bigkey_length") or 1200000),
                  "  bytes: %d" % size,
                  "",
                  "Key percent overhead is 0.00%",
                  "Average biggest key length is 0 with a length of 0",
                  ""]
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 故障类型：大 key 阻塞
# --------------------------------------------------------------------------

@faults.register_injector("redis_bigkey_block")
def _inject_bigkey(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"大 key 阻塞"落到实例上。

    现象要能互相印证：
      - SLOWLOG 里有一条耗时几百毫秒的 DEL / SMEMBERS
      - MEMORY USAGE 报这个 key 有几十 MB
      - used_memory 贴近 maxmemory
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
    detail["slowlog"] = [
        {"id": 1, "time": "1731210000",
         "duration_us": int(params.get("slowlog_us") or 812000),
         "cmd": "DEL %s" % detail["bigkey_name"]},
    ]
    metrics["used_memory"] = str(int(params.get("used_memory") or 1073741824))
    metrics["maxmemory"] = str(int(params.get("maxmemory") or 1073741824))
    metrics["maxmemory_policy"] = str(params.get("maxmemory_policy") or "noeviction")
    metrics["instantaneous_ops_per_sec"] = "0"
    metrics["db_size"] = str(params.get("db_size") or 1280000)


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
