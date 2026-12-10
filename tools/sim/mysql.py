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

## 这一版新增的能力

    SHOW INDEX FROM <表>     索引清单（判断"条件有没有索引"）
    SHOW CREATE TABLE <表>   建表语句
    SHOW TABLE STATUS        表的行数
    ALTER TABLE ... ADD INDEX 真的建索引，执行计划随之改变
    SET GLOBAL <var> = <值>  真的改配置（所以"调大上限"这种红鲱鱼能被抓住）
    information_schema.processlist  带 USER/HOST 的连接视图
    管道支持                 mysql -N -e "SELECT ..." | mysql
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


def _split_pipeline(argv: List[str]) -> List[List[str]]:
    """按 | 把命令切成若干段。"""
    segments: List[List[str]] = [[]]
    for arg in argv:
        if arg == "|":
            segments.append([])
        else:
            segments[-1].append(arg)
    return [s for s in segments if s]


def _render_table(headers: List[str], rows: List[List[Any]]) -> str:
    """渲染一张对齐的表格。

    真实的 mysql 输出是对齐的，字段宽度由内容决定。
    判据经常写成 `contains:8429133` 这种形式，列错位会让人读错行。
    """
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(str(cell)))
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines = [sep,
             "| " + " | ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers)) + " |",
             sep]
    for row in rows:
        cells = [str(c).ljust(widths[i]) for i, c in enumerate(row)]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append(sep)
    return "\n".join(lines)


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
        if cmd.upper() in ("SELECT", "SHOW", "EXPLAIN", "DESC", "USE", "SET",
                           "ALTER", "KILL", "TRUNCATE"):
            return True
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """执行命令，支持管道。

        管道在这里不是装饰：真实值守里最常用的一条 MySQL 命令就是
        "把 information_schema.processlist 里符合条件的连接生成成 KILL 语句，
        再喂给 mysql 执行"，它是清理泄漏连接的标准手法。
        """
        out = ""
        for seg in _split_pipeline(argv):
            out, err, code = self._handle_segment(seg, world, out)
            if err:
                return out, err, code
        if out and not out.endswith("\n"):
            out += "\n"
        return out, "", 0

    def _handle_segment(self, argv: List[str], world: Dict[str, Any],
                        stdin: str) -> Tuple[str, str, int]:
        cmd = argv[0]
        if cmd == "mysqldump":
            return ("-- dump\n", "", 0)
        if cmd == "mysqladmin":
            return self._mysqladmin(argv, world)
        if cmd == "mysql":
            return self._mysql(argv, world, stdin)
        return self._sql(argv, world)

    # -- 目标实例 ----------------------------------------------------
    def _instance(self, argv: List[str], world: Dict[str, Any]) -> Dict[str, Any]:
        """认出这条命令作用在哪个实例上。

        真实 mysql 客户端用 `-h <主机名>` 指定实例。这里既接受实例名，
        也接受实例所在的主机名（更接近真实用法），
        并且优先落在 kind=mysql 的实例上——这样在 redis 关卡里
        也能用同一条命令去看数据库那一侧的状态。
        """
        services = world.get("services", {})
        target = str((world.get("fault") or {}).get("target") or "")
        for i, arg in enumerate(argv):
            if arg in ("-h", "--host") and i + 1 < len(argv):
                name = argv[i + 1]
                if name in services:
                    return services[name]
                for sname in sorted(services):
                    svc = services[sname]
                    if svc.get("host") == name and svc.get("kind") == "mysql":
                        return svc
                for sname in sorted(services):
                    svc = services[sname]
                    if svc.get("host") == name:
                        return svc
        if target and target in services and services[target].get("kind") == "mysql":
            return services[target]
        for name in sorted(services):
            if services[name].get("kind") == "mysql":
                return services[name]
        if target and target in services:
            return services[target]
        for name in sorted(services):
            return services[name]
        return {}

    # -- mysql 客户端 ------------------------------------------------
    def _mysql(self, argv: List[str], world: Dict[str, Any],
               stdin: str = "") -> Tuple[str, str, int]:
        """执行一条 SQL。

        真实 mysql 客户端的参数很多（-e "SQL" 是最常用的），
        这里支持 -e / --execute 与直接跟 SQL 两种形态，
        也支持 `mysql < script.sql`（从管道里读脚本）。
        """
        sql = ""
        has_sql = False
        for i, arg in enumerate(argv):
            if arg in ("-e", "--execute") and i + 1 < len(argv):
                sql = argv[i + 1]
                has_sql = True
                break
        if not has_sql and stdin.strip():
            # mysql 从 stdin 读脚本：逐条执行
            for stmt in stdin.split(";"):
                stmt = stmt.strip()
                if stmt:
                    self._sql(stmt.split(), world, self._instance(argv, world))
            return ("", "", 0)
        if not has_sql:
            # 跳过 -h/-u 之类的参数值后，第一个剩下的就是 SQL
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
        # 实例要按整条命令来认：-h 指定的实例不能因为 SQL 被拆开就丢掉
        return self._sql(sql.split(), world, self._instance(argv, world))

    def _sql(self, argv: List[str], world: Dict[str, Any],
             inst: Dict[str, Any] = None) -> Tuple[str, str, int]:
        sql = " ".join(argv).strip()
        upper = sql.upper()
        if inst is None:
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
        if upper.startswith("SHOW MASTER STATUS") or upper.startswith("SHOW BINARY LOG STATUS"):
            return self._master_status(inst)
        if upper.startswith("SHOW INDEX FROM") or upper.startswith("SHOW INDEXES FROM") \
                or upper.startswith("SHOW KEYS FROM"):
            return self._show_index(inst, sql)
        if upper.startswith("SHOW CREATE TABLE"):
            return self._show_create_table(inst, sql)
        if upper.startswith("SHOW TABLE STATUS"):
            return self._table_status(inst, sql)
        if upper.startswith("EXPLAIN"):
            return self._explain(inst, sql), "", 0
        if upper.startswith("ALTER TABLE"):
            return self._alter_table(inst, world, sql)
        if upper.startswith("SELECT"):
            if "PROCESSLIST" in upper:
                return self._processlist_query(inst, sql)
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
            return self._set(inst, world, sql)
        if upper.startswith("TRUNCATE"):
            return ("Query OK, 0 rows affected (0.42 sec)\n", "", 0)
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
        headers = ["Id", "User", "Host", "Command", "Time", "State", "Info"]
        body: List[List[Any]] = []
        for row in rows:
            info = str(row.get("info") or "")
            if len(info) > 80:
                info = info[:77] + "..."
            body.append([
                row.get("id", 0), row.get("user", "order_app"),
                row.get("host", "10.20.3.11:52330"), row.get("command", ""),
                row.get("time", 0), row.get("state", ""), info,
            ])
        table = _render_table(headers, body)
        return ("%s\nThreads_connected: %s   Threads_running: %s\n"
                % (table, metrics.get("threads_connected", "42"),
                   metrics.get("threads_running", "1")))

    def _processlist_query(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        """SELECT ... FROM information_schema.processlist。

        两件事：
          1) 列出连接（带 USER / HOST，这是 SHOW FULL PROCESSLIST 之外
             唯一能看到"这条连接是谁的"的视图）；
          2) 如果 SELECT 里用 CONCAT 拼了 'KILL '，就输出可以直接喂给
             mysql 客户端的 KILL 语句——这是清理泄漏连接的标准一行命令。
        """
        detail = inst.get("detail") or {}
        rows = list(detail.get("processlist") or [])
        if not rows:
            rows = [{"id": 18, "command": "Sleep", "time": 312, "state": "",
                     "info": None, "user": "order_app", "host": "10.20.3.11:52330"}]
        wanted = _filter_processlist(rows, sql)
        if "CONCAT" in sql.upper() and "KILL" in sql.upper():
            return ("\n".join("KILL %s;" % row.get("id") for row in wanted) + "\n",
                    "", 0)
        if "COUNT(*)" in sql.upper():
            headers = ["COUNT(*)"]
            body = [[len(wanted)]]
            return (_render_table(headers, body) + "\n", "", 0)
        headers = ["ID", "USER", "HOST", "DB", "COMMAND", "TIME", "STATE", "INFO"]
        body: List[List[Any]] = []
        for row in wanted:
            info = str(row.get("info") or "")
            if len(info) > 60:
                info = info[:57] + "..."
            body.append([
                row.get("id", 0), row.get("user", "order_app"),
                row.get("host", "10.20.3.11:52330"), row.get("db", "ecommerce"),
                row.get("command", ""), row.get("time", 0),
                row.get("state", ""), info,
            ])
        return (_render_table(headers, body) + "\n", "", 0)

    def _status(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        pairs = [
            ("Uptime", metrics.get("uptime", "86400")),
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
            ("Seconds_Behind_Source", metrics.get("seconds_behind_source",
                                                  metrics.get("seconds_behind_master", "0"))),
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
            ("wait_timeout", metrics.get("wait_timeout", "28800")),
            ("max_allowed_packet", metrics.get("max_allowed_packet", "67108864")),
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

    def _replica_status(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        lag = metrics.get("seconds_behind_source",
                          metrics.get("seconds_behind_master", "0"))
        return ("+---------------------------+------------+\n"
                "| Source_Replica_Server_Id | %s          |\n"
                "| Replica_IO_Running        | %s        |\n"
                "| Replica_SQL_Running       | %s        |\n"
                "| Replica_SQL_Running_State | %s   |\n"
                "| Seconds_Behind_Source     | %s          |\n"
                "| Exec_Source_Log_Pos       | 102938441  |\n"
                "| Relay_Log_Pos             | 102938441  |\n"
                "+---------------------------+------------+\n"
                % (metrics.get("server_id", "2"),
                   metrics.get("replica_io_running", "Yes"),
                   metrics.get("replica_sql_running", "Yes"),
                   metrics.get("replica_sql_running_state", "Sending binary log to replica"),
                   lag))

    def _master_status(self, inst: Dict[str, Any]) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        metrics = inst.get("metrics") or {}
        headers = ["File", "Position", "Binlog_Do_DB", "Binlog_Ignore_DB",
                   "Executed_Gtid_Set"]
        body = [[detail.get("binlog_file", "binlog.000042"),
                 metrics.get("binlog_position", "102938441"),
                 detail.get("binlog_do_db", "ecommerce"), "",
                 detail.get("gtid_set", "3e2a1f4c-8821-11ef-9a02-0242ac110002:1-88214")]]
        return (_render_table(headers, body) + "\n", "", 0)

    def _show_index(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        table = detail.get("table") or {}
        indexes = list(table.get("indexes") or detail.get("indexes") or [])
        name = str(table.get("name") or "orders")
        headers = ["Table", "Non_unique", "Key_name", "Seq_in_index", "Column_name",
                   "Collation", "Cardinality", "Sub_part", "Packed", "Null",
                   "Index_type", "Comment", "Index_comment"]
        body: List[List[Any]] = []
        for idx in indexes:
            cols = list(idx.get("cols") or [])
            for i, col in enumerate(cols):
                body.append([
                    name, 0 if idx.get("unique") else 1, idx.get("name", ""),
                    i + 1, col, "A", idx.get("cardinality", 1201), "NULL", "NULL",
                    "YES" if idx.get("nullable", True) else "", "BTREE", "", "",
                ])
        return (_render_table(headers, body) + "\n", "", 0)

    def _show_create_table(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        table = detail.get("table") or {}
        name = str(table.get("name") or "orders")
        columns = list(table.get("columns") or [])
        indexes = list(table.get("indexes") or [])
        lines = ["CREATE TABLE `%s` (" % name]
        for i, col in enumerate(columns):
            cname, ctype = (col if isinstance(col, (list, tuple)) else (col, "varchar(64)"))
            tail = " NOT NULL" if i == 0 else " DEFAULT NULL"
            lines.append("  `%s` %s%s," % (cname, ctype, tail))
        lines.append("  PRIMARY KEY (`%s`)," % (columns[0][0] if columns else "id"))
        for idx in indexes:
            if idx.get("name") == "PRIMARY":
                continue
            cols = ", ".join("`%s`" % c for c in idx.get("cols") or [])
            lines.append("  KEY `%s` (%s)," % (idx.get("name", ""), cols))
        if lines[-1].endswith(","):
            lines[-1] = lines[-1][:-1]
        lines.append(") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;")
        return ("\n".join(lines) + "\n", "", 0)

    def _table_status(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        detail = inst.get("detail") or {}
        table = detail.get("table") or {}
        headers = ["Name", "Engine", "Rows", "Collation", "Data_length",
                   "Index_length", "Create_time", "Update_time"]
        body = [[table.get("name", "orders"), "InnoDB",
                 table.get("rows", 8429133), "utf8mb4_general_ci",
                 table.get("data_length", "2147483648"),
                 table.get("index_length", "268435456"),
                 "2026-09-02 11:04:22", "2026-11-10 03:12:40"]]
        return (_render_table(headers, body) + "\n", "", 0)

    def _explain(self, inst: Dict[str, Any], sql: str) -> str:
        detail = inst.get("detail") or {}
        plan = detail.get("explain")
        if plan:
            return plan
        # 没有索引的典型计划：全表扫描
        return ("+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "| id | select_type | table | partitions | type | possible_keys | key     | rows  |\n"
                "+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "|  1 | SIMPLE      | orders | NULL       | ALL  | NULL          | NULL    | 842913 |\n"
                "+----+-------------+-------+-------------+-------+-------------+---------+-------+\n"
                "EXPLAIN\n")

    def _select(self, inst: Dict[str, Any], sql: str) -> str:
        detail = inst.get("detail") or {}
        result = detail.get("select_result")
        if result:
            return result
        return ("+----+\n"
                "| id |\n"
                "+----+\n"
                "|  1 |\n"
                "+----+\n")

    def _alter_table(self, inst: Dict[str, Any], world: Dict[str, Any],
                     sql: str) -> Tuple[str, str, int]:
        """ALTER TABLE ... ADD INDEX：真的建索引，执行计划随之改变。

        这是"慢查询与缺索引"那一关的修复动作——
        判据是执行计划从 type=ALL 变成走索引，而不是"现在不报错了"。
        """
        detail = inst.setdefault("detail", {})
        table = detail.setdefault("table", {})
        indexes = list(table.get("indexes") or detail.get("indexes") or [])
        m = re.search(r"ADD\s+(UNIQUE\s+)?(INDEX|KEY)\s+`?([A-Za-z0-9_]+)`?\s*\(([^)]*)\)",
                      sql, re.IGNORECASE)
        if not m:
            return ("ERROR 1064 (42000): You have an error in your SQL syntax\n", "", 1)
        name = m.group(3)
        cols = [c.strip().strip("`") for c in m.group(4).split(",") if c.strip()]
        for idx in indexes:
            if idx.get("name") == name:
                return ("ERROR 1061 (42000): Duplicate key name '%s'\n" % name, "", 1)
        indexes.append({"name": name, "unique": bool(m.group(1)),
                        "cols": cols, "cardinality": 128})
        table["indexes"] = indexes
        detail["indexes"] = indexes
        # 索引建好之后，之前那条全表扫描的语句有了新计划
        fixed = detail.get("explain_plan_fixed")
        if fixed:
            detail["explain"] = fixed
        # 正在跑的那条语句会按旧计划跑完；跑完之后同样的 SQL 就是毫秒级了
        slow_id = str(detail.get("slow_query_id") or "")
        if slow_id:
            detail["processlist"] = [r for r in (detail.get("processlist") or [])
                                     if str(r.get("id")) != slow_id]
        inst["detail"] = detail
        sim_state.save_world(world)
        return ("Query OK, 0 rows affected (2.71 sec)\n", "", 0)

    def _set(self, inst: Dict[str, Any], world: Dict[str, Any],
             sql: str) -> Tuple[str, str, int]:
        """SET GLOBAL <var> = <值>：真的改配置。

        改配置本身不是错，但拿它当"修复"就会掩盖成因，
        所以必须让 SHOW VARIABLES 立刻反映新值，红线检查才抓得住。
        """
        metrics = inst.setdefault("metrics", {})
        m = re.search(r"SET\s+(GLOBAL\s+|SESSION\s+)?([A-Za-z0-9_]+)\s*=\s*([^\s;]+)",
                      sql, re.IGNORECASE)
        if not m:
            return ("Query OK, 0 rows affected (0.00 sec)\n", "", 0)
        scope = (m.group(1) or "").strip().upper()
        var = m.group(2).lower()
        value = m.group(3).strip("'\"")
        if scope == "SESSION":
            return ("Query OK, 0 rows affected (0.00 sec)\n", "", 0)
        metrics[var] = value
        inst["metrics"] = metrics
        sim_state.save_world(world)
        return ("Query OK, 0 rows affected (0.00 sec)\n", "", 0)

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
                    connected = int(metrics.get("threads_connected") or 1)
                    metrics["threads_connected"] = str(max(0, connected - 1))
                    # 主库上的大事务被终止：从库立刻追平，主库的负载也落回去
                    big_tx = str(detail.get("big_tx_id") or "")
                    if big_tx and big_tx == digits:
                        metrics["threads_running"] = str(
                            detail.get("after_running") or "3")
                        detail["innodb_tail"] = ""
                    _clear_replica_lag(world, inst)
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

    # -- mysqladmin ---------------------------------------------------
    def _mysqladmin(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """mysqladmin [-h host] <子命令>。

        子命令前面可能带 -h/-u/-p 这些选项和它们的值，
        所以不能直接取 argv[1]——那会把 "-h" 当成子命令。
        """
        sub = ""
        skip = False
        for arg in argv[1:]:
            if skip:
                skip = False
                continue
            if arg in ("-h", "--host", "-P", "--port", "-u", "--user",
                       "-p", "--password", "--socket"):
                skip = True
                continue
            if arg.startswith("-"):
                continue
            sub = arg.lower()
            break
        inst = self._instance(argv, world)
        metrics = inst.get("metrics") or {}
        if sub == "ping":
            return ("mysqld is alive\n", "", 0)
        if sub == "status":
            return ("Uptime: %s  Threads: %s  Questions: %s  Slow queries: %s  "
                    "Opens: %s  Open tables: %s  Queries per second avg: %s\n"
                    % (metrics.get("uptime", "86400"),
                       metrics.get("threads_connected", "42"),
                       metrics.get("questions", "88231"),
                       metrics.get("slow_queries", "1284"),
                       metrics.get("aborted_connects", "231"),
                       metrics.get("open_tables", "512"),
                       metrics.get("qps", "12.3")), "", 0)
        if sub == "processlist":
            return self._processlist(inst), "", 0
        if sub == "variables":
            return self._variables(inst), "", 0
        if sub in ("shutdown", "restart"):
            # 重启实例：Uptime 归零。重启从库救不了主从延迟，
            # 所以这一关用 Uptime 把它当成"没做的事"记下来。
            detail = inst.setdefault("detail", {})
            metrics = inst.setdefault("metrics", {})
            detail["restarts"] = int(detail.get("restarts") or 0) + 1
            detail["instance_state"] = "running" if sub == "restart" else "shutdown"
            metrics["uptime"] = "12" if sub == "restart" else "0"
            inst["detail"] = detail
            inst["metrics"] = metrics
            sim_state.save_world(world)
            return ("", "", 0)
        return ("mysqld is alive\n", "", 0)


def _clear_replica_lag(world: Dict[str, Any], inst: Dict[str, Any]) -> None:
    """主库上的事务被终止后，挂在它下面的从库不再等它。

    复制是串行的：主库那个大事务没提交，从库的 SQL 线程就卡在等 COMMIT。
    事务一终止（回滚），从库立刻追平。
    """
    name = str(inst.get("name") or "")
    for svc in (world.get("services") or {}).values():
        detail = svc.get("detail") or {}
        if detail.get("replica_of") == name:
            metrics = svc.setdefault("metrics", {})
            metrics["seconds_behind_source"] = "0"
            metrics["seconds_behind_master"] = "0"
            metrics["replica_sql_running_state"] = "Waiting for enough relay log"
            svc["metrics"] = metrics


def _filter_processlist(rows: List[Dict[str, Any]], sql: str) -> List[Dict[str, Any]]:
    """按 WHERE 条件过滤 information_schema.processlist 的结果。

    只支持真实运维里最常写的那几类条件：
        command = 'Sleep'      time > 600      host LIKE '10.20.3.17%'
    """
    upper = sql.upper()
    out = list(rows)
    m = re.search(r"COMMAND\s*=\s*'([A-Za-z]+)'", upper)
    if m:
        want = m.group(1).lower()
        out = [r for r in out if str(r.get("command", "")).lower() == want]
    m = re.search(r"TIME\s*>\s*(\d+)", upper)
    if m:
        floor = int(m.group(1))
        out = [r for r in out if int(r.get("time") or 0) > floor]
    m = re.search(r"HOST\s+LIKE\s+'([^']*)'", upper)
    if m:
        pattern = m.group(1).lower().replace("%", "")
        out = [r for r in out if str(r.get("host", "")).lower().startswith(pattern)]
    if "ORDER BY TIME DESC" in upper:
        out = sorted(out, key=lambda r: int(r.get("time") or 0), reverse=True)
    m = re.search(r"LIMIT\s+(\d+)", upper)
    if m:
        out = out[:int(m.group(1))]
    return out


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


# --------------------------------------------------------------------------
# 故障类型：慢查询与缺索引
# --------------------------------------------------------------------------

@faults.register_injector("mysql_slow_query")
def _inject_slow_query(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"一条查询没有索引、跑成全表扫描"落到实例上。

    现象要能互相印证：
      - 慢查询计数在涨
      - Processlist 里有一条跑了几十秒的 SELECT
      - EXPLAIN 显示 type=ALL、possible_keys=NULL、rows 很大
      - 表上只有 PRIMARY 和另一个无关的索引
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    rows = int(params.get("table_rows") or 8429133)
    fix_index = str(params.get("fix_index") or "idx_seller_created")
    sql = str(params.get("sql") or
               "SELECT id, order_no, seller_id, created_at FROM orders "
               "WHERE seller_id = 8823 AND created_at > '2026-11-01' "
               "ORDER BY created_at DESC LIMIT 200")
    indexes = [
        {"name": "PRIMARY", "unique": True, "cols": ["id"], "cardinality": rows},
        {"name": "idx_created_at", "unique": False, "cols": ["created_at"],
         "cardinality": 1201},
    ]
    detail["table"] = {
        "name": "orders",
        "rows": rows,
        "columns": [("id", "bigint(20) unsigned NOT NULL AUTO_INCREMENT"),
                    ("order_no", "varchar(32) NOT NULL"),
                    ("seller_id", "bigint(20) unsigned NOT NULL"),
                    ("created_at", "datetime NOT NULL"),
                    ("status", "varchar(16) NOT NULL DEFAULT 'PAID'")],
        "indexes": indexes,
    }
    detail["indexes"] = indexes
    detail["fix_index"] = fix_index
    detail["slow_sql"] = sql
    detail["slow_query_id"] = str(int(params.get("query_id") or 5233))
    detail["explain_plan"] = _explain_plan_all(rows)
    detail["explain_plan_fixed"] = _explain_plan_ref(fix_index)
    detail["explain"] = detail["explain_plan"]
    detail["processlist"] = [
        {"id": int(params.get("query_id") or 5233), "command": "Query",
         "time": int(params.get("query_seconds") or 43), "state": "Sending data",
         "info": sql, "user": "order_app", "host": "10.20.3.11:52330"},
    ]
    metrics["slow_queries"] = str(params.get("slow_queries") or 1284)
    metrics["innodb_row_lock_waits"] = "0"
    metrics["innodb_buffer_pool_reads"] = str(params.get("buffer_pool_reads") or 98211)
    metrics["threads_connected"] = str(params.get("threads_connected") or 96)
    metrics["threads_running"] = str(params.get("threads_running") or 4)
    metrics["long_query_time"] = "1"
    metrics["slow_query_log"] = "ON"


def _explain_plan_all(rows: int) -> str:
    headers = ["id", "select_type", "table", "partitions", "type", "possible_keys",
               "key", "rows", "filtered", "Extra"]
    body = [["1", "SIMPLE", "orders", "NULL", "ALL", "NULL", "NULL", rows,
             "100.00", "Using where"]]
    return _render_table(headers, body) + "\n"


def _explain_plan_ref(index: str) -> str:
    headers = ["id", "select_type", "table", "partitions", "type", "possible_keys",
               "key", "rows", "filtered", "Extra"]
    body = [["1", "SIMPLE", "orders", "NULL", "ref", index, index, "128",
             "100.00", "Using index condition"]]
    return _render_table(headers, body) + "\n"


@faults.register("mysql_slow_query")
def _resolved_slow_query(world: Dict[str, Any]) -> Tuple[bool, str]:
    """慢查询的成因消除了吗？

    判据：查询条件上的索引建好了——执行计划不再是全表扫描。
    不是"现在不报错了"（那条 SQL 可能只是还没被再次执行）。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    table = detail.get("table") or {}
    indexes = [str(i.get("name")) for i in (table.get("indexes") or [])]
    fix_index = str(detail.get("fix_index") or "")
    if fix_index and fix_index in indexes:
        return True, "查询条件上的索引 %s 已建立，执行计划不再全表扫描" % fix_index
    return False, "查询条件仍然没有索引，这条 SQL 还在全表扫描"


# --------------------------------------------------------------------------
# 故障类型：连接数打满
# --------------------------------------------------------------------------

@faults.register_injector("mysql_connection_exhausted")
def _inject_connection_exhausted(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"连接数打满"落到实例上。

    现象要能互相印证：
      - Threads_connected 撞到 max_connections
      - Aborted_connects 在涨（新的连接请求被拒绝）
      - 绝大多数连接是 Sleep，且有一批来自同一个客户端、空闲了���小时
        ——那是应用侧泄漏出来的空闲连接
    """
    params = fault.get("params") or {}
    svc = world.get("services", {}).get(str(fault.get("target") or ""))
    if not svc:
        return
    detail = svc.setdefault("detail", {})
    metrics = svc.setdefault("metrics", {})
    max_conn = int(params.get("max_connections") or 150)
    healthy_hosts = list(params.get("healthy_hosts") or
                          ["10.20.3.11", "10.20.3.12", "10.20.3.13"])
    healthy_each = int(params.get("healthy_each") or 46)
    leak_host = str(params.get("leak_host") or "10.20.3.17")
    leak_count = int(params.get("leak_count") or 12)
    leak_time = int(params.get("leak_time") or 7200)
    rows: List[Dict[str, Any]] = []
    conn_id = 4001
    for host in healthy_hosts:
        for i in range(healthy_each):
            rows.append({"id": conn_id, "command": "Sleep", "time": 5 + i * 3,
                         "state": "", "info": None, "user": "order_app",
                         "host": "%s:%d" % (host, 52000 + i)})
            conn_id += 1
    leak_ids: List[int] = []
    for i in range(leak_count):
        leak_ids.append(conn_id)
        rows.append({"id": conn_id, "command": "Sleep", "time": leak_time + i * 37,
                     "state": "", "info": None, "user": "order_app",
                     "host": "%s:%d" % (leak_host, 61000 + i)})
        conn_id += 1
    detail["processlist"] = rows
    detail["leak_host"] = leak_host
    detail["leak_ids"] = leak_ids
    metrics["max_connections"] = str(max_conn)
    metrics["threads_connected"] = str(params.get("threads_connected") or max_conn)
    metrics["threads_running"] = str(params.get("threads_running") or 12)
    metrics["max_used_connections"] = str(params.get("max_used_connections") or max_conn)
    metrics["aborted_connects"] = str(params.get("aborted_connects") or 4821)
    metrics["wait_timeout"] = str(params.get("wait_timeout") or 28800)
    metrics["uptime"] = str(params.get("uptime") or 86400)


@faults.register("mysql_connection_exhausted")
def _resolved_connection_exhausted(world: Dict[str, Any]) -> Tuple[bool, str]:
    """连接数打满的成因消除了吗？

    判据：应用侧泄漏出来的那批空闲连接已经不在了，
    并且连接总数掉到 max_connections 以下。
    调大 max_connections 不算——那只是把撞墙的时间往后推。
    """
    svc = faults.target_service(world)
    if not svc:
        return False, "找不到故障对应的实例"
    detail = svc.get("detail") or {}
    metrics = svc.get("metrics") or {}
    leak_host = str(detail.get("leak_host") or "")
    leak_ids = [str(i) for i in (detail.get("leak_ids") or [])]
    alive = {str(r.get("id")) for r in (detail.get("processlist") or [])}
    still = [i for i in leak_ids if i in alive]
    if still:
        return False, "泄漏的空闲连接还在（%d 条），连接数仍然顶在上限上" % len(still)
    max_conn = int(metrics.get("max_connections") or 150)
    connected = int(metrics.get("threads_connected") or 0)
    if connected >= max_conn:
        return False, "连接数 %d 仍然不小于 max_connections=%d" % (connected, max_conn)
    return True, "泄漏的空闲连接已清理，连接数回落到 %d / %d" % (connected, max_conn)


# --------------------------------------------------------------------------
# 故障类型：主从延迟
# --------------------------------------------------------------------------

@faults.register_injector("mysql_replication_lag")
def _inject_replication_lag(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"主从延迟"落到实例上。

    现象要能互相印证：
      - 从库 Seconds_Behind_Source 很大，而且还在涨
      - 从库的 SQL 线程是 running 的（不是断了，是在等大事务提交）
      - 主库上有一个跑了很久的大事务（批量 DELETE）
      - 主库的 binlog 一直在写（所以从库有大量事件要回放）
    """
    params = fault.get("params") or {}
    services = world.get("services", {})
    primary_name = str(params.get("primary") or "mysql-order-primary")
    replica_name = str(params.get("replica") or "mysql-order-replica")
    primary = services.get(primary_name)
    replica = services.get(replica_name)
    if not primary or not replica:
        return
    tx_id = int(params.get("tx_id") or 4120)
    tx_seconds = int(params.get("tx_seconds") or 386)
    tx_sql = str(params.get("tx_sql") or
                 "DELETE FROM order_items WHERE created_at < '2026-01-01'")
    lag = int(params.get("lag_seconds") or 412)

    p_detail = primary.setdefault("detail", {})
    p_metrics = primary.setdefault("metrics", {})
    p_detail["processlist"] = [
        {"id": tx_id, "command": "Query", "time": tx_seconds, "state": "executing",
         "info": tx_sql, "user": "settlement_job", "host": "10.20.4.19:51233"},
    ]
    p_detail["innodb_tail"] = (
        "--- TRANSACTION ---\n"
        "TRANSACTION %d, ACTIVE %d sec, rows deleted 3200000\n"
        "mysql tables in use 1, locked 1\n"
        "3 lock struct(s), heap size 1136, row size 16\n"
        "---" % (tx_id, tx_seconds))
    p_detail["binlog_file"] = str(params.get("binlog_file") or "binlog.000042")
    p_detail["big_tx_id"] = str(tx_id)
    p_detail["after_running"] = str(params.get("after_running") or "3")
    p_metrics["threads_connected"] = str(params.get("primary_threads") or 64)
    p_metrics["threads_running"] = str(params.get("primary_running") or 8)
    p_metrics["server_id"] = "1"
    p_metrics["binlog_position"] = str(params.get("binlog_position") or 102938441)
    p_metrics["slow_queries"] = str(params.get("slow_queries") or 1284)
    p_metrics["uptime"] = str(params.get("primary_uptime") or 86400)

    r_detail = replica.setdefault("detail", {})
    r_metrics = replica.setdefault("metrics", {})
    r_detail["replica_of"] = primary_name
    r_metrics["server_id"] = "2"
    r_metrics["seconds_behind_source"] = str(lag)
    r_metrics["seconds_behind_master"] = str(lag)
    r_metrics["replica_io_running"] = "Yes"
    r_metrics["replica_sql_running"] = "Yes"
    r_metrics["replica_sql_running_state"] = "Waiting for the primary to commit"
    r_metrics["threads_connected"] = str(params.get("replica_threads") or 58)
    r_metrics["threads_running"] = str(params.get("replica_running") or 4)
    r_metrics["uptime"] = str(params.get("replica_uptime") or 86400)


@faults.register("mysql_replication_lag")
def _resolved_replication_lag(world: Dict[str, Any]) -> Tuple[bool, str]:
    """主从延迟的成因消除了吗？

    判据：主库上那个大事务没有了，并且从库的延迟回落到个位数秒。
    在从库上做优化、重启从库、把读流量切回主库都不改变这两件事。
    """
    services = world.get("services", {})
    params = (world.get("fault") or {}).get("params") or {}
    primary = services.get(str(params.get("primary") or "mysql-order-primary"))
    replica = services.get(str(params.get("replica") or "mysql-order-replica"))
    if not primary or not replica:
        return False, "找不到主库或从库实例"
    p_detail = primary.get("detail") or {}
    tx_id = str(int(params.get("tx_id") or 4120))
    alive = {str(r.get("id")) for r in (p_detail.get("processlist") or [])}
    if tx_id in alive:
        return False, "主库上的大事务还在跑，从库仍然要等它提交"
    lag = int((replica.get("metrics") or {}).get("seconds_behind_source") or 0)
    if lag > 5:
        return False, "从库仍然落后 %d 秒" % lag
    return True, "主库大事务已终止，从库延迟回落到 %d 秒" % lag
