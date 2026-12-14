#!/usr/bin/env python3
"""game —— Kubernetes 排障游戏的主程序。

子命令
------
    python3 tools/game.py list                 列出全部关卡与通关状态
    python3 tools/game.py play L01             开始或继续一关（交互式）
    python3 tools/game.py check L01            运行评分检查
    python3 tools/game.py hint L01 [--tier N]  揭示提示
    python3 tools/game.py reset L01            重置关卡状态
    python3 tools/game.py status               总体进度
    python3 tools/game.py doctor               环境自检

设计决策：只支持模拟集群，没有真实集群模式
------------------------------------------------
本游戏**完全离线运行**，只依赖 Python 3.11 + pyyaml，不需要 Docker、kubectl
或任何真实 Kubernetes 环境。这不是临时妥协，而是刻意的取舍：

- 真集群起环境慢（拉镜像、等节点就绪、等控制面选举），常常比练习本身还长；
- 真集群依赖 Docker，在服务器或受限环境里往往装不上；
- 真集群环境状态不可控，上一次练习留下的资源会污染下一次；
- 故障注入必须真的破坏环境，而模拟集群可以精确、稳定、可重放。

排障训练的核心是**可重复**：同一个故障能重放十遍、每次得到完全相同的观察
结果，肌肉记忆才可能形成。因此这里不提供 --real-cluster 开关，也不保留任何
依赖真 kubectl 的代码路径——避免留下看似可用、实际半成品的入口。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine  # noqa: E402
import fakek8s  # noqa: E402
from engine import EngineError  # noqa: E402


BANNER = "================================================================"
SUB_BANNER = "----------------------------------------------------------------"

# 交互命令
CMD_HELP = "help"
CMD_HINT = "hint"
CMD_SOLVE = "solve"
CMD_EXIT = "exit"
CMD_QUIT = "quit"
CMD_STATUS = "status"
CMD_RESET = "reset"


# --------------------------------------------------------------------------
# 输出辅助
# --------------------------------------------------------------------------

def out(text: str = "") -> None:
    """标准输出。"""
    sys.stdout.write(text.rstrip("\n") + "\n")


def outln() -> None:
    """空行。"""
    sys.stdout.write("\n")


def err(text: str) -> None:
    """错误输出（走 stderr）。"""
    sys.stderr.write(text.rstrip("\n") + "\n")


def section(title: str) -> None:
    """打印一个小节标题。"""
    out()
    out(title)
    out(SUB_BANNER)


# --------------------------------------------------------------------------
# 集群准备
# --------------------------------------------------------------------------

def resolve_manifest_paths(level: engine.Level) -> List[str]:
    """把关卡里的 manifests 声明解析成实际文件路径。

    支持：
      - 相对关卡文件所在目录的路径
      - 相对项目根目录的路径
      - 指向 lab/ 下的路径
    """
    base_dirs = [
        os.path.dirname(os.path.abspath(level.path)),
        engine.ROOT_DIR,
        os.path.join(engine.ROOT_DIR, "lab"),
    ]
    paths: List[str] = []
    for entry in level.manifests:
        candidate = entry if os.path.isabs(entry) else None
        if candidate is None:
            for base in base_dirs:
                probe = os.path.join(base, entry)
                if os.path.isfile(probe):
                    candidate = probe
                    break
        if candidate is None:
            raise EngineError(
                "关卡 %s 引用的 manifest 不存在：%s（已尝试的目录：%s）"
                % (level.id, entry, "、".join(base_dirs))
            )
        paths.append(candidate)
    return paths


def build_fake_cluster(level: engine.Level) -> str:
    """根据关卡定义构建模拟集群，返回状态目录路径。"""
    paths = resolve_manifest_paths(level)
    manifests: List[Dict[str, Any]] = []
    for path in paths:
        manifests.extend(fakek8s.load_manifests_from_paths([path]))

    state_dir = engine.reset_state(level.id)
    os.environ[fakek8s.STATE_DIR_ENV] = state_dir

    # 非 k8s 的关卡没有 Kubernetes 集群，也没有 k8s 故障——
    # 它的现场在模拟世界里，k8s 那部分保持"一切正常"。
    fault = {"type": "none"} if engine.is_sim_level(level) else level.fault
    cluster = fakek8s.build_cluster(manifests, fault)
    fakek8s.write_cluster(cluster)

    # 关卡若直接内联了 manifest（level.raw["objects"]），也一并应用
    inline = level.raw.get("objects")
    if isinstance(inline, list):
        extra = fakek8s.build_cluster(inline, fault)
        merged_ns = extra.get("namespaces", {})
        for ns, ns_data in merged_ns.items():
            target = cluster["namespaces"].setdefault(ns, {"namespace": ns, "resources": {}})
            for kind, bucket in ns_data.get("resources", {}).items():
                target.setdefault("resources", {}).setdefault(kind, {}).update(bucket)
        cluster["meta"]["namespaces"] = list(cluster["namespaces"].keys())
        fakek8s.write_cluster(cluster)

    _build_sim_world(level)
    return state_dir


def _build_sim_world(level: engine.Level) -> None:
    """按关卡声明重建模拟世界（非 k8s 关卡才有内容）。

    k8s 关卡调用它是安全的：environment 段不存在，构建出来的是空世界，
    不影响任何行为。
    """
    try:
        import sim.state
    except ImportError:  # pragma: no cover - sim 包缺失
        return
    try:
        sim.state.reset_world(level)
    except Exception:  # pragma: no cover - 世界构建失败不该让关卡打不开
        pass


class ClusterRunner:
    """把玩家的命令路由到模拟集群。

    本类刻意不提供"真实集群"模式：见模块头部关于设计决策的说明。

    额外职责：记录玩家的每一次命令与输出。诊断类检查必须针对"故障还没修好时"
    的观察结果（例如 CrashLoopBackOff 的 exit code 是 1、env 里查不到 DATABASE_URL）。
    玩家一旦修好，Pod 状态就变了，这些证据会消失，因此在最终状态上判定
    诊断检查是不公平的。记录历史后，诊断检查可以在玩家做出正确观察的那一刻
    就被判定为通过。
    """

    def __init__(self, namespace: Optional[str] = None):
        self.namespace = namespace
        # 历史记录：(命令, 合并输出) 列表，按执行顺序
        self.history: List[Tuple[str, str]] = []

    @property
    def mode(self) -> str:
        return "模拟集群"

    def run(self, command: str, timeout: float = 30.0) -> engine.CommandResult:
        """执行一条 kubectl 风格命令。"""
        return self.run_fake(command, timeout=timeout)

    def run_fake(self, command: str, timeout: float = 30.0) -> engine.CommandResult:
        """在模拟环境里执行命令。

        路由顺序：**先问非 k8s 的技术栈（tools/sim），没人管才走 k8s**。
        kubectl 命令永远由 k8s 那条路处理，所以现有 19 关的行为一字不变。

        支持 `&&` 连接多条命令（跟真实 shell 一样）：
        改配置再重启是这个排障动作的天然形态——
        "sed 改启动脚本 && systemctl restart" 是一件事，不是两件事。
        网页版每一步只能点一个动作，所以标准解法必须能写成一条命令。
        """
        import io

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        start = time.time()
        code = 0
        try:
            argv = _split_command(command)
            for segment in _split_and(argv):
                if not segment:
                    continue
                seg_out, seg_err, seg_code = self._run_one(segment)
                stdout_buf.write(seg_out)
                stderr_buf.write(seg_err)
                code = seg_code
                if seg_code != 0:
                    # && 的语义：前一条失败就不跑后面的
                    break
        except EngineError as exc:
            code = 1
            stderr_buf.write("错误：%s\n" % exc)
        except Exception as exc:  # pragma: no cover - 兜底
            code = 1
            stderr_buf.write("模拟执行失败：%s\n" % exc)
        result = engine.CommandResult(
            command=command,
            stdout=stdout_buf.getvalue(),
            stderr=stderr_buf.getvalue(),
            returncode=code,
            duration=time.time() - start,
        )
        self.history.append((command, result.combined()))
        return result

    def _run_one(self, argv: List[str]) -> Tuple[str, str, int]:
        """执行一条命令，返回 (stdout, stderr, returncode)。"""
        sim_result = _dispatch_sim(argv)
        if sim_result is not None:
            return sim_result
        import io
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        cli = fakek8s.FakeK8s(stdout=stdout_buf, stderr=stderr_buf)
        code = _dispatch_fake(cli, argv)
        return stdout_buf.getvalue(), stderr_buf.getvalue(), code

    def check_command(self, command: str, timeout: float = 30.0) -> engine.CommandResult:
        """执行一条评分检查命令（会剥掉前面的 kubectl 前缀并补上命名空间）。"""
        return self.run(command, timeout=timeout)

    def matching_history(self, command: str) -> List[str]:
        """找出历史上执行过同一条命令时的所有输出。

        用于诊断类检查：只要玩家在修复之前用同样的命令观察到过正确现象，
        该诊断检查就算通过。
        """
        return [out for cmd, out in self.history if _same_command(cmd, command)]


def _same_command(a: str, b: str) -> bool:
    """判断两条命令是否等价（忽略参数顺序与引号写法差异）。

    玩家手敲的命令常常与关卡里写的检查命令在引号上不同
    （比如 jsonpath={...} 与 jsonpath='{...}'），这两者语义完全一致，
    不应该因为引号差异就判定为"没做过这条观察"。

    **切分必须用 _split_command（尊重引号），不能用朴素的 split()**。
    朴素切分会把 ``mysql -e 'SHOW FULL PROCESSLIST'`` 切成
    ``['mysql', '-e', "'SHOW", 'FULL', "PROCESSLIST'"]``——
    引号里的空格被当成了参数分隔符。于是同一条 SQL，
    单引号写法和双引号写法会被判成"两条不同的命令"，
    诊断类检查的回看历史就找不到证据，直接丢掉 40 分的诊断分。
    这不是理论问题：非 k8s 关卡的命令大量带引号包裹的 SQL。
    """
    def norm(text: str) -> str:
        parts = _split_command(text)
        # 去掉 kubectl 前缀，统一参数顺序
        if parts and parts[0] == "kubectl":
            parts = parts[1:]
        # 资源别名归一（svc/service、po/pod、deploy/deployment…）：
        # 玩家敲 describe svc 与检查写 describe service 是同一条观察，
        # 不归一会让诊断回看找不到修复前的证据（L03 实测踩坑）。
        if parts and parts[0] in ("get", "describe", "delete") and len(parts) > 1:
            kind = parts[1]
            try:
                if "/" in kind:
                    k, _, n = kind.partition("/")
                    parts[1] = fakek8s.resolve_kind(k) + "/" + n
                else:
                    parts[1] = fakek8s.resolve_kind(kind)
            except Exception:
                pass
        cleaned = []
        for part in parts:
            if part.lower().startswith("jsonpath="):
                part = "jsonpath=" + _strip_quotes(part[len("jsonpath="):])
            else:
                part = _strip_quotes(part)
            cleaned.append(part)
        return " ".join(sorted(cleaned))

    return norm(a) == norm(b)


def _strip_quotes(value: Optional[str]) -> Optional[str]:
    """去掉参数外层成对的单引号或双引号。

    命令是按空白切分的，所以 ``-o jsonpath='{...}'`` 切出来会带上引号，
    导致 jsonpath 表达式匹配不上。这里还原 shell 的引号语义。

    另外要处理 ``jsonpath='{...}'`` 这种形式——引号包的是表达式本身，
    不是整个参数值，所以需要先拆出 ``jsonpath=`` 前缀再剥引号。
    """
    if value is None:
        return None
    text = value.strip()
    prefix = ""
    if text.lower().startswith("jsonpath="):
        prefix = "jsonpath="
        text = text[len(prefix):].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    return prefix + text


def _strip_quotes(text: Optional[str]) -> Optional[str]:
    """去掉参数值两侧的成对引号。

    玩家输入的命令通常是 shell 风格，jsonpath 表达式常被单引号包着：
        kubectl get pod -o jsonpath='{.items[*].metadata.name}'
    简单按空白切分后，引号会留在参数值里，导致 jsonpath 求值失败。

    除了整体剥引号，还要处理 "jsonpath='{...}'" 这种带前缀的形式：
    只剥引号部分，保留 "jsonpath=" 前缀。
    """
    if text is None:
        return None
    t = text.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'":
        return t[1:-1]
    # 带前缀形式：xxx='...' 或 xxx="..."
    m = re.match(r"^([A-Za-z0-9_.+-]+)=(['\"])(.*)\2$", t)
    if m:
        return "%s=%s" % (m.group(1), m.group(3))
    return t


def _split_target_arg(positional: List[str], index: int) -> Tuple[str, str, int]:
    """从位置参数里取出资源目标，支持 kind/name 与 kind name 两种写法。

    真实 kubectl 两种都接受（``kubectl patch deployment/web -p ...`` 与
    ``kubectl patch deployment web -p ...``）。关卡里的 check 命令由不同
    作者书写，两种形式都会出现，必须都认。

    返回 (kind, name, 消耗的位置参数个数)。
    """
    target = positional[index]
    if "/" in target:
        kind, _, name = target.partition("/")
        return kind, name, 1
    if index + 1 < len(positional):
        return target, positional[index + 1], 2
    return target, "", 1


def _split_command(command: str) -> List[str]:
    """按空白切分命令，但尊重引号。

    早前用的是朴素的 ``command.split()``，于是 ``kubectl patch ... -p '{"a": 1}'``
    里的 JSON 只要带空格就被拆成多个参数，解析直接失败。
    真实 kubectl 的 shell 会先处理引号再传给 kubectl，所以这里要模拟这一层。

    支持三种引号：
      - 双引号 "..."（内部可以放单引号）
      - 单引号 '...'（内部可以放双引号）
      - 反斜杠转义 \"
    """
    out: List[str] = []
    cur: List[str] = []
    quote = ""
    escaped = False
    for ch in command or "":
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = ""
            else:
                cur.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch.isspace():
            if cur:
                out.append("".join(cur))
                cur = []
            continue
        cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def _split_and(argv: List[str]) -> List[List[str]]:
    """按 && 把命令切成若干段。

    && 在真实 shell 里是"前一条成功才跑下一条"，这里保持同样的语义：
    切分放在引号感知切分之后，所以引号里的 && 不会被误切。
    """
    segments: List[List[str]] = []
    current: List[str] = []
    for arg in argv:
        if arg == "&&":
            segments.append(current)
            current = []
        else:
            current.append(arg)
    segments.append(current)
    return segments


def _dispatch_sim(argv: List[str]):
    """把命令交给非 k8s 的技术栈（tools/sim）。

    返回 None 表示"没有技术栈管这条命令"，调用方应该走 k8s 那条路。

    kubectl 永远不走这里——k8s 那条路的解析器（要认 -n/-l/-o 这些 flag）
    与技术栈命令的解析方式不同，混在一起会让两边都变复杂。
    """
    if not argv or argv[0] == "kubectl":
        return None
    try:
        import sim
    except ImportError:  # pragma: no cover - sim 包缺失时退回纯 k8s
        return None
    try:
        return sim.route(argv)
    except Exception:  # pragma: no cover - 单个技术栈出错不该毁掉整局
        return None


def _dispatch_fake(cli: fakek8s.FakeK8s, argv: List[str]) -> int:
    """把 argv 路由到 fakek8s 的具体子命令。"""
    if not argv:
        return cli._err("error: 命令为空")
    parts = list(argv)
    if parts[0] == "kubectl":
        parts = parts[1:]
    if not parts:
        return cli._err("error: 命令为空")

    cmd = parts[0]
    flags: Dict[str, Any] = {
        "namespace": None,
        "selector": None,
        "output": None,
        "container": None,
        "previous": False,
        "tail": None,
        "all_namespaces": False,
        "all_containers": False,
        "show_labels": False,
        "filename": None,
        "replicas": None,
        "patch": None,
        "to_revision": None,
        "from_source": None,
        "prefix": None,
    }
    positional: List[str] = []
    i = 1
    while i < len(parts):
        tok = parts[i]
        if tok == "-n" or tok == "--namespace":
            i += 1
            flags["namespace"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--namespace="):
            flags["namespace"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "-l" or tok == "--selector":
            i += 1
            flags["selector"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--selector="):
            flags["selector"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "-o" or tok == "--output":
            i += 1
            flags["output"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--output="):
            flags["output"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok.startswith("-o="):
            flags["output"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "-c" or tok == "--container":
            i += 1
            flags["container"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--container="):
            flags["container"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "--previous":
            flags["previous"] = True
        elif tok == "--tail":
            i += 1
            flags["tail"] = int(parts[i]) if i < len(parts) and parts[i].isdigit() else None
        elif tok.startswith("--tail="):
            flags["tail"] = int(tok.split("=", 1)[1])
        elif tok in ("-A", "--all-namespaces"):
            flags["all_namespaces"] = True
        elif tok == "--show-labels":
            flags["show_labels"] = True
        elif tok in ("-a", "--all-containers"):
            flags["all_containers"] = True
        elif tok in ("-f", "--filename"):
            i += 1
            flags["filename"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--filename="):
            flags["filename"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok.startswith("--replicas="):
            flags["replicas"] = int(tok.split("=", 1)[1])
        elif tok == "--replicas":
            i += 1
            flags["replicas"] = int(parts[i]) if i < len(parts) and parts[i].lstrip("-").isdigit() else None
        elif tok in ("-p", "--patch"):
            i += 1
            flags["patch"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--patch="):
            flags["patch"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "--to-revision":
            i += 1
            flags["to_revision"] = int(parts[i]) if i < len(parts) and parts[i].isdigit() else None
        elif tok.startswith("--to-revision="):
            flags["to_revision"] = int(tok.split("=", 1)[1])
        elif tok == "--from":
            i += 1
            flags["from_source"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--from="):
            flags["from_source"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "--prefix":
            i += 1
            flags["prefix"] = _strip_quotes(parts[i]) if i < len(parts) else None
        elif tok.startswith("--prefix="):
            flags["prefix"] = _strip_quotes(tok.split("=", 1)[1])
        elif tok == "--":
            i += 1
            while i < len(parts):
                positional.append(parts[i])
                i += 1
            break
        elif tok.startswith("-"):
            # 未知参数：静默忽略，避免把 --in-cluster 之类的东西当成资源名
            pass
        else:
            positional.append(tok)
        i += 1

    if cmd == "get":
        if not positional:
            return cli._err("error: get 需要指定资源类型")
        kind = positional[0]
        name = positional[1] if len(positional) > 1 else None
        return cli.cmd_get(kind, flags["namespace"], flags["selector"], flags["output"], name,
                           flags["all_namespaces"], flags.get("show_labels", False))
    if cmd == "describe":
        if not positional:
            return cli._err("error: describe 需要指定 kind/NAME")
        # kubectl 两种写法都接受：describe pod/NAME 与 describe pod NAME
        target = positional[0]
        if "/" in target:
            rkind, _, name = target.partition("/")
        elif len(positional) >= 2:
            rkind, name = target, positional[1]
        else:
            return cli._err("error: describe 需要指定 kind/NAME 或 kind NAME")
        return cli.cmd_describe(rkind, name, flags["namespace"])
    if cmd == "logs":
        # 支持 kubectl logs -l app=web 的批量形式
        if not positional and not flags["selector"]:
            return cli._err("error: logs 需要指定 Pod 名，或用 -l 指定标签选择器")
        pod_name = positional[0] if positional else ""
        return cli.cmd_logs(pod_name, flags["namespace"], flags["container"],
                            flags["previous"], flags["tail"], flags["all_containers"],
                            selector=flags["selector"])
    if cmd == "exec":
        if not positional:
            return cli._err("error: exec 需要指定 Pod 名")
        rest = positional[1:]
        return cli.cmd_exec(positional[0], flags["namespace"], flags["container"], rest)
    if cmd == "apply":
        if not flags["filename"]:
            return cli._err("error: apply 需要 -f FILE")
        return cli.cmd_apply(flags["filename"], flags["namespace"])
    if cmd == "set":
        if len(positional) < 3 or positional[0] not in ("image", "env"):
            return cli._err(
                "error: 用法为 set image deployment/NAME CONTAINER=IMAGE "
                "或 set env deployment/NAME KEY=VALUE"
            )
        sub = positional[0]
        kind, target_name, used = _split_target_arg(positional, 1)
        if not target_name:
            return cli._err("error: 用法为 set %s deployment/NAME ..." % sub)
        target = "%s/%s" % (kind, target_name)
        # 资源目标可能占 1 段（deployment/web）或 2 段（deployment web），
        # 赋值参数从目标之后开始：set image deployment/web web=img 时
        # rest = positional[2:]，set env deployment web KEY=V 时 rest = positional[4:]。
        rest = positional[1 + used:]
        if sub == "image":
            if not rest:
                return cli._err("error: 用法为 set image deployment/NAME CONTAINER=IMAGE")
            return cli.cmd_set_image(target, rest[0], flags["namespace"])
        if sub == "env":
            if flags["from_source"]:
                return cli.cmd_set_env_from(target, flags["from_source"], flags["namespace"],
                                            flags["prefix"])
            if not rest:
                return cli._err("error: 用法为 set env deployment/NAME KEY=VALUE")
            return cli.cmd_set_env(target, rest, flags["namespace"])
    if cmd == "rollout":
        if not positional:
            return cli._err("error: rollout 需要子命令")
        sub = positional[0]
        target = None
        if len(positional) > 1:
            kind, target_name, _used = _split_target_arg(positional, 1)
            target = "%s/%s" % (kind, target_name) if target_name else None
        if sub == "undo":
            if not target:
                return cli._err("error: rollout undo 需要指定 deployment/NAME")
            return cli.cmd_rollout_undo(target, flags["namespace"], flags["to_revision"])
        if sub == "history":
            fakek8s._out_rollout_history(cli, target, flags["namespace"])
            return 0
        if sub == "status":
            fakek8s._out_rollout_status(cli, target, flags["namespace"])
            return 0
        return cli._err("error: 不支持的 rollout 子命令：%s" % sub)
    if cmd == "scale":
        if not positional:
            return cli._err("error: scale 需要指定 deployment/NAME")
        if flags["replicas"] is None:
            return cli._err("error: scale 需要 --replicas=N")
        kind, target_name, _used = _split_target_arg(positional, 0)
        if not target_name:
            return cli._err("error: scale 需要指定 deployment/NAME")
        return cli.cmd_scale("%s/%s" % (kind, target_name), flags["replicas"],
                             flags["namespace"])
    if cmd == "delete":
        if not positional:
            return cli._err("error: delete 需要指定 <kind> <name>")
        name = positional[1] if len(positional) > 1 else None
        return cli.cmd_delete(positional[0], name, flags["namespace"])
    if cmd == "patch":
        if not positional:
            return cli._err("error: patch 需要指定 deployment/NAME")
        if not flags["patch"]:
            return cli._err("error: patch 需要 -p '<json>'")
        try:
            payload = json.loads(flags["patch"])
        except ValueError as exc:
            return cli._err("error: 补丁不是合法 JSON：%s" % exc)
        kind, target_name, _used = _split_target_arg(positional, 0)
        if not target_name:
            return cli._err("error: patch 需要指定 deployment/NAME")
        return cli.cmd_patch("%s/%s" % (kind, target_name), payload, flags["namespace"])
    if cmd == "top":
        return cli.cmd_top(flags["namespace"], positional[0] if positional else "pods")
    if cmd == "version":
        cli._out("Client Version: v1.31.0-fakek8s")
        return 0
    if cmd in ("help", "--help"):
        cli._out(fakek8s.build_parser().format_help())
        return 0
    return cli._err("error: 不支持的命令：%s" % cmd)


# --------------------------------------------------------------------------
# 子命令实现
# --------------------------------------------------------------------------

def cmd_list(args: argparse.Namespace) -> int:
    """列出全部关卡与通关状态。"""
    files = engine.list_level_files()
    if not files:
        out("levels/ 目录下没有任何关卡文件。")
        out("请把关卡 YAML 放进 %s" % engine.LEVELS_DIR)
        return 1
    progress = engine.load_progress()
    out(BANNER)
    out("Kubernetes 排障游戏 - 关卡列表")
    out(BANNER)
    out("%-10s %-28s %-10s %-8s %s" % ("ID", "标题", "难度", "状态", "最佳分"))
    out(SUB_BANNER)
    problems: List[str] = []
    for path in files:
        try:
            level = engine.parse_level(path)
        except EngineError as exc:
            problems.append("%s：%s" % (os.path.basename(path), exc))
            out("%-10s %-28s %-10s %-8s %s" % ("(损坏)", os.path.basename(path), "-", "无法加载", "-"))
            continue
        entry = engine.level_progress(progress, level.id)
        status = {"not_started": "未开始", "in_progress": "进行中", "solved": "已通关"}.get(
            str(entry.get("status", "not_started")), str(entry.get("status", "未开始"))
        )
        best = "%s/%s" % (entry.get("best_score", 0), entry.get("max_score", 0) or level.score_total())
        out("%-10s %-28s %-10s %-8s %s" % (level.id, level.title[:28], level.difficulty[:10], status, best))
    if problems:
        out()
        out("以下关卡文件存在问题：")
        for p in problems:
            out("  - %s" % p)
        return 1
    out()
    out("提示：使用 python3 tools/game.py play <关卡ID> 开始游戏。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """显示总体进度。"""
    progress = engine.load_progress()
    files = engine.list_level_files()
    levels_info: List[Tuple[str, str, Dict[str, Any]]] = []
    for path in files:
        try:
            level = engine.parse_level(path)
        except EngineError:
            continue
        levels_info.append((level.id, level.title, engine.level_progress(progress, level.id)))

    out(BANNER)
    out("总体进度")
    out(BANNER)
    if not levels_info:
        out("还没有任何关卡。")
        return 0
    solved = 0
    total_score = 0
    max_score = 0
    for lid, title, entry in levels_info:
        status = {"not_started": "未开始", "in_progress": "进行中", "solved": "已通关"}.get(
            str(entry.get("status", "not_started")), "未知"
        )
        best = entry.get("best_score", 0)
        mscore = entry.get("max_score", 0)
        total_score += int(best)
        max_score += int(mscore)
        if entry.get("solved"):
            solved += 1
        out("%-10s %-30s %-8s %-10s 尝试 %s 次  提示 %s"
            % (lid, title[:30], status, "%s/%s" % (best, mscore),
               entry.get("attempts", 0), len(entry.get("hints_used", []) or [])))
    out(SUB_BANNER)
    out("已通关 %d / %d 关，累计得分 %d / %d" % (solved, len(levels_info), total_score, max_score))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """环境自检报告。永远返回 0（是报告不是门禁）。

    本游戏完全离线运行，只依赖 Python 3.11 + pyyaml。这里检查的"缺失"项
    （kubectl / docker / kind）**不是问题**，只是如实告知玩家本机的外部环境。
    """
    out(BANNER)
    out("环境自检 (doctor)")
    out(BANNER)
    out()
    out("本游戏完全离线运行：只依赖 Python 3.11 + pyyaml，")
    out("不需要 Docker、kubectl 或任何真实 Kubernetes 环境。")
    out()

    out("[1] Python 运行时")
    version = sys.version_info
    out("    状态 : %s" % ("可用" if version >= (3, 8) else "版本过低（需要 3.8 以上）"))
    out("    版本 : %s" % sys.version.split()[0])
    out("    路径 : %s" % sys.executable)

    out()
    out("[2] YAML 解析后端")
    backend = engine.yaml_backend_name()
    if backend == "pyyaml":
        out("    状态 : 可用 (pyyaml)")
    else:
        out("    状态 : 使用内置最小解析器（未安装 pyyaml，仍可正常运行）")
        out("    备注 : 内置解析器支持嵌套映射、列表、行内 [ ] 与 { }、引号、注释")
        out("    建议 : pip install pyyaml 以获得完整 YAML 支持")

    out()
    out("[3] 外部工具（本游戏不需要它们）")
    for name in ("kubectl", "docker", "kind"):
        path = shutil.which(name)
        if path:
            out("    %-10s 本机已安装 : %s（游戏不会调用它）" % (name, path))
        else:
            out("    %-10s 本机未安装（无影响，游戏用不到）" % name)

    out()
    out("[4] 模拟集群状态目录")
    state = engine.STATE_DIR
    try:
        os.makedirs(state, exist_ok=True)
        entries = os.listdir(state)
        out("    状态 : 可写")
        out("    路径 : %s" % state)
        out("    现有关卡状态数 : %d" % len([e for e in entries if e.startswith("ns_")]))
    except OSError as exc:
        out("    状态 : 不可写（%s）" % exc)
        out("    路径 : %s" % state)

    out()
    out("[5] 进度文件")
    progress = engine.load_progress()
    out("    路径 : %s" % engine.PROGRESS_FILE)
    if os.path.isfile(engine.PROGRESS_FILE):
        out("    状态 : 存在，共记录 %d 个关卡的进度" % len(progress.get("levels", {})))
    else:
        out("    状态 : 尚未创建（首次通关后自动生成）")

    out()
    out("[6] 关卡文件")
    files = engine.list_level_files()
    if not files:
        out("    levels/ 目录下没有关卡文件")
    else:
        ok_count = 0
        for path in files:
            try:
                engine.parse_level(path)
                ok_count += 1
            except EngineError as exc:
                out("    [损坏] %s : %s" % (os.path.basename(path), exc))
        out("    共 %d 个关卡文件，其中 %d 个校验通过" % (len(files), ok_count))

    out()
    out("[7] 确定性自检")
    determinism = _check_determinism()
    for line in determinism:
        out("    %s" % line)

    out()
    out(BANNER)
    out("结论：零外部依赖，可直接开始。")
    out("     运行 python3 tools/game.py list 查看关卡，")
    out("     运行 python3 tools/game.py play <关卡ID> 开始排障。")
    out(BANNER)
    return 0


def _check_determinism() -> List[str]:
    """检查同一状态重复执行的输出是否逐字节相同。"""
    lines: List[str] = []
    try:
        level_docs = engine.list_level_files()
        if not level_docs:
            return ["跳过：没有关卡文件可供检查"]
        level = engine.parse_level(level_docs[0])
        state = engine.reset_state(level.id)
        os.environ[fakek8s.STATE_DIR_ENV] = state
        manifests: List[Dict[str, Any]] = []
        try:
            for path in resolve_manifest_paths(level):
                manifests.extend(fakek8s.load_manifests_from_paths([path]))
        except EngineError:
            manifests = []
        cluster = fakek8s.build_cluster(manifests, level.fault)
        fakek8s.write_cluster(cluster)
        runner = ClusterRunner()
        probe = "kubectl get pods -n %s" % (level.fault.get("namespace", "default"))
        first = runner.run(probe).stdout
        second = runner.run(probe).stdout
        if first == second:
            lines.append("状态 : 同一状态重复执行输出完全一致")
        else:
            lines.append("状态 : 警告，重复执行的输出不一致（会影响可复现性）")
    except Exception as exc:
        lines.append("状态 : 无法完成检查（%s）" % exc)
    return lines


def cmd_reset(args: argparse.Namespace) -> int:
    """重置关卡状态与进度记录。"""
    level = engine.load_level(args.level)
    path = engine.reset_state(level.id)
    out("已重置关卡 %s 的集群状态：%s" % (level.id, path))
    if args.keep_progress:
        out("保留了原有通关记录。")
    else:
        progress = engine.load_progress()
        if level.id in progress.get("levels", {}):
            del progress["levels"][level.id]
            progress["updated_at"] = time.time()
            engine.save_progress(progress)
        out("已清除该关卡的通关记录。")
    return 0


def cmd_hint(args: argparse.Namespace) -> int:
    """揭示某一层提示。"""
    level = engine.load_level(args.level)
    if not level.hints:
        out("关卡 %s 没有配置提示。" % level.id)
        return 0
    tiers = sorted(level.hints.keys())
    tier = args.tier
    if tier is None:
        tier = tiers[0]
        for t in tiers:
            if t not in _used_hint_tiers(level.id):
                tier = t
                break
    if tier not in level.hints:
        out("关卡 %s 没有第 %d 层提示。可用层级：%s" % (level.id, tier, "、".join(str(t) for t in tiers)))
        return 1
    progress = engine.load_progress()
    entry = engine.level_progress(progress, level.id)
    used = set(entry.get("hints_used", []) or [])
    used.add(tier)
    entry["hints_used"] = sorted(used)
    revealed = set(entry.get("hints_revealed", []) or [])
    revealed.add(tier)
    entry["hints_revealed"] = sorted(revealed)
    if entry.get("status") == "not_started":
        entry["status"] = "in_progress"
    progress["updated_at"] = time.time()
    engine.save_progress(progress)

    out("提示（层级 %d / %d）：" % (tier, max(tiers)))
    out(SUB_BANNER)
    out(level.hints[tier])
    out(SUB_BANNER)
    if tier < max(tiers):
        out("下一层提示可用：python3 tools/game.py hint %s --tier %d" % (level.id, tier + 1))
    else:
        out("这是最后一层提示。")
    return 0


def _used_hint_tiers(level_id: str) -> List[int]:
    """已使用的提示层级。"""
    progress = engine.load_progress()
    entry = progress.get("levels", {}).get(level_id, {})
    return list(entry.get("hints_used", []) or [])


def cmd_check(args: argparse.Namespace) -> int:
    """运行评分检查并展示结果。

    默认复用当前已有的模拟集群状态，这样玩家在 play 里改完东西后直接 solve
    判定的是改完之后的集群，而不是被重新初始化。
    加 --fresh 可强制重建为初始故障状态。
    """
    level = engine.load_level(args.level)
    runner = ClusterRunner(namespace=args.namespace)

    state_dir = engine.state_dir_for(level.id)
    has_state = os.path.isfile(os.path.join(state_dir, "_meta.json"))
    reused_state = has_state and not args.fresh
    if args.fresh or not has_state:
        state_dir = build_fake_cluster(level)
    os.environ[fakek8s.STATE_DIR_ENV] = state_dir

    outcomes = engine.execute_checks(level, timeout=args.timeout,
                                        runner=runner.check_command,
                                        history_lookup=runner.matching_history)
    progress = engine.load_progress()
    entry = engine.level_progress(progress, level.id)
    elapsed = float(entry.get("elapsed_seconds", 0) or 0)
    if not elapsed:
        elapsed = time.time() - float(entry.get("started_at", time.time()))
    extra = {
        "elapsed_seconds": elapsed,
        "red_herring_triggered": entry.get("last_red_herring"),
    }
    result = engine.compute_score(level, outcomes, extra)

    _print_check_report(level, result, runner, reused_state=reused_state)
    return 0


def _print_check_report(level: engine.Level, result: engine.ScoreResult,
                        runner: ClusterRunner, reused_state: bool = False) -> None:
    """打印检查与评分报告。"""
    out(BANNER)
    out("关卡 %s 评分报告（执行环境：%s）" % (level.id, runner.mode))
    out(BANNER)
    if reused_state:
        out()
        out("说明：本次检查复用了磁盘上的现存集群状态（结算当前进度）。")
        out("     诊断类检查回看的是命令历史。当前集群已修复时，诊断证据不再存在，")
        out("     用 --fresh 重置为故障态可重新验证诊断判据。")
    out()
    out("逐项检查：")
    out(SUB_BANNER)
    for oc in result.check_outcomes:
        chk = oc.check
        mark = "通过" if oc.passed else "未通过"
        out("[%s] %s (%s)" % (mark, chk.name, chk.id))
        out("    命令: %s" % chk.command)
        for m in oc.matches:
            if not m.passed:
                out("    失败点: %s" % m.describe())
        if not oc.result.ok and oc.result.stderr:
            out("    命令错误: %s" % oc.result.stderr.strip().splitlines()[0])

    out()
    out("评分明细：")
    out(SUB_BANNER)
    for label, score_text, note in result.item_rows():
        out("    %-24s %-10s %s" % (label, score_text, note))
    out(SUB_BANNER)
    out("总分: %d / %d" % (result.score, result.max_score))
    out()

    if result.score >= result.max_score and result.max_score > 0:
        out("恭喜，本关全部达成。")
    else:
        out("尚未全部达成。已失败的检查见上表，每一条都对应一个具体的观察缺口。")
        if not any(not oc.passed for oc in result.check_outcomes):
            out("提示：所有检查都通过了，但评分项未拿满，通常是用时超过了时限。")


def cmd_play(args: argparse.Namespace) -> int:
    """交互式游戏主循环。"""
    level = engine.load_level(args.level)
    runner = ClusterRunner(namespace=args.namespace)

    build_fake_cluster(level)
    os.environ[fakek8s.STATE_DIR_ENV] = engine.state_dir_for(level.id)

    progress = engine.load_progress()
    entry = engine.level_progress(progress, level.id)
    if entry.get("status") == "not_started":
        entry["status"] = "in_progress"
    entry["started_at"] = time.time()
    progress["updated_at"] = time.time()
    engine.save_progress(progress)

    _print_briefing(level, runner)

    if args.command:
        return _run_single_command(level, runner, args.command, args)

    return _interactive_loop(level, runner, args)


def _print_briefing(level: engine.Level, runner: ClusterRunner) -> None:
    """打印事件简报与理论。"""
    out(BANNER)
    out("关卡 %s - %s" % (level.id, level.title))
    out("难度：%s    执行环境：%s" % (level.difficulty, runner.mode))
    out(BANNER)
    out()
    out("【事故简报】")
    out(level.briefing)
    if level.theory:
        out()
        out("【背景原理】")
        out(level.theory)
    out()
    out(SUB_BANNER)
    out("可用命令：kubectl get/describe/logs/exec/apply/set image/rollout undo/scale/delete/patch/top")
    out("交互命令：hint（要提示）、solve（评分）、status（看进度）、reset（重置本关）、exit（退出）")
    out(SUB_BANNER)


def _run_single_command(level: engine.Level, runner: ClusterRunner, command: str,
                        args: argparse.Namespace) -> int:
    """执行单条命令后直接返回（供脚本化使用）。"""
    result = runner.run(command, timeout=args.timeout)
    if result.stdout:
        out(result.stdout.rstrip("\n"))
    if result.stderr:
        err(result.stderr.rstrip("\n"))
    return result.returncode


def _interactive_loop(level: engine.Level, runner: ClusterRunner, args: argparse.Namespace) -> int:
    """交互式主循环。"""
    progress = engine.load_progress()
    entry = engine.level_progress(progress, level.id)
    start_time = float(entry.get("started_at", time.time()))
    command_count = 0

    while True:
        try:
            raw = input("\nk8s-quest[%s]> " % level.id)
        except (EOFError, KeyboardInterrupt):
            out()
            out("已退出关卡 %s。进度已保存。" % level.id)
            return 0
        command = raw.strip()
        if not command:
            continue
        low = command.lower()

        if low in (CMD_HELP, "?"):
            _print_help(level)
            continue
        if low in (CMD_EXIT, CMD_QUIT, "q"):
            out("已退出关卡 %s。进度已保存。" % level.id)
            return 0
        if low == CMD_HINT:
            _interactive_hint(level)
            continue
        if low == CMD_STATUS:
            cmd_status(args)
            continue
        if low == CMD_RESET:
            build_fake_cluster(level)
            os.environ[fakek8s.STATE_DIR_ENV] = engine.state_dir_for(level.id)
            out("已重置本关的集群状态。")
            continue
        if low == CMD_SOLVE:
            elapsed = time.time() - start_time
            code = _attempt_solve(level, runner, args, elapsed, command_count)
            if code == 0:
                return 0
            continue

        command_count += 1
        result = runner.run(command, timeout=args.timeout)
        if result.stdout:
            out(result.stdout.rstrip("\n"))
        if result.stderr:
            err(result.stderr.rstrip("\n"))
        if result.returncode != 0 and not result.stdout:
            err("命令返回码 %d（没有输出）" % result.returncode)


def _print_help(level: engine.Level) -> None:
    """打印交互帮助。"""
    out()
    out("可用命令：")
    out("    hint              揭示下一层提示")
    out("    solve             运行评分检查")
    out("    status            显示总体进度")
    out("    reset             重置本关的集群状态")
    out("    exit              退出本关")
    out("    <任意 kubectl 命令>  例如：kubectl get pods -n shop")
    out()


def _interactive_hint(level: engine.Level) -> None:
    """在交互模式里揭示下一层提示。"""
    used = set(_used_hint_tiers(level.id))
    tiers = sorted(level.hints.keys())
    if not tiers:
        out("本关没有配置提示。")
        return
    nxt = None
    for t in tiers:
        if t not in used:
            nxt = t
            break
    if nxt is None:
        out("所有提示都已揭示过了。")
        return
    cmd_hint(argparse.Namespace(level=level.id, tier=nxt))
    used.add(nxt)


def _attempt_solve(level: engine.Level, runner: ClusterRunner, args: argparse.Namespace,
                   elapsed: float, command_count: int) -> int:
    """执行一次评分尝试，返回 0 表示通关。"""
    outcomes = engine.execute_checks(level, timeout=args.timeout,
                                        runner=runner.check_command,
                                        history_lookup=runner.matching_history)
    progress = engine.load_progress()
    entry = engine.level_progress(progress, level.id)
    extra = {
        "elapsed_seconds": elapsed,
        "red_herring_triggered": entry.get("last_red_herring"),
    }
    result = engine.compute_score(level, outcomes, extra)
    passed = result.score >= result.max_score and result.max_score > 0

    out()
    _print_check_report(level, result, runner)

    hints_used = list(entry.get("hints_used", []) or [])
    engine.record_attempt(
        progress, level.id, result.score, result.max_score, elapsed, passed, hints_used
    )

    if passed:
        out()
        out(BANNER)
        out("关卡完成！总分 %d / %d，用时 %.0f 秒，执行 %d 条命令。" % (result.score, result.max_score, elapsed, command_count))
        out(BANNER)
        if level.solution:
            out()
            out("【解法解析】")
            out(level.solution)
        if level.lesson:
            out()
            out("【可迁移的原则】")
            out(level.lesson)
        out()
        out("下一关：python3 tools/game.py list")
        return 0

    out()
    out("还没过。看看下面这些失败点，想清楚缺的是哪一步观察。")
    failed = [oc for oc in result.check_outcomes if not oc.passed]
    if not failed:
        out("所有检查都通过了，问题可能出在用时（超过了时限会扣掉时间加分）。")
    for oc in failed:
        out("  - %s：%s" % (oc.check.name, oc.check.description or "缺少这一项的观察证据"))
        for m in oc.failures():
            out("      %s" % m.describe())
    out()
    out("可以输入 hint 获取提示，或继续执行命令排查。")
    return 1


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """构造 argparse 解析器。"""
    parser = argparse.ArgumentParser(
        prog="game",
        description="Kubernetes 排障游戏：每个关卡是一个故障，先诊断再修复。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python3 tools/game.py list\n"
            "  python3 tools/game.py play L01\n"
            "  python3 tools/game.py play L01 --command 'kubectl get pods -n shop'\n"
            "  python3 tools/game.py check L01\n"
            "  python3 tools/game.py hint L01 --tier 2\n"
        ),
    )
    sub = parser.add_subparsers(dest="action")

    p_list = sub.add_parser("list", help="列出全部关卡")
    p_list.set_defaults(func=cmd_list)

    p_play = sub.add_parser("play", help="开始或继续一关（交互式）")
    p_play.add_argument("level", help="关卡 ID")
    p_play.add_argument("-n", "--namespace", default=None, help="默认命名空间")
    p_play.add_argument("--command", default=None, help="只执行一条命令后退出")
    p_play.add_argument("--timeout", type=float, default=30.0, help="单条命令超时秒数")
    p_play.set_defaults(func=cmd_play)

    p_check = sub.add_parser("check", help="运行评分检查")
    p_check.add_argument("level", help="关卡 ID")
    p_check.add_argument("-n", "--namespace", default=None, help="默认命名空间")
    p_check.add_argument("--timeout", type=float, default=30.0, help="单条命令超时秒数")
    p_check.add_argument("--fresh", action="store_true",
                         help="重置为初始故障态后再判定。"
                              "诊断类检查回看的是命令历史；当前集群已修复时诊断证据已不存在，"
                              "用本参数可重新验证诊断判据。")
    p_check.set_defaults(func=cmd_check)

    p_hint = sub.add_parser("hint", help="揭示提示")
    p_hint.add_argument("level", help="关卡 ID")
    p_hint.add_argument("--tier", type=int, default=None, help="提示层级")
    p_hint.set_defaults(func=cmd_hint)

    p_reset = sub.add_parser("reset", help="重置关卡状态")
    p_reset.add_argument("level", help="关卡 ID")
    p_reset.add_argument("--keep-progress", action="store_true", help="保留通关记录")
    p_reset.set_defaults(func=cmd_reset)

    p_status = sub.add_parser("status", help="显示总体进度")
    p_status.set_defaults(func=cmd_status)

    p_doctor = sub.add_parser("doctor", help="环境自检")
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except EngineError as exc:
        err("错误：%s" % exc)
        return 1
    except KeyboardInterrupt:
        err()
        err("已中断。")
        return 130
    except Exception as exc:  # pragma: no cover - 兜底，绝不把 traceback 抛给玩家
        err("程序内部出错：%s" % exc)
        err("如果反复出现，请运行 python3 tools/game.py doctor 检查环境。")
        return 1


if __name__ == "__main__":
    sys.exit(main())
