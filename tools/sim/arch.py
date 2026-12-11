"""架构设计与权衡栈 arch：给约束（预算/QPS/SLA/可用区），做一组设计决策，按原则验收。

没有唯一正确解：原则是约束不是路径。双活+单写副本、三区+分片两条组合
都能全 PASS；单区+快切省钱但故障域原则 FAIL，拿部分分。这正是高级面试
考的权衡——不是背标准答案，是在约束下把原则覆盖面做满。

命令：
  arch show --constraints   读约束（预算/QPS/SLA/可用区数）
  arch show --design        读当前已落决策与代价
  arch decide --id X --pick Y   落一个决策（选项属性来自关卡 catalog）
  arch verify               逐原则算结论行（PASS p_budget / FAIL p_isolation ...）

判定哲学：数值关系（预算求和、容量×冗余折扣、故障域数）全部在 verify 内
算成结论行输出，checks 只做字符串匹配——match_expectation 没有数值语义，
这是 dep simulate 输出 RetryAmplification 的现成范式。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from . import state as _state


def _arch(world):
    return world.setdefault("arch", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _catalog(world):
    return _arch(world).get("catalog") or {}


def _decisions(world):
    return _arch(world).setdefault("decisions", {})


def _picked(world, did):
    pick = _decisions(world).get(did)
    opts = _catalog(world).get(did) or {}
    return pick, (opts.get(pick) or {})


def _cost(world):
    total = 0
    for did in _catalog(world):
        _, attrs = _picked(world, did)
        total += int(attrs.get("cost_wan") or 0)
    return total


def _verify_lines(world) -> List[str]:
    """逐原则计算结论行。每条原则一个 category，checks 匹配 PASS 行。"""
    c = _arch(world).get("constraints") or {}
    budget = int(c.get("budget_wan") or 0)
    qps_k = int(c.get("qps_target") or 0) // 1000
    lines = []
    cost = _cost(world)
    lines.append("CostWan: %d / BudgetWan: %d" % (cost, budget))
    lines.append(("PASS" if cost <= budget else "FAIL") + " p_budget"
                 + ("" if cost <= budget else "：超出 %d 万" % (cost - budget)))

    _, topo = _picked(world, "zone")
    _, data = _picked(world, "data")
    tz = int(topo.get("zones") or 0)
    dz = int(data.get("zones") or 0)
    iso = tz >= 2 and dz >= 2
    lines.append(("PASS" if iso else "FAIL") + " p_isolation"
                 + ("" if iso else "：应用故障域 %d / 数据故障域 %d，任一单域即单点" % (tz, dz)))

    cap = int(topo.get("capacity_kqps") or 0)
    # 冗余折扣：挂一个可用区后剩下的容量要扛住目标 QPS
    ok_cap = tz > 0 and cap * (tz - 1) >= qps_k * tz
    lines.append(("PASS" if ok_cap else "FAIL") + " p_capacity"
                 + ("" if ok_cap else "：挂一区后剩 %d kqps < 目标 %d kqps"
                    % (cap * (tz - 1) // max(tz, 1), qps_k)))

    _, deg = _picked(world, "degradation")
    deg_pick = _decisions(world).get("degradation") or "none"
    need_rep = bool(deg.get("requires_replica"))
    ok_deg = deg_pick != "none" and (not need_rep or bool(data.get("replica")))
    lines.append(("PASS" if ok_deg else "FAIL") + " p_degradation"
                 + ("" if ok_deg else "：无降级路或降级依赖副本而数据层无副本"))

    _, conflict = _picked(world, "conflict")
    writers = int(data.get("writers") or 1)
    conflict_pick = _decisions(world).get("conflict") or "none"
    ok_data = writers <= 1 or conflict_pick != "none"
    lines.append(("PASS" if ok_data else "FAIL") + " p_data"
                 + ("" if ok_data else "：多写无冲突解决决策"))
    # 关卡自定义附加原则（数据驱动）：限流分层/读写分离/RPO/RTO/演练等
    for rule in c.get("extra_rules") or []:
        rid = rule.get("id")
        rtype = rule.get("type")
        did = rule.get("decision")
        pick, attrs = _picked(world, did)
        ok, why = False, "未决策"
        if pick is not None:
            if rtype == "pick_not_none":
                ok = pick not in (rule.get("not") or ["none"])
                why = "选项 %s 不满足分层/覆盖要求" % pick
            elif rtype == "attr_min":
                val = attrs.get(rule.get("key"))
                ok = val is not None and int(val) >= int(rule.get("min") or 0)
                why = "%s=%s < %s" % (rule.get("key"), val, rule.get("min"))
            elif rtype == "attr_max":
                val = attrs.get(rule.get("key"))
                # 0 是合法值（同步复制 RPO=0），不能用 or 兜底把 0 当缺失
                ok = val is not None and int(val) <= int(rule.get("max") or 0)
                why = "%s=%s > %s" % (rule.get("key"), val, rule.get("max"))
        lines.append(("PASS" if ok else "FAIL") + " %s" % rid + ("" if ok else "：" + why))
    return lines


class ArchSystem:
    name = "arch"

    def matches(self, argv):
        return bool(argv) and argv[0] == "arch"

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
        out = None
        if act == "show":
            if f.get("design"):
                picked = {}
                for did in _catalog(world):
                    pick, attrs = _picked(world, did)
                    picked[did] = {"pick": pick, "cost_wan": int(attrs.get("cost_wan") or 0)}
                out = {"Decisions": picked, "CostWan": _cost(world)}
            else:
                out = {"Constraints": _arch(world).get("constraints") or {}}
        elif act == "decide":
            did, pick = f.get("id"), f.get("pick")
            opts = _catalog(world).get(did) or {}
            if not did or pick not in opts:
                return "", "error: 决策点或选项不存在：%s / %s" % (did, pick), 2
            _decisions(world)[did] = pick
            out = {"Decision": did, "Pick": pick,
                   "CostWan": int((opts.get(pick) or {}).get("cost_wan") or 0),
                   "TotalCostWan": _cost(world)}
        elif act == "verify":
            picked = {did: (_decisions(world).get(did) or "<未决策>")
                      for did in _catalog(world)}
            out = {"Design": picked, "Verdict": _verify_lines(world)}
        if out is None:
            return "", "不支持的命令: arch %s" % act, 2
        _state.save_world(world)
        if act == "verify":
            # 结论行逐行 plain 输出，checks 的 contains 才匹配得到
            return _dump({"Design": out["Design"]}) + "\n" + "\n".join(out["Verdict"]), "", 0
        return _dump(out), "", 0