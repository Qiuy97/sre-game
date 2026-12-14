"""架构韧性栈 res：超时/重试预算/熔断/降级/舱壁/限流 + 备份恢复演练。

模拟对象是依赖链上的韧性配置与 DR 状态。res cascade --trace 给出
超时与重试的放大数学（级联故障的核心判据）：RetryAmplification 是
尝试次数沿链相乘；AmplifiedTimeoutMs 是契约口径合成指标（各层单次
超时按重试权重加权求和，度量预算超支量级）；UserWorstWaitMs 才是
用户侧最坏等待（入口尝试次数×入口单次超时，深层等待嵌套不叠加）。
dr 命令落备份/恢复/演练状态，演练实测耗时传导到生产恢复路径。
resolver 判配置与演练是否到位：RPO 看备份时效，RTO 看演练实测恢复时长。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as _state


def _res(world):
    return world.setdefault("res", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _svc(world, name):
    return (_res(world).get("services") or {}).get(name) or {}


def _cascade(world):
    r = _res(world)
    deps = r.get("deps") or []
    root = (world.get("fault") or {}).get("params", {}).get("root") or (deps[0][0] if deps else "")
    chain = [root]
    cur = root
    seen = {root}
    while True:
        nxt = [b for a, b in deps if a == cur and b not in seen]
        if not nxt:
            break
        cur = nxt[0]
        seen.add(cur)
        chain.append(cur)
    amp = 1
    total = 0
    for depth, name in enumerate(chain):
        s = _svc(world, name)
        retry = int(s.get("retry_max") or 0)
        amp *= (retry + 1)
        total += int(s.get("timeout_ms") or 0) * ((retry + 1) ** depth)
    # 用户侧最坏等待由入口层决定：入口尝试次数 × 入口单次超时。
    # 更深层的等待嵌套在入口的单次尝试之内，不叠加到用户等待上。
    # AmplifiedTimeoutMs 是契约口径合成指标（各层单次超时按重试权重加权
    # 求和），度量沿链预算超支的量级，不是用户墙钟等待。
    root_svc = _svc(world, root)
    user_worst = (int(root_svc.get("retry_max") or 0) + 1) * int(root_svc.get("timeout_ms") or 0)
    return chain, amp, total, user_worst


class ResSystem:
    name = "res"

    def matches(self, argv):
        return bool(argv) and argv[0] in ("res", "dr")

    def handle(self, argv, world):
        r = _res(world)
        cmd = argv[0]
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
        out = None
        if cmd == "res":
            svcs = r.setdefault("services", {})
            if act == "show":
                s = svcs.get(f.get("service")) or {}
                out = {"Service": f.get("service"), "CircuitBreaker": s.get("circuit_breaker"),
                       "Threshold": s.get("threshold"), "TimeoutMs": s.get("timeout_ms"),
                       "RetryMax": s.get("retry_max"), "Fallback": s.get("fallback"),
                       "RateLimit": s.get("rate_limit"), "Bulkhead": s.get("bulkhead")}
            elif act == "set":
                s = svcs.setdefault(f.get("service"), {})
                for key, flag in (("circuit_breaker", "circuit-breaker"), ("threshold", "threshold"),
                                  ("timeout_ms", "timeout-ms"), ("retry_max", "retry-max"),
                                  ("fallback", "fallback"), ("rate_limit", "rate-limit"),
                                  ("bulkhead", "bulkhead")):
                    if f.get(flag) is not None:
                        s[key] = int(f[flag]) if key in ("threshold", "timeout_ms", "retry_max", "rate_limit") else f[flag]
                out = {"RequestId": "sim"}
            elif act == "cascade":
                chain, amp, total, user_worst = _cascade(world)
                out = {"Chain": chain, "AmplifiedTimeoutMs": total,
                       "RetryAmplification": amp, "UserWorstWaitMs": user_worst}
        elif cmd == "dr":
            dr = r.setdefault("dr", {})
            if act == "show":
                out = {"RpoMin": dr.get("rpo_min"), "RtoMin": dr.get("rto_min"),
                       "BackupAgeMin": dr.get("backup_age_min"), "DrillLast": dr.get("drill_last"),
                       "Restored": dr.get("restored", False), "DowntimeMin": dr.get("downtime_min"),
                       "RestoreDowntimeMin": dr.get("restore_downtime")}
            elif act == "backup":
                dr["backup_age_min"] = 0
                out = {"BackupAgeMin": 0}
            elif act == "restore":
                dr["restored"] = True
                dr["downtime_min"] = dr.get("restore_downtime")
                out = {"Restored": True, "DowntimeMin": dr["downtime_min"]}
            elif act == "drill":
                dr["drill_last"] = dr.get("drill_date") or "2026-12-10"
                dr["downtime_min"] = dr.get("drill_downtime")
                # 演练验证过的改进流程要传导到生产恢复路径：演练实测耗时
                # 成为 restore 的执行口径，否则演练只是表演，真实恢复仍是旧流程。
                if dr.get("drill_downtime") is not None:
                    dr["restore_downtime"] = dr.get("drill_downtime")
                out = {"DrillLast": dr["drill_last"], "DowntimeMin": dr["downtime_min"]}
        if out is None:
            return "", "不支持的命令: %s %s" % (cmd, act), 2
        _state.save_world(world)
        return _dump(out), "", 0


def _params(world):
    return (world.get("fault") or {}).get("params") or {}


@faults.register("res_retry_amplification")
def _retry(world):
    """超时与重试预算：重试收敛到预算内，单次超时覆盖直接下游的最坏总耗时
    （下游尝试次数×下游单次超时）加余量。

    比较对象是直接下游而非隔层契约：下游仍在合法重试时提前放弃，
    制造本可避免的失败。上界按跳区分：直接面向外部对端的服务（依赖链
    末端，如 gateway→通道）受对端契约上限约束，超出契约的等待永远等不到
    响应；有直接下游的中间层（如 payment）不适用隔层的通道契约，它的上界
    来自上游覆盖能力——本层最坏总耗时（尝试次数×单次超时）必须能被上游
    单次超时加余量覆盖，否则上游会在本层仍在合法处理时提前放弃。
    """
    p = _params(world)
    name = p.get("service") or ""
    s = _svc(world, name)
    down = _svc(world, p.get("downstream") or "")
    retry = int(s.get("retry_max") or 0)
    t = int(s.get("timeout_ms") or 0)
    margin = int(p.get("margin_ms") or 100)
    worst = (int(down.get("retry_max") or 0) + 1) * int(down.get("timeout_ms") or 0)
    ok_retry = retry <= int(p.get("max_retry") or 1)
    ok_cover = t >= worst + margin
    deps = _res(world).get("deps") or []
    # 依赖链末端没有直接下游，面向的是外部对端（通道），契约约束这一跳。
    faces_peer = not any(a == name for a, _ in deps)
    contract = p.get("contract_ms")
    up_name, up_timeout = "", 0
    if faces_peer and contract is not None:
        ok_upper = t <= int(contract)
    else:
        # 中间层上界：上游单次超时要覆盖本层最坏总耗时+余量（逐层覆盖）。
        ok_upper = True
        ups = [a for a, b in deps if b == name]
        if ups:
            up_name = ups[0]
            up_timeout = int(_svc(world, up_name).get("timeout_ms") or 0)
            if up_timeout > 0:
                ok_upper = up_timeout >= (retry + 1) * t + margin
    if ok_retry and ok_cover and ok_upper:
        return True, "超时与重试预算已收敛（覆盖直接下游最坏总耗时，上界落在本跳约束内）"
    if not ok_retry:
        return False, "重试预算过大：沿链放大下游压力"
    if not ok_cover:
        return False, ("单次超时 %dms 未覆盖直接下游最坏总耗时 %dms+余量：下游仍在合法处理时提前放弃，制造本可避免的失败"
                       % (t, worst))
    if faces_peer and contract is not None:
        return False, ("单次超时 %dms 超出对端契约上限 %sms：契约承诺对端在 %sms 内必返回，多出的等待永远等不到响应，纯粹占线程"
                       % (t, contract, contract))
    return False, ("本层最坏总耗时 (重试%d+1)×单次%dms=%dms 超出上游 %s 单次超时 %dms 的覆盖能力（含余量 %dms）：上游会在本层仍在合法处理时提前放弃，制造本可避免的失败"
                   % (retry, t, (retry + 1) * t, up_name, up_timeout, margin))


@faults.register("res_no_fallback")
def _fallback(world):
    p = _params(world)
    s = _svc(world, p.get("service") or "")
    ok = bool(s.get("fallback")) and s.get("circuit_breaker") == "on"
    return ok, "熔断与降级路径已就位" if ok else "无熔断或无降级路径：依赖故障会直接打穿业务"


@faults.register("res_no_bulkhead")
def _bulkhead(world):
    p = _params(world)
    s = _svc(world, p.get("service") or "")
    ok = s.get("bulkhead") == "on" and int(s.get("rate_limit") or 0) > 0
    return ok, "舱壁与限流已隔离爆炸半径" if ok else "无舱壁/限流：一个慢依赖会拖垮整池线程"


@faults.register("dr_backup_stale")
def _backup(world):
    dr = _res(world).get("dr") or {}
    age = dr.get("backup_age_min")
    ok = (99999 if age is None else int(age)) <= int(dr.get("rpo_min") or 0)
    return ok, "备份时效满足 RPO" if ok else "备份过期：可恢复点落后于 RPO 承诺"


@faults.register("dr_restore_untested")
def _drill(world):
    dr = _res(world).get("dr") or {}
    down = dr.get("downtime_min")
    ok = bool(dr.get("drill_last")) and (99999 if down is None else int(down)) <= int(dr.get("rto_min") or 0)
    return ok, "恢复演练实测满足 RTO" if ok else "恢复未演练或实测超 RTO：承诺的恢复时长没有证据"


for _t in ("res_retry_amplification", "res_no_fallback", "res_no_bulkhead",
           "dr_backup_stale", "dr_restore_untested"):
    faults.register_injector(_t)(lambda fault, world: None)