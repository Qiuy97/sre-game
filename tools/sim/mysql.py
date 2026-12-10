"""MySQL 模拟器。

## 覆盖的排查方向

    慢查询                → EXPLAIN 缺索引 / 索引失效
    锁等待                → 行锁 vs 表锁，长事务持锁
    连接数打满            → 连接池配置与 max_connections 的关系
    主从延迟              → 大事务 / 从库 IO 线程跟不上
    事务未提交            → 隐式提交、autocommit 被关掉
    磁盘写不动            → InnoDB 的 redo log 与 buffer pool

## 判据要落在"成因"上

比如"连接数打满"这一关，成因是"应用侧的连接池把 max_connections 用完了，
而池里的连接大部分是空闲的"——那判据就该是
"空闲连接数降下来了、活跃连接没涨"，而不是"现在不报错了"。

## 输出形态

MySQL 客户端的表格输出是最有信息量的形态之一：

    mysql> SHOW FULL PROCESSLIST;
    +-----+-----------------+-----------+------+-----------------+
    | Id  | Command         | Time     | State | Info            |
    +-----+-----------------+-----------+------+-----------------+
    |  41 | Query           |     312 | Sending data | SELECT ... FROM orders |
    +-----+-----------------+-----------+------+-----------------+

判别力全在字段上：`Time` 告诉你卡了多久，`State` 告诉你卡在哪一步，
`Info` 告诉你在跑什么 SQL。三者要能互相印证。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class MySQLSystem:
    """MySQL 客户端相关的命令。"""

    name = "mysql"

    COMMANDS = ("mysql", "mysqldump", "mysqladmin")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd in ("mysql", "mysqldump", "mysqladmin"):
            return True
        # 裸 SQL 也归它：mysql> SELECT ... 这种
        if cmd.upper() in ("SELECT", "SHOW", "EXPLAIN", "DESC", "USE", "SET"):
            return True
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        if cmd == "mysql":
            return self._mysql(argv, world)
        if cmd == "mysqldump":
            return ("-- dump\n", "", 0)
        if cmd == "mysqladmin":
            return ("mysqld is alive\n", "", 0)
        return self._sql(argv, world)

    # -- 目标实例 ----------------------------------------------------
    def _instance(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        services = world.get("services", {})
        target = str((world.get("fault") or {}).get("target") or "")
        # 显式指定：mysql -h mysql-order-01
        for i, arg in enumerate(argv):
            if arg in ("-h", "--host") and i + 1 < len(argv):
                name = argv[i + 1]
                if name in services:
                    return services[name]
        if target and target in services:
            return services[target]
        for name in sorted(services):
            if services[name].get("kind") == "mysql":
                return services[name]
        for name in sorted(services):
            return services[name]
        return {}

    # -- mysql 客户端 ------------------------------------------------
    def _mysql(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """执行一条 SQL。

        真实 mysql 客户端的参数很多（-e "SQL" 是最常用的），
        这里支持 -e / --execute 与直接跟 SQL 两种形态。
        """
        sql = ""
        for i, arg in enumerate(argv):
            if arg in ("-e", "--execute") and i + 1 < len(argv):
                sql = argv[i + 1]
                break
        if not sql:
            rest = [a for a in argv[1:] if not a.startswith("-")]
            # 跳过 -h/-u 之类的参数值
            skip = False
            for a in argv[1:]:
                if skip:
                    skip = False
                    continue
                if a in ("-h", "--host", "-u", "--user", "-p", "--password", "-P"):
                    skip = True
                    continue
                if a.startswith("-"):
                    continue
                sql = a
                break
        if not sql:
            return ("mysql: 缺少 SQL\n", "", 1)
        return self._sql(sql.split(), world)

    def _sql(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        sql = " ".join(argv).strip()
        upper = sql.upper()
        inst = self._instance(argv, world)
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}

        if upper.startswith("SHOW FULL PROCESSLIST") or upper.startswith("SHOW PROCESSLIST"):
            return self._processlist(inst), "", 0
        if upper.startswith("SHOW GLOBAL STATUS") or upper.startswith("SHOW STATUS"):
            return self._status(inst), "", 0
        if upper.startswith("SHOW VARIABLES") or upper.startswith("SHOW GLOBAL VARIABLES"):
            return self._variables(inst), "", 0
        if upper.startswith("SHOW ENGINE INNODB STATUS"):
            return self._innodb_status(inst), "", 0
        if upper.startswith("SHOW REPLICA STATUS") or upper.startswith("SHOW SLAVE STATUS"):
            return self._replica_status(inst), "", 0
        if upper.startswith("SHOW PROCESSLIST"):
            return self._processlist(inst), "", 0
        if upper.startswith("EXPLAIN"):
            return self._explain(inst, sql), "", 0
        if upper.startswith("SELECT"):
            return self._select(inst, sql), "", 0
        if upper.startswith("SHOW DATABASES"):
            return ("+--------------------+\n"
                    "| Database           |\n"
                    "+--------------------+\n"
                    "| ecommerce          |\n"
                    "| information_schema |\n"
                    "| mysql              |\n"
                    "+--------------------+\n"), "", 0
        if upper.startswith("KILL"):
            return self._kill(inst, world, sql), "", 0
        if upper.startswith("FLUSH"):
            return self._flush(inst, world, sql), "", 0
        if upper.startswith("SET"):
            return ("Query OK, 0 rows affected (0.00 sec)\n", "", 0)
        return ("ERROR 1064 (42000): You have an error in your SQL syntax\n", "", 1)

    # -- 各条 SQL 的输出 ----------------------------------------------
    def _processlist(self, inst: Dict[str, Any]) -> str:
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        rows = list(detail.get("processlist") or [])
        if not rows:
            rows = [
                {"id": 18, "command": "Sleep", "time": 312, "state": "",
                 "info": None},
                {"id": 41, "command": "Query", "time": 287, "state": "Sending data",
                 "info": "SELECT * FROM orders WHERE status = 'PAID' "
                         "ORDER BY created_at DESC LIMIT 200"},
            ]
        lines = ["+-----+-----------------+-------+------+---------+---------------------+",
                 "| Id  | Command         | Time  | State | Info            |",
                 "+-----+-----------------+-------+------+---------+---------------------+"]
        for row in rows:
            info = row.get("info") or ""
            lines.append("| %3d | %-15s | %5d | %-4s | %-19s |"
                         % (row.get("id", 0), row.get("command", ""),
                            row.get("time", 0), row.get("state", ""),
                            (info[:19] + "...") if len(info) > 19 else info))
        lines.append("+-----+-----------------+-------+------+---------+---------------------+")
        lines.append("Threads_connected: %s   Threads_running: %s"
                     % (metrics.get("threads_connected", "42"),
                        metrics.get("threads_running", "1")))
        return "\n".join(lines)

    def _status(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        pairs = [
            ("Threads_connected", metrics.get("threads_connected", "42")),
            ("Threads_running", metrics.get("threads_running", "1")),
            ("Max_used_connections", metrics.get("max_used_connections", "150")),
            ("Aborted_connects", metrics.get("aborted_connects", "0")),
            ("Slow_queries", metrics.get("slow_queries", "1284")),
            ("Innodb_buffer_pool_reads", metrics.get("innodb_buffer_pool_reads", "98211")),
            ("Innodb_row_lock_waits", metrics.get("innodb_row_lock_waits", "37")),
            ("Innodb_row_lock_time", metrics.get("innodb_row_lock_time", "91204")),
            ("Created_tmp_disk_tables", metrics.get("created_tmp_disk_tables", "22014")),
            ("Seconds_Behind_Master", metrics.get("seconds_behind_master", "0")),
            ("Active_transactions", metrics.get("active_transactions", "2")),
            ("Com_kill", metrics.get("com_kill", "0")),
            ("Com_kill_query", metrics.get("com_kill_query", "0")),
            ("Com_flush", metrics.get("com_flush", "0")),
        ]
        # 真实的 SHOW GLOBAL STATUS 就是 key:value 的形式（不带 LIKE 时）。
        # 这里保持一致，断言才能写成 "contains:变量名:值" 这种可读的形式。
        return "\n".join("%s:%s" % (name, value) for name, value in pairs)

    def _variables(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        pairs = [
            ("max_connections", metrics.get("max_connections", "150")),
            ("innodb_buffer_pool_size", metrics.get("innodb_buffer_pool_size", "134217728")),
            ("innodb_log_file_size", metrics.get("innodb_log_file_size", "50331648")),
            ("slow_query_log", metrics.get("slow_query_log", "ON")),
            ("long_query_time", metrics.get("long_query_time", "1")),
            ("autocommit", metrics.get("autocommit", "ON")),
            ("transaction_isolation", metrics.get("transaction_isolation", "REPEATABLE-READ")),
        ]
        # 真实的 SHOW VARIABLES 也是 key:value 的形式。
        return "\n".join("%s:%s" % (name, value) for name, value in pairs)

    def _innodb_status(self, inst: Dict[str, Any]) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        lines = ["=====================================",
                 "2026-11-10 03:12:44 INNODB MONITOR OUTPUT",
                 "=====================================",
                 "--- TRANSACTION ---",
                 "TRANSACTION 4213, ACTIVE 312 sec starting index read",
                 "mysql tables in use 1, locked 1",
                 "LOCK WAIT 5 lock struct(s), heap size 1136, row size 16",
                 "--- LOCKS ---",
                 "RECORD LOCKS space id 5 page no 3 len 1024",
                 "Record lock, heap no 12 PHYSICAL RECORD: n_fields 8; "
                 "lock mode S; locks rec but not gap; index order id; "
                 "trx id 4213 lock_mode X locks held but not waiting",
                 "RECORD LOCKS space id 5 page no 3 len 1024",
                 "Record lock, heap no 45 PHYSICAL RECORD: n_fields 8; "
                 "lock mode X; locks rec but not gap; index order id; "
                 "trx id 4188 lock_mode X locks held but not waiting",
                 "--- TRANSACTION ---",
                 "TRANSACTION 4188, ACTIVE 1204 sec",
                 "mysql tables in use 1, locked 1",
                 "2 lock struct(s), heap size 1136, row size 16",
                 "---",
                 "Thread id: 41, Schema: ecommerce",
                 "Statistics: Queries executed: 88231",
                 ""]
        if detail.get("innodb_tail"):
            lines.append(detail["innodb_tail"])
        return "\n".join(lines)

    def _replica_status(self, inst: Dict[str, Any]) -> Tuple[str, str, int]:
        metrics = inst.get("metrics") or {}
        lag = metrics.get("seconds_behind_master", "0")
        relay = metrics.get("relay_log_space", "0")
        return ("+---------------------------+------------+\n"
                "| Source_Replica_Server_Id | %s          |\n"
                "| Replica_IO_Running        | Yes        |\n"
                "| Replica_SQL_Running       | Yes        |\n"
                "| Seconds_Behind_Source     | %s          |\n"
                "| Exec_Master_Log_Pos       | 102938441  |\n"
                "| Relay_Log_Pos             | 102938441  |\n"
                "+---------------------------+------------+\n"
                % (metrics.get("server_id", "2"), lag)), "", 0

    def _explain(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        plan = detail.get("explain")
        if plan:
            return plan, "", 0
        # 没有索引的典型计划：全表扫描
        return ("+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "| id | select_type | table | partitions | type | possible_keys | key     | rows  |\n"
                "+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "|  1 | SIMPLE      | orders | NULL       | ALL  | NULL          | NULL    | 842913 |\n"
                "+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "EXPLAIN\n"), "", 0

    def _select(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        result = detail.get("select_result")
        if result:
            return result, "", 0
        return ("+----+\n"
                "| id |\n"
                "+----+\n"
                "|  1 |\n"
                "+----+\n"), "", 0

    def _kill(self, inst: Dict[str, Any], world: Dict[str, Any], sql: str) -> str:
        """KILL 与 KILL QUERY 是两件不同的事。

        KILL <id>         断开连接，事务回滚，**锁被释放**。
        KILL QUERY <id>   只取消当前语句，**事务还开着，锁还在**。

        真实事故里分不清这两者的代价很大：只取消语句看起来"不报错了"，
        但事务没提交、锁没释放，下一个查询照样等。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        only_query = " query " in (" " + sql.lower() + " ")
        digits = "".join(ch for ch in sql if ch.isdigit())
        rows = list(detail.get("processlist") or [])
        for row in rows:
            if str(row.get("id")) == digits:
                if only_query:
                    detail.setdefault("killed_queries", []).append(row.get("id"))
                    row["state"] = "Query terminated"
                    row["info"] = None
                    metrics["com_kill_query"] = str(
                        int(metrics.get("com_kill_query") or 0) + 1)
                else:
                    detail.setdefault("killed", []).append(row.get("id"))
                    detail["processlist"] = [r for r in rows
                                            if str(r.get("id")) != digits]
                    metrics["com_kill"] = str(
                        int(metrics.get("com_kill") or 0) + 1)
                    metrics["active_transactions"] = "1"
                    metrics["innodb_row_lock_waits"] = "0"
                    metrics["innodb_row_lock_time"] = "0"
                inst["detail"] = detail
                inst["metrics"] = metrics
                sim_state.save_world(world)
                return ""
        return "ERROR 1094 (HY000): Unknown thread id: %s\n" % digits

    def _flush(self, inst: Dict[str, Any], world: Dict[str, Any], sql: str) -> str:
        """FLUSH TABLES：刷新表缓存。

        它**不释放行锁**——这是这一关最容易踩的坑：
        重得像在"解决"问题，实际上什么都没变。
        """
        detail = inst.setdefault("detail", {})
        metrics = inst.setdefault("metrics", {})
        metrics["com_flush"] = str(int(metrics.get("com_flush") or 0) + 1)
        inst["detail"] = detail
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ""


# --------------------------------------------------------------------------
# 故障类型：长事务持锁
# --------------------------------------------------------------------------

@faults.register_injector("mysql_lock_wait")
def _inject_lock_wait(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"长事务持锁"落到实例上。

    现象要能互相印证：
      - processlist 里有一个 ACTIVE 很久的事务（持锁者）
      - 还有一个在等锁的查询
      - Innodb status 里能看到两把锁的等待关系
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    holder = int(params.get("holder_id") or 4188)
    waiter = int(params.get("waiter_id") or 4189)
    holder_seconds = int(params.get("holder_seconds") or 1204)
    waiter_seconds = int(params.get("waiter_seconds") or 287)
    sql = str(params.get("sql")
              or "SELECT * FROM orders WHERE status = 'PAID' "
                 "ORDER BY created_at DESC LIMIT 200")
    detail["processlist"] = [
        {"id": holder, "command": "Query", "time": holder_seconds,
         "state": "Sending data",
         "info": "UPDATE orders SET settle_status = 'SETTLED' "
                 "WHERE batch_no = 'B20261110'"},
        {"id": waiter, "command": "Query", "time": waiter_seconds,
         "state": "Sending data", "info": sql},
    ]
    metrics["innodb_row_lock_waits"] = str(params.get("lock_waits") or 37)
    metrics["innodb_row_lock_time"] = str(params.get("lock_time_ms") or 91204)
    metrics["slow_queries"] = str(params.get("slow_queries") or 1284)


@faults.register("mysql_lock_wait")
def _resolved_lock_wait(world: Dict[str, Any]) -> Tuple[bool, str]:
    """锁等待解除了吗？

    判据：那个持锁的长事务还在不在。
    杀掉它或让它提交，锁就释放了——两者都是正确处置，
    课程里会讲清"提交 vs 回滚"的业务差别。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    killed = detail.get("killed") or []
    holder = int((world.get("fault") or {}).get("params", {}).get("holder_id") or 4188)
    if holder in killed:
        return True, "持锁的长事务已被终止，锁已释放"
    return False, "持锁的长事务仍在运行，锁未释放"
