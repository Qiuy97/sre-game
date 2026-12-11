"""脱敏流水线：把私有目录里的真实案例骨架按映射表转成可公开草稿。

用法：
    python3 tools/anonymize_cases.py --rules ~/k8s-quest-private

输入（全部在私有目录，永不进仓库）：
    sources.yaml   脱敏前骨架（含真实服务名/日期/内部数字）
    mapping.yaml   真实标识 → 虚构标识的字面映射
    tokens.yaml    泄漏扫描规则（用于转换后自检）

输出（写回私有目录）：
    draft_cases.yaml      脱敏草稿（用户过目批准后才追加进 knowledge/cases.yaml）
    anonymize_report.md   逐案例对照报告（原值 → 替换值 → 命中次数）

**本文件不含任何内部字面量**：映射与规则全部来自 --rules 私有目录。
转换后自检：草稿必须零命中 tokens 规则，否则 exit 1 并列出未覆盖标识。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Any, Dict, List, Tuple

import yaml


def load_yaml(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def transform(text: str, literals: List[Tuple[str, str]],
              hits: Dict[str, int]) -> str:
    # 长串优先：避免短串先替换把长串切碎
    for src, dst in sorted(literals, key=lambda kv: -len(kv[0])):
        n = text.count(src)
        if n:
            hits[src] = hits.get(src, 0) + n
            text = text.replace(src, dst)
    return text


def walk_strings(obj: Any, literals: List[Tuple[str, str]],
                 hits: Dict[str, int]) -> Any:
    if isinstance(obj, str):
        return transform(obj, literals, hits)
    if isinstance(obj, list):
        return [walk_strings(x, literals, hits) for x in obj]
    if isinstance(obj, dict):
        return {k: walk_strings(v, literals, hits) for k, v in obj.items()}
    return obj


def scan_text(text: str, rules: List[Dict[str, Any]]) -> List[str]:
    found = []
    for r in rules:
        pat = str(r.get("pattern") or "")
        if r.get("kind") == "regex":
            if re.search(pat, text):
                found.append(str(r.get("id")))
        elif pat and pat in text:
            found.append(str(r.get("id")))
    return found


def _tidy(text: str) -> str:
    """替换后整理：泛化词与中文之间的单空格缝隙合并（「未校验 某信贷产品 信贷」→ 通顺）。"""
    return re.sub(r"(?<=[一-鿿]) (?=[一-鿿])", "", text)


def _tidy_strings(obj: Any) -> Any:
    if isinstance(obj, str):
        return _tidy(obj)
    if isinstance(obj, list):
        return [_tidy_strings(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _tidy_strings(v) for k, v in obj.items()}
    return obj


def inplace(path: str, literals: List[Tuple[str, str]],
            rules: List[Dict[str, Any]], rules_dir: str) -> int:
    """对已有 cases.yaml 就地应用映射：公开案例的公司/产品名严格泛化。

    保留文件头部注释；转换后自检零命中才写回，否则阻塞并列出未覆盖标识。
    """
    with open(path, "r", encoding="utf-8") as fh:
        raw = fh.read()
    header = []
    for line in raw.splitlines():
        if line.startswith("#"):
            header.append(line)
        else:
            break
    data = yaml.safe_load(raw)
    hits: Dict[str, int] = {}
    new = walk_strings(data, literals, hits)
    # width 关掉折行：dump 折行会在解析时折回空格，把整理好的缝隙又塞回来
    blob = yaml.safe_dump(_tidy_strings(new), allow_unicode=True,
                          sort_keys=False, width=1000000)
    leftover = scan_text(blob, rules)
    report = ["# 就地脱敏对照报告（%s）" % os.path.basename(path), ""]
    if hits:
        report.append("| 原值 | 替换为 | 命中次数 |")
        report.append("|---|---|---|")
        for src, n in sorted(hits.items()):
            report.append("| %s | %s | %d |" % (src, dict(literals).get(src, ""), n))
    else:
        report.append("（无映射命中）")
    report.append("")
    if leftover:
        report.append("**未覆盖标识（阻塞）：%s**" % "、".join(leftover))
    rep = os.path.join(rules_dir, "inplace_report.md")
    with open(rep, "w", encoding="utf-8") as fh:
        fh.write("\n".join(report) + "\n")
    print("对照报告：%s（%d 处替换）" % (rep, sum(hits.values())))
    if leftover:
        print("存在未覆盖标识，未写回：补 mapping.yaml 后重跑", file=sys.stderr)
        return 1
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(header) + "\n" + blob)
    print("已写回 %s，自检零命中" % path)
    return 0


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="案例脱敏流水线")
    ap.add_argument("--rules", required=True, help="私有规则目录")
    ap.add_argument("--out", default=None, help="草稿输出路径（默认私有目录内）")
    ap.add_argument("--inplace", default=None,
                    help="对已有 cases.yaml 就地应用映射（公开案例严格脱敏用）")
    args = ap.parse_args(argv[1:])
    rules_dir = os.path.expanduser(args.rules)
    mapping = load_yaml(os.path.join(rules_dir, "mapping.yaml")) or {}
    sources = load_yaml(os.path.join(rules_dir, "sources.yaml")) or {}
    tokens = load_yaml(os.path.join(rules_dir, "tokens.yaml")) or {}
    literals = [(str(k), str(v)) for k, v in (mapping.get("literals") or {}).items()]
    rules = tokens.get("rules") or []

    if args.inplace:
        return inplace(args.inplace, literals, rules, rules_dir)

    draft = []
    report = ["# 脱敏对照报告", ""]
    blocked = False
    for case in sources.get("cases") or []:
        hits: Dict[str, int] = {}
        new = walk_strings(case, literals, hits)
        new["source"] = {"kind": "anonymized",
                         "name": str(case.get("source_name") or "内部实战·已脱敏")}
        new.pop("source_name", None)
        blob = yaml.safe_dump(new, allow_unicode=True)
        leftover = scan_text(blob, rules)
        report.append("## %s %s" % (new.get("id"), new.get("title")))
        report.append("")
        if hits:
            report.append("| 原值 | 替换为 | 命中次数 |")
            report.append("|---|---|---|")
            for src, n in sorted(hits.items()):
                dst = dict(literals).get(src, "")
                report.append("| %s | %s | %d |" % (src, dst, n))
        else:
            report.append("（无映射命中：骨架本身已泛化）")
        report.append("")
        if leftover:
            blocked = True
            report.append("**未覆盖标识（阻塞）：%s**" % "、".join(leftover))
            report.append("")
        draft.append(new)

    out = args.out or os.path.join(rules_dir, "draft_cases.yaml")
    with open(out, "w", encoding="utf-8") as fh:
        yaml.safe_dump({"cases": draft}, fh, allow_unicode=True, sort_keys=False)
    rep = os.path.join(rules_dir, "anonymize_report.md")
    with open(rep, "w", encoding="utf-8") as fh:
        fh.write("\n".join(report) + "\n")
    print("草稿：%s（%d 案例）" % (out, len(draft)))
    print("对照报告：%s" % rep)
    if blocked:
        print("存在未覆盖标识，草稿阻塞：补 mapping.yaml 后重跑", file=sys.stderr)
        return 1
    print("自检：草稿零命中泄漏规则。待用户过目批准后追加进 knowledge/cases.yaml")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))