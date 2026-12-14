#!/usr/bin/env python3
"""告警级别一致性扫描（审计 A5 收尾用）。

对每关：取时间线/症状里最后提到的 P 级（交接时的级别），
与 difficulty 推导的级别比较，输出不一致清单供人工裁决。
只读，不改文件。用法：python3 tools/severity_sweep.py
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import engine  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def diff_sev(d):
    return "p0" if d >= 5 else ("p1" if d >= 4 else "p2")


def main():
    rows = []
    for fn in sorted(os.listdir(os.path.join(ROOT, "levels"))):
        if not fn.endswith(".yaml"):
            continue
        lid = fn.split("-")[0].split(".")[0]
        try:
            lv = engine.load_level(lid)
        except Exception:
            continue
        inc = lv.raw.get("incident", {}) or {}
        declared = str(inc.get("severity", "")).lower()
        text = "\n".join(str(x) for x in (inc.get("timeline") or []))
        text += "\n" + str(inc.get("title", ""))
        mentions = re.findall(r"P[012]", text)
        narrative = mentions[-1].lower() if mentions else ""
        derived = diff_sev(int(lv.raw.get("difficulty", 3)))
        effective = declared if declared in ("p0", "p1", "p2") else derived
        if narrative and narrative != effective:
            rows.append((lid, declared or "-", derived, narrative))
    if rows:
        print("id    declared  difficulty推导  叙事末次P级")
        for r in rows:
            print("%-5s %-9s %-13s %s" % r)
        print("共 %d 关需人工裁决（叙事级别≠面板级别）" % len(rows))
    else:
        print("全部一致")


if __name__ == "__main__":
    main()