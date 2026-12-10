"""可靠性预防栈 obs：SLO/错误预算/告警设计/容量规划。

模拟对象是一个"预防决策世界"：SLO 定义与烧录率、告警规则与路由、容量数学。
命令面 promql/amtool/slo/cap 与真实工具同名同形（promql 查作者给定的指标表，
amtool 管 alertmanager 路由，slo/cap 是决策落状态的命令）。
判定哲学不变：resolver 判决策是否到位，不看指标好看与否。
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as _state


def _obs(world):
    return world.setdefault("obs", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _required(cap):
    peak = float(cap.get("peak_qps") or 0)
    per = float(cap.get("per_instance_qps") or 1)
    head = float(cap.get("headroom_pct") or 0)
    return int(math.ceil(peak * (1 + head / 100.0) / per))


class ObsSystem:
    name = "obs"

    def matches(self, argv):
        return bool(argv) and argv[0] in ("promql", "amtool", "slo", "cap")

    def handle(self, argv, world):
        o = _obs(world)
        cmd = argv[0]
        f = {}
        i = 1
        rest = []
        while i < len(argv):
            t = argv[i]
            if t.startswith("--"):
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    f[t[2:]] = argv[i + 1]
                    i += 2
                    continue
                f[t[2:]] = "true"
            else:
                rest.append(t)
            i += 1
        out = None
        if cmd == "promql":
            expr = " ".join(rest[1:]) if rest and rest[0] == "query" else " ".join(rest)
            expr = expr.strip("'\"")
            table = o.get("metrics") or {}
            if expr in table:
                out = {"data": {"result": [{"value": [1765300000, str(table[expr])]}]}}
            else:
                return "", "no data: 表达式不在本关指标表里: %s" % expr, 1
        elif cmd == "slo":
            slo = o.setdefault("slo", {})
            if rest and rest[0] == "show":
                out = {"Service": slo.get("service"), "Target": slo.get("target"),
                       "ErrorRate": slo.get("error_rate"), "Policy": slo.get("policy"),
                       "Windows": slo.get("windows") or []}
            elif rest and rest[0] == "burn":
                target = float(slo.get("target") or 0)
                err = float(slo.get("error_rate") or 0)
                burn = round(err / (1 - target), 2) if target < 1 else 0.0
                hours = {"1h": 1, "6h": 6, "3d": 72}.get(f.get("window", "1h"), 1)
                out = {"Window": f.get("window", "1h"), "BurnRate": burn,
                       "BudgetConsumedPct": round(burn * hours / 720.0 * 100, 1)}
            elif rest and rest[0] == "set":
                if f.get("target"):
                    slo["target"] = float(f["target"])
                if f.get("policy"):
                    slo["policy"] = f["policy"]
                if f.get("windows"):
                    slo["windows"] = f["windows"].split(",")
                out = {"RequestId": "sim"}
        elif cmd == "amtool":
            alerts = o.setdefault("alerts", [])
            if rest and rest[0] == "alert":
                out = {"Alerts": [{"Name": a.get("name"), "Expr": a.get("expr"),
                                   "Signal": a.get("signal"), "Severity": a.get("severity"),
                                   "Receiver": a.get("receiver")} for a in alerts]}
            elif rest and rest[0] == "config":
                out = {"Route": o.get("route") or {}, "Inhibit": o.get("inhibit") or []}
            elif rest and rest[0] == "route":
                for a in alerts:
                    if a.get("name") == f.get("alert"):
                        if f.get("severity"):
                            a["severity"] = f["severity"]
                        if f.get("receiver"):
                            a["receiver"] = f["receiver"]
                out = {"RequestId": "sim"}
            elif rest and rest[0] == "signal":
                for a in alerts:
                    if a.get("name") == f.get("alert"):
                        a["signal"] = f.get("signal")
                out = {"RequestId": "sim"}
            elif rest and rest[0] == "silence":
                o.setdefault("silences", []).append(
                    {"matcher": f.get("matcher"), "duration": f.get("duration")})
                out = {"RequestId": "sim"}
        elif cmd == "cap":
            cap = o.setdefault("cap", {})
            if rest and rest[0] == "show":
                out = {"Service": cap.get("service"), "PeakQPS": cap.get("peak_qps"),
                       "PerInstanceQPS": cap.get("per_instance_qps"), "Replicas": cap.get("replicas"),
                       "HeadroomPct": cap.get("headroom_pct"), "RequiredReplicas": _required(cap)}
            elif rest and rest[0] == "check":
                out = {"PlanReplicas": cap.get("plan_replicas"),
                       "RequiredReplicas": _required(cap),
                       "MeetsPeak": int(cap.get("plan_replicas") or 0) >= _required(cap)}
            elif rest and rest[0] == "plan":
                cap["plan_replicas"] = int(f.get("replicas", "0"))
                out = {"PlanReplicas": cap["plan_replicas"],
                       "MeetsPeak": cap["plan_replicas"] >= _required(cap)}
        if out is None:
            return "", "不支持的命令: %s %s" % (cmd, " ".join(rest[:1])), 2
        _state.save_world(world)
        return _dump(out), "", 0


def _slo(world):
    return _obs(world).get("slo") or {}


@faults.register("obs_slo_undefined")
def _slo_undefined(world):
    s = _slo(world)
    ok = float(s.get("target") or 0) > 0 and bool(s.get("policy")) and len(s.get("windows") or []) >= 2
    return ok, "SLO 已定义：目标/预算政策/多窗口齐备" if ok else "SLO 尚未定义完整（目标/政策/多窗口）"


@faults.register("obs_alert_wrong_signal")
def _alert_signal(world):
    alerts = _obs(world).get("alerts") or []
    ok = bool(alerts) and all(a.get("signal") == "symptom" for a in alerts)
    return ok, "告警全部基于症状信号" if ok else "仍有告警基于原因信号（CPU/内存等），用户无感时会漏报或误报"


@faults.register("obs_paging_noise")
def _paging(world):
    p = (world.get("fault") or {}).get("params") or {}
    expect = p.get("expect") or []
    alerts = {a.get("name"): a for a in (_obs(world).get("alerts") or [])}
    ok = bool(expect) and all(alerts.get(e.get("name"), {}).get("severity") == e.get("severity") for e in expect)
    return ok, "paging/ticket 分级与判据一致" if ok else "仍有告警分级错误（该 ticket 的在 paging，或反之）"


@faults.register("obs_capacity_under")
def _capacity(world):
    cap = _obs(world).get("cap") or {}
    ok = int(cap.get("plan_replicas") or 0) >= _required(cap)
    return ok, "容量计划满足峰值+余量" if ok else "容量计划低于峰值+余量所需副本数"


@faults.register("obs_burn_single_window")
def _burn_windows(world):
    w = _slo(world).get("windows") or []
    ok = "1h" in w and "6h" in w
    return ok, "多窗口 burn-rate 告警已配置（快窗抓急烧、慢窗抓慢烧）" if ok else "burn-rate 告警仍是单窗口，慢烧漏报或快烧误报"


for _t in ("obs_slo_undefined", "obs_alert_wrong_signal", "obs_paging_noise",
           "obs_capacity_under", "obs_burn_single_window"):
    faults.register_injector(_t)(lambda fault, world: None)