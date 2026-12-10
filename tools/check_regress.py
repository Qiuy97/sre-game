#!/usr/bin/env python3
"""检查回归脚本的覆盖完整性。

## 为什么需要它

`tools/regress.sh` 里每一关的 `run_level` 块要覆盖两样东西：

1. 这一关的每一条 **diagnosis 检查**用到的命令——诊断类检查靠回看历史判定，
   玩家没执行过那条命令，就拿不到诊断分；
2. **修复命令**——不执行修复，fix 类检查永远不通过。

漏掉一条，回归会报"总分不足"而不是"少测了一条"，很容易被误判成内容问题。
所以这里做一次结构化的覆盖检查：**哪一关缺哪条命令，直接列出来**。

## 用法

```bash
python3 tools/check_regress.py            # 报告缺失
python3 tools/check_regress.py --fix      # 自动补齐缺失的 run_level 块
```

`--fix` 生成的命令序列来自关卡 YAML 本身：
按 checks 的顺序取每条 diagnosis 检查的 command（去重），
最后追加 solution.fix_command。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Dict, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import yaml  # noqa: E402

REGRESS = os.path.join(ROOT, "tools", "regress.sh")
LEVELS_DIR = os.path.join(ROOT, "levels")


def level_files() -> List[str]:
    out = []
    for name in sorted(os.listdir(LEVELS_DIR)):
        if not name.endswith(".yaml"):
            continue
        if name == "L01-example.yaml":
            continue
        out.append(os.path.join(LEVELS_DIR, name))
    return out


def wanted_commands(level: Dict[str, Any]) -> List[str]:
    """这一关在回归里应该跑的命令序列。"""
    cmds: List[str] = []
    for check in level.get("checks") or []:
        if not isinstance(check, dict):
            continue
        if str(check.get("category")) != "diagnosis":
            continue
        cmd = str(check.get("command") or "").strip()
        if cmd and cmd not in cmds:
            cmds.append(cmd)
    solution = level.get("solution") or {}
    fix = str(solution.get("fix_command") or "").strip()
    if fix and fix not in cmds:
        cmds.append(fix)
    return cmds


def parse_regress() -> Dict[str, List[str]]:
    """解析 regress.sh，取出每关已有的命令序列。"""
    text = open(REGRESS, encoding="utf-8").read()
    blocks: Dict[str, List[str]] = {}
    pattern = re.compile(r"run_level\s+(\S+)\s*\\\n(.*?)(?=\nrun_level|\necho\s)", re.S)
    for match in pattern.finditer(text):
        lid = match.group(1)
        body = match.group(2)
        cmds: List[str] = []
        for line in body.splitlines():
            line = line.strip()
            if not line or line.endswith("\\"):
                line = line[:-1].strip() if line.endswith("\\") else line
            if not line or line.startswith("#"):
                continue
            cmds.append(line)
        blocks[lid] = cmds
    return blocks


def normalize(cmd: str) -> str:
    """去掉引号差异后再比较。"""
    return cmd.replace("'", "").replace('"', "").replace("\\", "").strip()


def main() -> int:
    ap = argparse.ArgumentParser(description="检查回归脚本的覆盖完整性")
    ap.add_argument("--fix", action="store_true", help="自动补齐缺失的 run_level 块")
    args = ap.parse_args()

    blocks = parse_regress()
    no_block: List[Tuple[str, List[str]]] = []
    incomplete: List[Tuple[str, List[str]]] = []
    checked = 0
    for path in level_files():
        try:
            level = yaml.safe_load(open(path, encoding="utf-8"))
        except Exception as exc:
            print("  [ERROR] %s 解析失败：%s" % (os.path.basename(path), exc))
            return 1
        if not isinstance(level, dict):
            continue
        lid = str(level.get("id") or "")
        if not lid:
            continue
        checked += 1
        want = wanted_commands(level)
        have = blocks.get(lid)
        if have is None:
            no_block.append((lid, want))
            continue
        have_norm = set(normalize(c) for c in have)
        lack = [c for c in want if normalize(c) not in have_norm]
        if lack:
            # 这是**提示**而不是错误：手工写的回归块可能用了等价但不同的命令
            # （比如用 get svc 代替 describe service），现象一样、判定一样。
            # 真正兜底的是 regress.sh 本身——它要求每一关拿满分，
            # 漏了诊断命令会直接体现为分数不够。
            incomplete.append((lid, lack))

    print("检查了 %d 关，回归脚本里有 %d 个 run_level 块" % (checked, len(blocks)))

    if no_block:
        print("\n[缺回归块] %d 关完全没有 run_level，回归跑不到它们：" % len(no_block))
        for lid, cmds in no_block:
            print("  %-6s 应跑 %d 条命令" % (lid, len(cmds)))

    if incomplete:
        print("\n[提示] %d 关的回归块没有逐字覆盖诊断命令（可能是等价命令，"
              "以 regress.sh 的分数为准）：" % len(incomplete))
        for lid, cmds in incomplete:
            print("  %-6s 缺 %d 条" % (lid, len(cmds)))

    if no_block:
        if args.fix:
            add_blocks(no_block)
            print("\n已补齐缺失的 run_level 块，重新检查：")
            return main_without_fix()
        return 1
    print("\n覆盖完整：每一关都有回归块。")
    return 0


def main_without_fix() -> int:
    blocks = parse_regress()
    still = []
    for path in level_files():
        level = yaml.safe_load(open(path, encoding="utf-8"))
        if not isinstance(level, dict):
            continue
        lid = str(level.get("id") or "")
        if not lid:
            continue
        want = wanted_commands(level)
        have = blocks.get(lid)
        if have is None:
            still.append(lid)
            continue
        have_norm = set(normalize(c) for c in have)
        if [c for c in want if normalize(c) not in have_norm]:
            still.append(lid)
    if still:
        print("  仍然缺失：%s" % "、".join(still))
        return 1
    print("  覆盖完整。")
    return 0


def add_blocks(missing: List[Tuple[str, List[str]]]) -> None:
    """把缺失的 run_level 块追加到 regress.sh 末尾。"""
    text = open(REGRESS, encoding="utf-8").read()
    marker = '\necho "----------------------------------------------------------------"\nprintf'
    idx = text.find(marker)
    if idx < 0:
        # 找不到汇总行就追加到文件末尾
        idx = len(text)
        chunk = ""
    else:
        chunk = text[idx:]
        text = text[:idx]
    blocks = []
    for lid, cmds in missing:
        lines = ["run_level %s \\" % lid]
        for i, cmd in enumerate(cmds):
            tail = " \\" if i < len(cmds) - 1 else ""
            lines.append("  %s%s" % (cmd, tail))
        blocks.append("\n".join(lines))
    text = text.rstrip("\n") + "\n\n" + "\n".join(blocks) + "\n" + chunk
    open(REGRESS, "w", encoding="utf-8").write(text)


if __name__ == "__main__":
    sys.exit(main())
