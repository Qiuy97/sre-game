# k8s-quest 引擎

Kubernetes 排障游戏的引擎层。本目录包含全部运行代码，不含关卡内容。

## 一句话设计原则：只支持模拟集群

**本游戏完全离线运行。** 只依赖 Python 3.11 与 pyyaml，不需要 Docker、kubectl、
kind，也不需要任何真实 Kubernetes 环境。

这不是能力不足或临时妥协，而是刻意的设计决策：

1. **起环境慢。** 真集群要拉镜像、等节点就绪、等控制面选举，常常比练习本身还长。
2. **依赖 Docker。** kind 需要容器运行时，在服务器或受限环境里往往装不上。
3. **环境状态不可控。** 上一次练习留下的 Deployment、Event、Pod 会污染下一次，
   玩家看到的东西因机器而异，题目不再可复现。
4. **故障注入必须真的破坏环境。** 模拟真实集群去制造 CrashLoopBackOff 或
   OOMKilled，代价大且不精确。

排障训练的核心是**可重复**：同一个故障能重放十遍、每次得到完全相同的观察结果，
肌肉记忆才可能形成。真集群做不到这一点，模拟集群可以。

因此本引擎**不提供** `--real-cluster` 开关，也不保留任何依赖真 kubectl 的代码路径，
避免留下看似可用、实际半成品的入口。

## 目录结构

```
tools/
  engine.py     共享核心：关卡加载与规范化、expect 匹配器、评分、进度持久化
  fakek8s.py    模拟 kubectl 的 CLI，集群状态是 lab/state/ 下的 JSON
  game.py       游戏主程序：list / play / check / hint / reset / status / doctor
  doctor.sh     环境自检脚本（shell 版报告）
  selftest.py   引擎自检，内联构造关卡跑通全流程
  README.md     本文件
```

## 快速开始

```bash
python3 tools/game.py doctor          # 环境自检，确认可以直接开始
python3 tools/game.py list             # 列出关卡
python3 tools/game.py play L01         # 开始一关（交互式）
python3 tools/game.py check L01        # 只跑评分，不交互
python3 tools/game.py hint L01 --tier 2
python3 tools/game.py status           # 总体进度
python3 tools/game.py reset L01        # 重置本关
python3 tools/selftest.py              # 引擎自检
```

## 交互循环

进入 `play` 后先打印**事故简报**与**背景原理**（先教机制，再让玩家动手），然后进入
类似 shell 的提示符：

```
k8s-quest[L01]> kubectl get pods -n ecommerce-prod
```

- 玩家输入任意 kubectl 命令，直接在模拟集群上执行并打印输出
- `hint` 揭示下一层提示
- `solve` 运行评分检查
- `status` 看总体进度
- `reset` 重置本关的集群状态
- `exit` 退出（进度会保存）

## 模拟集群的工作方式

集群状态是磁盘上的 JSON：

```
lab/state/
  _meta.json          全局元数据，含 fault 声明
  ns_<namespace>.json 每个命名空间的全部资源
```

关卡 YAML 声明初始 manifest 与注入的故障，引擎把它们物化成集群状态。
**所有模拟行为都由 fault 声明推导**，因此同一个故障永远给出同样的输出：

- `crash_loop_backoff` —— 容器反复退出，`Last State: Terminated (Exit Code: 1, Reason: Error)`，
  `Restart Count` 持续增长，事件里出现 BackOff / Failed
- `image_pull_backoff` —— 容器根本没起来，日志为空，事件里出现 Failed / BackOff
- `oom_killed` —— `Exit Code: 137`，`Reason: OOMKilled`
- `readiness_probe_failure` —— 容器 Running 但 Ready=False，事件 Unhealthy
- `liveness_probe_failure` —— 容器被反复杀死
- `pending_*` / `quota_exceeded` —— Pod 停在 Pending，事件 FailedScheduling
- `service_no_endpoints` —— Pod 健康但 Service 没有后端（503）
- 其余类型见 `fakek8s.py` 的 `FAULT_TYPES`

#### 故障的注入与清除

故障存放在 `lab/state/_meta.json` 的 `fault.type` 里。**每一种故障类型都有自己
的"修好"判据**，判据是对**集群当前状态**的检查，而不是对某条命令的检查。

所有会改动集群的命令（`apply`、`patch`、`set image`、`set env`、`scale`、
`rollout undo`）在改完之后都会重新判定一次：判据满足就把 `fault.type` 置为
`none`，故障随之消失，Pod 恢复正常、Service 端点重新填充。

这样做的原因：**修复路径必须是开放的**。玩家用 `apply` 提交修正后的 Deployment、
用 `patch` 改探针、用 `scale` 调整副本数，只要最终把集群改对了就算修好，
而不是绑定在某一条命令上。

各故障类型的判据与所需声明：

| fault.type | 判据 | 关卡需要声明 |
|---|---|---|
| `crash_loop_backoff` | 故障描述里点名的必需环境变量已出现在模板 env 中 | `description` 里点名变量，如"缺少 DATABASE_URL" |
| `dns_failure` | 同上 | 同上 |
| `image_pull_backoff` | 模板镜像已不是 `bad_image` | `bad_image` |
| `oom_killed` | 内存上限已超过故障时的上限 | `memory_limit_bytes`（故障时的字节数） |
| `readiness_probe_failure` | 探针配置已改正 | `expected_probe: {path, port}` |
| `liveness_probe_failure` | 探针配置已改正 | `expected_probe: {path, port}` |
| `pending_unschedulable` | Pod 模板声明了 toleration | 无 |
| `pending_insufficient_cpu` | **单个 Pod** 的 cpu requests 已降到节点容量以内 | `request_limit_cpu`（如 `"500"` 或 `"2"`） |
| `pending_insufficient_memory` | **单个 Pod** 的 memory requests 已降到节点容量以内 | `request_limit_memory`（如 `"1Gi"`） |
| `quota_exceeded` | **所有副本** cpu requests 之和已降到命名空间配额以内 | `request_limit_cpu` |
| `pending_pvc_pending` | 声明的 PVC 已存在且已 Bound | `target_pvc` |
| `configmap_missing` | 目标 ConfigMap 已存在 | `target_configmap` |
| `secret_missing` | 目标 Secret 已存在 | `target_secret` |
| `service_no_endpoints` | Service 的 selector 已能选中副本 | `target_service` |
| `wrong_port` | 容器端口已与 Service 目标端口一致 | `target_service` |
| `node_not_ready` | 副本已调度到健康节点，或节点已恢复 Ready | `target_node` |

**配额上限与节点容量的区别**（写关卡时容易搞混）：

- `quota_exceeded` 模拟的是**命名空间 ResourceQuota** 超限。配额约束的是整个命名空间的
  资源总量，所以判据是"**所有副本**的 requests 之和 <= 配额"。
- `pending_insufficient_cpu` / `pending_insufficient_memory` 模拟的是**单个节点**的
  可分配资源不足。节点容量约束的是单个 Pod，所以判据是"**单个 Pod** 的 requests <= 节点容量"。

单位由引擎在 `fault_config` 阶段统一归一化，之后所有比较都在同一量纲上进行：

- `request_limit_cpu` —— 无论写 `"500m"`、`"2"` 还是数字 `2`，都归一化成**毫核**
- `request_limit_memory` —— 无论写 `"1Gi"`、`"512Mi"` 还是字节数，都归一化成**字节**

判据刻意**不使用**"Pod 是否就绪"这类派生状态：就绪状态本身由故障推导，
故障还在时永远不可能就绪，拿它判定就成了循环依赖。判据一律落在**声明的成因**
上（env 缺什么、探针配错什么、配额多少、selector 选不中什么）。

`rollout undo` 会把已清除的故障恢复成原始类型（记在 `fault.original_type`），
所以"回滚"不是解法。

### 故障症状必须可区分

不同故障类型允许在 **Pod 状态**上撞车——真实集群里 `CrashLoopBackOff` 也可能
由多种根因引起。区分它们靠的是**事件与日志**：

- `crash_loop_backoff` —— 事件 BackOff / Failed，日志是启动阶段异常栈
- `dns_failure` —— 事件 Failed，日志是 `failed to resolve upstream address`
- `liveness_probe_failure` —— 事件 Killing / Unhealthy，日志是 `health check timed out`
- `oom_killed` —— 事件 OOMKilling，退出码 137，Reason 为 OOMKilled
- `readiness_probe_failure` —— 事件 Unhealthy，容器 Running 但 Ready=False

`tools/selftest.py` 会对全部故障类型跑一遍"完整观察画像（状态 + 端点 + 事件 + 日志）
两两可区分"的断言，撞车即失败。

### 稳定 Pod 名与 leader election

有一类故障的集群层是**完全健康**的：Pod Running、READY 1/1、RESTARTS 0、事件流干净、
端点正常——异常只落在协调层。`leader_election_split_brain`（领导者选举脑裂）就是
这一类：租约到期后旧 leader 不知道自己已失效，新 leader 认为可以接管，两个实例
同时消费同一批订单，业务上重复扣款，而集群层一个异常信号都没有。

这一类关卡能成立有两个前提：

**一、Pod 必须有稳定标识。** 默认的 Pod 名带 ReplicaSet 的随机后缀
（`order-processor-7c9d4f6b8-x2k4p`），玩家没法按名字分别观察各个实例，
也写不出可复现的断言。开启 `stable_pod_names` 后改用 StatefulSet 风格的有序名
（`order-processor-0`、`-1`、`-2`）：

```yaml
fault:
  type: leader_election_split_brain
  stable_pod_names: true        # 默认对 leader_election_split_brain 生效
```

**二、日志必须能区分实例，并暴露重复消费。** 脑裂的证据在业务日志里：

```
# 非 leader 实例
[ts] INFO  attempting to acquire lease order-processor-leader
[ts] INFO  lease order-processor-leader is held by another instance, waiting

# 脑裂的两个 leader 实例
[ts] INFO  attempting to acquire lease order-processor-leader
[ts] INFO  acquired leadership of lease order-processor-leader
[ts] INFO  starting to consume orders from topic order-events
[ts] INFO  consumed order batch 2026-12-08-batch-0071
```

**批次号相同**是关键细节：它直接说明两个实例处理的是同一批订单，
玩家不必自己推理"重复扣款"是怎么发生的。

该故障类型的默认约定（关卡不写也生效）：`stable_pod_names` 为真、
`lease_holder` 归一化成连字符风格（`order-processor_0` → `order-processor-0`，
因为 holderIdentity 在真实集群里就是 Pod 名）、`leader_instances` 为 `[1, 2]`。
关卡可以用 `lease_holder_format: keep` 保留原样下划线写法。

修复有两条路径，都落在**成因**上：

- Lease 的 `renewTime` 被更新（续期恢复）——判据是 renewTime 落在有效期内，
  玩家用 `kubectl patch lease/<name> -p '{"spec":{"renewTime":"..."}}'` 即可
- 副本数降到 1（只剩一个处理者）——`kubectl scale deployment/<name> --replicas=1`

注意 Lease 的时间解析用 UTC（`calendar.timegm`）。用 `time.mktime` 会把 UTC
字符串当本地时间解析，在 UTC+8 的机器上凭空差出 8 小时，"15 秒前续期"会被
算成"8 小时前续期"。

### manifest 里的配置整段保留

模拟集群在物化 Deployment 与 Pod 时，**容器与 Pod 模板的配置整段保留**，
只补引擎自己需要的默认值。`livenessProbe`、`readinessProbe`、`startupProbe`、
`volumes`、`volumeMounts`、`tolerations`、`nodeSelector` 等字段全部保留。

这条规则不是洁癖，是功能要求：这些字段本身就是某些故障的**成因**。
比如探针路径写成 `/healthz` 而应用实际提供 `/actuator/health/liveness`——
如果引擎把它丢掉，玩家在 `describe` 里根本看不到探针配置，只能从 Killing
事件倒推，诊断就成了猜谜。保留之后，`describe deployment` 与 `describe pod`
都会渲染探针段落，玩家能直接读到 path、port、timeoutSeconds、failureThreshold。

`tools/selftest.py` 里有对应断言（字段保留 + describe 渲染）。

## 确定性

输出中**不含随机数，也不含真实墙钟时间**。所有时间戳基于固定的模拟时刻
`fakek8s.SIM_EPOCH`，同一关卡的同一状态在任何机器、任何时刻都给出逐字节相同的输出。
`game.py doctor` 的第 7 项会实际跑一次重复执行比对来验证这一点。

## 命令覆盖矩阵

| kubectl 命令 | 模拟集群 | 说明 |
|---|---|---|
| `get pods` | 支持 | 支持 `-n`、`-l`、`-o wide/json/yaml/name/jsonpath=` |
| `get deployments` | 支持 | 同上 |
| `get services` | 支持 | 同上 |
| `get events` | 支持 | 同上；事件按 Pod 维度生成 |
| `get nodes` | 支持 | |
| `get namespaces` | 支持 | |
| `get configmaps` | 支持 | |
| `get secrets` | 支持 | |
| `get endpoints` | 支持 | 同上 |
| `get replicasets` | 支持 | 同上 |
| `get pvc` | 支持 | 同上 |
| `describe pod/NAME` | 支持 | 完整 kubelet 风格：Status / Containers / State / Last State / Conditions / Events |
| `describe deployment/NAME` | 支持 | |
| `describe service/NAME` | 支持 | |
| `describe node/NAME` | 支持 | |
| `logs POD` | 支持 | 支持 `-c`、`--previous`、`--tail N`、`-a`、`-l`（按标签批量看） |
| `exec POD -- CMD` | 部分 | 只支持 `cat /etc/hosts`、`cat /etc/resolv.conf`、`env`、`hostname`、`cat <路径>` |
| `apply -f FILE` | 支持 | YAML 或 JSON；合并进现有状态并重新派生事件与 Endpoints |
| `set image deployment/NAME C=IMG` | 支持 | |
| `set env deployment/NAME K=V` | 支持 | 也支持 `K-` 删除与 `--from=configmap/NAME` |
| `rollout undo deployment/NAME` | 支持 | |
| `rollout history / status` | 支持 | |
| `scale deployment/NAME --replicas=N` | 支持 | |
| `patch deployment/NAME -p JSON` | 支持 | 也支持 `service/NAME`、`configmap/NAME` 等其它资源 |
| `top pods` | 支持 | |
| `version` | 支持 | |
| `port-forward` / `cp` / `apply --prune` / `delete` | 不支持 | 会返回明确的中文错误提示 |

资源缩写（`po`、`deploy`、`svc`、`cm`、`ep`、`rs`）与 `kubectl get pod NAME`
这类单数写法均可识别。

**资源目标的两种写法都支持**：`kind/name` 与 `kind name`。例如
`kubectl patch deployment/web -p ...` 与 `kubectl patch deployment web -p ...`
等价。`describe`、`patch`、`set image`、`set env`、`scale`、`rollout undo`
都适用——写关卡的 check 命令时两种形式随便用。

**命令不支持的写法**：

- 命令替换与管道：`$(...)`、反引号、`|` 都不支持。命令按空白朴素切分，
  check 里不能写 `$(kubectl get pod ... | head -1)` 这类复合命令。
- `logs` 不带 Pod 名时，必须用 `-l` 指定标签选择器。

## 关卡 schema

引擎的**权威格式**如下。`checks` 与 `scoring` 是必填的。

```yaml
id: L01                       # 必填，唯一
title: 关卡标题                # 必填
difficulty: 2                 # 选填
briefing: |                   # 必填，事故简报（先教机制再让玩家动手）
  订单提交接口返回 503 ...
theory: |                     # 选填，背景原理
  CrashLoopBackOff 是结论不是原因 ...
time_limit: 1800              # 选填，秒数；影响时间加分
lesson: |                     # 选填，通关后给出的可迁移原则
  ...
manifests:                    # 选填，初始 manifest 文件路径
  - lab/manifests/L01/deployment.yaml
fault:                        # 必填，注入的故障
  type: crash_loop_backoff    # 必填，见 fakek8s.FAULT_TYPES
  namespace: ecommerce-prod
  target_deployment: checkout-service
  target_container: checkout-service
  exit_code: 1
  restart_count: 7
checks:                       # 必填，至少一条
  - id: pod_running           # 必填，唯一
    name: 副本全部进入 Running
    category: fix             # 选填：diagnosis / fix，影响评分分组
    description: ...
    command: kubectl get pod -n ecommerce-prod -l app=checkout-service
    expect:                   # 必填，可为单个字符串或列表
      - contains:Running
      - not_contains:CrashLoopBackOff
scoring:                      # 必填，评分项，键名由关卡自定义
  diagnosis_correct:
    label: 诊断正确
    weight: 40
    from: builtin:diagnosis   # 选填：builtin:diagnosis / builtin:fix /
                              #       builtin:red_herring / builtin:time_bonus
                              #       或某个 check id / check category
  fix_applied:
    label: 修复到位
    weight: 30
    from: builtin:fix
  no_red_herring:
    label: 未走弯路
    weight: 15
    from: builtin:red_herring
  time_bonus:
    label: 时间加分
    weight: 15
    from: builtin:time_bonus
hints:                        # 选填，提示按层级递进
  - tier: 1
    text: 先看 Pod 的 restartCount 和 AGE ...
  - tier: 2
    text: 用 kubectl describe pod 看 lastState.terminated 里的 exit code ...
solution: |                   # 选填，通关后展示的解法解析
  ...
```

### expect 匹配器

| 写法 | 含义 |
|---|---|
| `contains:X` | 输出包含子串 X |
| `not_contains:X` | 输出不包含子串 X |
| `equals:X` | 输出（去空白后）等于 X |
| `not_equals:X` | 输出不等于 X |
| `exists` | 输出非空 |
| `not_exists` | 输出为空 |
| `count_gte:N` | 有效行数 >= N |
| `count_lte:N` | 有效行数 <= N |
| `count_equals:N` | 有效行数 == N |
| `regex:PATTERN` | 输出匹配正则（多行用 DOTALL） |
| `not_equals:X` | 输出不等于 X |

不带前缀时默认 `equals`。

### 评分

评分项的键名与权重全部来自关卡 YAML，引擎不硬编码任何评分键。`from` 指定来源：

- `builtin:diagnosis` —— `category=diagnosis` 的检查按通过比例计分
- `builtin:fix` —— `category=fix` 的检查按通过比例计分
- `builtin:red_herring` —— 未触发红线动作才得分
- `builtin:time_bonus` —— 用时越接近时限，得分越高；超时为 0
- 某个 check id —— 该检查通过才得分
- 某个 check category —— 该组检查按通过比例计分

省略 `from` 时按键名语义推断（`diagnosis_*`、`fix_*`、`no_red_herring*`、`*time_bonus*`）。

### 诊断类检查的历史回看

诊断类检查（`category=diagnosis` 或 id 以 `diag` 开头）断言的往往是"故障还在时"
的现象，例如 CrashLoopBackOff 的 exit code 是 1、env 里查不到 DATABASE_URL。
玩家修好之后这些证据就消失了。

因此诊断类检查在满足以下任一条件时判为通过：

1. 当前状态下匹配成功；
2. 历史上执行**同一条命令**时，输出曾匹配成功。

修复类检查只看当前状态，那是修复是否生效的直接证据。

## 兼容的简写形状

课程同事的关卡用的是另一套形状。引擎在加载时做一次规范化（`engine.normalize_level_doc`），
两种形状都能加载，语义等价。

简写形状与引擎形状的对应关系：

| 引擎字段 | 简写形状 | 规范化规则 |
|---|---|---|
| `fault` | `lab.injected_faults[0]` | 由 `id` 按子串匹配推导 `type`；`applied_where` / `expected_symptom` / `description` 保留进 fault |
| `fault.namespace` | `lab.namespace` | 直接取用 |
| `manifests` | `lab.manifests` | 元素可以是字符串或 `{path, purpose}`，取 `path` |
| `scoring` | `score.breakdown` | `["diagnosis_correct: 40", ...]` 转成 `{key: {weight, label}}` |
| `checks[].expect` | 单个字符串 | 统一成列表 |
| `checks[].name` | `description` | description 优先作为展示名 |
| `briefing` | `incident.title` + `incident.impact` + `incident.timeline` + `briefing.success_criteria` | 拼成事故简报 |
| `theory` | `briefing.theory` + `briefing.mental_model` + `briefing.tools_intro` | 拼成背景原理 |
| `solution` | `solution.explanation` + `solution.fix_command` | 拼成解法文本，`fix_command` 单独保留 |
| `hints` | `hints[].tier/text` | 统一成 `{tier: text}` |
| `red_herrings` | `incident.red_herrings[].what/why_wrong` | 拼成可读文本 |
| `time_limit` | `incident.sla_deadline_minutes` | 分钟转秒 |
| `lesson` | `concept` | 直接取用 |

`fault.type` 的推导规则（按 id 小写子串匹配，顺序即优先级）：

```
missing_database_url_env / missing_env / env / crash_loop / crashloop  -> crash_loop_backoff
err_image_pull / image_pull / imagepull / pull_fail                      -> image_pull_backoff
oom / memory_limit                                                      -> oom_killed
readiness / probe_fail                                                  -> readiness_probe_failure
liveness                                                                -> liveness_probe_failure
pending_insufficient_cpu / insufficient_cpu                              -> pending_insufficient_cpu
pending_insufficient_memory / insufficient_memory                        -> pending_insufficient_memory
pending_unschedulable / unschedulable / taint                            -> pending_unschedulable
pvc / volume_bind                                                       -> pending_pvc_pending
no_endpoints / service_no_endpoints                                      -> service_no_endpoints
dns                                                                     -> dns_failure
node_not_ready / node                                                   -> node_not_ready
quota                                                                   -> quota_exceeded
wrong_port / port_mismatch                                              -> wrong_port
configmap                                                               -> configmap_missing
secret                                                                  -> secret_missing
```

推导不出来时会给出明确的中文错误，并提示改用顶层 `fault: {type: ...}` 显式声明。

## 新增一个关卡

1. 在 `lab/manifests/<关卡ID>/` 放初始 manifest（Deployment / Service / ConfigMap 等）。
2. 在 `levels/` 放 `<关卡ID>.yaml`，按上面的权威 schema 写，或用简写形状。
3. 自检：

```bash
python3 tools/game.py list            # 确认校验通过
python3 tools/game.py check <关卡ID>   # 确认未修复时检查按预期失败
python3 tools/game.py play <关卡ID>    # 手动通关一遍
```

写故障时注意两点：

- `fault.type` 决定模拟行为，`target_deployment` / `target_container` 决定故障作用在哪个对象上。
- 诊断类检查要断言"故障还在时"的现象，引擎会用历史回看机制正确处理。

## 进度文件

`progress/progress.json`，采用**临时文件 + rename** 的原子写入，任何时刻都不会读到
半截内容。文件损坏时自动回退为空进度，不会让玩家看到 traceback。

## 自检

```bash
python3 tools/selftest.py
```

自检不依赖任何关卡文件，内部内联构造一个最小关卡，在临时目录里跑完整流程：
YAML 解析、expect 匹配器、集群构建、get/describe/logs 命令、修复与回滚命令、
检查执行与评分、进度写入读回、关卡校验、命令安全策略、game CLI。
任一断言失败则退出码非 0。
