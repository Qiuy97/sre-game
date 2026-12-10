#!/usr/bin/env bash
# k8s-quest Web 版启动器
#
# 用法:
#   ./web.sh              启动服务器（默认 http://127.0.0.1:8770）
#   ./web.sh --port 9000  换端口
#   ./web.sh --host 0.0.0.0  监听所有网卡（局域网访问用）
#   ./web.sh --check      只跑 Web 层回归，不启动服务
#   ./web.sh --browser    启动服务并跑 headless 浏览器验证
#
# 依赖: Python 3.8+ / pyyaml / 标准库。不需要 Docker、kubectl 或任何真实集群。

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PYTHON:-python3}"
HOST="127.0.0.1"
PORT="8770"
MODE="serve"
LOG="/tmp/k8s-quest-web.log"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --check) MODE="check"; shift ;;
    --browser) MODE="browser"; shift ;;
    -h|--help)
      cat <<EOF
k8s-quest Web 版

  ./web.sh                启动服务器
  ./web.sh --port 9000    指定端口
  ./web.sh --host 0.0.0.0 监听所有网卡
  ./web.sh --check        跑 Web 层回归（每个关卡走一遍 HTTP 接口）
  ./web.sh --browser      跑 headless 浏览器端到端验证

线上地址: 由部署者自持，不入库；本地默认 http://127.0.0.1:8770
EOF
      exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 1 ;;
  esac
done

check_deps() {
  if ! "$PY" -c "import yaml" >/dev/null 2>&1; then
    echo "缺少 pyyaml，请执行: pip3 install pyyaml" >&2
    exit 1
  fi
  # 只用标准库，没有其它第三方依赖——这是刻意的：
  # 网页版要能在一台裸的机器上跑起来，不能因为缺包就起不来。
}

start_server() {
  # 先停掉可能占着端口的旧进程
  pkill -f "web/server.py" 2>/dev/null || true
  sleep 1
  K8S_QUEST_HOST="$HOST" K8S_QUEST_PORT="$PORT" \
    "$PY" "$ROOT/web/server.py" > "$LOG" 2>&1 &
  local pid=$!
  for _ in $(seq 1 30); do
    if curl -sf "http://$HOST:$PORT/api/levels" >/dev/null 2>&1; then
      echo "服务器已就绪: http://$HOST:$PORT  (pid=$pid, 日志 $LOG)"
      return 0
    fi
    sleep 1
  done
  echo "服务器启动失败，日志如下:" >&2
  tail -20 "$LOG" >&2
  return 1
}

stop_server() {
  pkill -f "web/server.py" 2>/dev/null || true
}

case "$MODE" in
  check)
    check_deps
    echo "=== Web 层回归 ==="
    start_server || exit 1
    K8S_QUEST_URL="http://$HOST:$PORT" "$PY" "$ROOT/web/regress_web.py"
    rc=$?
    stop_server
    exit $rc
    ;;
  browser)
    check_deps
    start_server || exit 1
    K8S_QUEST_URL="http://$HOST:$PORT" "$PY" "$ROOT/web/check_ui.py"
    rc=$?
    stop_server
    exit $rc
    ;;
  serve)
    check_deps
    start_server || exit 1
    cat <<EOF

  打开浏览器访问：
    http://$HOST:$PORT

  首页是关卡地图，按幕分组。点任意一关进入：
    1) 原理页——先看事故简报与机制讲解，建立认知；
    2) 排查页——每一步从候选动作里挑一条去查，右边是集群现场的实时输出；
    3) 复盘页——分数明细、可迁移经验、以及如果走错了方向会怎样。

  线上地址: 由部署者自持，不入库；本地默认 http://127.0.0.1:8770

  停止服务：Ctrl-C
EOF
    wait
    ;;
esac
