# Kubernetes 系统学习路线图：从入口到精通

> **本文档的定位**：它回答"从零到精通，完整体系里有哪些东西、为什么存在、怎么练"这个问题，按主题组织、覆盖从第 0 天到生产运维的完整链路。
>
> **与 `docs/CURRICULUM.md` 的关系**：CURRICULUM 是**故障排查导向**的知识体系——每个知识点都从"它会以什么故障形态出现、怎么判读"的角度展开，是闯关关卡的理论底稿。本文是**体系完整性导向**的学习路线图——把 K8s 全部的主题按依赖顺序排成一条学习路径，补齐 CURRICULUM 未展开的部分（集群搭建、升级、存储进阶、弹性进阶、服务网格、Operator、DRA 等）。
>
> **建议用法**：先读本文第 0 章建立心智模型，再按关卡顺序闯关（CURRICULUM 随关卡同步查阅），最后回头用本文补齐关卡未覆盖的主题。

---

## 第 0 章　先建立整体心智模型

### 0.1 Kubernetes 在解决什么问题

没有 Kubernetes 的年代，上线一个服务需要一串手工动作：登录 3 台服务器执行 `docker run`；某台机器磁盘满了起不来，手工 `ssh` 排查；流量进来发现进程被 OOM killer 杀掉，脚本里没有重启逻辑，服务永久挂掉；想扩到 5 个副本，发现负载均衡器的后端列表要手工改配置再 reload。

这四个问题的共同点是：**服务的生命周期与一台具体的、随时可能坏掉的机器绑死了**。

Kubernetes 的核心设计决策只有一句话：**用一个声明式的 API，把「期望状态」与「实际状态」的差异交给控制器持续修正**。

这一个决策推导出全部架构：

| 推导出什么 | 具体形态 |
|---|---|
| 期望状态要能持久化 | etcd 作为唯一真实来源 |
| 差异要被持续修正 | 控制器模式（reconcile loop） |
| 状态要能被观察 | status 字段 + Events + 指标 |
| 操作要可自动化 | API Server 作为唯一入口 |
| 机器会坏 | 无状态设计，Pod 可随时重建 |

**看到一个 K8s 概念时，先问三个问题：它的期望状态存在哪里？它的控制器是谁？它怎么知道自己偏离了期望？** 这三个问题答不出来，说明概念还没真懂。

### 0.2 集群解剖：一个请求走过的路

```
你的终端
  │  HTTPS + Bearer Token
  ▼
kube-apiserver  (集群唯一有状态写入点)
  │  认证 → 鉴权 → 准入
  │  读写 etcd
  ▼
etcd  (唯一真实来源 / 状态数据库)
  │
  │  watch 长连接推送状态变化
  ▼
kube-controller-manager  (Deployment Controller / ReplicaSet Controller ...)
  │  发现"期望3个副本、实际1个"
  ▼
kubelet  (节点代理，在本机把容器跑起来)
  │  通过 CRI 调用
  ▼
container runtime (containerd)  →  真正跑进程
  │
  ▼
kube-proxy / iptables / eBPF  (实现 Service 的 VIP)
```

**每加一层，都是为了解决「不能有单点」和「不能有不一致」两个问题。**

为什么所有组件都不直接操作容器，而要通过 apiserver？因为 apiserver 是**唯一的并发写入点**。如果 kubelet 和 controller 都能直接改容器状态，就会出现两个组件同时认为"我要删这个 Pod"的竞态条件。etcd 提供乐观并发控制（`resourceVersion`），apiserver 用它串行化所有写入。

为什么 controller 要 watch 而不是 poll？watch 让 apiserver 在 etcd 变更时**主动推送**，避免了轮询带来的延迟放大（1000 个 controller × 1s 轮询 = 1000 QPS 空转）。

### 0.3 声明式 vs 命令式

```bash
# 命令式（Docker 时代）
docker run -d --name web nginx
docker stop web

# 声明式（K8s 时代）
kubectl apply -f web.yaml    # 我只声明"它应该是 3 个副本、跑 nginx、监听 80"
```

声明式带来两个巨大好处：

1. **幂等**：反复 apply 同一个文件，结果一样。
2. **自愈**：控制器是永不停止的 reconcile loop，持续检查实际状态是否等于期望状态。

reconcile loop 的伪代码（必须能默写）：

```go
for {
    desired := getDesiredState()      // 读 etcd 里用户声明的 spec
    actual := getActualState()        // 读节点上真实发生的状态
    if desired != actual {
        action := calculateSteps(desired, actual)
        takeAction(action)            // 执行，且执行可能失败
    }
    sleep(someInterval)
}
```

注意 `takeAction` 之后没有检查是否成功——下一轮循环会再检查。这叫**最终一致性（eventual consistency）**。K8s 里所有的"等一下就好了"都是这个机制。

### 0.4 五大对象的关系（最重要的一张图）

```
Deployment  (期望：3 个副本 + 滚动更新策略)
    │  1:1 管理
    ▼
ReplicaSet (期望：3 个副本，可被 Deployment 直接改 Pod 模板)
    │  1:N 管理
    ▼
Pod         (期望：跑 1 个容器；不可变，坏了就重建)
    │  通过 label selector 选中
    ▼
Service    (期望：稳定 VIP + DNS 名，后端按 label 选中)

（横向）
PVC  ──被 Pod 挂载──→  (存储)
ConfigMap / Secret ──被 Pod 挂载/注入──→  (配置与密钥)
Ingress / Gateway  (七层入口，路由到 Service)
```

这张图要能默写。后面所有概念都是它的细化：

- 为什么需要 Service？因为 Pod IP 会变（重建就换 IP），客户端不能记住 Pod IP。
- 为什么需要 Deployment？用户不想手工管理 ReplicaSet 和 Pod 的具体版本。
- 为什么 Pod 设计成不可变？因为不可变才能安全地做"用新模板建新的、杀掉旧的"。

---

## 第 1 章　本地环境与工具链

### 1.1 为什么必须先有本地集群

很多教程让你在托管集群上玩，结果你被云厂商的 IAM、账单、网络策略挡住，永远学不到 K8s 本身。**本地集群的价值是把变量降到最少**：你拥有全部控制权，可以随时重来。

| 方案 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| **kind** | 每个 node 是一个 Docker 容器，内部跑完整 kubelet + containerd | 快（30 秒起集群）、干净、Mac 原生 | 依赖 Docker |
| **minikube** | 跑一个真 VM | 最接近真实，支持多 driver | 慢、吃内存 |
| **k3d** | kind 的轻量替代，node 容器内用 k3s | 极快、资源占用低 | 生态工具支持不如 kind 全 |

**本项目选用模拟集群**（见 `tools/fakek8s.py`），原因是排障训练的核心是**可重复**——同一个故障要能重放十遍，每遍得到同样的观察结果，才形成肌肉记忆。真集群每次环境状态都不一样，注入故障必须真的破坏环境，练习成本高且有副作用。

模拟集群的 `describe` 输出对齐真实 kubelet 的形态（`Last State: Terminated (Exit Code: 1, Reason: Error)`、`QoS Class`、`back-off 5m0s restarting failed container`），所以练出来的判读能力是通用的。

### 1.2 搭建真实本地集群（可选路径）

如果想在真集群上练习，本机需要：

```bash
brew install colima docker kind kubectl
colima start --cpu 4 --memory 6 --disk 60
kind create cluster --config kind-config.yaml
```

**Mac 上必须用 Colima**（Docker Desktop 已卸载，且 Mac 没有原生 Docker daemon）。Colima 基于 Lima 在 Virtualization.framework 上跑一个 Linux VM，Docker daemon 跑在 VM 里。

**踩坑点（本机实测）**：

1. **Homebrew 需要写 `/opt/homebrew/var/homebrew/locks`**。沙箱或非标准权限下会报 `Operation not permitted`，需要提升权限执行 `brew install`。
2. **`~/.docker/config.json` 里残留 `credsStore: "desktop"`**（Docker Desktop 卸载后的遗留）会导致 `docker pull` 报 `error getting credentials - err: exec: "docker-credential-desktop": executable file not found in $PATH`。解法是把 `credsStore` 整行删掉。
3. **Docker Hub 直连超时**（`registry-1.docker.io` i/o timeout）时，Mac 上的 Colima **不会自动继承宿主机的 `~/.docker/daemon.json`**。必须把镜像加速配置写进 VM 内部：
   ```bash
   colima ssh -- sudo cp daemon.json /etc/docker/daemon.json
   colima ssh -- sudo systemctl restart docker
   ```
   生效后 `docker info` 里能看到 `Registry Mirrors`。
4. **kind 建集群需要拉 `kindest/node` 镜像**，走的是 Docker Hub，同样受镜像加速影响。加速配好后 kind 才能起来。

### 1.3 集群配置

```yaml
# kind-config.yaml
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
name: quest
nodes:
  - role: control-plane
    kubeadmConfigPatches:
      - |
        kind: InitConfiguration
        nodeRegistration:
          kubeletConfig:
            node-labels:
              "ingress-ready": "true"
              "topology.kubernetes.io/zone": "zone-a"
  - role: worker     # zone-b
  - role: worker     # zone-c
```

- `name: quest` —— 集群名，`kind delete cluster --name quest` 的删除目标。
- `role: control-plane` —— 该容器跑 kube-apiserver、etcd、scheduler、controller-manager。
- `kubeadmConfigPatches` —— 往 kubeadm 生成的配置里打补丁，用来加 label、配置 kubelet 参数。
- `node-labels` —— 给节点打标签。`ingress-ready=true` 是 ingress-nginx 的安装前提；`topology.kubernetes.io/zone` 用来演示**拓扑感知调度**。
- **为什么要模拟多 zone**：真实生产里 Pod 跨可用区分布是容灾基础，单机 kind 模拟不出调度差异。

`kind create cluster` 输出的关键行：

```
Ensuring node image (kindest/node:v1.37.0)   ← 预装 kubelet/kube-proxy/containerd 的镜像
Installing CNI                                   ← 网络关键，kind 默认装 kindnet
Installing StorageClass                          ← 默认 standard，用 local-path provisioner
Set kubectl context to "kind-quest"              ← 切换当前 context
```

### 1.4 kubectl 是怎么找到集群的

`kubectl` 不带参数时按顺序找配置：`--kubeconfig` 参数 → `$KUBECONFIG` 环境变量 → `~/.kube/config`。

`~/.kube/config` 里三个独立概念必须分清：

- **cluster**：连哪台 apiserver（server 地址 + CA 证书）。
- **user**：以什么身份连（client cert + key，或 token）。
- **context**：cluster + user + namespace 的组合。

`kubectl config use-context` 切换的就是 `current-context`。**生产事故里一个经典错误就是切错 context，在生产集群上执行了删除命令。**

```bash
kubectl config current-context              # 每次动手前先确认
kubectl config get-contexts                # 看有哪些环境
alias kprod='kubectl --context=prod-xxx'   # 给生产做别名，且把 namespace 写死
```

**更好的保护措施**：API Server 侧的准入控制 + 权限最小化，而不是靠人记住。

### 1.5 必背的 kubectl 结构化速查

```
# ── 查（get）的四个维度 ───────────────────────
kubectl get <资源类型>              # 类型：pod/deploy/svc/node
kubectl get <类型> <名称>            # 单个
kubectl get <类型> -n <ns>          # 指定 namespace（默认 default）
kubectl get <类型> -A               # 所有 namespace
kubectl get <类型> -o yaml          # 完整字段
kubectl get <类型> -o wide          # 宽表（多几列，如 NODE、PORTS）
kubectl get <类型> -o jsonpath='{..}'  # 精确提取
kubectl get <类型> --watch          # 持续观察
kubectl get <类型> -l app=web       # 按 label 筛选

# ── 描述（describe）：看 Events，这是排障第一站 ──
kubectl describe pod <name>
kubectl describe node <name>

# ── 改（apply/create/patch/delete）────────────
kubectl apply -f file.yaml           # 声明式，幂等
kubectl create -f file.yaml          # 创建，已存在会报错
kubectl apply --server-side -f f.yaml  # 大对象（>1.5MB）必须用
kubectl patch <类型> <名> -p '{"spec":...}'   # 局部改
kubectl edit <类型> <名>             # 打开编辑器改（本质是 patch）
kubectl delete <类型> <名>
kubectl label pod <名> key=value

# ── 跑（run/exec/cp/logs/port-forward）────────
kubectl run tmp --image=busybox -- sleep 3600
kubectl exec -it <pod> -- sh
kubectl cp <pod>:/path ./local
kubectl logs <pod>
kubectl logs -f <pod>
kubectl logs <pod> -c <container>
kubectl logs --previous <pod>          # 看上一个崩溃容器的日志
kubectl port-forward svc/web 8080:80

# ── 上下文 ────────────────────────────────
kubectl config current-context
kubectl config use-context <ctx>
kubectl config set-context <ctx> --namespace=<ns>

# ── 资源与效率 ────────────────────────────
kubectl top node / pod                # 需要 metrics-server
kubectl api-resources                 # 有哪些资源类型
kubectl explain pod.spec.containers    # 字段文档（直读 apiserver 的 OpenAPI schema）
kubectl auth can-i <verb> <resource>
```

**`kubectl explain` 是一个被严重低估的工具**——它比任何博客都准，因为读的是 apiserver 内置的 schema。

### 1.6 命名空间与资源名

- Namespace 是 K8s 内的**软隔离**（不是安全边界），用于避免名字冲突。
- 资源名规范：**DNS-1123 subdomain**，小写字母、数字、`-`、`.`，字母或数字开头结尾，≤253 字符。
- `default` 和 `kube-system` 不要塞业务资源。
- **默认 namespace 会害死人**：忘了 `-n prod` 就在 default 里部署了。

---

## 第 2 章　核心工作负载：Pod 与容器

### 2.1 Pod 到底是什么

**Pod 是 K8s 的最小调度单元，不是容器。** 一个 Pod 里可以有多个容器，但它们共享：同一个网络命名空间（共享 IP 和端口空间）、同一个 IPC 命名空间、同一个 Volume 挂载点。

**为什么要有 Pod 而不是直接调度容器？**

答案是：**容器之间经常需要紧耦合协作**。典型场景是"应用容器 + 日志收集 sidecar + 服务网格代理"。

如果它们是独立的 Pod：需要 3 个 IP、3 次 DNS 解析、3 个调度决策；网络流量要多穿 2 跳；一个挂了另外两个还在，状态不一致。

如果它们在同一个 Pod：共享 localhost，通信零延迟零开销；一起被调度到同一节点，网络拓扑确定；生命周期绑定。

**代价**：Pod 内的多容器不能被独立扩缩容。**判断标准是「是否需要独立伸缩/独立调度」**。

### 2.2 Pod 的生命周期状态机

```
Pending ──(调度成功,镜像拉取完成)──> Running
   │                                     │
   │                                     ├──(容器全部退出,restartPolicy=Never)──> Succeeded
   │                                     └──(容器退出,restartPolicy=Always)──> Running(重启计数+1)
   │
   └──(调度失败/镜像拉不下来)──> Pending(一直重试) / Failed
```

**重启退避（restart backoff）**——一个必须知道的机制，否则会误判"Pod 为什么一直 CrashLoopBackOff"：

Kubelet 用指数退避重启容器：`10s → 20s → 40s → 80s → ...`，上限 5 分钟。**重启计数每成功运行 10 分钟后会重置。**

这个机制解释了真实现象：应用启动慢（要连数据库，耗时 3 分钟）时，容器被反复杀掉重启，永远起不来，因为每次只活 10 秒。**解决办法不是调大 `initialDelaySeconds` 就完事——正确解法是让容器在前台进程启动成功后再阻塞**，或者用 startupProbe。

### 2.3 Pod 的声明式 manifest（逐字段理解）

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: demo
  namespace: default
  labels:              # 标签：选择器匹配的依据
    app: demo
    tier: backend
  annotations:         # 注解：非选择性的元数据
    description: "演示 Pod"
spec:
  containers:
  - name: app
    image: nginx:1.27
    imagePullPolicy: IfNotPresent
    command: ["/bin/sh", "-c"]      # 覆盖 ENTRYPOINT
    args: ["sleep 3600"]            # 覆盖 CMD
    ports:
    - containerPort: 80
      name: http
      protocol: TCP
    env:
    - name: LOG_LEVEL
      value: "debug"
    - name: SECRET_TOKEN
      valueFrom:
        secretKeyRef:
          name: my-secret
          key: token
    resources:
      requests:                     # 调度依据 + 保障下限
        cpu: "100m"
        memory: "128Mi"
      limits:                      # 硬上限（超过就 OOMKilled / 限流）
        cpu: "500m"
        memory: "256Mi"
    livenessProbe:                 # 存活探测
      httpGet:
        path: /healthz
        port: 80
      initialDelaySeconds: 10
      periodSeconds: 10
      timeoutSeconds: 2
      failureThreshold: 3
    readinessProbe:                # 就绪探测
      httpGet:
        path: /ready
        port: 80
      initialDelaySeconds: 5
      periodSeconds: 5
    startupProbe:                  # 启动探测
      httpGet:
        path: /healthz
        port: 80
      failureThreshold: 30
      periodSeconds: 10
    volumeMounts:
    - name: config
      mountPath: /etc/nginx/conf.d
      readOnly: true
  volumes:
  - name: config
    configMap:
      name: nginx-config
  restartPolicy: Always
```

**`command` / `args` 与 `ENTRYPOINT` / `CMD` 的对应关系**（高频面试题，最容易出错）：

| YAML | Docker 镜像 | 最终执行 |
|---|---|---|
| 都写 | 都有 | `command` + `args` |
| 只写 `command` | 都有 | `command`（丢弃镜像的 CMD） |
| 只写 `args` | 都有 | `ENTRYPOINT` + `args`（覆盖 CMD） |
| 都不写 | 都有 | `ENTRYPOINT` + `CMD`（镜像默认） |

**resources 的 requests vs limits —— 最重要的资源模型**：

- `requests`：**调度器**用它做装箱决策，保证调度后 Pod 的 requests 总和不超过节点可分配量。同时 kubelet 用它作为 **Guaranteed/Burstable** QoS 类的判定依据。
- `limits`：**运行时**用它做硬限制。内存超限 → cgroup OOM killer 杀进程（K8s 看到 `OOMKilled`）；CPU 超限 → **不是杀死，而是 throttle**（cfs 限流），表现为延迟飙升但容器还活着。

**QoS 等级**（由 requests/limits 组合决定，直接影响节点内存压力下的驱逐顺序）：

| QoS 类 | 条件 | 驱逐优先级 |
|---|---|---|
| Guaranteed | 所有容器 requests == limits（cpu/memory 都要） | 最后被驱逐 |
| Burstable | 至少一个容器设了 request，但不完全满足 Guaranteed | 中间 |
| BestEffort | 所有容器都没设 request/limit | **最先被驱逐** |

因果：节点内存不足时 kubelet 按 QoS 优先级驱逐，优先保住 Guaranteed 的。**所以生产上给关键服务设 `requests == limits` 不是洁癖，是保命。**

**为什么 requests 不等于 limits 会导致调度"浪费"**：

假设节点有 4 CPU。Pod A 请求 500m 限制 4 核。调度器只占 0.5 核的位置，但实际能用 4 核。Pod B 请求 2 核会被调度到同一节点，两个 Pod 抢 CPU 互相拖慢。**CPU 超限不会被杀，只是被 throttle 到延迟飙升**——这是生产上"服务突然变慢但没报错"的常见根因。

**三个探针的分工与协作**：

```
startupProbe ──成功──> livenessProbe 和 readinessProbe 才开始工作
                         │              │
                         │成功          │失败
                         ▼              ▼
                    保持 Running    从 Endpoint 摘除
```

- `startupProbe`：给慢启动应用一个宽限期。成功后 liveness/readiness 才开始计时。**如果应用启动需要 2 分钟，用 startupProbe（failureThreshold: 30, periodSeconds: 10 = 300 秒宽限）比把 liveness 的 initialDelaySeconds 调到 120 更好**，因为 startupProbe 成功后 liveness 的 delay 从那一刻算。
- `livenessProbe` 失败 → **重启容器**。问的是"进程还活着吗，还能不能自我修复"。
- `readinessProbe` 失败 → **不重启，但从 Service 的 Endpoint 列表摘除**。问的是"现在能接流量吗"。
- **绝对不能把 liveness 和 readiness 指向同一个轻量接口**。更糟的情况是 liveness 探针依赖下游数据库 → 数据库抖动导致所有 Pod 同时被判定失败 → **全体重启 → 雪崩**。**liveness 探针必须只检查进程自身健康，绝不能依赖外部依赖。**

### 2.4 Pod 的常用调试手段

```bash
kubectl get pod <name> -o wide        # 看 NODE 列、IP、状态
kubectl describe pod <name> | tail -30   # 看 Events 排障
kubectl logs <name>
kubectl logs <name> --previous       # 容器重启后看上一个的日志
kubectl exec -it <name> -- sh        # 进容器
kubectl cp <name>:/var/log/app.log ./  # 拷文件
```

**`describe` 的 Events 逐条读法**：

```
Events:
  Type     Reason     Age   From               Message
  ----     ------     ----  ----               -------
  Normal   Scheduled  2m    default-scheduler  Successfully assigned quest-worker/default/demo to quest-worker
  Normal   Pulling    2m    kubelet            Pulling image "nginx:1.27"
  Normal   Pulled     2m    kubelet            Successfully pulled image "nginx:1.27" in 1.2s
  Normal   Created    2m    kubelet            Created container: app
  Normal   Started    2m    kubelet            Started container app
```

- `From` 列告诉你**是谁**做的这件事：`default-scheduler` 负责调度，`kubelet` 负责拉镜像和起容器。看到 `FailedScheduling` 来自 scheduler，说明是调度问题；`Failed`/`BackOff` 来自 kubelet，说明是容器本身问题。**这个区分能立刻把排查范围缩小一半。**
- `Warning` 类型的事件才是要看的。`Normal` 只是时间线。

**常见 Warning 事件对照表**：

| Event Reason | 含义 | 排查方向 |
|---|---|---|
| `FailedScheduling` | 调度器找不到合适节点 | 资源不足、nodeSelector 不匹配、taint/toleration、配额、PVC unbound、亲和性冲突 |
| `FailedMount` | 挂载卷失败 | PVC 不存在、StorageClass 无 provisioner、权限问题 |
| `ErrImagePull` | 拉镜像失败 | 镜像名错误、私有仓库认证、网络/DNS |
| `ImagePullBackOff` | 拉取反复失败 | 同上，退避中 |
| `CrashLoopBackOff` | 容器反复崩溃 | 看 `kubectl logs --previous` |
| `OOMKilled` | 内存超限被杀 | 调大 limit 或修内存泄漏 |
| `FailedCreatePodSandBox` | 沙箱创建失败 | CNI 问题、节点网络故障 |

**`CrashLoopBackOff` 与 `OOMKilled` 的区别**（高频困惑点）：

- `OOMKilled` 是 `lastState.terminated.reason == "OOMKilled"`，说明是 cgroup OOM killer 干的，容器被杀时内存超了 limit。
- `CrashLoopBackOff` 是 kubelet 的**重启退避状态**，表示"容器在反复重启"，但**不告诉你为什么崩**。必须看 `kubectl logs --previous` 才能知道根因。OOM 只是导致 CrashLoop 的原因之一。

---

## 第 3 章　控制器与 Deployment

### 3.1 控制器模式

```go
func (c *Controller) sync(ctx, key) error {
    obj := getFromStore(key)         // 从 informer 缓存拿
    desired := obj.Spec              // 期望
    actual := computeActual(obj)     // 实际
    if err := c.reconcile(desired, actual); err != nil {
        c.updateStatus(obj, err)     // 记在 status 里
        return err
    }
    return nil
}
```

**Informer 的作用**：控制器不直接 watch apiserver，而是 watch 一个 **informer**，informer 维护本地缓存，控制器从本地读，避免每次 reconcile 都打 apiserver。

**这引出了 K8s 里最重要的性能概念：`workqueue` 的限速**。每个控制器有自己的 workqueue，队列满了会**丢弃事件并重排**，而不是无限堆积——为了保护 apiserver。

### 3.2 Deployment → ReplicaSet → Pod 三层关系

**为什么要 ReplicaSet 这一层？** 两个原因：

1. **滚动更新需要版本隔离**。更新时 Deployment 创建**新的 ReplicaSet**（如 `web-v2`），旧 RS 缩容，新 RS 扩容。回滚时只需把 Deployment 的 template 指回旧 RS 的模板，新 RS 扩容即可。**没有 RS 这一层，回滚就要重新解析旧版本镜像并处理所有 Pod 状态，无法做到秒级回滚。**
2. **ReplicaSet 是 Deployment 的实现细节**，但同时也是一等公民，可独立使用。

```bash
kubectl get rs
# NAME                DESIRED   CURRENT   READY   AGE
# web-7d8f9c6b45      3         3         3       10m
# web-6c5b4a3d21      0         0         0       20m     ← 旧版本，已缩容到 0
```

`NAME` 后缀是 Pod template 的 hash，所以 `web-7d8f9c6b45` 对应的 Pod 名就是 `web-7d8f9c6b45-xxxxx`。**这个 hash 机制保证了同名不同配置的 Pod 不会互相混淆**，是"滚动更新时新旧 Pod 并存"能安全进行的前提。

### 3.3 滚动更新的参数

```yaml
spec:
  strategy:
    type: RollingUpdate
    rollingUpdate:
      maxSurge: 25%        # 最多可以超出期望副本数多少
      maxUnavailable: 25%   # 最多可以有多少个不可用
```

**这两个参数决定了「更新时能同时有多少个 Pod 被杀掉」**。

举例：期望 3 副本，`maxUnavailable: 0`，`maxSurge: 1`：期望副本数 = 3（minAvailable = 3 - 0 = 3）；先起 1 个新 Pod（总数变 4）；等新 Pod Ready；杀掉 1 个旧 Pod；再起 1 个新的……如此循环。**完全无中断**的代价是更新期间多占一个 Pod 的资源，且必须有配额。

**如果 `maxUnavailable: 100%`**，意味着更新期间可以一次性杀掉所有旧 Pod，**服务会完全中断**。这是新手最容易犯的错。

**取整行为是本关（L11）的核心**：25% 在 2 个副本上取整为 0 —— 既不能创建超出期望数的 Pod，也不能删少于期望数的 Pod。**旧版本被替换后新版本起不来，可用副本就归零了。**

**`progressDeadlineSeconds`**：
```yaml
spec:
  progressDeadlineSeconds: 600
```
如果滚动更新超过这个时间还没完成，Deployment 被标记为 `Progressing=False`，`Reason: ProgressDeadlineExceeded`。**这个字段是自动回滚的触发条件之一**（配合 `kubectl rollout undo`）。

### 3.4 回滚的完整机制

```bash
kubectl rollout history deployment/web
# REVISION    CHANGE-CAUSE
# 1           <none>
# 2           <none>

kubectl set image deployment/web web=nginx:1.28
kubectl annotate deployment/web kubernetes.io/change-cause="rollback from incident 20261210"

kubectl rollout undo deployment/web              # 回到上一版
kubectl rollout undo deployment/web --to-revision=1
kubectl rollout status deployment/web            # 看进度
```

`rollout status` 输出解读：
```
Waiting for deployment "web" rollout to finish: 1 of 3 updated replicas are available...
deployment "web" successfully rolled out
```
`1 of 3 updated replicas are available` 说明进度已更新但可用副本数还没达标，要等 `minAvailable` 满足。

### 3.5 真实事故案例：滚动更新打挂集群

**现象**：一次常规发布后，集群整体响应变慢，Node CPU 100%，大量 Pod 变 NotReady。

**排查时间线**：
```bash
kubectl get deploy
# NAME   READY   UP-TO-DATE   AVAILABLE   AGE
# web    0/3     3            0           2m     ← UP-TO-DATE=3 但 READY=0

kubectl get pod -l app=web
# web-7d8f9c6b45-abcde    0/1    Running   0    2m
# web-7d8f9c6b45-fghij    0/1    Running   0    2m
# web-7d8f9c6b45-klmno    0/1    Running   0    2m
```
Pod 是 Running 但 READY=0，说明**新 Pod 起来了但没通过 readinessProbe**。

```bash
kubectl exec web-7d8f9c6b45-abcde -- wget -qO- http://127.0.0.1:8080/health/ready
# {"status":"not ready","reason":"waiting for downstream service"}
```

**根因链**：新版本应用启动时需要连接下游新配置的一个服务，该服务在**新版本发布的同时**也在灰度中，未就绪。新 Pod 的 readiness 探针依赖这个下游服务 → readiness 失败 → 所有新 Pod 永远不 Ready。但 `maxUnavailable: 25%`（3 副本取整为 0）意味着控制器不能删旧 Pod，也不能多建 Pod —— **卡在 Progressing 状态**。

**为什么 Node CPU 100%**？旧 Pod 全在跑（3 个），新 Pod 也起来了（3 个），**短时间内 6 个副本的流量各自打向下游**，下游被打挂，Pod 重启循环，CPU 被重启风暴打满。

**修复**：
```bash
kubectl rollout undo deployment/web
kubectl rollout status deployment/web
```

**沉淀的机制**：
1. **发布前必须验证新版本 readiness 依赖链是自洽的**。readiness 探针只能依赖"这个 Pod 自己能独立提供的东西"，不能依赖正在灰度的下游。
2. **readiness 与 liveness 严格分离**。
3. **设置 `progressDeadlineSeconds` 并接入告警**，让"发布卡住"能被立即发现，而不是等到用户投诉。
4. **使用 `maxSurge: 1, maxUnavailable: 0`** 明确表达"先起新的再杀旧的"意图，不要依赖默认值的取整行为。

---

## 第 4 章　Service 与网络

### 4.1 Service 解决什么问题

**核心问题**：Pod IP 是临时的、不稳定的。任何把 Pod IP 写死在配置里的做法，在 Pod 重建后就会全部失效。

Service 提供三件事：稳定的虚拟 IP（ClusterIP）、稳定的 DNS 名（`<service>.<namespace>.svc.cluster.local`）、负载均衡。

### 4.2 Service 的四种类型

| 类型 | ClusterIP | 外部可达 | 典型用途 |
|---|---|---|---|
| ClusterIP | 有 | 否 | 集群内部服务间调用（最常用） |
| NodePort | 有 | 是（节点IP:端口） | 裸机/无 LB 环境、暴露调试端口 |
| LoadBalancer | 有 | 是（云厂商 LB） | 对外正式服务 |
| ExternalName | 无（DNS CNAME） | 取决于 CNAME | 指向集群外部服务 |

**NodePort 的具体行为**：从默认节点端口范围 `30000-32767` 分配一个端口，在**所有节点**上监听。即使该节点上没有任何对应 Pod，流量照样能进来，然后被转发到集群里真正有 Pod 的节点。**NodePort 会在每个节点上开一个监听端口，是安全扫描最常见的告警来源。**

**LoadBalancer 的实现**：K8s 本身不提供 LB，它创建一个 Service 类型的**云厂商资源**，再由外部控制器（cloud-provider）把 LB 配好、把后端指向 NodePort。**所以 LoadBalancer 的创建是异步的，可能等几十秒到几分钟才拿到 IP。**

**Headless Service（无头服务）**：
```yaml
spec:
  clusterIP: None
  selector:
    app: db
```
`clusterIP: None` 表示不分配 VIP。DNS 查询**直接返回所有 Pod 的 IP 列表**。

**为什么需要它？** StatefulSet 的稳定网络标识（`pod-0.db-headless.default.svc.cluster.local`）就依赖它。**Pod 重建后 IP 变了，但 DNS 名字没变**——这才是 StatefulSet 的核心价值。

### 4.3 selector 与 EndpointSlice

Service 通过 `spec.selector` 找到后端 Pod。Service 和 Pod 是**松耦合**的：Service 不是"拥有"Pod，它只是"选中"Pod。

```yaml
apiVersion: v1
kind: Service
metadata:
  name: web
spec:
  selector:
    app: web        # ← 通过 label 匹配 Pod
  ports:
  - port: 80          # Service 端口（客户端访问的）
    targetPort: 8080  # 容器实际监听的端口
    protocol: TCP
```

**`port` 和 `targetPort` 的区别**（高频面试题）：

- `port`：Service（VIP）上监听的端口，客户端连的是这个。
- `targetPort`：流量转发到 Pod 容器的哪个端口。可以是数字，也可以是**容器端口的名字**（`targetPort: http`），这样改容器端口时不用改 Service——更推荐。

**EndpointSlice**（v1.19+，取代已废弃的 Endpoints）：
```bash
kubectl get endpointslice -l kubernetes.io/service-name=web
# NAME       ADDRESSTYPE   PORTS   ENDPOINTS             AGE
# web-xxxxx  IPv4          80      10.244.0.5,10.244.0.6   30s
```
ENDPOINTS 列里只有**通过了 readiness 探针**的 Pod。**这就是 readiness 探针的实际效果所在**——失败时 Pod 立刻从 EndpointSlice 消失，流量自动不再打过去。

**排查 Service 不通的标准流程**：
```bash
# 1. Endpoints 有吗？
kubectl get endpointslice -l kubernetes.io/service-name=web
# 2. Service 的 selector 和 Pod 的 label 匹配吗？
kubectl get svc web -o jsonpath='{.spec.selector}'
kubectl get pod -l app=web --show-labels
# 3. 手动从集群内访问 Pod IP
kubectl run curl --rm -it --image=curlimages/curl -- curl -s http://<pod-ip>:8080/
# 4. 访问 Service VIP
kubectl run curl --rm -it --image=curlimages/curl -- curl -s http://web.default.svc.cluster.local/
```
**第 3 步和第 4 步的对比是关键诊断分界线**：
- 第 3 步通、第 4 步不通 → 问题在 Service/网络层（selector、iptables、kube-proxy）。
- 两个都不通 → 问题在应用本身或 Pod 内网络。

### 4.4 kube-proxy 与 iptables/ipvs

**iptables 模式**（默认）：每一对「Service + 后端」生成一条 iptables 规则链；流量到达 VIP 时按规则匹配并 DNAT 到某个后端 Pod IP。**问题**：服务多、Pod 多时规则数量爆炸，规则是**线性匹配**，性能随规模下降。

**IPVS 模式**：内核维护虚拟服务表，查找是 O(1) 哈希；规则数量不随后端数量线性增长。需要内核模块 `ip_vs`。

**eBPF 模式**（Cilium 等 CNI）：用 eBPF 程序在内核里转发，性能最好，可编程性最强。

**必须理解的关键点**：iptables/ipvs 规则是**在节点上、基于目的 IP 匹配的**。从 Pod A 访问 Service VIP 时，流量在 Pod A 的节点上被 DNAT 到某个后端 Pod；**如果后端 Pod 在另一个节点**，流量需要跨节点转发（依赖 CNI 的 overlay 或 BGP）。

### 4.5 DNS 解析

Pod 内的 `/etc/resolv.conf` 被注入：
```
nameserver 10.96.0.10
search default.svc.cluster.local svc.cluster.local cluster.local
options ndots:5
```

**`ndots:5` 的含义**：查询的名字里点的数量少于 5，就**依次尝试**追加 search 域。所以查询 `web` 时实际顺序是 `web.default.svc.cluster.local` → 命中。

查询 `web.default` 时：先 `web.default.default.svc.cluster.local`（失败），再 `web.default.svc.cluster.local`（命中）。

**这解释了为什么在 Pod 里 `curl web` 通常能通**（search 域里有 default），但 `curl myapp` 在跨 namespace 时会失败——会得到 `myapp.default.svc.cluster.local`，而服务实际在 `prod`。

**完整域名**：`web.default.svc.cluster.local`。`cluster.local` 是集群 DNS 根域，可在 CoreDNS ConfigMap 里改。

### 4.6 网络模型与 NetworkPolicy

Kubernetes 网络模型的四条要求：每个 Pod 有独立 IP；同一网络内任意 Pod 可直接通信（不需要 NAT）；Pod 中运行的应用可以且应该把 IP 当作"每个 Pod 的唯一标识"；Pod 访问另一个 Pod 应直接使用对方 IP。

**"任意 Pod 间可直接通信"靠两个机制实现**：

1. **CNI 插件给每个 Pod 分配 IP 并配置路由**（kind 用 `kindnetd`，生产常见 Calico / Cilium / Flannel）。
2. **跨节点的 Pod IP 路由**：
   - **Overlay 方案**（Flannel VXLAN）：封装隧道，简单、隔离性好，有封装开销。
   - **BGP 方案**（Calico）：每节点用 BGP 宣告自己的 Pod 网段路由，底层网络直接路由，无封装开销，但需要底层网络支持 BGP。

**NetworkPolicy 的默认行为是「全部允许」**。一旦集群里存在任何一个 NetworkPolicy 选中某类 Pod，该类 Pod 就变成"默认拒绝 + 白名单放行"。这个"一旦有策略，其余流量全断"的语义是生产事故的常见来源。

**而且**：原生 NetworkPolicy 的实现依赖 CNI。如果 CNI（默认的 kindnet）不实现它，**创建了策略也不会生效**，必须用支持它的 CNI（Calico、Cilium）。

---

## 第 5 章　配置管理与密钥

### 5.1 ConfigMap vs Secret

| | ConfigMap | Secret |
|---|---|---|
| 用途 | 非敏感配置 | 敏感数据（密码、token、证书） |
| 存储 | etcd（明文） | etcd（默认 base64，**不是加密**） |
| 大小限制 | 1MiB | 1MiB |

**必须反复强调：Secret 的默认存储只是 base64 编码，不是加密。** 任何有 etcd 读权限的人都能 `kubectl get secret -o yaml` 拿到明文。真正的保护要靠：etcd 静态加密、RBAC 限制、外部密钥管理（Vault、云厂商 KMS、External Secrets Operator + CSI Driver）。

### 5.2 三种消费方式（各有坑）

**方式一：环境变量**
```yaml
env:
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: db-secret
      key: password
```
**坑**：环境变量在 Pod 启动时读取，之后修改 Secret 不会让 Pod 里的环境变量变化。**必须重启 Pod**。

**方式二：Volume 挂载**
```yaml
volumeMounts:
- name: config
  mountPath: /etc/config
  readOnly: true
volumes:
- name: config
  secret:
    secretName: db-secret
```
**优点**：kubelet 定期同步（约 1 分钟）Secret 内容到 volume，**应用只要重新读取文件就能拿到新值**。
**坑 1**：挂载目录里的 `..data` 是软链接，指向带时间戳的目录。**应用不做符号链接解析会读到旧的**。
**坑 2**：`subPath` 挂载**不会更新**（见 5.3）。

**方式三：环境变量引用（不推荐）**
```yaml
env:
- name: CONFIG
  value: "$(MY_SECRET_KEY)"
```
K8s 本身**不会做变量替换**，这个语法只在特定场景（如 Argo CD、Helm）有意义。

### 5.3 subPath 挂载不更新的原理

kubelet 同步 volume 的方式：创建一个新的带时间戳目录 `..2026_12_10_11_40_00.123456789/`，写好文件，然后**原子性地切换软链接 `..data` 指向新目录**。**因为是目录级替换，subPath 挂载的单个文件路径被"钉"在了旧目录上，永远不会更新。**

**规避办法**：
1. 挂载整个目录，不用 subPath；
2. 应用自己定期重新读取文件（并处理符号链接）；
3. 用 Reloader 类控制器在 ConfigMap 变化时触发 Deployment 滚动更新。

---

## 第 6 章　存储与持久化

### 6.1 存储对象的关系

```
PVC (用户声明「我需要 10Gi 的存储」)
   │  绑定
   ▼
PV (集群里实际可用的存储资源)
   │  供给
   ▼
StorageClass (「一类存储的规格」：SSD、慢盘、按量)
   │  动态供给
   ▼
实际后端 (NFS / Ceph / 云盘 / hostPath)
```

类比：PV = 房子（实际存在的房产）；PVC = 租户的需求单；StorageClass = 房屋类型说明；绑定 = 把房子分配给需求单。

### 6.2 两种供给模式

**静态供给**：管理员手工创建 PV → 用户创建 PVC → 控制器自动绑定。
**动态供给**：用户只创建 PVC 并指定 `storageClassName` → StorageClass 的 provisioner 动态创建 PV 并绑定。**实际 99% 用动态供给。**

```bash
kubectl get storageclass
# NAME                   PROVISIONER             RECLAIMPOLICY   VOLUMEBINDINGMODE
# standard (default)    rancher.io/local-path   Delete          WaitForFirstConsumer
```

**`VOLUMEBINDINGMODE: WaitForFirstConsumer` 是一个重要的现代默认值**：PVC 不立即创建 PV，而是等到有 Pod 真正要挂载它时才创建，且**调度器会把 Pod 调度到与 PV 所在区域/节点匹配的节点上**。

**为什么重要**：`Immediate` 模式下，调度器选节点时还不知道 PV 在哪，可能把 Pod 调度到没有该存储的节点 → Pod 卡在 `ContainerCreating` → 报 `FailedAttachVolume`。`WaitForFirstConsumer` 从机制上消除了这个问题。

这个特性直接支撑了拓扑感知调度：有 zone 亲和性的 Pod 会和它的 PVC 落在同一个 zone。

### 6.3 hostPath 与本地 PV

```yaml
volumes:
- name: data
  hostPath:
    path: /mnt/data
    type: DirectoryOrCreate
```
**hostPath 把节点上的目录直接挂进 Pod**，绕过 StorageClass 和配额，Pod 可以读写节点上任意路径。**生产环境禁止使用**（配 `path: /` 就是给 Pod 节点 root 权限）。

**`type` 取值**：`""`（不检查）、`DirectoryOrCreate`、`Directory`、`FileOrCreate`、`File`、`Socket`。不写 `type` 且路径不存在时，**Pod 永久卡在 `ContainerCreating`**，报 `hostPath type check failed`。

### 6.4 读写模式与访问模式

```yaml
accessModes:
- ReadWriteOnce    # RWO：只能被一个节点以读写方式挂载
- ReadOnlyMany     # ROX：多个节点只读
- ReadWriteMany    # RWX：多个节点读写
```

**关键认知**：访问模式是**节点级**的限制，不是 Pod 级。一个 RWO 的 PVC 可以被同一个节点上的多个 Pod 挂载。

**常见生产选型**：MySQL/PostgreSQL 单主 → RWO + block storage；多副本读 → ROX + 共享文件系统（NFS/EFS/CephFS）；多副本读写 → RWX（NFS 的 RWX 有性能与文件锁问题，CephFS/FSX/EFS 更好）。

**读写模式不是"保护"**：底层是 block storage 而你声明 RWX，多数 provisioner 会拒绝创建或降级。

### 6.5 PVC 删除后的数据命运

| Policy | 行为 | 后果 |
|---|---|---|
| `Retain` | 删 PVC，PV 保留，状态变 Released | **数据还在**，但需手工清理 PV 才能重新绑定 |
| `Delete` | 删 PVC，同时删掉后端存储 | **数据没了** |

**这是最危险的运维操作之一**：`kubectl delete pvc xxx` 可能直接删掉生产数据库的数据。

**更隐蔽的坑**：删掉一个正在被 Pod 使用的 PVC，Pod **不会立刻失败**——挂载已建立，内核里的文件还在。**直到 Pod 重启，数据才彻底消失。** 这个"延迟爆炸"是生产事故的经典剧本。

**恢复 Released 状态的 PV**：
```bash
kubectl patch pv pv-1 -p '{"spec":{"claimRef":null}}'
```
**注意**：`claimRef: null` 的 PV 是**立刻可被任何 PVC 绑定**的，这个时间窗口有风险。

---

## 第 7 章　调度与资源管理

### 7.1 调度的完整流程

```
Pod 被创建（API Server 写入 etcd）
   ▼
Scheduler 通过 watch 收到事件
   ▼
① 过滤（Filter）：剔除不满足条件的节点
   - 资源是否够（requests 之和 vs 可分配）
   - nodeSelector / node affinity 是否匹配
   - taint 是否被容忍
   - volume 是否能在该节点绑定
   - 端口是否冲突
   ▼
② 打分（Score）：给剩下的节点打分
   - 资源利用率均衡（少者优）
   - 拓扑分布（跨 zone 打散）
   - 亲和性偏好（preferredDuringScheduling）
   ▼
③ 绑定（Bind）：选最高分的节点，写入 Pod.spec.nodeName
```

**最常见的调度失败原因（按频率）**：
1. `Insufficient cpu` / `Insufficient memory` —— requests 超过节点可分配量。
2. `node(s) had untolerated taint` —— 节点有 taint 而 Pod 没有对应 toleration。
3. `node(s) didn't match Pod's node affinity/selector` —— 标签不匹配。
4. `node(s) didn't match pod topology spread constraints` —— 拓扑分布约束冲突。
5. `pod has unbound immediate PersistentVolumeClaims` —— 存储绑定问题。

**另外两类在准入会更早拦截**（见 L02 关卡）：
- `exceeded quota` —— ResourceQuota 在**准入阶段**拒绝，Pod 根本不进调度器视野。
- 命名空间级限制。

**排查调度失败的黄金命令**：
```bash
kubectl describe pod <pod> | grep -A20 Events
kubectl get pod <pod> -o jsonpath='{.spec.nodeSelector}{"\n"}{.spec.affinity}{"\n"}{.spec.tolerations}{"\n"}{.spec.topologySpreadConstraints}'
```

### 7.2 taint 与 toleration

```bash
kubectl taint nodes quest-control-plane dedicated=ops:NoSchedule
```
格式：`key=value:effect`

**三种 effect**：
- `NoSchedule` —— 新 Pod 不调度上来，**已运行的 Pod 不动**。
- `PreferNoSchedule` —— 尽量不调度，但硬性资源不足时仍会调度。
- `NoExecute` —— 新 Pod 不调度，**且已运行的 Pod 会被驱逐**。

**toleration 的机制**：它不是"允许调度"，而是"**容忍这个 taint**"。只有当 toleration 匹配了节点上的 taint（key/value/effect），该 taint 才不构成阻碍。

```yaml
tolerations:
- key: dedicated
  operator: Equal
  value: ops
  effect: NoSchedule
```

**常见误解**：以为加 toleration 就能调度到节点上。实际上 toleration 只解除 taint 阻碍，**其他条件（资源、亲和性）仍然要满足**。

### 7.3 nodeSelector vs nodeAffinity

**nodeSelector**（简单精确）：
```yaml
nodeSelector:
  disktype: ssd
```
逻辑是 AND，只能匹配精确值。

**nodeAffinity**（表达"软硬"偏好）：
```yaml
affinity:
  nodeAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:   # 硬性要求
      nodeSelectorTerms:
      - matchExpressions:
        - key: topology.kubernetes.io/zone
          operator: In
          values: [zone-a, zone-b]
    preferredDuringSchedulingIgnoredDuringExecution:   # 软偏好（打分加权）
      - weight: 100
        preference:
          matchExpressions:
          - key: topology.kubernetes.io/zone
            operator: In
            values: [zone-a]
```
**关键区别**：`required` 不满足 → 节点被**过滤**（调度不上去）；`preferred` 不满足 → 节点仍可被选，只是打分低。`IgnoredDuringExecution` 意味着**Pod 跑起来后即使节点标签变了也不会重新调度**（避免抖动），但也意味着改了标签需重启 Pod 才生效。

### 7.4 Pod 拓扑分布约束

生产上做"打散"的现代方式，比反亲和性更精确：

```yaml
spec:
  topologyKey: topology.kubernetes.io/zone
  maxSkew: 1
  whenUnsatisfiable: DoNotSchedule
  labelSelector:
    matchLabels:
      app: web
```
**语义**：在 `topologyKey` 划分的每个域里，带有 `app=web` 标签的 Pod 数量差异不能超过 `maxSkew`。

**`whenUnsatisfiable`**：`DoNotSchedule`（硬性，打散不了就不调度）/ `ScheduleAnyway`（软性，优先打散但不满足也接受，只是扣分）。

**举例（4 个 Pod，3 个 zone，maxSkew=1）**：zone-a: 2、zone-b: 1、zone-c: 1 → maxSkew = 2-1 = 1，成立。若 `maxSkew: 0` 则不满足（要求完全均匀）。

**为什么 `maxSkew: 1` 而不是 0**：zone 数量通常不能整除 Pod 数量，允许 1 的差异是现实的。

### 7.5 资源计算：CPU 与内存单位

**CPU 单位**：`1` = 1 核 = 1000m；`100m` = 0.1 核；`500m` = 0.5 核。
**内存单位**：`Mi` = 1024²；`Gi` = 1024³；`M`/`G` = 十进制。

**经典坑**：`1G`（十进制）= 1000MB，而 `1Gi` = 1073.7MB。**容器内存 limit 上用 `1G` 比 `1Gi` 少约 7%。** 建议统一用 `Mi`/`Gi`。

**CPU limit 的 throttling 机制**：cgroup v2 用 CFS 配额。limit 是 `500m` 时，每 100ms 周期给 50ms CPU 时间。容器在某个周期内用满了就被 **throttle 到下一个周期**，即使节点 CPU 空闲。

**这就是「CPU limit 设太小导致 P99 延迟飙升」的原因**，即使节点整体不忙。

**确认 throttling**：看 `container_cpu_cfs_throttled_periods_total` 指标（cAdvisor 提供），它告诉你被 throttle 了多少个周期。

**实践建议**：
- Web 服务：requests = limits 的 50%~100%，避免 throttling。
- 批处理：requests 低，limits 高或不限。
- **关键服务设 `requests == limits`**（Guaranteed QoS），保证 CPU 不被 throttle 且节点压力下不被优先驱逐。

### 7.6 节点资源与 allocatable

```bash
kubectl describe node quest-worker
# Capacity:
#   cpu:                8
#   memory:             16316216Ki
#   pods:               110
# Allocatable:
#   cpu:                8
#   memory:             15781024Ki
#   pods:               110
```
**Capacity vs Allocatable 的差异**：系统组件（kubelet、kube-proxy、容器运行时、Pod CIDR 预留）占用一部分资源。**调度器用的是 allocatable。**

`pods: 110` 是节点能跑的最大 Pod 数。

**注意单位不一致**：CPU 是核数，内存是 Ki。**Pod 里写 `cpu: "1"` 是 1 核，但 `memory: "1Gi"` 是 1GiB。**

---

## 第 8 章　StatefulSet 与工作负载进阶

### 8.1 五种工作负载的选型

| 类型 | 适用场景 | 关键特性 |
|---|---|---|
| Deployment | 无状态服务 | 副本可互换，随机名字，滚动更新 |
| StatefulSet | 有状态服务（DB、MQ） | 稳定标识、顺序部署、稳定存储、优雅删除 |
| DaemonSet | 每个节点一个 | 节点级守护进程（日志收集、监控 agent） |
| Job | 一次性任务 | 跑到成功或失败即结束，可重试 |
| CronJob | 定时任务 | 按 cron 表达式创建 Job，有并发策略 |

### 8.2 StatefulSet 的四个保证

```yaml
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: mysql
spec:
  serviceName: mysql-headless    # 必须是无头 Service
  replicas: 3
  selector:
    matchLabels:
      app: mysql
  template:
    metadata:
      labels:
        app: mysql
    spec:
      terminationGracePeriodSeconds: 60
      containers:
      - name: mysql
        image: mysql:8.0
        env:
        - name: MY_POD_NAME
          valueFrom:
            fieldRef:
              fieldPath: metadata.name
        volumeMounts:
        - name: data
          mountPath: /var/lib/mysql
  volumeClaimTemplates:            # 每个 Pod 独占一个 PVC
  - metadata:
      name: data
    spec:
      accessModes: [ReadWriteOnce]
      resources:
        requests:
          storage: 1Gi
```

**保证 1：稳定网络标识**。每个 Pod 的 DNS 名是 `mysql-0.mysql-headless.default.svc.cluster.local`。**即使 Pod 重建换了 IP，DNS 名不变。** 依赖 `serviceName` 指向 Headless Service。

**保证 2：顺序部署与优雅终止**。启动按序号 0,1,2 **顺序**创建，每个必须 Ready 才下一个；终止按**倒序**。`podManagementPolicy`：`OrderedReady`（默认，主从/集群初始化必须用）/ `Parallel`。

**保证 3：稳定存储**。`volumeClaimTemplates` 为每个 Pod 创建专属 PVC（`data-mysql-0`、`data-mysql-1`）。**Pod 重建后重新挂载同一个 PVC，数据还在。**

**保证 4：稳定 Pod 名**。Pod 名固定为 `mysql-0`，不是随机后缀。

### 8.3 `fieldRef` 环境变量

```yaml
env:
- name: MY_POD_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: MY_NODE_NAME
  valueFrom:
    fieldRef:
      fieldPath: spec.nodeName
- name: MY_POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
```
**可用字段**：`metadata.name`、`metadata.namespace`、`metadata.uid`、`metadata.labels['key']`、`metadata.annotations['key']`、`spec.nodeName`、`status.hostIP`、`status.podIP`、`status.podIPs`。

这是 StatefulSet 实现"知道自己是谁"的基础——MySQL 用它决定自己该是 master 还是 replica。

### 8.4 DaemonSet

```yaml
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: node-exporter
spec:
  selector:
    matchLabels:
      app: node-exporter
  template:
    metadata:
      labels:
        app: node-exporter
    spec:
      tolerations:
      - operator: Exists
      hostNetwork: true
      containers:
      - name: exporter
        image: prom/node-exporter
        ports:
        - containerPort: 9100
          hostPort: 9100
```

**必须处理控制面节点的 taint**：控制面节点有 `node-role.kubernetes.io/control-plane:NoSchedule`，DaemonSet 默认不会调度到那里。加 `tolerations: [{operator: Exists}]` 就能全节点覆盖。

`hostNetwork: true` 让容器直接用节点网络命名空间，`hostPort: 9100` 把端口暴露到节点。

### 8.5 Job 与 CronJob

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: data-import
spec:
  completions: 3          # 需要成功完成 3 次
  parallelism: 2          # 最多 2 个并行
  backoffLimit: 4         # 失败重试 4 次
  activeDeadlineSeconds: 600
  ttlSecondsAfterFinished: 300
  template:
    spec:
      restartPolicy: Never    # 必须 Never 或 OnFailure
      containers:
      - name: importer
        image: my-importer:1.0
```

**Job 的重试语义**：`backoffLimit` 是**容器失败的重试次数**，不是 Pod 失败次数。同一个 Pod 内的容器重启由 `restartPolicy` 控制。

```yaml
apiVersion: batch/v1
kind: CronJob
spec:
  schedule: "*/5 * * * *"
  concurrencyPolicy: Forbid           # 上一个没跑完就不启动新的（生产应设）
  startingDeadlineSeconds: 300       # 超过 5 分钟还没启动就放弃这次
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 1
  timeZone: "Asia/Shanghai"          # K8s 1.27+
```
`concurrencyPolicy` 三种取值：`Allow`（默认，允许并发）、`Forbid`（不并发，**绝大多数生产场景应该用**）、`Replace`（取消正在跑的，启动新的）。

**`timeZone` 很重要**：不设置时 CronJob 按 **UTC** 计算。"每天凌晨 3 点执行"实际会在北京时间 11:00 执行。这是国内生产环境的经典事故。

### 8.6 HPA（自动扩缩容）

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: web-hpa
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: web
  minReplicas: 2
  maxReplicas: 10
  metrics:
  - type: Resource
    resource:
      name: cpu
      target:
        type: Utilization
        averageUtilization: 70
  behavior:
    scaleDown:
      stabilizationWindowSeconds: 300     # 缩容前观察 5 分钟
      policies:
      - type: Percent
        value: 50
        periodSeconds: 60
```

**CPU 利用率的计算基数**：
```
utilization = (当前 CPU 使用量) / (requests.cpu 的总和)
```
**分母是 requests，不是 limit！** 如果 requests 是 100m、实际用了 200m → 利用率 200%，触发扩容。**不设 requests，HPA 无法计算利用率**（分母为 0），会报错。

**`stabilizationWindowSeconds`**：取历史窗口内的**最大值**作为期望值——**缩容比扩容保守**。扩容立刻生效，缩容要等窗口内最"忙"的那一刻过去。这是防抖动的关键，生产上应该配。

**HPA 的实际依赖**：需要 `metrics-server`（或 Prometheus + KEDA）。没有它，HPA 的 resource 指标类型会报 `failed to get cpu utilization: unable to get metrics for resource cpu`。

---

## 第 9 章　发布策略与版本控制

### 9.1 三种发布策略对比

| 策略 | 原理 | 优点 | 缺点 | 爆炸半径 |
|---|---|---|---|---|
| 滚动更新 | 逐批替换 | 资源省 | 慢、版本混杂 | 小 |
| 蓝绿 | 两套环境整体切换 | 回滚秒级 | 双倍资源 | 大（切换瞬间全量） |
| 金丝雀 | 小比例先发 | 风险最小 | 需精细流量控制 | 最小 |

### 9.2 蓝绿发布（K8s 原生实现）

```bash
kubectl apply -f deploy-blue.yaml
kubectl apply -f deploy-green.yaml
kubectl get pods -l version=green   # 验证绿版本健康
kubectl patch svc web -p '{"spec":{"selector":{"version":"green"}}}'
```
**关键点**：切的是 **Service 的 selector**，不是 Pod。selector 一改，EndpointSlice 立刻重算，流量瞬间切走。**回滚**：再 patch 回去，秒级。

**蓝绿的真实代价**：
- 资源翻倍。
- **数据库迁移不兼容是致命问题**——蓝绿只切流量，不解决 schema 变更。必须用「扩展-收缩模式」（先加新列、双写、再切读、再删旧列）。

### 9.3 金丝雀与流量切分

**方式一：调整副本数比例**（最简单）。Service 的负载均衡按后端数量**随机**分配（不是严格轮询）。10 个后端时给 canary 1 个 → 约 10% 流量。

**这个"约"字很重要**：随机的，实际比例有波动。**对精确比例有要求时必须用 Istio/服务网格。**

**方式二：Istio 金丝雀**（真正的按权重路由）：
```yaml
apiVersion: networking.istio.io/v1alpha3
kind: VirtualService
spec:
  hosts: [web]
  http:
  - route:
    - destination:
        host: web
        subset: stable
      weight: 90
    - destination:
        host: web
        subset: canary
      weight: 10
```

### 9.4 配置版本控制（GitOps）

**为什么需要**：如果用 `kubectl apply` 手工改集群，集群状态就和 Git 分叉了。

**Argo CD 的核心概念**：
```yaml
apiVersion: argoproj.io/v1alpha1
kind: Application
spec:
  source:
    repoURL: https://github.com/myorg/k8s-config.git
    path: apps/web
    targetRevision: main
  destination:
    server: https://kubernetes.default.svc
    namespace: production
  syncPolicy:
    automated:
      selfHeal: true          # 有人手工改了集群，自动改回去
      prune: true            # 删掉 Git 里没有的资源
```

**`selfHeal: true` 是 GitOps 的灵魂**：它把"集群实际状态"强制拉回"Git 声明状态"，**这就是 reconcile loop 的思想在集群层的应用**。

**Sync Wave**（控制同步顺序）：
```yaml
metadata:
  annotations:
    argocd.argoproj.io/sync-wave: "0"
```
解决"应用启动时依赖的 CRD / ConfigMap / 数据库还没准备好"的问题。

### 9.5 Ingress vs Gateway API

| | Ingress | Gateway API |
|---|---|---|
| 规范状态 | v1（GA） | v1（GA since 1.29） |
| 表达能力 | HTTP(S) 路由 | L4/L7 路由、TCP、UDP |
| 未来方向 | 维护模式 | 官方推荐方向 |

**Gateway API 是新项目的推荐选择**。

---

## 第 10 章　安全

### 10.1 认证（Authentication）—— 你是谁

| 方式 | 机制 | 适用 |
|---|---|---|
| 客户端证书 | CA 签发的 cert，x509 身份 | 集群组件、服务账号 |
| ServiceAccount Token | 短期 JWT | Pod 调用 apiserver |
| 静态 Token / 静态密码 | Secret 中保存 | 简单场景，**不推荐** |
| OIDC / LDAP / SAML | 委托外部 IdP | 企业环境 |
| 匿名认证 | `system:anonymous` | 默认只允许读少量信息 |

**ServiceAccount Token 的现代变化**：K8s 1.24 起**不再自动创建 Secret 类型的 token**，改为投射的短期 token（默认 1 小时）。

```yaml
apiVersion: v1
kind: ServiceAccount
metadata:
  name: my-sa
---
apiVersion: v1
kind: Pod
spec:
  serviceAccountName: my-sa
  automountServiceAccountToken: false    # 不需要访问 apiserver 时关掉
```

**`automountServiceAccountToken: false` 是安全加固的常用手段**——减少集群内被攻破的 Pod 横向移动能力。

```bash
kubectl create token my-sa --duration=10m
```

### 10.2 授权（Authorization）—— RBAC

**RBAC 的四个核心概念**：Role/ClusterRole（规则集合）、RoleBinding/ClusterRoleBinding（绑定）、ServiceAccount（Pod 身份）、User/Group（人的身份）。

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-reader
  namespace: default
rules:
- apiGroups: [""]
  resources: ["pods", "services"]
  verbs: ["get", "list", "watch"]
- apiGroups: ["apps"]
  resources: ["deployments"]
  verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: pod-reader-binding
  namespace: default
subjects:
- kind: ServiceAccount
  name: my-sa
  namespace: default
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: pod-reader
```

**Role vs ClusterRole 的常见困惑点**：
- **Role** 只能在一个 namespace 内生效。
- **ClusterRole** 是集群范围的，但**通过 RoleBinding 引用它时，只在绑定的那个 namespace 内生效**。
- ClusterRoleBinding 才是全局生效。

**通配符的危险**：
```yaml
- apiGroups: ["*"]
  resources: ["*"]
  verbs: ["*"]
```
等于把整个集群交出去。**RBAC 审计必须检查这个。**

**`escalate` 与 `bind` 两个特殊动词**：
- `escalate` —— 创建/更新一个包含自己无权拥有的权限的角色。
- `bind` —— 绑定一个自己无权拥有的角色。
**这两个动词是 RBAC 提权的关键路径，审计时必须单独检查。**

**验证权限**：
```bash
kubectl auth can-i get pods
kubectl auth can-i --list
kubectl auth can-i --as=system:serviceaccount:default:my-sa delete pods
```

### 10.3 Pod Security Admission（PSA）

K8s 1.25+ 内置，分三级：

| 级别 | 要求 |
|---|---|
| `privileged` | 无限制 |
| `baseline` | 禁止特权容器、hostNetwork/hostPID/hostIPC、hostPath、危险 capabilities |
| `restricted` | baseline + 必须用非 root 用户、必须设 seccomp、禁止提权 capabilities |

```bash
kubectl label --overwrite ns production pod-security.kubernetes.io/enforce=restricted
```

**实际效果**：不合规的 Pod 被**直接拒绝创建**，Event 显示 `violates PodSecurity "restricted:latest"`。

**注意**：PSA 是**准入时的一次性检查**，不是持续监控。已存在的 Pod 不受影响。

### 10.4 Secret 管理进阶

| 方案 | 原理 | 优点 | 代价 |
|---|---|---|---|
| Sealed Secrets | 用 RSA 私钥加密的 Secret 提交到 Git | 简单 | 需要 controller 和私钥管理 |
| External Secrets Operator | 从 Vault/云 KMS 同步到集群 | 密钥不落 etcd | 需要外部服务 |
| CSI Secret Store | 容器启动时动态注入 | 不落 etcd | 需要 CSI 驱动 |
| etcd 静态加密 | apiserver 写入前加密 | 全面 | 性能损失、密钥轮换复杂 |

**etcd 静态加密**（保护所有 Secret）：写 `/etc/kubernetes/encryption-config.yaml`，apiserver 启动参数加 `--encryption-provider-config`。**注意**：启用后存量 Secret 需要重新加密（`kubectl get secrets -o json | kubectl replace -f -`）。

---

## 第 11 章　可观测性

### 11.1 四个支柱在 K8s 中的落点

| 支柱 | K8s 原生机制 | 生产工具 |
|---|---|---|
| 日志 | `kubectl logs`，容器 stdout/stderr | EFK / Loki / 云日志服务 |
| 指标 | metrics-server（仅资源指标） | Prometheus + Grafana |
| 事件 | `kubectl describe` 的 Events | 事件告警 |
| 链路 | 无（需应用埋点） | Jaeger / SkyWalking / OpenTelemetry |

**关键认知：K8s 原生的可观测性能力很弱。** metrics-server 只提供资源使用量（CPU/内存），不提供 QPS、延迟、错误率。**生产必须自己搭 Prometheus。**

### 11.2 日志

**容器日志在节点上的实际路径**：
```
/var/log/pods/<namespace>_<pod-name>_<uid>/<container-name>/0.log
```
**日志轮转由容器运行时负责**（containerd 默认 `max-size=100Mi, max-file=3`）。**日志写满磁盘是经典事故原因。**

**收集方式对比**：

| 方案 | 原理 | 优点 | 缺点 |
|---|---|---|---|
| node agent | 每节点收集 | 简单 | 慢、有延迟 |
| DaemonSet + 尾部采集 | 每节点跑 sidecar 跟文件 | 简单 | 资源占用 |
| 应用主动推送 | 应用直传日志平台 | 实时、无节点压力 | 改代码 |
| 日志运行平台 | 云厂商 Agent | 免运维 | 成本 |

**`kubectl logs` 的常用技巧**：
```bash
kubectl logs <pod> --since=10m               # 最近 10 分钟
kubectl logs <pod> --since=1h --timestamps   # 带时间戳
kubectl logs <pod> --tail=100                # 最后 100 行
kubectl logs <pod> --previous                 # 上一个容器实例的日志（崩溃后必用）
kubectl logs -l app=web --all-containers --prefix
kubectl logs -f <pod>                        # follow
```

**`--previous` 是排查 CrashLoop 的必备参数**，因为崩溃的容器实例被替换后，当前容器的日志是空的。

**黄金标准：应用日志写 stdout/stderr，不要写文件。** 写文件会带来容器重启丢日志、多副本日志分散、需要 sidecar 收集等一系列问题。

### 11.3 指标与 metrics-server

```bash
kubectl top nodes
# NAME              CPU(cores)   CPU%   MEMORY(bytes)   MEMORY%
# quest-worker          1250m    31%      980Mi          24%
```
逐字段读：
- `CPU(cores)` 是当前使用量（1.5 核 = 1500m）。
- **`CPU%` 的分母是 allocatable**（这里 4 核），所以 1250m / 4 = 31%。
- `MEMORY%` 分母同样是 allocatable。

**metrics-server 是 HPA 的前提**，通过 kubelet 的 Summary API 采集，**延迟约 15-60 秒**。

### 11.4 Prometheus 抓取的标准方式

```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: web
  namespace: monitoring
  labels:
    release: kube-prometheus-stack
spec:
  selector:
    matchLabels:
      app: web
  endpoints:
  - port: metrics
    path: /metrics
    interval: 30s
```
**前提**：应用需要暴露 `/metrics` 端点。

**给 Pod 加 Prometheus 注解（最简单）**：
```yaml
metadata:
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "8080"
    prometheus.io/path: "/metrics"
```

### 11.5 六个高价值告警

**K8s 环境特有的告警**（不属于四个黄金信号，但极其有效）：

1. **Pod 重启率**：`rate(kube_pod_container_status_restarts_total[5m]) > 0`
2. **容器 OOM**：`kube_pod_container_status_last_terminated_reason{reason="OOMKilled"} == 1`
3. **Pending Pod 数量**：`kube_pod_status_phase{phase="Pending"} > 0`
4. **PVC 空间不足**：需要 kubelet volume stats 指标
5. **节点 NotReady**：`kube_node_status_condition{condition="Ready",status="true"} == 0`
6. **CPU throttling**：`container_cpu_cfs_throttled_periods_total` 增长速率

**这 6 个告警覆盖了 K8s 线上事故的绝大部分。** 建议优先把它们做出来，再谈复杂的业务监控。

### 11.6 事件的注意事项

**Events 有 TTL（默认 1 小时）**，会过期消失。所以 `kubectl describe` 看不到历史事件。**关键事件应该被采集到日志系统。**

Events 也会限流：同一对象同一 Reason 的事件会被聚合计数（`count` 字段）。

---

## 第 12 章　集群搭建与运维

### 12.1 生产集群搭建方式对比

| 方式 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| kubeadm | 完全可控、社区标准 | 手动工作多 | 自建 IDC |
| 托管（EKS/ACK/TKE） | 少运维、自动升级 | 厂商锁定、成本高 | 绝大多数团队 |
| Kubespray | 声明式、可重复 | 仍需理解底层 | 大规模自建 |
| Cluster API | 集群即代码 | 复杂度高 | 多集群管理平台 |

### 12.2 kubeadm 的核心概念

```bash
kubeadm init --config kubeadm-config.yaml
```
**生成的组件**：`/etc/kubernetes/manifests/` 里的静态 Pod —— **控制面组件本身也是 Pod**，由 kubelet 直接管理（不走 apiserver 调度，因为 apiserver 不能调度自己）。

`kubeadm join` 用的 token + CA hash。

**kubeadm 的重要设计**：控制面组件以 **static pod** 形式运行。**`kubectl get pod -n kube-system` 能看到它们，但它们的重启由 kubelet 直接管，不走 Deployment 逻辑。**

### 12.3 证书管理

```bash
kubeadm certs check-expiration
kubeadm certs renew all
```
**所有组件证书默认 1 年过期。** 生产上必须：
1. 设置监控告警（提前 30 天）。
2. 自动化续期。
3. **证书过期是灾难性故障**——apiserver 证书过期，所有客户端连接失败，整个集群不可用。

这是"平时没事、出事全瘫"的典型。

### 12.4 升级流程

```bash
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data
kubeadm upgrade plan
kubeadm upgrade apply v1.37.1
apt-get install -y kubelet=1.37.1-00 kubectl=1.37.1-00
kubectl uncordon <node>
```
**升级顺序铁律：先升级 control-plane，再升级 worker。** 反过来做，节点上的新版本 kubelet 会连不上老版本 apiserver。

**版本偏差规则**：apiserver 与 kubelet 版本相差不能超过一个 minor 版本。

### 12.5 集群安全基线

```bash
# 1. 禁止 Pod 访问 apiserver（除了特定 SA）
# 2. 开启 audit log
# 3. 开启 encryption at rest
# 4. 关闭 kubelet 的 --anonymous-auth
# 5. 禁用 dashboard 的默认 token
# 6. NetworkPolicy 默认拒绝
# 7. RBAC 审计：找出 cluster-admin 绑定
kubectl get clusterrolebindings -o json | \
  jq -r '.items[] | select(.roleRef.name=="cluster-admin") | .subjects'
```

### 12.6 备份与恢复

**必须备份的三样东西**：

1. **etcd 快照**（集群状态）：
```bash
ETCDCTL_API=3 etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/kubernetes/pki/etcd/ca.crt \
  --cert=/etc/kubernetes/pki/etcd/server.crt \
  --key=/etc/kubernetes/pki/etcd/server.key \
  snapshot save /backup/etcd-$(date +%F).db
```
2. **集群资源定义**（用 Velero 或 Git）。
3. **持久化数据**（Velero + CSI snapshot 或存储厂商快照）。

**etcd 快照必须定期做，并实际演练过恢复。** 没演练过的备份等于没有备份。

---

## 第 13 章　进阶与精通

### 13.1 服务网格（Service Mesh）

**它解决的问题**：微服务间的流量治理（mTLS 加密、超时、重试、熔断、流量镜像、金丝雀）如果每个业务方自己实现，会出现"每个服务一套重试逻辑"，最终雪崩。

**核心组件**：Sidecar 代理（Envoy）、控制平面（Istio 的 istiod）、CRD（VirtualService、DestinationRule、Gateway、ServiceEntry）。

**代价**：每个 Pod 多一个容器的内存（通常 30-50MB）和延迟。

**适用判断**：团队超过 5 个微服务，或有跨团队统一的流量治理需求时，收益开始超过成本。**小团队上 Istio 通常是过度工程。**

### 13.2 Operator 模式

**Operator = CRD + Controller**，把运维领域的知识编码成 Kubernetes 控制器。

**例子**：cert-manager 管理证书的自动签发和续期；Prometheus Operator 管理 Prometheus 实例；External Secrets Operator 同步密钥。

**自己写 Operator 需要什么**：CRD 定义（`apiextensions.k8s.io/v1`）、Controller（用 controller-runtime 库）、RBAC、Leader Election、**Finalizer 处理**。

**Finalizer 机制**：解决"资源删除前需要做清理"的问题。删除时 apiserver 把 `metadata.finalizers` 设为非空，控制器做清理后移除 finalizer，资源才真正消失。**如果控制器挂了，资源会卡在 Terminating。**

### 13.3 DRA（Dynamic Resource Allocation，K8s 1.34 GA）

**新一代设备分配**（GPU、NIC、RDMA 等）。相比传统 Device Plugin：
- 传统：Device Plugin 是 DaemonSet，只能静态报告资源。
- **DRA**：通过 `ResourceClaim` / `ResourceSlice` 声明式地请求设备，调度器直接参与决策，支持按属性选择。

```yaml
apiVersion: resource.k8s.io/v1
kind: ResourceClaim
metadata:
  name: gpu-claim
spec:
  devices:
    requests:
    - name: gpu
      exactly:
        deviceClassName: gpu.example.com
```

**学习时机**：现在不必精通，但要知道它的存在，因为未来的 GPU 集群会全面转向 DRA。

### 13.4 性能优化清单

**调度层面**：拓扑分布约束打散；PriorityClass；合理设置 requests（影响装箱密度）；`schedulerName` 用自定义调度器（如 Volcano 批调度）。

**运行时层面**：CPU limit 不要设太死（防 throttle）；镜像用 distroless/minimal（减小攻击面和拉取时间）；容器里不要写日志文件；延迟敏感型工作负载用 HugePages / TopologyManager。

**网络层面**：用 eBPF 模式（cilium）替代 iptables；会话亲和减少跨节点流量；内部流量走 Service 而不是 Ingress。

### 13.5 学习路径建议（时间投入参考）

**第一阶段：入门（1-2 周）**
- 掌握 kubectl 核心命令。
- 部署 Pod、Deployment、Service，做通一次完整链路。
- 玩 L01-L03。

**第二阶段：进阶（3-4 周）**
- 配置管理、存储、调度、资源管理。
- 滚动更新与回滚。
- 玩 L04-L07。

**第三阶段：生产化（4-6 周）**
- 安全、可观测性、排障方法论。
- 学会看 Events、退出码、节点 Condition。
- 玩 L08-L11。

**第四阶段：运维与精通（持续）**
- 集群搭建、升级、备份恢复。
- 服务网格、Operator、自定义控制器。
- 对照本文第 12、13 章补齐关卡未覆盖的主题。

**核心建议**：**K8s 的学习不能靠看文档，必须靠"把它弄坏再修好"。** 每一关的验收命令都要亲手敲一遍，每一关的思考题都要能口头复述。

---

# 第二部分　全技术栈路线（新增）

前面 13 章是 Kubernetes 的。资深 SRE 的现场不全是 k8s 的，
下面按技术栈给出同样的路线：**每一栈都先讲机制，再讲怎么观察，最后讲怎么判**。

阅读顺序建议：**先学第 14-17 章（主机、网络、数据库、中间件）**，
它们是所有上层技术的地基；再学第 18-19 章（运行时、发布）。
Kubernetes 那 13 章仍然要学——它是「编排」这一层的地基。

## 第 14 章　主机与系统

**这一章要建立的能力**：拿到一台机器，能在五分钟内说清「它的瓶颈在哪个资源上」。

1. **负载与 CPU 的关系**：load average 统计的是等调度的任务数，不是 CPU 使用率。
   `r` 大 `wa` 小是 CPU 瓶颈，`r` 小 `wa` 大是 IO 瓶颈——这两条要背下来。
2. **内存的三种死法**：真正用完（OOM killer）、换页变慢（si/so 非零）、
   堆外泄漏（堆很空但 RSS 涨）。
3. **磁盘的两层空间**：block 与 inode。只看 `df -h` 会得出「不可能满」的错误结论。
4. **句柄的两级上限**：进程级 ulimit 与系统级 fs.file-max，
   以及「句柄泄漏」与「正常高占用」怎么区分。
5. **进程数限制**：cgroup 的 pids.max，以及为什么它与 CPU/内存无关。

对应关卡：第 5 幕。知识点分组「主机与系统」。

## 第 15 章　网络与接入

**这一章要建立的能力**：看到一个 5xx 或一个超时，能在三十秒内决定往哪个方向查。

1. **502 与 504**：上游回了错 vs 上游没回。方向完全相反。
2. **拒绝与超时**：应用层问题 vs 网络层问题。
3. **DNS**：解析链路、TTL、负缓存，以及「解析慢」与「解析放错了位置」的区别。
4. **TLS**：证书的三个时间点与四种失效形态，以及时钟漂移如何伪装成证书问题。
5. **丢包与重传**：为什么「CPU 空闲但很慢」可能是链路问题。

对应关卡：第 6 幕。知识点分组「网络与接入」。

## 第 16 章　数据库与缓存

**这一章要建立的能力**：看到「慢 + CPU 空闲」或「连接打满」，能分辨是哪一侧的问题。

1. **锁属于事务**：长事务持锁的后果，以及为什么慢查询日志看不到等锁的语句。
2. **KILL 与 KILL QUERY**：只取消语句不释放锁，这是最容易自我欺骗的地方。
3. **执行计划**：type 列是第一判据，key 有值不代表走得快。
4. **连接数**：Threads_connected 与 Threads_running 的组合告诉你这是泄漏还是负载。
5. **主从延迟**：主库上的一次大事务足以让从库追几十分钟。
6. **Redis 大 key 与内存淘汰**：单线程模型下大 key 阻塞全局；
   淘汰不是优化，是把缓存问题转移给数据库。

对应关卡：第 7 幕。知识点分组「数据库与缓存」。

## 第 17 章　消息与中间件

**这一章要建立的能力**：能区分「消费慢」「消费者死了」「消息倾斜」三种完全不同的滞后。

1. **滞后看趋势**：两次采样的 CURRENT-OFFSET 增量，而不是 LAG 的绝对值。
2. **重平衡风暴**：心跳超时小于单条消息处理耗时的恶性循环。
3. **分区倾斜**：一个分区吃掉全部流量，加消费者无用。
4. **至少一次与幂等**：offset 提交与业务处理之间的窗口，以及幂等该做在哪一层。
5. **反压链**：积压如何在下游引发数据库被打垮。

对应关卡：第 8 幕。知识点分组「消息与中间件」。

## 第 18 章　运行时与性能

**这一章要建立的能力**：指标全绿但接口慢的时候，还有手段能定位。

1. **GC 频率看差值**：累计值说明不了频率，绝对值要结合运行时长看。
2. **堆内堆外分开**：为什么加 -Xmx 对堆外泄漏完全无效。
3. **线程池打满**：先看线程在等什么，再考虑加线程。
4. **死锁是可判定的**：jstack 直接给出环；「CPU 归零」不是充分证据。
5. **连接池耗尽 vs 数据库打满**：方向相反，症状相似。
6. **CPU 热点**：多次采样统计栈顶，而不是一次快照。

对应关卡：第 9 幕。知识点分组「运行时与性能」。

## 第 19 章　发布与变更

**这一章要建立的能力**：故障发生后能问出「这是哪次变更引起的」。

1. **配置漂移**：revision 相同不代表 config_hash 相同；错误率低不等于安全。
2. **依赖版本冲突**：升级一个库为什么会弄坏另一个模块。
3. **灰度的前提**：向后兼容；灰度是发现问题的地方，不是制造问题的地方。
4. **回滚的边界**：代码能回滚，数据层的变更通常不能。
5. **变更的放大效应**：单实例合理的配置，集群规模下会变成攻击流量。

对应关卡：第 10 幕。知识点分组「发布与变更」。

## 全技术栈的学习顺序建议

```
第 0 周   主机与系统（14 章）      ← 地基：所有东西都跑在机器上
第 1 周   网络与接入（15 章）
第 2 周   数据库与缓存（16 章）
第 3 周   消息与中间件（17 章）
第 4 周   运行时与性能（18 章）
第 5 周   发布与变更（19 章）
并行     Kubernetes（第 1-13 章）
```

**核心建议不变**：**排障能力不能靠看文档，必须靠"把它弄坏再修好"。**
每一栈的验收命令都要亲手敲一遍，每一关的判据都要能口头复述——
尤其是「为什么这条现象指向这个原因」这一句。
