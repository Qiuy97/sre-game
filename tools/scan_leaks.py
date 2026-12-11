"""泄漏门禁：扫仓库与线上响应，内部标识零命中才许部署。

用法：
    python3 tools/scan_leaks.py --rules ~/k8s-quest-private            # 扫仓库
    python3 tools/scan_leaks.py --rules ~/k8s-quest-private --url http://127.0.0.1:8770/

规则（字面量/正则/allow 豁免）全部在私有 tokens.yaml，**本文件零内部字面量**。
allow 条目必须带 reason 且经用户过目；allow 命中单独列审计清单。
命中非豁免规则 → exit 1。部署前仓库+线上双扫，部署后再扫线上。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import urllib.request
from typing import Any, Dict, List, Tuple

import yaml

SCAN_DIRS = ("levels", "knowledge", "web", "tools", "docs")
SCAN_EXT = (".yaml", ".yml", ".py", ".js", ".css", ".html", ".md", ".sh")
TOP_FILES = ("README.md", "CLAUDE.md", "DESIGN.md")


def load_rules(rules_dir: str) -> List[Dict[str, Any]]:
    with open(os.path.join(rules_dir, "tokens.yaml"), "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data.get("rules") or []


def matches(text: str, rule: Dict[str, Any]) -> List[Tuple[int, str]]:
    pat = str(rule.get("pattern") or "")
    out = []
    if rule.get("kind") == "regex":
        for i, line in enumerate(text.splitlines(), 1):
            if re.search(pat, line):
                out.append((i, line.strip()[:90]))
    else:
        for i, line in enumerate(text.splitlines(), 1):
            if pat and pat in line:
                out.append((i, line.strip()[:90]))
    return out


def allowed(rel: str, rule: Dict[str, Any]) -> bool:
    for a in rule.get("allow") or []:
        p = str(a.get("path") or "")
        if p and (rel == p or rel.endswith("/" + p)):
            return True
    return False


def scan_repo(root: str, rules: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    hits, audits = [], []
    files = []
    for d in SCAN_DIRS:
        base = os.path.join(root, d)
        for dirpath, _dirnames, names in os.walk(base):
            if "fonts" in dirpath.split(os.sep):
                continue
            for n in names:
                if n.endswith(SCAN_EXT):
                    files.append(os.path.join(dirpath, n))
    for n in TOP_FILES:
        p = os.path.join(root, n)
        if os.path.isfile(p):
            files.append(p)
    for path in sorted(files):
        rel = os.path.relpath(path, root)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        for r in rules:
            # scope: cases 的规则只扫案例文件（云栈模拟阿里云产品是游戏设计）
            if r.get("scope") == "cases" and rel != os.path.join("knowledge", "cases.yaml"):
                continue
            for line, ctx in matches(text, r):
                tag = "%s:%d [%s] %s" % (rel, line, r.get("id"), ctx)
                if allowed(rel, r):
                    audits.append(tag + "（豁免：%s）" % reason_of(rel, r))
                else:
                    hits.append(tag)
    return hits, audits


def reason_of(rel: str, rule: Dict[str, Any]) -> str:
    for a in rule.get("allow") or []:
        p = str(a.get("path") or "")
        if p and (rel == p or rel.endswith("/" + p)):
            return str(a.get("reason") or "")
    return ""


def scan_url(base: str, rules: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    base = base.rstrip("/") + "/"
    urls = [base + "api/levels", base + "api/acts", base + "api/knowledge",
            base + "api/case/list", base + "static/app.js",
            base + "static/style.css", base + "static/index.html"]
    try:
        with urllib.request.urlopen(base + "api/levels", timeout=20) as r:
            import json
            levels = json.loads(r.read().decode()).get("levels") or []
        urls += [base + "api/level?id=" + str(l.get("id")) for l in levels]
        with urllib.request.urlopen(base + "api/case/list", timeout=20) as r:
            groups = json.loads(r.read().decode()).get("groups") or []
        for g in groups:
            urls += [base + "api/case?id=" + str(c.get("id")) for c in g.get("cases") or []]
    except Exception as exc:
        return ["无法枚举线上端点：%s" % exc], []
    hits, audits = [], []
    for u in urls:
        try:
            with urllib.request.urlopen(u, timeout=20) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as exc:
            hits.append("%s 读取失败：%s" % (u, exc))
            continue
        for r_ in rules:
            if r_.get("scope") == "cases" and "/api/case" not in u:
                continue
            for line, ctx in matches(text, r_):
                tag = "%s:%d [%s] %s" % (u, line, r_.get("id"), ctx)
                if allowed(u, r_):
                    audits.append(tag)
                else:
                    hits.append(tag)
    return hits, audits


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(description="泄漏门禁")
    ap.add_argument("--rules", required=True)
    ap.add_argument("--url", default=None, help="扫线上响应而非仓库")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    args = ap.parse_args(argv[1:])
    rules = load_rules(os.path.expanduser(args.rules))
    if args.url:
        hits, audits = scan_url(args.url, rules)
    else:
        hits, audits = scan_repo(args.root, rules)
    for a in audits:
        print("ALLOW  " + a)
    for h in hits:
        print("LEAK   " + h)
    print("命中 %d，豁免 %d" % (len(hits), len(audits)))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))