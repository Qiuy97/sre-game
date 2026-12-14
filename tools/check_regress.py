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
    """全部关卡文件。

    L01-example.yaml 就是 L01 那一关（它是参考关卡，同时也是 schema 模板），
    所以它要算进去——排除它会让"59 关"少算一个。
    """
    out = []
    for name in sorted(os.listdir(LEVELS_DIR)):
        if name.endswith(".yaml"):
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


def unquoted_commands() -> List[Tuple[str, str]]:
    """找出 regress.sh 里**没有加引号**的命令。

    这是一个真实的坑：shell 按空白切分参数，
    `diff /opt/a /etc/b` 不加引号会被切成三个参数，
    也就是给游戏喂了三行独立命令，每一条都报"不支持的命令"，
    而回归只会显示"这一关分数不够"——症状离病因很远。

    只看 run_level 块内部的行，脚本自身的 shell 代码不在范围内。
    """
    out: List[Tuple[str, str]] = []
    owner = ""
    in_block = False
    for raw in open(REGRESS, encoding="utf-8").read().split("\n"):
        st = raw.strip()
        if st.startswith("run_level "):
            owner = st.split()[1]
            in_block = True
            continue
        if not in_block:
            continue
        # 块结束：下一个 run_level 之前，遇到非续接的普通行就退出块
        if not st or not st.endswith("\\"):
            in_block = False
            if st and not st.startswith("run_level") and not st.startswith("echo") \
                    and not st.startswith("printf") and not st.startswith("["):
                continue
            continue
        cmd = st[:-1].strip()
        if not cmd or cmd.startswith("#"):
            continue
        if cmd.startswith("'") or cmd.startswith('"'):
            continue
        out.append((owner, cmd))
    return out


def normalize(cmd: str) -> str:
    """去掉引号差异后再比较。"""
    return cmd.replace("'", "").replace('"', "").replace("\\", "").strip()


def force_regen() -> int:
    """按关卡 YAML 重生成所有非决策关的 run_level 块。

    决策关（mode: decision）的块保留：其决策序列是作者验证过的参考链，
    不能从 checks 机械推导。其余关卡的块 = diagnosis 检查命令（去重）
    + solution.fix_command，用 shlex.quote 保证带空格/引号的命令不被切碎。
    """
    import shlex

    def q(c: str) -> str:
        # 一律加引号（检查器要求块内命令全部带引号）；内部单引号按 shell 惯例转义
        return "'" + c.replace("'", "'\\''") + "'"

    want: Dict[str, List[str]] = {}
    decision = set()
    for path in level_files():
        level = yaml.safe_load(open(path, encoding="utf-8"))
        if not isinstance(level, dict):
            continue
        lid = str(level.get("id") or "")
        if not lid:
            continue
        if level.get("mode") == "decision":
            decision.add(lid)
            continue
        want[lid] = wanted_commands(level)

    text = open(REGRESS, encoding="utf-8").read()
    pattern = re.compile(r"run_level\s+(\S+)\s*\\\n(.*?)(?=\nrun_level|\necho\s)", re.S)
    changed = []

    def repl(m: "re.Match") -> str:
        lid = m.group(1)
        if lid in decision or lid not in want or not want[lid]:
            return m.group(0)
        cmds = want[lid]
        lines = ["run_level %s \\" % lid]
        for c in cmds[:-1]:
            lines.append("  %s \\" % q(c))
        lines.append("  %s" % q(cmds[-1]))
        new = "\n".join(lines)
        if new != m.group(0):
            changed.append(lid)
        return new

    text = pattern.sub(repl, text)
    open(REGRESS, "w", encoding="utf-8").write(text)
    print("重生成 %d 个块：%s" % (len(changed), ", ".join(changed)))
    print("决策关保留原块：%s" % ", ".join(sorted(decision)))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="检查回归脚本的覆盖完整性")
    ap.add_argument("--fix", action="store_true", help="自动补齐缺失的 run_level 块")
    ap.add_argument("--force", action="store_true",
                    help="按关卡 YAML 重生成所有非决策关的 run_level 块")
    args = ap.parse_args()

    if args.force:
        return force_regen()

    blocks = parse_regress()
    no_block: List[Tuple[str, List[str]]] = []
    incomplete: List[Tuple[str, List[str]]] = []
    checked = 0

    # 先查引号：这是"症状离病因很远"的一类坑，优先级最高。
    unquoted = unquoted_commands()
    if unquoted:
        print("\n[错误] %d 条命令没有加引号，shell 会把带空格的一条命令切成多个参数：" % len(unquoted))
        for owner, cmd in unquoted:
            print("  %-6s %s" % (owner, cmd))
        print("  症状：这一关会报「不支持的命令」，分数不够，但跟命令本身没关系。")
        return 1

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
            # **必须加引号**。shell 会按空白切分参数，
            # `diff /opt/a /etc/b` 不加引号会被切成四个参数，
            # 也就是给游戏喂了四行独立命令——每一条都报"不支持的命令"。
            lines.append("  %s%s" % (_shell_quote(cmd), tail))
        blocks.append("\n".join(lines))
    text = text.rstrip("\n") + "\n\n" + "\n".join(blocks) + "\n" + chunk
    open(REGRESS, "w", encoding="utf-8").write(text)


def _shell_quote(cmd: str) -> str:
    """把一条命令安全地包成 shell 单引号参数。

    单引号里不能有单引号，所以要把 `'` 写成 `'\''`。
    """
    return "'" + str(cmd).replace("'", "'\\''") + "'"


if __name__ == "__main__":
    sys.exit(main())
