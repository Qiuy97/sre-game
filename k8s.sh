#!/usr/bin/env bash
# k8s-quest 终端版统一入口
#
# 用法:
#   ./k8s.sh              主菜单
#   ./k8s.sh play L01     开始或继续某一关
#   ./k8s.sh list         列出全部关卡与进度
#   ./k8s.sh check L01    只跑评分检查
#   ./k8s.sh hint L01     看分级提示
#   ./k8s.sh reset L01    重置某一关的实验状态
#   ./k8s.sh status       显示总体进度
#   ./k8s.sh learn        知识体系学习（列出全部知识点）
#   ./k8s.sh topic <id>   看单个知识点详情
#   ./k8s.sh gaps         检查知识点与关卡之间的覆盖缺口
#   ./k8s.sh exam         面试自测（选择题与场景题）
#   ./k8s.sh doctor       环境自检
#   ./k8s.sh regress      全关卡回归（每关跑一遍观察->修复->判定）
#   ./k8s.sh selftest     引擎自测
#
# 依赖：Python 3.8+ / pyyaml。不需要 Docker、kubectl、kind 或网络。

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
cd "$ROOT"

usage() {
  sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
}

if [ $# -eq 0 ]; then
  cat <<'EOF'

  k8s-quest · 电商 SRE 排障闯关

    ./k8s.sh              主菜单
    ./k8s.sh play L01     开始或继续某一关
    ./k8s.sh learn        知识体系学习
    ./k8s.sh exam         面试自测
    ./k8s.sh doctor       环境自检
    ./k8s.sh regress      全关卡回归

  浏览器版（推荐）：./web.sh 本地起服务（默认 http://127.0.0.1:8770）

EOF
  "$PY" tools/game.py list
  exit 0
fi

cmd="$1"; shift
case "$cmd" in
  play)    exec "$PY" tools/game.py play "$@" ;;
  list)    exec "$PY" tools/game.py list "$@" ;;
  check)   exec "$PY" tools/game.py check "$@" ;;
  hint)    exec "$PY" tools/game.py hint "$@" ;;
  reset)   exec "$PY" tools/game.py reset "$@" ;;
  status)  exec "$PY" tools/game.py status "$@" ;;
  doctor)  exec "$PY" tools/game.py doctor "$@" ;;
  learn)   exec "$PY" knowledge/index.py list "$@" ;;
  topic)   exec "$PY" knowledge/index.py topic "$@" ;;
  by-level) exec "$PY" knowledge/index.py by-level "$@" ;;
  gaps)    exec "$PY" knowledge/index.py gaps "$@" ;;
  exam)    exec "$PY" knowledge/exam.py "$@" ;;
  regress) exec bash tools/regress.sh "$@" ;;
  selftest) exec "$PY" tools/selftest.py "$@" ;;
  web)     exec bash web.sh "$@" ;;
  -h|--help|help) usage ;;
  *) echo "未知命令: $cmd" >&2; usage >&2; exit 1 ;;
esac
