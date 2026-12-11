"""机制建设与治理栈 mech：给预算与维护容量，选治理机制组合，看季度后指标。

练的是高级 SRE 的影响力判断层：不是「会不会修故障」，是「建什么机制、
不建什么、为什么」。陷阱机制（大盘美化 effect≈0、静态阈值短期降噪但
误报延迟回升）与维护成本拖累（建得起还要养得起）是考点核心。

命令：
  mech show                 目录+基线+目标+预算+已投
  mech build --mechanism X  投一个机制（超预算拒绝，code 1）
  mech remove --mechanism X 撤一个机制
  mech quarter              季度+1，打印两季度稳态推演
  mech report               只读推演（不推进季度也能算，评分与操作解耦）

推演是**纯函数、整数运算、固定两季度稳态视距**：只依赖 investments，
与点没点过 quarter 无关——评分读 report，保证同一组合任何时候算都一样。
公式写进关卡 theory，玩家能自己推演：
  同轴边际递减  eff_i = base * 100 / (100 + 40 * 同轴已投序号)
  维护超容量    Σupkeep > upkeep_budget → 误报 +8
  静态阈值陷阱  视距内误报 +10/个（短期降噪的代价延迟到账）
  指标 clamp    noise∈[5,100] mttr∈[5,240] falsepos∈[2,100]
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from . import state as _state


def _mech(world):
    return world.setdefault("mech", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _catalog(world):
    return _mech(world).get("catalog") or {}


def _investments(world):
    return _mech(world).setdefault("investments", [])


def _spent(world):
    cat = _catalog(world)
    return sum(int((cat.get(m) or {}).get("cost") or 0) for m in _investments(world))


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def projection(world) -> Dict[str, Any]:
    """两季度稳态推演：纯函数，只依赖 investments 与 catalog/baseline。"""
    m = _mech(world)
    base = m.get("baseline") or {}
    targets = m.get("targets") or {}
    cat = _catalog(world)
    delta = {"noise_pct": 0, "mttr_min": 0, "false_pos_pct": 0}
    axis_count: Dict[str, int] = {}
    upkeep = 0
    static_traps = 0
    for name in _investments(world):
        spec = cat.get(name) or {}
        axis = str(spec.get("axis") or "misc")
        i = axis_count.get(axis, 0)
        axis_count[axis] = i + 1
        for key, val in (spec.get("effect") or {}).items():
            if key in delta:
                delta[key] += int(int(val) * 100 // (100 + 40 * i))
        upkeep += int(spec.get("upkeep") or 0)
        if spec.get("trap") == "static_threshold":
            static_traps += 1
    noise = _clamp(int(base.get("noise_pct") or 0) + delta["noise_pct"], 5, 100)
    mttr = _clamp(int(base.get("mttr_min") or 0) + delta["mttr_min"], 5, 240)
    falsepos = _clamp(int(base.get("false_pos_pct") or 0) + delta["false_pos_pct"], 2, 100)
    over_upkeep = upkeep > int(m.get("upkeep_budget") or 0)
    if over_upkeep:
        falsepos = _clamp(falsepos + 8, 2, 100)
    falsepos = _clamp(falsepos + 10 * static_traps, 2, 100)
    spent = _spent(world)
    verdict = []
    for key, metric, tkey in (("mech_noise", noise, "noise_pct"),
                              ("mech_mttr", mttr, "mttr_min"),
                              ("mech_falsepos", falsepos, "false_pos_pct")):
        tgt = int(targets.get(tkey) or 0)
        ok = metric <= tgt
        verdict.append(("PASS" if ok else "FAIL") + " %s：%d / 目标 %d" % (key, metric, tgt))
    ok_budget = spent <= int(m.get("budget") or 0)
    verdict.append(("PASS" if ok_budget else "FAIL") + " mech_budget：%d / 预算 %d"
                   % (spent, int(m.get("budget") or 0)))
    ok_upkeep = not over_upkeep
    verdict.append(("PASS" if ok_upkeep else "FAIL") + " mech_upkeep：%d / 维护容量 %d"
                   % (upkeep, int(m.get("upkeep_budget") or 0)))
    ok_balance = all(v <= 2 for v in axis_count.values())
    verdict.append(("PASS" if ok_balance else "FAIL") + " mech_balance：单轴最多 2 笔，实际 %s"
                   % (axis_count or "{}"))
    return {"NoisePct": noise, "MttrMin": mttr, "FalsePosPct": falsepos,
            "Upkeep": upkeep, "Spent": spent, "AxisCount": axis_count,
            "Verdict": verdict}


class MechSystem:
    name = "mech"

    def matches(self, argv):
        return bool(argv) and argv[0] == "mech"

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
        m = _mech(world)
        if act == "show":
            out = {"Quarter": int(m.get("quarter") or 0),
                   "Budget": m.get("budget"), "UpkeepBudget": m.get("upkeep_budget"),
                   "Spent": _spent(world), "Baseline": m.get("baseline"),
                   "Targets": m.get("targets"),
                   "Investments": _investments(world),
                   "Catalog": {k: {kk: vv for kk, vv in v.items() if kk != "trap"}
                               for k, v in _catalog(world).items()}}
            return _dump(out), "", 0
        if act == "build":
            name = f.get("mechanism")
            spec = _catalog(world).get(name)
            if spec is None:
                return "", "error: 机制不存在：%s" % name, 2
            if name in _investments(world):
                return "", "error: 机制已投：%s" % name, 2
            cost = int(spec.get("cost") or 0)
            if _spent(world) + cost > int(m.get("budget") or 0):
                return "", "error: 超预算：%d + %d > %d" % (
                    _spent(world), cost, int(m.get("budget") or 0)), 1
            _investments(world).append(name)
            _state.save_world(world)
            return _dump({"Built": name, "Cost": cost, "Spent": _spent(world)}), "", 0
        if act == "remove":
            name = f.get("mechanism")
            if name not in _investments(world):
                return "", "error: 未投过：%s" % name, 2
            _investments(world).remove(name)
            _state.save_world(world)
            return _dump({"Removed": name, "Spent": _spent(world)}), "", 0
        if act in ("quarter", "report"):
            if act == "quarter":
                m["quarter"] = int(m.get("quarter") or 0) + 1
                _state.save_world(world)
            proj = projection(world)
            head = {k: v for k, v in proj.items() if k != "Verdict"}
            head["Quarter"] = int(m.get("quarter") or 0)
            head["Horizon"] = "两季度稳态"
            return _dump(head) + "\n" + "\n".join(proj["Verdict"]), "", 0
        return "", "不支持的命令: mech %s" % act, 2