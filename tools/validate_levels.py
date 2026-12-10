"""Level schema validator for k8s-quest.

Validates level YAML files against the documented schema so that authoring
mistakes surface immediately instead of failing halfway through a play session.

Usage:
    python3 tools/validate_levels.py            # validate every level
    python3 tools/validate_levels.py levels/L01-example.yaml
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - dependency guard
    print("需要 pyyaml：pip3 install pyyaml", file=sys.stderr)
    sys.exit(2)


ROOT = Path(__file__).resolve().parent.parent
LEVELS_DIR = ROOT / "levels"

REQUIRED_TOP = [
    "id",
    "title",
    "act",
    "difficulty",
    "concept",
    "incident",
    "briefing",
    "lab",
    "checks",
    "solution",
]

REQUIRED_INCIDENT = ["title", "timeline", "impact", "symptoms", "red_herrings"]
REQUIRED_BRIEFING = ["theory", "mental_model", "tools_intro", "success_criteria"]
REQUIRED_LAB = ["namespace", "manifests", "injected_faults", "initial_state"]
REQUIRED_SOLUTION = ["fix_command", "explanation"]

VALID_EXPECT_PREFIXES = (
    "contains:",
    "not_contains:",
    "equals:",
    "not_equals:",
    "regex:",
    "count_gte:",
    "count_lte:",
    "count_equals:",
)
VALID_EXPECT_BARE = ("exists", "not_exists")


class Issue:
    """One validation problem found in a level file."""

    def __init__(self, level_id: str, path: str, message: str, severity: str = "error"):
        self.level_id = level_id
        self.path = path
        self.message = message
        self.severity = severity

    def __str__(self) -> str:
        return f"[{self.severity}] {self.level_id} :: {self.path} :: {self.message}"


def _get(container, key, default=None):
    if isinstance(container, dict):
        return container.get(key, default)
    return default


def _require(level_id: str, data: dict, key: str, path: str, issues: list) -> object:
    value = data.get(key)
    if value is None:
        issues.append(Issue(level_id, path, f"缺少必填字段 '{key}'"))
        return None
    return value


def _require_list(level_id: str, data: dict, key: str, path: str, issues: list) -> list:
    value = data.get(key)
    if value is None:
        issues.append(Issue(level_id, path, f"缺少必填字段 '{key}'"))
        return []
    if not isinstance(value, list):
        issues.append(Issue(level_id, path, f"字段 '{key}' 必须是列表，实际是 {type(value).__name__}"))
        return []
    return value


def validate_level(data: dict, issues: list) -> None:
    """Validate one parsed level document, appending every issue found."""
    level_id = str(_get(data, "id", "<no-id>"))

    for key in REQUIRED_TOP:
        if key not in data:
            issues.append(Issue(level_id, key, f"缺少必填字段 '{key}'"))

    # act / difficulty ranges
    act = data.get("act")
    if act is not None and not (isinstance(act, int) and 1 <= act <= 4):
        issues.append(Issue(level_id, "act", f"act 必须是 1-4 的整数，实际是 {act!r}"))

    difficulty = data.get("difficulty")
    if difficulty is not None and not (
        isinstance(difficulty, int) and 1 <= difficulty <= 5
    ):
        issues.append(
            Issue(level_id, "difficulty", f"difficulty 必须是 1-5 的整数，实际是 {difficulty!r}")
        )

    # incident block
    incident = _require(level_id, data, "incident", "incident", issues)
    if isinstance(incident, dict):
        for key in REQUIRED_INCIDENT:
            if key not in incident:
                issues.append(Issue(level_id, f"incident.{key}", f"缺少必填字段 '{key}'"))
        red_herrings = incident.get("red_herrings")
        if isinstance(red_herrings, list):
            for idx, rh in enumerate(red_herrings):
                if not isinstance(rh, dict):
                    issues.append(
                        Issue(level_id, f"incident.red_herrings[{idx}]", "必须是字典")
                    )
                    continue
                for key in ("what", "why_wrong"):
                    if key not in rh:
                        issues.append(
                            Issue(
                                level_id,
                                f"incident.red_herrings[{idx}].{key}",
                                f"缺少必填字段 '{key}'",
                            )
                        )

    # briefing block
    briefing = _require(level_id, data, "briefing", "briefing", issues)
    if isinstance(briefing, dict):
        for key in REQUIRED_BRIEFING:
            if key not in briefing:
                issues.append(Issue(level_id, f"briefing.{key}", f"缺少必填字段 '{key}'"))
        theory = briefing.get("theory")
        if isinstance(theory, str) and len(theory.strip()) < 80:
            issues.append(
                Issue(
                    level_id,
                    "briefing.theory",
                    "理论讲解过短（少于 80 字符），学习类关卡必须讲清因果机制",
                    severity="warn",
                )
            )

    # lab block
    lab = _require(level_id, data, "lab", "lab", issues)
    if isinstance(lab, dict):
        for key in REQUIRED_LAB:
            if key not in lab:
                issues.append(Issue(level_id, f"lab.{key}", f"缺少必填字段 '{key}'"))
        manifests = lab.get("manifests")
        if isinstance(manifests, list):
            for idx, mf in enumerate(manifests):
                if not isinstance(mf, dict) or "path" not in mf:
                    issues.append(
                        Issue(level_id, f"lab.manifests[{idx}]", "必须包含 'path' 字段")
                    )
                    continue
                path = mf["path"]
                if not (ROOT / path).exists():
                    issues.append(
                        Issue(
                            level_id,
                            f"lab.manifests[{idx}].path",
                            f"清单文件不存在：{path}",
                            severity="warn",
                        )
                    )
        faults = lab.get("injected_faults")
        if isinstance(faults, list):
            for idx, fault in enumerate(faults):
                if not isinstance(fault, dict):
                    issues.append(Issue(level_id, f"lab.injected_faults[{idx}]", "必须是字典"))
                    continue
                for key in ("id", "description", "expected_symptom"):
                    if key not in fault:
                        issues.append(
                            Issue(
                                level_id,
                                f"lab.injected_faults[{idx}].{key}",
                                f"缺少必填字段 '{key}'",
                            )
                        )

    # checks
    checks = _require_list(level_id, data, "checks", "checks", issues)
    if not checks:
        issues.append(Issue(level_id, "checks", "至少要有一个检查项，否则关卡无法判定通关"))
    for idx, check in enumerate(checks):
        if not isinstance(check, dict):
            issues.append(Issue(level_id, f"checks[{idx}]", "必须是字典"))
            continue
        for key in ("id", "description", "command", "expect"):
            if key not in check:
                issues.append(
                    Issue(level_id, f"checks[{idx}].{key}", f"缺少必填字段 '{key}'")
                )
        expect = check.get("expect")
        if isinstance(expect, str) and expect not in VALID_EXPECT_BARE:
            if not expect.startswith(VALID_EXPECT_PREFIXES):
                issues.append(
                    Issue(
                        level_id,
                        f"checks[{idx}].expect",
                        f"无法识别的断言格式 '{expect}'；"
                        f"允许：{', '.join(VALID_EXPECT_BARE + VALID_EXPECT_PREFIXES)}",
                    )
                )

    # solution
    solution = _require(level_id, data, "solution", "solution", issues)
    if isinstance(solution, dict):
        for key in REQUIRED_SOLUTION:
            if key not in solution:
                issues.append(Issue(level_id, f"solution.{key}", f"缺少必填字段 '{key}'"))

    # hints
    hints = data.get("hints")
    if hints is not None:
        if not isinstance(hints, list):
            issues.append(Issue(level_id, "hints", "必须是列表"))
        else:
            for idx, hint in enumerate(hints):
                if not isinstance(hint, dict):
                    issues.append(Issue(level_id, f"hints[{idx}]", "必须是字典"))
                    continue
                for key in ("tier", "text"):
                    if key not in hint:
                        issues.append(
                            Issue(level_id, f"hints[{idx}].{key}", f"缺少必填字段 '{key}'")
                        )

    # score
    score = data.get("score")
    if isinstance(score, dict):
        breakdown = score.get("breakdown")
        if not isinstance(breakdown, list) or not breakdown:
            issues.append(Issue(level_id, "score.breakdown", "必须是非空列表"))
        else:
            total = 0
            for item in breakdown:
                if isinstance(item, str) and ":" in item:
                    try:
                        total += int(item.split(":")[-1].strip())
                    except ValueError:
                        issues.append(
                            Issue(
                                level_id,
                                "score.breakdown",
                                f"分值项 '{item}' 的冒号后必须是整数",
                            )
                        )
            max_points = score.get("max_points")
            if isinstance(max_points, int) and total != max_points:
                issues.append(
                    Issue(
                        level_id,
                        "score.breakdown",
                        f"分值合计 {total} 与 max_points {max_points} 不一致",
                    )
                )


def load_and_validate(path: Path, issues: list) -> dict:
    """Parse and validate one level file, collecting issues instead of raising."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        issues.append(Issue(path.name, "<file>", f"无法读取文件：{exc}"))
        return {}

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        issues.append(Issue(path.name, "<yaml>", f"YAML 语法错误：{exc}"))
        return {}

    if not isinstance(data, dict):
        issues.append(Issue(path.name, "<root>", "关卡文件的顶层必须是字典"))
        return {}

    validate_level(data, issues)
    return data


def main(argv: list) -> int:
    if len(argv) > 1:
        paths = [Path(p).resolve() for p in argv[1:]]
    else:
        paths = sorted(
            p for p in LEVELS_DIR.glob("*.yaml") if p.name != "L01-example.yaml"
        )
        example = LEVELS_DIR / "L01-example.yaml"
        if example.exists():
            paths = [example] + paths

    if not paths:
        print("levels/ 目录下没有找到任何关卡 YAML 文件")
        return 0

    issues: list = []
    loaded = []
    for path in paths:
        data = load_and_validate(path, issues)
        if data:
            loaded.append((path, data))

    errors = [i for i in issues if i.severity == "error"]
    warns = [i for i in issues if i.severity == "warn"]

    for issue in issues:
        print(issue)

    print()
    print(f"检查了 {len(paths)} 个关卡文件，错误 {len(errors)} 个，警告 {len(warns)} 个")

    if loaded:
        print("关卡列表：")
        for path, data in loaded:
            print(
                f"  {data.get('id', '?'):8s} act{data.get('act', '?')} "
                f"难度{data.get('difficulty', '?')}  {data.get('title', '?')}"
            )

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
