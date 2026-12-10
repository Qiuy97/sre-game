# Kubernetes 排障自查清单

现场可直接使用。遇到故障时按序往下走，每一条给出**症状、常见原因、判据命令、下一步**。

配套材料：`docs/CURRICULUM.md` 是知识点详解，`docs/INTERVIEW-GUIDE.md` 是面试复习。

## 使用说明

**先做 0 步，再做 1 步。** 多数错误排查耗在错误的方向上。第 0 步用来确认故障范围与取得证据，第 1 步用退出码把故障大类砍掉一半以上。跳过这两步直接动手改配置，是最常见的浪费。

**判据优先于猜测。** 每条症状下面都给了"看到什么就说明是这个原因"的判据。没有判据的猜测不写进来。

**取证优先于修复。** 事件默认保留时长有限，容器日志随实例重建而消失。动手改配置之前先复制一份现场。

---

## 第 0 步：确认范围与取证（任何故障都先做）

| 动作 | 命令 | 判据 |
| --- | --- | --- |
| 确认范围 | `kubectl get pods -n <ns>` | 全部副本都坏是模板级问题；只有部分坏是副本级或节点级问题，两者排查路径完全不同 |
| 看 AGE 与 RESTARTS | 同上 | AGE 远小于 Deployment 发布时长且 RESTARTS 持续增长，说明容器反复重启从未真正存活 |
| 确认事件 | `kubectl get events -n <ns> --sort-by=.lastTimestamp` | 有无任何事件决定了排查方向：无事件倾向配额或准入，有事件按事件类型走 |
| 取 Deployment 模板 | `kubectl get deployment <dep> -n <ns> -o yaml` | 保留一份原始模板，修复后用来对比 |
| 取 Pod 详情 | `kubectl describe pod <pod> -n <ns>` | 复制完整输出留档，事件会被清理 |

**取证清单**（动手前先做）：

- `kubectl describe pod <pod> -n <ns> > /tmp/pod.describe.txt`
- `kubectl get events -n <ns> --sort-by=.lastTimestamp > /tmp/events.txt`
- `kubectl logs <pod> -n <ns> --tail=200 > /tmp/logs.txt`，若已崩溃再取 `kubectl logs <pod> -n <ns> --previous > /tmp/logs.previous.txt`
- `kubectl get deployment <dep> -n <ns> -o yaml > /tmp/dep.yaml`

---

## 第 1 步：读退出码（把故障大类砍掉一半）

```bash
kubectl describe pod <pod> -n <ns>
# 或
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.exitCode}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.reason}'
```

**exit code 与 reason 必须成对读。**

| exit code | reason | 含义 | 去哪查 |
| --- | --- | --- | --- |
| 0 | Completed | 正常退出 | 不是故障 |
| 1 | Error | 应用自身以错误码退出 | 应用日志、启动期配置与依赖 |
| 137 | OOMKilled | 被 SIGKILL，容器内常见原因是内存超 cgroup 限额 | 容器 memory limit、内存泄漏 |
| 137 | Error | 被 SIGKILL 但不是 OOM | 被外部强杀、节点异常 |
| 143 | Error | 被 SIGTERM 优雅终止 | liveness 探针失败、Pod 被驱逐、滚动更新 |
| 137/143 | Error | 无 reason 说明信息不完整 | 补看 Events 段确认杀因 |

**没有 exit code 但状态是 CrashLoopBackOff**：容器从未真正运行过，往镜像拉取方向查。

---

## 第 2 步：按症状分诊

### 2.1 Pod 状态类

| 症状 | 常见原因 | 判据命令 | 下一步 |
| --- | --- | --- | --- |
| CrashLoopBackOff | 应用启动失败后反复重启；配置缺失、依赖连不上、代码异常 | `kubectl describe pod <pod>` 看 `lastState.terminated` 与 Events；`kubectl logs <pod>` | exit code 1 则读日志找应用自述的原因；对照 Deployment 模板核对配置 |
| CrashLoopBackOff + exit code 137 + reason OOMKilled | 容器内存超限被内核杀掉 | `kubectl get pod <pod> -o jsonpath='{.spec.containers[*].resources.limits.memory}'` | 调高 limit 或修内存泄漏；JVM 需让堆上限小于容器 limit |
| CrashLoopBackOff + exit code 143 | liveness 探针超时或 Pod 被驱逐 | `kubectl describe pod <pod>` 看 Events 有无 "Liveness probe failed" | 调探针参数或查驱逐来源 |
| ImagePullBackOff / ErrImagePull | 镜像名或 tag 错、私库凭据缺失、仓库网络不通 | `kubectl describe pod <pod>` 看 Events；`kubectl get secret -n <ns>` | 核对镜像 tag；补 imagePullSecret；查仓库连通性 |
| Pending | 节点资源不足 | Events 有 "Insufficient cpu/memory" | `kubectl describe node <node>` 看 Allocatable 与已分配 |
| Pending | 污点未被容忍 | Events 有 "untolerated taint" | 加 toleration，或 `kubectl taint nodes` 去掉污点 |
| Pending | 亲和性或节点选择器无匹配节点 | Events 有 "didn't match Pod's node affinity/selector" | 放宽约束，或确认节点标签 |
| Pending | 存储卷未绑定 | Events 有 "unbound PersistentVolumeClaims" | `kubectl get pvc -n <ns>`、`kubectl describe pvc <pvc>` |
| Pending 且无任何事件 | 配额超限或准入拒绝 | `kubectl describe quota -n <ns>` | 找超限对象或提升配额 |
| Pending + PVC 长期 Pending | StorageClass 不存在或供应者后端不可用 | `kubectl get storageclass` | 补 StorageClass 或修后端 |
| Running 但 READY 0/1 | 探针失败、启动依赖未满足、初始化未完成 | `kubectl describe pod <pod>` 看 containerStatuses 的 state 与 lastState | 按状态指向对应方向 |
| Terminating 长时间不动 | finalizer 未清、优雅终止超时、节点失联 | `kubectl describe pod <pod>` | 确认节点状态；必要时 `--force --grace-period=0` |
| Evicted | 节点资源不足或节点异常 | `kubectl describe pod <pod>` 看 status.message | 查节点 `kubectl describe node` |
| Completed 但不是预期 | 一次性任务正常结束 | `kubectl logs <pod>` | 确认任务是否成功完成 |

### 2.2 网络与 DNS 类

| 症状 | 常见原因 | 判据命令 | 下一步 |
| --- | --- | --- | --- |
| Service 存在但 connection refused | Service 无后端，kube-proxy 无规则可写 | `kubectl get endpoints <svc> -n <ns>` | 端点为空则查 Pod 就绪状态与 selector 匹配 |
| 请求超时 | 端点存在但端口不通；NetworkPolicy 拦截；后端慢 | `kubectl get endpoints <svc>`；`kubectl exec <pod> -- cat /etc/resolv.conf` | 先确认端口映射与 NetworkPolicy，再看后端自身耗时 |
| 偶发解析失败 | search 域拼接顺序命中同名条目 | `kubectl exec <pod> -- nslookup <svc>` 与 `<svc>.<ns>.svc.cluster.local` 对比 | 短名与 FQDN 结果不同即命中；统一用 FQDN 或规范服务名 |
| 不同 Pod 解析到不同 IP | search 域不一致 | `kubectl exec <pod> -- cat /etc/resolv.conf` 多个 Pod 对比 | 找差异来源，通常是自定义 dnsConfig |
| 跨节点访问不通 | 网络插件 CNI 问题或 NetworkPolicy | `kubectl get pods -n <ns> -o wide` 看节点分布；查 NetworkPolicy | 换同节点验证以缩小范围 |
| Ingress 502 | 后端 Service 无端点或端口对不上 | `kubectl get svc`、`kubectl get endpoints`、`kubectl get ingress -o yaml` | 逐项核对 selector、port、targetPort、路径重写 |

### 2.3 配置类

| 症状 | 常见原因 | 判据命令 | 下一步 |
| --- | --- | --- | --- |
| 改了 ConfigMap 应用不生效 | 用 env 注入，改配置不会影响已运行 Pod | `kubectl exec <pod> -- env` 与 `kubectl exec <pod> -- cat <挂载路径>` 对比 | env 注入需重建 Pod；volume 注入需应用自己重新读取 |
| Secret 缺失导致 Pod 起不来 | Secret 不存在或命名空间错 | `kubectl get secret -n <ns>`；Events 有挂载失败 | 补 Secret；确认命名空间 |
| 改了 ConfigMap 后行为部分不一致 | 灰度期间新旧 Pod 并存，注入方式不同 | `kubectl get pods -n <ns> --show-labels` | 统一注入方式；确认新旧 Pod 比例 |
| ConfigMap 内容看着对但应用读不到 | 键名不符或挂载路径不符 | `kubectl exec <pod> -- ls -l /etc/<dir>` | 核对键名与挂载路径 |
| Secret 值出现在 describe 输出里 | 用 env 注入 Secret | `kubectl describe pod <pod> -n <ns>` | 改用卷挂载；轮换已泄露的凭据 |

### 2.4 调度与资源类

| 症状 | 常见原因 | 判据命令 | 下一步 |
| --- | --- | --- | --- |
| Pod 被 OOMKilled 但节点内存富余 | 容器 memory limit 触发 | `kubectl describe pod <pod>` 看 reason 是否 OOMKilled | 调 limit 或修泄漏；JVM 留堆外空间 |
| CPU 使用率高但没有被杀 | CPU limit 触发节流 | `kubectl top pod -n <ns>`；`kubectl describe pod` 看 Limits | 提高 limit；节流表现为延迟升高而非退出 |
| 节点 CPU 紧张，业务 Pod 被驱逐 | requests 过大或 QoS 较低 | `kubectl describe node <node>`；`kubectl describe pod <pod>` 看 QoS Class | 降 requests；核心服务设 Guaranteed |
| 副本全在同一个节点 | 默认调度不做故障域感知 | `kubectl get pods -n <ns> -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeName` | 加 podAntiAffinity 或 topologySpreadConstraints |
| 节点维护后业务全失败 | PDB minAvailable 等于副本数；或副本集中在该节点 | `kubectl get pdb -n <ns>` 看 DisruptionsAllowed；`kubectl get pdb -n <ns> -o yaml` | 放宽 PDB；分散副本 |
| autoscaler 缩容卡住 | PDB 不允许驱逐；资源请求过大 | `kubectl get pdb -n <ns>`；`kubectl describe node <node>` | 调 PDB；确认目标节点放得下 |
| HPA 不生效 | metrics-server 不可用；HPA 与手动改副本冲突 | `kubectl describe hpa <hpa> -n <ns>` 看 Events | 修 metrics-server；去掉手动改副本 |

### 2.5 可用性与变更类

| 症状 | 常见原因 | 判据命令 | 下一步 |
| --- | --- | --- | --- |
| 灰度期间错误率高 | 新版本已接流量，比例取决于就绪速度 | `kubectl rollout status deployment/<dep> -n <ns>` | 用 Service 权重控制比例；准备回滚 |
| 滚动更新卡住不推进 | 新版本起不来，或 maxUnavailable 为 0 | `kubectl describe deployment <dep> -n <ns>` 看 Conditions | 看新 Pod 失败原因；必要时调整策略参数 |
| 回滚后业务仍异常 | 数据层已被新版本写坏 | `kubectl rollout history deployment/<dep> -n <ns>` | 回滚只恢复代码，需单独做数据修复 |
| 新旧版本同时接流量导致异常 | 数据兼容性问题 | `kubectl get pods -n <ns> --show-labels` | 确认双向兼容；必要时关闭新版本流量 |
| 重复处理同一批数据 | leader election 失效导致脑裂 | `kubectl get lease -n <ns>`；`kubectl describe lease <lease>` | 检查 Lease 的 holderIdentity 与 renewTime；补幂等与唯一键约束 |

---

## 第 3 步：误判排除清单（这些最常浪费时间）

### 3.1 节点水位高 不等于 容器内存不足

**错误推理**：面板显示节点内存 91%，于是加节点或调大 limits。

**为什么错**：节点内存水位是整台机器的总量，包含系统进程与所有 Pod；容器的内存上限由 Pod spec 的 `limits.memory` 单独设定，两者不是同一个量。容器触顶时是 cgroup 在容器命名空间内杀掉进程，节点层面看不到内存紧张事件。

**怎么区分**：
- `kubectl describe pod` 的 terminated reason 是 `OOMKilled` 还是 `Error`。OOMKilled 时 exit code 必然是 137。
- `kubectl describe node` 与 `kubectl get events` 里有没有内存紧张或驱逐事件。
- 节点 91% 在电商集群是常态，没有事件就不构成证据。

**正确处置**：reason 为 OOMKilled 才动容器的 memory limit；节点层面紧张才动调度、requests 或加节点。

### 3.2 Pending 不等于 容器故障

**错误推理**：Pod 没起来就是镜像或代码有问题。

**为什么错**：Pending 表示 Pod 还没被调度到节点上运行，容器从未创建。此时应用代码与镜像都还没有执行的机会。

**怎么区分**：
- `kubectl describe pod` 的 Events 段。调度失败一定有 FailedScheduling 事件。
- Pod 的 containerStatuses 为空，说明容器还没被创建过。
- 完全没有事件倾向配额或准入拒绝。

**正确处置**：先读事件，按事件类型分流；不要在没有事件的情况下改镜像。

### 3.3 CrashLoopBackOff 不等于 镜像问题

**错误推理**：Pod 反复重启，先去 docker pull 核对 tag。

**为什么错**：镜像拉取失败时 Pod 停在 `ContainerCreating`，reason 是 `ErrImagePull` 或 `ImagePullBackOff`，压根到不了 CrashLoopBackOff。能进入 CrashLoopBackOff 说明镜像已经拉取成功、容器起来过又退出了。

**怎么区分**：
- `kubectl describe pod` 的 Events 段有没有拉取类事件。
- `kubectl get pod <pod> -o jsonpath='{.status.containerStatuses[*].image}'` 能取到镜像名说明拉取已通过。

**正确处置**：把注意力转到 exit code 与应用日志，不要在镜像仓库上耗时间。

### 3.4 Service 存在 不等于 有后端

**错误推理**：Service 有 ClusterIP、端口映射也对，问题一定在网络。

**为什么错**：Service 与后端之间靠 selector 匹配维护，没有控制器负责校验。没有匹配的后端时 kube-proxy 根本没有规则可写，连接被直接拒绝，报 connection refused。这类故障不产生任何事件。

**怎么区分**：
- `kubectl get endpoints <svc> -n <ns>` 为空或 `<none>` 就是判据。
- `kubectl get svc <svc> -o jsonpath='{.spec.selector}'` 与 `kubectl get pods --show-labels` 并排比对。

**正确处置**：先补后端或修正选择器，再谈网络。

### 3.5 PDB 只管 自愿中断

**错误推理**：设了 PDB 就不会被驱逐。

**为什么错**：PDB 通过 disruptions API 约束主动发起的驱逐，涵盖节点维护与集群缩容；节点硬件故障、OOM 驱逐、抢占这类非自愿中断不受它约束，因为中断发生时无人有机会与 PDB 商量。

**怎么区分**：
- 中断的发起方是谁。运维执行的 drain 是自愿；节点直接失联是非自愿。
- `kubectl get pdb -n <ns>` 的 `DisruptionsAllowed` 为 0 表示自愿驱逐被拦住。

**正确处置**：非自愿中断靠副本分散与节点容灾承接，自愿中断靠 PDB 调节。

### 3.6 重启 Pod 不能 修复 模板级问题

**错误推理**：删掉 Pod 让它重建，也许这次就好了。

**为什么错**：ReplicaSet 按模板重建 Pod，模板没改，重建出来的 Pod 配置完全相同，失败模式一致。重启还会延长故障窗口并推迟对账。

**怎么区分**：如果故障现象在所有副本上完全一致，说明是模板级，重启无效。

**正确处置**：改模板（Deployment 的 `spec.template`），让变更触发重建。

### 3.7 回滚镜像 不能 解决 配置缺失

**错误推理**：v1.3.0 出问题，回滚到 v1.2.4 就行。

**为什么错**：如果根因是发布流水线覆盖了 env 段导致配置缺失，回滚后新版本读到的仍是同一个被覆盖的模板，同样的缺陷会在下一次发布重现；而且回滚只恢复代码与模板，不恢复数据。

**怎么区分**：`kubectl rollout history` 看版本差异里有没有配置项变更；`kubectl get deployment -o yaml` 看模板的 env 段是否与上一 revision 不同。

**正确处置**：修配置本身。

### 3.8 调探针 不能 解决 应用启动失败

**错误推理**：容器反复重启，加大 liveness 超时让 kubelet 别急着杀它。

**为什么错**：liveness 失败时 kubelet 发 SIGTERM，容器退出码是 143；应用自己抛异常退出时是 1，reason 为 Error。两者数值完全不同。

**怎么区分**：看 exit code 与 Events 里有没有 "Liveness probe failed"。

**正确处置**：按退出码分流，143 才去动探针。

### 3.9 提高 requests 不能 解决 调度失败以外的故障

**错误推理**：加 requests、加 limits、加节点总没错。

**为什么错**：Pod 已经调度成功并反复启动失败时，资源参数不是原因。改 resources 只会触发额外的 Pod 重建，延长故障窗口。

**怎么区分**：调度类故障表现为 Pending 加 FailedScheduling 事件；启动类故障表现为 Pod 已 Running 过但反复退出。

**正确处置**：先确认故障落在哪个阶段。

---

## 第 4 步：修复后验证清单

修复动作完成不等于故障结束，逐项确认：

- [ ] `kubectl get pods -n <ns>` 全部目标 Pod 为 Running，READY 为 1/1
- [ ] RESTARTS 不再增长（新建 Pod 的 restartCount 应为 0）
- [ ] `kubectl get endpoints <svc> -n <ns>` 端点非空且数量与副本数一致
- [ ] `kubectl rollout status deployment/<dep> -n <ns>` 显示完成且未暂停
- [ ] `kubectl logs <pod> -n <ns> --tail=20` 有正常业务日志而非异常栈
- [ ] 业务侧健康检查通过，实际请求返回成功（不是只看 Pod 状态）
- [ ] 下游依赖恢复正常（数据库连接、缓存、消息队列）
- [ ] 未对非根因对象留下修改（节点、探针、镜像、资源配额）
- [ ] 需要重建才生效的变更已确认 Pod 已重建（`kubectl set env` 与 ConfigMap 变更不会原地生效）
- [ ] 记录本次根因、判据与修复动作，并确认同类配置在其他服务没有同样的问题

**最后一项经常被跳过**：同一个发布流水线模板或同一份 ConfigMap 往往服务多个服务，一个服务的故障往往是系统性问题，需要横向检查。

---

## 附录 A：高频命令速查

```bash
# 范围与状态
kubectl get pods -n <ns> -o wide
kubectl get pods -n <ns> -l app=<app>
kubectl get pods -n <ns> -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeName
kubectl get pods -n <ns> --show-labels

# 退出状态
kubectl describe pod <pod> -n <ns>
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.exitCode}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].lastState.terminated.reason}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].state.waiting.reason}'
kubectl get pod <pod> -n <ns> -o jsonpath='{.status.containerStatuses[*].restartCount}'

# 日志
kubectl logs <pod> -n <ns> --tail=100
kubectl logs <pod> -n <ns> --previous
kubectl logs <pod> -n <ns> -c <container> --tail=100
kubectl logs -l app=<app> -n <ns> --tail=50

# 事件
kubectl get events -n <ns> --sort-by=.lastTimestamp
kubectl get events -n <ns> --field-selector reason=FailedScheduling
kubectl get events -n <ns> --field-selector reason=Failed

# 配置
kubectl get deployment <dep> -n <ns> -o yaml
kubectl get configmap -n <ns> -o yaml
kubectl get secret -n <ns>
kubectl exec <pod> -n <ns> -- env
kubectl exec <pod> -n <ns> -- cat /etc/resolv.conf

# 网络
kubectl get svc <svc> -n <ns>
kubectl get endpoints <svc> -n <ns>
kubectl get endpointslice -n <ns>
kubectl get ingress -n <ns> -o yaml
kubectl get networkpolicy -n <ns>

# 调度与资源
kubectl describe node <node>
kubectl describe quota -n <ns>
kubectl describe limitrange -n <ns>
kubectl get pdb -n <ns>
kubectl describe pdb <pdb> -n <ns>
kubectl get hpa -n <ns>
kubectl describe hpa <hpa> -n <ns>
kubectl top pod -n <ns>

# 发布
kubectl rollout status deployment/<dep> -n <ns>
kubectl rollout history deployment/<dep> -n <ns>
kubectl rollout undo deployment/<dep> -n <ns>
```

## 附录 B：紧急止血手段与代价

| 手段 | 生效快 | 代价 | 适用 |
| --- | --- | --- | --- |
| `kubectl rollout undo` | 中 | 只恢复代码，不恢复数据；可能引入新问题 | 发布引入的代码故障 |
| `kubectl scale --replicas=N` | 快 | 副本数变化会改变容量与成本 | 需要临时增容扛住流量 |
| 删除故障 Pod | 快 | 只对副本级故障有效；模板级故障会立刻复现 | 单副本异常、节点局部问题 |
| `kubectl patch` 改探针参数 | 中 | 掩盖真实问题，可能掩盖启动慢的根因 | 探针配置确实过严时 |
| 提高 requests/limits | 中 | 触发 Pod 重建，可能加剧当前故障 | 确认是资源不足后 |
| 摘除节点流量（drain） | 中 | 降低总容量；受 PDB 约束 | 单节点硬件异常 |
| 关闭功能开关或降级 | 快 | 牺牲功能可用性换主链路可用 | 有降级路径时 |

**共同点**：这些手段多数是止血而非根因修复。使用了止血手段后，必须回到根因并补上永久修复，否则同类故障会再次发生。

---

# 第二部分：全栈分诊清单

上面那部分是 Kubernetes 的。资深 SRE 接到的告警不全是 k8s 的——
下面按技术栈给出同样的分诊骨架：**先排除、再定位**。

## 通用第 0 步：范围与取证（任何技术栈都先做）

1. 影响面：多少用户、哪个接口、错误率与 RT 分别是多少
2. 起点：什么时候开始的？**这个时间点前后有什么变更**
3. 范围：一个实例 / 部分实例 / 全部实例；一个机房 / 全部
4. 取证：先看监控（分位数不是平均值）、再看日志、**把现场状态留住**

> 「一部分请求错、一部分请求对，比例稳定」→ 往**实例之间**查（配置漂移、灰度、负载不均）。
> 「所有请求都错」→ 往**依赖链**查。
> 「随时间变化」→ 往**容量与流量**查。

## 主机与系统（第 5 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| load 高 | `vmstat 1 3` 的 `r` 与 `wa` | `r` 大 `wa` 小 = CPU 瓶颈；`r` 小 `wa` 大 = IO 瓶颈 |
| load 高、CPU 空闲 | `iostat -x 1 2` | `%util` 近 100 且 `await` 很大 = 磁盘饱和 |
| 内存涨 | `free -m` 的 available、`vmstat` 的 si/so | si/so 非零 = 已在换页；`dmesg` 有 OOM killer 记录 = 已被杀过 |
| 写文件失败 | `df -h` **和** `df -i` | block 满与 inode 满是两回事，只看 df 会误判 |
| Too many open files | `cat /proc/sys/fs/file-nr`、`ls /proc/<pid>/fd \| wc -l` | 第一个数贴第三个数 = 系统级；远小于 = 进程级 ulimit 到了 |
| 新进程起不来 | `cat /sys/fs/cgroup/pids.max` vs `pids.current` | 撞了进程数限制，与 CPU/内存无关 |

**误判排除**：CPU 不够（id 高吗）、内存不够（available 还有多少）、磁盘满（df -i 看了吗）、
网络问题（ping 通不代表应用通）。

## 网络与接入（第 6 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| 502 / 504 | `curl -v` 的**错误原文** | refused = 上游回了错（查进程）；timed out = 上游没回（查耗时） |
| 连不上 | `nc -zv` | refused 与 timeout 指向完全不同的方向 |
| 解析慢 | `dig` 的 Query time 与 SERVER | 递归器慢还是本地没缓存 |
| 解析失败 | `dig` 的 status、`dig @权威` | SERVFAIL 与 NXDOMAIN 不同；改好记录后可能还有负缓存 |
| 证书报错 | `openssl s_client` 的 notAfter 与链 | 本机 `date` 与 notAfter 对比，排除时钟漂移 |
| 丢包 | `ss -ti` 的 retrans、`mtr` | 哪一跳开始丢才是信息 |

**误判排除**：加机器（CPU 空闲时无用）、重启网关（上游问题）、`--insecure`（把问题藏起来）。

## 数据库与缓存（第 7 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| 慢 + CPU 空闲 | `SHOW FULL PROCESSLIST` 的 Time/State | Time 极大且 State 是 Sending data = 长事务 |
| 等锁 | `SHOW ENGINE INNODB STATUS` | TRANSACTION 段谁持锁、LOCKS 段谁等锁 |
| 慢查询 | `EXPLAIN` 的 type / possible_keys / key / rows | type=ALL 且 possible_keys 为 NULL = 没索引 |
| 连接数打满 | `SHOW GLOBAL STATUS` 的 Threads_connected vs Threads_running | connected 高而 running 低 = 连接泄漏 |
| 主从延迟 | `SHOW REPLICA STATUS` 的 Seconds_Behind_Source | 主库上有大事务 = 回放堵住了 |
| Redis 卡 | `SLOWLOG GET 10`、`--bigkeys`、`MEMORY USAGE` | 大 key 阻塞事件循环 |
| Redis 内存打满 | `INFO memory` 与 `INFO stats` 的 evicted_keys | 淘汰会把命中率问题转嫁给数据库 |

**误判排除**：慢查询 vs 锁等待（慢查询日志为空 + CPU 空闲 = 锁等待）、
`KILL` vs `KILL QUERY`（后者不释放锁）、调大 max_connections（可能只是让泄漏跑更久）。

## 消息与中间件（第 8 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| LAG 大 | 两次采样的 CURRENT-OFFSET 增量 | 还在涨 = 消费者慢；停住 = 消费者卡死 |
| LAG 不降但进程活着 | 消费者日志的 rebalance 频率 | 心跳超时 < 单条消息处理耗时 = 重平衡风暴 |
| 一个分区 LAG 巨大 | 逐分区看 LAG | 分区倾斜，加消费者无用 |
| 下游出现重复数据 | offset 与业务数据条数对比 | 至少一次语义 → 业务侧做幂等 |
| 队列积压拖垮数据库 | LAG 增长起点 vs 数据库压力上升时间 | 积压在前、压力在后 = 反压链 |

**误判排除**：删消费组（丢 offset）、扩分区（破坏已有 key 的顺序）、加数据库（被反压打垮的是它）。

## 运行时与性能（第 9 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| GC 频繁 | `jstat -gcutil <pid> 1000 3` **采三次** | 看 FGC 的增量，单次累计值说明不了频率 |
| 进程内存涨、堆很空 | `jcmd GC.heap_info` 与进程 RSS 的差 | 差值就是堆外：Metaspace、DirectByteBuffer、线程栈 |
| RT 涨、CPU 降 | `jstack` 里 WAITING 的线程栈顶 | 大量线程等同一个队列 = 线程池打满 |
| 不返回、CPU 为 0 | `jstack` 末尾的 deadlock 段 | 有环 = 死锁；没有 = 慢操作 |
| 连接池超时、数据库连接数不高 | 应用池指标 vs 数据库 Threads_connected | 数据库侧低 = 池耗尽，不是数据库满 |
| CPU 100% | `top -H` 定位线程，再多次 `jstack` 统计栈顶 | 单次快照无意义，采样统计才有热点 |

**误判排除**：加线程（线程已被慢操作占住）、加堆内存（漏在堆外）、加机器（算法问题）。

## 发布与变更（第 10 幕）

| 现象 | 先看什么 | 判据 |
|---|---|---|
| 部分请求错、比例稳定 | `deployctl status` 的 **config_hash** | revision 相同不代表配置相同 |
| 依赖升级后报解码错 | `mvn dependency:tree` | 同一个 artifact 出现两个版本 = 冲突 |
| 灰度期间错误率涨 | `deployctl canary` | 错误只在灰度那批 = 新旧不兼容 |
| 回滚后错误更严重 | `deployctl history` 的回滚记录 | 代码回滚了、数据没回滚 = 次生故障 |
| 发布瞬间下游连接打满 | 下游连接数曲线的时间点 | 实例数 × 池大小 撞 max_connections = 放大效应 |

**误判排除**：重启（泄漏还在）、调大上限（掩盖）、删消费组（丢数据）、
只回滚应用（数据层的变更不在回滚范围内）。

## 跨技术栈的三条通用判据

1. **指标正常不等于没问题**。平均值会掩盖离群点，要看 P99、看分实例、看分项。
2. **症状消失不等于原因消除**。判据要写成「成因是否消除」，不是「现象是否消失」。
3. **处置分止血与修复**。止血（重启、回滚、调大上限）必须写进事故记录，
   修复跟进单要指向真正的成因。
