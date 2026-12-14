"""可靠性预防栈 obs：SLO/错误预算/告警设计/容量规划。

模拟对象是一个"预防决策世界"：SLO 定义与烧录率、告警规则与路由、容量数学。
命令面 promql/amtool/slo/cap 与真实工具同名同形（promql 查作者给定的指标表，
amtool 管 alertmanager 路由，slo/cap 是决策落状态的命令）。
slo burn 是窗口感知的：告警比较的是窗口内平均烧录率，长窗口的滑动平均
会稀释瞬时烧录率（场景用 baseline_error_rate/incident_hours 声明基线与
持续时长）；slo set 重建窗口时同步重建 burn-rate 告警表达式。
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


def _rebuild_burn_alerts(o, slo):
    """窗口重建后，把 burn-rate 告警表达式同步重建成新窗口的联合约束。

    表达式里的 slo_burn_rate_<窗口> 引用必须与 slo.windows 一致，否则
    「重建了窗口」只是改了字段，告警还挂在旧窗口上。每个窗口的阈值取
    slo.burn_thresholds（设计口径：短窗口高阈值保速度、长窗口低阈值保
    持续性），未声明的窗口默认 1。多窗口用 and 联合（同时越限才触发）。
    """
    windows = slo.get("windows") or []
    if not windows:
        return
    thresholds = slo.get("burn_thresholds") or {}
    for a in o.get("alerts") or []:
        expr = a.get("expr") or ""
        if "slo_burn_rate_" not in expr:
            continue
        parts = ["slo_burn_rate_%s > %s" % (w, thresholds.get(w, 1)) for w in windows]
        a["expr"] = parts[0] if len(parts) == 1 else "(" + " and ".join(parts) + ")"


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
                window = f.get("window", "1h")
                hours = {"1h": 1, "6h": 6, "3d": 72}.get(window, 1)
                # 窗口感知：burn-rate 告警比较的是窗口内的平均烧录率。
                # 事件开始时窗口里还装着事件前的基线错误率，长窗口把瞬时
                # 烧录率稀释掉——3d 窗口对快烧迟钝的机制是滑动平均，不是
                # 等累计量越限。场景用 baseline_error_rate + incident_hours
                # 声明基线与当前错误率已持续时长，窗口平均按覆盖比例加权。
                window_burn = burn
                base = slo.get("baseline_error_rate")
                elapsed = float(slo.get("incident_hours") or 0)
                if base is not None and target < 1 and elapsed > 0:
                    base_burn = float(base) / (1 - target)
                    frac = min(1.0, elapsed / float(hours))
                    window_burn = round(base_burn * (1 - frac) + burn * frac, 2)
                out = {"Window": window, "BurnRate": window_burn,
                       "InstantBurnRate": burn,
                       "BudgetConsumedPct": round(window_burn * hours / 720.0 * 100, 1)}
            elif rest and rest[0] == "set":
                if f.get("target"):
                    slo["target"] = float(f["target"])
                if f.get("policy"):
                    slo["policy"] = f["policy"]
                if f.get("windows"):
                    slo["windows"] = f["windows"].split(",")
                    _rebuild_burn_alerts(o, slo)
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
    p = (world.get("fault") or {}).get("params") or {}
    ok = float(s.get("target") or 0) > 0 and bool(s.get("policy")) and len(s.get("windows") or []) >= 2
    if ok and p.get("expect_target") is not None:
        ok = abs(float(s.get("target") or 0) - float(p["expect_target"])) < 1e-9
    if ok and p.get("expect_policy"):
        ok = s.get("policy") == p["expect_policy"]
    if ok and p.get("expect_windows"):
        ok = all(w in (s.get("windows") or []) for w in p["expect_windows"])
    return ok, "SLO 已定义：目标/预算政策/多窗口齐备且与判据一致" if ok else "SLO 尚未定义完整或取值与判据不符（目标/政策/多窗口）"


@faults.register("obs_alert_wrong_signal")
def _alert_signal(world):
    alerts = _obs(world).get("alerts") or []
    ok = bool(alerts) and all(a.get("signal") == "symptom" for a in alerts)
    return ok, "告警全部基于症状信号" if ok else "仍有告警基于原因信号（CPU/内存等），用户无感时会漏报或误报"


@faults.register("obs_paging_noise")
def _paging(world):
    p = (world.get("fault") or {}).get("params") or {}
    alerts = {a.get("name"): a for a in (_obs(world).get("alerts") or [])}
    expect_sev = p.get("expect_sev") or {}
    if expect_sev:
        # 关卡用 expect_sev（告警名 -> 期望分级）声明判据，可附带接收人判据。
        ok = all(n in alerts and alerts[n].get("severity") == sev
                 for n, sev in expect_sev.items())
        if ok and p.get("expect_receiver_ticket"):
            ok = all(alerts[n].get("receiver") == p["expect_receiver_ticket"]
                     for n, sev in expect_sev.items() if sev == "ticket")
        if ok and p.get("expect_receiver_page"):
            ok = all(alerts[n].get("receiver") == p["expect_receiver_page"]
                     for n, sev in expect_sev.items() if sev == "page")
    else:
        expect = p.get("expect") or []
        ok = bool(expect) and all(alerts.get(e.get("name"), {}).get("severity") == e.get("severity")
                                  for e in expect)
    return ok, "paging/ticket 分级与判据一致" if ok else "仍有告警分级错误（该 ticket 的在 paging，或反之）"


@faults.register("obs_capacity_under")
def _capacity(world):
    cap = _obs(world).get("cap") or {}
    p = (world.get("fault") or {}).get("params") or {}
    ok = int(cap.get("plan_replicas") or 0) >= _required(cap)
    if ok and p.get("expect_replicas") is not None:
        ok = int(cap.get("plan_replicas") or 0) == int(p["expect_replicas"])
    return ok, "容量计划满足峰值+余量且与判据一致" if ok else "容量计划低于峰值+余量所需副本数，或与参考决策不符"


@faults.register("obs_burn_single_window")
def _burn_windows(world):
    w = _slo(world).get("windows") or []
    p = (world.get("fault") or {}).get("params") or {}
    ok = "1h" in w and "6h" in w
    if ok:
        # 窗口字段重建后，burn-rate 告警表达式必须同步引用两个窗口，
        # 否则告警仍挂在旧窗口上，检测能力没有真正重建。
        burn_exprs = [a.get("expr") or "" for a in (_obs(world).get("alerts") or [])
                      if "slo_burn_rate_" in (a.get("expr") or "")]
        ok = all("slo_burn_rate_1h" in e and "slo_burn_rate_6h" in e for e in burn_exprs)
    if ok and p.get("expect_target") is not None:
        ok = abs(float(_slo(world).get("target") or 0) - float(p["expect_target"])) < 1e-9
    if ok and p.get("expect_policy"):
        ok = _slo(world).get("policy") == p["expect_policy"]
    return ok, "多窗口 burn-rate 告警已配置（快窗抓急烧、慢窗抓慢烧）" if ok else "burn-rate 告警仍是单窗口或表达式未随窗口重建，慢烧漏报或快烧误报"


for _t in ("obs_slo_undefined", "obs_alert_wrong_signal", "obs_paging_noise",
           "obs_capacity_under", "obs_burn_single_window"):
    faults.register_injector(_t)(lambda fault, world: None)