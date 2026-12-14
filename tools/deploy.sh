#!/usr/bin/env bash
# 部署到线上服务器并做冒烟验证。
# 用法：bash tools/deploy.sh [--no-restart]
# 约定（与历轮部署一致）：
#   - 目标 root@124.222.12.30:/opt/k8s-quest（ssh alias taojin-server）
#   - 部署前整目录备份到 /opt/k8s-quest.bak.<时间戳>
#   - systemd 服务 k8s-quest.service 常驻，重启后 curl 冒烟
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${K8S_DEPLOY_HOST:-root@124.222.12.30}"
DEST="/opt/k8s-quest"
STAMP="$(date +%Y%m%d-%H%M)"

echo "== 备份线上目录 =="
ssh "$HOST" "cp -a $DEST $DEST.bak.$STAMP"

echo "== 同步代码（排除状态/进度/缓存/ git）=="
rsync -a --delete \
  --exclude '.git' --exclude 'lab/state' --exclude 'progress' \
  --exclude '__pycache__' --exclude 'server.log' --exclude '*.bak' \
  "$ROOT/" "$HOST:$DEST/"

if [[ "${1:-}" != "--no-restart" ]]; then
  echo "== 重启服务 =="
  ssh "$HOST" "systemctl restart k8s-quest.service"
  sleep 2
fi

echo "== 冒烟：关卡数与首页 =="
COUNT="$(curl -s --max-time 15 http://124.222.12.30:5001/api/levels | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["levels"]))')"
echo "api/levels: $COUNT 关"
[[ "$COUNT" == "130" ]] || { echo "关卡数异常"; exit 1; }
curl -s --max-time 15 -o /dev/null -w '首页 HTTP %{http_code}，%{time_total}s\n' http://124.222.12.30:5001/
echo "== 部署完成，备份在 $DEST.bak.$STAMP =="