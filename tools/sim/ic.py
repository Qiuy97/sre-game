"""故障指挥栈 ic：ICS 角色/定级/通报/决策序列。

模拟对象是一次事故的指挥状态：sev、三角色（commander/comms/ops）、
通报节奏与渠道、决策序列、升级与关闭。命令面 ic 与真实 incident-command
工具的动作同形。resolver 判指挥结构是否到位，而不是事故是否修好——
指挥轴的判据是"组织对不对"，修复是 ops 的事。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

from . import faults
from . import state as _state


def _ic(world):
    return world.setdefault("ic", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


class IcSystem:
    name = "ic"

    def matches(self, argv):
        return bool(argv) and argv[0] == "ic"

    def handle(self, argv, world):
        ic = _ic(world)
        rest = [a for a in argv[1:] if not a.startswith("--")]
        f = {}
        i = 1
        while i < len(argv):
            t = argv[i]
            if t.startswith("--"):
                key = t[2:]
                # reason/postmortem 是自由文本：吞到下一个 --flag 为止，
                # 否则含空格的理由会被截成第一个词（I05 实测踩坑）
                if key in ("reason", "postmortem"):
                    vals = []
                    j = i + 1
                    while j < len(argv) and not argv[j].startswith("--"):
                        vals.append(argv[j])
                        j += 1
                    f[key] = " ".join(vals)
                    i = j
                    continue
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    f[key] = argv[i + 1]
                    i += 2
                    continue
                f[key] = "true"
            i += 1
        act = rest[0] if rest else ""
        out = None
        if act == "status":
            out = {"Sev": ic.get("sev"), "Roles": ic.get("roles") or {},
                   "CadenceMin": ic.get("cadence_min"), "Channel": ic.get("channel"),
                   "Decisions": ic.get("decisions") or [], "Escalations": ic.get("escalations") or [],
                   "Closed": ic.get("closed", False), "Postmortem": ic.get("postmortem")}
        elif act == "declare":
            ic["sev"] = f.get("sev")
            out = {"Sev": ic["sev"]}
        elif act == "assign":
            ic.setdefault("roles", {})[f.get("role")] = f.get("person")
            out = {"Roles": ic["roles"]}
        elif act == "comms":
            if f.get("cadence"):
                ic["cadence_min"] = int(f["cadence"])
            if f.get("channel"):
                ic["channel"] = f["channel"]
            out = {"CadenceMin": ic.get("cadence_min"), "Channel": ic.get("channel")}
        elif act == "decide":
            ic.setdefault("decisions", []).append(
                {"action": f.get("action"), "reason": f.get("reason", "")})
            out = {"Decisions": ic["decisions"]}
        elif act == "escalate":
            ic.setdefault("escalations", []).append(f.get("to"))
            out = {"Escalations": ic["escalations"]}
        elif act == "close":
            ic["closed"] = True
            ic["postmortem"] = f.get("postmortem")
            out = {"Closed": True, "Postmortem": ic["postmortem"]}
        if out is None:
            return "", "不支持的命令: ic %s" % act, 2
        _state.save_world(world)
        return _dump(out), "", 0


def _params(world):
    return (world.get("fault") or {}).get("params") or {}


@faults.register("ic_no_commander")
def _no_commander(world):
    roles = _ic(world).get("roles") or {}
    ok = all(roles.get(r) for r in ("commander", "comms", "ops"))
    return ok, "ICS 三角色已分工到人" if ok else "指挥结构缺角色：没人统一决策/没人对外通报/没人动手"


@faults.register("ic_wrong_sev")
def _wrong_sev(world):
    ok = _ic(world).get("sev") == _params(world).get("expect_sev")
    return ok, "定级与影响面判据一致" if ok else "定级错误：升级不足或过度升级"


@faults.register("ic_no_comms")
def _no_comms(world):
    ic = _ic(world)
    p = _params(world)
    ok = bool(ic.get("channel")) and int(ic.get("cadence_min") or 999) <= int(p.get("expect_cadence_max") or 15)
    return ok, "通报渠道与节奏已建立" if ok else "无通报节奏：业务/客服/管理层在信息真空里自行猜测"


@faults.register("ic_wrong_decision")
def _wrong_decision(world):
    p = _params(world)
    want = p.get("expect_decisions") or ([p.get("expect_decision")] if p.get("expect_decision") else [])
    got = [d.get("action") for d in (_ic(world).get("decisions") or [])]
    ok = got == want
    return ok, "决策序列与场景判据一致" if ok else "决策序列错误：顺序或动作与止血/根因权衡不符"


@faults.register("ic_hold_too_long")
def _hold(world):
    ds = [d.get("action") for d in (_ic(world).get("decisions") or [])]
    ok = ds.count("hold") <= 1 and any(a != "hold" for a in ds)
    return ok, "已在止血与根因之间做出取舍" if ok else "hold 超过一次或始终未止血：观察不能代替决策"


for _t in ("ic_no_commander", "ic_wrong_sev", "ic_no_comms", "ic_wrong_decision", "ic_hold_too_long"):
    faults.register_injector(_t)(lambda fault, world: None)