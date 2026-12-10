#!/usr/bin/env bash
# doctor.sh —— 环境自检报告。
#
# 用途：告诉玩家这台机器上什么能用、什么不需要。
#
# 本游戏完全离线运行，只依赖 Python 3.11 + pyyaml，不需要 Docker、kubectl、kind
# 或任何真实 Kubernetes 环境。下面报告里出现的 kubectl / docker / kind 只是如实
# 告知本机的外部环境状态，**它们的有无都不影响游戏运行**。
#
# 这是一个**报告**，不是门禁：无论检查结果如何，脚本都以退出码 0 结束。
#
# 用法：
#   bash tools/doctor.sh
#   sh tools/doctor.sh          # POSIX sh 兼容模式

set -u

# 定位项目根目录（tools/ 的上一级）
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

OK="可用"
MISSING="缺失"

section() {
    printf '\n'
    printf '[%s]\n' "$1"
    printf -- '----------------------------------------------------------------\n'
}

printf '================================================================\n'
printf 'Kubernetes 排障游戏 - 环境自检\n'
printf '================================================================\n'
printf '项目根目录: %s\n' "$ROOT_DIR"
printf '\n'
printf '本游戏完全离线运行：只依赖 Python 3.11 + pyyaml，\n'
printf '不需要 Docker、kubectl、kind 或任何真实 Kubernetes 环境。\n'

section "1. Python 运行时"
if command -v python3 >/dev/null 2>&1; then
    PY_VERSION=$(python3 --version 2>&1)
    PY_PATH=$(command -v python3)
    printf '    %-12s %-6s %s\n' "python3" "$OK" "$PY_VERSION"
    printf '    %-12s %-6s %s\n' "" "" "$PY_PATH"
else
    printf '    %-12s %-6s 未找到 python3，游戏无法运行\n' "python3" "$MISSING"
fi

section "2. YAML 解析后端"
if command -v python3 >/dev/null 2>&1; then
    PY_YAML=$(python3 - <<'PYEOF' 2>&1
try:
    import yaml
    print("可用 (pyyaml %s)" % yaml.__version__)
except Exception:
    print("使用内置最小解析器（未安装 pyyaml，仍可正常运行）")
PYEOF

)
    printf '    %s\n' "$PY_YAML"
    case "$PY_YAML" in
        *"内置最小解析器"*)
            printf '    内置解析器支持嵌套映射、列表、行内 [ ] 与 { }、引号、注释\n'
            printf '    建议: pip install pyyaml 以获得完整 YAML 支持\n'
            ;;
    esac
else
    printf '    无 python3，无法检测\n'
fi

section "3. 外部工具（本游戏不需要它们）"
for name in kubectl docker kind; do
    path=$(command -v "$name" 2>/dev/null || true)
    if [ -n "$path" ]; then
        printf '    %-12s %-6s 本机已安装: %s（游戏不会调用它）\n' "$name" "$OK" "$path"
    else
        printf '    %-12s %-6s 本机未安装（无影响，游戏用不到）\n' "$name" "$MISSING"
    fi
done

section "4. 模拟集群状态目录"
STATE_DIR="$ROOT_DIR/lab/state"
if mkdir -p "$STATE_DIR" 2>/dev/null; then
    COUNT=$(find "$STATE_DIR" -maxdepth 1 -name 'ns_*.json' 2>/dev/null | wc -l | tr -d ' ')
    printf '    %-12s %-6s %s\n' "state" "$OK" "$STATE_DIR"
    printf '    %-12s %-6s 现有关卡状态数: %s\n' "" "" "$COUNT"
else
    printf '    %-12s %-6s 无法创建 %s\n' "state" "异常" "$STATE_DIR"
fi

section "5. 进度文件"
PROGRESS="$ROOT_DIR/progress/progress.json"
if [ -f "$PROGRESS" ]; then
    SIZE=$(wc -c < "$PROGRESS" | tr -d ' ')
    printf '    %-12s %-6s %s (%s 字节)\n' "progress" "$OK" "$PROGRESS" "$SIZE"
else
    printf '    %-12s %-6s 尚未创建（首次通关后自动生成）\n' "progress" "暂无"
fi

section "6. 关卡文件"
LEVELS_DIR="$ROOT_DIR/levels"
TOTAL=$(find "$LEVELS_DIR" -maxdepth 1 \( -name '*.yaml' -o -name '*.yml' \) 2>/dev/null | wc -l | tr -d ' ')
printf '    关卡文件总数: %s\n' "$TOTAL"
if [ "$TOTAL" -gt 0 ] && command -v python3 >/dev/null 2>&1; then
    python3 "$SCRIPT_DIR/game.py" list 2>&1 | sed 's/^/    /'
fi

section "7. 确定性自检"
if command -v python3 >/dev/null 2>&1; then
    python3 - "$SCRIPT_DIR" <<'PYEOF' 2>&1 | sed 's/^/    /'
import sys, os
tools_dir = sys.argv[1]
sys.path.insert(0, tools_dir)
import engine, fakek8s, game

files = engine.list_level_files()
if not files:
    print("跳过: 没有关卡文件可供检查")
    raise SystemExit(0)

level = engine.parse_level(files[0])
state = engine.reset_state(level.id)
os.environ[fakek8s.STATE_DIR_ENV] = state
manifests = []
try:
    for path in game.resolve_manifest_paths(level):
        manifests.extend(fakek8s.load_manifests_from_paths([path]))
except engine.EngineError:
    manifests = []
cluster = fakek8s.build_cluster(manifests, level.fault)
fakek8s.write_cluster(cluster)

runner = game.ClusterRunner()
ns = level.fault.get("namespace", "default")
probe = "kubectl get pods -n %s" % ns
first = runner.run(probe).stdout
second = runner.run(probe).stdout
if first == second:
    print("同一状态重复执行输出完全一致")
else:
    print("警告: 重复执行的输出不一致（会影响可复现性）")
PYEOF
else
    printf '    无 python3，无法检测\n'
fi

section "结论"
printf '零外部依赖，可直接开始。\n'
printf '运行 python3 tools/game.py list 查看关卡，\n'
printf '运行 python3 tools/game.py play <关卡ID> 开始排障。\n'
printf '退出码固定为 0: 本脚本是报告，不是门禁。\n'
printf '================================================================\n'

exit 0
