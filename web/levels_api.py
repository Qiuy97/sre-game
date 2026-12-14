"""网页版的关卡数据模型。

命令行版的核心是"玩家敲命令"，网页版（纯选项点击）的核心是
"玩家在给定的候选动作里挑对的那一个"。两者的判定内核是同一套：
都用 tools/engine.py 的 match_expectation 与 compute_score，
所以网页上看到的分数与命令行版完全一致。

这个模块做三件事：
  1. 把关卡 YAML 的 checks 编译成**有序的排查步骤**（steps）；
  2. 每一步给出若干**候选动作**（choices），其中只有一个是"有产出的"；
  3. 提供给前端的关卡摘要、原理页、复盘页数据。

## 步骤是怎么推导出来的

关卡 YAML 里的 checks 是无序的断言集合，但排查是**有顺序**的：
先看现象、再看事件、然后看具体对象、最后才动手修。
所以这里按 category 与命令类型排一个教学顺序：

  diagnosis  观察阶段——按"从宏观到微观"排：
             get pods（现象）→ get events（发生了什么）→
             describe pod / describe deployment（具体对象）→
             get endpoints / get quota / get nodes（周边关系）
  fix        修复阶段——按"改模板 → 改周边 → 缩容"的顺序
  no_red_herring  只在最后判，不作为步骤暴露

**候选动作的构成**：每一步的正确动作 + 2 到 4 个"看起来同样合理"的
错误动作。错误动作取自关卡 YAML 里显式声明的 red_herrings——
那些是课程作者写好的、真实事故里最常见的误判方向。
这样"选错"不是随机出错的，而是撞上了一个真实的思维陷阱。

**为什么给错动作也要返回输出**：选错不等于游戏结束。
玩家要看到"我选的动作把现场变成了什么样"，
这样错误选项才有教学价值。引擎本身就能算出来：
执行该命令后当前集群是什么状态，就返回什么。
"""

from __future__ import annotations

import os
import random
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import engine
from engine import Check, Level

import stack_profiles as sp

# 观察阶段的教学顺序：先看现象，再看事件，然后逐层深入。
# 顺序即"从粗到细"，也即新手最容易照着走的排查路径。
DIAGNOSIS_ORDER = [
    ("get_pods", 10),
    ("get_events", 20),
    ("describe_pod", 30),
    ("describe_deployment", 35),
    ("describe_service", 37),
    ("get_endpoints", 40),
    ("get_quota", 45),
    ("get_nodes", 47),
    ("get_configmaps", 50),
    ("get_leases", 52),
    ("logs", 60),
    ("other", 90),
]

FIX_ORDER = [
    ("set_env", 10),
    ("set_image", 20),
    ("patch", 30),
    ("apply", 40),
    ("scale", 50),
    ("other", 90),
]

# 候选动作池：按"这一步该做什么"给出贴近真实排障的其它动作。
# 这些不是随机凑数的，每一条都是同阶段里真实会想到的下一个动作。
COMMON_CHOICES: Dict[str, List[str]] = {
    "get_pods": [
        "kubectl get pods -n {ns}",
        "kubectl get pods -n {ns} -o wide",
    ],
    "get_events": [
        "kubectl get events -n {ns}",
        "kubectl describe deployment -n {ns}",
    ],
    "describe_pod": [
        "kubectl describe pod -n {ns}",
        "kubectl logs -n {ns}",
    ],
    "describe_deployment": [
        "kubectl get deployment -n {ns}",
        "kubectl get deployment -n {ns} -o yaml",
    ],
    "describe_service": [
        "kubectl get svc -n {ns}",
        "kubectl get endpoints -n {ns}",
    ],
    "get_endpoints": [
        "kubectl get svc -n {ns}",
        "kubectl get pods -n {ns}",
    ],
    "get_quota": [
        "kubectl get resourcequota -n {ns}",
        "kubectl get nodes",
    ],
    "get_nodes": [
        "kubectl get pods -n {ns}",
        "kubectl describe pod -n {ns}",
    ],
    "get_configmaps": [
        "kubectl get configmaps -n {ns}",
        "kubectl describe deployment -n {ns}",
    ],
    "get_leases": [
        "kubectl get pods -n {ns}",
        "kubectl get events -n {ns}",
    ],
    "logs": [
        "kubectl logs -n {ns}",
        "kubectl describe pod -n {ns}",
    ],
    "exec": [
        "kubectl logs checkout-service-7c9d4f6b8-m9z7q -n {ns} --tail=20",
        "kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n {ns}",
        "kubectl get events -n {ns}",
    ],
}


# --------------------------------------------------------------------------
# 技术栈档案（stack profile）
#
# 步骤顺序、候选动作、"看哪里"提示、修复选项——这四样都跟技术栈有关：
# k8s 的排查路径是"看 Pod → 看事件 → describe 对象"，
# Linux 的排查路径是"看水位 → 看 /proc → 定位进程"。
#
# 所以这里按技术栈各有一套，k8s 的那套就是原来写死的那些表。
# 新增技术栈时在这里加一份档案即可，不必改 build_steps 的流程。
# --------------------------------------------------------------------------

LINUX_COMMANDS = (
    "top", "free", "vmstat", "iostat", "mpstat", "uptime", "df", "du",
    "ps", "ss", "netstat", "dmesg", "journalctl", "sysctl", "ulimit",
    "lsof", "cat", "lsblk", "kill", "systemctl", "ping", "curl",
    "ls", "wc", "grep", "head", "tail", "sort", "uniq", "awk", "cut",
)

# Linux 的诊断顺序：先看水位（排除资源类原因），再看 /proc 精确定位。
LINUX_DIAGNOSIS_ORDER = [
    ("top", 10), ("uptime", 12), ("free", 20), ("df", 25), ("vmstat", 30),
    ("iostat", 35), ("mpstat", 36), ("dmesg", 40), ("journalctl", 42),
    ("ps", 45), ("lsof", 50), ("cat_proc", 55), ("ls_proc", 56),
    ("ulimit", 58), ("sysctl", 60), ("ss", 62), ("du", 63),
    ("cat_log", 64), ("grep", 66), ("wc", 67),
    ("cat", 68), ("ls", 69), ("other", 90),
]

LINUX_FIX_ORDER = [
    ("systemctl", 10), ("kill", 20), ("sysctl", 30), ("other", 90),
]

LINUX_COMMON_CHOICES: Dict[str, List[str]] = {
    "top": ["top -bn1", "uptime", "vmstat 1 3"],
    "uptime": ["uptime", "top -bn1", "cat /proc/loadavg"],
    "free": ["free -m", "cat /proc/meminfo", "top -bn1"],
    "df": ["df -h", "du -sh /data", "lsblk"],
    "vmstat": ["vmstat 1 3", "iostat -x 1 2", "top -bn1"],
    "iostat": ["iostat -x 1 2", "vmstat 1 3", "df -h"],
    "mpstat": ["mpstat -P ALL 1 1", "top -bn1", "vmstat 1 3"],
    "dmesg": ["dmesg -T | tail -50", "journalctl -k | tail -50", "free -m"],
    "journalctl": ["journalctl -u order-service | tail -50", "dmesg -T | tail -50", "ps aux"],
    "ps": ["ps aux | grep java", "ps -ef | grep order-service", "top -bn1"],
    "lsof": ["lsof -p 3871", "ls /proc/3871/fd | wc -l", "cat /proc/sys/fs/file-nr"],
    "cat": ["cat /proc/sys/fs/file-nr", "cat /proc/meminfo", "cat /proc/loadavg"],
    "ls": ["ls /proc/3871/fd | wc -l", "ls /proc/ | head", "ls /proc/3871/"],
    "ulimit": ["ulimit -n", "sysctl fs.file-max", "cat /proc/sys/fs/file-nr"],
    "sysctl": ["sysctl fs.file-max", "ulimit -n", "cat /proc/sys/fs/file-nr"],
    "ss": ["ss -tanp", "netstat -s", "ping -c 3 10.20.3.44"],
    "du": ["du -sh /data", "df -h", "ls -lh /data"],
    "grep": ["grep -c ERROR /var/log/app/order-service.log", "wc -l /var/log/app/order-service.log"],
    "wc": ["wc -l /var/log/app/order-service.log", "grep -c ERROR /var/log/app/order-service.log"],
    "ping": ["ping -c 3 10.20.3.44", "ss -tanp", "curl -s http://127.0.0.1:8080/health"],
    "curl": ["curl -s http://127.0.0.1:8080/health", "ss -tanp", "ping -c 3 10.20.3.44"],
}

# "看哪里"：每类命令要盯住哪个字段、哪几个数字。
LINUX_FOCUS: Dict[str, str] = {
    "top": "看 %Cpu(s) 那一行的 id 列：id 高说明 CPU 没在跑满；再把 load average 与核数对上",
    "uptime": "看 load average 三个数，并与 CPU 核数对比",
    "free": "看 available 那一列——它比 free 更接近真实可用内存",
    "df": "看 Use% 列，不要只看 Used 的绝对值",
    "vmstat": "看 r（运行队列）与 wa（IO 等待）：r 大 wa 小是 CPU 瓶颈，r 小 wa 大是 IO 瓶颈",
    "iostat": "看 %util 与 await：%util 接近 100 且 await 很大，说明磁盘被打满",
    "mpstat": "看 %iowait 与 %idle",
    "dmesg": "看有没有 OOM killer 或 IO 错误的记录",
    "journalctl": "看应用自己打的 ERROR 行",
    "ps": "看进程的 RSS 与 CPU 占用，找出异常的那一个",
    "lsof": "看哪个进程打开的文件多",
    "cat_proc": "看 /proc/sys/fs/file-nr 的三个数字：已分配、空闲、上限",
    "cat_log": "看日志里的错误原文",
    "ls_proc": "数一数 /proc/<pid>/fd 下的条目数——那就是这个进程持有的句柄数",
    "cat": "看这个文件里的关键计数",
    "ls": "看这个路径下有什么",
    "ulimit": "看进程级 fd 上限是多少",
    "sysctl": "看系统级的 fd 总上限",
    "ss": "看 Send-Q 与重传率",
    "du": "看哪个目录占了空间",
    "grep": "看匹配到的行数与内容",
    "wc": "看行数",
    "ping": "看丢包率与时延",
    "curl": "看返回码与响应体里的错误原文",
    "other": "看输出里与故障直接相关的那几行",
}

# 会改变现场的 Linux 命令（能当修复选项）。
LINUX_MUTATING = ("systemctl", "kill", "sysctl -w", "ulimit", "rm", "truncate")

LINUX_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "systemctl": ["systemctl restart {name}", "systemctl stop {name}"],
    "kill": ["kill -9 {pid}", "systemctl restart {name}"],
}

LINUX_FALLBACK_DISTRACTORS = [
    "systemctl restart {name}",
    "ulimit -n 1000000",
    "kill -9 {pid}",
]

# 每类命令对应的步骤标题（给玩家看的一句话）。
LINUX_TITLES: Dict[str, str] = {
    "top": "看整体负载与 CPU 水位",
    "uptime": "看 load average",
    "free": "看内存水位",
    "df": "看磁盘水位",
    "vmstat": "看运行队列与 IO 等待",
    "iostat": "看磁盘 IO 饱和度",
    "mpstat": "看各核的 CPU 分布",
    "dmesg": "看内核报错",
    "journalctl": "看应用自己打的日志",
    "ps": "看进程列表",
    "lsof": "看哪个进程打开着大量文件",
    "cat_proc": "读 /proc 里的精确计数",
    "cat_log": "看应用日志里的错误原文",
    "ls_proc": "数一数这个进程持有多少句柄",
    "cat": "读这个文件里的关键计数",
    "ls": "看这个路径下有什么",
    "ulimit": "看句柄上限是多少",
    "sysctl": "看系统级的 fd 总上限",
    "ss": "看网络连接与重传",
    "du": "看哪个目录占了空间",
    "grep": "在日志里筛出错误行",
    "wc": "数一数错误行有多少",
    "ping": "看网络通不通、丢不丢包",
    "curl": "看接口的报错原文",
    "other": "继续观察",
}


def _linux_classify(command: str) -> str:
    """给一条 Linux 命令归类。

    有些命令要按**参数**细分：`cat /proc/...` 读的是内核计数，
    `cat /var/log/...` 读的是应用日志——两者要盯的东西完全不同，
    所以分类时把路径也看进去。
    """
    c = (command or "").strip()
    parts = c.split()
    if not parts:
        return "other"
    head = parts[0]
    if head not in LINUX_COMMANDS:
        return "other"
    if head == "cat":
        target = parts[1] if len(parts) > 1 else ""
        if target.startswith("/proc"):
            return "cat_proc"
        if target.startswith("/var/log"):
            return "cat_log"
        return "cat"
    if head == "ls":
        target = parts[1] if len(parts) > 1 else ""
        if target.startswith("/proc"):
            return "ls_proc"
        return "ls"
    return head


# 技术栈档案表在文件末尾定义（STACK_PROFILES）——
# 它引用了上面那些表，放前面会因为定义顺序取不到。


def _stack_of(level: Level) -> str:
    """这一关属于哪个技术栈。不填就是 k8s。"""
    raw = getattr(level, "raw", {}) or {}
    return str(raw.get("stack") or "k8s").strip().lower()


def _profile(level: Level) -> Dict[str, Any]:
    """取这一关的技术栈档案。未知的技术栈回落到 k8s。"""
    return STACK_PROFILES.get(_stack_of(level), STACK_PROFILES["k8s"])


def _mysql_classify(command: str) -> str:
    """给一条 MySQL 命令归类。

    MySQL 的命令都是 `mysql -e 'SQL'`，所以分类要看 **SQL 动词**——
    SHOW PROCESSLIST 与 SHOW GLOBAL STATUS 是完全不同的两件事。
    """
    c = (command or "").strip()
    low = c.lower()
    if "show full processlist" in low or "show processlist" in low:
        return "processlist"
    if "show engine innodb status" in low:
        return "innodb"
    if "show global status" in low or "show status" in low:
        return "status"
    if "show variables" in low or "show global variables" in low:
        return "variables"
    if "show replica status" in low or "show slave status" in low:
        return "replica"
    if low.startswith("explain") or " explain " in low:
        return "explain"
    if low.startswith("kill"):
        return "kill"
    if low.startswith("select"):
        return "select"
    return "other"


def _redis_classify(command: str) -> str:
    """给一条 Redis 命令归类。"""
    c = (command or "").strip()
    low = c.lower()
    if "--bigkeys" in low:
        return "bigkeys"
    for token, kind in (("slowlog", "slowlog"), ("memory usage", "memory"),
                        ("info", "info"), ("config get", "config"),
                        ("config set", "config"), ("client", "client"),
                        ("dbsize", "dbsize"), ("keys", "keys"),
                        ("del", "del"), ("unlink", "del")):
        if token in low:
            return kind
    return "other"


def _kafka_classify(command: str) -> str:
    """给一条 Kafka 命令归类。"""
    c = (command or "").strip().lower()
    if "consumer-groups" in c:
        return "consumer_groups"
    if "topics" in c:
        return "topics"
    if "getoffsetshell" in c:
        return "offset"
    if "configs" in c:
        return "configs"
    return "other"


def _jvm_classify(command: str) -> str:
    """给一条 JVM 命令归类。"""
    c = (command or "").strip().lower()
    head = c.split()[0] if c.split() else ""
    if head in ("jstack", "jstat", "jcmd", "jmap", "jps"):
        return head
    return "other"


def _net_classify(command: str) -> str:
    """给一条网络命令归类。"""
    c = (command or "").strip().lower()
    head = c.split()[0] if c.split() else ""
    if head in ("dig", "nslookup", "host", "ping", "traceroute", "curl",
                "openssl", "nc", "telnet"):
        return head
    return "other"


def _release_classify(command: str) -> str:
    """给一条发布/变更命令归类。"""
    c = (command or "").strip().lower()
    head = c.split()[0] if c.split() else ""
    if head in ("deployctl", "releasectl"):
        sub = c.split()[1] if len(c.split()) > 1 else ""
        if sub in ("history", "revisions"):
            return "deployctl"
        if sub == "canary":
            return "deployctl"
        return "deployctl"
    if head in ("helm",):
        return "helm"
    if head in ("mvn", "gradle"):
        return "mvn"
    if head == "diff":
        return "diff"
    if head == "cat":
        return "cat"
    return "other"


def _generic_is_wellformed(commands: List[str]):
    """造一个"这条命令语法完整吗"的判定函数。

    候选动作会被玩家当成真的建议来读，语法残缺的命令会让人困惑。
    这里做最基本的形式检查：命令名在所属技术栈的命令表里、
    需要参数的命令（kill / KILL / systemctl）参数不能少。
    """
    def check(command: str) -> bool:
        c = (command or "").strip()
        if not c:
            return False
        parts = c.split()
        head = parts[0]
        # MySQL 的命令都是 `mysql -e 'SQL'`，头是 mysql
        if head not in commands:
            return False
        if head in ("kill", "systemctl", "sysctl") and len(parts) < 2:
            return False
        return True
    return check


def _generic_is_mutating(tokens: List[str]):
    """造一个"这条命令会不会改变现场"的判定函数。

    不同技术栈的修改型命令形态不同（mysql -e 'KILL ...'、redis-cli DEL ...），
    但判定方式一样：命令以这些前缀之一开头就算会改现场。
    """
    def check(command: str) -> bool:
        c = (command or "").strip()
        if not c:
            return False
        for token in tokens:
            if c.startswith(token):
                return True
        return False
    return check


def _linux_is_mutating(command: str) -> bool:
    """这条 Linux 命令会不会改变现场。"""
    c = (command or "").strip()
    if not c:
        return False
    for token in LINUX_MUTATING:
        if c.startswith(token + " ") or c == token:
            return True
    return False


def _linux_is_wellformed(command: str) -> bool:
    """Linux 命令的语法完整性检查。

    只做最基本的形式检查——命令名存在、参数不为空——
    ���则候选动作里会出现看起来就不该存在的命令。
    """
    c = (command or "").strip()
    if not c:
        return False
    parts = c.split()
    if parts[0] not in LINUX_COMMANDS:
        return False
    if parts[0] in ("kill", "systemctl", "sysctl") and len(parts) < 2:
        return False
    return True


def _classify(command: str) -> str:
    """给一条 kubectl 命令归类，用于排序与挑选候选动作。"""
    c = (command or "").strip()
    if "set env" in c:
        return "set_env"
    if "set image" in c:
        return "set_image"
    if c.startswith("kubectl patch") or c.startswith("kubectl apply"):
        return "patch" if "patch" in c else "apply"
    if "scale" in c:
        return "scale"
    if c.startswith("kubectl exec"):
        return "exec"
    if "describe pod" in c:
        return "describe_pod"
    if "describe deployment" in c:
        return "describe_deployment"
    if "describe service" in c or "describe svc" in c:
        return "describe_service"
    if "get pods" in c or "get pod " in c:
        return "get_pods"
    if "get events" in c:
        return "get_events"
    if "get endpoints" in c:
        return "get_endpoints"
    if "get quota" in c or "get resourcequota" in c:
        return "get_quota"
    if "get nodes" in c:
        return "get_nodes"
    if "get configmap" in c:
        return "get_configmaps"
    if "get lease" in c:
        return "get_leases"
    if "logs" in c:
        return "logs"
    return "other"


def _order_of(command: str, table: List[Tuple[str, int]],
              classify: Optional[Callable[[str], str]] = None) -> int:
    kind = (classify or _classify)(command)
    for name, rank in table:
        if name == kind:
            return rank
    return table[-1][1]


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for it in items:
        key = it.strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _red_herring_commands(level: Level) -> List[str]:
    """把关卡里声明的红鲱鱼转成"玩家可能会敲的"命令。

    **显式声明优先**：非 k8s 技术栈的候选命令没法从中文描述里猜出来
    （"以为内存不够，去加内存"猜不出具体该敲哪条命令），
    所以关卡可以在顶层写 `red_herring_commands:` 直接列出。
    """
    declared = (getattr(level, "raw", {}) or {}).get("red_herring_commands")
    if isinstance(declared, list):
        out = [str(c).strip() for c in declared if str(c).strip()]
        if out:
            return _dedupe(out)
    if _stack_of(level) != "k8s":
        # 非 k8s 关卡没有通用猜测逻辑——kubectl 形态对它们不适用。
        # 关卡没写 red_herring_commands 时就没有干扰项，
        # 这比硬凑几条不相关的命令要好。
        return []
    raw = level.raw.get("incident", {}).get("red_herrings") or []
    ns = level.raw.get("lab", {}).get("namespace", "ecommerce-prod")
    out: List[str] = []
    for item in raw:
        if isinstance(item, dict):
            what = str(item.get("what", ""))
        else:
            what = str(item)
        low = what.lower()
        if "重启" in what or "restart" in low or "重建" in what:
            out.append("kubectl get pods -n %s" % ns)
        elif "扩容" in what or "scale" in low or "副本" in what:
            out.append("kubectl scale deployment -n %s --replicas=5" % ns)
        elif "镜像" in what or "image" in low:
            out.append("kubectl set image deployment -n %s app=app:latest" % ns)
        elif "日志" in what or "log" in low:
            out.append("kubectl logs -n %s" % ns)
        elif "内存" in what or "memory" in low or "oom" in low:
            out.append("kubectl top pods -n %s" % ns)
        elif "节点" in what or "node" in low:
            out.append("kubectl get nodes")
        elif "dns" in low or "core" in low or "解析" in what:
            out.append("kubectl get pods -n %s -o wide" % ns)
        elif "端口" in what or "port" in low:
            out.append("kubectl get svc -n %s" % ns)
        elif "回滚" in what or "rollback" in low:
            out.append("kubectl rollout undo deployment -n %s" % ns)
        elif "探针" in what or "probe" in low:
            out.append("kubectl describe deployment -n %s" % ns)
        elif "配额" in what or "quota" in low:
            out.append("kubectl get resourcequota -n %s" % ns)
        else:
            out.append("kubectl get pods -n %s" % ns)
    return _dedupe(out)


def build_steps(level: Level, salt: str = "") -> List[Dict[str, Any]]:
    """把关卡的 checks 编译成有序的排查步骤。

    每一步的形状：
      {
        "id":         步骤标识（用于前端做 key）
        "kind":       diagnosis | fix
        "title":      这一步在做什么（中文，给玩家看）
        "command":    正确动作的命令
        "description":这一条断言在说什么（来自 check.description）
        "check_ids":  对应的 check id 列表
        "choices":    候选动作列表，每项 {command, label, correct}
        "hint":       这一步的提示（若有）
      }

    **同一条命令可能对应多条断言**（比如 L01 有两条断言都靠 get events）。
    所以这里先按命令聚合，再排序——否则玩家会看到两个一模一样的步骤，
    每个只差一点，纯属噪音。
    """
    ns = level.raw.get("lab", {}).get("namespace", "ecommerce-prod")
    profile = _profile(level)
    classify = profile["classify"]
    rh_cmds = _red_herring_commands(level)
    hints = level.raw.get("hints") or {}
    hint_texts = []
    for k in sorted(hints.keys(), key=lambda x: str(x)):
        v = hints[k]
        if isinstance(v, dict):
            hint_texts.append(str(v.get("text", "")))
        else:
            hint_texts.append(str(v))

    # 决策关（设计/混沌/机制）：观察步照旧 + 若干决策步，无 fix 步。
    # 决策步任何选择都推进，评分只看终态 rubric checks。
    if level.raw.get("mode") == "decision":
        return _decision_steps(level, salt, ns, profile, classify, rh_cmds, hint_texts)

    steps: List[Dict[str, Any]] = []

    diag_groups = _group_by_command(
        [c for c in level.checks if c.category == "diagnosis"],
        profile["diagnosis_order"], classify)
    for idx, (command, checks) in enumerate(diag_groups):
        steps.append({
            "id": "d%d" % idx,
            "kind": "diagnosis",
            "title": _diagnosis_title(checks[0], profile, classify),
            "command": command,
            "description": "\n".join(c.description or c.name for c in checks),
            "check_ids": [c.id for c in checks],
            "choices": _choices_for(command, rh_cmds, ns, profile, salt, level),
            "focus": _step_focus(level, checks, command, profile, classify),
            "hint": hint_texts[0] if idx == 0 and hint_texts else "",
            **_reasoning_fields("\n".join(c.why for c in checks if c.why),
                                "\n".join(c.read for c in checks if c.read),
                                _union_knowledge(checks),
                                [c.description or c.name for c in checks], level),
        })

    # ---- 修复阶段：只有一步 -------------------------------------------
    #
    # 这里与前面的诊断步骤结构上不同，原因是**修法不是"查"出来的，是"选"出来的**。
    # 关卡 YAML 里的 fix 类 check 全部是**验证**命令（get pods / get endpoints），
    # 它们不是修复动作，只是用来确认"修好了"。
    # 真正的修复动作在 solution.fix_command 里。
    #
    # 所以网页上正确的玩法是：
    #   1. 若干步诊断（每步从候选里挑一条去查）
    #   2. **一步修复**（从候选修复动作里挑一条去改）
    #   3. 自动验证（不需要玩家点，跑一遍 fix 类 check 确认）
    #
    # 如果把验证命令也做成"让玩家点"的步骤，玩家会看到"请你选择一条命令
    # 来看 Pod 状态"这种荒谬的步骤——那不是排查，是考试填空。
    fix_checks = [c for c in level.checks if c.category == "fix"]
    if fix_checks:
        fix_cmd = _solution_fix_command(level)
        steps.append({
            "id": "fix",
            "kind": "fix",
            "title": "动手修复",
            "command": fix_cmd,
            "description": "定位到根因之后，选择一个修复动作。",
            "check_ids": [c.id for c in fix_checks],
            "choices": _repair_choices(fix_cmd, rh_cmds, ns,
                                       _level_deployment_name(level)
                                       or _level_service_name(level),
                                       profile,
                                       _repair_extra_fields(level, fix_cmd, profile),
                                       salt),
            "focus": FIX_FOCUS,
            "hint": hint_texts[1] if len(hint_texts) > 1 else "",
            **_fix_reasoning_fields(level, fix_checks),
        })
    return steps


def _decision_steps(level: Level, salt: str, ns: str, profile: Dict[str, Any],
                    classify: Callable, rh_cmds: List[str],
                    hint_texts: List[str]) -> List[Dict[str, Any]]:
    """决策关的步骤编译：观察步 + decisions 声明的决策步。

    决策步的 choices 直接来自选项表，reference: true 编译为 correct——
    但 correct 只在 probe 下暴露（_public_step），正常游玩前端拿不到，
    且服务器对决策步任何选择都推进：权衡不是误判，没有唯一正确解。
    参考链的 correct 标记是给 regress_web/probe 走满分路径用的。
    """
    steps: List[Dict[str, Any]] = []
    diag_groups = _group_by_command(
        [c for c in level.checks if c.category == "diagnosis"],
        profile["diagnosis_order"], classify)
    for idx, (command, checks) in enumerate(diag_groups):
        steps.append({
            "id": "d%d" % idx,
            "kind": "diagnosis",
            "title": _diagnosis_title(checks[0], profile, classify),
            "command": command,
            "description": "\n".join(c.description or c.name for c in checks),
            "check_ids": [c.id for c in checks],
            "choices": _choices_for(command, rh_cmds, ns, profile, salt, level),
            "focus": _step_focus(level, checks, command, profile, classify),
            "hint": hint_texts[0] if idx == 0 and hint_texts else "",
            **_reasoning_fields("\n".join(c.why for c in checks if c.why),
                                "\n".join(c.read for c in checks if c.read),
                                _union_knowledge(checks),
                                [c.description or c.name for c in checks], level),
        })
    for idx, d in enumerate(level.raw.get("decisions") or []):
        options = d.get("options") or []
        choices = [{"command": str(o.get("command") or ""),
                    "label": str(o.get("label") or o.get("command") or ""),
                    "correct": bool(o.get("reference"))} for o in options]
        random.Random("%s|dec|%s" % (salt, d.get("id"))).shuffle(choices)
        ref_cmd = ""
        if options:
            ref = next((o for o in options if o.get("reference")), options[0])
            ref_cmd = str(ref.get("command") or "")
        steps.append({
            "id": "dec%d" % idx,
            "kind": "decision",
            "title": str(d.get("title") or ""),
            "command": ref_cmd,
            "description": str(d.get("prompt") or ""),
            "check_ids": [],
            "choices": choices,
            "focus": str(d.get("focus") or profile["focus"].get(
                "decide", profile["focus"].get("other", ""))),
            "hint": "",
            **_decision_reasoning(d, level),
        })
    return steps


def _union_knowledge(checks) -> List[str]:
    kids: List[str] = []
    for c in checks:
        for k in c.knowledge:
            if k not in kids:
                kids.append(k)
    return kids


def _resolve_knowledge(kids: List[str], level) -> List[Dict[str, str]]:
    import knowledge_api
    titles = {t["id"]: t["title"] for t in knowledge_api.load_topics()}
    return [{"id": k, "title": titles.get(k, k)} for k in kids]


def _reasoning_fields(why: str, read: str, kids: List[str],
                      descriptions: List[str], level) -> Dict[str, Any]:
    """决策时刻推理链：先算 authored 再注兜底（三路径 doAction/freeRun/probe 一致）。

    兜底不是占位：why 降为判据句、read 降为判据含义段、knowledge 降为关卡级
    知识点；前端头部措辞从「推理链」降为「本步判据」，同构同色不标占位。
    """
    import deep_content
    import knowledge_api
    authored = bool(why and read)
    if not why:
        why = "\n".join(d for d in descriptions if d)
    if not read:
        parts = []
        for d in descriptions:
            obs, meaning = deep_content._split_judgement(d)
            parts.append(meaning or obs or d)
        read = "\n".join(p for p in parts if p)
    if not kids:
        kids = [t["id"] for t in knowledge_api.level_map().get(level.id, [])[:4]]
    return {"why": why, "read": read,
            "knowledge": _resolve_knowledge(kids, level), "authored": authored}


def _fix_reasoning_fields(level, fix_checks) -> Dict[str, Any]:
    fr = level.raw.get("fix_reasoning") or {}
    descs = [c.description or c.name for c in fix_checks]
    return _reasoning_fields(str(fr.get("why") or ""), str(fr.get("read") or ""),
                             [str(k) for k in (fr.get("knowledge") or []) if k],
                             descs, level)


def _decision_reasoning(d: Dict[str, Any], level) -> Dict[str, Any]:
    """决策步推理链：条目级 why/read/knowledge；兜底 why=prompt、read=参考项 tradeoff。"""
    import knowledge_api
    ref = next((o for o in (d.get("options") or []) if o.get("reference")), None)
    why = str(d.get("why") or "") or str(d.get("prompt") or "")
    read = str(d.get("read") or "") or str((ref or {}).get("tradeoff") or "") \
        or str(d.get("prompt") or "")
    kids = [str(k) for k in (d.get("knowledge") or []) if k]
    authored = bool(d.get("why") and d.get("read"))
    if not kids:
        kids = [t["id"] for t in knowledge_api.level_map().get(level.id, [])[:4]]
    return {"why": why, "read": read,
            "knowledge": _resolve_knowledge(kids, level), "authored": authored}


def reasoning_for_command(level, salt: str, command: str,
                          upto_index: Optional[int] = None) -> Optional[Dict[str, str]]:
    """命令命中步表时附该步 read/focus；不命中返回 None（宁缺勿造）。

    候选动作路径与自由命令路径共用：注解必须锚定「实际执行的那条命令」
    对应的步骤，而不是当前期望步——选错干扰项时玩家看到的是干扰项输出，
    注解若仍讲期望步的字段就与眼前输出错配（审计 A1）。

    upto_index：只匹配当前步及之前的步骤（审计 GK-12）。决策关的观察
    干扰项恰是后续决策步的参考命令，若跨步匹配会把「未来态」注解挂到
    当前观察输出上（声称已 Mitigated/已 PASS，实际还没决策）。
    """
    steps = build_steps(level, salt)
    if upto_index is not None:
        steps = steps[:upto_index + 1]
    for st in steps:
        if st["command"] == command:
            return {"read": st.get("read", ""), "focus": st.get("focus", ""),
                    "step_id": st["id"]}
    return None


def _solution_fix_command(level: Level) -> str:
    """取出关卡声明的标准修复命令。

    normalize_level_doc 会把 solution 压成一个字符串（复盘文字 + 修复命令），
    但它把 fix_command 单独保留在 norm 的顶层，所以从 raw 里取。
    """
    cmd = level.raw.get("fix_command")
    if cmd:
        return str(cmd)
    sol = level.raw.get("solution")
    if isinstance(sol, dict):
        return str(sol.get("fix_command", "") or "")
    return ""


# 候选修复动作：每一类根因对应的正确修法，与几条真实的错误修法。
# 错误修法取自关卡的红鲱鱼——它们是真实事故里最常见的"改了没用"的动作。
REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "set_env": [
        "kubectl set image deployment/{name} {container}=registry/{name}:latest",
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
    ],
    "set_image": [
        "kubectl set env deployment/{name} -n {ns} DEBUG=true",
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
    ],
    "patch": [
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
    "apply": [
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
    "scale": [
        "kubectl set env deployment/{name} -n {ns} DEBUG=true",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
}


def _repair_choices(correct: str, red_herrings: List[str], ns: str,
                     dep_name: str = "",
                     profile: Optional[Dict[str, Any]] = None,
                     extra: Optional[Dict[str, Any]] = None,
                     salt: str = "") -> List[Dict[str, Any]]:
    """为修复步骤生成候选修复动作。

    候选只从**真的会改动现场**的动作里挑（k8s 是 set/patch/apply/scale/rollout，
    Linux 是 systemctl/kill/sysctl -w）。观察类命令（get/logs/free/top）不能作为
    修复选项——那是"查"，不是"改"，放在这里会让玩家以为自己修了却什么都没发生。

    extra 是额外的模板变量（不同技术栈需要的占位符不同，
    比如发布场景的模板里有 {revision}）。
    """
    profile = profile or STACK_PROFILES["k8s"]
    is_mutating = profile.get("mutating") or _is_mutating
    is_wellformed = profile.get("wellformed") or _is_wellformed
    choices: List[Dict[str, Any]] = [{
        "command": correct,
        "label": _short_label(correct),
        "correct": True,
    }]
    kind = profile["classify"](correct)
    name = _target_name(correct) or dep_name
    if name in ("app", ""):
        name = dep_name or "app"
    container = _container_name(correct) or "app"
    fields = {
        "ns": ns,
        "name": name,
        "container": container,
        "pid": _repair_pid(correct),
    }
    fields.update(extra or {})
    picked: List[str] = []
    for tmpl in profile["repair_alternatives"].get(kind, []):
        try:
            cmd = tmpl.format(**fields)
        except KeyError:
            continue
        if cmd == correct or cmd in picked:
            continue
        if not is_mutating(cmd) or not is_wellformed(cmd):
            continue
        picked.append(cmd)
    # 红鲱鱼里只有"确实会改动现场"的命令才配当修复选项
    for cmd in red_herrings:
        if cmd == correct or cmd in picked:
            continue
        if not is_mutating(cmd) or not is_wellformed(cmd):
            continue
        picked.append(cmd)
        if len(picked) >= 3:
            break
    for cmd in picked[:3]:
        choices.append({
            "command": cmd,
            "label": _short_label(cmd),
            "correct": False,
        })
    # 至少给两个干扰项：只有一个干扰项会让"选错"变成送分题，
    # 玩家不需要理解任何东西，随便挑一个就有 50% 概率对。
    if len(choices) < 3:
        for tmpl in profile["fallback_distractors"]:
            try:
                try:
                    cmd = tmpl.format(**fields)
                except KeyError:
                    continue
            except KeyError:
                # 模板需要的字段本关修复命令里没有（如新命令不含 revision）：
                # 跳过该干扰项，而不是让整关 build_steps 崩掉。
                continue
            if cmd == correct or any(c["command"] == cmd for c in choices):
                continue
            choices.append({
                "command": cmd,
                "label": _short_label(cmd),
                "correct": False,
            })
            if len(choices) >= 3:
                break
    # 正确项位置按会话种子洗牌：永远点第一个就能全通是设计缺陷。
    random.Random("%s|%s" % (salt, correct)).shuffle(choices)
    return choices


def _repair_pid(command: str) -> str:
    """从修复命令里认出目标 pid（Linux 的 kill 需要它）。"""
    m = re.search(r"\b(\d{2,6})\b", command or "")
    return m.group(1) if m else "3871"


# 兜底的干扰项：这些动作在任何一关里都是"改了但没用"的，
# 因为它们改的不是根因所在的那个维度。
FALLBACK_DISTRACTORS: List[str] = [
    "kubectl scale deployment/{name} -n {ns} --replicas=5",
    "kubectl rollout undo deployment/{name} -n {ns}",
    "kubectl set env deployment/{name} -n {ns} DEBUG=true",
    "kubectl set image deployment/{name} {container}=registry/{name}:latest",
]


def _is_wellformed(command: str) -> bool:
    """一条修复命令是否语法完整。

    候选动作会被玩家当成真的建议来读，语法残缺的命令会让人困惑
    （"kubectl set image deployment -n ns app=app:latest" 缺了目标名）。
    """
    c = (command or "").strip()
    if not c.startswith("kubectl "):
        return False
    if "set image" in c:
        parts = c.split()
        # set image 需要 <target> <container>=<image> 两段
        if len(parts) < 4:
            return False
        if "/" not in parts[2] and "=" not in parts[2]:
            return False
        if "=" not in parts[3]:
            return False
    if "set env" in c:
        if len(c.split()) < 4:
            return False
    if "rollout undo" in c:
        if "deployment/" not in c:
            return False
    if "scale" in c:
        if "deployment/" not in c:
            return False
    if "patch" in c or "apply" in c:
        if "deployment/" not in c and "service/" not in c and "-f " not in c:
            return False
    return True


def _is_mutating(command: str) -> bool:
    """判断一条命令会不会改动集群状态。"""
    c = (command or "").strip()
    return any(c.startswith(p) for p in (
        "kubectl set ", "kubectl patch ", "kubectl apply ", "kubectl scale ",
        "kubectl rollout ", "kubectl delete ",
    ))


def _repair_extra_fields(level: Level, correct: str = "",
                         profile: Optional[Dict[str, Any]] = None
                         ) -> Dict[str, Any]:
    """修复选项模板里用到的额外变量（按技术栈不同）。

    发布场景的模板里有 {revision}、Redis 场景里有 {key}——
    这些值来自关卡的故障声明或标准解法本身，不是命令行能推出来的。

    取值的优先级：
      1. 关卡故障声明的 params（带别名映射）；
      2. **标准解法命令本身**——`deployctl rollback 13` 里的 13 就是
         {revision}，`redis-cli UNLINK report:sku:daily:20261110` 里的
         key 就是 {key}。这是最可靠的来源：关卡作者写解法时用的就是它。
    """
    raw = getattr(level, "raw", {}) or {}
    params = (raw.get("fault") or {}).get("params") or {}
    fields: Dict[str, Any] = {}
    # 参数名与模板占位符不一定同名，做一层别名映射
    aliases = {
        "revision": ("revision",),
        "key": ("key", "bigkey_name", "hog_key", "bigkey"),
        "pid": ("pid",),
        "host": ("host", "target_host"),
        "service": ("service", "target_service"),
        "table": ("table",),
    }
    for name, sources in aliases.items():
        for src in sources:
            if params.get(src):
                fields[name] = str(params[src])
                break
    if profile is not None:
        fields.update(_infer_placeholders(profile, correct, fields))
    return fields


def _infer_placeholders(profile: Dict[str, Any], correct: str,
                        known: Dict[str, Any]) -> Dict[str, Any]:
    """从标准解法命令里推断模板里还缺的占位符。

    只处理两种最常见的：
      - {revision} / {pid}：解法里最后一个纯数字 token
      - {key}：解法里带冒号的 token（Redis 的 key 都长这样）
    """
    if not correct:
        return {}
    needed = set()
    for group in ("repair_alternatives", "fallback_distractors"):
        for tmpls in (profile.get(group) or {}).values() if group == "repair_alternatives" \
                else [profile.get(group) or []]:
            for tmpl in tmpls:
                needed.update(re.findall(r"\{(\w+)\}", tmpl))
    needed = {n for n in needed if n not in known}
    if not needed:
        return {}
    tokens = correct.split()
    numbers = [t for t in tokens if t.isdigit()]
    keys = [t for t in tokens if ":" in t]
    out: Dict[str, Any] = {}
    for name in needed:
        if name in ("revision", "pid") and numbers:
            out[name] = numbers[-1]
        elif name == "key" and keys:
            out[name] = keys[-1]
    return out


def _level_service_name(level: Level) -> str:
    """这一关要处置的服务名（非 k8s 关卡用）。

    非 k8s 关卡的修复动作长这样：`systemctl restart order-service`，
    里面的服务名要从关卡的模拟环境里找——
    故障针对的那台主机上跑着哪个服务，就是哪个。
    """
    raw = getattr(level, "raw", {}) or {}
    fault = raw.get("fault") or {}
    host = str(fault.get("target_host") or "")
    for svc in (raw.get("environment") or {}).get("services") or []:
        if not isinstance(svc, dict):
            continue
        name = str(svc.get("name") or "")
        if not name:
            continue
        if host and str(svc.get("host") or "") == host:
            return name
    return str(fault.get("target_service") or "")


def _level_deployment_name(level: Level) -> str:
    """取出关卡主 Deployment 的名字，用于生成候选修复命令。"""
    name = level.raw.get("target_deployment") or ""
    if name:
        return str(name)
    fault = level.raw.get("fault", {}) or {}
    if isinstance(fault, dict) and fault.get("target_deployment"):
        return str(fault["target_deployment"])
    return ""


def _target_name(command: str) -> str:
    """从命令里取出目标资源名。"""
    m = re.search(r"deployment/([A-Za-z0-9][A-Za-z0-9.-]*)", command or "")
    if m:
        return m.group(1)
    m = re.search(r"service/([A-Za-z0-9][A-Za-z0-9.-]*)", command or "")
    if m:
        return m.group(1)
    return "app"


def _container_name(command: str) -> str:
    """从 set image 命令里取出容器名。"""
    m = re.search(r"set image\s+\S+\s+([A-Za-z0-9][A-Za-z0-9.-]*)=", command or "")
    return m.group(1) if m else ""


def _group_by_command(checks: List[Check],
                      table: List[Tuple[str, int]],
                      classify: Optional[Callable[[str], str]] = None
                      ) -> List[Tuple[str, List[Check]]]:
    """按命令把断言聚合成组，并按教学顺序排序。

    组内保留断言的原有顺序；排序用组内第一条断言的命令类型决定。
    """
    buckets: Dict[str, List[Check]] = {}
    order: List[str] = []
    for c in checks:
        key = c.command.strip()
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(c)
    pairs = [(cmd, buckets[cmd]) for cmd in order]
    pairs.sort(key=lambda p: _order_of(p[0], table, classify))
    return pairs


# 每类观察动作在输出里该看什么。
#
# 没有这个，玩家点了命令之后只看到一大段 kubectl 输出，
# 不知道该盯哪一行——那就还是"泛泛而谈"。
# 这一层把"看哪里"明确说出来，是从"点命令"到"会看输出"的关键一跳。
FOCUS: Dict[str, str] = {
    "get_pods": "看 READY 列（几比几）、STATUS 列（Running / CrashLoopBackOff / Pending / ImagePullBackOff）、RESTARTS 列（重启了几次）。故障现场这三列组合能区分故障阶段；健康现场三列是基线读数，留作后续对照。",
    "get_events": "看 REASON 列（BackOff / Failed / ErrImagePull / FailedScheduling / Unhealthy）和 MESSAGE 列的具体措辞。reason 是分类，message 才是病因。",
    "describe_pod": "看 Containers 段的 State 与 Restart Count、Conditions 段的 Ready。有 Last State 时看 Exit Code（1 是应用自己崩的，137 是被 SIGKILL，143 是被 SIGTERM）；健康 Pod 没有 Last State，重点核对 Ready 与探针定义。再看 Events 段与 Environment。",
    "describe_deployment": "看 Pod Template 段的 Environment（缺哪个变量）、Containers 段的 Image（tag 对不对）、Ports（容器监听哪个端口）、Probes（探针路径与端口）、Mounts（引用的 ConfigMap/PVC 在不在）。",
    "describe_service": "看 Selector（选中的标签与 Pod 标签是否一致）与 Ports 里的 targetPort（转发到容器的哪个端口）。",
    "get_endpoints": "看 ENDPOINTS 列：有地址说明 Service 选到了 Pod；显示 <none> 说明选择器没匹配上任何 Pod。",
    "get_quota": "看 REQUEST 与 LIMIT 每一列里 used 对 hard 的比值：used 贴着 hard 就说明该类配额用满了，新 Pod 会被准入控制直接拒绝（FailedCreate）。",
    "get_nodes": "看 STATUS（NodeReady/SchedulingDisabled）、TAINTS（污点会挡住没有对应容忍的 Pod）、ALLOCATABLE（真正能分配的量）。",
    "get_configmaps": "看 NAME 列里有没有目标对象。没有就是对象缺失；有的话再看 DATA 列的 key 数量，key 缺了是另一种故障。",
    "get_leases": "看 HOLDER（当前持有者是谁）；AGE 是对象年龄。租约是否还在续期要 describe lease 看 Renew Time 与 Holder Identity。",
    "logs": "看最后几行：有没有 ERROR/WARN 堆栈、业务处理记录停在什么时刻。有堆栈时最深层的 Caused by 通常才是根因（包裹异常的第一行只是表层）；没有错误但业务记录停更、只剩探针访问，说明请求根本没到应用层，方向转向网络/准入而不是应用崩溃。",
    "other": "对照现场的其它线索，判断它是否指向本次故障。",
}

# 修复步骤该关注什么
FIX_FOCUS = "确认这条动作是否真的改到了根因所在的那一层。改完再观察一次现象是否消失——没消失说明改错地方了。"


def _step_focus(level: Level, checks: List[Any], command: str,
                profile: Dict[str, Any], classify: Callable[[str], str]) -> str:
    """check 级作者化 focus 优先，缺省回退命令类型通用表。

    通用表只是兜底：它按命令类型写，不区分健康现场与故障现场
    （审计 A10：健康 Pod 没有 Last State，通用表却让玩家找 Exit Code）。
    关卡作者可在 check 上写 focus 字段覆盖。
    """
    doc = _original_doc(level)
    raw_checks = {str(c.get("id")): c for c in (doc.get("checks") or [])
                  if isinstance(c, dict)}
    for c in checks:
        rc = raw_checks.get(c.id)
        if rc and str(rc.get("focus") or "").strip():
            return str(rc["focus"])
    return profile["focus"].get(classify(command),
                                profile["focus"].get("other", ""))


def _diagnosis_title(check: Check, profile: Optional[Dict[str, Any]] = None,
                     classify: Optional[Callable[[str], str]] = None) -> str:
    """给一条诊断断言起一个人话标题。

    技术栈不同，标题也不同：k8s 的"看 Pod 现在的状态"对 Linux 关卡没有意义，
    所以每个技术栈档案自带一张标题表。
    """
    if profile is not None:
        titles = profile.get("titles") or {}
        if titles:
            kind = (classify or profile["classify"])(check.command)
            return titles.get(kind, titles.get("other", "继续观察"))
    cmd = check.command
    if "get pods" in cmd:
        return "看 Pod 现在的状态"
    if "get events" in cmd:
        return "看事件流：发生了什么"
    if "describe pod" in cmd:
        return "看 Pod 详情"
    if "describe deployment" in cmd:
        return "看 Deployment 模板"
    if "describe service" in cmd or "describe svc" in cmd:
        return "看 Service 配置"
    if "get endpoints" in cmd:
        return "看 Service 的后端"
    if "get quota" in cmd or "resourcequota" in cmd:
        return "看命名空间配额"
    if "get nodes" in cmd:
        return "看节点"
    if "get configmap" in cmd:
        return "看配置对象"
    if "get lease" in cmd:
        return "看租约 Lease"
    if "logs" in cmd:
        return "看容器日志"
    return "继续观察"


def _fix_title(check: Check) -> str:
    cmd = check.command
    if "set env" in cmd:
        return "补上缺失的环境变量"
    if "set image" in cmd:
        return "换掉拉不到的镜像"
    if "patch" in cmd:
        return "修改配置"
    if "apply" in cmd:
        return "提交修正后的清单"
    if "scale" in cmd:
        return "调整副本数"
    return "执行修复动作"


def _level_pod_name(level: Level) -> str:
    """从关卡断言命令里取主 Pod 名（干扰项模板补名用）。"""
    for c in level.checks:
        m = re.search(r"(?:describe pod|logs|exec) (\S+)", c.command)
        if m and not m.group(1).startswith("-"):
            return m.group(1)
    return ""


def _fill_object_names(cmd: str, level: Optional[Level], correct: str = "") -> str:
    """干扰项模板里 describe pod/logs/set image 等缺对象名会生成必报错的坏命令。

    坏命令当干扰项教不了任何东西（玩家点了只看到用法错误），
    按关卡主对象补名，让干扰项是「方向错但命令合法」的真实误判。
    主对象取不到时从本步正确命令里提取兜底（审计 A8：L01 的 YAML 红鲱鱼
    缺名且 target 声明取不到，漏补产出必报错命令）。
    """
    pod = _level_pod_name(level) if level is not None else ""
    dep = _level_deployment_name(level) if level is not None else ""
    svc = _level_service_name(level) if level is not None else ""
    if correct:
        if not dep:
            m = re.search(r"deployment/([A-Za-z0-9][A-Za-z0-9.-]*)", correct)
            if not m:
                m = re.search(r"describe deployment ([A-Za-z0-9][A-Za-z0-9.-]*)", correct)
            if m:
                dep = m.group(1)
        if not pod:
            m = re.search(r"(?:describe pod|logs) ([A-Za-z0-9][A-Za-z0-9.-]*)", correct)
            if m:
                pod = m.group(1)
        if not svc:
            m = re.search(r"(?:describe svc|describe service|get endpoints) ([A-Za-z0-9][A-Za-z0-9.-]*)", correct)
            if m:
                svc = m.group(1)
    if pod:
        cmd = cmd.replace("describe pod -n", "describe pod %s -n" % pod)
        # selector 形态的 logs（-l app=x）不需要 Pod 名，补名反而破坏命令
        if not re.search(r"(-l |--selector)", cmd):
            cmd = cmd.replace("logs -n", "logs %s -n" % pod)
    if dep:
        cmd = cmd.replace("describe deployment -n", "describe deployment %s -n" % dep)
        cmd = cmd.replace("set image deployment -n", "set image deployment/%s -n" % dep)
        cmd = cmd.replace("scale deployment -n", "scale deployment/%s -n" % dep)
        cmd = cmd.replace("rollout undo deployment -n", "rollout undo deployment/%s -n" % dep)
    if svc:
        cmd = cmd.replace("describe svc -n", "describe svc %s -n" % svc)
        cmd = cmd.replace("describe service -n", "describe service %s -n" % svc)
        cmd = cmd.replace("get endpoints -n", "get endpoints %s -n" % svc)
    return cmd


def _choices_for(correct: str, red_herrings: List[str], ns: str,
                 profile: Optional[Dict[str, Any]] = None,
                 salt: str = "",
                 level: Optional[Level] = None) -> List[Dict[str, Any]]:
    """为一步生成候选动作：1 个正确 + 若干个真实的误判方向。"""
    profile = profile or STACK_PROFILES["k8s"]
    choices: List[Dict[str, Any]] = []
    choices.append({
        "command": correct,
        "label": _short_label(correct),
        "correct": True,
    })
    pool = [_fill_object_names(str(rh).replace("{ns}", ns), level, correct)
            for rh in red_herrings]
    # 再补两条同阶段的常见动作，让选项不至于只有 3 个、也不至于太多
    kind = profile["classify"](correct)
    for extra in profile["common_choices"].get(kind, []):
        pool.append(_fill_object_names(extra.replace("{ns}", ns), level, correct))
    picked: List[str] = []
    for cmd in pool:
        if cmd == correct or cmd in picked:
            continue
        # 最终守门：补名后仍缺对象名的命令必报错，不当干扰项
        # （service 类关卡取不到 Pod 名时 logs 模板补不上，宁可少一个选项）。
        # logs 带 -l/--selector 时不需要 Pod 名，是合法命令，不剔除。
        if re.search(r"(describe pod|describe deployment|set image deployment|scale deployment|rollout undo deployment) -n", cmd):
            continue
        if re.search(r"logs -n", cmd) and not re.search(r"(-l |--selector)", cmd):
            continue
        picked.append(cmd)
        if len(picked) >= 3:
            break
    for cmd in picked:
        choices.append({
            "command": cmd,
            "label": _short_label(cmd),
            "correct": False,
        })
    random.Random("%s|%s" % (salt, correct)).shuffle(choices)
    return choices


def _short_label(command: str) -> str:
    """把命令压成一行短标签，给按钮用。"""
    c = (command or "").strip()
    c = re.sub(r"\s+", " ", c)
    if len(c) <= 58:
        return c
    return c[:55] + "..."


def _level_observation(level: Level) -> bool:
    """观察关：无故障注入且非决策关（Z 系/巡检关）。复盘与告警面板按此换模板。"""
    fault = level.raw.get("fault", {}) or {}
    ftype = str(fault.get("type", "")) if isinstance(fault, dict) else ""
    return ftype == "none" and level.raw.get("mode") != "decision"


def _level_severity(level: Level) -> str:
    """告警级别以关卡叙事声明为准（incident.severity），难度推导只是兜底。

    审计 A5：L01 叙事 P1→P0 而难度 2 推导出 P2「非核心」，与简报直接矛盾。
    """
    inc = level.raw.get("incident", {}) or {}
    sev = str(inc.get("severity", "")).lower()
    return sev if sev in ("p0", "p1", "p2") else ""


def level_summary(level: Level) -> Dict[str, Any]:
    """关卡列表页要的数据。"""
    steps = build_steps(level)
    diag_n = len([c for c in level.checks if c.category == "diagnosis"])
    fix_n = len([c for c in level.checks if c.category == "fix"])
    return {
        "id": level.id,
        "title": level.title,
        "stack": level.raw.get("stack", "k8s"),
        "act": level.raw.get("act", 1),
        "difficulty": level.raw.get("difficulty", 3),
        "severity": _level_severity(level),
        "observation": _level_observation(level),
        "decision": level.raw.get("mode") == "decision",
        "concept": level.raw.get("concept", ""),
        "tags": level.raw.get("tags", []) or [],
        "incident_title": level.raw.get("incident", {}).get("title", ""),
        "impact": level.raw.get("incident", {}).get("impact", ""),
        "sla_minutes": level.raw.get("incident", {}).get("sla_deadline_minutes", 30),
        "steps": len(steps),
        "diagnosis_checks": diag_n,
        "fix_checks": fix_n,
        "time_limit": level.time_limit,
    }


def _original_doc(level: Level) -> Dict[str, Any]:
    """读回关卡的**原始** YAML 文档。

    为什么不用 level.raw：
    engine.normalize_level_doc 会把关卡压扁成"briefing 是一个大字符串"的形状，
    方便命令行版打印，但网页版需要分段的原理、
    独立的 tools_intro 与 success_criteria，压缩后就取不到了。
    所以这里读原始文件，把结构化的那份拿回来。
    """
    path = getattr(level, "path", None)
    if not path or not os.path.isfile(path):
        return {}
    try:
        data = engine.load_yaml_file(path)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def level_briefing(level: Level) -> Dict[str, Any]:
    """开场页（原理 + 事故背景）要的数据。

    以**原始 YAML** 为准（见 _original_doc 的说明），
    但对两种写法都做兼容：
      - L02 之后：briefing 是映射，theory / mental_model / tools_intro 在里面；
      - L01（最早的参考关卡）：briefing 是字符串（通关标准），
        原理写在顶层的 theory 字段里。
    """
    doc = _original_doc(level)
    inc = (doc.get("incident") or level.raw.get("incident") or {})
    br = doc.get("briefing")
    if not isinstance(br, dict):
        br = {}

    def pick(key: str, default: str = "") -> str:
        for src in (br, doc, level.raw):
            val = (src or {}).get(key)
            if isinstance(val, str) and val.strip():
                return val
        return default

    criteria = br.get("success_criteria")
    if not criteria:
        criteria = _criteria_from_briefing(br, level)

    return {
        "id": level.id,
        "title": level.title,
        "concept": doc.get("concept") or level.raw.get("concept", ""),
        "concepts": doc.get("concepts") or level.raw.get("concepts") or [],
        "tags": doc.get("tags") or level.raw.get("tags") or [],
        "incident": {
            "title": inc.get("title", ""),
            "timeline": inc.get("timeline", []) or [],
            "impact": inc.get("impact", ""),
            "symptoms": inc.get("symptoms", []) or [],
            "sla_deadline_minutes": inc.get("sla_deadline_minutes", 30),
        },
        "theory": pick("theory"),
        "mental_model": pick("mental_model"),
        "tools_intro": br.get("tools_intro") or doc.get("tools_intro") or [],
        "success_criteria": criteria,
    }


def _criteria_from_briefing(br: Any, level: Level) -> List[str]:
    """briefing 是字符串时（早期关卡的写法），从里面拆出通关标准条目。"""
    text = ""
    if isinstance(br, str):
        text = br
    else:
        text = str(level.raw.get("briefing") or "")
    if not text.strip():
        return []
    out: List[str] = []
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("【"):
            continue
        out.append(s)
    return out


def level_review(level: Level) -> Dict[str, Any]:
    """复盘页要的数据。

    注意：level.raw 是引擎归一化后的文档，solution 可能被压成字符串，
    fix_command 会被提升到顶层 norm["fix_command"]。两处都要读，
    否则复盘公文的「处置动作」会是空的（实测踩过的坑）。
    """
    sol = level.raw.get("solution", {}) or {}
    if not isinstance(sol, dict):
        sol = {"explanation": str(sol)}
    inc = level.raw.get("incident", {}) or {}
    review = {
        "id": level.id,
        "title": level.title,
        "fix_command": sol.get("fix_command", "") or level.raw.get("fix_command", ""),
        "explanation": sol.get("explanation", ""),
        "lesson": level.raw.get("lesson", "") or sol.get("lesson", ""),
        "red_herrings": inc.get("red_herrings", []) or [],
        # 根因分类是故障的成因归类，不是学习目标（审计 A6）。
        # 作者未声明时兜底 concept，前端对观察关另行换标签。
        "root_cause": sol.get("root_cause", "") or inc.get("root_cause", ""),
        "observation": _level_observation(level),
    }
    if level.raw.get("mode") == "decision":
        review["reference_decisions"] = [
            {"title": str(d.get("title") or ""),
             "label": str(next((o.get("label") or o.get("command")
                                for o in (d.get("options") or []) if o.get("reference")), ""))}
            for d in (level.raw.get("decisions") or [])]
    return review


# --------------------------------------------------------------------------
# 技术栈档案表
#
# 放在文件末尾是因为它引用了上面那些表（DIAGNOSIS_ORDER、COMMON_CHOICES、
# FOCUS、REPAIR_ALTERNATIVES……），放前面会因为定义顺序取不到。
#
# 新增技术栈时在这里加一份档案即可，不必改 build_steps 的流程。
# --------------------------------------------------------------------------

def _cloud_classify(command: str) -> str:
    """云命令按产品与动作分类，供步骤排序与候选动作生成。"""
    c = command.lower()
    if "describeinstancebill" in c or "queryinstancebill" in c:
        return "bill"
    if "describeprice" in c:
        return "price"
    if "securitygroup" in c:
        return "sg"
    if "slb" in c or "loadbalancer" in c or "backendservers" in c:
        return "slb"
    if "rds" in c or "dbinstance" in c or "securityips" in c:
        return "rds"
    if "snat" in c or "natgateway" in c:
        return "snat"
    if "vswitch" in c or "vpc" in c:
        return "vpc"
    if "scaling" in c:
        return "ess"
    if "cluster" in c or "nodepool" in c:
        return "ack"
    if "cdn" in c or "domain" in c:
        return "cdn"
    if "oss" in c or "acl" in c:
        return "oss"
    if "disk" in c:
        return "disk"
    if "instance" in c:
        return "instances"
    return "other"


def _obs_classify(command: str) -> str:
    c = command.lower()
    if c.startswith("promql"):
        return "metrics"
    if "burn" in c:
        return "burn"
    if c.startswith("slo"):
        return "slo"
    if c.startswith("amtool"):
        return "alert"
    if c.startswith("cap"):
        return "cap"
    return "other"


def _ic_classify(command: str) -> str:
    parts = command.split()
    return parts[1] if len(parts) > 1 else "other"


def _res_classify(command: str) -> str:
    c = command.lower()
    if "cascade" in c:
        return "cascade"
    if c.startswith("dr show"):
        return "drshow"
    if c.startswith("dr"):
        return "drshow"
    if c.startswith("res show"):
        return "show"
    return "other"


def _dep_classify(command: str) -> str:
    c = command.lower()
    if "graph" in c:
        return "graph"
    if "simulate" in c:
        return "simulate"
    if "obs" in c:
        return "obs"
    if "show" in c:
        return "show"
    return "other"


def _arch_classify(command: str) -> str:
    c = command.lower()
    if "decide" in c:
        return "decide"
    if "verify" in c:
        return "verify"
    if "show" in c:
        return "show"
    return "other"


def _chaos_classify(command: str) -> str:
    c = command.lower()
    if "triage" in c:
        return "triage"
    if "advance" in c:
        return "advance"
    if "report" in c:
        return "report"
    if "status" in c:
        return "status"
    return "other"


def _mech_classify(command: str) -> str:
    c = command.lower()
    if "build" in c:
        return "build"
    if "remove" in c:
        return "remove"
    if "quarter" in c:
        return "quarter"
    if "report" in c:
        return "report"
    if "show" in c:
        return "show"
    return "other"


STACK_PROFILES: Dict[str, Dict[str, Any]] = {
    "arch": {
        "commands": sp.ARCH_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.ARCH_COMMANDS),
        "classify": _arch_classify,
        "diagnosis_order": sp.ARCH_DIAGNOSIS_ORDER,
        "fix_order": sp.ARCH_FIX_ORDER,
        "common_choices": sp.ARCH_COMMON_CHOICES,
        "focus": sp.ARCH_FOCUS,
        "titles": sp.ARCH_TITLES,
        "mutating": _generic_is_mutating(sp.ARCH_MUTATING),
        "repair_alternatives": sp.ARCH_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.ARCH_FALLBACK_DISTRACTORS,
    },
    "chaos": {
        "commands": sp.CHAOS_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.CHAOS_COMMANDS),
        "classify": _chaos_classify,
        "diagnosis_order": sp.CHAOS_DIAGNOSIS_ORDER,
        "fix_order": sp.CHAOS_FIX_ORDER,
        "common_choices": sp.CHAOS_COMMON_CHOICES,
        "focus": sp.CHAOS_FOCUS,
        "titles": sp.CHAOS_TITLES,
        "mutating": _generic_is_mutating(sp.CHAOS_MUTATING),
        "repair_alternatives": sp.CHAOS_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.CHAOS_FALLBACK_DISTRACTORS,
    },
    "mech": {
        "commands": sp.MECH_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.MECH_COMMANDS),
        "classify": _mech_classify,
        "diagnosis_order": sp.MECH_DIAGNOSIS_ORDER,
        "fix_order": sp.MECH_FIX_ORDER,
        "common_choices": sp.MECH_COMMON_CHOICES,
        "focus": sp.MECH_FOCUS,
        "titles": sp.MECH_TITLES,
        "mutating": _generic_is_mutating(sp.MECH_MUTATING),
        "repair_alternatives": sp.MECH_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.MECH_FALLBACK_DISTRACTORS,
    },
    "dep": {
        "commands": sp.DEP_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.DEP_COMMANDS),
        "classify": _dep_classify,
        "diagnosis_order": sp.DEP_DIAGNOSIS_ORDER,
        "fix_order": sp.DEP_FIX_ORDER,
        "common_choices": sp.DEP_COMMON_CHOICES,
        "focus": sp.DEP_FOCUS,
        "titles": sp.DEP_TITLES,
        "mutating": _generic_is_mutating(sp.DEP_MUTATING),
        "repair_alternatives": sp.DEP_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.DEP_FALLBACK_DISTRACTORS,
    },
    "obs": {
        "commands": sp.OBS_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.OBS_COMMANDS),
        "classify": _obs_classify,
        "diagnosis_order": sp.OBS_DIAGNOSIS_ORDER,
        "fix_order": sp.OBS_FIX_ORDER,
        "common_choices": sp.OBS_COMMON_CHOICES,
        "focus": sp.OBS_FOCUS,
        "titles": sp.OBS_TITLES,
        "mutating": _generic_is_mutating(sp.OBS_MUTATING),
        "repair_alternatives": sp.OBS_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.OBS_FALLBACK_DISTRACTORS,
    },
    "ic": {
        "commands": sp.IC_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.IC_COMMANDS),
        "classify": _ic_classify,
        "diagnosis_order": sp.IC_DIAGNOSIS_ORDER,
        "fix_order": sp.IC_FIX_ORDER,
        "common_choices": sp.IC_COMMON_CHOICES,
        "focus": sp.IC_FOCUS,
        "titles": sp.IC_TITLES,
        "mutating": _generic_is_mutating(sp.IC_MUTATING),
        "repair_alternatives": sp.IC_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.IC_FALLBACK_DISTRACTORS,
    },
    "res": {
        "commands": sp.RES_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.RES_COMMANDS),
        "classify": _res_classify,
        "diagnosis_order": sp.RES_DIAGNOSIS_ORDER,
        "fix_order": sp.RES_FIX_ORDER,
        "common_choices": sp.RES_COMMON_CHOICES,
        "focus": sp.RES_FOCUS,
        "titles": sp.RES_TITLES,
        "mutating": _generic_is_mutating(sp.RES_MUTATING),
        "repair_alternatives": sp.RES_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.RES_FALLBACK_DISTRACTORS,
    },
    "k8s": {
        "commands": ("kubectl",),
        "wellformed": _is_wellformed,
        # k8s 的步骤标题走 _diagnosis_title 里那套按命令文本匹配的逻辑，
        # 所以这里的 titles 是空的——空表表示"用回退逻辑"。
        "titles": {},
        "classify": lambda c: _classify(c),
        "diagnosis_order": DIAGNOSIS_ORDER,
        "fix_order": FIX_ORDER,
        "common_choices": COMMON_CHOICES,
        "focus": FOCUS,
        "mutating": None,          # 用 k8s 那套 _is_mutating
        "repair_alternatives": REPAIR_ALTERNATIVES,
        "fallback_distractors": FALLBACK_DISTRACTORS,
    },
    "cloud": {
        "commands": sp.CLOUD_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.CLOUD_COMMANDS),
        "classify": _cloud_classify,
        "diagnosis_order": sp.CLOUD_DIAGNOSIS_ORDER,
        "fix_order": sp.CLOUD_FIX_ORDER,
        "common_choices": sp.CLOUD_COMMON_CHOICES,
        "focus": sp.CLOUD_FOCUS,
        "titles": sp.CLOUD_TITLES,
        "mutating": _generic_is_mutating(sp.CLOUD_MUTATING),
        "repair_alternatives": sp.CLOUD_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.CLOUD_FALLBACK_DISTRACTORS,
    },
    "linux": {
                "commands": LINUX_COMMANDS,
        "wellformed": _generic_is_wellformed(LINUX_COMMANDS),
        "classify": _linux_classify,
        "diagnosis_order": LINUX_DIAGNOSIS_ORDER,
        "fix_order": LINUX_FIX_ORDER,
        "common_choices": LINUX_COMMON_CHOICES,
        "focus": LINUX_FOCUS,
        "titles": LINUX_TITLES,
        "mutating": _linux_is_mutating,
        "repair_alternatives": LINUX_REPAIR_ALTERNATIVES,
        "fallback_distractors": LINUX_FALLBACK_DISTRACTORS,
    },
    "mysql": {
        "commands": sp.MYSQL_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.MYSQL_COMMANDS),
        "classify": _mysql_classify,
        "diagnosis_order": sp.MYSQL_DIAGNOSIS_ORDER,
        "fix_order": sp.MYSQL_FIX_ORDER,
        "common_choices": sp.MYSQL_COMMON_CHOICES,
        "focus": sp.MYSQL_FOCUS,
        "titles": sp.MYSQL_TITLES,
        "mutating": _generic_is_mutating(sp.MYSQL_MUTATING),
        "repair_alternatives": sp.MYSQL_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.MYSQL_FALLBACK_DISTRACTORS,
    },
    "redis": {
        "commands": sp.REDIS_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.REDIS_COMMANDS),
        "classify": _redis_classify,
        "diagnosis_order": sp.REDIS_DIAGNOSIS_ORDER,
        "fix_order": sp.REDIS_FIX_ORDER,
        "common_choices": sp.REDIS_COMMON_CHOICES,
        "focus": sp.REDIS_FOCUS,
        "titles": sp.REDIS_TITLES,
        "mutating": _generic_is_mutating(sp.REDIS_MUTATING),
        "repair_alternatives": sp.REDIS_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.REDIS_FALLBACK_DISTRACTORS,
    },
    "kafka": {
        "commands": sp.KAFKA_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.KAFKA_COMMANDS),
        "classify": _kafka_classify,
        "diagnosis_order": sp.KAFKA_DIAGNOSIS_ORDER,
        "fix_order": sp.KAFKA_FIX_ORDER,
        "common_choices": sp.KAFKA_COMMON_CHOICES,
        "focus": sp.KAFKA_FOCUS,
        "titles": sp.KAFKA_TITLES,
        "mutating": _generic_is_mutating(sp.KAFKA_MUTATING),
        "repair_alternatives": sp.KAFKA_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.KAFKA_FALLBACK_DISTRACTORS,
    },
    "jvm": {
        "commands": sp.JVM_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.JVM_COMMANDS),
        "classify": _jvm_classify,
        "diagnosis_order": sp.JVM_DIAGNOSIS_ORDER,
        "fix_order": sp.JVM_FIX_ORDER,
        "common_choices": sp.JVM_COMMON_CHOICES,
        "focus": sp.JVM_FOCUS,
        "titles": sp.JVM_TITLES,
        "mutating": _generic_is_mutating(sp.JVM_MUTATING),
        "repair_alternatives": sp.JVM_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.JVM_FALLBACK_DISTRACTORS,
    },
    "net": {
        "commands": sp.NET_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.NET_COMMANDS),
        "classify": _net_classify,
        "diagnosis_order": sp.NET_DIAGNOSIS_ORDER,
        "fix_order": sp.NET_FIX_ORDER,
        "common_choices": sp.NET_COMMON_CHOICES,
        "focus": sp.NET_FOCUS,
        "titles": sp.NET_TITLES,
        "mutating": _generic_is_mutating(sp.NET_MUTATING),
        "repair_alternatives": sp.NET_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.NET_FALLBACK_DISTRACTORS,
    },
    "release": {
        "commands": sp.RELEASE_COMMANDS,
        "wellformed": _generic_is_wellformed(sp.RELEASE_COMMANDS),
        "classify": _release_classify,
        "diagnosis_order": sp.RELEASE_DIAGNOSIS_ORDER,
        "fix_order": sp.RELEASE_FIX_ORDER,
        "common_choices": sp.RELEASE_COMMON_CHOICES,
        "focus": sp.RELEASE_FOCUS,
        "titles": sp.RELEASE_TITLES,
        "mutating": _generic_is_mutating(sp.RELEASE_MUTATING),
        "repair_alternatives": sp.RELEASE_REPAIR_ALTERNATIVES,
        "fallback_distractors": sp.RELEASE_FALLBACK_DISTRACTORS,
    },
}
