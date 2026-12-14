"""复合故障与止损优先级栈 chaos：多事件并发 + 回合时钟，考「先止哪个血」。

引擎的故障模型是单故障（刻意不动），复合现场整段装在 environment.chaos 里：
多个 incident 各自有 stages（症状随回合推进）、级联脚本（指定回合未止血则
波及核心链路）、资损逐回合累加。回合时钟在 sim 层、由 chaos advance 命令
推进，**纯函数演化、无随机数、不依赖 wall-clock**——同一命令序列重放十遍
输出逐字节一致，排障训练的可重复前提在这里同样成立。

命令：
  chaos status    只读：回合/各事件当前症状/核心链路健康/资损累计
  chaos triage --incident X --action freeze|degrade|rollback|fix|ignore
                  落一个止损决策（立即效果 + 记 triage_log）
  chaos advance   回合+1：未止血事件推 stage、级联按脚本触发、资损累加
  chaos report    只读判决：TriageOrder/CoreLinkSaved/LossFrozen/逐规则 PASS 行

**checks 只允许用只读命令（status/report）**：execute_checks 在评分时跑命令，
绝不能让评分本身推进回合。回合 0 的症状靠 diagnosis 回看历史机制取得。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from . import state as _state

MITIGATING = ("freeze", "degrade", "rollback")


def _chaos(world):
    return world.setdefault("chaos", {})


def _dump(o):
    return json.dumps(o, ensure_ascii=False, indent=2)


def _incidents(world):
    return _chaos(world).setdefault("incidents", {})


def _log(world):
    return _chaos(world).setdefault("triage_log", [])


def _status(world):
    inc = {}
    for name, it in _incidents(world).items():
        stages = it.get("stages") or [""]
        stage = min(int(it.get("stage") or 0), len(stages) - 1)
        inc[name] = {"Kind": it.get("kind"), "Link": it.get("link"),
                     "Stage": stage, "Symptom": stages[stage],
                     "Mitigated": bool(it.get("mitigated")),
                     "RootFixed": bool(it.get("root_fixed"))}
    return {"Turn": int(_chaos(world).get("turn") or 0),
            "MaxTurns": int(_chaos(world).get("max_turns") or 0),
            "Incidents": inc,
            "CoreLinks": _chaos(world).get("core_links") or {},
            "LossAccrued": int(_chaos(world).get("loss") or 0)}


def _evolve(world):
    """回合推进：纯函数，只依赖 (incidents, turn, triage_log)。"""
    c = _chaos(world)
    turn = int(c.get("turn") or 0)
    for it in _incidents(world).values():
        if not it.get("mitigated"):
            stages = it.get("stages") or [""]
            it["stage"] = min(int(it.get("stage") or 0) + 1, len(stages) - 1)
    for cas in c.get("cascades") or []:
        if int(cas.get("at_turn") or -1) == turn:
            src = _incidents(world).get(cas.get("incident")) or {}
            if not src.get("mitigated"):
                link = (c.get("core_links") or {}).get(cas.get("target_link"))
                if link is not None:
                    link["health"] = max(0, int(link.get("health") or 0)
                                         - int(cas.get("damage") or 0))
    for it in _incidents(world).values():
        if it.get("kind") == "money" and not it.get("mitigated"):
            c["loss"] = int(c.get("loss") or 0) + int(it.get("per_turn_loss") or 0)


def _rule_verdicts(world) -> List[str]:
    c = _chaos(world)
    log = _log(world)
    lines = []
    for rule in c.get("rules") or []:
        rid, rtype = rule.get("id"), rule.get("type")
        ok, why = True, ""
        if rtype == "money_first":
            limit = int(rule.get("by_turn") or 2)
            for name, it in _incidents(world).items():
                if it.get("kind") != "money":
                    continue
                frozen = [e for e in log if e["incident"] == name
                          and e["action"] in ("freeze", "rollback")
                          and int(e["turn"]) <= limit]
                if not frozen:
                    ok, why = False, "资损事件 %s 未在最迟回合 %d 内冻结（回合 0 到 %d 落 freeze/rollback 才算）" % (name, limit, limit)
        elif rtype == "core_before_root":
            for name, it in _incidents(world).items():
                if it.get("kind") != "core":
                    continue
                fixes = [i for i, e in enumerate(log)
                         if e["incident"] == name and e["action"] == "fix"]
                for fi in fixes:
                    prior = [e for e in log[:fi]
                             if e["incident"] == name and e["action"] == "degrade"]
                    if not prior:
                        ok, why = False, "核心链路 %s 先修根因后降级，顺序反了" % name
        elif rtype == "noise_last":
            k = int(rule.get("first_k") or 2)
            for e in log[:k]:
                it = _incidents(world).get(e["incident"]) or {}
                if it.get("kind") == "noise":
                    ok, why = False, "噪音事件 %s 占用了前 %d 个动作" % (e["incident"], k)
        lines.append(("PASS" if ok else "FAIL") + " order_%s" % rid
                     + ("" if ok else "：" + why))
    return lines


def _report(world):
    c = _chaos(world)
    links = c.get("core_links") or {}
    saved = all(int(v.get("health") or 0) >= int(c.get("core_health_floor") or 60)
                for v in links.values())
    frozen = all(it.get("mitigated") for it in _incidents(world).values()
                 if it.get("kind") == "money")
    return {"Turn": int(c.get("turn") or 0),
            "TriageOrder": ["%s:%s@%d" % (e["incident"], e["action"], e["turn"])
                            for e in _log(world)],
            "CoreLinkSaved": saved, "LossFrozen": frozen,
            "LossAccrued": int(c.get("loss") or 0),
            "Verdict": _rule_verdicts(world)}


class ChaosSystem:
    name = "chaos"

    def matches(self, argv):
        return bool(argv) and argv[0] == "chaos"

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
        if act == "status":
            return _dump(_status(world)), "", 0
        if act == "report":
            rep = _report(world)
            return _dump({k: v for k, v in rep.items() if k != "Verdict"}) \
                + "\nCoreLinkSaved: %s\nLossFrozen: %s" % (
                    "true" if rep["CoreLinkSaved"] else "false",
                    "true" if rep["LossFrozen"] else "false") \
                + "\n" + "\n".join(rep["Verdict"]), "", 0
        if act == "triage":
            name, action = f.get("incident"), f.get("action")
            it = _incidents(world).get(name)
            if it is None:
                return "", "error: 事件不存在：%s" % name, 2
            allowed = it.get("allowed") or list(MITIGATING) + ["fix", "ignore"]
            if action not in allowed:
                return "", "error: 事件 %s 不允许动作 %s" % (name, action), 2
            turn = int(_chaos(world).get("turn") or 0)
            _log(world).append({"turn": turn, "incident": name, "action": action})
            if action in MITIGATING:
                it["mitigated"] = True
            elif action == "fix":
                it["root_fixed"] = True
            _state.save_world(world)
            return _dump({"Triaged": name, "Action": action, "Turn": turn,
                          "Mitigated": bool(it.get("mitigated"))}), "", 0
        if act == "advance":
            c = _chaos(world)
            c["turn"] = min(int(c.get("turn") or 0) + 1, int(c.get("max_turns") or 0))
            _evolve(world)
            _state.save_world(world)
            return _dump(_status(world)), "", 0
        return "", "不支持的命令: chaos %s" % act, 2