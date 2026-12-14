"""MySQL 模拟器。

## 覆盖的排查方向

    慢查询                → EXPLAIN 缺索引 / 索引失效
    锁等待                → 行锁 vs 表锁，长事务持锁（MVCC 快照读不等锁，等锁的是写请求与锁定读）
    连接数打满            → 连接池配置与 max_connections 的关系
    主从延迟              → 已提交大事务的 binlog 积压 / 从库回放跟不上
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
from datetime import datetime, timedelta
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


def _render_innodb_trx(t: Dict[str, Any]) -> List[str]:
    """按真实 INNODB MONITOR OUTPUT 的格式渲染一个事务块。

    持锁者：锁行无 waiting 后缀；等锁者：LOCK WAIT 标记 +
    "TRX HAS BEEN WAITING N SEC" + 锁行以 waiting 结尾。
    """
    head = "---TRANSACTION %s, ACTIVE %s sec" % (
        t.get("trx_id"), t.get("active_sec") or 0)
    if t.get("activity"):
        head += " " + str(t["activity"])
    lines = [head,
             "mysql tables in use %s, locked %s" % (
                 t.get("tables_in_use") or 1, t.get("tables_locked") or 1)]
    if t.get("lock_wait"):
        lines.append("LOCK WAIT %s lock struct(s), heap size 1136, %s row lock(s)"
                     % (t.get("lock_structs") or 1, t.get("row_locks") or 0))
    else:
        undo = t.get("undo_entries")
        tail = ", undo log entries %s" % undo if undo else ""
        lines.append("%s lock struct(s), heap size 1136, %s row lock(s)%s"
                     % (t.get("lock_structs") or 1, t.get("row_locks") or 0, tail))
    thread = "MySQL thread id %s, OS thread handle %s, query id %s %s %s" % (
        t.get("conn_id"), t.get("os_handle") or 140234128,
        t.get("query_id") or 882312, t.get("host") or "localhost",
        t.get("user") or "order_app")
    if t.get("thread_state"):
        thread += " " + str(t["thread_state"])
    lines.append(thread)
    if t.get("query"):
        lines.append(str(t["query"]))
    if t.get("lock_wait"):
        lines.append("------- TRX HAS BEEN WAITING %s SEC FOR THIS LOCK TO BE GRANTED:"
                     % (t.get("waiting_sec") or 0))
    for lock_line in t.get("locks") or []:
        lines.append(str(lock_line))
    return lines


def _row_host(row: Dict[str, Any]) -> str:
    """连接的客户端地址。注入器没写 host 时按连接号派生一个稳定的
    host:port——同一台应用主机的不同连接用的是不同客户端端口，
    四十条连接共用一个 10.20.3.11:52330 不是真实 TCP 连接的形态。
    """
    host = row.get("host")
    if host:
        return str(host)
    rid = int(row.get("id") or 0)
    return "10.20.3.%d:%d" % (11 + rid % 3, 52000 + rid % 1000)


def _index_covers_slow_query(detail: Dict[str, Any], cols: List[str]) -> bool:
    """新索引是否覆盖慢查询 WHERE 里的全部过滤列。

    只有覆盖过滤列的索引才会被这条 SQL 选中、改变执行计划；
    建一个无关索引（比如 status 上的）EXPLAIN 仍然是全表扫描。
    """
    sql = str(detail.get("slow_sql") or "")
    if not sql:
        return False
    m = re.search(r"\bWHERE\b(.*?)(?:\bORDER\s+BY\b|\bGROUP\s+BY\b|\bLIMIT\b|$)",
                  sql, re.IGNORECASE | re.DOTALL)
    if not m:
        return False
    needed = set()
    for cm in re.finditer(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|>=|<=|>|<|\bIN\b|\bBETWEEN\b|\bLIKE\b|\bIS\b)",
            m.group(1), re.IGNORECASE):
        col = cm.group(1).lower()
        if col not in ("and", "or", "not", "where"):
            needed.add(col)
    if not needed:
        return False
    return needed <= {c.lower() for c in cols}


def _healthy_processlist() -> List[Dict[str, Any]]:
    """健康基线的连接列表：连接池的正常空闲 Sleep + 一条刚开始的毫秒级查询。

    巡检关（fault:none）用它当基线——不能残留长查询/等锁读数，
    否则"无故障"的前提与现场互相否定。
    """
    rows: List[Dict[str, Any]] = []
    for i in range(63):
        cid = 18 + i if 18 + i < 41 else 19 + i
        rows.append({"id": cid, "command": "Sleep", "time": 5 + (i * 7) % 390,
                     "state": "", "info": None, "user": "order_app",
                     "host": "10.20.3.%d:%d" % (11 + i % 3, 52000 + i)})
    rows.append({"id": 41, "command": "Query", "time": 0, "state": "Sending data",
                 "info": "SELECT * FROM orders WHERE status = 'PAID' "
                         "ORDER BY created_at DESC LIMIT 200",
                 "user": "order_app", "host": "10.20.3.11:52330"})
    rows.sort(key=lambda r: r["id"])
    return rows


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
            if "INNODB_TRX" in upper:
                return self._innodb_trx_query(inst, sql)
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
            rows = _healthy_processlist()
        headers = ["Id", "User", "Host", "Command", "Time", "State", "Info"]
        body: List[List[Any]] = []
        for row in rows:
            info = str(row.get("info") or "")
            if len(info) > 80:
                info = info[:77] + "..."
            body.append([
                row.get("id", 0), row.get("user", "order_app"),
                _row_host(row), row.get("command", ""),
                row.get("time", 0), row.get("state", ""), info,
            ])
        table = _render_table(headers, body)
        # 真实 SHOW FULL PROCESSLIST 只有连接表格，没有汇总尾行：
        # Threads_connected/Threads_running 是 SHOW GLOBAL STATUS 的字段，
        # 连接计数去那里读，两套输出不混。
        # 模拟器只渲染抽样行：行数少于真实连接数时明确标注，
        # 避免「表里 30 行、脚注 148」这种自相矛盾的读数。
        connected = int(metrics.get("threads_connected") or 0)
        if connected > len(rows):
            table += ("\n（抽样 %d 行，总连接见 SHOW GLOBAL STATUS）"
                      % len(rows))
        return table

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
            rows = _healthy_processlist()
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
                _row_host(row), row.get("db", "ecommerce"),
                row.get("command", ""), row.get("time", 0),
                row.get("state", ""), info,
            ])
        return (_render_table(headers, body) + "\n", "", 0)

    def _status(self, inst: Dict[str, Any]) -> str:
        metrics = inst.get("metrics") or {}
        # 只渲染真实的 SHOW GLOBAL STATUS 变量：
        # Active_transactions 不是 MySQL 变量（事务现场看 INNODB STATUS /
        # information_schema.innodb_trx）；Seconds_Behind_Source 属于
        # SHOW REPLICA STATUS，不在 GLOBAL STATUS 里。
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
            ("innodb_lock_wait_timeout", metrics.get("innodb_lock_wait_timeout", "50")),
            ("binlog_format", metrics.get("binlog_format", "ROW")),
            ("replica_parallel_workers", metrics.get("replica_parallel_workers", "4")),
            ("wait_timeout", metrics.get("wait_timeout", "28800")),
            ("max_allowed_packet", metrics.get("max_allowed_packet", "67108864")),
        ]
        # 真实的 SHOW VARIABLES 也是 key:value 的形式。
        return "\n".join("%s:%s" % (name, value) for name, value in pairs)

    def _innodb_status(self, inst: Dict[str, Any]) -> str:
        """SHOW ENGINE INNODB STATUS 的 TRANSACTIONS 段。

        数据驱动：事务现场来自 detail["innodb_trx"]（注入器写入）。
        语义按真实 InnoDB：
          - lock_mode X 是排它锁、S 是共享锁——描述锁类型，不描述等不等；
          - 等锁的标志是 LOCK WAIT / 锁行末尾的 waiting 后缀；
          - 持锁但空闲的事务：连接 Sleep，事务仍 ACTIVE（更新完没提交）；
          - trx id 与 MySQL thread id（连接号）是两套编号，KILL 用后者。
        没有活动事务时渲染健康基线（只有计数器，没有 LOCK WAIT）。
        """
        detail = inst.get("detail") or {}
        trxs = list(detail.get("innodb_trx") or [])
        lines = ["=====================================",
                 "2026-11-10 03:12:44 INNODB MONITOR OUTPUT",
                 "=====================================",
                 "------------",
                 "TRANSACTIONS",
                 "------------"]
        counter = detail.get("trx_id_counter") or (
            max([int(t.get("trx_id") or 0) for t in trxs], default=4213) + 1)
        lines.append("Trx id counter %s" % counter)
        lines.append("Purge done for trx's n:o < %s undo n:o < 0" % counter)
        lines.append("History list length %s" % detail.get(
            "history_list_length", 35 if trxs else 12))
        lines.append("Total number of lock structs in row lock hash table %d"
                     % sum(int(t.get("lock_structs") or 0) for t in trxs))
        if trxs:
            lines.append("LIST OF TRANSACTIONS FOR EACH SESSION:")
            for t in trxs:
                lines.extend(_render_innodb_trx(t))
        lines.append("---")
        if detail.get("innodb_tail"):
            lines.append(detail["innodb_tail"])
        return "\n".join(lines) + "\n"

    def _innodb_trx_query(self, inst: Dict[str, Any], sql: str) -> Tuple[str, str, int]:
        """SELECT ... FROM information_schema.innodb_trx。

        判别"别人的事务是不是显式开的、开了多久"的直接证据：
        trx_state（RUNNING/LOCK WAIT）、trx_started、trx_mysql_thread_id
        （连接号，KILL 用它）。自己会话的 autocommit 推断不了别人的事务模式。
        """
        detail = inst.get("detail") or {}
        trxs = list(detail.get("innodb_trx") or [])
        m = re.search(r"TRX_STATE\s*=\s*'([A-Z ]+)'", sql.upper())
        if m:
            want = m.group(1)
            trxs = [t for t in trxs
                    if ("LOCK WAIT" if t.get("lock_wait") else "RUNNING") == want]
        headers = ["trx_id", "trx_state", "trx_started", "trx_mysql_thread_id",
                   "trx_query", "trx_rows_locked", "trx_tables_locked"]
        now = datetime(2026, 11, 10, 3, 12, 44)
        body: List[List[Any]] = []
        for t in trxs:
            started = now - timedelta(seconds=int(t.get("active_sec") or 0))
            query = str(t.get("query") or "")
            if len(query) > 60:
                query = query[:57] + "..."
            body.append([
                t.get("trx_id"),
                "LOCK WAIT" if t.get("lock_wait") else "RUNNING",
                started.strftime("%Y-%m-%d %H:%M:%S"),
                t.get("conn_id"), query or "NULL",
                t.get("row_locks") or 0, t.get("tables_locked") or 1,
            ])
        if not body:
            return (_render_table(headers, []) + "\nEmpty set (0.00 sec)\n", "", 0)
        return (_render_table(headers, body) + "\n", "", 0)

    def _replica_status(self, inst: Dict[str, Any]) -> str:
        """SHOW REPLICA STATUS：两列竖排形态（等价于 \\G 的可读化）。

        位点分两个坐标系：Read/Exec_Source_Log_Pos 在主库 binlog 坐标系
        （分别与主库 Position、彼此对照）；Relay_Log_Pos 在从库本地
        relay log 文件坐标系，不能与主库位点直接比相等。
        """
        metrics = inst.get("metrics") or {}
        lag = metrics.get("seconds_behind_source",
                          metrics.get("seconds_behind_master", "0"))
        source_log_file = metrics.get("source_log_file", "binlog.000042")
        rows = [
            ("Replica_IO_State", metrics.get("replica_io_state",
                                             "Waiting for source to send event")),
            ("Source_Host", metrics.get("source_host", "db-primary-01")),
            ("Replica_IO_Running", metrics.get("replica_io_running", "Yes")),
            ("Replica_SQL_Running", metrics.get("replica_sql_running", "Yes")),
            ("Replica_SQL_Running_State", metrics.get(
                "replica_sql_running_state",
                "Replica has read all relay log; waiting for more updates")),
            ("Seconds_Behind_Source", lag),
            ("Source_Log_File", source_log_file),
            ("Read_Source_Log_Pos", metrics.get("read_source_log_pos", "102938441")),
            ("Relay_Log_File", metrics.get("relay_log_file", "relay-bin.000001")),
            ("Relay_Log_Pos", metrics.get("relay_log_pos", "4")),
            ("Relay_Source_Log_File", metrics.get("relay_source_log_file", source_log_file)),
            ("Exec_Source_Log_Pos", metrics.get("exec_source_log_pos", "102938441")),
            ("Executed_Gtid_Set", metrics.get("executed_gtid_set", "")),
        ]
        return _render_table(["Field", "Value"], [[k, v] for k, v in rows]) + "\n"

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
        """ALTER TABLE ... ADD INDEX：真的建索引。

        这是"慢查询与缺索引"那一关的修复动作——
        判据是执行计划从 type=ALL 变成走索引，而不是"现在不报错了"。
        只有覆盖这条 SQL 过滤列的索引才会改变执行计划；
        无关索引建出来也是全表扫描，拿不到修复分。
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
        # 执行计划只在「新索引覆盖这条 SQL 的过滤列」时才改变：
        # 建一个无关索引（比如 status 上的）不会被选中，EXPLAIN 仍是
        # 全表扫描，那条慢查询也还在跑——无关索引拿不到修复分。
        if _index_covers_slow_query(detail, cols):
            possible = ",".join(str(i.get("name")) for i in indexes
                                if i.get("name") != "PRIMARY")
            detail["explain"] = _explain_plan_ref(name, possible)
            # 正在跑的那条语句会按旧计划跑完；跑完之后同样的 SQL 就是毫秒级了
            slow_id = str(detail.get("slow_query_id") or "")
            if slow_id:
                detail["processlist"] = [r for r in (detail.get("processlist") or [])
                                         if str(r.get("id")) != slow_id]
        inst["detail"] = detail
        sim_state.save_world(world)
        # 建索引的耗时与行数成正比：八百万行的表是分钟级，不是秒级。
        # 生产里还要警惕 MDL：ALTER 开始/结束要拿短暂排它元数据锁，
        # 被长查询卡住时会阻塞其后所有该表查询（关卡正文有告诫）。
        rows = int(table.get("rows") or 0)
        seconds = max(0.42, rows / 50000.0)
        return ("Query OK, 0 rows affected (%.2f sec)\n" % seconds, "", 0)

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
        KILL QUERY <id>   只取消当前语句，**事务还开着，锁还在**；
                          连接是 Sleep 时根本没有语句可取消，什么都不会变。

        真实事故里分不清这两者的代价很大：只取消语句看起来"不报错了"，
        但事务没提交、锁没释放，下一个查询照样等。

        两个保真约束：
          - Innodb_row_lock_waits/time 是累计值，KILL 不会把它们清零；
          - 回滚有代价：未提交事务改过的行要逐行恢复，回滚期间锁仍持有，
            大事务的回滚比正向执行更慢（关卡正文有告诫）。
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
                    if str(row.get("command")) != "Sleep":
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
                    connected = int(metrics.get("threads_connected") or 1)
                    metrics["threads_connected"] = str(max(0, connected - 1))
                    # 事务现场：被断开连接的事务回滚后从事务列表消失。
                    detail["innodb_trx"] = [
                        t for t in (detail.get("innodb_trx") or [])
                        if str(t.get("conn_id")) != digits]
                    # 持锁者被断开：等锁者拿到锁、语句执行完回到空闲。
                    if str(detail.get("lock_holder_id") or "") == digits:
                        waiter_ids = {str(i) for i in (detail.get("lock_waiter_ids") or [])}
                        running = int(metrics.get("threads_running") or 0)
                        for r in detail["processlist"]:
                            if str(r.get("id")) in waiter_ids:
                                if str(r.get("command")) == "Query":
                                    running = max(0, running - 1)
                                r["command"] = "Sleep"
                                r["time"] = 0
                                r["state"] = ""
                                r["info"] = None
                        metrics["threads_running"] = str(running)
                        detail["innodb_trx"] = [
                            t for t in (detail.get("innodb_trx") or [])
                            if str(t.get("conn_id")) not in waiter_ids]
                    # 主库上的清理任务被终止：不再产生新 binlog，
                    # 从库消化完已提交积压后追平（不是"收到 ROLLBACK"）。
                    big_tx = str(detail.get("big_tx_id") or "")
                    if big_tx and big_tx == digits:
                        running = int(detail.get("after_running") or "3")
                        metrics["threads_running"] = str(running)
                        # 活跃线程回落到正常水位：多余的瞬时 SELECT 已执行完
                        # 回到空闲，表里的 Query 行数与 Threads_running 一致。
                        query_rows = [r for r in detail["processlist"]
                                      if str(r.get("command")) == "Query"]
                        excess = len(query_rows) - running
                        if excess > 0:
                            for r in query_rows[len(query_rows) - excess:]:
                                r["command"] = "Sleep"
                                r["time"] = 0
                                r["state"] = ""
                                r["info"] = None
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
    """主库上的清理任务被终止后，从库消化完已提交积压、追平位点。

    机制要说对：binlog 只记录已提交事务。被 KILL 的是**未提交**的那批，
    它回滚且不进 binlog，从库根本不会收到这些行；延迟回落是因为
    **新积压的来源被切断**，从库把已提交的积压回放完——不是"从库收到
    ROLLBACK 立刻追平"。真实里这段追赶要几分钟，实验里压缩成一步。
    """
    name = str(inst.get("name") or "")
    p_metrics = inst.get("metrics") or {}
    p_detail = inst.get("detail") or {}
    for svc in (world.get("services") or {}).values():
        detail = svc.get("detail") or {}
        if detail.get("replica_of") == name:
            metrics = svc.setdefault("metrics", {})
            metrics["seconds_behind_source"] = "0"
            metrics["seconds_behind_master"] = "0"
            metrics["replica_sql_running_state"] = (
                "Replica has read all relay log; waiting for more updates")
            metrics["exec_source_log_pos"] = str(
                p_metrics.get("binlog_position")
                or metrics.get("read_source_log_pos") or "")
            if p_detail.get("gtid_set"):
                metrics["executed_gtid_set"] = str(p_detail["gtid_set"])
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

    现象要能互相印证，且机制要真实：
      - 持锁者：批量 UPDATE 早已执行完，连接 Sleep，但事务没提交——
        processlist 里是 Sleep + 大 Time，INNODB STATUS 里事务仍 ACTIVE；
      - 等锁者：改同一批数据的写请求（MVCC 快照读不等行锁，
        普通 SELECT 不会被行 X 锁阻塞，等锁的必须是 DML/锁定读）；
      - 行锁等待计入 Query_time：等锁语句会进慢日志，但 Lock_time 极小
        （它只计语句执行前的服务器层/表级初始锁，不含 InnoDB 行锁等待），
        记录看起来像普通慢查询；判别靠执行计划与锁证据
        （INNODB STATUS 的 LOCK WAIT、row_lock 计数器增量），不是 Lock_time 占比。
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
    holder_rows = int(params.get("holder_rows") or 1540)
    holder_trx = int(params.get("holder_trx_id") or 4210)
    waiter_trx = int(params.get("waiter_trx_id") or 4213)
    sql = str(params.get("sql")
              or "UPDATE orders SET status = 'CLOSED' "
                 "WHERE order_no = 'NO2026111088231'")
    holder_sql = str(params.get("holder_sql")
                     or "UPDATE orders SET settle_status = 'SETTLED' "
                        "WHERE batch_no = 'B20261110'")
    rows: List[Dict[str, Any]] = [
        {"id": holder, "command": "Sleep", "time": holder_seconds,
         "state": "", "info": None,
         "user": "settlement_job", "host": "10.20.4.19:51233"},
        {"id": waiter, "command": "Query", "time": waiter_seconds,
         "state": "updating", "info": sql,
         "user": "order_app", "host": "10.20.3.11:52330"},
    ]
    # 连接池的正常空闲连接：大部分 Sleep 是健康形态，不是问题本身。
    for i in range(62):
        rows.append({"id": 4101 + i, "command": "Sleep", "time": 5 + i * 3,
                     "state": "", "info": None, "user": "order_app",
                     "host": "10.20.3.%d:%d" % (11 + i % 3, 52000 + i)})
    rows.sort(key=lambda r: r["id"])
    detail["processlist"] = rows
    detail["lock_holder_id"] = str(holder)
    detail["lock_waiter_ids"] = [waiter]
    detail["trx_id_counter"] = max(holder_trx, waiter_trx) + 1
    detail["history_list_length"] = 35
    detail["innodb_trx"] = [
        {"trx_id": waiter_trx, "conn_id": waiter, "active_sec": waiter_seconds,
         "activity": "starting index read", "lock_wait": True,
         "waiting_sec": waiter_seconds, "lock_structs": 2, "row_locks": 1,
         "thread_state": "updating", "query": sql,
         "user": "order_app", "host": "10.20.3.11", "query_id": 882312,
         "locks": ["RECORD LOCKS space id 5 page no 3 n bits 72 index PRIMARY "
                   "of table `ecommerce`.`orders` trx id %d lock_mode X "
                   "locks rec but not gap waiting" % waiter_trx]},
        {"trx_id": holder_trx, "conn_id": holder, "active_sec": holder_seconds,
         "lock_wait": False, "lock_structs": 2, "row_locks": holder_rows,
         "undo_entries": holder_rows, "query": None, "thread_state": None,
         "user": "settlement_job", "host": "10.20.4.19", "query_id": 881023,
         "holder_sql": holder_sql,
         "locks": ["TABLE LOCK table `ecommerce`.`orders` trx id %d lock mode IX"
                   % holder_trx,
                   "RECORD LOCKS space id 5 page no 3 n bits 72 index PRIMARY "
                   "of table `ecommerce`.`orders` trx id %d lock_mode X "
                   "locks rec but not gap" % holder_trx]},
    ]
    metrics["innodb_row_lock_waits"] = str(params.get("lock_waits") or 37)
    metrics["innodb_row_lock_time"] = str(params.get("lock_time_ms") or 486213)
    metrics["slow_queries"] = str(params.get("slow_queries") or 1284)
    metrics["innodb_lock_wait_timeout"] = str(params.get("lock_wait_timeout") or 300)
    metrics["threads_connected"] = str(params.get("threads_connected") or 64)
    metrics["threads_running"] = str(params.get("threads_running") or 1)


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
    return False, "持锁事务仍未提交（连接 Sleep 但事务 ACTIVE），锁未释放"


# --------------------------------------------------------------------------
# 故障类型：慢查询与缺索引
# --------------------------------------------------------------------------

@faults.register_injector("mysql_slow_query")
def _inject_slow_query(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"一条查询没有索引、跑成全表扫描"落到实例上。

    现象要能互相印证：
      - 慢查询计数在涨
      - Processlist 里有一条跑了几十秒的 SELECT
      - EXPLAIN 显示 type=ALL、key=NULL、rows 很大；possible_keys 列出
        候选索引（有候选不代表被选中，选择率决定成本）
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
    # possible_keys 列出候选索引：查询含 created_at 范围条件，
    # idx_created_at 必然在候选里；优化器因选择率仍可能选 ALL。
    # "possible_keys=NULL 且表上有可用候选索引"是自相矛盾的读数。
    possible = ",".join(str(i.get("name")) for i in indexes
                        if i.get("name") != "PRIMARY") or "NULL"
    detail["explain_plan"] = _explain_plan_all(rows, possible)
    # 修复后的计划：possible_keys 同时列出既有候选 idx_created_at 与
    # 新建的复合索引——真实 EXPLAIN 不会只列被选中的那一个。
    possible_fixed = ",".join([str(i.get("name")) for i in indexes
                               if i.get("name") != "PRIMARY"] + [fix_index])
    detail["explain_plan_fixed"] = _explain_plan_ref(fix_index, possible_fixed)
    detail["explain"] = detail["explain_plan"]
    detail["processlist"] = [
        {"id": int(params.get("query_id") or 5233), "command": "Query",
         "time": int(params.get("query_seconds") or 43), "state": "Sending data",
         "info": sql, "user": "order_app", "host": "10.20.3.11:52330"},
    ]
    metrics["slow_queries"] = str(params.get("slow_queries") or 1284)
    metrics["innodb_row_lock_waits"] = "0"
    metrics["innodb_row_lock_time"] = "0"
    metrics["innodb_buffer_pool_reads"] = str(params.get("buffer_pool_reads") or 98211)
    metrics["threads_connected"] = str(params.get("threads_connected") or 96)
    metrics["threads_running"] = str(params.get("threads_running") or 4)
    metrics["long_query_time"] = "1"
    metrics["slow_query_log"] = "ON"


def _explain_plan_all(rows: int, possible_keys: str = "NULL") -> str:
    headers = ["id", "select_type", "table", "partitions", "type", "possible_keys",
               "key", "rows", "filtered", "Extra"]
    body = [["1", "SIMPLE", "orders", "NULL", "ALL", possible_keys, "NULL", rows,
             "100.00", "Using where"]]
    return _render_table(headers, body) + "\n"


def _explain_plan_ref(index: str, possible_keys: str = "") -> str:
    headers = ["id", "select_type", "table", "partitions", "type", "possible_keys",
               "key", "rows", "filtered", "Extra"]
    # possible_keys 列出全部候选索引：新建的复合索引与既有的
    # idx_created_at 都在候选里，优化器实际选中的是 key 列那个。
    body = [["1", "SIMPLE", "orders", "NULL", "ref", possible_keys or index,
             index, "128", "100.00", "Using index condition"]]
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
      - 绝大多数连接是 Sleep，且有一批来自同一个客户端、空闲了两小时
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
    # 0 是合法值（全 Sleep 的泄漏现场活跃线程就是 0），不能用 or 兜底吃掉
    running = params.get("threads_running")
    metrics["threads_running"] = str(12 if running is None else running)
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

    机制按真实复制：binlog 只记录**已提交**事务。
      - 主库：清理任务分批删除，前几批已提交，行事件涌入 binlog；
        当前这批还在跑（未提交），它的变更从库根本看不到；
      - 从库：IO 线程已收全（Read_Source_Log_Pos 追平主库 Position），
        SQL 线程单线程回放（replica_parallel_workers=0）消化不动
        已提交积压，Exec_Source_Log_Pos 落后，Seconds_Behind_Source 上涨；
      - SQL_Running_State 是真实状态 Applying batch of row changes，
        不存在 "Waiting for the primary to commit" 这种状态。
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
    trx_id = int(params.get("trx_id") or 4195)
    tx_seconds = int(params.get("tx_seconds") or 386)
    tx_sql = str(params.get("tx_sql") or
                 "DELETE FROM order_items WHERE created_at < '2026-01-01' "
                 "LIMIT 500000")
    lag = int(params.get("lag_seconds") or 412)
    deleted_rows = int(params.get("current_deleted_rows") or 320000)
    binlog_position = str(params.get("binlog_position") or 912938441)
    exec_pos = str(params.get("exec_source_log_pos") or 302938441)
    relay_pos = str(params.get("relay_log_pos") or 302939017)
    gtid_uuid = str(params.get("gtid_uuid") or "3e2a1f4c-8821-11ef-9a02-0242ac110002")
    primary_gtid = "%s:%s" % (gtid_uuid, params.get("primary_gtid_range") or "1-88214")
    replica_gtid = "%s:%s" % (gtid_uuid, params.get("replica_gtid_range") or "1-83214")

    p_detail = primary.setdefault("detail", {})
    p_metrics = primary.setdefault("metrics", {})
    p_rows: List[Dict[str, Any]] = [
        {"id": tx_id, "command": "Query", "time": tx_seconds, "state": "executing",
         "info": tx_sql, "user": "settlement_job", "host": "10.20.4.19:51233"},
    ]
    for i in range(7):
        p_rows.append({"id": 4101 + i, "command": "Query", "time": i % 3,
                       "state": "Sending data",
                       "info": "SELECT * FROM orders WHERE order_no = 'NO%d'" % (88000 + i),
                       "user": "order_app", "host": "10.20.3.%d:%d" % (11 + i % 3, 52100 + i)})
    for i in range(56):
        p_rows.append({"id": 4201 + i, "command": "Sleep", "time": 5 + i * 2,
                       "state": "", "info": None, "user": "order_app",
                       "host": "10.20.3.%d:%d" % (11 + i % 3, 52200 + i)})
    p_rows.sort(key=lambda r: r["id"])
    p_detail["processlist"] = p_rows
    p_detail["trx_id_counter"] = trx_id + 1
    p_detail["history_list_length"] = 220
    p_detail["innodb_trx"] = [
        {"trx_id": trx_id, "conn_id": tx_id, "active_sec": tx_seconds,
         "lock_wait": False, "lock_structs": 3, "row_locks": deleted_rows,
         "undo_entries": deleted_rows, "query": tx_sql,
         "thread_state": "executing", "user": "settlement_job",
         "host": "10.20.4.19", "query_id": 882400,
         "locks": ["TABLE LOCK table `ecommerce`.`order_items` trx id %d "
                   "lock mode IX" % trx_id,
                   "RECORD LOCKS space id 8 page no 112 n bits 72 index PRIMARY "
                   "of table `ecommerce`.`order_items` trx id %d lock_mode X "
                   "locks rec but not gap" % trx_id]},
    ]
    p_detail["binlog_file"] = str(params.get("binlog_file") or "binlog.000042")
    p_detail["gtid_set"] = primary_gtid
    p_detail["big_tx_id"] = str(tx_id)
    p_detail["after_running"] = str(params.get("after_running") or "3")
    p_metrics["threads_connected"] = str(params.get("primary_threads") or 64)
    p_metrics["threads_running"] = str(params.get("primary_running") or 8)
    p_metrics["server_id"] = "1"
    p_metrics["binlog_position"] = binlog_position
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
    r_metrics["replica_sql_running_state"] = str(
        params.get("replica_sql_running_state")
        or "Applying batch of row changes (delete_rows)")
    r_metrics["replica_parallel_workers"] = str(params.get("replica_parallel_workers") or 0)
    r_metrics["source_host"] = str(params.get("source_host") or "db-primary-01")
    r_metrics["source_log_file"] = str(params.get("binlog_file") or "binlog.000042")
    r_metrics["read_source_log_pos"] = binlog_position
    r_metrics["relay_log_file"] = str(params.get("relay_log_file") or "relay-bin.000012")
    r_metrics["relay_log_pos"] = relay_pos
    r_metrics["relay_source_log_file"] = str(params.get("binlog_file") or "binlog.000042")
    r_metrics["exec_source_log_pos"] = exec_pos
    r_metrics["executed_gtid_set"] = replica_gtid
    r_metrics["threads_connected"] = str(params.get("replica_threads") or 58)
    r_metrics["threads_running"] = str(params.get("replica_running") or 4)
    r_metrics["uptime"] = str(params.get("replica_uptime") or 86400)
    r_rows: List[Dict[str, Any]] = [
        {"id": 90, "command": "Connect", "time": 63, "state":
         "Applying batch of row changes (delete_rows)", "info": None,
         "user": "system user", "host": ""},
    ]
    for i in range(3):
        r_rows.append({"id": 5101 + i, "command": "Query", "time": i % 2,
                       "state": "Sending data",
                       "info": "SELECT * FROM product_detail WHERE spu_id = %d" % (1001 + i),
                       "user": "order_app", "host": "10.20.3.%d:%d" % (11 + i, 53000 + i)})
    for i in range(54):
        r_rows.append({"id": 5201 + i, "command": "Sleep", "time": 3 + i * 2,
                       "state": "", "info": None, "user": "order_app",
                       "host": "10.20.3.%d:%d" % (11 + i % 3, 53100 + i)})
    r_rows.sort(key=lambda r: r["id"])
    r_detail["processlist"] = r_rows


@faults.register("mysql_replication_lag")
def _resolved_replication_lag(world: Dict[str, Any]) -> Tuple[bool, str]:
    """主从延迟的成因消除了吗？

    判据：主库上那个持续产生 binlog 的清理任务没有了，
    并且从库把已提交积压消化完、延迟回落到个位数秒。
    在从库上加索引（表有主键时）、重启从库、把读流量切回主库
    都不改变这两件事。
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
        return False, "清理任务还在主库上产生新的 binlog，从库追不平积压"
    lag = int((replica.get("metrics") or {}).get("seconds_behind_source") or 0)
    if lag > 5:
        return False, "从库仍然落后 %d 秒（已提交积压还没回放完）" % lag
    return True, "清理任务已停止，从库消化完积压，延迟回落到 %d 秒" % lag
