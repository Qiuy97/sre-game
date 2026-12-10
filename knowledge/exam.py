"""面试与自测模式：把知识点变成可作答的题目。

两种模式：
  quiz   选择题，检验"是否知道判据"，快速反馈
  scenario 场景题，要求输出完整排查顺序，检验"是否会推理"

答案解析从 knowledge/topics.yaml 的 interview 字段复用，避免两处维护。

用法：
    python3 knowledge/exam.py list            # 列出所有题目
    python3 knowledge/exam.py quiz            # 交互式做选择题
    python3 knowledge/exam.py quiz --id X     # 只做某题
    python3 knowledge/exam.py scenario        # 交互式做场景题
    python3 knowledge/exam.py scenario --id X
    python3 knowledge/exam.py show <id>       # 查看题目与标准答案
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    print("需要 pyyaml：pip3 install pyyaml", file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
KNOWLEDGE_DIR = Path(__file__).resolve().parent
TOPICS_FILE = KNOWLEDGE_DIR / "topics.yaml"
PROGRESS_DIR = ROOT / "progress"
EXAM_PROGRESS = PROGRESS_DIR / "exam_progress.json"


def load_topics() -> list:
    if not TOPICS_FILE.exists():
        return []
    data = yaml.safe_load(TOPICS_FILE.read_text(encoding="utf-8")) or {}
    topics = data.get("topics")
    return topics if isinstance(topics, list) else []


def load_quiz_bank() -> list:
    """题目库独立存放，便于后续扩充而不动知识点正文。"""
    bank_file = KNOWLEDGE_DIR / "quiz_bank.yaml"
    if not bank_file.exists():
        return []
    data = yaml.safe_load(bank_file.read_text(encoding="utf-8")) or {}
    items = data.get("questions")
    return items if isinstance(items, list) else []


def load_scenario_bank() -> list:
    scenario_file = KNOWLEDGE_DIR / "scenarios.yaml"
    if not scenario_file.exists():
        return []
    data = yaml.safe_load(scenario_file.read_text(encoding="utf-8")) or {}
    items = data.get("scenarios")
    return items if isinstance(items, list) else []


def topic_index() -> dict:
    return {t.get("id"): t for t in load_topics() if isinstance(t, dict)}


def save_progress(data: dict) -> None:
    PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = EXAM_PROGRESS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(EXAM_PROGRESS)


def load_progress() -> dict:
    if not EXAM_PROGRESS.exists():
        return {"answered": {}, "scores": {}}
    try:
        data = json.loads(EXAM_PROGRESS.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"answered": {}, "scores": {}}
    if not isinstance(data, dict):
        return {"answered": {}, "scores": {}}
    data.setdefault("answered", {})
    data.setdefault("scores", {})
    return data


def cmd_list(_args) -> int:
    quiz = load_quiz_bank()
    scenarios = load_scenario_bank()
    topics = topic_index()
    print("=" * 68)
    print("面试与自测题库")
    print("=" * 68)
    print()
    print(f"选择题 {len(quiz)} 道，场景题 {len(scenarios)} 道")
    print()
    print("【选择题】")
    for item in quiz:
        tid = item.get("id", "?")
        linked = item.get("topic", "")
        title = topics.get(linked, {}).get("title", "")
        print(f"  {tid:10s} [{linked}] {title}")
        print(f"             {item.get('question', '')[:60]}")
    print()
    print("【场景题】")
    for item in scenarios:
        tid = item.get("id", "?")
        print(f"  {tid:12s} [{item.get('topic', '')}] {item.get('title', '')}")
    return 0


def cmd_show(args) -> int:
    quiz = {q.get("id"): q for q in load_quiz_bank()}
    scenarios = {s.get("id"): s for s in load_scenario_bank()}
    item = quiz.get(args.item_id) or scenarios.get(args.item_id)
    if not item:
        print(f"未找到题目：{args.item_id}")
        return 1
    print("=" * 68)
    print(f"{item.get('id')}  {item.get('title') or item.get('question', '')}")
    print("=" * 68)
    if "options" in item:
        for idx, opt in enumerate(item.get("options", [])):
            print(f"  {chr(ord('A') + idx)}. {opt}")
        print()
    print("【题目】")
    print(item.get("question") or item.get("scenario", ""))
    print()
    print("【参考答案】")
    print(item.get("answer", ""))
    if item.get("scoring_points"):
        print()
        print("【评分要点】")
        for point in item["scoring_points"]:
            print(f"  - {point}")
    return 0


def cmd_quiz(args) -> int:
    bank = load_quiz_bank()
    if args.item_id:
        bank = [q for q in bank if q.get("id") == args.item_id]
        if not bank:
            print(f"未找到题目：{args.item_id}")
            return 1
    if not bank:
        print("题库为空（knowledge/quiz_bank.yaml）")
        return 1

    progress = load_progress()
    topics = topic_index()
    correct = 0

    for item in bank:
        qid = item.get("id")
        options = item.get("options", [])
        print()
        print("-" * 68)
        linked = topics.get(item.get("topic", ""), {})
        if linked:
            print(f"知识点：{linked.get('title', item.get('topic'))}")
        print("-" * 68)
        print(item.get("question", ""))
        for idx, opt in enumerate(options):
            print(f"  {chr(ord('A') + idx)}. {opt}")
        print()

        choice = input("你的答案（字母）：").strip().upper()
        if not choice:
            print("已跳过")
            continue
        answer = str(item.get("answer", "")).strip().upper()
        is_right = choice == answer
        correct += 1 if is_right else 0
        progress["answered"][qid] = "right" if is_right else "wrong"
        save_progress(progress)

        if is_right:
            print("回答正确。")
        else:
            print(f"回答错误。正确答案：{answer}")
        print()
        print("解析：" + str(item.get("explanation", "")))
        if item.get("interview_note"):
            print()
            print("面试提示：" + str(item["interview_note"]))
        print()
        input("回车继续（Ctrl+C 退出）...")

    total = len(bank)
    print()
    print("=" * 68)
    print(f"本次作答 {total} 题，正确 {correct} 题，正确率 {correct * 100 // max(total, 1)}%")
    print("=" * 68)
    return 0


def cmd_scenario(args) -> int:
    bank = load_scenario_bank()
    if args.item_id:
        bank = [s for s in bank if s.get("id") == args.item_id]
        if not bank:
            print(f"未找到场景题：{args.item_id}")
            return 1
    if not bank:
        print("场景题库为空（knowledge/scenarios.yaml）")
        return 1

    progress = load_progress()
    topics = topic_index()

    for item in bank:
        sid = item.get("id")
        print()
        print("=" * 68)
        print(f"场景题 {sid}：{item.get('title', '')}")
        print("=" * 68)
        linked = topics.get(item.get("topic", ""), {})
        if linked:
            print(f"关联知识点：{linked.get('title', item.get('topic'))}")
        print()
        print(item.get("scenario", ""))
        print()
        print("请按顺序写出你的排查步骤（每行一步，写完输入空行结束）：")
        lines = []
        while True:
            try:
                line = input()
            except EOFError:
                break
            if not line.strip():
                break
            lines.append(line.strip())
        print()
        print("你的排查路径：")
        for idx, line in enumerate(lines, 1):
            print(f"  {idx}. {line}")
        print()
        print("-" * 68)
        print("【参考排查路径】")
        print(item.get("reference_path", ""))
        print()
        print("【评分要点】")
        for point in item.get("scoring_points", []):
            print(f"  - {point}")
        print()
        print("【可迁移的原则】")
        print(item.get("lesson", ""))
        progress["answered"][sid] = "done"
        save_progress(progress)
        input("回车继续（Ctrl+C 退出）...")

    return 0


def main(argv: list) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="k8s-quest 面试与自测模式")
    sub = parser.add_subparsers(dest="action")

    p_list = sub.add_parser("list", help="列出题目")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="查看题目与答案")
    p_show.add_argument("item_id")
    p_show.set_defaults(func=cmd_show)

    p_quiz = sub.add_parser("quiz", help="交互式做选择题")
    p_quiz.add_argument("--id", dest="item_id", default=None)
    p_quiz.set_defaults(func=cmd_quiz)

    p_scenario = sub.add_parser("scenario", help="交互式做场景题")
    p_scenario.add_argument("--id", dest="item_id", default=None)
    p_scenario.set_defaults(func=cmd_scenario)

    args = parser.parse_args(argv[1:])
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except (KeyboardInterrupt, EOFError):
        print()
        print("已退出。")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
