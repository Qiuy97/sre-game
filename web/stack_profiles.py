"""非 k8s 技术栈的档案。

每个技术栈一套：命令分类、步骤顺序、候选动作、"看哪里"提示、步骤标题、
修复选项。放在独立模块里，是因为每加一个技术栈就要加一份档案，
而 levels_api.py 的核心流程（build_steps）不该被这些表撑大。

k8s 的档案在 levels_api.py 里——它是项目最早的那套，保持原样。
"""

from __future__ import annotations

from typing import Any, Dict, List

# --------------------------------------------------------------------------
# MySQL
# --------------------------------------------------------------------------

MYSQL_COMMANDS = ("mysql", "mysqladmin", "mysqldump", "mycli")

MYSQL_DIAGNOSIS_ORDER = [
    ("processlist", 10), ("status", 15), ("variables", 20), ("innodb", 25),
    ("explain", 30), ("replica", 35), ("select", 40), ("kill", 45),
    ("other", 90),
]

MYSQL_FIX_ORDER = [("kill", 10), ("commit", 15), ("other", 90)]

MYSQL_COMMON_CHOICES: Dict[str, List[str]] = {
    "processlist": [
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW GLOBAL STATUS'",
        "mysql -e 'SHOW ENGINE INNODB STATUS'",
    ],
    "status": [
        "mysql -e 'SHOW GLOBAL STATUS'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW VARIABLES'",
    ],
    "variables": [
        "mysql -e 'SHOW VARIABLES'",
        "mysql -e 'SHOW GLOBAL STATUS'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
    ],
    "innodb": [
        "mysql -e 'SHOW ENGINE INNODB STATUS'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW GLOBAL STATUS'",
    ],
    "explain": [
        "mysql -e 'EXPLAIN SELECT * FROM orders WHERE status = 1'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW GLOBAL STATUS'",
    ],
    "replica": [
        "mysql -e 'SHOW REPLICA STATUS'",
        "mysql -e 'SHOW GLOBAL STATUS'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
    ],
    "select": [
        "mysql -e 'SELECT COUNT(*) FROM orders'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW GLOBAL STATUS'",
    ],
    "kill": [
        "mysql -e 'KILL 4188'",
        "mysql -e 'SHOW FULL PROCESSLIST'",
        "mysql -e 'SHOW ENGINE INNODB STATUS'",
    ],
}

MYSQL_FOCUS: Dict[str, str] = {
    "processlist": "看 Time 列（卡了多久）与 State 列（卡在哪一步）；Time 很大且 State 是 Sending data 的那几条才是嫌疑",
    "status": "看 Innodb_row_lock_waits 与 Innodb_row_lock_time（锁等待的次数与总时长），以及 Slow_queries",
    "variables": "看 max_connections 与 autocommit、transaction_isolation 这类决定行为的开关",
    "innodb": "看 TRANSACTION 段里哪几个事务持着锁、LOCK WAIT 说明了等锁；再看最下面那条线程是谁",
    "explain": "看 type 列（ALL 是全表扫描）与 possible_keys / key（有没有走索引）与 rows（扫了多少行）",
    "replica": "看 Seconds_Behind_Source：它就是主从延迟的秒数",
    "select": "看返回的行数与耗时",
    "kill": "确认杀的是那个持锁的长事务，而不是一个刚跑完的空闲连接",
    "other": "对照现场的其它线索判断",
}

MYSQL_TITLES: Dict[str, str] = {
    "processlist": "看当前有哪些连接在跑",
    "status": "看服务器累计的运行指标",
    "variables": "看关键参数配置",
    "innodb": "看事务与锁的现场",
    "explain": "看这条 SQL 的执行计划",
    "replica": "看主从延迟",
    "select": "实际跑一条查询看看",
    "kill": "终止一个连接",
    "other": "继续观察",
}

MYSQL_MUTATING = ("mysql -e 'KILL", "mysql -e 'COMMIT", "mysql -e 'ROLLBACK")

MYSQL_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "kill": ["mysql -e 'KILL {pid}'"],
}

MYSQL_FALLBACK_DISTRACTORS = [
    "mysql -e 'KILL {pid}'",
    "mysql -e 'FLUSH TABLES'",
]


# --------------------------------------------------------------------------
# Redis
# --------------------------------------------------------------------------

REDIS_COMMANDS = ("redis-cli", "redis-server", "redis-benchmark")

REDIS_DIAGNOSIS_ORDER = [
    ("info", 10), ("slowlog", 15), ("bigkeys", 20), ("memory", 25),
    ("config", 30), ("client", 35), ("dbsize", 40), ("keys", 45),
    ("other", 90),
]

REDIS_FIX_ORDER = [("del", 10), ("config", 20), ("other", 90)]

REDIS_COMMON_CHOICES: Dict[str, List[str]] = {
    "info": [
        "redis-cli INFO memory",
        "redis-cli INFO clients",
        "redis-cli INFO stats",
    ],
    "slowlog": [
        "redis-cli SLOWLOG GET 10",
        "redis-cli INFO commandstats",
        "redis-cli INFO memory",
    ],
    "bigkeys": [
        "redis-cli --bigkeys",
        "redis-cli MEMORY USAGE wechat:user:followers:8823",
        "redis-cli SLOWLOG GET 10",
    ],
    "memory": [
        "redis-cli MEMORY USAGE wechat:user:followers:8823",
        "redis-cli INFO memory",
        "redis-cli --bigkeys",
    ],
    "config": [
        "redis-cli CONFIG GET maxmemory",
        "redis-cli CONFIG GET maxmemory-policy",
        "redis-cli INFO memory",
    ],
    "client": [
        "redis-cli CLIENT LIST",
        "redis-cli INFO clients",
        "redis-cli INFO stats",
    ],
    "dbsize": [
        "redis-cli DBSIZE",
        "redis-cli INFO keyspace",
        "redis-cli INFO memory",
    ],
    "keys": [
        "redis-cli KEYS '*'",
        "redis-cli DBSIZE",
        "redis-cli --bigkeys",
    ],
    "other": ["redis-cli INFO all", "redis-cli DBSIZE"],
}

REDIS_FOCUS: Dict[str, str] = {
    "info": "看 used_memory 与 maxmemory 的比值；看 connected_clients 与 maxclients；看 evicted_keys 与 rejected_connections 是否在涨",
    "slowlog": "看 duration（微秒）与 command 两列：慢的是哪条命令、对哪个 key",
    "bigkeys": "看 length 与 bytes 两列：长度大不等于占用大，bytes 才是内存成本",
    "memory": "看这个 key 实际占多少字节",
    "config": "看 maxmemory 与 maxmemory-policy：淘汰策略决定了内存满时会发生什么",
    "client": "看连接数与连接的来源地址",
    "dbsize": "看 key 的总数",
    "keys": "看 key 的命名规律，能看出是哪类数据在涨",
    "other": "对照现场的其它线索判断",
}

REDIS_TITLES: Dict[str, str] = {
    "info": "看服务器运行状态",
    "slowlog": "看慢命令日志",
    "bigkeys": "找出最大的那些 key",
    "memory": "量一个 key 占多少内存",
    "config": "看内存与淘汰策略",
    "client": "看连接情况",
    "dbsize": "看 key 总量",
    "keys": "看 key 的命名规律",
    "other": "继续观察",
}

REDIS_MUTATING = ("redis-cli DEL", "redis-cli UNLINK", "redis-cli CONFIG SET",
                  "redis-cli FLUSHALL")

REDIS_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "del": ["redis-cli DEL {key}"],
}

REDIS_FALLBACK_DISTRACTORS = [
    "redis-cli DEL {key}",
    "redis-cli CONFIG SET maxmemory 0",
    "redis-cli FLUSHALL",
]


# --------------------------------------------------------------------------
# Kafka
# --------------------------------------------------------------------------

KAFKA_COMMANDS = ("kafka-consumer-groups.sh", "kafka-topics.sh",
                   "kafka-run-class.sh", "kafka-configs.sh")

KAFKA_DIAGNOSIS_ORDER = [
    ("consumer_groups", 10), ("topics", 20), ("offset", 25),
    ("configs", 30), ("other", 90),
]

KAFKA_FIX_ORDER = [("other", 90)]

KAFKA_COMMON_CHOICES: Dict[str, List[str]] = {
    "consumer_groups": [
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --describe --group order-processor",
        "kafka-topics.sh --bootstrap-server 10.20.3.5:9092 --describe --topic order-events",
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --list",
    ],
    "topics": [
        "kafka-topics.sh --bootstrap-server 10.20.3.5:9092 --describe --topic order-events",
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --describe --group order-processor",
        "kafka-configs.sh --bootstrap-server 10.20.3.5:9092 --describe --entity-type topics --entity-name order-events",
    ],
    "offset": [
        "kafka-run-class.sh kafka.tools.GetOffsetShell --broker-list 10.20.3.5:9092 --topic order-events --time -1",
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --describe --group order-processor",
        "kafka-topics.sh --bootstrap-server 10.20.3.5:9092 --describe --topic order-events",
    ],
    "configs": [
        "kafka-configs.sh --bootstrap-server 10.20.3.5:9092 --describe --entity-type topics --entity-name order-events",
        "kafka-topics.sh --bootstrap-server 10.20.3.5:9092 --describe --topic order-events",
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --describe --group order-processor",
    ],
    "other": [
        "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --describe --group order-processor",
    ],
}

KAFKA_FOCUS: Dict[str, str] = {
    "consumer_groups": "看 LAG 列（LOG-END-OFFSET 减 CURRENT-OFFSET）与 CONSUMER-ID 列：LAG 大且 CONSUMER-ID 是 - 说明没有活着的消费者",
    "topics": "看 PartitionCount 与 Leader 是否为 -1（有分区没 leader 说明副本都挂了）",
    "offset": "看各分区的最新 offset",
    "configs": "看 retention.ms 与 min.insync.replicas",
    "other": "对照现场的其它线索判断",
}

KAFKA_TITLES: Dict[str, str] = {
    "consumer_groups": "看消费组的进度与滞后",
    "topics": "看主题的分区与副本",
    "offset": "看各分区的最新 offset",
    "configs": "看主题的配置",
    "other": "继续观察",
}

KAFKA_MUTATING = ("kafka-consumer-groups.sh --delete", "kafka-topics.sh --delete",
                   "kafka-configs.sh --alter")

KAFKA_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {}

KAFKA_FALLBACK_DISTRACTORS = [
    "kafka-consumer-groups.sh --bootstrap-server 10.20.3.5:9092 --delete --group order-processor",
    "kafka-topics.sh --bootstrap-server 10.20.3.5:9092 --delete --topic order-events",
]


# --------------------------------------------------------------------------
# JVM 运行时
# --------------------------------------------------------------------------

JVM_COMMANDS = ("jstack", "jstat", "jcmd", "jmap", "jps")

JVM_DIAGNOSIS_ORDER = [
    ("jstat", 10), ("jmap", 20), ("jcmd", 25), ("jstack", 30),
    ("jps", 40), ("other", 90),
]

JVM_FIX_ORDER = [("other", 90)]

JVM_COMMON_CHOICES: Dict[str, List[str]] = {
    "jstat": [
        "jstat -gcutil 3871 1000 3",
        "jstat -gc 3871",
        "jcmd 3871 GC.heap_info",
    ],
    "jmap": [
        "jmap -histo:live 3871",
        "jcmd 3871 GC.heap_info",
        "jstat -gcutil 3871",
    ],
    "jcmd": [
        "jcmd 3871 GC.heap_info",
        "jcmd 3871 GC.class_histogram",
        "jstat -gcutil 3871",
    ],
    "jstack": [
        "jstack 3871",
        "jcmd 3871 Thread.print",
        "jstat -gcutil 3871",
    ],
    "jps": [
        "jps -l",
        "jstat -gcutil 3871",
        "jcmd 3871 VM.flags",
    ],
    "other": ["jstat -gcutil 3871", "jcmd 3871 GC.heap_info"],
}

JVM_FOCUS: Dict[str, str] = {
    "jstat": "看 O 列（老年代占用）与 FGC/FGCT（Full GC 次数与累计时间）；**要采两次算差值**，单次采样看不出频率",
    "jmap": "看类直方图里排第一的类占多少字节——泄漏的对象会在这里露出来",
    "jcmd": "看 heap_info 的 used 与 total；class_histogram 的第一名是谁",
    "jstack": "看线程状态与阻塞位置；找 WAITING 在同一个队列上的那一批线程，以及有没有 deadlock 段",
    "jps": "确认 pid 是不是要找的那个进程",
    "other": "对照现场的其它线索判断",
}

JVM_TITLES: Dict[str, str] = {
    "jstat": "看 GC 的统计",
    "jmap": "看堆里都是些什么对象",
    "jcmd": "向 JVM 要一份堆信息",
    "jstack": "看线程栈",
    "jps": "确认进程",
    "other": "继续观察",
}

JVM_MUTATING = ("jcmd 3871 GC.run", "jmap -dump", "jcmd 3871 VM.set_flag")

JVM_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {}

JVM_FALLBACK_DISTRACTORS = [
    "jcmd 3871 GC.run",
    "jmap -dump:live,format=b,file=/tmp/heap.hprof 3871",
]


# --------------------------------------------------------------------------
# 网络
# --------------------------------------------------------------------------

NET_COMMANDS = ("dig", "nslookup", "host", "ping", "traceroute", "curl",
                "openssl", "nc", "telnet")

NET_DIAGNOSIS_ORDER = [
    ("curl", 10), ("dig", 12), ("nslookup", 14), ("host", 15),
    ("openssl", 16), ("ping", 18), ("traceroute", 20), ("nc", 22),
    ("telnet", 23), ("other", 90),
]

NET_FIX_ORDER = [("other", 90)]

NET_COMMON_CHOICES: Dict[str, List[str]] = {
    "curl": [
        "curl -i http://shop.internal/api/orders",
        "curl -v https://shop.internal/api/orders",
        "ping -c 3 10.20.3.44",
    ],
    "dig": [
        "dig shop.internal",
        "dig @10.96.0.10 shop.internal",
        "ping -c 3 10.20.3.44",
    ],
    "nslookup": ["nslookup shop.internal", "dig shop.internal", "ping -c 3 10.20.3.44"],
    "host": ["host shop.internal", "dig shop.internal", "ping -c 3 10.20.3.44"],
    "openssl": [
        "openssl s_client -connect shop.internal:443 -servername shop.internal",
        "curl -i https://shop.internal/api/orders",
        "dig shop.internal",
    ],
    "ping": [
        "ping -c 3 10.20.3.44",
        "traceroute 10.20.3.44",
        "curl -i http://shop.internal/api/orders",
    ],
    "traceroute": ["traceroute 10.20.3.44", "ping -c 3 10.20.3.44", "curl -i http://shop.internal/api/orders"],
    "nc": ["nc -zv 10.20.3.44 443", "curl -i http://shop.internal/api/orders", "ping -c 3 10.20.3.44"],
    "telnet": ["telnet 10.20.3.44 443", "nc -zv 10.20.3.44 443", "curl -i http://shop.internal/api/orders"],
    "other": ["curl -i http://shop.internal/api/orders", "dig shop.internal"],
}

NET_FOCUS: Dict[str, str] = {
    "curl": "看状态码与响应体：502 是上游回了错，504 是上游没回；看错误原文（refused / timed out / certificate has expired）",
    "dig": "看 status（NOERROR 还是 SERVFAIL）、ANSWER 里解析到的 IP、以及 Query time（解析耗时）",
    "nslookup": "看解析结果与 Server 地址",
    "host": "看解析结果与 TTL",
    "openssl": "看 notAfter 与 verify error——证书过期会明确写出来",
    "ping": "看丢包率与时延；通不代表应用通",
    "traceroute": "看在哪一跳开始变慢或丢包",
    "nc": "看连接是 refused 还是超时",
    "telnet": "看能不能连上端口",
    "other": "对照现场的其它线索判断",
}

NET_TITLES: Dict[str, str] = {
    "curl": "直接问接口要一个回答",
    "dig": "问 DNS 要解析结果",
    "nslookup": "问 DNS 要解析结果",
    "host": "问 DNS 要解析结果",
    "openssl": "看 TLS 握手与证书",
    "ping": "看网络通不通",
    "traceroute": "看路径上哪一跳出问题",
    "nc": "看端口能不能连上",
    "telnet": "看端口能不能连上",
    "other": "继续观察",
}

NET_MUTATING = ("iptables", "systemctl restart nginx", "openssl dhparam")

NET_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {}

NET_FALLBACK_DISTRACTORS = [
    "systemctl restart nginx",
    "curl -i http://shop.internal/api/orders",
]


# --------------------------------------------------------------------------
# 发布与变更
# --------------------------------------------------------------------------

RELEASE_COMMANDS = ("deployctl", "diff", "mvn", "helm", "releasectl", "gradle")

RELEASE_DIAGNOSIS_ORDER = [
    ("deployctl", 10), ("helm", 20), ("diff", 25), ("mvn", 30),
    ("cat", 35), ("other", 90),
]

RELEASE_FIX_ORDER = [("deployctl", 10), ("helm", 20), ("other", 90)]

RELEASE_COMMON_CHOICES: Dict[str, List[str]] = {
    "deployctl": [
        "deployctl status",
        "deployctl history",
        "deployctl canary",
    ],
    "helm": [
        "helm history order-service",
        "helm get values order-service",
        "deployctl status",
    ],
    "diff": [
        "diff /opt/app/config/application.yml /etc/app/config/application.yml",
        "deployctl status",
        "deployctl history",
    ],
    "mvn": [
        "mvn dependency:tree -Dincludes=com.ecommerce",
        "deployctl status",
        "deployctl history",
    ],
    "cat": [
        "cat /opt/app/config/application.yml",
        "deployctl status",
        "deployctl history",
    ],
    "other": ["deployctl status", "deployctl history"],
}

RELEASE_FOCUS: Dict[str, str] = {
    "deployctl": "看各实例的 revision 与 config_hash 是否一致；看 canary 的 weight 与 metrics",
    "helm": "看历史修订里最近一次改了什么（TIME、CHART、APP VERSION）",
    "diff": "看差异的具体行——差在哪个配置项上",
    "mvn": "看同一个依赖出现了几个版本（compile 与 runtime 打架就是冲突）",
    "cat": "看当前生效的配置值，与期望值对不对得上",
    "other": "对照现场的其它线索判断",
}

RELEASE_TITLES: Dict[str, str] = {
    "deployctl": "看发布状态与各实例版本",
    "helm": "看发布历史",
    "diff": "比两处的配置差异",
    "mvn": "看依赖版本",
    "cat": "看当前生效的配置",
    "other": "继续观察",
}

RELEASE_MUTATING = ("deployctl rollback", "deployctl promote", "helm rollback",
                    "deployctl restart", "deployctl scale")

RELEASE_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "deployctl": ["deployctl rollback {revision}", "deployctl promote {revision}"],
    "helm": ["helm rollback order-service {revision}"],
}

RELEASE_FALLBACK_DISTRACTORS = [
    "deployctl rollback {revision}",
    "deployctl restart",
]

# --------------------------------------------------------------------------
# 云平台（阿里云）
# --------------------------------------------------------------------------

CLOUD_COMMANDS = ("aliyun",)

CLOUD_DIAGNOSIS_ORDER = [
    ("bill", 10), ("price", 12), ("instances", 15), ("sg", 20), ("slb", 25),
    ("rds", 30), ("vpc", 35), ("snat", 38), ("ess", 40), ("ack", 45),
    ("cdn", 50), ("oss", 55), ("disk", 60), ("other", 90),
]

CLOUD_FIX_ORDER = [
    ("authorize", 10), ("modify", 15), ("create", 20), ("add", 25),
    ("set", 30), ("run", 35), ("other", 90),
]

CLOUD_COMMON_CHOICES: Dict[str, List[str]] = {
    "instances": [
        "aliyun ecs DescribeInstances",
        "aliyun ecs DescribeInstanceAttribute --InstanceId i-bp1app01",
        "aliyun ecs DescribeDisks",
    ],
    "sg": [
        "aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1web",
        "aliyun ecs DescribeSecurityGroups",
        "aliyun ecs DescribeInstances",
    ],
    "slb": [
        "aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web",
        "aliyun slb DescribeLoadBalancers",
        "aliyun ecs DescribeInstances",
    ],
    "rds": [
        "aliyun rds DescribeDBInstanceAttribute --DBInstanceId rm-bp1order",
        "aliyun rds DescribeDBInstances",
        "aliyun ecs DescribeInstances",
    ],
    "vpc": [
        "aliyun vpc DescribeVSwitches",
        "aliyun vpc DescribeVpcs",
        "aliyun ecs DescribeInstances",
    ],
    "snat": [
        "aliyun vpc DescribeSnatTableEntries --NatGatewayId ngw-bp1out",
        "aliyun vpc DescribeNatGateways",
        "aliyun vpc DescribeVSwitches",
    ],
    "ess": [
        "aliyun ess DescribeScalingConfigurations --ScalingGroupId asg-bp1web",
        "aliyun ess DescribeScalingGroups",
        "aliyun ecs DescribeInstances",
    ],
    "ack": [
        "aliyun cs DescribeClusters",
        "aliyun ecs DescribeInstances",
        "aliyun ess DescribeScalingGroups",
    ],
    "cdn": [
        "aliyun cdn DescribeUserDomains",
        "aliyun slb DescribeLoadBalancers",
        "aliyun ecs DescribeInstances",
    ],
    "oss": [
        "aliyun oss GetAcl oss://prod-assets",
        "aliyun oss Stat oss://prod-assets",
        "aliyun cdn DescribeUserDomains",
    ],
    "disk": [
        "aliyun ecs DescribeDisks",
        "aliyun ecs DescribeInstanceAttribute --InstanceId i-bp1db01",
        "aliyun ecs DescribeInstances",
    ],
    "bill": [
        "aliyun bssopenapi DescribeInstanceBill --BillingCycle 2026-12",
        "aliyun ecs DescribePrice --InstanceType ecs.c7.xlarge --PriceUnit Month",
        "aliyun ecs DescribeInstances",
    ],
    "price": [
        "aliyun ecs DescribePrice --InstanceType ecs.c7.xlarge --PriceUnit Month",
        "aliyun ecs DescribePrice --InstanceType ecs.t6-c1m1.large --PriceUnit Month",
        "aliyun bssopenapi DescribeInstanceBill --BillingCycle 2026-12",
    ],
}

CLOUD_FOCUS: Dict[str, str] = {
    "instances": "看 InstanceType 实例族、InstanceChargeType 计费方式、ZoneId 可用区",
    "sg": "看 Permissions 里有没有目标端口的 ingress accept 规则",
    "slb": "看 ListenerPortAndProtocol 的 BackendServerPort 与 BackendServer 的 Port 是否等于应用端口",
    "rds": "看 SecurityIPList 含不含应用网段、Category 与 ZoneIdSlave1 是否主备跨区",
    "vpc": "看 VSwitch 的 ZoneId 分布与 CidrBlock 规划",
    "snat": "看 SnatTableEntry 的 SourceVSwitchId 覆盖哪些网段",
    "ess": "看 ScalingConfiguration 的 ImageId 与 InstanceType",
    "ack": "看 NodePools 的 InstanceType 与 DesiredSize",
    "cdn": "看 Sources 的 Content 与 Port 指向哪个源站",
    "oss": "看 ACL 是 private 还是 public-read",
    "disk": "看 PerformanceLevel 与 IOPS 上限",
    "bill": "看 PretaxAmount 与 SubscriptionType，对照采购判据",
    "price": "看 TradePrice 月价与小时价，对照计费方式决策",
    "other": "看 JSON 字段与期望状态的差",
}

CLOUD_TITLES: Dict[str, str] = {
    "instances": "看实例清单与规格",
    "sg": "看安全组规则",
    "slb": "看监听与后端端口",
    "rds": "看白名单与主备可用区",
    "vpc": "看网络规划与可用区分布",
    "snat": "看出网 SNAT 覆盖",
    "ess": "看伸缩配置",
    "ack": "看节点池规格",
    "cdn": "看回源配置",
    "oss": "看 Bucket ACL",
    "disk": "看磁盘性能级",
    "bill": "看账单构成",
    "price": "看价目对照",
}

CLOUD_MUTATING = (
    "AuthorizeSecurityGroup", "RevokeSecurityGroup", "RunInstances", "ModifyInstanceSpec",
    "ModifyInstanceChargeType", "CreateVpc", "CreateVSwitch", "CreateSnatEntry",
    "AddBackendServers", "SetBackendServers", "RemoveBackendServers", "CreateLoadBalancer",
    "ModifySecurityIps", "CreateDBInstance", "ModifyScalingGroup", "ModifyScalingConfiguration",
    "ModifyClusterNodePool", "ModifyDomain", "SetAcl",
)

CLOUD_REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "authorize": [
        "aliyun ecs RevokeSecurityGroup --SecurityGroupId sg-bp1web --IpProtocol tcp --PortRange 80/80 --SourceCidrIp 0.0.0.0/0",
        "aliyun ecs RunInstances --InstanceType ecs.c7.xlarge --ImageId m-bp1appv3 --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1a --Amount 2",
    ],
    "modify": [
        "aliyun ecs ModifyInstanceChargeType --InstanceId i-bp1app01 --InstanceChargeType PrePaid",
        "aliyun ess ModifyScalingGroup --ScalingGroupId asg-bp1web --MaxSize 20",
    ],
    "set": [
        "aliyun slb RemoveBackendServers --LoadBalancerId lb-bp1web --BackendServers '[{\"ServerId\":\"i-bp1app01\",\"Port\":\"80\",\"Weight\":\"100\"}]'",
        "aliyun oss SetAcl oss://prod-assets public-read",
    ],
    "create": [
        "aliyun rds CreateDBInstance --Engine MySQL --EngineVersion 8.0 --DBInstanceClass mysql.n2.small.1c --Category Basic --ZoneId cn-hangzhou-a",
        "aliyun slb CreateLoadBalancer --AddressType internet --LoadBalancerSpec slb.s2.small --InternetChargeType paybybandwidth --Bandwidth 1",
    ],
    "add": [
        "aliyun slb AddBackendServers --LoadBalancerId lb-bp1web --BackendServers '[{\"ServerId\":\"i-bp1app01\",\"Port\":\"8080\",\"Weight\":\"100\"}]'",
        "aliyun ecs RunInstances --InstanceType ecs.t6-c1m1.large --ImageId m-bp1appv3 --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1a --Amount 2",
    ],
    "run": [
        "aliyun ecs RunInstances --InstanceType ecs.t6-c1m1.large --ImageId m-bp1appv3 --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1a --Amount 2",
        "aliyun ecs RunInstances --InstanceType ecs.c7.xlarge --ImageId m-bp1appv2-old --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1a --Amount 2",
    ],
}

CLOUD_FALLBACK_DISTRACTORS = [
    "aliyun ecs DescribeInstances",
    "aliyun ecs RevokeSecurityGroup --SecurityGroupId sg-bp1web --IpProtocol tcp --PortRange 443/443 --SourceCidrIp 0.0.0.0/0",
    "aliyun ess ModifyScalingGroup --ScalingGroupId asg-bp1web --MaxSize 20",
]
