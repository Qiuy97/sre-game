"""发布与变更模拟器。

## 覆盖的排查方向

    配置漂移          → 同一个服务，不同实例上的配置不一致
    依赖版本冲突      → 升级了依赖，序列化格式变了，老代码读不了
    灰度不一致        → 新旧版本之间不兼容，灰度比例越高越严重
    回滚引发次生故障  → 回滚了应用但没回滚数据（或反过来）
    连接重建风暴      → 发布时所有实例同时重连下游

## 为什么这一类单独成一幕

前面几幕的故障都是"系统自己变坏了"。这一幕的故障是
**"人做了一件事，系统跟着变坏了"**——变更引发的故障。

它的排查路径与其它幕不同：

    其它幕：现象 → 定位到组件 → 修组件
    这一幕：现象 → 定位到组件 → **定位到是哪次变更** → 判断该不该回滚

所以这一幕的命令以"**查变更记录**"为主：
部署历史、配置差异、依赖树、灰度分组、回滚记录。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as sim_state


class ReleaseSystem:
    """发布与变更相关的命令。"""

    name = "release"

    COMMANDS = ("deployctl", "diff", "mvn", "helm", "releasectl", "gradle")

    def matches(self, argv: List[str]) -> bool:
        if not argv:
            return False
        cmd = argv[0]
        if cmd in self.COMMANDS:
            return True
        if cmd == "cat":
            # 只认应用自己的配置文件（/opt/app/...），不与 Linux 模拟器冲突
            if len(argv) < 2:
                return False
            return argv[1].startswith("/opt/")
        return False

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        cmd = argv[0]
        fn = getattr(self, "_cmd_" + cmd, None)
        if fn is None:
            return "", "bash: %s: command not found\n" % cmd, 127
        out, err, code = fn(argv, world)
        if out and not out.endswith("\n"):
            out += "\n"
        return out, err, code

    # -- 取变更记录 ------------------------------------------------
    def _releases(self, world: Dict[str, Any]) -> Dict[str, Any]:
        """这一关的变更记录。"""
        fault = world.get("fault") or {}
        host = world.get("hosts", {}).get(str(fault.get("target") or ""))
        if host and host.get("release"):
            return host["release"]
        for host in world.get("hosts", {}).values():
            if host.get("release"):
                return host["release"]
        return {}

    def _cmd_deployctl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """deployctl：部署与灰度状态。"""
        rel = self._releases(world)
        sub = argv[1] if len(argv) > 1 else "status"
        if sub in ("history", "revisions"):
            lines = ["REVISION  TIME                 CHANGED-BY        MESSAGE"]
            for r in rel.get("history", []) or []:
                lines.append("%-9s %-20s %-16s %s"
                             % (r.get("revision"), r.get("time", ""),
                                r.get("author", ""), r.get("message", "")))
            return "\n".join(lines), "", 0
        if sub == "canary":
            lines = ["CANARY ANALYSIS",
                     "  weight: %s" % str(rel.get("canary_weight", "0%")),
                     "  replicas: %s" % str(rel.get("canary_replicas", "0")),
                     "  metrics:"]
            for k, v in (rel.get("canary_metrics") or {}).items():
                lines.append("    %s: %s" % (k, v))
            return "\n".join(lines), "", 0
        # status
        lines = ["NAME             READY  UP-TO-DATE  AVAILABLE  REVISION",
                 "%-16s %-6s %-11s %-10s %s"
                 % (rel.get("name", "order-service"),
                    rel.get("ready", "3/3"), rel.get("up_to_date", "3"),
                    rel.get("available", "3"), rel.get("revision", "12"))]
        for inst in rel.get("instances", []) or []:
            lines.append("  %-14s revision=%-4s config_hash=%s"
                         % (inst.get("name", ""), inst.get("revision", ""),
                            inst.get("config_hash", "")))
        return "\n".join(lines), "", 0

    def _cmd_diff(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """diff：两处配置的差异。"""
        rel = self._releases(world)
        diff = rel.get("config_diff")
        if diff:
            return diff, "", 0
        return ("", "", 1)

    def _cmd_cat(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """cat /opt/app/...：应用自己的配置文件。"""
        rel = self._releases(world)
        path = argv[1] if len(argv) > 1 else ""
        content = (rel.get("config_files") or {}).get(path)
        if content is None:
            content = (rel.get("config_files") or {}).get("*")
        if content is None:
            return ("", "cat: %s: No such file or directory\n" % path, 1)
        return (content, "", 0)

    def _cmd_mvn(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """mvn dependency:tree：依赖版本。"""
        rel = self._releases(world)
        tree = rel.get("dependency_tree")
        if tree:
            return tree, "", 0
        return ("", "", 1)

    def _cmd_helm(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        """helm history / get values。"""
        rel = self._releases(world)
        sub = argv[1] if len(argv) > 1 else "history"
        if sub == "history":
            lines = ["REVISION  UPDATED                  STATUS     CHART      APP VERSION"]
            for r in (rel.get("helm_history") or []):
                lines.append("%-9s %-25s %-10s %-10s %s"
                             % (r.get("revision"), r.get("updated", ""),
                                r.get("status", "deployed"), rel.get("chart", "order-service"),
                                r.get("app_version", "1.0.0")))
            return "\n".join(lines), "", 0
        if sub == "get":
            values = rel.get("helm_values") or {}
            return "\n".join("%s: %s" % (k, v) for k, v in values.items()), "", 0
        return ("", "", 1)

    def _cmd_gradle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_mvn(argv, world)

    def _cmd_releasectl(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        return self._cmd_deployctl(argv, world)


# --------------------------------------------------------------------------
# 故障类型：配置漂移
# --------------------------------------------------------------------------

@faults.register_injector("release_config_drift")
def _inject_config_drift(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"配置漂移"落到主机上。

    现象要能互相印证：
      - deployctl status 显示不同实例的 config_hash 不一样
      - diff 两个实例的配置能看到具体的差异
      - 有一个实例的行为与其它不同
    """
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("revision") or "12")
    rel["ready"] = str(params.get("ready") or "3/3")
    rel["up_to_date"] = str(params.get("up_to_date") or "3")
    rel["available"] = str(params.get("available") or "3")
    instances = []
    for i in range(int(params.get("instances") or 3)):
        instances.append({
            "name": "order-service-%s-%d" % (params.get("hash_prefix", "7c9d4f6b8"), i),
            "revision": str(params.get("revision") or "12"),
            "config_hash": str(params.get("hashes", ["a1b2c3", "a1b2c3", "d4e5f6"])[i]),
        })
    rel["instances"] = instances
    rel["config_diff"] = str(params.get("config_diff") or (
        "--- order-service-7c9d4f6b8-0/config/application.yml\n"
        "+++ order-service-7c9d4f6b8-2/config/application.yml\n"
        "@@\n"
        "-timeout-ms: 3000\n"
        "+timeout-ms: 30000\n"))
    rel["config_files"] = {"/opt/app/config/application.yml": (
        "server:\n"
        "  port: 8080\n"
        "timeout-ms: %d\n"
        "retry:\n"
        "  max-attempts: 3\n"
        % int(params.get("timeout_ms") or 3000))}
    rel["history"] = [
        {"revision": "11", "time": "2026-11-10 09:12:03",
         "author": "ci-bot", "message": "chore: bump timeout to 3000"},
        {"revision": "12", "time": "2026-11-10 10:41:22",
         "author": "ops-team", "message": "feat: raise downstream timeout to 30000"},
    ]


@faults.register("release_config_drift")
def _resolved_config_drift(world: Dict[str, Any]) -> Tuple[bool, str]:
    """配置漂移消除了吗？

    判据：所有实例的 config_hash 一致。
    不是"接口不报错了"——漂移的实例可能只是慢一点，症状并不明显。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    hashes = {str(i.get("config_hash")) for i in (rel.get("instances") or [])}
    if len(hashes) <= 1 and hashes:
        return True, "所有实例的配置已一致"
    return False, "实例配置仍然不一致：%s" % "、".join(sorted(hashes))


# --------------------------------------------------------------------------
# 故障类型：依赖版本冲突
# --------------------------------------------------------------------------

@faults.register_injector("release_dependency_conflict")
def _inject_dependency_conflict(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把"依赖版本冲突"落到主机上。"""
    params = fault.get("params") or {}
    host = world.get("hosts", {}).get(str(fault.get("target") or ""))
    if not host:
        return
    rel = host.setdefault("release", {})
    rel["name"] = str(params.get("app") or "order-service")
    rel["revision"] = str(params.get("revision") or "13")
    rel["dependency_tree"] = str(params.get("dependency_tree") or (
        "[INFO] com.ecommerce:order-service:jar:3.5.0\n"
        "[INFO] +- com.ecommerce:common-model:jar:2.9.0:compile\n"
        "[INFO] +- com.ecommerce:common-model:jar:2.4.1:runtime\n"
        "[INFO]    \\- com.fasterxml.jackson.core:jackson-databind:jar:2.15.2:compile\n"))
    rel["config_files"] = {"/opt/app/config/application.yml": (
        "order:\n"
        "  model-version: %s\n" % str(params.get("model_version") or "2.9"))}
    rel["history"] = [
        {"revision": "12", "time": "2026-11-09 18:02:10",
         "author": "ci-bot", "message": "chore: bump common-model to 2.4.1"},
        {"revision": "13", "time": "2026-11-10 02:31:55",
         "author": "ci-bot", "message": "feat: bump common-model to 2.9.0"},
    ]


@faults.register("release_dependency_conflict")
def _resolved_dependency_conflict(world: Dict[str, Any]) -> Tuple[bool, str]:
    """依赖冲突解决了吗？

    判据：运行时的依赖版本与配置声明的版本对上了。
    """
    host = faults.target_host(world)
    if not host:
        return False, "找不到故障对应的主机"
    rel = host.get("release") or {}
    runtime = str(rel.get("runtime_model_version") or "")
    declared = str((rel.get("config_files") or {})
                    .get("/opt/app/config/application.yml", ""))
    if runtime and ("model-version: %s" % runtime) in declared:
        return True, "运行时依赖版本与配置声明一致（%s）" % runtime
    return False, "运行时依赖版本与配置声明仍然不一致"
