"""网页版的关卡数据模型。

命令行版的核心是"玩家敲命令"，网页版（纯选项点击）的核心是
"玩家在给定的候选动作里挑对的那一个"。两者的判定内核是同一套：
都用 tools/engine.py 的 match_expectation 与 compute_score，
所以网页上看到的分数与命令行版完全一致。

这个模块做三件事：
  1. 把关卡 YAML 的 checks 编译成**有序的排查步骤**（steps）；
  2. 每一步给出若干**候选动作**（choices），其中只有一个是"有产出的"；
  3. 提供给前端的关卡摘要、原理页、复盘页数据。

## 步骤是怎么推导出来的

关卡 YAML 里的 checks 是无序的断言集合，但排查是**有顺序**的：
先看现象、再看事件、然后看具体对象、最后才动手修。
所以这里按 category 与命令类型排一个教学顺序：

  diagnosis  观察阶段——按"从宏观到微观"排：
             get pods（现象）→ get events（发生了什么）→
             describe pod / describe deployment（具体对象）→
             get endpoints / get quota / get nodes（周边关系）
  fix        修复阶段——按"改模板 → 改周边 → 缩容"的顺序
  no_red_herring  只在最后判，不作为步骤暴露

**候选动作的构成**：每一步的正确动作 + 2 到 4 个"看起来同样合理"的
错误动作。错误动作取自关卡 YAML 里显式声明的 red_herrings——
那些是课程作者写好的、真实事故里最常见的误判方向。
这样"选错"不是随机出错的，而是撞上了一个真实的思维陷阱。

**为什么给错动作也要返回输出**：选错不等于游戏结束。
玩家要看到"我选的动作把现场变成了什么样"，
这样错误选项才有教学价值。引擎本身就能算出来：
执行该命令后当前集群是什么状态，就返回什么。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

import yaml

from engine import Check, Level

# 观察阶段的教学顺序：先看现象，再看事件，然后逐层深入。
# 顺序即"从粗到细"，也即新手最容易照着走的排查路径。
DIAGNOSIS_ORDER = [
    ("get_pods", 10),
    ("get_events", 20),
    ("describe_pod", 30),
    ("describe_deployment", 35),
    ("describe_service", 37),
    ("get_endpoints", 40),
    ("get_quota", 45),
    ("get_nodes", 47),
    ("get_configmaps", 50),
    ("get_leases", 52),
    ("logs", 60),
    ("other", 90),
]

FIX_ORDER = [
    ("set_env", 10),
    ("set_image", 20),
    ("patch", 30),
    ("apply", 40),
    ("scale", 50),
    ("other", 90),
]

# 候选动作池：按"这一步该做什么"给出贴近真实排障的其它动作。
# 这些不是随机凑数的，每一条都是同阶段里真实会想到的下一个动作。
COMMON_CHOICES: Dict[str, List[str]] = {
    "get_pods": [
        "kubectl get pods -n {ns}",
        "kubectl get pods -n {ns} -o wide",
    ],
    "get_events": [
        "kubectl get events -n {ns}",
        "kubectl describe deployment -n {ns}",
    ],
    "describe_pod": [
        "kubectl describe pod -n {ns}",
        "kubectl logs -n {ns}",
    ],
    "describe_deployment": [
        "kubectl get deployment -n {ns}",
        "kubectl get deployment -n {ns} -o yaml",
    ],
    "describe_service": [
        "kubectl get svc -n {ns}",
        "kubectl get endpoints -n {ns}",
    ],
    "get_endpoints": [
        "kubectl get svc -n {ns}",
        "kubectl get pods -n {ns}",
    ],
    "get_quota": [
        "kubectl get resourcequota -n {ns}",
        "kubectl get nodes",
    ],
    "get_nodes": [
        "kubectl get pods -n {ns}",
        "kubectl describe pod -n {ns}",
    ],
    "get_configmaps": [
        "kubectl get configmaps -n {ns}",
        "kubectl describe deployment -n {ns}",
    ],
    "get_leases": [
        "kubectl get pods -n {ns}",
        "kubectl get events -n {ns}",
    ],
    "logs": [
        "kubectl logs -n {ns}",
        "kubectl describe pod -n {ns}",
    ],
}


def _classify(command: str) -> str:
    """给一条 kubectl 命令归类，用于排序与挑选候选动作。"""
    c = (command or "").strip()
    if "set env" in c:
        return "set_env"
    if "set image" in c:
        return "set_image"
    if c.startswith("kubectl patch") or c.startswith("kubectl apply"):
        return "patch" if "patch" in c else "apply"
    if "scale" in c:
        return "scale"
    if "describe pod" in c:
        return "describe_pod"
    if "describe deployment" in c:
        return "describe_deployment"
    if "describe service" in c or "describe svc" in c:
        return "describe_service"
    if "get pods" in c or "get pod " in c:
        return "get_pods"
    if "get events" in c:
        return "get_events"
    if "get endpoints" in c:
        return "get_endpoints"
    if "get quota" in c or "get resourcequota" in c:
        return "get_quota"
    if "get nodes" in c:
        return "get_nodes"
    if "get configmap" in c:
        return "get_configmaps"
    if "get lease" in c:
        return "get_leases"
    if "logs" in c:
        return "logs"
    return "other"


def _order_of(command: str, table: List[Tuple[str, int]]) -> int:
    kind = _classify(command)
    for name, rank in table:
        if name == kind:
            return rank
    return table[-1][1]


def _dedupe(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for it in items:
        key = it.strip()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _red_herring_commands(level: Level) -> List[str]:
    """把关卡里声明的红鲱鱼转成"玩家可能会敲的"命令。

    红鲱鱼在 YAML 里是自然语言（"以为 Pod 有问题，重启 Pod、重建 Deployment"），
    这里为每条配一个对应的命令形态，让它成为一个可点的、真的能跑的动作。
    """
    raw = level.raw.get("incident", {}).get("red_herrings") or []
    ns = level.raw.get("lab", {}).get("namespace", "ecommerce-prod")
    out: List[str] = []
    for item in raw:
        if isinstance(item, dict):
            what = str(item.get("what", ""))
        else:
            what = str(item)
        low = what.lower()
        if "重启" in what or "restart" in low or "重建" in what:
            out.append("kubectl get pods -n %s" % ns)
        elif "扩容" in what or "scale" in low or "副本" in what:
            out.append("kubectl scale deployment -n %s --replicas=5" % ns)
        elif "镜像" in what or "image" in low:
            out.append("kubectl set image deployment -n %s app=app:latest" % ns)
        elif "日志" in what or "log" in low:
            out.append("kubectl logs -n %s" % ns)
        elif "内存" in what or "memory" in low or "oom" in low:
            out.append("kubectl top pods -n %s" % ns)
        elif "节点" in what or "node" in low:
            out.append("kubectl get nodes")
        elif "dns" in low or "core" in low or "解析" in what:
            out.append("kubectl get pods -n %s -o wide" % ns)
        elif "端口" in what or "port" in low:
            out.append("kubectl get svc -n %s" % ns)
        elif "回滚" in what or "rollback" in low:
            out.append("kubectl rollout undo deployment -n %s" % ns)
        elif "探针" in what or "probe" in low:
            out.append("kubectl describe deployment -n %s" % ns)
        elif "配额" in what or "quota" in low:
            out.append("kubectl get resourcequota -n %s" % ns)
        else:
            out.append("kubectl get pods -n %s" % ns)
    return _dedupe(out)


def build_steps(level: Level) -> List[Dict[str, Any]]:
    """把关卡的 checks 编译成有序的排查步骤。

    每一步的形状：
      {
        "id":         步骤标识（用于前端做 key）
        "kind":       diagnosis | fix
        "title":      这一步在做什么（中文，给玩家看）
        "command":    正确动作的命令
        "description":这一条断言在说什么（来自 check.description）
        "check_ids":  对应的 check id 列表
        "choices":    候选动作列表，每项 {command, label, correct}
        "hint":       这一步的提示（若有）
      }

    **同一条命令可能对应多条断言**（比如 L01 有两条断言都靠 get events）。
    所以这里先按命令聚合，再排序——否则玩家会看到两个一模一样的步骤，
    每个只差一点，纯属噪音。
    """
    ns = level.raw.get("lab", {}).get("namespace", "ecommerce-prod")
    rh_cmds = _red_herring_commands(level)
    hints = level.raw.get("hints") or {}
    hint_texts = []
    for k in sorted(hints.keys(), key=lambda x: str(x)):
        v = hints[k]
        if isinstance(v, dict):
            hint_texts.append(str(v.get("text", "")))
        else:
            hint_texts.append(str(v))

    steps: List[Dict[str, Any]] = []

    diag_groups = _group_by_command(
        [c for c in level.checks if c.category == "diagnosis"], DIAGNOSIS_ORDER)
    for idx, (command, checks) in enumerate(diag_groups):
        steps.append({
            "id": "d%d" % idx,
            "kind": "diagnosis",
            "title": _diagnosis_title(checks[0]),
            "command": command,
            "description": "\n".join(c.description or c.name for c in checks),
            "check_ids": [c.id for c in checks],
            "choices": _choices_for(command, rh_cmds, ns),
            "focus": FOCUS.get(_classify(command), FOCUS["other"]),
            "hint": hint_texts[0] if idx == 0 and hint_texts else "",
        })

    # ---- 修复阶段：只有一步 -------------------------------------------
    #
    # 这里与前面的诊断步骤结构上不同，原因是**修法不是"查"出来的，是"选"出来的**。
    # 关卡 YAML 里的 fix 类 check 全部是**验证**命令（get pods / get endpoints），
    # 它们不是修复动作，只是用来确认"修好了"。
    # 真正的修复动作在 solution.fix_command 里。
    #
    # 所以网页上正确的玩法是：
    #   1. 若干步诊断（每步从候选里挑一条去查）
    #   2. **一步修复**（从候选修复动作里挑一条去改）
    #   3. 自动验证（不需要玩家点，跑一遍 fix 类 check 确认）
    #
    # 如果把验证命令也做成"让玩家点"的步骤，玩家会看到"请你选择一条命令
    # 来看 Pod 状态"这种荒谬的步骤——那不是排查，是考试填空。
    fix_checks = [c for c in level.checks if c.category == "fix"]
    if fix_checks:
        fix_cmd = _solution_fix_command(level)
        steps.append({
            "id": "fix",
            "kind": "fix",
            "title": "动手修复",
            "command": fix_cmd,
            "description": "定位到根因之后，选择一个修复动作。",
            "check_ids": [c.id for c in fix_checks],
            "choices": _repair_choices(fix_cmd, rh_cmds, ns, _level_deployment_name(level)),
            "focus": FIX_FOCUS,
            "hint": hint_texts[1] if len(hint_texts) > 1 else "",
        })
    return steps


def _solution_fix_command(level: Level) -> str:
    """取出关卡声明的标准修复命令。

    normalize_level_doc 会把 solution 压成一个字符串（复盘文字 + 修复命令），
    但它把 fix_command 单独保留在 norm 的顶层，所以从 raw 里取。
    """
    cmd = level.raw.get("fix_command")
    if cmd:
        return str(cmd)
    sol = level.raw.get("solution")
    if isinstance(sol, dict):
        return str(sol.get("fix_command", "") or "")
    return ""


# 候选修复动作：每一类根因对应的正确修法，与几条真实的错误修法。
# 错误修法取自关卡的红鲱鱼——它们是真实事故里最常见的"改了没用"的动作。
REPAIR_ALTERNATIVES: Dict[str, List[str]] = {
    "set_env": [
        "kubectl set image deployment/{name} {container}=registry/{name}:latest",
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
    ],
    "set_image": [
        "kubectl set env deployment/{name} -n {ns} DEBUG=true",
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
    ],
    "patch": [
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
    "apply": [
        "kubectl scale deployment/{name} -n {ns} --replicas=5",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
    "scale": [
        "kubectl set env deployment/{name} -n {ns} DEBUG=true",
        "kubectl rollout undo deployment/{name} -n {ns}",
    ],
}


def _repair_choices(correct: str, red_herrings: List[str], ns: str,
                     dep_name: str = "") -> List[Dict[str, Any]]:
    """为修复步骤生成候选修复动作。

    候选只从**真的会改动集群**的动作里挑（set/patch/apply/scale/rollout）。
    观察类命令（get/logs）不能作为修复选项——
    那是"查"，不是"改"，放在这里会让玩家以为自己修了却什么都没发生。
    """
    choices: List[Dict[str, Any]] = [{
        "command": correct,
        "label": _short_label(correct),
        "correct": True,
    }]
    kind = _classify(correct)
    name = _target_name(correct) or dep_name
    if name in ("app", ""):
        name = dep_name or "app"
    container = _container_name(correct) or "app"
    picked: List[str] = []
    for tmpl in REPAIR_ALTERNATIVES.get(kind, []):
        cmd = tmpl.format(ns=ns, name=name, container=container)
        if cmd == correct or cmd in picked:
            continue
        if not _is_mutating(cmd) or not _is_wellformed(cmd):
            continue
        picked.append(cmd)
    # 红鲱鱼里只有"确实会改动集群"的命令才配当修复选项
    for cmd in red_herrings:
        if cmd == correct or cmd in picked:
            continue
        if not _is_mutating(cmd) or not _is_wellformed(cmd):
            continue
        picked.append(cmd)
        if len(picked) >= 3:
            break
    for cmd in picked[:3]:
        choices.append({
            "command": cmd,
            "label": _short_label(cmd),
            "correct": False,
        })
    # 至少给两个干扰项：只有一个干扰项会让"选错"变成送分题，
    # 玩家不需要理解任何东西，随便挑一个就有 50% 概率对。
    if len(choices) < 3:
        for tmpl in FALLBACK_DISTRACTORS:
            cmd = tmpl.format(ns=ns, name=name, container=container)
            if cmd == correct or any(c["command"] == cmd for c in choices):
                continue
            choices.append({
                "command": cmd,
                "label": _short_label(cmd),
                "correct": False,
            })
            if len(choices) >= 3:
                break
    return choices


# 兜底的干扰项：这些动作在任何一关里都是"改了但没用"的，
# 因为它们改的不是根因所在的那个维度。
FALLBACK_DISTRACTORS: List[str] = [
    "kubectl scale deployment/{name} -n {ns} --replicas=5",
    "kubectl rollout undo deployment/{name} -n {ns}",
    "kubectl set env deployment/{name} -n {ns} DEBUG=true",
    "kubectl set image deployment/{name} {container}=registry/{name}:latest",
]


def _is_wellformed(command: str) -> bool:
    """一条修复命令是否语法完整。

    候选动作会被玩家当成真的建议来读，语法残缺的命令会让人困惑
    （"kubectl set image deployment -n ns app=app:latest" 缺了目标名）。
    """
    c = (command or "").strip()
    if not c.startswith("kubectl "):
        return False
    if "set image" in c:
        parts = c.split()
        # set image 需要 <target> <container>=<image> 两段
        if len(parts) < 4:
            return False
        if "/" not in parts[2] and "=" not in parts[2]:
            return False
        if "=" not in parts[3]:
            return False
    if "set env" in c:
        if len(c.split()) < 4:
            return False
    if "rollout undo" in c:
        if "deployment/" not in c:
            return False
    if "scale" in c:
        if "deployment/" not in c:
            return False
    if "patch" in c or "apply" in c:
        if "deployment/" not in c and "service/" not in c and "-f " not in c:
            return False
    return True


def _is_mutating(command: str) -> bool:
    """判断一条命令会不会改动集群状态。"""
    c = (command or "").strip()
    return any(c.startswith(p) for p in (
        "kubectl set ", "kubectl patch ", "kubectl apply ", "kubectl scale ",
        "kubectl rollout ", "kubectl delete ",
    ))


def _level_deployment_name(level: Level) -> str:
    """取出关卡主 Deployment 的名字，用于生成候选修复命令。"""
    name = level.raw.get("target_deployment") or ""
    if name:
        return str(name)
    fault = level.raw.get("fault", {}) or {}
    if isinstance(fault, dict) and fault.get("target_deployment"):
        return str(fault["target_deployment"])
    return ""


def _target_name(command: str) -> str:
    """从命令里取出目标资源名。"""
    m = re.search(r"deployment/([A-Za-z0-9][A-Za-z0-9.-]*)", command or "")
    if m:
        return m.group(1)
    m = re.search(r"service/([A-Za-z0-9][A-Za-z0-9.-]*)", command or "")
    if m:
        return m.group(1)
    return "app"


def _container_name(command: str) -> str:
    """从 set image 命令里取出容器名。"""
    m = re.search(r"set image\s+\S+\s+([A-Za-z0-9][A-Za-z0-9.-]*)=", command or "")
    return m.group(1) if m else ""


def _group_by_command(checks: List[Check],
                      table: List[Tuple[str, int]]) -> List[Tuple[str, List[Check]]]:
    """按命令把断言聚合成组，并按教学顺序排序。

    组内保留断言的原有顺序；排序用组内第一条断言的命令类型决定。
    """
    buckets: Dict[str, List[Check]] = {}
    order: List[str] = []
    for c in checks:
        key = c.command.strip()
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(c)
    pairs = [(cmd, buckets[cmd]) for cmd in order]
    pairs.sort(key=lambda p: _order_of(p[0], table))
    return pairs


# 每类观察动作在输出里该看什么。
#
# 没有这个，玩家点了命令之后只看到一大段 kubectl 输出，
# 不知道该盯哪一行——那就还是"泛泛而谈"。
# 这一层把"看哪里"明确说出来，是从"点命令"到"会看输出"的关键一跳。
FOCUS: Dict[str, str] = {
    "get_pods": "看 READY 列（几比几）、STATUS 列（是 Running 还是 CrashLoopBackOff/ Pending/ ImagePullBackOff）、RESTARTS 列（重启了几次）。这三列组合起来能区分故障发生在哪一阶段。",
    "get_events": "看 REASON 列（BackOff / Failed / ErrImagePull / FailedScheduling / Unhealthy）和 MESSAGE 列的具体措辞。reason 是分类，message 才是病因。",
    "describe_pod": "看 Status 段的 Last State 里的 Exit Code（1 是应用自己崩的，137 是被 SIGKILL，143 是被 SIGTERM），以及 Events 段末尾的事件。再看 Containers 段的 Environment 与 Mounts。",
    "describe_deployment": "看 Pod Template 段的 Environment（缺哪个变量）、Containers 段的 Image（tag 对不对）、Ports（容器监听哪个端口）、Probes（探针路径与端口）、Mounts（引用的 ConfigMap/PVC 在不在）。",
    "describe_service": "看 Selector（选中的标签与 Pod 标签是否一致）与 Ports 里的 targetPort（转发到容器的哪个端口）。",
    "get_endpoints": "看 ENDPOINTS 列：有地址说明 Service 选到了 Pod；显示 <none> 说明选择器没匹配上任何 Pod。",
    "get_quota": "看 REQUEST 与 LIMIT 两列的比值：used 已经贴着 limit 就说明配额用满了，新 Pod 会被准入控制直接拒绝。",
    "get_nodes": "看 STATUS（NodeReady/SchedulingDisabled）、TAINTS（污点会挡住没有对应容忍的 Pod）、ALLOCATABLE（真正能分配的量）。",
    "get_configmaps": "看 NAME 列里有没有目标对象。没有就是对象缺失；有的话再看 DATA 列的 key 数量，key 缺了是另一种故障。",
    "get_leases": "看 HOLDER（当前持有者是谁）与 AGE（距上次续期多久、是否已 expired）。租约过期意味着持有者自己可能还不知道。",
    "logs": "看最后几行：应用启动到哪一步挂的、报的什么异常。堆栈的第一行通常就是根因。",
    "other": "对照现场的其它线索，判断它是否指向本次故障。",
}

# 修复步骤该关注什么
FIX_FOCUS = "确认这条动作是否真的改到了根因所在的那一层。改完再观察一次现象是否消失——没消失说明改错地方了。"


def _diagnosis_title(check: Check) -> str:
    """给一条诊断断言起一个人话标题。"""
    cmd = check.command
    if "get pods" in cmd:
        return "看 Pod 现在的状态"
    if "get events" in cmd:
        return "看事件流：发生了什么"
    if "describe pod" in cmd:
        return "看 Pod 详情"
    if "describe deployment" in cmd:
        return "看 Deployment 模板"
    if "describe service" in cmd or "describe svc" in cmd:
        return "看 Service 配置"
    if "get endpoints" in cmd:
        return "看 Service 的后端"
    if "get quota" in cmd or "resourcequota" in cmd:
        return "看命名空间配额"
    if "get nodes" in cmd:
        return "看节点"
    if "get configmap" in cmd:
        return "看配置对象"
    if "get lease" in cmd:
        return "看租约 Lease"
    if "logs" in cmd:
        return "看容器日志"
    return "继续观察"


def _fix_title(check: Check) -> str:
    cmd = check.command
    if "set env" in cmd:
        return "补上缺失的环境变量"
    if "set image" in cmd:
        return "换掉拉不到的镜像"
    if "patch" in cmd:
        return "修改配置"
    if "apply" in cmd:
        return "提交修正后的清单"
    if "scale" in cmd:
        return "调整副本数"
    return "执行修复动作"


def _choices_for(correct: str, red_herrings: List[str], ns: str) -> List[Dict[str, Any]]:
    """为一步生成候选动作：1 个正确 + 若干个真实的误判方向。"""
    choices: List[Dict[str, Any]] = []
    choices.append({
        "command": correct,
        "label": _short_label(correct),
        "correct": True,
    })
    pool = list(red_herrings)
    # 再补两条同阶段的常见动作，让选项不至于只有 3 个、也不至于太多
    kind = _classify(correct)
    for extra in COMMON_CHOICES.get(kind, []):
        pool.append(extra.format(ns=ns))
    picked: List[str] = []
    for cmd in pool:
        if cmd == correct or cmd in picked:
            continue
        picked.append(cmd)
        if len(picked) >= 3:
            break
    for cmd in picked:
        choices.append({
            "command": cmd,
            "label": _short_label(cmd),
            "correct": False,
        })
    return choices


def _short_label(command: str) -> str:
    """把命令压成一行短标签，给按钮用。"""
    c = (command or "").strip()
    c = re.sub(r"\s+", " ", c)
    if len(c) <= 58:
        return c
    return c[:55] + "..."


def level_summary(level: Level) -> Dict[str, Any]:
    """关卡列表页要的数据。"""
    steps = build_steps(level)
    diag_n = len([c for c in level.checks if c.category == "diagnosis"])
    fix_n = len([c for c in level.checks if c.category == "fix"])
    return {
        "id": level.id,
        "title": level.title,
        "act": level.raw.get("act", 1),
        "difficulty": level.raw.get("difficulty", 3),
        "concept": level.raw.get("concept", ""),
        "tags": level.raw.get("tags", []) or [],
        "incident_title": level.raw.get("incident", {}).get("title", ""),
        "sla_minutes": level.raw.get("incident", {}).get("sla_deadline_minutes", 30),
        "steps": len(steps),
        "diagnosis_checks": diag_n,
        "fix_checks": fix_n,
        "time_limit": level.time_limit,
    }


def _original_doc(level: Level) -> Dict[str, Any]:
    """读回关卡的**原始** YAML 文档。

    为什么不用 level.raw：
    engine.normalize_level_doc 会把关卡压扁成"briefing 是一个大字符串"的形状，
    方便命令行版打印，但网页版需要分段的原理、
    独立的 tools_intro 与 success_criteria，压缩后就取不到了。
    所以这里读原始文件，把结构化的那份拿回来。
    """
    path = getattr(level, "path", None)
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def level_briefing(level: Level) -> Dict[str, Any]:
    """开场页（原理 + 事故背景）要的数据。

    以**原始 YAML** 为准（见 _original_doc 的说明），
    但对两种写法都做兼容：
      - L02 之后：briefing 是映射，theory / mental_model / tools_intro 在里面；
      - L01（最早的参考关卡）：briefing 是字符串（通关标准），
        原理写在顶层的 theory 字段里。
    """
    doc = _original_doc(level)
    inc = (doc.get("incident") or level.raw.get("incident") or {})
    br = doc.get("briefing")
    if not isinstance(br, dict):
        br = {}

    def pick(key: str, default: str = "") -> str:
        for src in (br, doc, level.raw):
            val = (src or {}).get(key)
            if isinstance(val, str) and val.strip():
                return val
        return default

    criteria = br.get("success_criteria")
    if not criteria:
        criteria = _criteria_from_briefing(br, level)

    return {
        "id": level.id,
        "title": level.title,
        "concept": doc.get("concept") or level.raw.get("concept", ""),
        "concepts": doc.get("concepts") or level.raw.get("concepts") or [],
        "tags": doc.get("tags") or level.raw.get("tags") or [],
        "incident": {
            "title": inc.get("title", ""),
            "timeline": inc.get("timeline", []) or [],
            "impact": inc.get("impact", ""),
            "symptoms": inc.get("symptoms", []) or [],
            "sla_deadline_minutes": inc.get("sla_deadline_minutes", 30),
        },
        "theory": pick("theory"),
        "mental_model": pick("mental_model"),
        "tools_intro": br.get("tools_intro") or doc.get("tools_intro") or [],
        "success_criteria": criteria,
    }


def _criteria_from_briefing(br: Any, level: Level) -> List[str]:
    """briefing 是字符串时（早期关卡的写法），从里面拆出通关标准条目。"""
    text = ""
    if isinstance(br, str):
        text = br
    else:
        text = str(level.raw.get("briefing") or "")
    if not text.strip():
        return []
    out: List[str] = []
    for line in text.split("\n"):
        s = line.strip()
        if not s or s.startswith("【"):
            continue
        out.append(s)
    return out


def level_review(level: Level) -> Dict[str, Any]:
    """复盘页要的数据。"""
    sol = level.raw.get("solution", {}) or {}
    if not isinstance(sol, dict):
        sol = {"explanation": str(sol)}
    return {
        "id": level.id,
        "title": level.title,
        "fix_command": sol.get("fix_command", ""),
        "explanation": sol.get("explanation", ""),
        "lesson": level.raw.get("lesson", ""),
        "red_herrings": level.raw.get("incident", {}).get("red_herrings", []) or [],
    }
