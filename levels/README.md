# 关卡编写规范（levels schema 参考）

本文件是 L02-L12 的编写依据。任何新增关卡都应严格遵循此 schema；L01-example.yaml 是完整可玩的样例，字段填充方式以它为准。

## 文件约定

| 文件 | 命名 | 说明 |
| --- | --- | --- |
| 关卡定义 | `L01-example.yaml`、`L02.yaml` | 一个关卡一个 YAML 文件，除 L01 作为样例外，其余用关卡编号命名 |
| 参考解答 | `L01-solution.md` | 每关建议配套一份，写诊断命令序列、每步应观察到什么、推理过程与修复动作 |
| 实验清单 | `lab/manifests/L01/*.yaml` | 由 tools/lab 方向的协作者维护，本目录只在 `lab.manifests` 中引用路径 |

文件命名不统一是刻意的：`L01-example.yaml` 一眼说明这是模板样例，新关卡从 `L02.yaml` 开始编号。

## 顶层字段

```yaml
id: L01                      # 关卡编号，与文件名一致，全局唯一
title: "..."                 # 关卡标题，中文，面向玩家展示
act: 1                       # 所属幕，1-4
difficulty: 1-5              # 难度
concept: "..."               # 本关主要教学的 Kubernetes 概念
concepts: ["...", "..."]     # 支撑概念，可多个
tags: ["..."]                # 检索标签，用于按主题筛选关卡
```

**act** 取值与含义：1 基础观察，2 网络与配置，3 调度与资源，4 可靠性与恢复。

**difficulty** 反映同时需要调用的机制数量与需要排除的干扰项数量，不是关卡长度。Act 1 建议 1-2，Act 2 建议 2-3，Act 3 建议 3-4，Act 4 建议 4-5。

**concept** 写玩家在本关需要建立的因果认知，不是命令或资源名的罗列。写"liveness 探针失败会让 kubelet 杀掉容器并重启"是合格的；写"掌握 kubectl probe"不合格。

## incident：事故剧情

```yaml
incident:
  title: "..."
  timeline:              # 按时间倒序还是正序均可，本项目统一正序（最早在前）
    - "T+00m  ..."
  impact: "..."           # 业务影响
  sla_deadline_minutes: 30
  symptoms:              # 玩家通过实验环境命令实际观察到的现象
    - "..."
  red_herrings:
    - what: "..."        # 错误线索的内容
      why_wrong: "..."    # 为什么它是错的，必须给出事实依据
```

### timeline

用 `T+MMm` 的相对时刻，表示故障发生后经过多久发生了什么。第一条通常是 `T+00m`，即故障起点。每条写清楚"谁做了什么"，包含发布、告警、误判、升级这些真实事故里会出现的动作。条数建议 4-7 条。

### impact

写清业务代价，而不是技术代价。至少包含一个可量化的数字：订单损失笔数、错误率百分比、金额、超时时间。参考写法："订单提交成功率跌至 0，履约侧每分钟约 340 笔订单无法提交"。技术描述（Pod 数量、状态）不构成 impact。

### symptoms

这是玩家**实际能看到**的东西，每条都对应一次实验环境里的具体命令及其输出。写法要能被验证：显示哪些列、哪些字段、什么值。不要写"系统看起来不正常"这类无法核对的描述。

症状之间应当互相印证或互相区分。一条症状对应一个可从日志、describe 输出、事件列表中读出的具体事实。

### red_herrings

本项目的硬性要求：**每一关都必须有真实错误线索**，数量建议 2-5 条。

错误线索的判定标准是"在真实生产事故中，人会顺着它查下去"。它必须满足三条：

1. **看似成立**。玩家的第一反应就该是去查它，不能是明显荒唐的选项。
2. **有具体的技术依据**。为什么它是错的，要给出事实：exit code 数值不同、事件类型不同、阶段不同、字段值不同。
3. **有时间代价**。顺着它查会消耗玩家的时间预算，而不是查完就自己回来。

`why_wrong` 的常见论证角度：

- **状态不同**：Pod 是 CrashLoopBackOff 而不是 Pending，调度阶段早已通过。
- **数值不同**：exit code 是 1 而不是 137 或 143；reason 是 Error 而不是 OOMKilled。
- **事件缺失**：`kubectl get events` 里没有 ErrImagePull / FailedScheduling / Liveness probe failed 记录。
- **作用域不同**：节点水位与容器 limits.memory 是两个量；集群级对象与命名空间级对象互不影响。
- **阶段不同**：故障发生在启动期，日志中没有任何业务请求行。
- **无效性**：重启 Pod 不改变模板，重建后失败模式一致。

不要用"这不重要"或"这与本关无关"作为否定理由。

## briefing：教学内容

```yaml
briefing:
  theory: |             # markdown 块
  mental_model: "..."   # 一行类比或判读框架
  tools_intro:
    - "kubectl get pods -o wide"
  success_criteria:     # 什么算"解决"
    - "..."
```

### theory

这是玩家在动手前读到的正文，必须满足四条标准：

**讲因果，不讲命令。** 每个机制都要说明"为什么这样设计，不这样会发生什么"。例如 CrashLoopBackOff 的正确写法是："kubelet 为避免持续失败的容器打满节点资源，按指数退避拉长重启间隔，10 秒、20 秒、40 秒，上限 5 分钟；处在拉长间隔期间的 Pod 就显示为 CrashLoopBackOff"。错误的写法是"看到 CrashLoopBackOff 就说明容器有问题，用 kubectl logs 查看"。

**给真实输出并逐字段解读。** 描述玩家会看到的字段与取值，并解释每个取值的含义。exit code 表格、status 字段、事件类型，都是这类解读的对象。

**从现象倒推到机制。** 正文应该沿着玩家的实际推理路径组织：现象 → 分支 → 每支的判据 → 结论。读者读完能自己复现出结论，而不是记住一段结论。

**长度控制在 800-1500 字。** 超过这个范围玩家会跳过，低于则承载不了机制。Act 4 可以到 2000 字。

### mental_model

一句话，给玩家一个能反复套用的判读框架。要包含判断顺序，而不是一个比喻。参考："CrashLoopBackOff 是结论不是原因。倒着问三句：exit code 是多少 → 上一次退出为什么 → 启动时缺了什么。"

### tools_intro

本关新引入的命令，逐条写全。已在前置关卡出现过的核心命令可以重复列出，因为每关玩家是独立进入的。

### success_criteria

写"玩家必须达到的认知状态"，不是"玩家执行了什么命令"。区分：

- 合格："在 Pod 详情中定位到 exit code 为 1，并说明这代表应用自身启动失败，而非被系统杀死。"
- 不合格："运行 kubectl describe pod。"

一个关卡的 criteria 建议 4-6 条，其中至少一条是判断类（认知达成），至少一条是行为类（没有做某件错事），至少一条是结果类（系统状态恢复）。

## lab：实验环境

```yaml
lab:
  namespace: "ecommerce-prod"
  manifests:
    - path: "lab/manifests/L01/deployment.yaml"
      purpose: "..."
  injected_faults:
    - id: "wrong_env_var"
      description: "..."
      applied_where: "deployment spec.template.spec.containers[0].env"
      expected_symptom: "..."
  initial_state: "..."
```

**namespace** 统一使用 `ecommerce-prod`。要教命名空间隔离的关卡可以额外配置第二个命名空间。

**manifests** 引用的是 lab 目录下的文件，由 tools/lab 方向的协作者创建。这里只声明路径与用途，不写文件内容。`purpose` 要说明这个文件在关卡里起什么作用，写给不了解背景的协作者看。

**injected_faults** 是"什么让它坏"的声明。每条包含：

- `id`：短横线小写英文标识，全关唯一。
- `description`：故障的机制描述，要能解释"为什么这会导致 expected_symptom"。
- `applied_where`：精确到对象路径，例如 `deployment.spec.template.spec.containers[0].env`。
- `expected_symptom`：现象描述，与 `incident.symptoms` 对应但更短，指向故障注入后的直接表现。

一关可以注入多个故障，复杂关卡建议 1-2 个，超过 3 个会稀释教学焦点。

**initial_state** 描述玩家接手时的完整画面：哪些组件健康、哪些异常、哪些数值（RESTARTS 次数、AGE）、哪些指标正常、玩家尚未做过什么。这一段是 lab 实现的依据，必须与 manifests 和 injected_faults 严格自洽。

## checks：自动判定

```yaml
checks:
  - id: "pod_running"
    description: "..."
    command: "kubectl get pod -n ecommerce-prod -l app=checkout-service -o jsonpath='{.items[*].status.phase}'"
    expect: "contains:Running"
```

**command** 是在实验环境里执行的 shell 命令，输出交给判定器解析。优先用 `-o jsonpath` 取精确字段，避免解析表格文本。

**expect** 只允许以下六种格式：

| 格式 | 含义 | 示例 |
| --- | --- | --- |
| `contains:X` | 输出包含子串 X | `contains:Running` |
| `not_contains:X` | 输出不包含子串 X | `not_contains:CrashLoopBackOff` |
| `equals:X` | 输出去掉首尾空白后等于 X | `equals:v1.3.0` |
| `exists` | 输出非空 | `exists` |
| `not_exists` | 输出为空 | `not_exists` |
| `count_gte:N` | 输出中元素数量不少于 N | `count_gte:2` |
| `count_lte:N` | 输出中元素数量不超过 N | `count_lte:0` |

写 checks 时遵守四条：

1. **判定根因，不判定路径。** checks 检验的是集群的最终状态与配置结果，不是玩家用了哪条命令。玩家用 `kubectl edit` 还是 `kubectl set env` 还是 `kubectl apply` 修补都一样通过。
2. **包含一条否定式检查。** 至少一条 check 用来确认玩家没有做错事（例如 `image_unchanged` 确认没有用回滚掩盖问题）。
3. **包含一条认知留痕。** 用 `-o jsonpath` 读取玩家留下的配置痕迹（例如 `env_present` 确认 DATABASE_URL 已补回），让"修复"有可核对的落地位置。
4. **check 之间不互相矛盾。** 若一条 check 要求 `not_contains:X`，另一条又要求 `contains:X`，以 `not_contains` 为准并在 description 里写明。

## solution：修复

```yaml
solution:
  fix_command: "kubectl set env deployment/checkout-service -n ecommerce-prod DATABASE_URL='...'"
  explanation: "..."
```

**fix_command** 是一条能直接执行的命令，包含完整命名空间与完整参数。它是"标准解"的参考实现，实际判定由 checks 承担，因此 fix_command 与 checks 的判定结果必须一致。

**explanation** 写四段内容合成一段：根因是什么 → 为什么它产生这个现象（因果链）→ 修复动作如何切断因果链 → 为什么不用替代方案（例如为什么不回滚镜像）。还要说明修复的副作用或注意事项（例如 `kubectl set env` 只改模板、需等待 Pod 重建；`kubectl rollout restart` 才能让 env 变更在部分场景下生效）。

## hints：分层提示

```yaml
hints:
  - tier: 1
    text: "..."
  - tier: 2
    text: "..."
  - tier: 3
    text: "..."
```

固定三档，语义如下：

| tier | 作用 | 内容边界 | 扣分 |
| --- | --- | --- | --- |
| 1 | 轻推 | 指出该看哪个方向，不给出任何具体命令或字段值 | 0 |
| 2 | 给方向 | 指明要看的命令或字段，给出判读依据，但不说答案 | 5 |
| 3 | 近答案 | 说出缺失项名称或修复动作，接近最终答案 | 10 |

**硬性规则**：tier 3 之前不得说出根因的具体名字（configmap 名称、环境变量名、镜像 tag、selector 键名）。tier 3 也不必把完整命令与全部参数给全，给出命令骨架与关键参数即可。

tier 1 的写法示例："CrashLoopBackOff 描述的是 kubelet 的重启退避行为，不是错误本身。先看 Pod 的 restartCount 和 AGE，再去看它上一次退出留下的状态。"——这句话没有说出 exit code 1，也没有说出 DATABASE_URL，符合 tier 1。

tier 3 的写法示例："checkout-service 启动时需要 DATABASE_URL 和 PAYMENT_GATEWAY_URL 两项配置，当前 env 里只剩 PAYMENT_GATEWAY_URL。把 DATABASE_URL 用 kubectl set env 补回 deployment/checkout-service（命名空间 ecommerce-prod），Pod 会重建并正常启动。"

## score：计分

```yaml
score:
  max_points: 100
  breakdown:
    - "diagnosis_correct: 40"
    - "fix_applied: 30"
    - "no_red_herring: 15"
    - "time_bonus: 15"
```

四段固定配比，各关可微调但四项必须存在：

| 项 | 满分 | 判定依据 |
| --- | --- | --- |
| `diagnosis_correct` | 40 | 定位到真实根因。可由一道 check 加上玩家的诊断陈述综合判定 |
| `fix_applied` | 30 | 修复生效，系统恢复到健康状态 |
| `no_red_herring` | 15 | 未对错误线索做出修改性操作 |
| `time_bonus` | 15 | 按 SLA 剩余比例折算 |

`no_red_herring` 的实现方式：lab 记录玩家执行过的写操作，若玩家对节点资源、探针、镜像、Service selector 等非根因对象做过修改，本项扣分。判定口径在 labs 侧实现，此处只声明占比。

`time_bonus` 的折算建议：剩余 SLA 比例乘 15，向上取整。

## 编写新关卡的步骤

1. **先定机制，再定剧情。** 写下本关要建立的那一条因果认知，写不出因果链就换一个概念。
2. **查 CURRICULUM.md**，确认本关的编号、所属幕、难度区间与前序关卡的衔接点。
3. **设计事故场景。** 选一个电商系统的真实组件（checkout-service、payment-service、inventory-service、order-service、redis-cache、mysql、kafka、nginx-ingress、product-page-service），写出故障时间线、业务影响与 SLA。
4. **设计错误线索。** 至少 2 条，逐条写清为什么错，并确认玩家顺着它查会真的浪费时间。
5. **写 briefing.theory。** 从现象倒推到机制的完整推理链，包含判读表格或字段解读。
6. **写 lab 段。** 与 lab 协作者对齐 manifests 路径、注入故障的位置、initial_state 的画面描述，三者必须自洽。
7. **写 checks。** 每条检查对应一个成功标准，穷举六种 expect 格式中的一种。
8. **写 solution。** fix_command 与 explanation，explanation 必须包含"为什么不选替代方案"。
9. **写 hints。** 三档分层，遵守 tier 3 不提前泄底、tier 1 不给命令的边界。
10. **写 solution.md。** 参考 L01-solution.md 的结构：总览表、分步命令与"应该观察到"、推理、错误线索排除、验证、checks 对应表、常见错误处置与纠正、时间线推演。
11. **自检。** 用下节的检查清单逐条过一遍。

## 自检清单

提交前逐条确认：

- [ ] `id` 与文件名一致，`act` 在 1-4，`difficulty` 与幕次匹配。
- [ ] `concept` 是机制陈述，不是命令或资源名。
- [ ] `incident.impact` 含可量化数字。
- [ ] `incident.symptoms` 每条都能用一条实验环境命令验证。
- [ ] `incident.red_herrings` 至少 2 条，每条 `why_wrong` 有事实依据。
- [ ] `briefing.theory` 讲因果，篇幅 800-1500 字，含判读依据。
- [ ] `briefing.success_criteria` 至少一条判断类、一条行为类、一条结果类。
- [ ] `lab.injected_faults` 的 `applied_where` 与 `expected_symptom` 与 symptoms 自洽。
- [ ] `lab.initial_state` 与 manifests、injected_faults 自洽。
- [ ] 所有 `expect` 只用六种合法格式之一。
- [ ] `checks` 至少含一条否定式检查与一条认知留痕检查。
- [ ] `solution.fix_command` 可直接执行，且结果与 checks 判定一致。
- [ ] `solution.explanation` 包含"为什么不选替代方案"。
- [ ] `hints` 三档齐全，tier 3 之前未泄底。
- [ ] `score.breakdown` 四项齐全，合计 100。
- [ ] 全文无 emoji。
- [ ] 中文正文无"简单""只要""很容易""显然"这类词，kubectl 命令与 YAML 键名保持英文。
- [ ] YAML 可被 `python3 -c "import yaml; yaml.safe_load(open('路径'))"` 解析。

## 文风要求

正文使用简体中文，命令与 YAML 键名保留英文。句子写成完整陈述句并推进因果，例如"kubelet 反复重启容器失败后按指数退避拉长等待间隔，因此 Pod 状态显示为 CrashLoopBackOff"。避免营销腔、避免感叹句、避免无因果的要点堆砌。技术术语直接使用不做通俗替换。

## 校验命令

```bash
python3 -c "import yaml,sys; d=yaml.safe_load(open('levels/L01-example.yaml')); print('YAML OK', list(d.keys()))"
```

新增关卡后对每个新文件执行同样校验，并确认 checks 的每条 command 都能在实验环境里跑通。
