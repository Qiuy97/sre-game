# Kubernetes 课程路线图与知识体系

本游戏面向电商公司的 SRE。每一关都是一次真实的生产事故：故障已经发生，处置窗口有限，玩家必须在值班交接前定位根因并止血。

本文件同时承担两个用途：

- **课程地图**：13 关在四幕中的顺序、每关的概念与事故设定。
- **知识体系**：13 关覆盖的 Kubernetes 知识点按主题归类，每个点写清"是什么、为什么存在、常见故障表现、排查命令与判据"，并给出面试问法与答题要点，供系统学习与面试复习使用。

面向面试的专项复习材料见 `docs/INTERVIEW-GUIDE.md`；现场可直接使用的排障清单见 `docs/CHECKLIST.md`。

---

## 第一部分：设计原则

**教学机制，不教命令。** 每关的 briefing 讲的是因果链：某个组件的行为如何导致另一个组件的行为。例如 CrashLoopBackOff 不是"容器挂了"这个现象，而是"kubelet 反复重启容器失败后按指数退避拉长等待间隔"这套机制的结果。玩家记住的是这条链，而不是命令清单。

**诊断先于修复。** 每关的顺序固定：briefing 建立机制认知 → 玩家观察集群 → 玩家定位根因 → 玩家执行修复 → checks 判定成功。checks 只在诊断之后才有意义，因为没有正确诊断的修复在真实集群里同样会失败。

**每个事故都有真实的错误线索。** 红鲱鱼是生产事故的组成部分：错误的监控面板、被误判的节点问题、上一次变更的残留。每一份红鲱鱼都写明为什么它是错的，用事实否定，不是"这不重要"。

**业务代价贯穿全程。** 每关有明确的订单损失、错误率、SLA 倒计时。纯技术难度会让人把故障当成配置题；把 SLA 与营收写进题干，玩家才会产生取舍判断。

---

## 第二部分：课程地图

| 幕 | 主题 | 关卡 | 能力目标 |
| --- | --- | --- | --- |
| 第一幕 | 基础观察 | L01-L03 | 能读懂集群状态，分清 Pod、容器与 Deployment 的关系 |
| 第二幕 | 网络与配置 | L04-L06 | 能解释流量为何到达、配置从哪来、探针如何杀进程 |
| 第三幕 | 调度与资源 | L07-L09 | 能解释 Pod 为何跑不动、为何排不上、卷为何绑不上 |
| 第四幕 | 可靠性与恢复 | L10-L13 | 能控制变更风险，能在依赖失效时保持业务 |

难度曲线为 1-5 分，第一幕 1-2 分，第二幕 2-3 分，第三幕 3-4 分，第四幕 4-5 分。分数反映同时需要调用的机制数量与需要排除的干扰项数量。

### 第一幕：基础观察（Act 1）

**L01 读懂 CrashLoopBackOff**
- 概念：Pod 与 Container 与 Deployment 的三层关系，以及如何观察一个正在重启的容器
- 事故：checkout-service 全部副本 CrashLoopBackOff，订单提交接口持续 503
- aha 时刻：CrashLoopBackOff 不是"容器挂了"，而是"kubelet 反复重启容器失败，于是把重启间隔按指数退避拉长"。`describe` 里那条 `lastState.terminated.exitCode` 才是真正原因，而当前日志里的报错可能只是上一次运行的残留。这条 exit code 指向启动期配置缺失，而 Deployment 才是玩家能改的对象。

**L02 命名空间配额**
- 概念：Namespace、ResourceQuota、命名空间级资源上限与节点容量的区别
- 事故：inventory-service 的三个副本一直 Pending，节点 CPU 使用率只有 38%，扩容工单提交后毫无效果
- aha 时刻：事件消息写的是 exceeded quota 而不是 Insufficient cpu，说明失败发生在准入阶段而非调度阶段；配额约束的是命名空间内所有 Pod 的 requests 之和，而节点上还有大半 CPU 空着。玩家提交扩容工单后三个 Pod 依然 Pending，这个"无效操作"本身就是判据。

**L03 标签与选择器**
- 概念：Label、Selector 的集合精确匹配语义，以及 Service 与 Deployment 解耦带来的静默失效
- 事故：product-page-service 的两个副本全部 READY 1/1，但商品详情页 100% 返回 503，Service 端点为空
- aha 时刻：Pod 全绿加 Service 有 ClusterIP 加端点为空，这三个条件同时成立只对应一种解释——selector 选不中任何 Pod。故障出在 app 标签带了 -canary 后缀、version 写成 v1.3 而 Pod 是 v1.3.0 这两处不匹配上；因为 Service 与 Deployment 之间没有引用关系也没有控制器校验，不匹配时不报错、不告警、Pod 状态完全正常，是最安静也最难查的一类故障。

### 第二幕：网络与配置（Act 2）

**L04 集群内 DNS**
- 概念：CoreDNS、Service 的 DNS 名称、search 域与 ndots 决定的解析顺序
- 事故：payment-service 的两个副本反复 CrashLoopBackOff，支付回调全部超时
- aha 时刻：日志里的 no such host 与退出码 2 指向"按错误的配置去解析"，而不是应用内部抛异常。玩家要先确认被解析的名字在集群里存不存在，再确认 Pod 侧的 resolv.conf 有没有被改过，最后才轮到怀疑 CoreDNS 本身——no such host 有三种可能，而这三种的排查顺序完全不同。

**L05 ConfigMap 与卷挂载**
- 概念：ConfigMap、Secret、env 与 volume 两种注入方式、卷挂载失败时的判读
- 事故：order-service 的两个副本卡在 ContainerCreating，订单列表与详情接口全部超时
- aha 时刻：ContainerCreating 加 FailedMount，判据是事件消息里的三段——卷名、对象类型、对象名。容器一次都没创建过（重启次数为 0），所以不是启动后崩溃。挂载失败与 CrashLoopBackOff 是完全不同阶段的故障，前者先看事件、后者先看退出码。

**L06 探针**
- 概念：liveness、readiness、startup probe，探针失败时 kubelet 对容器做什么
- 事故：payment-service 被自己的探针反复杀掉重启，支付回调大面积超时，已扣款未落库的订单累积 5200 笔
- aha 时刻：重启次数在涨是 liveness 的事，重启次数为 0 但不接流量是 readiness 的事，这一列就能把两类故障分开。liveness 失败的后果是杀掉正在处理请求的进程，会产生数据不一致；readiness 失败只摘流量不杀进程，不会——这个差别决定了探针配置的风险等级。

### 第三幕：调度与资源（Act 3）

**L07 requests、limits 与 OOMKilled**
- 概念：QoS、requests 与 limits、内存限制与 OOMKilled
- 事故：checkout-service 在促销流量下重启，status 显示 OOMKilled
- aha 时刻：OOMKilled 的 exit code 是 137，含义是 SIGKILL，且 reason 明确写着 OOMKilled。但 OOM 发生在容器内存限制上，不在节点上；容器内进程被内核在触及 cgroup 限制时杀掉，这个数字和宿主机 OOM 日志无关。requests 只决定调度，limits 决定被杀，两者职责完全不同。

**L08 污点与容忍**
- 概念：taint 与 toleration、节点亲和与反亲和、Pod 拓扑分布
- 事故：大促前运维给一批节点打上污点做隔离，checkout-service 的副本再也排不上去
- aha 时刻：事件消息写的是 node(s) had untolerated taint，指向节点侧的隔离策略而不是资源不足。污点是节点对 Pod 的单向声明，Pod 必须显式声明 toleration 才能落上去。加节点、提 requests 都解决不了，因为约束的是"能不能落在这台机器上"而不是"资源够不够"。这一关还要讲清副本分布的隐式性：副本数从 2 变 4 并不保证分散，默认调度只看资源，故障域是隐式的。

**L09 存储与 PVC 绑定**
- 概念：PVC、StorageClass、PersistentVolume 与 Pod 的卷绑定关系
- 事故：order-service 引用了一个从未创建的 PVC，副本一直卡在 Pending
- aha 时刻：PVC 的绑定是异步的，Pod 在卷绑定完成前不会启动，因此症状是 Pending 而不是 ContainerCreating。判断依据是 describe pvc 的状态与 Events——PVC 卡在 Pending 说明是存储类没有可用后端，而 Pod 引用了不存在的 PVC 则是另一回事，两者要分清。PVC 被删除后的数据命运也在这里交代：ReclaimPolicy 决定 PV 是保留还是连后端存储一起删。

### 第四幕：可靠性与恢复（Act 4）

**L10 镜像与发布回滚**
- 概念：镜像拉取流程、ImagePullBackOff、私有仓库认证、发布与回滚的边界
- 事故：灰度版本的镜像 tag 推错了仓库，checkout-service 全部拉不到镜像
- aha 时刻：镜像拉不到时唯一的出路是换成能拉到的镜像，回滚本身就是解法而不是弯路。玩家容易下意识认为"回滚是掩盖问题"，但在 image_pull_backoff 这个故障类型里，改镜像就是正解。回滚改变的是代码与镜像，不改变配置与数据——这个边界决定了什么场景该回滚、什么场景回滚没用。

**L11 滚动更新卡住**
- 概念：滚动更新的推进机制、maxSurge 与 maxUnavailable、发布时配置与代码必须一起到位
- 事故：order-service v3.1.0 灰度发布，两个新副本全部 CrashLoopBackOff，可用副本归零
- aha 时刻：describe deployment 里"2 updated | 0 ready"这组数字说明新版本已全部替换上去却没有一个就绪，旧版本也已被替换掉——这是滚动更新最糟糕的一种卡法，比"新版本没上线"严重得多。滚动更新的推进条件是新 Pod 通过就绪探针而不是被创建，所以配置缺一项就会卡在同一处。判断"发布没做完"还是"发布做完了但坏了"的依据是异常出现的位置：堆栈落在读配置阶段是配置缺失，落在业务方法里才是代码问题。而回滚在这里是止血不是根治，它只恢复模板里的镜像与配置引用，不恢复配置对象本身与已写入的数据。

**L12 端口与寻址**
- 概念：Service 的 port 与 targetPort、容器实际监听的端口、探针直连容器端口
- 事故：order-processor 三个副本全部 Running 且 READY 1/1，但所有请求都返回 connection refused
- aha 时刻：端点里的端口是 8080，容器实际监听的是 9090，流量被转到了一个没有进程监听的端口上，连接直接被拒绝。探针为什么还是通过的？因为健康检查直连容器端口（9090），根本不经过 Service 的端口映射——探针健康恰恰掩盖了这个问题。这是"Pod 全绿但流量进不来"的一类故障，判据是 describe service 的 targetPort 与 describe deployment 的 containerPort 这两个数字对不上。

**L13 领导者选举与脑裂**
- 概念：leader election 与 Lease 的租约机制、三个时间参数的关系、脑裂窗口与幂等设计
- 事故：order-processor 三个副本全部 Running 且 READY 1/1、事件流干净、端点正常，但同一批 184 笔订单被扣款三次
- aha 时刻：**集群层全绿而业务层出错**，这是前面所有关卡都没出现过的情况。事件流里一条记录都没有、Endpoints 正常、重启次数为 0，唯一异常在 Lease 对象上——renewTime 停滞在过去、租约显示 expired，而两个实例都打印了 acquired leadership。判据是业务异常的形态：多实例各处理一次是协调问题，单实例重复处理才是消息重复问题。租约机制必然留有脑裂窗口（续期失败到旧 leader 放弃之间两者都认为自己有效），所以 leader election 提供的是效率而不是正确性保证，扣款的幂等设计才是正确性的最后一道防线——只押 leader election 一次的代价就是这一关的 552 笔多扣。

---

## 第三部分：知识点索引

下表把 13 关覆盖的知识点按主题归类。**关卡**列指该知识点在哪一关被教学与考核，**优先级**列标注复习投入的性价比（P3 表示面试高频且必须能完整作答，P2 表示常见追问，P1 表示了解即可）。

| 主题 | 知识点 | 关卡 | 优先级 |
| --- | --- | --- | --- |
| 核心思维 | 声明式与命令式的思维切换 | L01 | P3 |
| 核心思维 | 五大对象之间的关系 | L01 | P3 |
| 对象模型 | Pod 与容器的边界 | L01 | P3 |
| 对象模型 | Deployment 与 ReplicaSet 的分工 | L01 | P3 |
| 对象模型 | Namespace 作为隔离边界 | L02 | P2 |
| 对象模型 | Label 与 Selector 的匹配语义 | L03 | P3 |
| 对象模型 | Service 作为稳定地址与负载均衡 | L05 | P3 |
| 生命周期与状态 | Pod phase 与容器状态的维度差异 | L01 | P3 |
| 生命周期与状态 | CrashLoopBackOff 的退避机制 | L01 | P3 |
| 生命周期与状态 | exit code 编码表（0/1/137/143） | L01 | P3 |
| 生命周期与状态 | ImagePullBackOff 与镜像拉取流程 | L10 | P3 |
| 生命周期与状态 | Pending 与调度失败事件 | L02 | P3 |
| 生命周期与状态 | 就绪与存活探针的差别 | L06 | P3 |
| 网络与 DNS | ClusterIP、kube-proxy 与端点规则 | L05 | P3 |
| 网络与 DNS | kube-proxy 与 iptables/ipvs 转发原理 | L05 | P2 |
| 网络与 DNS | Pod 网络模型的四个要求 | L05 | P2 |
| 网络与 DNS | NetworkPolicy 的默认拒绝语义 | L13 | P2 |
| 网络与 DNS | Endpoints 与 EndpointSlice | L05 | P2 |
| 网络与 DNS | 集群 DNS 解析顺序与 search 域 | L04 | P3 |
| 网络与 DNS | Service 与 Deployment 解耦的后果 | L05 | P3 |
| 配置 | ConfigMap 与 Secret 的用途边界 | L06 | P2 |
| 配置 | env 注入与 volume 挂载的同步差异 | L06 | P3 |
| 配置 | subPath 挂载为什么不更新 | L06 | P2 |
| 配置 | Secret 的挂载与轮换时机 | L06 | P2 |
| 调度 | 调度流程与 FailedScheduling 事件 | L02 | P3 |
| 调度 | taint 与 toleration | L08 | P2 |
| 调度 | affinity 与反亲和 | L08 | P3 |
| 调度 | Topology Spread Constraints | L08 | P2 |
| 调度 | 副本分布与故障域 | L08 | P3 |
| 资源与 QoS | requests 与 limits 的职责划分 | L07 | P3 |
| 资源与 QoS | QoS 三档与抢占行为 | L07 | P3 |
| 资源与 QoS | CPU 单位的换算与 throttling | L07 | P2 |
| 资源与 QoS | Capacity 与 Allocatable 的差别 | L07 | P2 |
| 资源与 QoS | OOMKilled 与 cgroup | L07 | P3 |
| 资源与 QoS | ResourceQuota 与 LimitRange | L02 | P2 |
| 弹性 | HPA 原理与 metrics-server | L12 | P3 |
| 弹性 | PDB 与自愿、非自愿中断 | L12 | P3 |
| 弹性 | cluster-autoscaler 与缩容卡住 | L12 | P2 |
| 可用性 | 滚动更新策略与流量切换 | L11 | P3 |
| 可用性 | 蓝绿、金丝雀与 GitOps | L11 | P2 |
| 可用性 | 回滚的边界 | L11 | P3 |
| 存储 | PVC 与 StorageClass | L09 | P2 |
| 存储 | ReclaimPolicy 与 PVC 删除后的数据命运 | L09 | P2 |
| 存储 | StatefulSet 的稳定标识与卷绑定 | L13 | P3 |
| 可观测性 | describe 的字段读法 | L01 | P3 |
| 可观测性 | 事件流的判读与保留时长 | L01、L02 | P3 |
| 可观测性 | 日志的当前实例与 previous | L01 | P3 |
| 可观测性 | Prometheus 抓取 K8s 的标准方式 | L12 | P2 |
| 安全 | ServiceAccount 与 RBAC | L13 | P2 |
| 安全 | Pod Security Admission | L13 | P2 |
| 发布与回滚 | 变更窗口与灰度比例 | L11 | P2 |
| 发布与回滚 | 私有仓库认证与 imagePullSecret | L10 | P2 |
| 发布与回滚 | 回滚能修什么、不能修什么 | L10 | P3 |
| 发布与回滚 | 滚动更新的推进条件与 maxSurge/maxUnavailable | L11 | P3 |
| 发布与回滚 | 发布时配置与代码必须一起到位 | L11 | P3 |
| 发布与回滚 | 变更的可观测性前置条件 | L11 | P2 |
| 分布式协调 | leader election 与 Lease | L13 | P3 |
| 分布式协调 | 脑裂窗口与幂等设计 | L13 | P3 |
| 分布式协调 | 依赖降级与超时预算 | L13 | P2 |
| 分布式协调 | 租约的三个时间参数与脑裂窗口 | L13 | P3 |
| 分布式协调 | 幂等设计与正确性兜底 | L13 | P3 |
| 网络与 DNS | Service 端口与容器监听端口的错配 | L12 | P3 |
| 其他工作负载 | DaemonSet、Job 与 CronJob | L08 | P2 |
| 其他工作负载 | fieldRef 注入 Pod 自身信息 | L13 | P2 |
| 排障方法论 | 从现象到分层定位 | 全部 | P3 |
| 排障方法论 | 按 Pod 状态分支的标准流程 | 全部 | P3 |
| 排障方法论 | 退出码的完整对照 | 全部 | P3 |
| 排障方法论 | 节点的四个 Condition | L08 | P2 |
| 排障方法论 | 常见故障模式速查 | 全部 | P3 |

---

## 第四部分：知识点详解

每个知识点按四段展开：是什么、为什么这样设计（不这样会怎样）、常见故障表现、排查命令与判据。最后一段附面试问法与答题要点。

### 4.0 核心思维模型

这一节是后续所有具体机制的底座。排障之所以能收敛，靠的不是命令熟练度，而是"知道问题在哪一层"。

#### 声明式与命令式的思维切换

**是什么**：命令式思维是"我要它跑起来"——`docker run -d --name web nginx`，然后 `docker stop web` 去改变状态。声明式思维是"我只声明它应该是什么样"——`kubectl apply -f web.yaml` 写明"三个副本、跑 nginx、监听 80"，至于怎么达成由控制器决定。

**为什么这样设计**：声明式带来两个后果。**幂等**：反复 apply 同一个文件结果一致，不会出现"再 apply 一次就多起一个"。**自愈**：控制器是一个永不停止的 reconcile loop，每隔一段时间比对期望状态与实际状态，不一致就修正：

```go
for {
    desired := getDesiredState()      // 读 etcd 里用户声明的 spec
    actual := getActualState()        // 读节点上真实发生的状态
    if desired != actual {
        action := calculateSteps(desired, actual)   // 算出差异
        takeAction(action)            // 执行，且执行可能失败
    }
    sleep(someInterval)
}
```

注意 `takeAction` 之后没有检查是否成功——因为下一轮循环会再检查。这叫**最终一致性**。Kubernetes 里所有的"等一下就好了"都是这个机制，而不是某个人在盯着。

**常见故障表现**：改了 Deployment 却没有生效，原因是改的不是模板；反复 apply 出现副本数翻倍，是因为用了会累积的声明方式；把"期望"和"实际"的差异当成故障，而实际是控制器正在收敛。

**排查命令与判据**：

```bash
kubectl get deployment <dep> -n <ns> -o yaml
kubectl describe deployment <dep> -n <ns>
```

判据：`describe` 的 `Replicas` 行给出 `desired | updated | total | ready | available` 五个数字的差值，差值本身就是控制器要收敛的量。差值持续存在且事件里没有进展，说明 reconcile 卡住了。

**面试问法**：声明式和命令式的区别是什么？Kubernetes 为什么选声明式？

**答题要点**：命令式是直接改变系统状态，声明式只声明期望状态、由控制器持续比对并修正。选声明式换来幂等与自愈，代价是状态收敛需要时间、问题表现为"期望与实际的差"而不是明确的报错。控制器的 reconcile loop 每轮算出差异并执行，执行失败不立即报错而是下一轮重试，因此最终一致而非强一致。

#### 五大对象之间的关系

**是什么**：一张图串起整个对象模型。

```
Deployment  (期望：3 个副本 + 滚动更新策略)
    │  1:1 管理
    ▼
ReplicaSet (期望：3 个副本，能被 Deployment 直接改 Pod 模板)
    │  1:N 管理
    ▼
Pod         (期望：跑 1 个容器；不可变，坏了就重建)
    │  通过 label selector 选中
    ▼
Service    (期望：提供一个稳定 VIP + DNS 名，后端选中也带这个 label)
    │
    ▼
Ingress / Gateway  (七层入口，按域名/路径路由到 Service)

（横向）
PVC  ──被 Pod 挂载──→  (存储)
ConfigMap / Secret ──被 Pod 挂载/注入──→  (配置与密钥)
```

**为什么这样设计**：每条边都对应一个具体问题的解法。Service 存在是因为 Pod IP 会随重建而变，客户端不能记住 Pod IP。Deployment 存在是因为用户不想手工管理 ReplicaSet 与具体版本，它提供声明式副本数加滚动更新加回滚。Pod 设计成不可变，是因为不可变才能安全地做"用新模板建新的、杀掉旧的"这种替换操作——如果 Pod 可以被就地修改，控制器就无法判断哪些 Pod 需要替换。

**常见故障表现**：Service 选不到 Pod 是因为标签那一层没对上；滚动更新时新旧版本混存是因为 Deployment 与 ReplicaSet 的模板交接；PVC 里的数据在 Pod 重建后消失，是因为卷与 Pod 生命周期绑定得不正确。

**排查命令与判据**：

```bash
kubectl get deploy,rs,pod,svc -n <ns>
```

判据：按 Deployment 到 ReplicaSet 到 Pod 逐层看副本数，能立刻定位断层发生在哪一层。

**面试问法**：Deployment、ReplicaSet、Pod、Service 之间是什么关系？

**答题要点**：Deployment 管副本数与版本切换，ReplicaSet 保证副本数并管理 Pod 生命周期，Pod 是承载容器的调度单位，Service 为一组 Pod 提供稳定地址与负载均衡。这四层之间的连接是 Deployment 到 ReplicaSet 的直接管理、ReplicaSet 到 Pod 的直接管理、Pod 到 Service 的标签选择器匹配——最后一条是弱连接，没有控制器校验，不匹配时不会报错只是静默失效。

### 4.1 对象模型

#### Pod 与容器的边界

**是什么**：Pod 是 Kubernetes 里最小的调度单位，设计成一个或多个容器的包装。Pod 内的容器共享同一个网络命名空间与同一批存储卷，因此容器之间可以用 localhost 通信。Pod 是网络与存储的边界，也是 Service 选择器、监控抓取目标、故障域划分的基本单位。

**为什么这样设计**：如果容器各自独立，Sidecar 模式（服务网格的代理、日志采集器）就需要在应用外再维护一堆独立工作负载，网络互通要靠 Service 来绕，存储共享要靠远程存储。放进同一个 Pod 之后，Sidecar 与业务容器之间变成进程间通信，延迟从毫秒级网络往返降到微秒级本地调用。代价是 Pod 内任意一个容器挂了整个 Pod 都要重建，所以共享 Pod 的容器必须容忍彼此重启。

**常见故障表现**：容器反复重启导致 Pod 一直不 Ready；一个 Sidecar 卡死导致业务容器跟着重建；Pod 内端口冲突导致启动失败。

**排查命令与判据**：

```bash
kubectl get pods -n ecommerce-prod -o wide
kubectl describe pod <pod> -n ecommerce-prod
kubectl get pod <pod> -n ecommerce-prod -o jsonpath='{.spec.containers[*].name}'
```

判据：`describe` 的 Containers 段列出 Pod 内每个容器及其独立状态；READY 列的 `0/1` 表示 Pod 内所有容器都未就绪。

**面试问法**：Pod 和容器是什么关系？为什么一个 Pod 里放多个容器？

**答题要点**：Pod 是调度与网络存储的最小单位，一个 Pod 可含多个容器且共享网络命名空间与卷；多容器用于 Sidecar 模式，收益是本地通信与共享存储，代价是容器之间不隔离、任一容器失败都会触发 Pod 重建，因此共享 Pod 的容器必须能容忍彼此重启。

#### Deployment 与 ReplicaSet 的分工

**是什么**：Deployment 不运行任何代码。它声明期望的副本数，通过 ReplicaSet 保证该副本数被满足，并通过滚动更新把旧版本 Pod 逐步替换成新版本。ReplicaSet 再往下负责 Pod 的创建与删除。责任边界是：容器负责跑起来并且别挂，ReplicaSet 负责有几个，Deployment 负责是哪个版本。

**为什么这样设计**：把"副本数"与"版本"两个维度拆开，Deployment 的滚动更新才能以 Pod 为最小粒度做增量替换，而 ReplicaSet 的逻辑保持简单稳定。如果两者合一，版本回滚就要同时改写副本管理逻辑。

**常见故障表现**：改了 Deployment 但 Pod 没变化（因为改的是错误的对象或缺少触发）；Pod 一直不足副本数且没有事件；新旧版本同时存在且流量比例与预期不符。

**排查命令与判据**：

```bash
kubectl get deployment <dep> -n ecommerce-prod -o yaml
kubectl describe deployment <dep> -n ecommerce-prod
kubectl rollout history deployment/<dep> -n ecommerce-prod
```

判据：`describe deployment` 的 `ReplicaSets` 段会同时显示新旧两个 ReplicaSet 及其副本数；模板里的 `spec.template` 才是真正生效的 Pod 模板。

**面试问法**：Deployment、ReplicaSet、Pod 三者的关系是什么？为什么不能直接改 Pod？

**答题要点**：Deployment 管副本数与版本切换，ReplicaSet 保证副本数并管理 Pod 生命周期，Pod 是实际承载容器的调度单位；Pod spec 创建后不可变，改 Pod 删掉后会被 ReplicaSet 按模板重建，因此长期生效的修改必须落在 Deployment 的 `spec.template` 上。

#### Namespace 作为隔离边界

**是什么**：Namespace 把一组资源划分到一个虚拟边界内。ResourceQuota、LimitRange、NetworkPolicy、RBAC 角色绑定都以 Namespace 为作用域。

**为什么这样设计**：多租户共享集群时，隔离是刚需。没有 Namespace，一个租户可以创建无限 Pod 耗尽全集群资源，或绑定任意 ServiceAccount。Namespace 提供的是软隔离：配合 RBAC 与 ResourceQuota 才形成完整边界。

**常见故障表现**：Pod 一直 Pending 且事件提示 Insufficient cpu，但节点明明有空余；某租户的服务突然大量 403；Namespace 被误删导致级联删除。

**排查命令与判据**：

```bash
kubectl describe quota -n <ns>
kubectl get resourcequota -A
kubectl describe limitrange -n <ns>
kubectl get events -n <ns> --sort-by=.lastTimestamp
```

判据：Quota 的 `Used` 与 `Hard` 两列可直接算出还剩多少配额；Pod 处于 Pending 且没有任何 FailedScheduling 事件，说明不是节点资源问题，而是配额。

**面试问法**：Namespace 提供了什么隔离？它够用吗？

**答题要点**：Namespace 提供资源命名、RBAC 作用域、配额与网络策略的作用域；它本身是软隔离，缺少强隔离时多租户仍可能通过节点资源、网络可达性互相影响，隔离强度取决于 RBAC 与 ResourceQuota 是否配齐。

#### Label 与 Selector 的匹配语义

**是什么**：Label 是键值对元数据，Selector 是一组匹配表达式，用于选出对象。Service 用 selector 选后端 Pod，Deployment 用 `spec.selector.matchLabels` 决定认领哪些 Pod。

**为什么这样设计**：选择器让控制关系与被控对象解耦，Deployment 与 Service 之间不需要互相引用，而是通过双方约定的标签通信。这带来灵活性，也带来静默失败的风险。

**常见故障表现**：selector 不匹配时控制器不报错，只是安静地什么都不做；新 Pod 不接流量；滚动更新创建新 Pod 但旧的不下线；标签改动后 Service 端点变空。

**排查命令与判据**：

```bash
kubectl get svc <svc> -n <ns> -o jsonpath='{.spec.selector}'
kubectl get pods -n <ns> --show-labels
kubectl get endpoints <svc> -n <ns>
```

判据：把 Service 的 selector 与 Pod 的 labels 并排比对；端点为空且 Pod 正常 Running，基本可确定是选择器不匹配而非 Pod 故障。

**面试问法**：Service 找不到后端 Pod 且不报错，怎么排查？

**答题要点**：先比对 Service 的 `spec.selector` 与 Pod 的 `metadata.labels`，再确认端点为空而 Pod 处于 Running 与 Ready；selector 是集合匹配而非子串匹配，值必须完全相同，常见错误是版本号写法不一致（`v1.3` 与 `v1.3.0`）。

### 4.2 生命周期与状态

#### Pod phase 与容器状态的维度差异

**是什么**：Pod 的 `status.phase` 只有 Pending、Running、Succeeded、Failed、Unknown 五种，是粗粒度的生命周期阶段。真正的容器细节在 `status.containerStatuses` 里，每个容器有独立的 `state`（running、waiting、terminated）、`lastState` 与 `restartCount`。Pod phase 为 Running 时，其内部容器完全可能处于 CrashLoopBackOff。

**为什么这样设计**：phase 是给控制器和用户看的粗粒度信号，容器状态是给排障用的细粒度信号，两者分开让列表输出保持简洁。一次 Pod 的 phase 不足以描述故障，必须下钻到 containerStatuses。

**常见故障表现**：Pod 显示 Running 但服务不通；`kubectl get pods` 显示 Running 而 `describe` 里全是 CrashLoopBackOff；用 `kubectl get pods` 判断健康状况而漏掉故障。

**排查命令与判据**：

```bash
kubectl get pods -n <ns> -o wide
kubectl describe pod <pod> -n <ns>
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].state.waiting.reason}'
```

判据：READY 列的 `0/1` 与 phase 是 Running 同时成立，说明容器没就绪；此时要看 containerStatuses 才知道原因。

**面试问法**：Pod 是 Running 但业务访问不了，可能是什么原因？

**答题要点**：Pod phase 为 Running 只代表 Pod 被调度且容器进程已创建，不等于容器就绪；READY 为 0/1 说明有容器未就绪，常见于 liveness 或 readiness 探针失败、启动依赖未满足、容器刚启动尚未完成初始化；排查要下钻 `status.containerStatuses` 的 state 与 lastState。

#### CrashLoopBackOff 的退避机制

**是什么**：CrashLoopBackOff 不是错误码，而是 kubelet 的一种行为描述。当容器退出后，kubelet 按重启策略（Deployment 默认 Always）重新拉起；若起来后立刻退出，kubelet 反复重启。为避免持续失败的容器打满节点 CPU 与日志系统，kubelet 把重启间隔按指数退避拉长，典型是 10 秒、20 秒、40 秒、80 秒，上限 5 分钟。处在拉长间隔期间的 Pod 就显示为 CrashLoopBackOff。

**为什么这样设计**：一个配置写错的容器如果以固定间隔重启，会在几秒内产生成千上万条日志与 CPU 占用，把节点拖垮，进而影响同节点上的其他业务。退避把故障隔离在"少量、间隔拉长"的节奏上。

**常见故障表现**：Pod 长期 CrashLoopBackOff 但 Deployment 的 desired 副本数是满足的；RESTARTS 列持续增长；节点 CPU 不高但日志量巨大。

**排查命令与判据**：

```bash
kubectl get pods -n <ns>
kubectl describe pod <pod> -n <ns>
```

判据：`describe` 里 `State: Waiting, Reason: CrashLoopBackOff` 加上 `Restart Count` 持续增长；`Last State` 给出上一次退出的 exit code 与 reason，这才是根因所在。

**面试问法**：CrashLoopBackOff 是什么？它和 ImagePullBackOff 有什么区别？

**答题要点**：CrashLoopBackOff 是 kubelet 重启容器反复失败后的退避状态，说明镜像已拉取成功、容器起来过又退出，根因在应用或配置；ImagePullBackOff 是拉取阶段失败，容器从未运行过，根因在镜像名、tag 或仓库凭据。两者在 Pod 状态里取值不同，排查方向完全不同。

#### exit code 编码表

**是什么**：容器退出会留下一个退出码，是判断"谁杀的、为什么死"最精确的判据。

- `0`：正常退出，容器完成工作或收到退出信号后自行处理完毕。
- `1`：应用自身以错误码退出，绝大多数是未捕获异常导致进程终止，典型于启动期配置缺失、依赖连不上。
- `137`：`128 + 9`，被 SIGKILL 杀死。容器内最常见原因是触及内存 cgroup 限制被 OOM killer 杀掉；也可能是被外部强杀。
- `143`：`128 + 15`，被 SIGTERM 优雅终止。kubelet 的 liveness 探针失败、滚动更新驱逐 Pod、节点排空都会走这条路。

**为什么这样设计**：退出码把"死因"从日志文本里独立出来，成为机器可判定的信号。不同杀因对应完全不同的排查路径，因此这一个数字的判读价值远高于读一百行日志。

**常见故障表现**：把 137 当成"应用有 bug"去翻代码，实际是内存超限；把 1 当成"环境问题"去加资源，实际是应用自身抛异常；忽略 143 因而错改探针超时。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.exitCode}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.reason}'
```

判据：exit code 与 reason 必须成对读。reason 为 OOMKilled 时 exit code 是 137；reason 为 Error 且 exit code 为 1 时，是应用自身失败。

**面试问法**：容器 exit code 137 和 143 分别代表什么？怎么快速定位？

**答题要点**：137 是 SIGKILL，容器内常见原因是内存触及 cgroup 上限被 OOM killer 杀掉；143 是 SIGTERM，常见于 liveness 探针失败或 Pod 被驱逐。定位用 `describe pod` 看 `lastState.terminated` 的 exitCode 与 reason 成对取值，137 配 OOMKilled、143 配探针或驱逐、1 配 Error 代表应用自身异常。

#### Pending 与调度失败事件

**是什么**：Pod 处于 Pending 表示已被 API 接受但还没被调度到节点上运行。原因分三类：调度器找不到合适节点（资源不足、taint 无容忍、亲和性不匹配、节点选择器无匹配节点）、存储卷尚未绑定、准入控制被拒绝。

**为什么这样设计**：Pending 把"想跑"和"跑起来"分开，使调度成为独立的异步决策过程，集群可以持续接收请求并排队。代价是玩家容易把 Pending 误认为容器故障。

**常见故障表现**：Pending 伴随 "Insufficient cpu/memory" 事件；Pending 伴随 "node(s) had untolerated taint"；Pending 伴随 "pod has unbound immediate PersistentVolumeClaims"；Pending 无任何事件。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl get events -n <ns> --sort-by=.lastTimestamp
kubectl get nodes
kubectl describe node <node>
```

判据：`describe pod` 的 Events 段给出调度失败的具体原因；**没有任何事件**通常意味着问题不在节点资源，而在配额或准入控制。

**面试问法**：Pod 一直 Pending，怎么排查？

**答题要点**：先看 `describe pod` 的 Events 段。出现 Insufficient cpu/memory 是节点资源不足，看 `kubectl describe node` 的 Allocatable 与已分配；出现 untolerated taint 是污点未被容忍；出现 unbound PVC 是存储未绑定。完全没有事件则大概率是 ResourceQuota 超限或准入控制器拒绝，应查 `describe quota` 与准入 webhook。

#### 就绪与存活探针的差别

**是什么**：liveness probe 判断容器是否还活着，失败则 kubelet 杀死并重启容器。readiness probe 判断容器是否准备好接流量，失败则把 Pod 从 Service 端点摘除，但容器继续运行。startup probe 用于慢启动应用，成功前 liveness 与 readiness 不执行。

**为什么这样设计**：把"该杀"与"该摘流量"分开，避免把瞬时的依赖抖动升级成容器重启风暴。没有这个分离，一个下游数据库抖动就会引发整条链路的容器重启放大。

**常见故障表现**：容器周期性重启但应用本身没问题；流量被摘掉但 Pod 仍 Running；readiness 失败导致 Service 端点忽有忽无；探针配置过严导致启动即被杀。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl describe deployment <dep> -n <ns>
```

判据：Events 段里出现 `Liveness probe failed` 或 `Readiness probe failed` 是决定性证据；被探针杀死的容器 exit code 是 143，reason 为 Error。

**面试问法**：liveness 和 readiness 探针有什么区别？失败后会怎样？

**答题要点**：liveness 失败 kubelet 杀容器并按重启策略重启，是"这个进程死了"的判定；readiness 失败只把 Pod 从 Service 端点摘除、容器继续跑，是"暂时不能接流量"的判定。慢启动应用用 startup probe 保护，避免启动期间被 liveness 误杀。被探针杀的容器退出码是 143。

### 4.3 网络与 DNS

#### ClusterIP、kube-proxy 与端点规则

**是什么**：Service 为一组 Pod 提供稳定的虚拟 IP 与 DNS 名。kube-proxy 在节点上读取 Service 与端点信息，把 VIP 翻译成具体后端 Pod IP，写成 iptables 或 eBPF 规则。

**为什么这样设计**：Pod IP 会随 Pod 重建而变化，Service 提供一个不随副本生命周期变化的稳定地址，让调用方只依赖服务名。解耦的代价是 Service 与后端之间可能出现不一致。

**常见故障表现**：Service 存在但所有请求 connection refused；请求偶发失败；跨节点访问不通；Service 有 VIP 但没有后端。

**排查命令与判据**：

```bash
kubectl get svc <svc> -n <ns>
kubectl get endpoints <svc> -n <ns>
kubectl get endpointslice -n <ns>
```

判据：`get svc` 有 CLUSTER-IP 而 `get endpoints` 为空或显示 `<none>`，说明没有后端可用，kube-proxy 无规则可写，连接被直接拒绝。

**面试问法**：Service 存在但访问不通，怎么查？

**答题要点**：三步。第一步 `kubectl get svc` 确认 Service 与 ClusterIP、端口映射存在；第二步 `kubectl get endpoints` 确认后端非空，为空说明 Service 没有可用后端，问题在 Pod 的就绪状态或选择器匹配；第三步才查 kube-proxy 规则、NetworkPolicy 与节点路由。Service 存在不等于有后端。

#### kube-proxy 与 iptables/ipvs 转发原理

**是什么**：kube-proxy 监听 Service 与 EndpointSlice 的变化，在每个节点上配置数据面规则。iptables 模式（默认）为每一对"Service + 后端"生成一条规则链，流量到达 VIP 时按规则匹配并 DNAT 到某个后端 Pod IP。IPVS 模式由内核维护虚拟服务表，查找是 O(1) 哈希，规则数量不随后端数线性增长。eBPF 模式（Calico、Cilium 等 CNI 提供）用 eBPF 程序在内核里做转发，性能最好且可编程性最强。

**为什么这样设计**：kube-proxy 的实现方式决定了大规模集群的瓶颈位置。iptables 规则是**线性匹配**的，服务与 Pod 数量增长时规则数量爆炸、性能随规模下降，因此大集群会转向 IPVS 或 eBPF。理解这一点，才能解释为什么"同一套配置在小集群跑得好、上到千 Pod 就变慢"。

**关键机制**：iptables/ipvs 规则是**在节点上、基于目的 IP 匹配的**。从 Pod A 访问 Service VIP 时，流量先在 Pod A 所在节点被 DNAT 到某个后端 Pod；若该后端在另一个节点，流量需要跨节点转发，这依赖 CNI 提供的网络（Calico 的 BGP、Flannel 的 VXLAN）。这也是大规模集群引入会话亲和（`sessionAffinity: ClientIP`）或拓扑感知路由来减少跨节点流量的原因。

**常见故障表现**：跨节点访问超时但同节点正常；大集群里 Service 转发性能随 Pod 数量下降；节点上的 iptables 规则数量异常膨胀；启用会话亲和后负载分布明显不均。

**排查命令与判据**：

```bash
kubectl get pods -n <ns> -o wide
kubectl get svc <svc> -n <ns>
```

判据：对比后端 Pod 的 `spec.nodeName` 与调用方所在节点，跨节点即为转发路径的关键环节；规则数量问题需要看节点上的转发表条目数。

**面试问法**：kube-proxy 有哪些实现模式？各自适合什么场景？

**答题要点**：iptables 是默认模式，实现简单但规则线性匹配、规模大时性能下降；IPVS 用内核哈希表做到 O(1) 查找，规则数不随后端数线性增长，需要 `ip_vs` 内核模块；eBPF 模式由 Cilium 等 CNI 提供，性能最好且支持 L7 可编程策略。还要说明转发发生在调用方所在节点，被 DNAT 到的后端若在别的节点会形成跨节点流量。

#### Pod 网络模型的四个要求

**是什么**：Kubernetes 网络模型规定四点。一，每个 Pod 有独立 IP。二，同一网络内任意 Pod 之间可直接通信，不需要 NAT。三，Pod 中运行的应用可以且应当把 IP 当作"每个 Pod 的唯一标识"。四，需要访问另一个 Pod 时应直接使用对方 IP，无论是否同节点。

**为什么这样设计**：不要求 NAT 是为了让 Pod 之间的通信与 Pod 对外通信在网络层面保持一致，应用不必感知自己被 NAT 了。实现需要两个机制：CNI 插件给每个 Pod 分配 IP 并配置路由；以及跨节点的 Pod IP 路由。跨节点路由有两条路线——Overlay 方案（Flannel VXLAN）封装一层隧道，隔离性好但有封装开销；BGP 方案（Calico）由节点用 BGP 宣告自己的 Pod 网段路由，无封装、开销低，但要求底层网络支持 BGP。

**常见故障表现**：Pod 间 ping 不通但各自访问外网正常；同节点 Pod 互通而跨节点不通；Overlay 封装开销导致大包丢包；应用硬编码 Pod IP 导致 Pod 重建后间歇失败。

**排查命令与判据**：

```bash
kubectl get pod -o wide
kubectl get pods -n <ns> -o wide
```

判据：记下两个 Pod 的 IP 对比节点归属，同节点通、跨节点不通则问题在跨节点路由；两个都通则问题在应用层。

**面试问法**：Kubernetes 的网络模型有哪几条要求？为什么不要求 NAT？

**答题要点**：四条要求是 Pod 独立 IP、Pod 间直连无需 NAT、应用把 IP 当唯一标识、访问别的 Pod 直接用其 IP。不要求 NAT 是为了让 Pod 间通信与对外通信在网络层保持一致，应用不必感知 NAT 带来的端口映射与地址差异。实现依赖 CNI 分配 IP 与配置路由，跨节点靠 Overlay 或 BGP 两条路线。

#### NetworkPolicy 的默认拒绝语义

**是什么**：NetworkPolicy 通过 `podSelector` 选中目标 Pod，用 `ingress`/`egress` 规则声明允许的来源与去向。不写任何 `policyTypes` 时默认只管 ingress。

**为什么这样设计**：它存在的价值是提供网络层的命名空间隔离能力。但语义上有一个容易踩的点：**默认行为是"全部允许"**，一旦集群里存在任何一个 NetworkPolicy 选中某类 Pod，该类 Pod 就变成"默认拒绝 + 白名单放行"。

**常见故障表现**：加了一条 NetworkPolicy 之后，某类服务的所有跨服务调用突然全断；策略写完不生效，因为底层 CNI 不支持 NetworkPolicy；只写了 ingress 却期望 egress 也被限制。

**排查命令与判据**：

```bash
kubectl get networkpolicy -n <ns>
kubectl describe networkpolicy <np> -n <ns>
```

判据：`kubectl describe networkpolicy` 里 `PolicyTypes` 行显示实际生效的方向；原生 NetworkPolicy 的实现依赖 CNI，默认的 kindnet 之类不实现它，策略创建成功也不生效。

**面试问法**：NetworkPolicy 的默认语义是什么？为什么加了策略反而全断？

**答题要点**：默认是全部允许，一旦存在策略选中某类 Pod，该类 Pod 就转为默认拒绝加白名单放行，所以"加一条策略"会让此前依赖默认放行的流量中断。生产上推荐先建 deny-all 选全部 Pod，再逐条加 allow。另外要指出原生 NetworkPolicy 依赖 CNI 实现，不支持的 CNI 下策略不生效。

#### Endpoints 与 EndpointSlice

**是什么**：Endpoints 资源保存某个 Service 当前可用的后端地址集合。EndpointSlice 是它的分片版本，把后端按数量切分成多个对象，用于大规模集群中降低单个对象的更新压力。

**为什么这样设计**：端点是高频变化的数据，与 Service 分开放才能让 Service 的定义保持稳定。EndpointSlice 的引入让端点更新变成增量而非整体重写。

**常见故障表现**：Endpoints 与 EndpointSlice 数量不一致（滚动更新期间的短暂窗口）；端点 IP 与 Pod 实际 IP 对不上；Service 指向的类型是 ExternalName 却当成 ClusterIP 排查。

**排查命令与判据**：

```bash
kubectl get endpoints <svc> -n <ns>
kubectl get endpointslice -n <ns>
```

判据：端点为空时看 Pod 是否 Ready；端点有但请求不通，看 NetworkPolicy 与 Service 端口映射。

**面试问法**：Endpoints 和 EndpointSlice 有什么区别？为什么要有两个？

**答题要点**：Endpoints 是传统的单个对象保存全部后端，EndpointSlice 把后端按数量切分成多个对象并带独立的更新机制，降低大规模集群中单个对象频繁全量重写的压力；两者内容语义一致，EndpointSlice 是可扩展方向，排查时两者都要看。

#### 集群 DNS 解析顺序与 search 域

**是什么**：CoreDNS 为每个命名空间提供 DNS 服务。Pod 的 `/etc/resolv.conf` 带有 `search` 域列表与 `ndots` 选项。解析一个形如 `payment-db` 的名称时，若名称的点数少于 ndots（默认 5），解析器会先依次拼接 search 域尝试，再尝试绝对域名。

**为什么这样设计**：search 域支持短名访问，让 Pod 内写 `mysql` 就能找到同命名空间的 Service。代价是解析存在顺序而非唯一答案，且同名条目在不同 search 域下会指向不同服务。

**常见故障表现**：同一个服务名在不同 Pod 里解析到不同 IP；解析偶发超时；只有带横杠的服务名出问题；加了 FQDN 就正常。

**排查命令与判据**：

```bash
kubectl exec <pod> -n <ns> -- cat /etc/resolv.conf
kubectl exec <pod> -n <ns> -- nslookup <svc>
kubectl exec <pod> -n <ns> -- nslookup <svc>.<ns>.svc.cluster.local
```

判据：短名解析失败但 FQDN 成功，说明问题在 search 域拼接顺序而非 Service 缺失；比较两个 Pod 的 resolv.conf，差异即嫌疑来源。

**面试问法**：为什么加了 search 域反而导致 DNS 解析到错误的 Service？

**答题要点**：Pod 的 resolv.conf 带 search 域列表与 ndots，短名（点数少于 ndots）会先按 search 域顺序拼接尝试。如果某个 search 域下存在同名条目，解析会命中它而不是目标命名空间，表现为"同样的名字在不同 Pod 里解析到不同 IP"。排查方式是对比 resolv.conf 与分别用短名、FQDN 解析。

#### Service 与 Deployment 解耦的后果

**是什么**：Service 通过 selector 找后端，与 Deployment 之间没有直接引用关系。两者的一致性由标签匹配这个约定维持，没有控制器负责校验。

**为什么这样设计**：解耦让同一个 Deployment 的 Pod 可以被多个 Service 以不同方式暴露（ClusterIP、NodePort、ExternalName），也让 Service 可以指向非 Deployment 管理的 Pod。

**常见故障表现**：Service 端点为空而 Pod 全部正常；灰度期间流量全部落到旧版本；标签值大小写或格式不一致导致不匹配。

**排查命令与判据**：

```bash
kubectl get svc <svc> -n <ns> -o jsonpath='{.spec.selector}'
kubectl get pods -n <ns> --show-labels
kubectl get endpoints <svc> -n <ns>
```

判据：端点为空且 Pod Running 时，selector 与 labels 的逐项比对是唯一正确的排查路径。

**面试问法**：Service 没有后端但 Pod 都正常，根因可能是什么？

**答题要点**：Service 与 Deployment 之间没有引用关系，一致性靠标签匹配这个约定维持且没有控制器校验，因此最常见根因是 selector 与 Pod labels 不匹配（版本号写法不一致、key 拼写差异、值含多余字符）；其次是 Pod 未 Ready；再次是 Service 类型用错。

### 4.4 配置

#### ConfigMap 与 Secret 的用途边界

**是什么**：ConfigMap 存放非敏感的配置键值，Secret 存放敏感数据并做 base64 编码，默认挂载到内存卷。两者都可以通过 env、envFrom 或 volume 三种方式注入。

**为什么这样设计**：把"配置"从镜像里剥离出来，使同一个镜像能跑在不同环境，配置变更不需要重新构建与发布。Secret 的 base64 只是编码不是加密，所以必须配合 etcd 静态加密或外部密钥管理才有实际保护。

**常见故障表现**：Secret 缺失导致 Pod 起不来；Secret 内容写错导致连不上数据库；以为 base64 是加密；Secret 更新后应用仍读旧值。

**排查命令与判据**：

```bash
kubectl get configmap -n <ns>
kubectl get secret -n <ns>
kubectl describe pod <pod> -n <ns>
kubectl exec <pod> -n <ns> -- env
```

判据：`exec ... -- env` 能看到注入容器的变量，是确认 env 注入是否生效最直接的手段；`describe pod` 的 Events 里出现挂载失败说明卷绑定有问题。

**面试问法**：ConfigMap 和 Secret 有什么区别？Secret 安全吗？

**答题要点**：ConfigMap 用于非敏感配置，Secret 用于敏感数据且默认只做 base64 编码，编码不是加密，安全性依赖 etcd 静态加密、RBAC 管控或外部密钥管理服务；两者都支持 env、envFrom 与 volume 注入，卷方式可动态更新而 env 方式需重启 Pod。

#### env 注入与 volume 挂载的同步差异

**是什么**：env 与 envFrom 把配置在容器创建时写入容器环境，进程启动后不再变化。volume 挂载把 ConfigMap 内容以文件形式投影进容器，kubelet 会定期同步，文件内容随之更新。

**为什么这样设计**：环境变量是进程启动时的快照，适合几乎不变的配置；文件形式适合需要热更新或由应用自己 watch 的配置。两种机制服务于不同场景，因此不会自动互相转换。

**常见故障表现**：改了 ConfigMap 后应用行为不变；灰度期间部分请求读到旧配置；配置文件更新有几十秒延迟被误判为失败。

**排查命令与判据**：

```bash
kubectl get configmap <cm> -n <ns> -o yaml
kubectl exec <pod> -n <ns> -- env
kubectl exec <pod> -n <ns> -- cat /etc/config/<file>
```

判据：`exec -- env` 显示的是注入时的快照，`cat` 挂载文件显示的是当前值；两者的差异直接说明用的是哪种注入方式。

**面试问法**：改了 ConfigMap，为什么应用还在用旧配置？

**答题要点**：取决于注入方式。env 与 envFrom 是容器创建时写入的快照，改 ConfigMap 不会影响已运行的 Pod，必须让 Pod 重建才生效；volume 挂载由 kubelet 定期同步投影，文件会更新但存在同步延迟，且应用需要自己重新读取才会使用新值。判断方式是在容器里同时 `env` 与 `cat` 挂载文件对比。

#### Secret 的挂载与轮换时机

**是什么**：Secret 以卷挂载时，内容最终落到容器的 tmpfs 文件系统；用 env 注入时，值会出现在 `kubectl describe pod` 的输出与 `/proc/<pid>/environ` 中。

**为什么这样设计**：卷挂载避免敏感值出现在进程环境与诊断输出里，是更安全的默认选择；代价是应用需要支持从文件读取。

**常见故障表现**：为了方便而用 env 注入 Secret，导致密钥出现在 describe 输出与日志采集里；Secret 更新后应用未重载；Secret 缺失导致挂载失败 Pod 卡在 ContainerCreating。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl exec <pod> -n <ns> -- ls -l /etc/secret
```

判据：卷挂载缺失时 Events 会出现挂载失败事件；用 `describe` 输出中出现明文密钥即说明走了 env 注入路径。

**面试问法**：Secret 用 env 注入有什么风险？

**答题要点**：env 注入的值会出现在 `kubectl describe pod` 的输出、容器进程环境与 `/proc/<pid>/environ` 中，容易经由诊断记录、审计日志与故障截图泄露；生产环境优先用卷挂载，必要时配合 etcd 静态加密与外部密钥管理，并保证应用支持从文件重新读取以支持轮换。

#### subPath 挂载为什么不更新

**是什么**：kubelet 同步 volume 的实现方式是创建一个带时间戳的目录 `..2026_12_10_11_40_00.123456789/`，写好文件，再原子性地切换软链接 `..data` 指向新目录。而 `subPath` 挂载是把单个文件路径直接 bind 进容器，路径被钉在旧目录上。

**为什么这样设计**：软链接切换是原子的，能保证容器读到的文件要么是完整旧版本要么是完整新版本，不会读到写了一半的文件。subPath 因为绕过软链接层而失去了这个更新能力——这是 kubelet 用 bind mount 实现 subPath 的必然结果，不是配置错误。

**常见故障表现**：ConfigMap 已经更新但应用读到的还是旧值；开发者反复重启 Pod 发现依然不生效；以为 subPath 是"更精确的挂载"因而优先使用它。

**排查命令与判据**：

```bash
kubectl exec <pod> -n <ns> -- ls -l /etc/<dir>
kubectl exec <pod> -n <ns> -- cat /etc/<dir>/<file>
```

判据：`ls -l` 会显示 `..data` 是指向时间戳目录的软链接，而 subPath 挂载的文件是一条普通的 bind 挂载，不经过软链接——看到这一层差异就能确认。

**规避办法**：一是挂载整个目录，不用 subPath；二是应用自己定期重新读取文件并处理符号链接；三是用 Reloader 类控制器在 ConfigMap 变化时触发滚动更新（`kubectl rollout restart deployment/<dep>`）。

**面试问法**：为什么 subPath 挂载的 ConfigMap 不会热更新？

**答题要点**：kubelet 更新 volume 时创建新的时间戳目录写好文件，再原子切换 `..data` 软链接指向新目录。subPath 是把单个文件 bind 进容器，绕过了软链接层，路径被固定在旧目录上，因此永远读不到新内容。规避方式是挂整个目录、应用自己 watch 软链接并重读、或用控制器触发滚动更新。

### 4.5 调度

#### 调度流程与 FailedScheduling 事件

**是什么**：调度器为 Pending 的 Pod 选择节点，依次过滤不满足条件的节点（资源、污点、亲和性、端口冲突），再对通过过滤的节点打分（偏好、负载均衡、拓扑分布），最后绑定。任一环节不满足都会产生 FailedScheduling 事件说明原因。

**为什么这样设计**：过滤与打分分离，让约束与偏好可以独立表达，同时保证调度的确定性可预测。多个调度器可以并存，用 `schedulerName` 指定。

**常见故障表现**：Pod Pending 且事件提示资源不足；资源明明够但被污点拦住；亲和性规则把调度限制到不存在的节点；调度器本身没有运行。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl get events -n <ns> --field-selector reason=FailedScheduling
kubectl describe node <node>
```

判据：事件文本直接给出过滤原因，如 "Insufficient cpu"、"node(s) had untolerated taint {...}"；连续观察两次事件时间戳可确认重试节奏。

**面试问法**：Pod 一直 Pending 且节点资源充足，可能是什么原因？

**答题要点**：资源之外的因素包括污点未被容忍（需要 toleration）、节点亲和性或节点选择器没有匹配节点（约束过严）、已有 Pod 端口冲突、卷绑定未完成、ResourceQuota 超限、或指定的自定义调度器未运行。判断依据是 `describe pod` 的 Events 段，文本会直接写出过滤原因。

#### taint 与 toleration

**是什么**：taint 是加在节点上的键值标记，标记节点"不接受"某些 Pod；toleration 是加在 Pod 上的容忍声明，声明该 Pod 能容忍某些 taint。taint 通常与 NoSchedule 或 NoExecute 效果配合。

**为什么这样设计**：让专用节点只跑特定工作负载，同时在维护时通过 NoExecute 污点自动驱逐不匹配的 Pod。NoSchedule 只影响新调度，NoExecute 会驱逐已运行 Pod。

**常见故障表现**：Pod 卡在 Pending 且事件提到 untolerated taint；节点维护时业务 Pod 突然全被驱逐；toleration 存在但没有 key 或 effect 导致匹配失败。

**排查命令与判据**：

```bash
kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.taints}{"\n"}{end}'
kubectl describe pod <pod> -n <ns>
kubectl get pods -n <ns> --field-selector spec.nodeName=<node>
```

判据：taint 的 effect 决定行为，NoSchedule 阻止新 Pod 落位，NoExecute 同时驱逐已有 Pod；toleration 必须同时匹配 key、value 与 effect 才生效。

**面试问法**：taint 和 toleration 的作用是什么？NoSchedule 和 NoExecute 有什么区别？

**答题要点**：taint 加在节点上表示排斥，toleration 加在 Pod 上表示能容忍，匹配需要 key、value 与 effect 三者一致。NoSchedule 只影响后续调度不驱逐已有 Pod，NoExecute 会立即驱逐不匹配的 Pod。典型用途是专用节点池与节点维护时的安全排空。

#### affinity 与反亲和

**是什么**：nodeAffinity 与 podAffinity 表达"必须在一起"或"必须分开"的拓扑约束；podAntiAffinity 表达"不要和谁在同节点"。preferred 系列是打分偏好，required 系列是硬性过滤。

**为什么这样设计**：把故障域从隐式变成显式。默认调度只保证资源够用，副本可能全部落到同一节点，节点故障时全军覆没。反亲和是解决这一点的标准手段。

**常见故障表现**：副本数 4 却全在同一节点；节点故障导致该服务整体不可用；加了 required 反亲和后副本数不足，出现 Pending；跨可用区的延迟问题。

**排查命令与判据**：

```bash
kubectl describe deployment <dep> -n <ns>
kubectl get pods -n <ns> -o wide
kubectl get pods -n <ns> -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeName
```

判据：列出所有副本的 `spec.nodeName` 就能看出分布；required 反亲和在节点数少于副本数时会让部分副本 Pending，这是设计结果而非缺陷。

**面试问法**：怎样保证同一 Deployment 的副本不落在同一个节点？

**答题要点**：在 Pod 模板里配置 podAntiAffinity，preferred 形式按拓扑键（如 `kubernetes.io/hostname`）给同组 Pod 降权以尽量分散，required 形式做硬性禁止。需要注意 required 在节点数少于副本数时会导致副本 Pending 且不满足期望副本数，此时应改用 preferred 或配合 Cluster Autoscaler 保证节点数。

#### 副本分布与故障域

**是什么**：默认调度策略不保证副本跨节点或跨可用区分散。ReplicaSet 创建的多个 Pod 各自独立调度，可能落到同一台机器。

**为什么这样设计**：分散与否是业务对可用性的诉求，不是调度器的默认职责，因为通用调度器无法知道业务定义的故障域边界。

**常见故障表现**：大促前扩容后副本全在一个节点；该节点磁盘写满导致服务整体不可用；副本数看起来充足但实际可用性没有提升。

**排查命令与判据**：

```bash
kubectl get pods -n <ns> -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeName
kubectl describe node <node>
```

判据：副本数与节点数一比就能看出分布是否有效；节点故障后剩余副本数决定业务是否中断。

**面试问法**：为什么把副本数从 2 扩到 4，可用性没有提升？

**答题要点**：默认调度不做故障域感知，四个副本可能全部落在同一节点，该节点故障时四个副本一起消失，可用性与两副本时相同。要真正提升可用性需要 podAntiAffinity 打散、PodDisruptionBudget 约束自愿中断、以及节点层面的故障域规划。

#### Topology Spread Constraints

**是什么**：拓扑分布约束是生产上做"打散"的现代方式，比反亲和性更精确。它规定在 `topologyKey` 划分的每个域（比如每个 zone）里，带有指定标签的 Pod 数量差异不能超过 `maxSkew`。

```yaml
spec:
  topologyKey: topology.kubernetes.io/zone
  maxSkew: 1
  whenUnsatisfiable: DoNotSchedule
  labelSelector:
    matchLabels:
      app: web
```

**为什么这样设计**：反亲和性表达的是"不要和谁同节点"这种二元关系，而拓扑分布表达的是"各故障域之间数量要均衡"这种比例关系。当故障域是可用区这种可能不足以容纳全部副本的层级时，比例约束比二元禁止更实用。

**边界**：`whenUnsatisfiable` 取 `DoNotSchedule` 是硬性，打散不了就不调度；取 `ScheduleAnyway` 是软性，优先打散但不满足也接受，只是会被打分扣分。`maxSkew` 一般取 1 而不是 0，因为域数量通常不能整除 Pod 数量，允许 1 的差异是现实的。

**常见故障表现**：设了 DoNotSchedule 但域数量少于副本数，多出的副本一直 Pending；期望跨可用区打散却设成了 `topologyKey: kubernetes.io/hostname`，实际只在节点间打散；maxSkew 设为 0 导致永远无法满足。

**排查命令与判据**：

```bash
kubectl get pods -n <ns> -o custom-columns=NAME:.metadata.name,ZONE:.metadata.labels.topology\\.kubernetes\\.io/zone
kubectl describe deployment <dep> -n <ns>
```

判据：按域统计副本数，最大值与最小值之差就是当前实际的 maxSkew；差值超过设定值说明约束未生效或被 ScheduleAnyway 放行。

**面试问法**：Topology Spread Constraints 和 podAntiAffinity 有什么区别？

**答题要点**：反亲和性是二元关系，表达"不要和谁在一起"，拓扑分布是比例关系，表达"各故障域之间数量差异不超过 maxSkew"，还多一个 whenUnsatisfiable 决定不满足时是硬性拒绝还是软性接受。跨可用区场景下拓扑分布更实用，因为它在域数量不足时仍可表达诉求。maxSkew 一般取 1，因为域数量通常不能整除副本数。

#### CPU 单位的换算与 throttling

**是什么**：CPU 资源的单位是核，`1` 等于 1 核等于 1000m，`500m` 等于 0.5 核。内存单位里 `Mi` 是 1024 平方、`Gi` 是 1024 立方，而 `M` 与 `G` 是十进制。CPU limit 的节流机制基于 cgroup v2 的 CFS 配额：假设 limit 是 `500m`，相当于每 100ms 周期给 50ms 的 CPU 时间，容器在某个周期内用满这 50ms 就被 throttle 到下一个周期，即使此时节点 CPU 空闲。

**为什么这样设计**：CFS 配额保证单个容器不会长期占用超出其份额的 CPU 时间，即使节点整体不忙也不会让容器突破自己的上限。代价是超限表现为延迟升高而不是容器退出。

**常见故障表现**：节点整体 CPU 使用率不高但 P99 延迟飙升；内存 limit 写 `1G` 而不是 `1Gi`，实际比预期少约 7%；把 `cpu: "1"` 与 `memory: "1Gi"` 混着理解导致算错资源需求。

**排查命令与判据**：

```bash
kubectl top pod <pod> -n <ns>
kubectl top node <node>
```

判据：节流需要看容器级的 `container_cpu_cfs_throttled_periods_total` 指标，`kubectl top` 只能给出用量分布，看不出被节流了多少个周期。节点整体空闲而单容器延迟高，是节流的典型信号。

**实践建议**：Web 服务的 requests 取 limits 的 50% 到 100% 以减少节流；批处理 requests 低、limits 高或不限；关键服务设置 `requests == limits` 拿到 Guaranteed QoS，既不被节流也不在节点压力下被优先驱逐。内存 limit 统一用 `Mi` 与 `Gi`。

**面试问法**：为什么 CPU limit 设太小会让 P99 延迟升高，但节点 CPU 看起来并不忙？

**答题要点**：CPU limit 通过 cgroup 的 CFS 配额实现，容器在一个周期内用满配额就被 throttle 到下一个周期，即使节点整体空闲。节流不体现为 CPU 使用率升高，而体现为请求排队延迟上升，所以只看节点或容器的平均 CPU 使用率会漏判，必须看 throttled periods 这类指标。

### 4.6 资源与 QoS

#### requests 与 limits 的职责划分

**是什么**：requests 是调度器为 Pod 预留的资源量，也是调度判定能否放入的基准；limits 是容器可用的上限，CPU 超限会被节流，内存超限会被 OOM killer 杀掉。

**为什么这样设计**：让调度器与运行时用同一份声明避免资源超卖，同时给容器设置上限防止单个 Pod 耗尽节点。

**常见故障表现**：requests 大于实际使用导致节点资源浪费、Pod 排队；limits 内存偏小导致 OOMKilled；CPU limit 偏小导致节流使延迟升高；不设 requests 导致 Pod 被塞进资源紧张节点。

**排查命令与判据**：

```bash
kubectl describe deployment <dep> -n <ns>
kubectl top pod -n <ns>
kubectl get pods -n <ns> -o jsonpath='{.spec.containers[*].resources}'
```

判据：requests 决定能否调度，limits 决定会不会被杀；两者职责不同，调错方向会浪费排查时间。CPU limit 触发表现为 CPU throttling 而不是容器退出。

**面试问法**：requests 和 limits 分别在什么阶段起作用？

**答题要点**：requests 作用于调度阶段，是调度器预留与放置的依据，也决定 QoS 等级；limits 作用于运行时，CPU 超限被节流、内存超限被 OOM killer 杀掉。调 requests 影响能否放下与资源利用率，调 limits 影响会不会被杀，两类问题要分开定位。

#### QoS 三档与抢占行为

**是什么**：QoS 由容器的资源设置推导为三档：Guaranteed（所有容器同时设了 CPU 与内存的 request 与 limit 且相等）、Burstable（设了 request 但不等于 limit，或只设了部分）、BestEffort（完全不设）。优先级为 Guaranteed 高于 Burstable 高于 BestEffort。

**为什么这样设计**：让节点资源紧张时的驱逐有确定依据——优先驱逐低优先级 Pod，避免随机选择一个导致关键业务被误杀。

**常见故障表现**：节点内存紧张时普通业务 Pod 先被驱逐而核心服务存活；Guaranteed Pod 抢占不到资源导致启动缓慢；不设 requests 的 Pod 最先被驱逐。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl describe node <node>
```

判据：`describe pod` 的 QoS Class 字段直接给出该 Pod 的等级；节点事件里的驱逐记录会显示被驱逐者的 QoS。

**面试问法**：QoS 有哪几档？有什么实际影响？

**答题要点**：Guaranteed、Burstable、BestEffort 三档，由容器 request 与 limit 是否设置及相等推导。实际影响体现在节点资源紧张时的驱逐与抢占顺序上，Guaranteed 优先保留、BestEffort 最先被驱逐，因此核心服务应设置 Guaranteed，普通服务用 Burstable 并配好 requests。

#### OOMKilled 与 cgroup

**是什么**：容器内存上限由 cgroup 的 memory limit 决定。容器内进程触及上限时，内核的 OOM killer 终止该进程，容器退出码为 137，状态 reason 记为 OOMKilled。

**为什么这样设计**：节点整体内存不足与单个容器超出自身限额是两种问题，前者影响整台机器上的所有 Pod，后者只与该容器的限额配置有关。区分二者才能避免误查节点。

**常见故障表现**：容器频繁重启且 reason 显示 OOMKilled；节点内存使用率看起来不高却仍然 OOM；把节点水位当成根因而去加节点，实际应调 limits 或修内存泄漏；JVM 堆上限与容器 limit 关系不当导致被提前杀掉。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.reason}'
kubectl describe node <node>
```

判据：reason 为 OOMKilled 且 exit code 为 137 时可确认是容器内存限额触发；节点层面不会出现内存不足事件。

**面试问法**：Pod 出现 OOMKilled，节点内存还有富余，怎么解释？

**答题要点**：OOMKilled 触发的是容器的 memory limit 而非节点总内存，cgroup 在容器内触及上限时由内核 OOM killer 杀掉进程，节点整体水位与它无关。对策是调高容器 memory limit 或修内存泄漏；若是 JVM 等有堆上限的运行时，需要让堆上限小于容器 limit，为堆外内存、线程栈与本地缓冲留出空间。

#### ResourceQuota 与 LimitRange

**是什么**：ResourceQuota 对命名空间的资源总量设上限并可限制对象数量；LimitRange 为命名空间内的容器自动填入默认的 requests 与 limits。

**为什么这样设计**：多租户共享集群时，用命名空间级配额防止单个租户占满集群资源；LimitRange 让不写资源配置的 Pod 也有一份合理默认值，避免全部落到 BestEffort。

**常见故障表现**：Pod Pending 且没有任何调度失败事件，实际是配额不足；LimitRange 修改后现存 Pod 不受影响只对新 Pod 生效；配额因对象数量限制而无法创建新对象。

**排查命令与判据**：

```bash
kubectl describe quota -n <ns>
kubectl describe limitrange -n <ns>
```

判据：Quota 的 Used 与 Hard 对比直接得出超限项；LimitRange 只影响之后创建的 Pod。

**面试问法**：Pod 一直 Pending，事件里没有任何资源不足提示，可能是什么？

**答题要点**：没有 FailedScheduling 事件说明调度器没有参与判定，问题出在更早的准入阶段，最常见是 ResourceQuota 超限。用 `kubectl describe quota -n <ns>` 查看 Used 与 Hard，超出即被拒绝；另一可能是 LimitRange 与准入控制器拒绝、资源对象数量上限等。

#### Capacity 与 Allocatable 的差别

**是什么**：`kubectl describe node` 里 `Capacity` 是节点物理拥有的资源，`Allocatable` 是扣除系统组件占用后可分配给 Pod 的资源。系统组件包括 kubelet、kube-proxy、容器运行时，以及为每个 Pod 预留的 Pod CIDR 段。`pods: 110` 是节点能承载的最大 Pod 数，受 kubelet 配置与 Pod CIDR 大小限制。

**为什么这样设计**：调度器必须用 Allocatable 而不是 Capacity，否则会把系统自身需要的资源分配出去，导致节点上真正留给业务的资源不足，表现为 Pod 在最后时刻放不下。预留 Pod CIDR 是为了让每个 Pod 都有稳定的 IP 段，这部分空间无法让给业务。

**常见故障表现**：节点面板显示 CPU 8 核、内存充足，但 Pod 仍然调度不上；把 Capacity 当成可用量做容量规划导致资源超卖；忽略 `pods: 110` 这个上限，节点上 Pod 数量到了上限后新 Pod 一律 Pending 而事件里没有资源不足提示。

**排查命令与判据**：

```bash
kubectl describe node <node>
```

判据：对比 Capacity 与 Allocatable 两行，差额就是系统占用；`Allocated resources` 段给出已分配的 requests 与 limits 及其占 Allocatable 的百分比。另外注意单位不一致——CPU 是核数，内存是 Ki，写 `cpu: "1"` 是 1 核、`memory: "1Gi"` 是 1GiB。

**面试问法**：Capacity 和 Allocatable 有什么区别？为什么调度器用后者？

**答题要点**：Capacity 是节点物理资源，Allocatable 是扣除 kubelet、kube-proxy、容器运行时与 Pod CIDR 预留后可分配给 Pod 的部分，调度器只能用 Allocatable，否则会把系统自身要用的资源分给业务，表现为 Pod 在最后时刻放不下。另外 `pods` 字段是节点可承载的最大 Pod 数，是独立的硬限制，与 CPU 内存无关。

### 4.7 弹性

#### HPA 原理与 metrics-server

**是什么**：HorizontalPodAutoscaler 按指标的当前值与目标值计算期望副本数，并写进目标对象的 `spec.replicas`。指标来源默认是 metrics-server 提供的资源指标接口。

**为什么这样设计**：把扩缩容从人工动作变成基于观测的闭环，避免容量与流量脱节。默认只读副本数，因此每个工作负载必须有自己的 HPA，不能多个 HPA 争抢同一 Deployment。

**常见故障表现**：HPA 不生效且事件提示 "unable to get metrics"；HPA 与 Deployment 手动改副本数互相覆盖；扩缩容震荡；缩容时把流量必要的 Pod 缩掉造成抖动。

**排查命令与判据**：

```bash
kubectl describe hpa <hpa> -n <ns>
kubectl get hpa -n <ns>
kubectl top pods -n <ns>
```

判据：`describe hpa` 的 Events 里出现 metrics 获取失败说明 metrics-server 不可用或未安装；ScalingActive 为 False 且 Conditions 里有 AbleToScale 为 False 时查 HPA 自身配置。

**面试问法**：HPA 的工作原理是什么？常见不生效的原因有哪些？

**答题要点**：HPA 定期读取指标，按当前值与目标值计算期望副本数，写回目标工作负载的 replicas，控制器再完成 Pod 增减。常见不生效原因有 metrics-server 缺失或不可用、HPA 与手动改副本数冲突、多个 HPA 争抢同一对象、指标窗口内样本不足、minReplicas 与 maxReplicas 的限制，以及缩容策略过于激进导致抖动。

#### PDB 与自愿、非自愿中断

**是什么**：PodDisruptionBudget 声明自愿中断时允许同时不可用的 Pod 数量或百分比，由 disruptions API 校验。节点维护、集群缩容等"自愿中断"需要遵守 PDB；节点硬件故障、抢占等"非自愿中断"不受 PDB 约束。

**为什么这样设计**：把"维护时能摘掉多少 Pod"变成可声明的策略，让运维动作不会意外打空冗余。边界划在"是否由管理员主动发起"，因为非自愿中断发生时无人有机会与 PDB 商量。

**常见故障表现**：维护节点时业务中断因为 minAvailable 设得过高；PDB 不生效因为中断是非自愿的；多个 PDB 互相冲突导致 eviction 被拒；集群 autoscaler 因凑不出可驱逐 Pod 而卡住，扩容随之停摆。

**排查命令与判据**：

```bash
kubectl get pdb -n <ns>
kubectl describe pdb <pdb> -n <ns>
kubectl get pods -n <ns> --field-selector status.phase=Running
```

判据：PDB 的 `DisruptionsAllowed` 显示当前还能自愿驱逐几个 Pod，为 0 时 eviction 请求会被拒绝；判断是否受约束要区分中断发起方。

**面试问法**：PDB 什么时候不生效？为什么 autoscaler 会卡住？

**答题要点**：PDB 只约束自愿中断，节点硬件故障、OOM 驱逐、抢占等非自愿中断不受它保护。`minAvailable` 配得过高时，需要驱逐的 Pod 数超过允许值，eviction 请求被拒，cluster-autoscaler 找不到可驱逐的 Pod 就无法缩容节点，扩容也因此停摆，所以 PDB 需与副本数、单节点容量、缩容策略一起设计。

#### cluster-autoscaler 与缩容卡住

**是什么**：cluster-autoscaler 监控 Pending Pod 与节点利用率，在需要时增删节点。删除节点前，它需要把该节点上的 Pod 驱逐到其他节点，并遵守 PDB。

**为什么这样设计**：让节点数量跟随负载变化，节省成本并保证有资源可用。

**常见故障表现**：缩容卡住不动；扩缩容滞后于流量峰值；Pod 被驱逐后在新节点上 Pending；eviction 长时间 Pending。

**排查命令与判据**：

```bash
kubectl describe deployment <dep> -n <ns>
kubectl get pdb -A
kubectl describe node <node>
```

判据：卡住时查 PDB 的 DisruptionsAllowed 与目标节点上的 Pod 分布；PDB 允许数为 0 是最常见原因。

**面试问法**：cluster-autoscaler 为什么缩不了容？

**答题要点**：缩容要先驱逐节点上的 Pod，驱逐受 PDB 约束，若 PDB 的 minAvailable 或 maxUnavailable 设置过严导致可驱逐数为 0，autoscaler 就无法推进，扩缩容随之停滞；此外 Pod 的资源请求过大导致目标节点放不下、亲和性与污点约束也会阻塞。

### 4.8 可用性

#### 滚动更新策略与流量切换

**是什么**：Deployment 的滚动更新用 maxSurge 与 maxUnavailable 控制更新过程中的 Pod 数量上浮与不可用数量下界。新 Pod 就绪后才逐步删除旧 Pod。

**为什么这样设计**：在不停服的前提下替换版本。需要注意的是，新旧版本会同时接收流量，实际比例取决于两者的就绪速度，而不是配置里的百分比。

**常见故障表现**：灰度期间错误率高于预期，因为坏版本已接流；maxUnavailable 为 0 且新版本起不来导致更新卡住；maxSurge 过大导致节点资源被占满；readiness 探针缺失导致更新瞬间把流量切到未就绪 Pod。

**排查命令与判据**：

```bash
kubectl rollout status deployment/<dep> -n <ns>
kubectl rollout history deployment/<dep> -n <ns>
kubectl describe deployment <dep> -n <ns>
```

判据：`rollout status` 显示进度与是否暂停；`describe deployment` 的 Conditions 里 Progressing 的 reason 会给出卡住原因。

**面试问法**：滚动更新时新版本会接多少流量？

**答题要点**：由 maxSurge 与 maxUnavailable 共同决定，而不是固定比例；更新期间新旧版本同时就绪并接收流量，因此坏版本的实际流量占比可能远高于直觉。若要精确控制比例，需要配合 Service 权重切分或独立的灰度 Service，不能靠滚动更新参数。

#### 回滚的边界

**是什么**：`kubectl rollout undo` 把 Deployment 的模板回退到上一个 revision，本质是再发起一次滚动更新，旧镜像重新上线。

**为什么这样设计**：回滚操作与发布操作走同一条路径，实现简单，且保留了版本历史。

**常见故障表现**：回滚后业务仍异常，因为数据层已被新版本写坏；回滚也失败，因为问题在配置或依赖而非代码；回滚丢失了正在进行的变更记录。

**排查命令与判据**：

```bash
kubectl rollout history deployment/<dep> -n <ns>
kubectl rollout undo deployment/<dep> -n <ns>
```

判据：回滚只恢复镜像与模板，不恢复数据。判断能否靠回滚止损，先确认故障是否纯代码引起且没有数据副作用。

**面试问法**：回滚能解决所有发布问题吗？

**答题要点**：不能。回滚只恢复镜像与 Pod 模板，无法回退数据库迁移、写入的错误数据、消息队列里的消息、以及外部系统已产生的副作用；问题出在配置、依赖或环境时回滚同样无效。因此发布前要确认数据库变更的可逆性，并准备数据修复方案。

### 4.9 存储

#### PVC 与 StorageClass

**是什么**：PersistentVolumeClaim 是对存储的请求，StorageClass 描述一类存储的提供方式（本地盘、云盘等）与回收策略。PVC 与 PV 绑定后，Pod 挂载 PVC 获得稳定存储。

**为什么这样设计**：把存储的申请与提供解耦，应用只声明容量与访问模式，由集群匹配合适的卷。配合 StatefulSet 的卷模板，可以让每个 Pod 得到独立且稳定的存储。

**常见故障表现**：PVC 一直 Pending 且事件提示卷未绑定；访问模式不满足（ReadWriteOnce 与 ReadWriteMany 混用）；存储类不存在导致 PVC 找不到 StorageClass；多副本 Deployment 挂同一个 RWO 卷导致调度冲突。

**排查命令与判据**：

```bash
kubectl get pvc -n <ns>
kubectl describe pvc <pvc> -n <ns>
kubectl get storageclass
```

判据：PVC 的 Events 段给出绑定失败原因；访问模式不匹配会明确写在事件里。

**面试问法**：PVC 一直 Pending 怎么排查？

**答题要点**：先 `describe pvc` 看 Events，常见原因有 StorageClass 不存在或没有匹配的供应者、存储供应者后端不可用、同可用区没有可用卷、以及多副本 Deployment 引用 RWO 卷造成冲突。确认 StorageClass 存在后再看对应 PV 的绑定状态与存储类后端状态。

#### ReclaimPolicy 与 PVC 删除后的数据命运

**是什么**：PVC 声明对存储的请求，PV 是实际存储。两者通过 `ReclaimPolicy` 决定 PVC 被删除时 PV 与后端存储如何处理。`Retain` 保留 PV，状态变为 Released，数据还在，但需要手工清理 PV 的 claimRef 才能重新绑定；`Delete` 同时删除后端存储，数据彻底消失。

**为什么这样设计**：两种策略对应两类数据。`Retain` 用于有状态服务的重要数据，删除 PVC 是"我要停用这个卷"，不是"我要销毁数据"；`Delete` 用于可重建的临时数据，声明式系统里资源被删除后底层资源应该一并回收，否则会留下无法追踪的孤儿存储。

**常见故障表现**：删除 PVC 后数据意外丢失，根因是 ReclaimPolicy 是 Delete；PV 卡在 Released 状态无法被新的 PVC 绑定；手工把 `claimRef` 置空后 PV 被任意 PVC 抢占绑定。

**排查命令与判据**：

```bash
kubectl get pv
kubectl describe pv <pv>
```

判据：PV 的 `RECLAIM POLICY` 与 `STATUS` 两列。`Released` 表示 PVC 已删但 PV 保留，需要 `kubectl patch pv <pv> -p '{"spec":{"claimRef":null}}'` 手工清理。注意 `claimRef: null` 的 PV 是立刻可被任何 PVC 绑定的，这个窗口有风险。

**最隐蔽的坑**：删掉一个正在被 Pod 使用的 PVC，Pod 不会立刻失败——因为挂载已经建立，内核里的文件还在。直到 Pod 重启，数据才彻底消失。这个"延迟爆炸"是生产事故的经典剧本，也是把"删 PVC"列为高危操作的原因。

**面试问法**：删除 PVC 之后数据什么时候真正消失？为什么删了 PVC Pod 还能继续读写？

**答题要点**：数据命运取决于 ReclaimPolicy，Delete 会一并删后端存储、Retain 保留 PV 并置为 Released。正在被 Pod 使用的 PVC 被删时，因为挂载已建立、内核文件仍在，Pod 不会立刻报错，数据要等到 Pod 重启、重新挂载时才发现丢失——这个延迟爆炸让故障看起来与删除操作无关，排查时容易被带偏。

#### StatefulSet 的稳定标识与卷绑定

**是什么**：StatefulSet 为每个 Pod 提供稳定的、有序的网络标识（`pod-0`、`pod-1`），并支持每个副本独享一个由模板声明的卷（`volumeClaimTemplates`），该卷随 Pod 生命周期绑定，Pod 删除重建后数据仍在。

**为什么这样设计**：有状态服务需要稳定的身份与持久存储，Deployment 的随机命名与共享卷无法满足。稳定的序号也使有序启动成为可能。

**常见故障表现**：Pod 被重建后序号变化导致客户端连接错乱；多个 StatefulSet 副本共用一个卷导致数据互相覆盖；扩容时新 Pod 因卷供应慢长时间 Pending；滚动更新按序号逆序执行导致服务短暂不可用。

**排查命令与判据**：

```bash
kubectl get statefulset <sts> -n <ns>
kubectl get pods -n <ns> -l app=<app>
kubectl get pvc -n <ns>
```

判据：Pod 名称带递增序号且重建后序号不变即符合预期；每个 Pod 对应一个独立 PVC 名称。

**面试问法**：StatefulSet 和 Deployment 有什么区别？

**答题要点**：StatefulSet 提供稳定有序的网络标识（`pod-0` 起始）、每个副本独享的持久卷（volumeClaimTemplates）、有序启动与逆序更新、以及稳定的存储绑定；Deployment 提供随机后缀的 Pod 名、共享或无状态存储、以及无序的滚动更新。需要稳定身份与持久存储的场景（数据库、消息中间件）用 StatefulSet，无状态服务用 Deployment。

### 4.10 可观测性

#### describe 的字段读法

**是什么**：`kubectl describe` 把一个对象的状态、规格与相关事件汇总成可读文本。事件按时间倒序排列，是最近行为的记录。

**为什么这样设计**：排障需要把分散在多个资源里的信息聚合到一处，避免逐个命令拼装视图。事件流因此成为最重要的诊断线索。

**常见故障表现**：只看 `get` 的表格列就下结论；忽略 Events 段；把 Events 里很久以前的记录当成当前状态；事件默认只保留一小时导致早期的失败原因已经过期。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl describe deployment <dep> -n <ns>
kubectl get events -n <ns> --sort-by=.lastTimestamp
```

判据：Events 段按时间倒序，最新一条最相关；`kubectl get events` 带 `--sort-by=.lastTimestamp` 是判定"最近发生了什么"的标准动作。

**面试问法**：为什么排障时不能只看 `kubectl get pods`？

**答题要点**：表格只显示汇总状态，不含失败原因。`get` 显示 CrashLoopBackOff 只是现象，真正的原因在 `describe` 的 `lastState.terminated`（退出码与 reason）和 Events 段（调度失败、探针失败、挂载失败等），排障必须下钻到这两个位置。

#### 事件流的判读与保留时长

**是什么**：Event 记录集群中发生的具体动作与失败原因，是排障的一手证据。默认保留时长有限（常见为一小时），超过后被清理。

**为什么这样设计**：Event 是高频、可丢弃的瞬时数据，用于保留最近状态而非历史档案。长期留存需要外部的事件采集系统。

**常见故障表现**：故障发生两小时后才开始排查，事件已被清理，只能靠猜测；把同一原因的多次重复事件当成多个独立问题；忽略事件里 `From` 字段指出的来源组件。

**排查命令与判据**：

```bash
kubectl get events -n <ns> --sort-by=.lastTimestamp
kubectl get events -n <ns> --field-selector reason=FailedScheduling
```

判据：用 `--field-selector reason=` 过滤出同类事件；同一条 reason 重复出现说明问题持续存在而非偶发。

**面试问法**：线上问题很久以后才排查，事件没了怎么办？

**答题要点**：Event 默认保留时长有限，超过就被清理，因此事后排查不能依赖它。生产环境应把事件与容器日志、指标持续采集到集中式存储，并配置告警在故障发生时就记录上下文；同时养成先拉事件再动手的习惯，把证据固化下来。

#### 日志的当前实例与 previous

**是什么**：`kubectl logs` 默认只返回当前容器实例的输出。`--previous` 返回上一个实例的输出，也就是崩溃前那次运行的日志。

**为什么这样设计**：容器重建后新实例的日志是空的或只有启动几行，上一次实例的日志才包含崩溃前的完整上下文。

**常见故障表现**：容器已退出，`kubectl logs` 显示 "container is waiting to start" 或内容极少而错判为无日志；用 `--previous` 拿到关键堆栈；多容器 Pod 未指定 `-c` 导致取到错误容器的日志。

**排查命令与判据**：

```bash
kubectl logs <pod> -n <ns>
kubectl logs <pod> -n <ns> --previous
kubectl logs <pod> -n <ns> -c <container> --tail=100
```

判据：`describe` 里 `Last State` 与 `Restart Count` 提示有历史实例时应加 `--previous`；多容器 Pod 必须用 `-c` 指定。

**面试问法**：CrashLoopBackOff 的 Pod 怎么取到崩溃前的日志？

**答题要点**：默认 `kubectl logs` 只给当前实例，崩溃前的日志要用 `--previous` 取上一个容器实例的输出。多容器 Pod 还要用 `-c` 指定容器名。可以配合 `describe pod` 的 `lastState.terminated` 看退出码与 reason，先确定退出原因再去看对应日志。

#### Prometheus 抓取 Kubernetes 的标准方式

**是什么**：应用侧暴露 `/metrics` 端点，Prometheus 按固定周期抓取并存储时间序列，指标查询与告警都基于这些序列。抓取目标有两种声明方式：用 `ServiceMonitor` 资源按标签选择 Service 并指定端口与路径，或在 Pod 上加注解 `prometheus.io/scrape`、`prometheus.io/port`、`prometheus.io/path`。

**为什么这样设计**：把采集配置与被采集对象解耦，ServiceMonitor 用标签选择 Service，Prometheus Operator 负责生成抓取配置；注解方式更轻量，适合快速接入但缺少多目标管理能力。采集与存储分离，是因为指标数据量大且保留期有限，必须有独立的存储与清理机制。

**常见故障表现**：Prometheus 抓取目标列表里没有该服务；抓取失败但应用 `/metrics` 端点正常，原因是 Service 的端口名与 ServiceMonitor 的 `port` 不匹配；Pod IP 每次重启都变导致基于 Pod IP 的抓取配置失效；抓取间隔过长使告警明显滞后于故障。

**排查命令与判据**：

```bash
kubectl get servicemonitor -A
kubectl get pods -n <ns> --show-labels
kubectl exec <pod> -n <ns> -- curl -s localhost:<port>/metrics | head
```

判据：在 Pod 内直接访问 `/metrics` 能通说明应用侧没问题，问题在抓取配置；ServiceMonitor 的 `spec.selector.matchLabels` 必须与目标 Service 的标签对上，`spec.endpoints[].port` 必须与 Service 的**端口名**一致。

**面试问法**：Prometheus 怎么采集 Kubernetes 里的应用指标？抓不到怎么排查？

**答题要点**：应用暴露 `/metrics` 端点，Prometheus 按周期抓取。目标声明有 ServiceMonitor（标签选择 Service，指定端口名与路径）和 Pod 注解（prometheus.io/scrape 等）两种方式。排查顺序是先在 Pod 内直接访问 `/metrics` 确认应用侧正常，再看 ServiceMonitor 的 selector 是否匹配 Service 标签、endpoints 的 port 是否与 Service 端口名一致、Pod 是否在目标命名空间内。

### 4.11 安全

#### ServiceAccount 与 RBAC

**是什么**：ServiceAccount 是集群内的身份载体，Pod 通过它向 API Server 认证。Role 与 ClusterRole 定义权限，RoleBinding 与 ClusterRoleBinding 把权限授予身份。默认情况下 Pod 继承所在命名空间的 default ServiceAccount。

**为什么这样设计**：让每个工作负载有独立可审计的身份与最小权限，而不是共用一个高权限账号。

**常见故障表现**：Pod 调用 API 返回 403；过度授予 ClusterRole 造成权限逃逸面过大；长期不轮换的 ServiceAccount 令牌泄露；镜像拉取私库失败因为没有 imagePullSecret。

**排查命令与判据**：

```bash
kubectl get sa -n <ns>
kubectl describe sa <sa> -n <ns>
kubectl auth can-i --list --as=system:serviceaccount:<ns>:<sa>
kubectl get rolebinding -n <ns>
```

判据：`kubectl auth can-i` 是验证权限最直接的手段；`describe sa` 看绑定的 Role 与 Secret。

**面试问法**：Pod 调用 Kubernetes API 返回 403 怎么排查？

**答题要点**：先确认 Pod 用的 ServiceAccount（Pod spec 的 serviceAccountName），再查该 SA 的 RoleBinding 与 ClusterRoleBinding 覆盖范围，用 `kubectl auth can-i --list --as=system:serviceaccount:<ns>:<sa>` 验证实际权限；权限缺失时补最小权限的 Role 与 RoleBinding，而不是给 ClusterRoleClusterAdmin。

#### Pod Security Admission

**是什么**：Kubernetes 1.25 起内置的准入控制器，分三个级别。`privileged` 不加限制；`baseline` 禁止特权容器、hostNetwork/hostPID/hostIPC、hostPath 挂载与危险 capabilities；`restricted` 在 baseline 基础上要求必须用非 root 用户、必须设置 seccomp、禁止提权 capabilities。

**为什么这样设计**：把安全基线从"文档里的建议"变成"集群强制执行的策略"，避免单个团队绕过规范引入高风险 Pod。因为它作用于准入阶段，所以策略一旦收紧，未合规的 Pod 会被直接拒绝创建而不是静默运行。

**常见故障表现**：给命名空间打上 restricted 标签后，之前能正常创建的业务 Pod 全部创建失败；Pod 事件里出现 `violates PodSecurity "restricted:latest"`；以为 PSA 是持续监控因而困惑于存量 Pod 仍然不合规。

**排查命令与判据**：

```bash
kubectl get ns <ns> --show-labels
kubectl describe pod <pod> -n <ns>
```

判据：命名空间的 `pod-security.kubernetes.io/enforce` 标签值就是生效级别；Pod 的 Events 里有违反哪一级的具体说明。PSA 是**准入时的一次性检查**，已存在的 Pod 不受影响，这是它与运行时策略的本质差别。

**面试问法**：Pod Security Admission 是怎么工作的？它和运行时安全策略有什么区别？

**答题要点**：PSA 是准入阶段的一次性检查，按命名空间标签 enforce/audit/warn 三个级别执行，级别分 privileged、baseline、restricted，不合规的 Pod 直接被拒绝创建，事件里显示违反了哪一版。它不是持续监控，已有 Pod 不受影响，所以与运行时策略（如 Cilium 的网络策略）职责不同——一个管"能不能进来"，一个管"进来之后能干什么"。

### 4.12 发布与回滚

#### 变更窗口与灰度比例

**是什么**：灰度是按比例或按人群把流量导向新版本。比例可以通过多套 Service 加权重切分实现，也可以按用户特征在应用层判断。

**为什么这样设计**：把验证新版本的爆炸半径限制在可控范围，代价是配置复杂度上升与两套版本同时运行。

**常见故障表现**：灰度比例与预期不符；按 Pod 数量灰度不等于按流量比例灰度，因为 Pod 处理的请求量不等；灰度期间两版本共享同一份数据导致互相污染。

**排查命令与判据**：

```bash
kubectl get svc -n <ns>
kubectl get endpoints <svc> -n <ns>
kubectl get pods -n <ns> --show-labels
```

判据：按 Pod 数量切分的流量比例只有在各 Pod 负载均衡时才近似等于流量比例。

**面试问法**：按 Pod 数量做灰度，为什么实际流量比例和预期对不上？

**答题要点**：Pod 数量不等于请求量，各 Pod 的负载均衡程度、连接粘性、请求处理时长都会造成实际流量偏差；精确控制需要 Service 权重或应用层分流。另外灰度期间新旧版本共享数据层时，兼容性必须双向考虑，新版本写的数据旧版本能否读回。

#### 变更的可观测性前置条件

**是什么**：变更管理要求在发布前具备回滚路径、可对比的监控指标、以及明确的成功判据。

**为什么这样设计**：变更故障的本质是"在信息不足的状态下改变了系统行为"，因此流程的价值在于提前把判断依据准备好，而不是流程本身的形式。

**常见故障表现**：发布后无法判断是否成功，因为没有基线对比；只有平均值没有分位数，尾延迟恶化被掩盖；回滚路径存在但未经验证；告警阈值基于旧版本设定导致大量误报或漏报。

**排查命令与判据**：

```bash
kubectl rollout history deployment/<dep> -n <ns>
kubectl get pods -n <ns> --show-labels
```

判据：发布前能回答三个问题才算准备充分——成功判据是什么、失败判据是什么、回滚动作是什么。

**面试问法**：一次发布失败了，你怎么判断该不该回滚？

**答题要点**：先看失败是否可由数据副作用决定——新版本若已写入不可逆的错误数据，回滚无法解决，需先做数据修复；再看失败是否只涉及代码与配置，回滚即可；最后衡量回滚本身的代价与恢复时间。判断依据应有事先约定的成功与失败判据，以及监控上的分位数与错误率指标，而不是临时观察。

#### 蓝绿、金丝雀与 GitOps

**是什么**：三种比滚动更新更精细的发布方式。**蓝绿**部署两套完整环境（蓝是当前生产、绿是新版本），验证通过后把入口切到绿，异常时切回蓝，切流是秒级的。**金丝雀**把少量流量导向新版本，观察指标后逐步扩大比例，坏版本的影响被限制在初期比例内。**GitOps**把期望状态存在 Git 仓库，由控制器持续把集群状态收敛到 Git 的内容，变更记录天然与代码变更记录合一。

**为什么这样设计**：滚动更新是单一机制，改换版本粒度较粗且新旧版本必然同时接流量。蓝绿用"双份环境 + 切入口"换取回滚速度，金丝雀用"分比例放量 + 指标观察"换取爆炸半径控制，GitOps 用"声明式单一事实源"换取变更可追溯与免凭据下发。三者可以叠加使用。

**常见故障表现**：蓝绿切流后忘记清理旧环境导致资源翻倍；金丝雀的比例按 Pod 数切分而非流量切分；GitOps 的同步机器人权限过大导致越权变更；GitOps 与 Helm 双写造成状态冲突反复覆盖。

**排查命令与判据**：

```bash
kubectl get svc -n <ns>
kubectl get endpoints <svc> -n <ns>
kubectl get pods -n <ns> --show-labels
```

判据：切流是否生效看 Service 的 selector 或端点指向哪一套环境；金丝雀比例是否准确看两侧后端数量与实际流量指标；GitOps 冲突看同步机器人的事件日志与仓库变更历史。

**面试问法**：蓝绿、金丝雀、滚动更新分别适合什么场景？GitOps 解决什么问题？

**答题要点**：滚动更新适合常规迭代，改换版本粒度较粗且新旧版本同时接流量；蓝绿适合大版本切换，用双份环境换取秒级回滚，代价是资源翻倍；金丝雀适合高风险变更，用分比例放量把爆炸半径控制住，代价是观测周期长。GitOps 把期望状态存进 Git、由控制器持续收敛，解决的是变更可追溯与凭据下发问题，不解决发布策略本身的选择。

### 4.13 分布式协调

#### leader election 与 Lease

**是什么**：leader election 让一组副本中只有一个持有 leader 身份并执行需要排他性的工作。Kubernetes 用 Lease 对象实现，记录持有者身份与租约更新时间；持有者定期续租，续租失败则其他副本可以接管。

**为什么这样设计**：把"谁能干活"从代码逻辑里抽出来交给集群协调，使副本可以水平扩展且不会重复处理。

**常见故障表现**：多个实例同时处理同一批数据导致重复扣款；leader 频繁切换导致处理中断；Lease 对象所在命名空间不对；续租逻辑的时钟漂移导致误判失主。

**排查命令与判据**：

```bash
kubectl get lease -n <ns>
kubectl describe lease <lease> -n <ns>
kubectl logs <pod> -n <ns> | grep -i leader
```

判据：Lease 的 holderIdentity 与 renewTime 显示当前持有者与最近续租时刻；renewTime 陈旧说明续租中断。

**面试问法**：leader election 是怎么实现的？lease 时间过长有什么影响？

**答题要点**：基于 Lease 对象，记录持有者身份与续租时间戳，持有者周期性续租，续租时间戳超过 leaseDuration 后其他副本认为自己可以接管并发起抢占。leaseDuration 过长会导致故障切换慢、业务长时间无主；过短则网络抖动或时钟漂移会造成频繁切换与脑裂窗口，因此取值要在切换速度与抗抖动之间权衡，并配合客户端侧的幂等设计。

#### 脑裂窗口与幂等设计

**是什么**：在 leader 判定与旧 leader 实际停止工作之间存在一个时间窗口，此时可能有新旧两个持有者同时认为自己有效。分布式系统无法完全消除该窗口，只能靠幂等与 fencing 降低其后果。

**为什么这样设计**：共识算法在网络分区下只能保证安全性与可用性之一，真实系统必须接受短暂的不一致并用业务手段兜住。

**常见故障表现**：重复扣款、重复发货；分区恢复后旧 leader 仍在写；用本地锁而非分布式锁导致多实例冲突。

**排查命令与判据**：

```bash
kubectl get lease -n <ns>
kubectl logs <pod> -n <ns> | grep -iE "leader|fenced"
```

判据：识别"重复处理"这类故障时，先确认业务操作是否幂等，以及消费端是否用去重表或唯一键约束兜底。

**面试问法**：为什么会有脑裂窗口？业务侧要怎么处理？

**答题要点**：网络分区时，旧 leader 可能仍在自己任期内继续工作，新 leader 已基于过期信息接管，判定与实际停止之间必然存在窗口。共识算法只能保证安全性与可用性之一，无法消除该窗口。业务侧必须接受短暂不一致，通过幂等操作、唯一键约束、去重表与 fencing token 让重复执行不产生重复副作用。

#### 依赖降级与超时预算

**是什么**：调用链上每一跳都应有明确的超时，并沿链路递减，保证上游的超时大于下游全部耗时之和。降级指在依赖不可用时返回可接受的降级结果而非持续等待。

**为什么这样设计**：超时是防止资源被无限占用的最后一道闸；超时预算沿链路递减是为了保证上游不会在下游已经放弃后仍在等待，从而避免请求堆积。

**常见故障表现**：单个依赖变慢导致整条链路雪崩；默认超时过长使故障放大；无降级路径导致局部故障扩散为全面故障；连接池耗尽。

**排查命令与判据**：

```bash
kubectl exec <pod> -n <ns> -- cat /etc/resolv.conf
kubectl logs <pod> -n <ns> --tail=200
kubectl get endpoints <dep> -n <ns>
```

判据：沿调用链列出每一跳的超时值，检查是否满足上游大于下游之和；检查是否存在降级开关与熔断配置。

**面试问法**：一个缓存 200ms 的服务挂了，为什么整个下单链路都不可用？

**答题要点**：因为调用方没有设置合理的超时与降级，默认超时往往远大于依赖的正常耗时，依赖变慢时请求会长时间占用连接与线程，向上堆积最终拖垮整个链路。正确做法是为每一跳设置超时并沿链路递减，保证上游超时大于下游超时之和，配合熔断与降级返回可接受结果，让局部故障不扩散为全面故障。

### 4.14 其他工作负载

#### DaemonSet、Job 与 CronJob

**是什么**：DaemonSet 保证每个符合条件的节点上运行一个 Pod，用于日志采集、监控 agent、网络插件这类必须覆盖所有节点的工作负载。Job 创建一个 Pod 完成任务后结束，用于一次性任务与数据处理。CronJob 按 cron 表达式周期性创建 Job，用于定时备份、对账、清理。

**为什么这样设计**：DaemonSet 的"每个节点一个"语义与 Deployment 的"总共几个"语义不同，前者是覆盖，后者是伸缩。Job 与 CronJob 之所以分开，是因为一次性任务与周期任务的重启策略、完成判定、并发策略都不同，混在一个控制器里会让两套语义互相妥协。

**常见故障表现**：DaemonSet 在部分节点缺失，原因是控制面节点有 `node-role.kubernetes.io/control-plane:NoSchedule` 污点而 DaemonSet 默认不调度过去；Job 一直不完成，原因是完成判定条件写错或任务本身在等待外部输入；CronJob 的调度表达式写错导致不触发；Job 并发策略不当导致同一批数据被多个 Job 同时处理。

**排查命令与判据**：

```bash
kubectl get daemonset -n <ns>
kubectl get pods -n <ns> -o wide
kubectl get jobs -n <ns>
kubectl get cronjob -n <ns>
```

判据：DaemonSet 的 `DESIRED` 与 `CURRENT` 之差就是缺失的节点数，结合节点污点判断原因；Job 的 `COMPLETIONS` 与 `DESIRED` 对比看是否卡住；CronJob 的 `SCHEDULE` 字段与 `LAST SCHEDULE` 判断表达式与触发情况。

**补充要点**：DaemonSet 覆盖全节点需要同时加 `tolerations: [{operator: Exists}]` 与 `hostNetwork: true`，后者让容器直接使用节点网络命名空间，是 node-exporter 这类 agent 的标准做法。

**面试问法**：DaemonSet 和 Deployment 有什么区别？Job 一直不完成怎么查？

**答题要点**：Deployment 管总副本数并支持伸缩，DaemonSet 保证每个符合条件的节点上有一个 Pod，用于必须全节点覆盖的 agent 部署，且默认不会调度到带控制面污点的节点，需要加 tolerations 与 hostNetwork。Job 卡住时先看 COMPLETIONS 与 DESIRED 的差值，再看 Pod 的状态与日志，确认是完成判定条件写错、任务在等待外部输入，还是镜像与依赖问题。

#### fieldRef 注入 Pod 自身信息

**是什么**：`fieldRef` 允许把 Pod 自身的元信息以环境变量形式注入容器。

```yaml
env:
- name: MY_POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: MY_POD_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: MY_NODE_NAME
  valueFrom:
    fieldRef:
      fieldPath: spec.nodeName
- name: MY_POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
```

**为什么这样设计**：容器启动时需要知道自己是谁、自己在哪个命名空间、在哪个节点、IP 是多少。这些信息在 Pod 编排完成前并不存在，只有在 Pod 创建后由 kubelet 注入。`metadata.labels['key']` 与 `metadata.annotations['key']` 也可引用，所以应用能读到路由到自己的标签。

**常见故障表现**：应用不知道自己是主还是从而写出重复数据；日志里没有 Pod 名导致多副本日志无法区分；想读自定义标签却写错 key 路径导致变量为空。

**排查命令与判据**：

```bash
kubectl exec <pod> -n <ns> -- env
kubectl get pod <pod> -n <ns> -o jsonpath='{.metadata.labels}'
```

判据：`env` 输出的变量值为空说明 fieldPath 写错或对应字段为空；与 `describe pod` 的 Labels 行比对可确认标签路径是否正确。

**面试问法**：怎么让容器知道自己运行的 Pod 名字和节点？

**答题要点**：用 `valueFrom.fieldRef.fieldPath` 注入，可用的路径包括 `metadata.name`、`metadata.namespace`、`metadata.uid`、`metadata.labels['key']`、`metadata.annotations['key']`、`spec.nodeName`、`status.hostIP`、`status.podIP`、`status.podIPs`。这个机制是 StatefulSet 实现"知道自己是谁"的基础，MySQL 集群靠它判断自己该是主库还是从库。

### 4.15 排障方法论

这一节是整套知识里最直接提升实战效率的部分。前面的知识点回答"某个机制是什么"，这一节回答"面对一个故障，按什么顺序查"。排障能力的分水岭不在命令熟练度，而在能不能在几步之内把问题定位到正确的层。

#### 从现象到分层定位

**是什么**：Kubernetes 排障的关键不是记住命令，而是知道问题在哪一层。标准分层如下：

```
第0层：用户视角     访问服务 → 通吗？返回什么？
   ↓
第1层：Service      有 Endpoints 吗？selector 对吗？
   ↓
第2层：Pod 状态     Running? Ready? Pending? CrashLoop?
   ↓
第3层：容器内       能 exec 进去吗？进程在吗？监听端口吗？
   ↓
第4层：节点         节点资源够吗？网络通吗？磁盘满吗？
   ↓
第5层：控制面       调度器/kubelet/apiserver 有异常吗？
```

**为什么这样设计**：自上而下排查的价值在于**每一层都能证伪下层的假设**。第 0 层不通可能只是 Service 没端点；第 1 层端点正常但不通才轮到网络；第 2 层状态不对就不用往下看容器内部。跳过层次直接进容器 exec，等于在错误的空间里找答案。

**常见故障表现**：一上来就 `kubectl get pods` 然后逐个 exec 试命令；在容器里找不到问题后回头怀疑网络；把 DNS 问题当网络问题查；把节点磁盘满当成应用问题。

**排查命令与判据**：

```bash
kubectl get pods -o wide
kubectl get svc <svc> -n <ns>
kubectl get endpoints <svc> -n <ns>
```

判据：每一层都有一个明确的"通过"标志——第 0 层返回成功、第 1 层端点非空、第 2 层 READY 为 1/1、第 3 层进程在监听端口。哪一层的标志不成立，故障就在那一层或它上面。

**面试问法**：拿到一个"服务不通"的工单，你的排查顺序是什么？

**答题要点**：按五层自上而下。用户视角确认现象是超时还是拒绝；Service 层看端点是否非空、selector 是否匹配；Pod 层看状态是 Pending、CrashLoop 还是 NotReady；容器层确认进程与端口；节点层看资源与网络；最后才看控制面。关键是每层都有明确的通过标志，标志不成立的那一层就是故障所在，避免在错误的空间里试命令。

#### 按 Pod 状态分支的标准流程

**是什么**：Pod 状态决定后续动作，是排障的分诊点。

- **Pending**：`kubectl describe pod <pod>` 看 Events 段的 `FailedScheduling` 具体原因。
- **CrashLoopBackOff / OOMKilled**：`kubectl logs <pod> --previous` 取上次退出的日志，`kubectl describe pod <pod>` 看 `Last State` 的 `Reason`、`Exit Code` 与 `Limit`。
- **Running 但 NotReady**：`kubectl describe pod <pod>` 看 readiness 探针段，或在容器内直接访问健康检查端点。
- **ContainerCreating 卡住**：`kubectl describe pod <pod>` 看 Events，`FailedMount` 是存储问题，`FailedCreatePodSandBox` 是 CNI 或网络问题（节点级问题）。
- **Service 不通**：按 Service 层四步走，端点、selector、Pod IP 直连、Service VIP 对比。

**为什么这样设计**：不同状态对应完全不同的根因空间，用状态做第一层分流能把搜索空间压缩一个数量级。Exit code 的取值把"CrashLoopBackOff"这一大类再拆成"内存""探针""应用自身"三条互斥路径。

**常见故障表现**：把 ContainerCreating 当镜像问题查（实际可能是存储挂载失败）；把 Pending 当应用问题查（实际调度还没发生）；NotReady 时去改代码（实际是探针配置问题）。

**排查命令与判据**：

```bash
kubectl describe pod <pod> -n <ns>
kubectl logs <pod> -n <ns> --previous
```

判据：`describe` 的 Events 段给出控制面给出的失败原因，`Last State` 给出容器自己给出的死因，两者结合才能定性。

**面试问法**：Pod 有几种常见状态，各自先看什么？

**答题要点**：Pending 先看 Events 的 FailedScheduling 原因；CrashLoopBackOff 与 OOMKilled 先看 lastState 的 exit code 与 reason，再用 logs --previous 取崩溃前日志；Running 但 NotReady 看 readiness 探针与容器内健康端点；ContainerCreating 卡住看 Events，FailedMount 是存储、FailedCreatePodSandBox 是 CNI；Service 不通从端点与 selector 开始查。

#### 退出码的完整对照

**是什么**：退出码是判断死因最精确的机器可读信号。完整对照如下：

| 退出码 | 含义 | 排查方向 |
| --- | --- | --- |
| 0 | 正常退出 | 任务型容器（Job）完成 |
| 1 | 应用通用错误 | 看日志 |
| 2 | 命令行用法错误 | 启动参数 |
| 126 | 命令无法执行 | 权限或格式问题 |
| 127 | 命令找不到 | 镜像里没有该命令，或 PATH 问题 |
| 137 | SIGKILL（128+9） | OOMKilled 或 liveness 失败被强杀 |
| 139 | SIGSEGV（128+11） | 段错误 |
| 143 | SIGTERM（128+15） | 正常终止，滚动更新或删除 |

**为什么这样设计**：退出码把死因从日志文本里独立出来，成为可被脚本判定的信号。137 是最高频的故障码，必须区分是 OOM 还是 liveness。

**排查命令与判据**：

```bash
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[0].lastState.terminated.reason}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode}'
```

判据：reason 与 exit code 必须成对读。OOMKilled 配 137；liveness 失败与驱逐配 143；应用自身异常配 1。

**面试问法**：137 为什么最高频？怎么区分它是 OOM 还是探针？

**答题要点**：137 是 128+9 即 SIGKILL，容器内最常见原因是触及内存 cgroup 上限被 OOM killer 杀掉，其次是 liveness 探针失败被 kubelet 强杀。区分方法是读 `lastState.terminated.reason`：OOMKilled 说明是内存限额，Error 说明是别的强杀来源，再结合 Events 里有没有 "Liveness probe failed" 定论。

#### 节点的四个 Condition

**是什么**：`kubectl describe node` 的 Conditions 段给出四个决定节点能否接新 Pod 的条件。

| Condition | 为 True 时的动作 |
| --- | --- |
| `Ready` | 节点不可用时 Pod 会被驱逐（宽限期后） |
| `MemoryPressure` | kubelet 主动驱逐 Pod，按 QoS 顺序 |
| `DiskPressure` | 节点磁盘满，通常导致镜像拉取失败与容器写入失败 |
| `PIDPressure` | 进程数接近上限 |

**为什么这样设计**：这四个条件是节点健康度与资源压力的标准信号，由 kubelet 持续上报并驱动控制面动作。它们让"Pod 莫名消失"这类现象有了确定的解释路径。

**常见故障表现**：Pod 莫名消失且没有人为操作，根因是 MemoryPressure 触发的驱逐；节点磁盘满导致新 Pod 拉镜像失败；节点 NotReady 后 Pod 被批量驱逐。

**排查命令与判据**：

```bash
kubectl describe node <node>
kubectl get events --field-selector reason=Evicted
```

判据：Conditions 段每行的 `Status` 与 `Reason`（如 `KubeletHasSufficientMemory`）；被驱逐的 Pod 记录在 Events 里，reason 为 Evicted。

**面试问法**：Pod 突然消失了，怎么判断是被驱逐还是被删了？

**答题要点**：先 `kubectl get events --field-selector reason=Evicted` 找驱逐记录，驱逐消息里会写明是哪个 Condition 触发的。再 `kubectl describe node` 看四个 Condition 的 Status 与 Reason：MemoryPressure 触发的是按 QoS 顺序的驱逐，DiskPressure 通常伴随镜像拉取失败，Ready 为 False 会导致节点上 Pod 在宽限期后被驱逐。没有任何 Evicted 事件则更可能是人为删除或节点失联。

#### 常见故障模式速查

**是什么**：把高频现象与根因、第一条命令固定成对照表，缩短从现象到第一动作的延迟。

| 现象 | 最可能原因 | 第一条命令 |
| --- | --- | --- |
| Pod 一直 Pending | 资源不足、taint、亲和性、PVC | `kubectl describe pod` 看 Events |
| CrashLoopBackOff | 应用崩溃、缺配置、依赖不可用 | `kubectl logs --previous` |
| OOMKilled | 内存 limit 太小或存在泄漏 | `kubectl describe pod` 看 Last State |
| ImagePullBackOff | 镜像名错、私库认证、网络 | `kubectl describe pod` 看 Events |
| Running 但 NotReady | readiness 探针失败 | `kubectl describe pod` 看 Readiness |
| Service 无 Endpoints | selector 不匹配或 Pod 不 Ready | `kubectl get endpointslice` |
| 节点 NotReady | 节点宕机、网络断、kubelet 挂 | `kubectl describe node` |
| Pod 突然消失 | MemoryPressure 驱逐或节点故障 | `kubectl get events --field-selector reason=Evicted` |
| 访问超时但 Pod 正常 | kube-proxy 规则或 CNI 问题 | 对比 Pod IP 与 Service IP |
| 部署成功但没生效 | 改错了 context 或 namespace | `kubectl config current-context` |

**为什么这样设计**：排障失败最常见的原因不是不会查，而是不知道该先查哪条命令。这张表的作用是把"现象到第一条命令"这一步变成肌肉记忆，把有限的注意力留给真正的推理。

**常见故障表现**：最后一行是最贵的错误——把资源部署到了错误的集群或命名空间，排查半天发现东西根本没在查的那个地方。所以 `kubectl config current-context` 应该是每次操作前的肌肉记忆。

**面试问法**：Service 无 Endpoints 和 Pod 一直 Pending，第一条命令分别是什么？

**答题要点**：Service 无 Endpoints 先 `kubectl get endpointslice` 看后端列表，为空则去比对 Service 的 selector 与 Pod 的 labels，或看 Pod 是否 Ready；Pod 一直 Pending 先 `kubectl describe pod` 看 Events 里的 FailedScheduling 原因，再按资源不足、污点未容忍、亲和性不匹配、PVC 未绑定逐项排除。另外要强调任何操作前先确认 current-context，避免排查错集群。

---

## 第五部分：通关标准

| 项目 | 要求 |
| --- | --- |
| 单关得分 | 满分 100：诊断正确 40 + 修复生效 30 + 未被红鲱鱼误导 15 + 时间奖励 15 |
| 时间奖励 | 按 SLA 剩余比例折算，SLA 截止时间为每关单独设定（15-60 分钟不等） |
| 通关条件 | 每关 checks 全部通过即视为该关完成，得分累计影响总评 |
| 解锁关系 | 默认线性解锁；Act 1 全部完成后开放 Act 2，以此类推 |
| 提示成本 | tier 1 不扣分，tier 2 扣 5 分，tier 3 扣 10 分 |

---

## 第六部分：与相关文档的关系

- **系统学习路线图**（从入口到精通的完整知识地图，含集群搭建、存储进阶、弹性进阶、服务网格、Operator、DRA 等本文件未展开的主题）：`docs/ROADMAP.md`
- 关卡字段定义、checks 与 hints 与 scoring 的具体规则、编写新关卡的步骤：`levels/README.md`
- 参考关卡（完整可玩样例）：`levels/L01-example.yaml`
- 参考关卡的导师解答（诊断命令序列、每步应观察到什么、推理与修复）：`levels/L01-solution.md`
- 面试专项复习（考点清单、答题框架、自测题与场景题）：`docs/INTERVIEW-GUIDE.md`
- 现场排障自查清单（症状到原因到判据到下一步）：`docs/CHECKLIST.md`

---

## 4.16 主机与系统

这一节回答"机器本身出了什么问题"。它的核心判断力在于**把资源类原因与其它原因分开**——因为"服务慢"的第一嫌疑永远是资源，而资源只有 CPU、内存、磁盘、句柄、进程数这几种，排除它们只要两分钟。

#### load average 与它的三个数

**是什么**：load average 是最近 1/5/15 分钟的**可运行任务平均数**——处于运行态或不可中断睡眠态的任务数除以采样周期。它统计的是"有多少任务在等调度"，不是 CPU 使用率。

**为什么这样设计**：CPU 使用率低而 load 高，只可能有一个解释——任务在等**别的东西**。这个区分是 Linux 排障的第一道分岔：load 高 + CPU 满是算力问题，load 高 + CPU 空闲是 IO、锁或下游等待。把两者混为一谈，会把一台 IO 饱和的机器送去扩容 CPU。

**常见故障表现**：看到 load 12 就去加 CPU，结果 IO wait 依然是 95%；用 load 判断"机器是否繁忙"，忽略了它统计的是队列长度。

**排查路径与判据**：

```bash
uptime / cat /proc/loadavg   # 三个数与 CPU 核数比
vmstat 1 3                   # r（运行队列）与 wa（IO 等待）分开看
iostat -x 1 2                # %util（设备繁忙）与 await（平均等待）
```

判据：`r` 大 `wa` 小 = CPU 瓶颈；`r` 小 `wa` 大 = IO 瓶颈；`%util` 近 100 且 `await` 很大 = 磁盘真的扛不住。

#### 文件描述符的两级上限

**是什么**：进程级 `ulimit -n`（shell 启动进程时定下）与系统级 `fs.file-max`（整机 fd 总数）。两者独立生效，进程级先撞上。

**为什么这样设计**：系统级防止一台机器的 fd 被单个失控进程吃光；进程级防止一个进程把系统配额抢光。真实事故里最常见的是第三种：启动脚本里写死了 `ulimit -n 4096`，跑了半年没事，直到某条请求路径开始持有大量 fd。

**常见故障表现**：报 Too many open files，但系统级还剩几十万空闲——因为撞的是进程级；调大 `fs.file-max` 完全无效。

**排查路径与判据**：

```bash
cat /proc/sys/fs/file-nr        # 已分配 / 空闲 / 系统上限
ulimit -n                       # 当前进程的进程级上限
ls /proc/<pid>/fd | wc -l       # 某个进程实际持有多少
```

判据：第一个数离第三个还远 = 系统没满，是进程自己的 ulimit 到了。

#### OOM killer 杀的是谁

**是什么**：物理内存不足时内核挑一个进程杀掉，主要依据是"占用内存最多"，按 `oom_score_adj` 微调。

**为什么这样设计**：内核必须在几毫秒内决策，否则会触发 swap 风暴甚至 panic。但"占用最多"不等于"该被杀"——一个正常的大内存进程和一个泄漏的进程，后果完全不同。

**常见故障表现**：被杀的进程换一个又死一个；加内存后从两小时崩一次变成四小时崩一次。

**排查路径与判据**：

```bash
dmesg -T | grep -i 'killed process'
free -m            # 看 available，不是 free
vmstat 1 3         # si/so 非零说明早就在换页
```

判据：被杀进程的内存曲线是不是**单调上升**——是就是泄漏，加内存没用。

## 4.17 网络与接入

这一节的核心是一组**方向相反但症状相似**的区分：502 与 504、拒绝与超时、慢与断。分错方向是真实事故里最贵的错误。

#### 502 与 504 的分层

**是什么**：502 是上游**回了**一个错（连接被拒、协议不匹配、进程崩了）；504 是上游**没回**（处理超时、队列打满、后端假死）。

**为什么这样设计**：网关能返回 502，说明它成功连接到了上游，是应答有问题；返回 504 说明连接建立或等待应答的过程中超时了。方向因此相反：502 往上游的**进程与协议**查，504 往上游的**耗时与队列**查。

**常见故障表现**：按 502 的方向去查 504 的故障，一路查到进程头上而找不到答案。

**排查路径与判据**：

```bash
curl -v <url>       # 状态码 + 错误原文（refused / timed out）
nc -zv <host> <port>
```

#### 拒绝与超时

**是什么**：refused 是 SYN 到了对端、内核回了 RST——主机在、网络通，但端口没有进程监听。timeout 是 SYN 发出后收不到任何回应——包被丢了。

**为什么这样设计**：TCP 的三次握手让这个区别变得可判定。refused 是**应用层问题**（服务没起、端口写错），timeout 是**网络层问题**（安全组、中间设备）。

**常见故障表现**：客户端看到 timeout、服务端日志里是 refused——说明有中间设备替服务端回了 RST。

**排查路径与判据**：`curl -v` 的退出码（7 是 refused、28 是 timeout）；`ss -ltnp` 看有没有人在监听。

#### 证书与时钟

**是什么**：证书的 notBefore / notAfter 与本机时间共同决定握手是否成功。

**为什么这样设计**：不同客户端把同一个根因翻译成不同的话——浏览器说"连接不安全"，curl 说 certificate has expired，Java 说 PKIX path building failed。要拿到真相得直接问服务端。

**常见故障表现**：证书明明还有一个月才到期却报过期——本机时钟漂移了。

**排查路径与判据**：

```bash
openssl s_client -connect <host>:443 -servername <host>
date                              # 与 notBefore/notAfter 对比
```

## 4.18 数据库与缓存

#### 行锁属于事务

**是什么**：InnoDB 的行锁加在事务上，事务不提交锁就不放。

**为什么这样设计**：锁的持有期与事务绑定，这是原子性与隔离性的实现基础。代价是长事务把锁的持有时间拉长到不可控，而**等待锁的时间不计入语句执行时间**，所以慢查询日志看不到它们。

**常见故障表现**：慢查询日志是空的，但接口大面积超时；数据库 CPU 只有个位数。

**排查路径与判据**：

```sql
SHOW FULL PROCESSLIST;         -- Time 与 State
SHOW ENGINE INNODB STATUS;      -- 谁持锁、谁等锁
SHOW GLOBAL STATUS;             -- Innodb_row_lock_waits
```

判据：CPU 空闲 + 慢查询日志为空 = 锁等待。

#### KILL 与 KILL QUERY

**是什么**：`KILL <id>` 断开连接、事务回滚、**锁被释放**；`KILL QUERY <id>` 只取消语句、**事务还开着、锁还在**。

**为什么这样设计**：这是这一类故障里最容易自我欺骗的地方——只取消语句后现象上"不卡了"，但下一次访问同一批数据照样排队。

**常见故障表现**：做了 KILL QUERY 就宣布恢复，十几分钟后二次告警。

#### 慢查询与执行计划

**是什么**：EXPLAIN 的 type 列描述访问类型，ALL 是全表扫描。

**为什么这样设计**：type=ALL 时扫描量与表大小成正比而不是与结果集成正比。SQL 慢的第一判据不是"有没有加索引"，而是"走的哪条路径"。

**常见故障表现**：加了索引、key 列有值，但 type=index（全索引扫描）一样慢。

**排查路径与判据**：`EXPLAIN` 先看 type，再看 possible_keys / key，最后看 rows。

#### Redis 大 key 与内存淘汰

**是什么**：大 key（value 很大或集合元素很多）阻塞单线程的事件循环；内存到 maxmemory 时按淘汰策略踢 key。

**为什么这样设计**：Redis 单线程是它简单高效的前提，代价是一个慢命令就是全实例停顿。而淘汰不是内存优化，是把缓存命中率问题**转移给数据库**。

**常见故障表现**：Redis 内存打满，evicted_keys 在涨，同时数据库连接数暴涨——缓存击穿。

**排查路径与判据**：`SLOWLOG GET 10`、`--bigkeys`、`MEMORY USAGE`、`INFO memory` 与 `INFO stats`。

## 4.19 消息与中间件

#### 消费滞后：大不等于有问题

**是什么**：LAG = LOG-END-OFFSET − CURRENT-OFFSET。稳态下它常常是非零的。

**为什么这样设计**：关键在**趋势**而不是绝对值——CURRENT-OFFSET 还在涨说明消费者活着只是慢；停住不动才是故障。单次快照无法区分两者。

**常见故障表现**：看到 LAG 30 万就扩容，或者反过来把卡死的消费者当成"只是慢"。

#### 重平衡风暴

**是什么**：成员或分区变化触发 rebalance，期间消费者暂停消费。频繁 rebalance 会让消息反复"停下—重新分配—再停"。

**为什么这样设计**：rebalance 期间必须停止拉取以免重复处理，所以代价直接体现在吞吐上。根因通常是**单条消息处理耗时超过了心跳超时**。

**常见故障表现**：消费者进程活着、LAG 却长期不收敛、offset 反复回退。

#### 至少一次与幂等

**是什么**：offset 的提交与业务处理不是原子的，中间崩溃就会重复消费。

**为什么这样设计**：要"恰好一次"需要分布式事务，跨库做不到。所以通行做法是接受至少一次，把幂等做在业务侧。

**常见故障表现**：下游出现重复的订单数据，只在消费者重启后出现。

#### 反压链

**是什么**：生产快于消费 → 积压 → 消费者加速追赶 → 写库压力同步放大 → 数据库被打垮。

**为什么这样设计**：这是变更与故障扩散的典型形态——本来只是队列积压（可容忍），变成了数据库连接池打满（不可容忍）。

**常见故障表现**：只盯着数据库看，以为是数据库的问题；根因在队列而数据库是被反压拖垮的。

## 4.20 运行时与性能

#### GC 频率要看差值

**是什么**：jstat 的 YGC/FGC 是**累计值**，单次采样看不出频率。

**为什么这样设计**：累计值容易造成两个方向的误判——把"累计 134 秒"当成"现在很频繁"，或者看到 FGC=37 就觉得没问题（如果机器才启动 5 分钟）。绝对值要结合运行时长看，频率要靠差值看。

**常见故障表现**：用单次 jstat 判断 GC 频率。

#### 堆内堆外要分开

**是什么**：堆内受 -Xmx 控制由 GC 管理；堆外（Metaspace、DirectByteBuffer、线程栈、CodeCache）不受 -Xmx 限制。

**为什么这样设计**：堆外内存无法被 GC 强制回收（DirectByteBuffer 要等引用释放），所以它不受堆的限制。于是会出现"堆很空但进程 RSS 一直涨"。

**常见故障表现**：容器被 OOMKilled 但应用日志里没有任何 OOM；加 -Xmx 完全无效。

#### 线程池打满与死锁

**是什么**：线程池打满时新任务排队等待；死锁是多个线程互相持有对方要的锁。

**为什么这样设计**：线程池通常不是"线程不够"，而是"线程被慢操作占住了"——加线程只会让更多线程一起等同一个慢依赖，把下游也压垮。死锁则不同：它在栈上是**可判定**的，jstack 直接给出环。

**常见故障表现**：RT 飙升但 CPU 下降（两种可能，要靠 jstack 分）；CPU 归零就断言死锁。

#### 指标全绿但接口变慢

**是什么**：CPU、内存、GC、连接池、线程数全部正常，接口却慢了——因为慢在下游。

**为什么这样设计**：这类故障没有任何本地的异常指标可看，只能靠**分段耗时**定位。而且重试会把下游的劣化放大数倍（下游 2ms → 300ms，重试 3 次 = 900ms）。

**常见故障表现**：所有指标正常，用户在投诉。

## 4.21 发布与变更

前面几幕的故障是"系统自己变坏了"。这一幕是**"人做了一件事，系统跟着变坏了"**。排查路径因此不同：现象 → 定位到组件 → **定位到是哪次变更** → 判断该不该回滚。

#### 配置漂移

**是什么**：同一个服务的不同实例上生效的配置不一致。

**为什么这样设计**：声明式系统的全部价值在于"所有实例都应该是配置 X"这个期望被持续保证。漂移比看起来危险——错误率通常很低（1% 甚至 0.1%），扩容或重启时会突然放大或消失，**故障看起来自己好了，根子还在**。

**常见故障表现**：只有一部分请求出错、比例稳定（与实例数吻合）；误以为 revision 相同就配置相同。

**排查路径与判据**：`deployctl status` 看 **config_hash**（不是 revision）→ `diff` 找差异项 → 追问这次差异怎么绕过发布系统的。

#### 依赖版本冲突

**是什么**：依赖树里同一个 artifact 出现多个版本，实际生效的由依赖调解规则决定。

**为什么这样设计**：版本冲突不报错、编译照过、启动照过，只在运行到那段代码时才出问题。而且它常常**跟着无关的变更出现**——有人升级了一个看起来无关的库，传递依赖顺带把另一个也升了。

**常见故障表现**：报错是解码异常不是业务异常；升级的库与报错的模块无关。

**排查路径与判据**：`mvn dependency:tree -Dincludes=<artifact>` 看同一个 artifact 有几个版本。

#### 灰度的前提是向后兼容

**是什么**：灰度让一部分流量走新版本，所以要求新旧两版能同时正确处理同一份数据。

**为什么这样设计**：写新读旧、读新写旧、字段语义变了——第三种最危险，因为两版都能解析但算出来的结果不一样，不报错。

**常见故障表现**：错误只出现在灰度那批实例上；灰度比例提高时错误率同步上升。

**排查路径与判据**：`deployctl canary` 对比 canary 与 baseline 的错误率；`deployctl status` 确认两个 revision 同时在跑。

#### 回滚的边界

**是什么**：应用回滚把代码换回旧版本，但**数据层的变更通常不在回滚范围内**。

**为什么这样设计**：所以回滚后可能出现"旧代码面对新数据"——这叫次生故障，比原故障更难解释，因为"我们回滚过了"这个动作本身成了新的怀疑对象。

**常见故障表现**：已经回滚了，错误还在而且类型变了；错误变成解码异常。

**排查路径与判据**：`deployctl history` 看回滚记录 → 对比运行时依赖版本与配置声明的版本 → 确认这次发布有没有做 schema 迁移。

#### 变更的放大效应

**是什么**：单实例连接池 50、十实例就是 500；发布让所有实例**同时**重建连接，下游瞬间要承接 500 条新连接。

**为什么这样设计**：单实例的合理配置，在集群规模下会变成攻击流量。之所以同时重建，是因为 max-lifetime 是固定值且实例启动时间接近。

**常见故障表现**：下游连接数在发布瞬间打满并剧烈波动，而下游自己没变慢。

**排查路径与判据**：算总账（实例数 × 池大小 vs 下游 max_connections）；看连接数曲线是"瞬间跳上去"还是"慢慢涨上去"。
