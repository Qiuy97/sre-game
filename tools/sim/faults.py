"""故障判定：按 fault.type 分派到各技术栈的判据。

## 判定的是"成因"，不是"结果"

与 k8s 那条路（`fakek8s.fault_is_resolved`）同一个原则：
**看声明的成因是否被消除**，不看某个指标是否好看。

比如"文件句柄耗尽"这一关，成因是"某个进程泄漏了文件句柄"。
判据就该是"那个进程的 fd 数回落了、句柄总数低于上限的九成"，
而不是"现在不报错了"——应用可能只是卡住了没报错。

## 为什么用注册表而不是 if-else

每个技术栈自己注册自己关心的故障类型。加一个新技术栈时，
只在这个包之外新增一个文件，不动这里的代码。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Tuple

# 故障类型 -> 判定函数 (world) -> (修好了吗, 说明)
RESOLVERS: Dict[str, Callable[[Dict[str, Any]], Tuple[bool, str]]] = {}

# 故障类型 -> 注入函数 (fault, world) -> None
# 注入负责把"作者的意图"落到"玩家能观察到的现象"上。
INJECTORS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], None]] = {}


def register(fault_type: str) -> Callable:
    """装饰器：登记一个故障类型的判定函数。

        @register("linux_io_wait")
        def _io_wait(world):
            ...
    """
    def deco(fn: Callable[[Dict[str, Any]], Tuple[bool, str]]):
        RESOLVERS[fault_type] = fn
        return fn
    return deco


def register_injector(fault_type: str) -> Callable:
    """装饰器：登记一个故障类型的注入函数。"""
    def deco(fn: Callable[[Dict[str, Any], Dict[str, Any]], None]):
        INJECTORS[fault_type] = fn
        return fn
    return deco


def apply_fault(fault: Dict[str, Any], world: Dict[str, Any]) -> None:
    """把故障声明落到世界上。"""
    injector = INJECTORS.get(fault.get("type", ""))
    if injector is not None:
        injector(fault, world)


def is_resolved(world: Dict[str, Any]) -> Tuple[bool, str]:
    """当前故障修好了吗。

    返回 (是否修好, 说明)。说明会展示给玩家，所以要写清楚
    "还差什么"，而不是"不对"。
    """
    fault = world.get("fault") or {}
    ftype = str(fault.get("type") or "")
    if not ftype:
        return True, "本关没有注入故障"
    if fault.get("resolved"):
        return True, "故障已被消除"
    resolver = RESOLVERS.get(ftype)
    if resolver is None:
        return False, "故障类型 %s 没有定义修复判据" % ftype
    return resolver(world)


def target_host(world: Dict[str, Any]) -> Dict[str, Any]:
    """故障针对的那台主机。"""
    fault = world.get("fault") or {}
    name = str(fault.get("target") or "")
    return world.get("hosts", {}).get(name, {})


def target_service(world: Dict[str, Any]) -> Dict[str, Any]:
    """故障针对的那个实例。"""
    fault = world.get("fault") or {}
    name = str(fault.get("target") or "")
    return world.get("services", {}).get(name, {})
