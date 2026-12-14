"""依赖图与韧性配置栈 dep：懂系统完整依赖图 + 超时/重试/熔断/降级/限流配置策略 + 可观测覆盖。

SRE 的核心不是背命令，是知道「哪个依赖挂了会怎样、怎么止血、配置策略怎么定」。
本栈模拟一张服务依赖图 + 每个节点的韧性配置 + 可观测覆盖清单：
  dep graph            邻接表 + 每个节点挂掉的爆炸半径
  dep show --service   该节点的超时/重试/熔断/降级/限流/舱壁配置
  dep set ...          改配置（决策落状态）
  dep simulate --kill  推演某依赖挂掉的上游症状与放大倍数
  dep obs --show       指标/告警覆盖清单
  dep obs --add        补指标/告警（可观测性设计决策）
判定哲学不变：resolver 判决策是否到位（单次超时覆盖下游最坏总耗时且总预算不超上游、
重试预算、熔断在场、降级有路、限流舱壁隔离、故障模式有对应告警），不看指标好看与否。

超时口径：每个节点的 timeout_ms 是它调用直接下游的**单次出向超时**，
retry_max 是失败后的额外重试次数。一个节点处理一次入向请求的最坏总耗时
（WorstTotalMs）= (retry_max+1) × timeout_ms。调用方的单次超时必须覆盖
被调方的 WorstTotalMs 加网络余量，否则会在被调方仍在合法处理时提前放弃；
同时调用方自己的总预算 (retry_max+1)×timeout_ms 不得超过上游给的预算。
失败响应到达即释放调用线程，不存在「下游已失败返回、上游还在干等」。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as _state


def _dep(world):
    return world.setdefault("dep", {})


def _svcs(world):
    return _dep(world).setdefault("services", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _upstream(world, name):
    out = []
    for s, cfg in _svcs(world).items():
        if name in (cfg.get("depends") or []):
            out.append(s)
    return sorted(out)


def _blast(world, name):
    seen = {name}
    frontier = [name]
    while frontier:
        cur = frontier.pop()
        for up in _upstream(world, cur):
            if up not in seen:
                seen.add(up)
                frontier.append(up)
    return sorted(seen - {name})


def _amp(world, name):
    """重试放大倍数来自**上游调用方**的重试配置，不是被挂节点自己的。

    payment 挂掉，checkout 重试 3 次 = 每次原始调用变成 4 次打向已坏的
    payment。取直接上游里最坏的那个；没有上游就没有放大。
    """
    ups = _upstream(world, name)
    if not ups:
        return 1
    return max(int((_svcs(world).get(u) or {}).get("retry_max") or 0) + 1
               for u in ups)


class DepSystem:
    name = "dep"

    def matches(self, argv):
        return bool(argv) and argv[0] == "dep"

    def handle(self, argv, world):
        rest = [a for a in argv[1:] if not a.startswith("--")]
        f = {}
        i = 1
        while i < len(argv):
            t = argv[i]
            if t.startswith("--"):
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    f[t[2:]] = argv[i + 1]
                    i += 2
                    continue
                f[t[2:]] = "true"
            i += 1
        act = rest[0] if rest else ""
        svcs = _svcs(world)
        out = None
        if act == "graph":
            out = {"Services": {s: {"Depends": c.get("depends") or [],
                                    "BlastRadius": _blast(world, s)} for s, c in sorted(svcs.items())}}
        elif act == "show":
            c = svcs.get(f.get("service")) or {}
            retry = int(c.get("retry_max") or 0)
            timeout = int(c.get("timeout_ms") or 0)
            out = {"Service": f.get("service"), "Depends": c.get("depends") or [],
                   "TimeoutMs": c.get("timeout_ms"), "RetryMax": c.get("retry_max"),
                   "WorstTotalMs": (retry + 1) * timeout,
                   "Circuit": c.get("circuit"), "Fallback": c.get("fallback"),
                   "RateLimit": c.get("rate_limit"), "Bulkhead": c.get("bulkhead")}
        elif act == "set":
            c = svcs.setdefault(f.get("service"), {})
            for key, flag in (("timeout_ms", "timeout-ms"), ("retry_max", "retry-max"),
                              ("rate_limit", "rate-limit")):
                if f.get(flag) is not None:
                    c[key] = int(f[flag])
            for key, flag in (("circuit", "circuit"), ("fallback", "fallback"), ("bulkhead", "bulkhead")):
                if f.get(flag) is not None:
                    c[key] = f[flag]
            out = {"RequestId": "sim"}
        elif act == "simulate":
            name = f.get("kill")
            out = {"Killed": name, "AffectedUpstream": _blast(world, name),
                   "RetryAmplification": _amp(world, name),
                   "Symptom": "上游调用 %s 超时/拒绝；重试放大 %d 倍；无熔断则线程池被占满级联"
                              % (name, _amp(world, name))}
        elif act == "obs":
            ob = _dep(world).setdefault("observability", {})
            if rest[1:2] == ["--show"] or f.get("show") or (len(rest) > 1 and rest[1] == "show"):
                out = {"Metrics": ob.get("metrics") or [], "Alerts": ob.get("alerts") or []}
            elif f.get("add"):
                kind = f.get("kind") or "metric"
                lst = ob.setdefault("metrics" if kind == "metric" else "alerts", [])
                if f["add"] not in lst:
                    lst.append(f["add"])
                out = {"Added": f["add"], "Kind": kind}
            else:
                out = {"Metrics": ob.get("metrics") or [], "Alerts": ob.get("alerts") or []}
        if out is None:
            return "", "不支持的命令: dep %s" % act, 2
        _state.save_world(world)
        return _dump(out), "", 0


def _params(world):
    return (world.get("fault") or {}).get("params") or {}


def _worst_total(cfg):
    """一个节点处理一次入向请求的最坏总耗时 = 尝试次数 × 单次出向超时。"""
    return (int(cfg.get("retry_max") or 0) + 1) * int(cfg.get("timeout_ms") or 0)


@faults.register("dep_timeout_inverted")
def _timeout(world):
    """超时预算双边界：单次超时 >= 下游最坏总耗时 + 网络余量（下界），
    自己的总预算 (重试+1)×单次超时 <= 上游给的预算（上界）。

    小于下界会在下游仍在合法处理时提前放弃，制造本可避免的失败与重试放大；
    超过上界则上游早已放弃，本层还在占线程做无用功。
    """
    p = _params(world)
    c = _svcs(world).get(p.get("service")) or {}
    down = _svcs(world).get(p.get("downstream")) or {}
    margin = int(p.get("margin_ms") or 500)
    worst = _worst_total(down)
    t = int(c.get("timeout_ms") or 0)
    retry = int(c.get("retry_max") or 0)
    ok_cover = t >= worst + margin
    budget = p.get("budget_ms")
    ok_budget = budget is None or (retry + 1) * t <= int(budget)
    if ok_cover and ok_budget:
        return True, "单次超时覆盖下游最坏总耗时+余量，总预算在上游预算内"
    if not ok_cover:
        return False, ("单次超时 %dms 未覆盖下游最坏总耗时 %dms+余量 %dms：提前放弃制造本可避免的失败与重试放大"
                       % (t, worst, margin))
    return False, ("总预算 (重试%d+1)×单次%dms=%dms 超出上游预算 %sms：上游已放弃，本层仍占线程做无用功"
                   % (retry, t, (retry + 1) * t, budget))


@faults.register("dep_combo_hemostasis")
def _combo(world):
    """综合止血：超时覆盖下游最坏、重试预算收敛、总预算在上游预算内、熔断+降级在场。"""
    p = _params(world)
    c = _svcs(world).get(p.get("service")) or {}
    down = _svcs(world).get(p.get("downstream")) or {}
    margin = int(p.get("margin_ms") or 500)
    worst = _worst_total(down)
    t = int(c.get("timeout_ms") or 0)
    retry = int(c.get("retry_max") or 0)
    budget = p.get("budget_ms")
    missing = []
    if t < worst + margin:
        missing.append("单次超时未覆盖下游最坏总耗时+余量")
    if retry > int(p.get("max_retry") or 1):
        missing.append("重试超预算")
    if budget is not None and (retry + 1) * t > int(budget):
        missing.append("总预算超出上游预算")
    if c.get("circuit") != "on":
        missing.append("无熔断")
    if not c.get("fallback"):
        missing.append("无降级路径")
    if missing:
        return False, "组合缺口仍在：" + "、".join(missing)
    return True, "超时覆盖+重试收敛+总预算受控+熔断降级齐备，组合止血到位"


@faults.register("dep_retry_budget")
def _retry(world):
    p = _params(world)
    c = _svcs(world).get(p.get("service")) or {}
    ok = int(c.get("retry_max") or 0) <= int(p.get("max_retry") or 1)
    return ok, "重试预算已收敛" if ok else "重试次数超预算：放大下游压力"


@faults.register("dep_no_circuit")
def _circuit(world):
    p = _params(world)
    c = _svcs(world).get(p.get("service")) or {}
    ok = c.get("circuit") == "on" and bool(c.get("fallback"))
    return ok, "熔断+降级路径已就位" if ok else "无熔断或无降级：依赖故障打穿业务"


@faults.register("dep_no_isolation")
def _isolation(world):
    p = _params(world)
    c = _svcs(world).get(p.get("service")) or {}
    ok = c.get("bulkhead") == "on" and int(c.get("rate_limit") or 0) > 0
    return ok, "舱壁+限流已隔离爆炸半径" if ok else "无舱壁/限流：一个慢依赖拖垮整池"


@faults.register("dep_obs_gap")
def _obs(world):
    p = _params(world)
    ob = _dep(world).get("observability") or {}
    need = p.get("need_alerts") or []
    ok = all(a in (ob.get("alerts") or []) for a in need)
    return ok, "故障模式已有对应告警覆盖" if ok else "仍有故障模式无告警：坏了没人知道"


for _t in ("dep_timeout_inverted", "dep_retry_budget", "dep_no_circuit",
           "dep_no_isolation", "dep_obs_gap", "dep_combo_hemostasis"):
    faults.register_injector(_t)(lambda fault, world: None)