"""知识体系索引：把关卡与知识点挂钩，支撑系统学习与面试复习。

这是课程的中枢结构。关卡是"故障现场"，知识点是"底层原理"。
每个知识点声明它由哪些关卡覆盖、它本身如何解释、怎么自查掌握。

数据文件：knowledge/topics.yaml
用法：
    python3 knowledge/index.py list              # 列出全部知识点
    python3 knowledge/index.py topic <id>        # 查看单个知识点详情
    python3 knowledge/index.py by-level <L01>    # 反查某关卡覆盖的知识点
    python3 knowledge/index.py gaps             # 检查关卡与知识点的覆盖缺口
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    print("需要 pyyaml：pip3 install pyyaml", file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
TOPICS_FILE = Path(__file__).resolve().parent / "topics.yaml"
LEVELS_DIR = ROOT / "levels"


def load_topics() -> list:
    if not TOPICS_FILE.exists():
        return []
    data = yaml.safe_load(TOPICS_FILE.read_text(encoding="utf-8")) or {}
    topics = data.get("topics")
    if not isinstance(topics, list):
        return []
    return topics


def load_group_order() -> list:
    """分类展示顺序：与网页版共用 topics.yaml meta.group_order 这一份数据。"""
    if not TOPICS_FILE.exists():
        return []
    data = yaml.safe_load(TOPICS_FILE.read_text(encoding="utf-8")) or {}
    meta = data.get("meta") or {}
    return [str(g) for g in (meta.get("group_order") or [])]


def load_level_ids() -> list:
    ids = []
    if not LEVELS_DIR.exists():
        return ids
    for path in sorted(LEVELS_DIR.glob("*.yaml")):
        if path.name.startswith("_"):
            continue
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and data.get("id"):
            ids.append(str(data["id"]))
    return ids


def cmd_list(_args) -> int:
    topics = load_topics()
    if not topics:
        print("尚未建立知识点索引（knowledge/topics.yaml 为空或不存在）")
        return 1
    by_group: dict = {}
    for topic in topics:
        by_group.setdefault(topic.get("group", "未分组"), []).append(topic)
    order = load_group_order()
    rank = {g: i for i, g in enumerate(order)}
    for group in sorted(by_group, key=lambda g: (rank.get(g, len(order)), g)):
        items = by_group[group]
        print()
        print(f"【{group}】")
        for topic in items:
            levels = ",".join(topic.get("levels", [])) or "-"
            print(
                f"  {topic.get('id', '?'):28s} {topic.get('title', '?')} "
                f"[关卡: {levels}]"
            )
    print()
    print(f"共 {len(topics)} 个知识点")
    return 0


def cmd_topic(args) -> int:
    topics = load_topics()
    for topic in topics:
        if topic.get("id") == args.topic_id:
            print("=" * 68)
            print(f"{topic.get('id')}  {topic.get('title')}")
            print(f"主题分组: {topic.get('group', '未分组')}")
            print(f"覆盖关卡: {', '.join(topic.get('levels', [])) or '无'}")
            print("=" * 68)
            print()
            print("【是什么】")
            print(topic.get("what", ""))
            print()
            print("【为什么这样设计】")
            print(topic.get("why", ""))
            print()
            print("【常见故障表现】")
            for item in topic.get("failure_signs", []):
                print(f"  - {item}")
            print()
            print("【排查路径与判据】")
            for item in topic.get("diagnostics", []):
                print(f"  - {item}")
            print()
            print("【面试怎么问】")
            for item in topic.get("interview", []):
                print(f"  Q: {item.get('question', '')}")
                print(f"  A: {item.get('answer', '')}")
                print()
            return 0
    print(f"未找到知识点：{args.topic_id}")
    return 1


def cmd_by_level(args) -> int:
    topics = load_topics()
    matched = [t for t in topics if args.level_id in (t.get("levels") or [])]
    if not matched:
        print(f"关卡 {args.level_id} 没有关联的知识点")
        return 1
    print(f"关卡 {args.level_id} 覆盖以下知识点：")
    for topic in matched:
        print(f"  - {topic.get('id')} {topic.get('title')}")
    return 0


def cmd_gaps(_args) -> int:
    topics = load_topics()
    level_ids = load_level_ids()
    print("知识点覆盖缺口检查")
    print("=" * 68)

    referenced = set()
    for topic in topics:
        for lv in topic.get("levels", []):
            referenced.add(lv)

    unknown = sorted(referenced - set(level_ids))
    if unknown:
        print("以下知识点引用了尚不存在的关卡：")
        for lv in unknown:
            print(f"  - {lv}")
        print()

    uncovered = sorted(set(level_ids) - referenced)
    if uncovered:
        print("以下关卡还没有关联任何知识点：")
        for lv in uncovered:
            print(f"  - {lv}")
        print()

    no_levels = [t.get("id") for t in topics if not t.get("levels")]
    if no_levels:
        print("以下知识点没有关联关卡（纯理论知识点，需配练习或面试题覆盖）：")
        for tid in no_levels:
            print(f"  - {tid}")
        print()

    if not unknown and not uncovered and not no_levels:
        print("覆盖完整，无缺口。")
        print(f"关卡 {len(level_ids)} 个，知识点 {len(topics)} 个。")
    return 0


def main(argv: list) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="k8s-quest 知识体系索引")
    sub = parser.add_subparsers(dest="action")

    p_list = sub.add_parser("list", help="列出全部知识点")
    p_list.set_defaults(func=cmd_list)

    p_topic = sub.add_parser("topic", help="查看单个知识点详情")
    p_topic.add_argument("topic_id")
    p_topic.set_defaults(func=cmd_topic)

    p_level = sub.add_parser("by-level", help="反查关卡覆盖的知识点")
    p_level.add_argument("level_id")
    p_level.set_defaults(func=cmd_by_level)

    p_gaps = sub.add_parser("gaps", help="检查覆盖缺口")
    p_gaps.set_defaults(func=cmd_gaps)

    args = parser.parse_args(argv[1:])
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
