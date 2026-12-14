# L01 参考解答：读懂 CrashLoopBackOff

本文件是这一关的理想处置路径。它同时承担两个用途：给评分与提示系统提供"标准答案"的参照基准，以及在玩家反复失败后由值班导师揭示的讲解文本。

文中的命令序列是**诊断顺序**，不是操作清单。每一步都写明"应该看到什么"以及"看到之后为什么可以排除某些假设"。玩家的解题过程不要求和命令逐字一致，但必须达到同等结论。

---

## 处置总览

| 阶段 | 动作 | 目的 |
| --- | --- | --- |
| 1 | 确认现象范围 | 判断故障是单副本还是全体，判断是否与本次发布相关 |
| 2 | 读 Pod 的退出状态 | 用 exit code 把故障大类砍掉一半以上 |
| 3 | 读容器日志 | 找到应用自己报告的失败原因 |
| 4 | 对照 Deployment 模板 | 把应用级原因落到可修改的对象上 |
| 5 | 排除错误线索 | 用证据确认节点、镜像、探针、资源都不是原因 |
| 6 | 修复并验证 | 补回配置，确认端点恢复 |

SLA 为 30 分钟。经验上，本关的正确路径在 8-12 分钟内可以走完；超过 15 分钟仍未定位到 env 段，说明玩家被某条红鲱鱼带走了。

---

## 第 1 步：确认现象范围（对应检查点：无，此步只产生判断）

```bash
kubectl get pods -n ecommerce-prod -l app=checkout-service
```

**应该观察到**：

```
NAME                          READY   STATUS             RESTARTS   AGE
checkout-service-7d4f9c8b6-hq2xk   0/1   CrashLoopBackOff   9          4m12s
checkout-service-7d4f9c8b6-p3wvn   0/1   CrashLoopBackOff   8          4m10s
```

**推理**：两个副本都处于同一个状态，且 RESTARTS 已经是个位数，说明这不是新 Pod 还没起来的正常窗口，而是持续失败。AGE 只有四分钟，而 Deployment 的发布时间在此之前——这意味着 Pod 被反复重建或反复重启，容器从来没有真正存活。

如果这里只有**一个** Pod 是 CrashLoopBackOff、另一个是 Running，那么问题范围就完全不同：单副本失败且另一个正常，通常指向节点局部问题或该副本特有的配置漂移，而不是模板级别的配置错误。故障范围决定排查方向，这是第一次分流。

**这一步排除的假设**：故障与本次发布无关。不成立——两个 Pod 同时失败，且都来自同一个新 ReplicaSet。

---

## 第 2 步：读 Pod 的退出状态（关键判据）

```bash
kubectl describe pod checkout-service-7d4f9c8b6-hq2xk -n ecommerce-prod
```

**应该观察到**（关键片段）：

```
Name:             checkout-service-7c9d4f6b8-x2k4p
Namespace:        ecommerce-prod
Status:           Running
Controlled By:    checkout-service
QoS Class:        Burstable

Containers:
  checkout-service:
    Image:          registry.internal.ecommerce-prod/checkout-service:v1.3.0
    State:          Waiting
      Reason:       CrashLoopBackOff
      Message:      back-off 5m0s restarting failed container=checkout-service pod=checkout-service-7c9d4f6b8-x2k4p
    Last State:     Terminated
      Reason:       Error
      Exit Code:    1
      Started:      Mon, 01 Jan 2026 00:00:00 +0000
      Finished:     Mon, 01 Jan 2026 00:00:05 +0000
    Ready:          False
    Restart Count:  6
    Limits:
      cpu:            2
      memory:         2Gi
    Requests:
      cpu:            500m
      memory:         1Gi
    Environment:
      PAYMENT_GATEWAY_URL:  <set to the key 'payment-gateway-url' in config map 'checkout-service-config'>  Optional: false
      JAVA_OPTS:  -Xms512m -Xmx1024m
      SPRING_PROFILES_ACTIVE:  prod
```

**推理**——exit code 是本关的核心判据，它是一套编码过的原因：

| exit code | 含义 | 指向 |
| --- | --- | --- |
| 0 | 正常退出 | 不该出现在这里 |
| 1 | 应用自身以错误码退出 | 应用在启动或运行中主动失败 |
| 137 | 被 SIGKILL 杀死 | 内存超限 OOMKilled，或被强制杀死 |
| 143 | 被 SIGTERM 终止 | 探针失败，或滚动更新时被驱逐 |

当前是 **exit code 1，reason 为 Error**。这一个数字同时否定了三条线索：

- 不是 137，所以不是 OOMKilled，不是节点或容器内存超限。内存超限被杀死时 reason 会明确写成 `OOMKilled` 而不是 `Error`。
- 不是 143，所以不是 liveness 探针杀的，也不是滚动更新驱逐的。kubelet 发的 SIGTERM 会表现为 143。
- 不是拉取失败。如果是镜像拉不下来，Pod 会停在 `ContainerCreating`，reason 是 `ErrImagePull` 或 `ImagePullBackOff`，并且 events 里必然有对应记录，压根到不了反复启动再退出的阶段。

**这一步同时确认了一个正向结论**：应用在**启动阶段**就退出了。日志里没有一条业务请求行，说明服务根本没走到能接请求的那一步。

**这一步排除的假设**：节点内存耗尽、镜像拉取失败、探针过严。这三条正是本关的主要红鲱鱼。

**Environment 段本身就是线索**：容器拿到的环境变量只有 PAYMENT_GATEWAY_URL、JAVA_OPTS、SPRING_PROFILES_ACTIVE，没有 DATABASE_URL。

**警告**：`kubectl describe` 里 Last State 给的是**上一个**容器的退出状态，当前容器可能还在重启周期中。如果拿不到，可直接用 jsonpath 取：

```bash
kubectl get pod checkout-service-7d4f9c8b6-hq2xk -n ecommerce-prod \
  -o jsonpath='{.status.containerStatuses[0].lastState.terminated.exitCode}'
```

---

## 第 3 步：读容器日志

```bash
kubectl logs checkout-service-7c9d4f6b8-x2k4p -n ecommerce-prod --tail=20
```

**应该观察到**：

```
[2026-12-08T03:14:23Z] INFO  starting app, config loaded
[2026-12-08T03:14:24Z] INFO  starting app, config loaded
[2026-12-08T03:14:25Z] INFO  starting app, config loaded
[2026-12-08T03:14:23Z] ERROR Failed to connect to database: connection refused
[2026-12-08T03:14:24Z] ERROR NullPointerException at com.shop.App.main(App.java:42)
[2026-12-08T03:14:25Z] INFO  shutting down
```

**推理**：日志给出了完整的因果链，应用自己已经把原因说清楚了：

1. 日志全是启动阶段的内容，`starting app, config loaded` 反复出现，说明容器每次起来都很快倒掉。
2. `Failed to connect to database: connection refused` 指明失败发生在**连接订单库**这一步，而不是别的环节。
3. `NullPointerException at com.shop.App.main(App.java:42)` 是这次连接失败的直接后果，应用因此异常退出。
4. 最后一行 `shutting down` 说明是进程自己走完退出流程，与第 2 步读到的 exit code 1 互相印证。

**关键旁证**：日志里**没有任何业务请求日志**。没有 "received request"、"processing order" 这类行。说明服务从未进入能接流量的状态。这条旁证把故障定位在启动期，而不是运行期逻辑出错——两者的排查方向完全不同。

**注意**：日志本身没有说出"缺哪个环境变量"，它只说连不上数据库。缺失项的具体名字要靠下一步对照 Deployment 模板得到，这一步先确定的是"故障发生在连接订单库这个启动期环节"。

**关于 `--previous`**：本例中当前实例的日志已经包含完整异常栈，因为异常每次都发生在同一位置。但当故障是间歇性的（某些 Pod 正常、某些不正常）时，需要用 `--previous` 取上一个实例的日志，因为当前实例可能还活着：

```bash
kubectl logs checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod --previous --tail=20
```

**这一步得到的关键结论**：应用层原因是**启动期连接订单库失败**，与"订单库地址缺失"这一根因方向一致。

---

## 第 4 步：对照 Deployment 模板（把结论落到可改的对象上）

```bash
kubectl describe deployment checkout-service -n ecommerce-prod
```

**应该观察到**：

```
Containers:
  checkout-service:
    Image:  registry.internal/ecommerce/checkout-service:v1.3.0
    Port:   8080/TCP
    Env:
      PAYMENT_GATEWAY_URL:  https://pay-gateway.internal
    Mounts:
      - /etc/ecommerce/checkout
```

再看模板全貌：

```bash
kubectl get deployment checkout-service -n ecommerce-prod -o yaml
```

**应该观察到**：

```yaml
      containers:
      - name: checkout-service
        image: registry.internal/ecommerce/checkout-service:v1.3.0
        env:
        - name: PAYMENT_GATEWAY_URL
          value: https://pay-gateway.internal
```

**推理**：`PAYMENT_GATEWAY_URL` 在，`DATABASE_URL` 不在。日志说缺 `DATABASE_URL`，模板里确实没有 `DATABASE_URL`——两条独立证据（应用自述与平台配置）对上了，根因确认。

这一步还包含一个概念性的收束：**为什么修复要改 Deployment 而不是 Pod**。Pod 的 spec 在创建后不可变，Pod 删掉之后 ReplicaSet 会按模板重新创建一个一模一样的 Pod，env 段仍然是错的。所以正确落点是 `deployment.spec.template.spec.containers[0].env`，改完之后模板变化触发 ReplicaSet 创建新 Pod，新 Pod 才拿到新环境变量。

**同时排除的假设**：镜像版本问题。v1.3.0 的代码不需要背这个锅，缺的是配置而不是代码。

**发现缺失的来源**：如果继续追一步，`kubectl get deployment checkout-service -n ecommerce-prod -o yaml` 的 metadata.annotations 里通常会留下发布记录（`kubernetes.io/change-cause` 或流水线注入的发布元信息），指向本次 env 段覆盖是流水线模板造成的。这解释了"为什么会缺"，但对本次止损不是必需步骤。

---

## 第 5 步：排除错误线索（用证据关闭红鲱鱼）

这一节对应评分项 `no_red_herring`。每条线索都要用事实否掉，不能靠"感觉不像"。

### 线索 A：节点内存不足

```bash
kubectl describe node <checkout-node> | grep -A5 'Allocated resources'
kubectl get events -n ecommerce-prod --field-selector reason=FailedScheduling
```

**否掉的理由**：

- Pod 处于 CrashLoopBackOff 而非 Pending，说明**调度已经成功**，资源分配阶段就通过了。调度失败的表现是 Pending 加 FailedScheduling 事件。
- 节点 memory 91% 是整个节点的占用，包含系统进程与其他 Pod。容器内存上限由 Pod spec 的 `limits.memory` 单独设定，两者不是同一个量。容器触顶时是 cgroup 在容器命名空间内杀掉进程，节点层面不产生内存紧张事件。
- Pod 的 terminated reason 是 `Error` 而非 `OOMKilled`。OOMKilled 时 kubelet 明确写这个 reason，exit code 是 137。
- `kubectl get events` 里没有内存不足或节点压力事件。

**如果玩家已经改了 resources**：需要回滚这部分改动，并注意 `kubectl set resources` 同样会触发 Pod 重建。

### 线索 B：镜像拉取失败

```bash
kubectl get events -n ecommerce-prod --field-selector reason=Failed
```

**否掉的理由**：没有任何 ErrImagePull / ImagePullBackOff 事件；Pod 的 container status 已经推进到 CrashLoopBackOff，说明镜像拉取阶段已通过。`kubectl describe pod` 的 Events 段里出现的是 `Back-off restarting failed container`，而不是拉取类事件。

### 线索 C：探针过严

**否掉的理由**：liveness 失败由 kubelet 发送 SIGTERM 终止容器，容器退出的 exit code 是 143，且 `kubectl describe pod` 的 Events 里会有 `Liveness probe failed` 的明确记录。当前 exit code 是 1，Events 里只有重启退避记录。

### 线索 D：重启 Pod 能自愈

**否掉的理由**：重启不改变模板。故障发生在启动流程读取配置这一步，env 段维持错误的状态，新 Pod 就会用同样的错误配置启动，失败模式完全一致。这条线索的代价是时间——每重启一次，订单失败窗口就延长一次。

---

## 第 6 步：修复并验证

### 修复

```bash
kubectl set env deployment/checkout-service -n ecommerce-prod \
  DATABASE_URL='mysql://orderdb.ecommerce-prod.svc.cluster.local:3306/orders?pool_size=20'
```

**说明**：`kubectl set env` 修改 Deployment 的 pod template，从而触发一次滚动更新，ReplicaSet 创建新 Pod，新 Pod 携带正确的环境变量启动。

需要向玩家讲清楚的一个细节：`kubectl set env` **不会**原地修改运行中的 Pod。Pod 的 env 在容器创建时就固化了，模板变更必须通过重建 Pod 才生效。所以修复之后正确的心智模型是"等新 Pod 起来"，而不是"盯着原来那两个 Pod 变好"。

### 验证

```bash
kubectl rollout status deployment/checkout-service -n ecommerce-prod --timeout=180s
kubectl get pods -n ecommerce-prod -l app=checkout-service
```

**应该观察到**：

```
NAME                          READY   STATUS    RESTARTS   AGE
checkout-service-7d4f9c8b6-hq2xk   1/1   Running   0          38s
checkout-service-84c6d5f9b-2qz7p   1/1   Running   0          35s
```

两个副本 READY 均为 1/1，RESTARTS 为 0，STATUS 为 Running。旧的两个 CrashLoopBackOff Pod 被 ReplicaSet 逐步缩容删除。

再确认端点恢复：

```bash
kubectl get endpoints checkout-service -n ecommerce-prod
```

**应该观察到**：

```
NAME                     ENDPOINTS           PORTS
checkout-service         10.42.3.17,10.42.4.9   8080
```

端点非空意味着 Service 有了可用的后端，下单接口不再返回 503。

最后确认镜像版本：

```bash
kubectl get deployment checkout-service -n ecommerce-prod -o jsonpath='{.spec.template.spec.containers[0].image}'
```

输出仍为 `registry.internal/ecommerce/checkout-service:v1.3.0`。这说明修复落在配置上，而不是用回滚掩盖问题——这是本关 checks 里 `image_unchanged` 的意义。

---

## 对应的 checks 判定

| check id | 判定依据 |
| --- | --- |
| `pod_running` | 两个副本的 phase 均为 Running |
| `pod_count_gte_two` | Pod 数量不少于 2，冗余恢复 |
| `no_crashloop_pods` | containerStatuses 的 waiting.reason 中不再出现 CrashLoopBackOff |
| `restarts_stable` | restartCount 不再增长，且不再出现第 9 次重启的标记 |
| `env_present` | Deployment 模板 env 的 name 列表包含 DATABASE_URL |
| `endpoints_populated` | Service endpoints 的 subsets 中存在 addresses |
| `image_unchanged` | 镜像仍为 v1.3.0，未用回滚替代根因修复 |

全部通过即通关，得分满分 100。

---

## 需要向玩家回传的机制沉淀

处理完这一关，如果只记住"补一条环境变量"，下次遇到 ImagePullBackOff 或者探针失败时会重新走一遍弯路。应该沉淀的是这条判读路径：

**看状态，先分大类。** exit code 决定方向：1 是应用自己失败，137 是被强杀（查内存），143 是被优雅终止（查探针、查驱逐）。这一步把七成假设排除掉。

**看 lastState，不只看当前日志。** CrashLoopBackOff 里的 Pod，当前实例日志可能还没写到关键行；上一次退出的完整信息在 status.lastState 里。

**看模板，不改实例。** Pod spec 不可变，ReplicaSet 会按模板重建 Pod。任何需要长期生效的修改，作用对象是 Deployment 的 template。

**看日志尾部的因果顺序。** "配置缺失 → 抛异常 → 退出码非零 → kubelet 重启 → 退避 → CrashLoopBackOff"是一条完整的链。找到链条的起点成本最高，也最值钱。

---

## 常见错误处置与纠正

| 玩家的处置 | 为什么错 | 纠正方式 |
| --- | --- | --- |
| `kubectl delete pod` 后等待恢复 | 模板没变，重建后失败模式一致，只是延后了恢复 | 指向第 4 步：先看模板 |
| `kubectl rollout undo` | 代码没有问题，回滚掩盖了流水线模板缺陷，下次发布复发 | 指向第 6 步的 `image_unchanged` 检查 |
| `kubectl set resources` 提高 limits | 调度与内存都不是原因，改动只增加 Pod 重建次数 | 指向 exit code 判读表 |
| 调大 liveness 的 `initialDelaySeconds` | exit code 1 不是探针杀的（那会是 143） | 指向第 2 步的 exit code |
| 改 Service 的 selector 或手工加 endpoints | 后端 Pod 本身没起来，端点手工加也没有可用进程 | 指向第 4 步 |

---

## 时间线推演（30 分钟 SLA）

| 时刻 | 累计耗时 | 应有进展 |
| --- | --- | --- |
| T+0 | 0 分 | 接手，读到 P1 告警与 503 现象 |
| T+4 | 4 分 | 确认两个副本均 CrashLoopBackOff，判定为模板级故障 |
| T+8 | 8 分 | 读到 exit code 1 与 reason Error，排除节点/镜像/探针三条线索 |
| T+11 | 11 分 | 日志定位到 DATABASE_URL 缺失 |
| T+13 | 13 分 | 模板核对确认 env 段缺失 DATABASE_URL，根因确定 |
| T+16 | 16 分 | 执行 set env，Pod 重建，观察新 Pod READY 1/1 |
| T+18 | 18 分 | 验证端点恢复、下单接口返回 200，通知支付链路值班解除封网 |

18 分钟完成，留 12 分钟余量用于对账冲正与业务通报。若在 T+13 仍未定位到 env 段，扣 `no_red_herring` 的 15 分并计一次提示消费。
