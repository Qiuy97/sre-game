"""多技术栈模拟器框架。

## 为什么要有这一层

原项目只模拟 Kubernetes：玩家敲 `kubectl ...`，`tools/fakek8s.py` 给出输出。
但真实排障的现场远不止 k8s——同样是"服务变慢了"，现场可能是：

    一台 Linux 主机的磁盘 IO 打满
    一个 MySQL 实例的锁等待
    一次 DNS 解析变慢
    一个 JVM 的 GC 频繁

要练"资深 SRE 的全技术栈"，就必须让这些现场**能被观察到、能被诊断、能被修复**。

## 架构

    tools/sim/
    ├── __init__.py   命令路由 + 系统注册表
    ├── state.py      模拟世界（World）的构建、存取、快照
    ├── linux.py      Linux 主机：top/free/vmstat/iostat/ss/ps/df/dmesg/journalctl
    ├── net.py        网络与接入：dig/nslookup/ping/curl/openssl/ss
    ├── mysql.py      MySQL：慢查询、锁等待、连接数、主从延迟
    ├── redis.py      Redis：大 key、内存淘汰、慢日志
    ├── kafka.py      Kafka：消费滞后、重复消费、分区不均
    ├── jvm.py        JVM 运行时：GC、线程池、堆外内存
    └── faults.py     故障判定注册表（按 fault.type 分派）

每个技术栈实现同一个接口：

    class SimSystem:
        name = "linux"
        def matches(self, argv) -> bool: ...
        def handle(self, argv, world) -> Tuple[str, str, int]: ...

`matches` 决定"这条命令归我管"，`handle` 执行它并返回
`(stdout, stderr, returncode)`——与 kubectl 那条路完全一致的形状，
所以引擎的断言、评分、诊断回看全部可以原样复用。

## 与 k8s 那条路的关系

`tools/game.py` 的路由顺序是：**先问 sim，没人管才走 k8s**。
kubectl 命令永远由 k8s 那条路处理，所以现有 19 关的行为一字不变。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

# 技术栈注册表：名字 -> SimSystem 实例
SYSTEMS: Dict[str, "SimSystem"] = {}


class SimSystem:
    """一个被模拟的技术栈。

    子类要实现两件事：
      matches(argv)  —— 这条命令是不是我的
      handle(argv, world) —— 执行它
    """

    name = "base"

    def matches(self, argv: List[str]) -> bool:
        raise NotImplementedError

    def handle(self, argv: List[str], world: Any) -> Tuple[str, str, int]:
        raise NotImplementedError


def register(system: SimSystem) -> None:
    """把一个技术栈登记到注册表。"""
    SYSTEMS[system.name] = system


def _load_systems() -> None:
    """导入并登记所有内置技术栈。

    延迟到第一次路由时才做：终端版 `k8s.sh play L01` 根本不需要
    MySQL 模拟器，不该为它付导入成本。

    导入是**逐个容错**的：某个技术栈的模块有问题，
    不该让其它技术栈和整个游戏一起挂掉。

    但**不能静默**——技术栈悄悄消失是最难查的一类问题：
    游戏照常跑、照常发分，只是那个栈的命令全部落到别的模拟器上，
    或者直接"不支持的命令"。所以这里必须打一条 stderr 警告，
    并由 selftest 断言"该注册的栈都注册上了"。
    """
    if SYSTEMS:
        return
    import importlib
    for modname, cls_name in (("linux", "LinuxSystem"),
                              ("net", "NetSystem"),
                              ("mysql", "MySQLSystem"),
                              ("redis", "RedisSystem"),
                              ("kafka", "KafkaSystem"),
                              ("jvm", "JVMSystem"),
                              ("release", "ReleaseSystem"),
                              ("cloud", "CloudSystem"),
                              ("obs", "ObsSystem"),
                              ("ic", "IcSystem"),
                              ("res", "ResSystem"),
                              ("dep", "DepSystem"),
                              ("arch", "ArchSystem"),
                              ("chaos", "ChaosSystem"),
                              ("mech", "MechSystem")):
        try:
            mod = importlib.import_module("." + modname, __package__)
        except Exception as exc:  # pragma: no cover - 单个技术栈坏了不该拖垮全局
            sys.stderr.write(
                "[sim] 警告：技术栈 %s 加载失败（%s: %s），"
                "该栈的命令将无法执行\n"
                % (modname, type(exc).__name__, exc))
            continue
        cls = getattr(mod, cls_name, None)
        if cls is None:
            sys.stderr.write("[sim] 警告：%s 里找不到 %s\n" % (modname, cls_name))
            continue
        register(cls())


def route(argv: List[str]) -> Optional[Tuple[str, str, int]]:
    """把一条命令路由到对应的技术栈。

    返回 None 表示"没有技术栈管这条命令"，调用方应该走 k8s 那条路。

    **本关声明的技术栈有优先权**。
    有些命令是多个技术栈都关心的（curl、cat、grep……），
    如果按注册顺序"谁先匹配上算谁的"，
    就会出现"写的是网络关卡，结果命令跑到了 Linux 模拟器上"的怪事。
    所以先按关卡自己声明的 stack 试一遍，再回落到其它技术栈。
    """
    if not argv:
        return None
    _load_systems()
    from . import state
    world = state.load_world()
    stack = str(world.get("stack") or "")
    ordered: List[SimSystem] = []
    if stack in SYSTEMS:
        ordered.append(SYSTEMS[stack])
    for system in SYSTEMS.values():
        if system not in ordered:
            ordered.append(system)
    for system in ordered:
        if system.matches(argv):
            return system.handle(argv, world)
    return None


def known_fault_types() -> set:
    """所有技术栈注册过的故障类型。

    engine 在校验关卡的 fault.type 时会问这个，
    这样新增一个技术栈不必去改 engine 的静态列表。
    """
    _load_systems()
    from . import faults
    return set(faults.RESOLVERS) | set(faults.INJECTORS)


# 全部技术栈都应当注册成功。
# selftest 用它来守住"某个栈悄悄消失"这种问题。
EXPECTED_SYSTEMS = ("linux", "net", "mysql", "redis", "kafka", "jvm", "release", "cloud", "obs", "ic", "res", "dep", "arch", "chaos", "mech")


def stack_of(level: Any) -> str:
    """这一关属于哪个技术栈。"""
    raw = getattr(level, "raw", {}) or {}
    return str(raw.get("stack") or "k8s")


__all__ = ["SimSystem", "SYSTEMS", "register", "route", "stack_of",
           "known_fault_types"]
