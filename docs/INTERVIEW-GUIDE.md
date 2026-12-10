# Kubernetes 面试复习指南

本指南面向两类使用场景：面试前按考点复习，以及在真实工作中遇到故障时快速回忆排查路径。

配套材料：`docs/CURRICULUM.md` 是完整的知识体系（每个知识点的机制、故障表现与判据），本文件是压缩后的答题训练。`docs/CHECKLIST.md` 是现场可直接照着做的排障清单。

## 怎么用这份文档

**先背框架，再补细节。** 每个考点的"标准答题框架"给出四段固定结构：先讲机制，再讲故障表现，再讲排查路径，最后讲预防手段。面试时按这个顺序答，结构感强，不会遗漏。

**自测题要出声答。** 每道题给的是完整答案要点，不是一句话关键词。合上文档口头讲一遍，讲不出来的部分回去重读对应考点。

**场景题按时间轴答。** 场景题考的是排障顺序，不是知识广度。答的时候每一步都要说清楚"看什么、据此排除什么"。

---

## 第一部分：高频考点清单

按主题分组，标注优先级。P3 表示面试必问且要求完整作答，P2 表示常见追问，P1 表示了解即可。

### 1. 对象模型

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| Pod 与容器的边界，共享网络与存储 | P3 | L01 |
| Deployment、ReplicaSet、Pod 的职责分工 | P3 | L01 |
| 为什么不能直接修改 Pod | P3 | L01 |
| Namespace 提供什么隔离，够不够用 | P2 | L02 |
| Label 与 Selector 的匹配语义 | P3 | L03 |
| Service 与 Deployment 解耦的代价 | P3 | L05 |

### 2. 生命周期与状态

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| Pod phase 与容器状态是两个维度 | P3 | L01 |
| CrashLoopBackOff 的退避机制 | P3 | L01 |
| exit code 编码表：0 / 1 / 137 / 143 | P3 | L01 |
| Pending 的三类原因 | P3 | L02 |
| liveness 与 readiness 的差别 | P3 | L07 |
| ImagePullBackOff 与 CrashLoopBackOff 的区别 | P3 | L01 |

### 3. 网络与 DNS

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| ClusterIP、kube-proxy 与端点规则 | P3 | L05 |
| Service 存在不等于有后端 | P3 | L05 |
| Endpoints 与 EndpointSlice 的关系 | P2 | L05 |
| search 域与 ndots 造成的解析顺序问题 | P3 | L04 |

### 4. 配置

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| ConfigMap 与 Secret 的边界，Secret 并不加密 | P2 | L06 |
| env 注入与 volume 挂载的同步差异 | P3 | L06 |
| 改了 ConfigMap 为什么应用不生效 | P3 | L06 |
| Secret 用 env 注入的泄露风险 | P2 | L06 |

### 5. 调度

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| 调度流程：过滤与打分 | P3 | L02 |
| Pending 的排查顺序 | P3 | L02 |
| taint 与 toleration，NoSchedule 与 NoExecute | P2 | L09 |
| affinity 与反亲和 | P3 | L09 |
| 副本为什么不自动分散，故障域 | P3 | L09 |
| ResourceQuota 与 LimitRange | P2 | L02 |

### 6. 资源与 QoS

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| requests 与 limits 的职责划分 | P3 | L08 |
| QoS 三档与抢占顺序 | P3 | L08 |
| OOMKilled 与 cgroup，与节点内存无关 | P3 | L08 |
| JVM 堆上限与容器 limit 的关系 | P2 | L08 |

### 7. 弹性

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| HPA 原理与 metrics-server | P3 | L10 |
| PDB 只管自愿中断 | P3 | L10 |
| autoscaler 缩容卡住的原因 | P2 | L10 |

### 8. 可用性

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| 滚动更新中流量怎么切 | P3 | L11 |
| 回滚能解决什么，不能解决什么 | P3 | L11 |
| 灰度比例与 Pod 数量的差别 | P2 | L11 |

### 9. 存储

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| PVC 与 StorageClass，绑定失败的原因 | P2 | L12 |
| StatefulSet 的稳定标识与卷绑定 | P3 | L12 |
| StatefulSet 与 Deployment 的区别 | P3 | L12 |

### 10. 可观测性

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| describe 的字段读法，事件倒序 | P3 | L01 |
| 事件保留时长与取证时机 | P3 | L01、L02 |
| logs 的当前实例与 --previous | P3 | L01 |

### 11. 安全

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| ServiceAccount 与 RBAC，Pod 如何调 API | P2 | L12 |

### 12. 发布与回滚

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| 发布前必须准备的三件事 | P2 | L11 |
| 判断是否回滚的决策依据 | P2 | L11 |

### 13. 分布式协调

| 考点 | 优先级 | 对应关卡 |
| --- | --- | --- |
| leader election 与 Lease 的实现 | P3 | L12 |
| 脑裂窗口为什么消不掉 | P3 | L12 |
| 超时预算与降级，依赖故障放大 | P3 | L12 |

---

## 第二部分：标准答题框架

四段结构：机制 → 故障表现 → 排查路径 → 预防手段。每段说清楚，不要停在名词。

### 框架 A：状态与判读类

**第一段 机制**：说明这个状态由谁产生、依据什么规则、目的是什么。
**第二段 故障表现**：说明它长什么样，会带来哪些连带现象。
**第三段 排查路径**：给出具体的下钻顺序，每一步说明看什么字段。
**第四段 预防手段**：说明怎么在设计阶段避免这类故障。

### 框架 B：原理与机制类

**第一段 机制**：它解决什么问题，怎么工作的，核心数据结构或流程。
**第二段 不这样设计会怎样**：说明设计约束的来源，这是区分背答案与真懂的分界。
**第三段 边界与例外**：什么时候这个机制不成立。
**第四段 实际用法**：在真实场景中怎么用、怎么查。

### 框架 C：故障处置类

**第一段 定位**：现象是什么，先做哪一步排除。
**第二段 归因**：根因是什么，凭什么证据。
**第三段 修复**：动作是什么，为什么这个动作能切断因果链。
**第四段 复发防护**：怎么避免下次再犯。

下面用三个最高频的考点示范完整写法。

### 示范 1：CrashLoopBackOff（框架 A）

**机制**：CrashLoopBackOff 不是错误码，是 kubelet 的一种行为描述。容器退出后 kubelet 按重启策略（Deployment 默认 Always）重新拉起，若起来后立刻退出就再拉起。为了不让一个持续失败的容器打满节点 CPU 与日志系统，kubelet 把重启间隔按指数退避拉长，典型 10 秒、20 秒、40 秒、80 秒，上限 5 分钟。处在拉长间隔期间的 Pod 就显示为 CrashLoopBackOff。它的语义是"容器已经反复启动失败很多次"，根因在更早的一步。

**故障表现**：Pod 长期处于该状态但 Deployment 的期望副本数是满足的；RESTARTS 列持续增长；AGE 明显小于 Deployment 的发布时间；节点 CPU 与日志量异常。

**排查路径**：第一步 `kubectl get pods -o wide` 确认范围是全部副本还是单个副本，以及 RESTARTS 与 AGE，判断故障是模板级还是副本级。第二步 `kubectl describe pod` 读 `status.lastState.terminated` 的 exit code 与 reason，用这一对字段把故障大类砍掉一半以上。第三步 `kubectl logs` 取当前实例日志，必要时加 `--previous` 取上一个实例。第四步对照 `kubectl get deployment -o yaml` 的 `spec.template.spec.containers[0].env`，确认应用自述的原因在模板里是否成立。

**预防手段**：把必需配置集中到 ConfigMap 并在 Deployment 中以固定方式引用，避免流水线覆盖 env 段；对启动期依赖做显式检查与清晰的失败信息；为关键 Deployment 配置 liveness 与 readiness 探针并设好 initialDelaySeconds，避免慢启动被误杀。

### 示范 2：requests 与 limits（框架 B）

**机制**：requests 是调度阶段为 Pod 预留的资源量，也是调度器判定能否放入该节点的基准；limits 是运行时的上限，CPU 超限被节流，内存超限被内核 OOM killer 杀掉。两者通过 QoS 影响节点紧张时的驱逐顺序。

**不这样设计会怎样**：如果只有上限没有预留，多个 Pod 会同时被调度进同一节点并各自吃满上限，节点被超卖后谁先被杀不确定，重要业务可能被随机误杀。如果只有预留没有上限，单个 Pod 可以吃光节点资源，邻居被拖垮且无法追责。

**边界与例外**：CPU 超限表现为节流而不会杀掉进程，因此 CPU limit 偏紧的表现是延迟升高而不是容器退出；内存超限才会直接杀进程。init 容器的 requests 参与调度但 limits 的语义不同。

**实际用法**：核心服务把 request 与 limit 设成相等得到 Guaranteed QoS，普通服务用 Burstable 并按压测峰值设 limit；JVM 运行时让堆上限小于容器 limit，为堆外内存与线程栈留出空间，否则会在 JVM 认为堆还够时被 cgroup 直接杀掉。

### 示范 3：PDB（框架 C）

**定位**：现象是节点维护时业务 Pod 被驱逐导致订单失败。先确认中断是自愿的还是非自愿——`kubectl get pdb -n <ns>` 看 `DisruptionsAllowed`，为 0 说明自愿中断被 PDB 拦住；非自愿中断不受 PDB 保护，问题不在 PDB 配置。

**归因**：如果是 node drain 场景，PDB 的 `minAvailable` 或 `maxUnavailable` 设置过严，允许驱逐数为 0，eviction 请求被拒。如果是节点直接失联，属于非自愿中断，PDB 不参与，应该从节点容灾与副本分散角度处理。

**修复**：调整 PDB 的 minAvailable，让可驱逐数与实际维护节奏匹配；或临时删除 PDB 完成维护后重建。修复的同时检查副本是否跨节点分散，因为 PDB 只管数量下限，不管分布。

**复发防护**：把 PDB 的设置纳入节点变更模板，确保 PDB 与副本数、单节点容量共同设计；用 `DisruptionsAllowed` 作为日常巡检项，在它为 0 且需要维护时提前告警。

---

## 第三部分：自测题（20 题）

题目后给出完整答案要点，用于口头复述。合上文档先答，再对照。

### 第 1 题：Pod 和容器是什么关系？为什么一个 Pod 里可以放多个容器？

**答案要点**：Pod 是 Kubernetes 里最小的调度单位，设计为一个或多个容器的包装；Pod 内的容器共享同一个网络命名空间与同一批存储卷，因此容器之间可以用 localhost 通信。Pod 是网络与存储的边界，也是 Service 选择器与故障域划分的基本单位。多容器的典型场景是 Sidecar 模式，服务网格代理、日志采集器与业务容器放在一起。收益是本地进程间通信取代跨 Pod 网络调用，延迟从毫秒级降到微秒级，且共享卷无需远程存储。代价是容器之间没有资源隔离，任一容器失败都会触发整个 Pod 重建，因此共享 Pod 的容器必须能容忍彼此重启，且需要谨慎分配资源配额。

### 第 2 题：Deployment、ReplicaSet、Pod 的关系是什么？为什么不能直接改 Pod？

**答案要点**：Deployment 不运行代码，它声明期望副本数并通过 ReplicaSet 保证副本数满足，同时通过滚动更新把旧版本 Pod 替换成新版本。ReplicaSet 负责 Pod 的创建与删除。责任边界是容器负责跑起来并且别挂，ReplicaSet 负责有几个，Deployment 负责是哪个版本。不能直接改 Pod 的原因有三层：一是 Pod spec 创建后基本不可变；二是删掉 Pod 之后 ReplicaSet 会按模板重新创建还是错的 Pod，修改不持久；三是修改 Pod 绕过了控制器的期望状态管理，控制器会把 Pod 拉回模板状态，所以要改就改 Deployment 的 `spec.template`。

### 第 3 题：CrashLoopBackOff 是什么？它和 ImagePullBackOff 有什么区别？

**答案要点**：CrashLoopBackOff 是 kubelet 重启容器反复失败后的退避状态，说明镜像已成功拉取、容器起来过又退出，根因在应用代码或配置；kubelet 为避免持续失败的容器打满节点资源，把重启间隔按指数退避拉长，典型 10 秒、20 秒、40 秒、80 秒，上限 5 分钟。ImagePullBackOff 是拉取阶段失败，容器从未运行过，根因在镜像名、tag、仓库凭据或网络。两者的 Pod 状态取值不同，排查方向完全相反：前者先看 `lastState.terminated` 的退出码与日志，后者先看事件里的 ErrImagePull 与镜像仓库连通性。

### 第 4 题：容器 exit code 137、143、1 分别代表什么？如何快速判断？

**答案要点**：137 是 128+9 即被 SIGKILL 杀死，容器内最常见原因是触及内存 cgroup 上限被 OOM killer 杀掉；143 是 128+15 即被 SIGTERM 优雅终止，常见于 liveness 探针失败、Pod 被滚动更新驱逐或节点排空；1 是应用自身以错误码退出，绝大多数是未捕获异常，典型于启动期配置缺失或依赖连不上。快速判断用 `kubectl describe pod` 读 `status.containerStatuses[].lastState.terminated` 的 exitCode 与 reason，必须成对读：reason 为 OOMKilled 配 137，reason 为 Error 配 1，探针或驱逐场景配 143。区分这三个数字是排障效率的分水岭，因为它们指向完全不同的排查路径。

### 第 5 题：Pod 处于 Pending 怎么排查？

**答案要点**：先看 `kubectl describe pod` 的 Events 段，这是决定性证据。出现 "Insufficient cpu/memory" 说明节点资源不足，查 `kubectl describe node` 的 Allocatable 与已分配情况；出现 "node(s) had untolerated taint" 说明污点未被容忍，需要 toleration；出现 "node(s) didn't match Pod's node affinity/selector" 说明调度约束过严；出现 "pod has unbound immediate PersistentVolumeClaims" 说明存储未绑定，需要查 PVC 与 StorageClass。如果完全没有调度失败事件，说明问题不在节点资源而在更早的准入阶段，最常见是 ResourceQuota 超限，用 `kubectl describe quota` 看 Used 与 Hard；另一可能是准入控制器拒绝或指定的调度器没有运行。

### 第 6 题：requests 和 limits 分别在什么阶段起作用？

**答案要点**：requests 作用于调度阶段，是调度器预留资源与判定能否放入节点的依据，也决定 QoS 等级；limits 作用于运行时，CPU 超限被节流表现为延迟升高，内存超限被内核 OOM killer 杀掉表现为容器退出。两者职责不同，因此排障方向也不同：Pod 放不下或资源浪费查 requests，容器被杀或延迟毛刺查 limits。实践上核心服务把 request 与 limit 设成相等得到 Guaranteed，普通服务用 Burstable 并按压测峰值设置 limit。

### 第 7 题：Pod 出现 OOMKilled，但节点内存还有富余，怎么解释？

**答案要点**：OOMKilled 触发的是容器的 memory limit 而不是节点总内存。cgroup 在容器内触及上限时由内核 OOM killer 杀掉进程，退出码 137，reason 明确写 OOMKilled；节点整体水位与它无关，节点层面也不会产生内存紧张事件。判定方式是 `describe pod` 里 reason 为 OOMKilled 而非 Error，配合节点 `describe` 无内存告警事件。对策是调高容器 memory limit 或修内存泄漏；若是 JVM 这类有堆上限的运行时，需要让堆上限小于容器 limit，为堆外内存、线程栈与本地缓冲留出空间，否则 JVM 认为堆还够时进程已被 cgroup 杀掉。

### 第 8 题：liveness probe 和 readiness probe 有什么区别？失败后会怎样？

**答案要点**：liveness 判断容器是否还活着，失败则 kubelet 杀死容器并按重启策略重启，这是"这个进程死了"的判定；readiness 判断容器是否准备好接流量，失败则把 Pod 从 Service 端点摘除，但容器继续运行，这是"暂时不能接流量"的判定。把两者分开是为了避免把瞬时的依赖抖动升级成容器重启风暴。慢启动应用用 startup probe 保护，在它成功前 liveness 与 readiness 不执行。被探针杀死的容器退出码是 143，Events 段会出现 "Liveness probe failed"，这是区分"探针杀的"与"应用自己挂的"的判据。

### 第 9 题：Service 存在但访问不通，503 或 connection refused，怎么查？

**答案要点**：分三步。第一步 `kubectl get svc` 确认 Service 本身存在、ClusterIP 正常、端口映射正确，且类型不是用错的 ExternalName。第二步 `kubectl get endpoints` 确认后端非空；这是最常见的原因——Service 有地址但没有后端时，kube-proxy 没有规则可写，连接被直接拒绝，报 connection refused。第三步才查 kube-proxy 规则、NetworkPolicy 与节点路由。端点为空时继续分两种：Pod 全部不 Ready 是就绪问题，Pod 正常 Running 但不入选则是 selector 与 labels 不匹配，用 `kubectl get svc -o jsonpath='{.spec.selector}'` 与 `kubectl get pods --show-labels` 并排比对。

### 第 10 题：为什么改了 ConfigMap，应用还在用旧配置？

**答案要点**：取决于注入方式。env 与 envFrom 是容器创建时写入的环境变量快照，改 ConfigMap 不会影响已经运行的 Pod，必须让 Pod 重建才生效；volume 挂载则是 kubelet 定期把内容投影成文件，文件会随之更新，但存在 kubelet 同步延迟，且应用必须自己重新读取文件才会使用新值。判断当前用的是哪种方式：在容器里同时执行 `env` 与 `cat` 挂载文件，`env` 显示注入时的快照，`cat` 显示当前值，两者的差异直接说明结论。设计上要按这个差异选型——几乎不变的配置用 env，需要热更新的用 volume。

### 第 11 题：Service 找不到后端 Pod，而且不报任何错，怎么排查？

**答案要点**：这是选择器不匹配的典型表现。Service 与 Deployment 之间没有引用关系，一致性靠"双方约定的标签"这个约定维持，没有控制器负责校验，因此不匹配时不会报错，只会安静地什么都不做。排查步骤是 `kubectl get svc -o jsonpath='{.spec.selector}'` 取出选择器，`kubectl get pods --show-labels` 取出实际标签，逐项比对。常见错误是版本号写法不一致（`v1.3` 与 `v1.3.0`）、key 拼写差异、值含多余空格或大小写不同。选择器是集合匹配而非子串匹配，值必须完全相同。

### 第 12 题：Pod DNS 解析偶发失败，加了 FQDN 就正常，为什么？

**答案要点**：Pod 的 `/etc/resolv.conf` 带 search 域列表与 ndots 选项。解析一个点数少于 ndots（默认 5）的短名时，解析器会先按 search 域顺序逐个拼接尝试，最后才尝试绝对域名。当某个 search 域下存在同名条目时，解析会命中它而不是目标命名空间，表现为"同一个名字在不同 Pod 里解析到不同 IP"或"偶发解析到错误地址"。服务名带横杠时更容易踩到，因为短名与域名形式混用。排查方法是 `kubectl exec <pod> -- cat /etc/resolv.conf` 比较不同 Pod 的差异，再用短名与 FQDN 分别解析对照。对策是服务名规范化为不含横杠的短名，或在应用内统一使用 FQDN。

### 第 13 题：Pod 一直 Running 但业务访问不了，可能是什么原因？

**答案要点**：Pod phase 为 Running 只说明 Pod 已被调度且容器进程已创建，不等于容器就绪。READY 为 0/1 说明有容器未就绪，常见原因有：liveness 或 readiness 探针失败、启动期依赖未满足（数据库、Redis、配置中心连不上）、容器刚启动尚未完成初始化、Service 侧 selector 不匹配导致根本没被选中。要下钻 `status.containerStatuses` 的 state 与 lastState 才能定位：waiting.reason 是 CrashLoopBackOff 则看退出码与日志，是 ContainerCreating 则看事件里的拉取或挂载失败。另外"Running 但访问不了"也可能根本不在 Pod 层面，而在 Service 端点为空或 NetworkPolicy 拦截。

### 第 14 题：怎么保证同一个 Deployment 的副本不落在同一个节点？

**答案要点**：在 Pod 模板里配置 podAntiAffinity。preferred 形式按拓扑键（通常是 `kubernetes.io/hostname`）给同组 Pod 降权，调度器尽量分散但不保证；required 形式做硬性禁止，同节点上不允许出现同组第二个 Pod。需要注意 required 的副作用：当节点数少于副本数时，多出的副本会一直 Pending 且 Deployment 的期望副本数不满足，此时应改用 preferred，或配合 Cluster Autoscaler 保证节点数。也可用 topologySpreadConstraints 控制跨可用区的分布。默认调度器不感知业务故障域，副本可能全部落在同一节点，这是必须显式声明的原因。

### 第 15 题：为什么副本数从 2 扩到 4，可用性没有提升？

**答案要点**：因为默认调度策略只保证资源够用，不保证副本分散。ReplicaSet 创建的多个 Pod 各自独立调度，可能全部落在同一台机器上，那么该节点故障时四个副本一起消失，可用性与两副本时完全相同。可用性提升需要三件事配合：podAntiAffinity 或 topologySpreadConstraints 做节点与可用区层面的分散；PodDisruptionBudget 约束自愿中断时能摘掉多少 Pod；以及节点层面可靠的故障域规划。判断当前状态的方法是列出所有副本的 `spec.nodeName`，副本数与节点数一比就能看出分布是否有效。

### 第 16 题：PodDisruptionBudget 什么时候不生效？为什么 autoscaler 缩容会卡住？

**答案要点**：PDB 只约束自愿中断，即由管理员主动发起的节点维护、集群缩容这类操作，通过 disruptions API 校验并受 `minAvailable` 或 `maxUnavailable` 限制。节点硬件故障、OOM 驱逐、抢占这类非自愿中断不受 PDB 保护，因为中断发生时没有人有机会与 PDB 商量。autoscaler 缩容卡住的最常见原因是 PDB 允许驱逐数为 0——需要驱逐的 Pod 数超过 PDB 允许值，eviction 请求被拒，autoscaler 找不到可驱逐的 Pod 就无法缩容节点，扩容也随之停摆。其他原因还有 Pod 资源请求过大导致目标节点放不下、亲和性与污点约束。日常巡检应把 `DisruptionsAllowed` 作为项，它为 0 且需要维护时就是阻塞点。

### 第 17 题：滚动更新期间新版本会接多少流量？回滚能解决所有问题吗？

**答案要点**：流量比例由 maxSurge 与 maxUnavailable 共同决定，不是固定百分比。更新期间新旧版本同时就绪并接收流量，实际比例取决于两者的就绪速度，因此坏版本的流量占比可能远高于直觉。要精确控制比例需要用 Service 权重切分或独立的灰度 Service。回滚不能解决所有问题：`kubectl rollout undo` 的本质是再发起一次滚动更新把模板回退到上一个 revision，只恢复镜像与 Pod 模板，无法回退数据库迁移、已写入的错误数据、消息队列里的消息以及外部系统已产生的副作用。如果新版本已经写入不可逆的错误数据，回滚后仍需单独做数据修复；问题出在配置、依赖或环境时回滚同样无效。

### 第 18 题：StatefulSet 和 Deployment 有什么区别？

**答案要点**：StatefulSet 提供稳定有序的网络标识，Pod 名为 `pod-0`、`pod-1` 起始且重建后序号不变；支持通过 volumeClaimTemplates 为每个副本声明独享的持久卷，该卷随 Pod 生命周期绑定，Pod 删除重建后数据仍在；支持有序启动与逆序更新；Deployment 提供随机后缀的 Pod 名、通常无状态或共享存储、无序的滚动更新。需要稳定身份与持久存储的场景如数据库与消息中间件用 StatefulSet，无状态服务用 Deployment。常见误区是以为 StatefulSet 的稳定标识就等于协调——三个副本仍可能同时处理同一批数据，那需要 leader election。

### 第 19 题：leader election 怎么实现的？为什么会有脑裂窗口，业务侧怎么处理？

**答案要点**：Kubernetes 用 Lease 对象实现，Lease 里记录持有者身份 holderIdentity 与续租时间 renewTime，持有者定期续租；当续租时间超过 leaseDuration 时其他副本认为自己可以接管并发起抢占。脑裂窗口来自网络分区：旧 leader 可能仍在自己任期内继续工作，新 leader 已基于过期信息接管，从"判定失主"到"旧 leader 实际停止"之间必然存在时间窗，共识算法在分区下只能保证安全性与可用性之一，无法消除该窗口。业务侧必须接受短暂不一致，通过幂等操作、唯一键约束、去重表与 fencing token 让重复执行不产生重复后果。leaseDuration 过长会导致故障切换慢、长时间无主，过短则网络抖动或时钟漂移造成频繁切换，取值要在两者之间权衡。

### 第 20 题：一个 200ms 的缓存服务挂了，为什么整个下单链路都不可用？

**答案要点**：因为调用方没有设置合理的超时与降级。默认超时往往远大于依赖的正常耗时，依赖变慢时请求会长时间占用连接、线程与内存，向上游堆积，最终拖垮整条链路，故障从一个局部依赖放大为全面不可用。正确做法是为每一跳设置明确超时，并沿链路递减保证上游超时大于下游全部耗时之和；配合熔断与降级，在依赖不可用时返回可接受的降级结果而不是持续等待；再配合连接池上限与排队上限防止资源被慢请求占满。设计时还应区分"依赖不可用"与"依赖变慢"两种情况，它们的处理策略不同：前者适合快速失败加降级，后者适合排队加背压。

---

## 第四部分：场景题（5 题）

场景题考的是排障顺序与判据。每题给出评分要点，按要点给分。

### 场景题 1：订单提交接口 503，Pod 全是 CrashLoopBackOff

**现象**：电商大促当天，checkout-service 的两个副本都是 CrashLoopBackOff，订单提交接口返回 503，履约侧每分钟约 340 笔订单无法提交。节点面板显示某节点内存 91% 使用率。

**评分要点**：

第一步（10 分）：确认故障范围。执行 `kubectl get pods -l app=checkout-service`，确认两个副本都失败而非单个，判断为模板级故障而非副本级；注意 RESTARTS 与 AGE，AGE 远小于 Deployment 发布时间说明容器从未真正存活。

第二步（20 分）：读退出状态。执行 `kubectl describe pod <pod>`，读 `status.lastState.terminated` 的 exitCode 与 reason，用这一对字段定位。若 exitCode 为 1 且 reason 为 Error，则排除节点内存（那会是 137 配 OOMKilled）、排除镜像拉取（会有 ErrImagePull 事件且 Pod 停在 ContainerCreating）、排除探针（那会是 143）。能明确排除节点内存这条红鲱鱼是本题的核心得分点。

第三步（20 分）：读日志。执行 `kubectl logs <pod> --tail=50`，必要时加 `--previous`，找到应用自述的失败原因，并注意到日志中没有任何业务请求行，据此判定故障在启动期而非运行期逻辑。

第四步（20 分）：对照模板。执行 `kubectl get deployment checkout-service -o yaml`，核对 env 段与日志自述的缺失项是否一致。若日志说缺 DATABASE_URL 而模板 env 里确实没有 DATABASE_URL，两条独立证据对上，根因确定。

第五步（15 分）：修复并验证。补回缺失配置（`kubectl set env` 或 `kubectl edit` 或 apply 修正后的 Deployment），说明必须等 Pod 重建才生效，验证两个副本 READY 变为 1/1、RESTARTS 为 0、Service 端点重新填充。注意不要用回滚镜像代替修复，因为代码本身没有问题。

第六步（15 分）：误判处置。确认没有对节点资源、镜像、探针做出修改性操作。若玩家改过 `kubectl set resources`、调过探针参数或执行过反复重启 Pod，这些动作要么无效要么浪费时间，应扣分。

### 场景题 2：Pod 一直 Pending，节点明明有资源

**现象**：inventory-service 的三个副本一直是 Pending，节点监控显示集群整体 CPU 使用率不高，运维同学准备加节点。事件里只有一句 "Insufficient cpu"。

**评分要点**：

第一步（15 分）：读事件。`kubectl describe pod` 的 Events 段只有 "Insufficient cpu"，但节点整体水位不高，这个矛盾本身就是线索。加节点前应先确认这个提示的完整上下文。

第二步（30 分）：查配额。`kubectl describe quota -n ecommerce-prod` 显示该命名空间的 requests.cpu 硬上限已被批处理任务耗尽，Used 与 Hard 相等。这是关键判据——配额是命名空间级对象，加节点不改变它。

第三步（20 分）：说明误判。加节点解决的是节点级资源不足，而这里是命名空间级配额拦截，Pod 根本没进入调度判定。加了节点 Pod 依然 Pending，还会增加成本。这个认知是本题的核心。

第四步（20 分）：给出正确处置。找出耗尽配额的批处理任务，或提升该命名空间的配额上限，或把批处理任务迁到独立命名空间并为其配置配额。

第五步（15 分）：验证。配额释放后确认 Pod 变为 Running 且 `kubectl get pods` 中 READY 变为 1/1。

### 场景题 3：Service 存在但所有请求 connection refused

**现象**：product-page-service 的 Deployment 刚完成一次 Helm 升级，新 Pod 全部 Running 且 READY 1/1，但 Service 的所有请求都返回 connection refused。Service 的 ClusterIP 存在，端口映射看起来正确。

**评分要点**：

第一步（25 分）：查端点。`kubectl get endpoints product-page-service` 显示为空或 `<none>`。这是决定性证据——Service 有地址但没有后端时，kube-proxy 没有规则可写，连接被直接拒绝。这一步能定位到问题就不必再查网络。

第二步（30 分）：比对 selector 与 labels。`kubectl get svc -o jsonpath='{.spec.selector}'` 得到 `app=product-page-service, version=v1.3`，而 `kubectl get pods --show-labels` 显示新 Pod 的 version 是 `v1.3.0`。版本号写法不一致导致选择器不匹配。说明这一点的关键在于强调选择器是集合匹配而非子串匹配，值必须完全相同。

第三段（20 分）：说明机理。Service 与 Deployment 之间没有引用关系，一致性靠标签匹配这个约定维持，且没有控制器负责校验，所以不匹配时不会报错，只会安静地什么都不做——这是最反直觉的一类故障。

第四步（15 分）：修复与验证。修正 selector 或修正标签（注意改标签会触发 Pod 重建），确认端点重新出现、请求恢复。

### 场景题 4：灰度期间部分请求读到旧配置

**现象**：新版本 product-page-service 上线后，30% 的请求返回旧的错误提示语。配置已经改过，ConfigMap 里是新值，重启 Pod 也没解决。

**评分要点**：

第一步（30 分）：判断注入方式。在容器里执行 `kubectl exec <pod> -- env` 与 `kubectl exec <pod> -- cat <挂载路径>` 对比。前者显示的是注入时的快照，后者显示当前值，两者差异直接说明结论。

第二步（25 分）：给出机理。env 与 envFrom 是容器创建时写入的快照，改 ConfigMap 不影响已运行的 Pod，必须让 Pod 重建才生效；volume 挂载会随 ConfigMap 更新但有 kubelet 同步延迟，且应用需自己重新读取。30% 这个比例说明部分 Pod 用了 env 注入、部分用了 volume 注入，或者灰度期间新旧 Pod 并存而新 Pod 的代码读的是 env 变量而配置来自 volume。

第三步（20 分）：给出修复。统一注入方式：若代码读 env，就把配置以 env 方式注入并重建 Pod；若要支持热更新，就改代码读文件并确保应用有 watch 机制，同时接受 kubelet 同步延迟。

第四步（15 分）：预防。配置注入方式在模板中固化，避免同一服务混用两种方式；配置变更与代码发布解耦并配套自动化验证。

### 场景题 5：节点维护后订单全部失败

**现象**：运维执行节点维护，drain 掉一台承载 checkout-service Pods 的节点后，订单提交全部失败。集群里有三个节点，checkout-service 有两个副本。PDB 的 minAvailable 设置为 2。

**评分要点**：

第一步（25 分）：判断中断类型与 PDB 关系。先看 `kubectl get pdb -n ecommerce-prod` 的 `DisruptionsAllowed`，以及 drain 是主动发起的还是节点直接失联。drain 是自愿中断，受 PDB 约束；minAvailable 为 2 意味着两个副本中一个都不能被摘，eviction 被拒绝，Pod 反而卡在 Terminating 或被强制杀掉造成不可用。

第二步（25 分）：识别根因。PDB 的 minAvailable 等于副本数，等于宣告"一个都不能中断"，维护操作无法进行。这是配置过严的典型案例，不是集群故障。

第三步（25 分）：给出正确处置。调整 PDB 的 minAvailable 或改用 maxUnavailable: 1，让维护可以摘掉一个副本而保持另一个可用；同时确认两个副本是否在同一个节点上——如果在同节点，维护该节点会一次带走全部副本，这才是真正导致订单全失败的原因，需要 podAntiAffinity 分散副本。

第四步（15 分）：预防。把 PDB 与副本数、单节点容量一起设计，形成"节点级可用性"的视角；日常巡检 DisruptionsAllowed，为 0 且需要维护时提前告警。

---

## 第五部分：复习节奏建议

**第一轮 建立骨架。** 按主题顺序读一遍 `docs/CURRICULUM.md` 第四部分，每个知识点只抓机制与故障表现两段，理解它解决什么问题、错了会怎样。

**第二轮 练答题。** 本文件第三部分的 20 道题出声作答，每题控制在两分钟以内。答不出来的回到对应考点重读。

**第三轮 练场景。** 本文件第四部分的场景题按时间轴讲一遍，重点是顺序：先确认范围，再读状态字段，再看日志，再对照模板，最后修复与验证。

**第四轮 现场固化。** 把 `docs/CHECKLIST.md` 打印或收藏，在真实排障时对照使用。清单的价值在于把"先做什么"固定下来，避免在紧张时凭直觉乱查。

**贯穿始终**：知识点的价值不在背诵。每个 exit code、每条事件、每个字段，都要在真实集群上见过一次才真正内化。这也是本游戏 12 关的设计意图。
