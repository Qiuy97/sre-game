"""架构韧性栈 res：超时/重试预算/熔断/降级/舱壁/限流 + 备份恢复演练。

模拟对象是依赖链上的韧性配置与 DR 状态。res cascade --trace 给出
超时与重试的放大数学（级联故障的核心判据）；dr 命令落备份/恢复/演练状态。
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
    return chain, amp, total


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
                chain, amp, total = _cascade(world)
                out = {"Chain": chain, "AmplifiedTimeoutMs": total, "RetryAmplification": amp}
        elif cmd == "dr":
            dr = r.setdefault("dr", {})
            if act == "show":
                out = {"RpoMin": dr.get("rpo_min"), "RtoMin": dr.get("rto_min"),
                       "BackupAgeMin": dr.get("backup_age_min"), "DrillLast": dr.get("drill_last"),
                       "Restored": dr.get("restored", False), "DowntimeMin": dr.get("downtime_min")}
            elif act == "backup":
                dr["backup_age_min"] = 0
                out = {"BackupAgeMin": 0}
            elif act == "restore":
                dr["restored"] = True
                dr["downtime_min"] = dr.get("restore_downtime")
                out = {"Restored": True, "DowntimeMin": dr["downtime_min"]}
            elif act == "drill":
                dr["drill_last"] = "2026-12-10"
                dr["downtime_min"] = dr.get("drill_downtime")
                out = {"DrillLast": dr["drill_last"], "DowntimeMin": dr["downtime_min"]}
        if out is None:
            return "", "不支持的命令: %s %s" % (cmd, act), 2
        _state.save_world(world)
        return _dump(out), "", 0


def _params(world):
    return (world.get("fault") or {}).get("params") or {}


@faults.register("res_retry_amplification")
def _retry(world):
    p = _params(world)
    s = _svc(world, p.get("service") or "")
    ok = int(s.get("retry_max") or 0) <= int(p.get("max_retry") or 1) and \
        int(s.get("timeout_ms") or 0) < int(p.get("downstream_timeout") or 1)
    return ok, "超时与重试预算已收敛（不再放大级联）" if ok else "超时>=下游或重试预算过大：故障会被放大成级联"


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