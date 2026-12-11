"""推理链覆盖度度量与 lint：追踪每轮作者化进度，守质量 bar。

用法：
    python3 tools/reasoning_coverage.py                 # 每关 authored/total + 总计
    python3 tools/reasoning_coverage.py --levels Z01 L01
    python3 tools/reasoning_coverage.py --lint          # knowledge 存在性/组内 why≤1/禁用词/跨关重复句
    python3 tools/reasoning_coverage.py --gate-first-batch   # 首批 22 关 <100% 时 exit 1

作者化单位是 check 级（why/read/knowledge），度量单位是编译后 step 级
（authored = 该步 why 与 read 均非兜底）。fix 步看 fix_reasoning，decision 步看条目级。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "web"))

import engine  # noqa: E402
import levels_api  # noqa: E402
import knowledge_api  # noqa: E402

FIRST_BATCH = ["Z0%d" % i for i in range(1, 10)] + \
              ["L01"] + ["L0%d" % i for i in range(2, 10)] + \
              ["L10", "L11", "L12", "L13"]

BANNED = ("综上所述", "值得注意的是", "这一步很重要", "仔细观察输出",
          "正确选项", "参考答案", "未编写", "占位", "TODO", "敬请期待")


def step_stats(level) -> Dict[str, Any]:
    steps = levels_api.build_steps(level, "coverage")
    total = len(steps)
    authored = sum(1 for s in steps if s.get("authored"))
    return {"total": total, "authored": authored}


def lint(level, topics_ids) -> List[str]:
    issues = []
    raw = level.raw
    # knowledge id 存在性（check 级 + fix_reasoning + decisions）
    kids = []
    for c in level.checks:
        kids += c.knowledge
    fr = raw.get("fix_reasoning") or {}
    kids += [str(k) for k in (fr.get("knowledge") or [])]
    for d in raw.get("decisions") or []:
        kids += [str(k) for k in (d.get("knowledge") or [])]
    for k in kids:
        if k not in topics_ids:
            issues.append("%s: knowledge id 不存在 %s" % (level.id, k))
    # 同命令组内 why ≤1
    groups: Dict[str, int] = {}
    for c in level.checks:
        if c.category == "diagnosis" and c.why:
            groups[c.command] = groups.get(c.command, 0) + 1
    for cmd, n in groups.items():
        if n > 1:
            issues.append("%s: 同命令组内 why %d 条（应≤1）%s" % (level.id, n, cmd[:50]))
    # 禁用词
    texts = [c.why + c.read for c in level.checks]
    texts += [str(fr.get("why") or "") + str(fr.get("read") or "")]
    for d in raw.get("decisions") or []:
        texts.append(str(d.get("why") or "") + str(d.get("read") or ""))
    for t in texts:
        for w in BANNED:
            if w in t:
                issues.append("%s: 禁用词「%s」" % (level.id, w))
    return issues


def sentences(level) -> List[str]:
    out = []
    texts = [c.why + "\n" + c.read for c in level.checks]
    fr = level.raw.get("fix_reasoning") or {}
    texts.append(str(fr.get("why") or "") + "\n" + str(fr.get("read") or ""))
    for t in texts:
        for s in re.split(r"[。！？\n]", t):
            s = s.strip()
            if len(s) >= 12:
                out.append(s)
    return out


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="推理链覆盖度与 lint")
    ap.add_argument("--levels", nargs="*", default=None)
    ap.add_argument("--lint", action="store_true")
    ap.add_argument("--gate-first-batch", action="store_true")
    args = ap.parse_args(argv[1:])

    topics_ids = {t["id"] for t in knowledge_api.load_topics()}
    files = engine.list_level_files()
    rows = []
    all_issues = []
    sent_map: Dict[str, List[str]] = {}
    for path in files:
        lid = os.path.splitext(os.path.basename(path))[0]
        lv = engine.load_level(lid)
        if args.levels and lv.id not in args.levels:
            continue
        st = step_stats(lv)
        rows.append((lv.id, st))
        if args.lint:
            all_issues += lint(lv, topics_ids)
            for s in sentences(lv):
                sent_map.setdefault(s, []).append(lv.id)
    total = sum(r[1]["total"] for r in rows)
    auth = sum(r[1]["authored"] for r in rows)
    for lid, st in rows:
        print("%-6s %2d/%2d authored" % (lid, st["authored"], st["total"]))
    print("总计 %d/%d 步作者化（%.0f%%）" % (auth, total, 100.0 * auth / max(total, 1)))
    fb = [r for r in rows if r[0] in FIRST_BATCH]
    fb_t = sum(r[1]["total"] for r in fb)
    fb_a = sum(r[1]["authored"] for r in fb)
    print("首批 %d 关：%d/%d 步" % (len(fb), fb_a, fb_t))
    if args.lint:
        dup = {s: ids for s, ids in sent_map.items() if len(set(ids)) > 1}
        for s, ids in dup.items():
            all_issues.append("跨关卡重复句：%s（%s）" % (s[:40], ",".join(sorted(set(ids)))))
        for i in all_issues:
            print("LINT " + i)
        print("lint 问题 %d" % len(all_issues))
    if args.gate_first_batch and fb_a < fb_t:
        print("首批未达 100%", file=sys.stderr)
        return 1
    if args.lint and all_issues:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))