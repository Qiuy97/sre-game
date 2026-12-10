# k8s-quest — 全栈 SRE 故障排查学习游戏

你扮演一家电商公司的 SRE。每一关是一次真实形态的生产故障：先讲清原理，再观察现场、定位根因、执行修复，最后复盘出一条可迁移的经验。

**技术栈覆盖**：Kubernetes、Linux 主机、网络与接入、MySQL、Redis、Kafka、JVM 运行时、发布与变更。
这不是「Kubernetes 排障教程加几节别的」——每一栈都有自己**可观察的现场**（真实的命令输出形态）、
自己的**排查顺序**与自己的**判据**，判定内核与 Kubernetes 关卡完全一致。

目标是练出**排查思路**，不是背命令。判定不看玩家敲了什么，只看集群状态是否恢复了——这正是真实工作的判据。

**浏览器版**（推荐）：线上 http://<deploy-host>:5001/ ；本地跑用 `./web.sh`

**终端版**：`./k8s.sh` 进入交互式终端闯关

---

## 〇、浏览器版（Web）· 线上地址

**http://<deploy-host>:5001/**

浏览器打开就能玩，全部关卡全通。服务跑在一台常开的机器上，由 systemd 托管，
崩了会自动拉起，机器重启也会自动恢复。

### 玩法：三段式

| 阶段 | 界面 | 你做什么 |
|---|---|---|
| **原理** | 告警面板 + 事故时间线 + 集群架构图 + 机制讲解 + **观察判据表** + **误判排除表** + **现场 YAML** + 通关标准 | 先建立认知，知道这一类故障的机制长什么样 |
| **排查** | 左侧任务与候选动作（带"看哪里"提示），右侧是**集群总览**与**集群现场**的实时输出 | 每一步从候选动作里挑一条去查，**选错不隐藏输出**——你看到的是"这个方向查下去现场就是这样" |
| **复盘** | 分数明细 + 修了什么 + 可迁移的经验 + 如果走错了方向 | 把这次的教训固化下来 |

另有独立的**知识库**（每个知识点四层：是什么 / 为什么这样设计 /
常见故障表现 / 排查判据，外加面试问法），可搜索、可跳到相关关卡。

### 代入感是怎么做的

1. **整个电商集群都在**。不是只有故障服务，而是 18 个服务、39 个 Pod 的完整拓扑
   （网关、订单、结算、支付、库存、优惠券、购物车、搜索、推荐、用户中心、消息中心，
   外加 MySQL、Redis、Kafka 这些有状态支撑组件）。
   故障服务是"一堆绿里那个红的"，而不是"集群里唯一的服务"。
2. **影响面是算出来的**，不是写死的。依赖关系在拓扑里定义，
   页面上的"直接依赖它的 / 间接受影响的"实时推导。
3. **静默故障也看得见**。有些故障容器层全绿（端点为空、端口对不上、选主脑裂），
   集群总览会标出它，架构图会把它标红。
4. **每步告诉你看哪里**。点完命令不是丢一堆输出就完事——
   终端上方有一行"看哪里"：该盯哪一列、哪个字段、哪几个数字。
   比如看 Pod 详情时会告诉你"看 Last State 里的 Exit Code：
   1 是应用自己崩的，137 是被 SIGKILL，143 是被 SIGTERM"。

**为什么是"选项点击"而不是"敲命令"**：这一关要训练的是
**"在多个都说得通的排查方向里挑对的那个"**——
那正是真实排障里最贵的失误来源。把命令形式固定下来，
注意力才能放在判断上，而不是放在拼写上。
候选动作里的干扰项全部取自关卡作者写好的**红鲱鱼**，
也就是真实事故里最常见的误判方向，不是随机凑数的。

**为什么选错不直接判错**：错误方向自己会不成立。
玩家选"重启 Pod"看到的是 Pod 依然 CrashLoopBackOff，
选"查内存"看到的是 reason 不是 OOMKilled。
这是排查能力的训练，不是记忆题的训练。

### 本地跑

```bash
cd /Users/admin/k8s-quest
python3 web/server.py                 # 默认 http://127.0.0.1:8770
K8S_QUEST_PORT=9000 python3 web/server.py   # 换端口
```

自检脚本：

```bash
python3 web/check_ui.py      # 无头 Chrome 逐屏核对渲染结果
python3 web/regress_web.py   # 全部关卡各走一遍 HTTP 接口，确认都能满分
```

### Web 层架构

```
web/
├── server.py           HTTP 后端（Python 标准库 http.server，零外部依赖）
├── levels_api.py       关卡数据模型：把 checks 编译成有序步骤 + 候选动作
├── static/
│   ├── index.html      页面骨架
│   ├── style.css       样式
│   └── app.js          前端逻辑（原生 JS，无框架）
├── check_ui.py         headless Chrome 端到端渲染核对
└── regress_web.py      Web 层全关卡回归
```

**三个关键设计**：

1. **Web 层不重新实现任何判定逻辑**。断言、计分、诊断回看历史
   全部来自 `tools/engine.py`，Web 层只做参数搬运与 JSON 序列化。
   终端版与浏览器版共用同一份引擎，所以两边判定口径必然一致——
   `web/regress_web.py` 与 `tools/regress.sh` 的分数逐关对得上。
2. **每个会话一份独立集群状态**。模拟集群的状态目录由环境变量指向，
   多浏览器同时玩同一关会互相污染，所以每个会话分配独立目录。
3. **步骤顺序是教学顺序，不是断言顺序**。关卡 YAML 里的 checks 是无序的断言集合，
   但排查是有顺序的：先看现象、再看事件、然后逐层深入、最后才动手修。
   `levels_api.build_steps` 负责把它排成玩家能跟着走的路径，
   并把同一条命令的多条断言合并成一个步骤。

### 一条踩坑：浏览器的"不安全端口"

部署时选了 6000 端口——`curl` 能通、API 全过，
但**浏览器打不开**，Chrome 报 `net::ERR_UNSAFE_PORT`
（它有一张不安全端口黑名单，6000、666x 等都在里面）。
所以"接口能用"不等于"网站能用"，最后换到 5001 才真正可用。
`web/check_ui.py` 就是为了守住这条：用真实浏览器打开，
而不是只测 HTTP 接口。

### 依赖

Python 3.8+ / `pyyaml` / 标准库。不需要 Docker、kubectl、FastAPI 或任何真实集群。

---

## 一、为什么完全不需要真实环境

本机环境实测结果决定了整个架构：

| 能力 | 实测状态 |
|---|---|
| `kind` v0.31.0 | 已安装 |
| `kubectl` v1.37.4 | 已安装 |
| `docker` v29.10.1 + `colima` v0.10.3 | 已安装，镜像加速已配置 |
| Docker Desktop | 已卸载，无 docker 二进制、无可用 daemon |
| `~/.kube/config` 里的 `kind-cicd-demo` | 配置在，但 server `https://127.0.0.1:51916` 已失效 |

结论：虽然工具链已经装齐，但每次练习都要拉镜像、起集群、真实地破坏环境再修复，**状态不可重复**。

所以本游戏**内置了一套模拟集群**（`tools/fakek8s.py`），把 kubectl 的输出按故障类型推导出来，完全离线运行。

这不是妥协，是更正确的设计：

- 真集群起环境要几分钟，每次练习环境状态都不一样；
- 注入故障必须真的破坏环境再修复，练习成本高且有副作用；
- **排障训练的核心是可重复**——同一个故障要能重放十遍，每遍都得到同样的观察结果，才形成肌肉记忆。

模拟集群还带来一个真集群给不了的好处：`describe` 输出里的每个细节都能对齐真实 kubelet 的形态（`Last State: Terminated (Exit Code: 1, Reason: Error)`、`QoS Class`、`back-off 5m0s restarting failed container`），所以练出来的判读能力是通用的。

### 多技术栈怎么模拟的

Kubernetes 只是其中一栈。其它栈走同一套机制（`tools/sim/`）：

```
tools/sim/
├── __init__.py   技术栈注册表 + 命令路由
├── state.py      模拟世界：主机、实例、依赖、故障
├── faults.py     故障判定注册表（按 fault.type 分派）
├── linux.py      top/free/vmstat/iostat/dmesg//proc、进程、句柄
├── net.py        dig/openssl/curl、502 与 504 的分层
├── mysql.py      PROCESSLIST、INNODB STATUS、锁等待、连接数
├── redis.py      INFO/SLOWLOG/--bigkeys、内存淘汰
├── kafka.py      消费组滞后、重平衡、分区倾斜
├── jvm.py        jstat/jstack/jcmd、GC、堆外、死锁
└── release.py    发布历史、配置差异、依赖树、回滚边界
```

三条设计约束：

1. **输出必须与真实现场同形**。`SHOW FULL PROCESSLIST` 的 Time 列、
   `jstat` 的累计计数、`iostat` 的 %util 与 await——判别力全在字段上，
   字段不真实，练习就练不到东西。
2. **判定内核完全共用**。`checks` 还是 `command` + `expect`，
   引擎不区分技术栈；`diagnosis` 回看历史、`fix` 看当前状态这两条语义
   在所有栈上一致。所以 k8s 关卡与 MySQL 关卡的分数是同一把尺子量出来的。
3. **路由按关卡声明的 stack 优先**。`curl` 这条命令 Linux 与网络都关心，
   先问关卡自己声明的栈，再回落到其它栈，不会串味。

**想练真集群怎么办？** `docs/ROADMAP.md` 第 1.2 节写了完整的本机搭建步骤，包括 Colima 镜像加速、残留 `credsStore` 清理等实测踩坑点。

---

## 二、快速开始（终端版）

```bash
cd /Users/admin/k8s-quest

./k8s.sh              # 主菜单
./k8s.sh play L01     # 直接开始第一关
./k8s.sh learn        # 知识体系学习
./k8s.sh exam         # 面试自测
./k8s.sh doctor       # 环境自检（确认零依赖可用）
./k8s.sh regress      # 全关卡回归（每关跑一遍观察->修复->判定）
```

或直接用底层命令：

```bash
python3 tools/game.py list        # 列出关卡与进度
python3 tools/game.py play L01    # 交互式闯关
python3 tools/game.py check L01   # 单独跑判定与计分
python3 tools/game.py hint L01 --tier 1
python3 tools/game.py reset L01   # 重置实验状态
python3 tools/game.py status
python3 tools/selftest.py         # 引擎自测（254 条断言）
bash tools/regress.sh             # 全关卡回归
```

依赖：**Python 3.11 + pyyaml**。没有其它任何要求，不需要 Docker、kubectl、kind 或网络。

---

## 三、怎么玩

`play` 之后进入一个循环：

**1. 事故简报** —— 先讲机制，再让你动手。简报包含：故障时间线、业务影响（订单损失金额）、SLA 时限、你能观察到的现象，以及**红鲱鱼**（合理但错误的线索，每条都写明为什么错）。

**2. 排查** —— 提示符里输入 kubectl 命令，模拟集群返回符合真实形态的输出：

```
k8s-quest[L01]> kubectl get pods -n ecommerce-prod -l app=checkout-service
NAME                               READY   STATUS             RESTARTS   AGE
checkout-service-7c9d4f6b8-m9z7q   0/1     CrashLoopBackOff   6          12m
```

**3. 卡关** —— 输入 `hint` 逐级拿提示。tier 1 是方向，tier 2 是路径，tier 3 才接近答案。

**4. 交卷** —— 输入 `solve` 触发判定，逐条告诉你哪条没过、过的是什么。

**5. 结算与复盘** —— 分数构成、根因判定、以及这一关真正要记住的那条原理。

### 两个关键设计

**判定看状态，不看命令。** 引擎不知道你敲了什么，只跑一组断言（`checks`）看集群是否恢复了。

**诊断类检查回看历史。** 这是让"先诊断后修复"能通关的关键：证据是"修复之前观察到的现象"。修好之后 exit code 变成 0、env 列表多出 DATABASE_URL，这些"故障还在时"的证据就消失了。所以诊断类检查（`category: diagnosis`）只要玩家在历史中执行过同一条命令并观察到过正确现象，就算通过；修复类检查只看当前状态。

---

## 四、目录结构

```
k8s-quest/
├── k8s.sh                终端版统一入口（主菜单 + 子命令）
├── web.sh                浏览器版启动器（--check / --browser）
├── levels/               关卡定义，一个 YAML 一关
│   ├── L01-example.yaml  参考关卡，完整可玩，同时是 schema 模板
│   ├── L01-solution.md   导师解答：命令序列、每步该看到什么、推理过程
│   ├── L02.yaml ~ L59.yaml 已完成的关卡
│   ├── README.md         k8s 关卡的 schema 规范与编写指引
│   └── SIM-LEVEL-GUIDE.md 非 k8s 技术栈关卡的 schema 规范（另见 docs/）
├── lab/
│   ├── manifests/L0x/    各关卡的 k8s 清单（注入故障前的"正确"版本）
│   └── state/            运行时状态（模拟集群的 JSON）
├── web/                  浏览器版
│   ├── index.html        页面骨架
│   ├── server.py         HTTP 后端（标准库，零外部依赖）
│   ├── cache.py          响应缓存：静态文件与关卡内容按内容指纹缓存
│   ├── acts.py           幕的定义（数据驱动，不在前端写死）
│   ├── static/style.css  样式
│   ├── static/app.js     前端逻辑（原生 JS，无框架）
│   ├── levels_api.py     关卡步骤模型：checks 编译成有序步骤 + 候选动作
│   ├── stack_profiles.py 各技术栈的步骤顺序、候选动作与"看哪里"提示
│   ├── regress_web.py    Web 层回归（每关走一遍 HTTP 接口）
│   └── check_ui.py       headless Chrome 端到端渲染核对
├── tools/                引擎（终端版与浏览器版共用）
│   ├── game.py           主入口：list/play/check/hint/reset/status/doctor
│   ├── engine.py         核心：关卡加载与形状规范化、断言匹配、计分、进度持久化
│   ├── fakek8s.py        模拟 kubectl（确定性集群模拟器）
│   ├── sim/              多技术栈模拟器
│   │   ├── __init__.py   技术栈注册表与命令路由（按关卡声明的 stack 优先）
│   │   ├── state.py      模拟世界：主机、实例、依赖、故障
│   │   ├── faults.py     故障判定注册表（按 fault.type 分派）
│   │   ├── linux.py      Linux 主机：水位、/proc、进程、句柄
│   │   ├── net.py        网络与接入：DNS、TLS、502/504、丢包
│   │   ├── mysql.py      MySQL：锁等待、慢查询、连接数、主从延迟
│   │   ├── redis.py      Redis：大 key、内存淘汰、慢日志
│   │   ├── kafka.py      Kafka：消费滞后、重平衡、分区倾斜
│   │   ├── jvm.py        JVM：GC、堆外、线程池、死锁
│   │   └── release.py    发布与变更：配置漂移、依赖冲突、回滚边界
│   ├── validate_levels.py 关卡 schema 校验器（按 stack 分派规则）
│   ├── selftest.py       引擎自测
│   ├── bench.py          性能基准：量服务端单请求处理耗时
│   ├── regress.sh        全关卡回归（终端路径）
│   ├── doctor.sh         环境体检
│   └── README.md         引擎说明与命令覆盖矩阵
├── knowledge/            知识体系与面试自测
│   ├── index.py          知识点索引（list/topic/by-level/gaps）
│   ├── topics.yaml       知识点：机制、故障表现、排查判据、面试问法
│   ├── quiz_bank.yaml    选择题
│   ├── scenarios.yaml    场景题（含参考排查路径与评分要点）
│   └── exam.py           自测模式入口
├── progress/             玩家进度
└── docs/
    ├── ROADMAP.md        系统学习路线图（从入口到精通的完整知识地图）
    ├── CURRICULUM.md     故障排查导向的完整知识体系
    ├── INTERVIEW-GUIDE.md 面试复习指南
    ├── CHECKLIST.md      SRE 排障自查清单
    └── SIM-LEVEL-GUIDE.md 非 k8s 技术栈关卡的编写规范
```

---

## 五、三条学习路径

这套东西同时服务三种需求：

**路径一：闯关**（`./k8s.sh play L01`）

全部关卡按十幕推进，每一关都是一次真实形态的生产故障：

| 关卡 | 幕 | 故障 | 教的核心机制 |
|---|---|---|---|
| L01 | 一 | checkout-service 全部 CrashLoopBackOff | CrashLoopBackOff 是结论不是原因；exit code 1/137/143 的判读；修复落在 Deployment 模板 |
| L02 | 一 | 扩了节点还是排不上 | ResourceQuota 是命名空间级准入约束，与节点容量是两层独立限制 |
| L03 | 一 | 服务在、Pod 全绿，就是没有流量 | Service 存在不等于有后端；选择器是精确字符串匹配；静默失败 |
| L04 | 二 | 解析不出来的上游 | 集群 DNS 与 ndots 规则；"配置缺失"导致解析失败 |
| L05 | 二 | 订单服务起不来 | ConfigMap 对象缺失 vs key 缺失；ContainerCreating 说明容器从未启动 |
| L06 | 二 | 高峰期被自己杀掉 | liveness 管重启、readiness 管流量；liveness 阈值必须保守 |
| L07 | 三 | 促销流量下被内核杀死 | OOMKilled 的 exit code 137；limits 与 requests 职责完全不同 |
| L08 | 三 | 大促节点加了污点 | taint 与 toleration 的匹配语义；toleration 不等于"允许调度" |
| L09 | 三 | 引用的 PVC 根本没创建 | 存储绑定失败导致 Pending；Pod 与 PVC 的绑定时序 |
| L10 | 四 | 灰度版本拉不到镜像 | 回滚能止血，但回滚不是解法；回滚的能力边界 |
| L11 | 四 | 灰度卡在半路，一个副本都起不来 | 滚动更新的推进条件是"新 Pod 就绪"；发布时配置与代码必须一起到位 |
| L12 | 四 | 三个副本全在 Running，却一个请求都收不到 | Service 的 targetPort 指向了没人监听的端口；Running 不代表能被 Service 正确寻址 |
| L13 | 四 | 集群全绿，业务却在重复扣款 | leader election 的租约续期断了导致脑裂；分布式协调提供的是效率而不是正确性 |
| L14 | 四 | 跨服务调用超时 | NetworkPolicy 选中了服务却没有放行规则；超时比拒绝更模糊 |
| L15 | 四 | 外部域名 404 | Ingress 后端指向不存在的 Service；集群内正常、外部不通 |
| L16 | 四 | 副本够却驱逐不掉 | PodDisruptionBudget 的 minAvailable 等于副本数；可驱逐数实时算 |
| L17 | 四 | 副本全排不上 | 节点亲和性是硬约束；与污点容忍方向相反 |
| L18 | 四 | 副本数反复横跳 | HPA 缩容稳定窗口太短；抖动是窗口问题不是指标问题 |
| L19 | 四 | 发布时大量 502 | 优雅停机要同时配 preStop 钩子与足够的停机窗口 |
| L20 | 五 | 接口大面积报 Too many open files | 句柄是"名额"不是"资源"；先排除 CPU/内存/磁盘再顺着 /proc 找进程 |
| L21 | 五 | load 高但 CPU 空闲 | load 统计的是等调度的任务；r 大 wa 小与 r 小 wa 大指向不同的瓶颈 |
| L34 | 七 | 一条长事务把整张表锁住 | 行锁属于事务；CPU 空闲 + 慢查询日志为空 = 锁等待 |
| L55 | 十 | 同一服务三个实例三种配置 | 配置漂移；revision 相同不代表 config_hash 相同 |

后面六幕（主机与系统、网络与接入、数据库与缓存、消息与中间件、运行时与性能、
发布与变更）的关卡与上面同样的三段式：讲原理 → 观察现场 → 定位根因 → 修复 → 复盘。

每关都是一次真实形态的生产故障：讲原理 → 观察现场 → 定位根因 → 修复 → 复盘出可迁移的原则。

**路径二：系统学习**（浏览器版的「知识体系」标签页，或 `./k8s.sh learn`）
`knowledge/topics.yaml` 里的知识点，每个包含四层：是什么 / 为什么这样设计（不这样设计会付出什么代价）/ 常见故障表现 / 排查路径与判据，外加面试问法与答题要点。

`./k8s.sh gaps` 可以查知识点与关卡之间的覆盖缺口。

配套 `docs/ROADMAP.md`（从入口到精通的系统学习路线图，补齐关卡未覆盖的集群运维、存储进阶、弹性、服务网格等主题）、`docs/CURRICULUM.md`（故障排查导向的完整知识体系，15 个分类）、`docs/INTERVIEW-GUIDE.md`（面试复习，20 题带完整答案要点）、`docs/CHECKLIST.md`（现场排障清单）。

**路径三：面试自测**（浏览器版的「面试自测」标签页，或 `./k8s.sh exam`）
- **选择题**（12 道）：考"判据"。干扰项都对应一个真实的误判方向，与关卡里的红鲱鱼同源。
- **场景题**（8 道）：给一个故障现场，要求写出排查步骤顺序。给参考答案路径与评分要点，判分点是顺序是否合理、判据是否用对、错误方向是否被排除。

---

## 六、加新关卡

1. 复制 `levels/L01-example.yaml` 改内容。
2. 在 `lab/manifests/LXX/` 放这一关的清单。
3. 写 `checks`（断言）与 `hints`（分级提示）。
4. 校验：`python3 tools/validate_levels.py levels/LXX.yaml`
5. 回归：`bash tools/regress.sh`（每关跑一遍观察→修复→判定，确认能满分）
6. 试玩：`./k8s.sh play LXX`

校验器会拦住：字段缺失、断言格式写错、分值合计对不上、清单文件路径不存在。

### 写关卡时踩过的坑（都是实际返工出来的）

**断言要用玩家实际会敲的命令形态。**
`kubectl get pods`、`describe pod`、`get events`、`get quota`、`get endpoints` 这些表格命令才是玩家会敲的。
写成需要精确复现的 jsonpath，玩家明明做过正确的观察却拿不到诊断分。
表格输出能覆盖的判据：READY 列（0/1 vs 1/1）、STATUS 列（CrashLoopBackOff / Pending / ContainerCreating / Running）、
事件 reason 与 message、describe pod 的 `Exit Code: N`、describe deployment 的 Environment 与探针段。

**diagnosis 类与 fix 类的断言方向不能写反。**
diagnosis 类断言的是"故障还在时"的现象（exit code 是 1、env 里查不到某项），
fix 类断言的是"修好之后"的样子。写反了照样判不过。

**`fault:` 要显式声明目标对象。**
顶层 `fault:` 块里写 `target_deployment` / `target_container` / `target_configmap` 等，
不要指望引擎从描述文本里猜。猜错的默认症状是事件里出现 `configmap "app-config" not found` 这种
与关卡不符的名字。

**清单可以是"正确的"也可以是"带故障点的"。**
两种写法引擎都支持：给正确的清单让引擎注入故障，或者自己在清单里写下故障点。
`service_no_endpoints` 这一类是后者。

**故障修好的判据是"成因"而不是"结果"。**
引擎判故障是否修好，看的是声明的成因是否被消除（env 缺什么、探针路径对不对、配额够不够），
不看 Pod 是否就绪——就绪状态本身由故障推导，拿它判定就是循环依赖。

**先写关卡再核对引擎的真实输出。**
写完一条断言，先用 `kubectl get/describe` 实际看一眼输出长什么样，
再决定 expect 的内容。凭想象写断言是返工的主要来源。

---

## 七、和「看文档学技术栈」的区别

- **先讲原理再看现象。** 每关动手前先把机制讲透，因为排障能力建立在因果链推理上，不是命令记忆。
- **红鲱鱼是必需品。** 真实排障最大的成本是在错的方向上耗时间。每关都埋了合理但错误的线索，并明确说明为什么错——训练的是"排除"的能力。
- **判据是状态不是命令。** 练的是"怎么让系统恢复"，不是"怎么敲命令"。
- **复盘收口到原理。** 每关最后给一条可迁移的原则，而不是"这关答案是什么"。
- **三路合一。** 同一套知识点同时是闯关内容、学习资料和面试题库，不重复维护。
