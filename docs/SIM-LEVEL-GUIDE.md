# 写一个非 k8s 关卡：规范

k8s 关卡的规范在 `levels/README.md`。这一份是**非 k8s 技术栈**（Linux / 网络 /
MySQL / Redis / Kafka / JVM）的关卡规范。两者的判定内核完全一样，差别只在
"现场"从哪来。

## 一、为什么要有非 k8s 关卡

真实值班接到的告警不全是 k8s 的。一个资深 SRE 要能处理的主机、数据库、
中间件、运行时、接入层问题。这个项目要练的就是这些。

**但判定内核不变**：`checks` 是 `command` + `expect`，
命令由 `tools/sim/` 里的模拟器执行。所以新关卡不需要改引擎，
只需要写好关卡 YAML + 在对应的模拟器里加一个故障类型。

## 二、关卡 anatomy

```yaml
id: L22                    # 与文件名一致
title: "..."
act: 5                     # 1-10
difficulty: 3              # 1-5
stack: linux               # linux | net | mysql | redis | kafka | jvm
concept: "..."             # 一句因果陈述，不是命令或资源名的罗列
concepts: ["...", "..."]
tags: ["...", "act5"]

incident:
  title: "..."
  timeline: ["T+00m ...", ...]     # 4-7 条，最早在前
  impact: "..."                    # 必须有可量化数字
  sla_deadline_minutes: 30
  symptoms: ["..."]                # 每条都能用一条命令验证
  red_herrings:                    # 2-5 条，每条 why_wrong 要有事实依据
    - what: "..."
      why_wrong: "..."

red_herring_commands:              # 非 k8s 关卡必须显式写红鲱鱼对应的命令
  - "ulimit -n 1000000"

briefing:
  theory: |                        # 800-1500 字，讲因果不讲命令
  mental_model: "..."              # 一句话判读框架
  tools_intro: ["...", ...]
  success_criteria: [...]          # 4-6 条

lab:
  namespace: ecommerce-prod        # k8s 关卡遗留字段，非 k8s 不影响判定
  manifests: []
  injected_faults:
    - id: "..."                    # 短横线小写
      type: linux_disk_full       # 必须是该技术栈注册过的故障类型
      description: "..."
      applied_where: "..."
      expected_symptom: "..."
  initial_state: "..."             # 玩家接手时的完整画面

environment:                       # 非 k8s 关卡的模拟环境
  hosts:
    - name: app-node-03
      role: application
      os: "CentOS 7.9"
      services: [order-service]
      baseline: {...}              # 健康态的水位
      processes: [...]             # 主机上的进程
      logs: [...]                  # 主机上的日志
  services:
    - name: mysql-order-01
      kind: mysql                  # mysql | redis | kafka | service
      host: db-node-01
      port: 3306
      role: "..."
      healthy: false
      baseline: {metrics: {...}}
  links:
    - [order-service, mysql-order-01]

fault:
  type: linux_disk_full           # 与 injected_faults[].type 一致
  target_host: app-node-03        # 或 target_service
  params: {...}                   # 注入与判定都要用到的参数

checks: [...]
solution: {fix_command: "...", explanation: "..."}
hints: [{tier: 1, text: "..."}, {tier: 2, ...}, {tier: 3, ...}]
score: {max_points: 100, breakdown: [...]}
scoring:
  diagnosis_correct: {label: "...", weight: 40, description: "...", from: diagnosis}
  fix_applied:       {label: "...", weight: 30, description: "...", from: fix}
  no_red_herring:    {label: "...", weight: 15, description: "...", from: no_red_herring}
  time_bonus:        {label: "...", weight: 15, description: "...", from: time_bonus}
```

**故障类型的命名**：`{栈前缀}_{现象}`，全小写下划线。
`linux_`、`mysql_`、`redis_`、`kafka_`、`jvm_`、`net_`。

## 三、判定语义（最容易写错的地方）

| category | 判什么 | 关键点 |
|---|---|---|
| `diagnosis` | **故障还没修好时**观察到的现象 | 引擎会**回看命令历史**。玩家在修复前执行过同一条命令并看到正确现象，就算通过。所以 diagnosis 检查的命令必须是"故障存在时会显示异常"的命令 |
| `fix` | **修好之后**的状态 | 判的是成因是否消除，不是"现在快不快" |
| `no_red_herring` | 没有用错误手段掩盖问题 | 用一条**独立的命令**验证，例如"上限没被调大" |

**diagnosis 与 fix 的方向不能写反**：
diagnosis 断言的是"出问题时是什么样"（exit code 是 137、fd 数贴近上限、LAG 很大），
fix 断言的是"修好之后是什么样"（fd 数回落、LAG 归零、连接被终止）。

**diagnosis 检查命令必须在故障存在时给出异常输出**。
如果这条命令在修复后仍然输出同样的内容，那它就分不出诊断与修复——
用 `history_lookup` 的机制想清楚这一点。

## 四、故障类型怎么写

每个故障类型要在对应技术栈的模拟器文件里写**两个函数**：

```python
@faults.register_injector("linux_disk_full")
def _inject_disk_full(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把故障声明落到世界上。

    现象要能互相印证：df 显示满了、dmesg 有 ext4 错误、
    写文件的命令报 No space left on device。
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    host["disk_used_gb"] = int(host.get("disk_total_gb") or 0)


@faults.register("linux_disk_full")
def _resolved_disk_full(world: Dict[str, Any]) -> Tuple[bool, str]:
    """磁盘满修好了吗？

    判据：磁盘用量回落到 95% 以下——判的是成因（谁占满了、能不能释放），
    不是"现在不报错了"。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    used = int(host.get("disk_used_gb") or 0)
    total = max(int(host.get("disk_total_gb") or 1), 1)
    if used < total * 0.95:
        return True, "磁盘用量已回落到 %dG" % used
    return False, "磁盘仍然用了 %dG / %dG" % (used, total)
```

- **注入器**把"作者的意图"落到"玩家能观察到的现象"上。
- **判定器**检查"成因是否消除"，返回值里的说明要写清"还差什么"。

**修复动作必须真的改变世界状态**。
模拟器里要有一条能改变现场的命令（`rm`、`truncate`、`systemctl restart`、
`KILL`、`redis-cli DEL`……），关卡的 `fix_command` 用它。
如果修复动作不改变状态，判定器就永远返回 False，这一关就永远通不了。

**不要**用"玩家敲了什么命令"来判定。要用**状态**。

## 五、模拟器的输出形态

判别力全在字段上。输出要像真的：

- **表格要对齐**（真实 `kubectl get`、`mysql`、`redis-cli`、`jstack` 都是表格）。
- **数值要能互相印证**：`free` 的 used 加起来要等于 total；
  `df` 的 Use% 要等于 used/total；Processlist 的 Time 与 InnoDB Status 的
  TRANSACTION 时间要一致。
- **一个现象至少两条证据**。只有一条证据的话，玩家猜中那条命令就过关了，
  学不到东西。

## 六、验收

写完一关，**必须**跑通这两条：

```bash
# 1. 引擎回归（这一关要拿满分）
bash tools/regress.sh 2>&1 | grep -E "L22|失败"

# 2. 关卡校验
python3 tools/validate_levels.py 2>&1 | grep -E "L22|错误"
```

并且把这一关加进 `tools/regress.sh`：

```bash
run_level L22 \
  '第一条诊断命令' \
  '第二条诊断命令' \
  '修复命令'
```

回归脚本里的命令序列 = 玩家会敲的顺序：先诊断（覆盖每一条 diagnosis 检查
用到的命令），最后是修复命令。

**跑不通就修到跑通为止**。不要为了让回归过而放宽断言——
断言要能真正区分"修好了"和"没修好"。

## 七、自检清单

- [ ] YAML 能被 `yaml.safe_load` 解析（**双引号字符串里不能再套双引号**，用「」）
- [ ] `id` 与文件名一致，`act` 在 1-10
- [ ] `concept` 是因果陈述，不是命令罗列
- [ ] `incident.impact` 含可量化数字
- [ ] `incident.red_herrings` 至少 2 条，每条 `why_wrong` 有事实依据
- [ ] `red_herring_commands` 显式列出，且每条都是**真的会改变现场**的命令
- [ ] `briefing.theory` 800-1500 字，讲因果
- [ ] `briefing.success_criteria` 至少一条判断类、一条行为类、一条结果类
- [ ] `fault.type` 与 `injected_faults[].type` 一致，且已在模拟器里注册
- [ ] 每条 diagnosis 检查在**故障存在时**输出异常现象
- [ ] 每条 fix 检查在**修复之后**才成立
- [ ] `no_red_herring` 用的是一条独立命令
- [ ] `solution.explanation` 含"为什么不选替代方案"
- [ ] `hints` 三档齐全，tier 3 才说出根因的具体名字
- [ ] 全文无 emoji
- [ ] 中文正文无"简单""只要""很容易""显然"
- [ ] `tools/regress.sh` 里已加上这一关，且回归是满分
