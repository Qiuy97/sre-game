#!/usr/bin/env bash
# 全关卡回归：每关跑一遍"观察 -> 修复 -> 判定"，确认能拿到满分。
#
# 这是发布前的守门脚本：关卡内容改动后跑一次，
# 确认没有哪一关因为断言方向写反、命令形态不匹配或故障判据失效而卡住。

set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

pass=0
fail=0

run_level() {
  local id="$1"; shift
  rm -rf "lab/state/$id" progress/progress.json 2>/dev/null
  local out
  out="$(printf '%s\n' "$@" "solve" "exit" | python3 tools/game.py play "$id" 2>&1)"
  local score
  score="$(echo "$out" | grep -oE '总分: [0-9]+ / [0-9]+' | tail -1)"
  if echo "$out" | grep -q "恭喜，本关全部达成"; then
    printf '  %-5s PASS  %s\n' "$id" "$score"
    pass=$((pass+1))
  else
    printf '  %-5s FAIL  %s\n' "$id" "${score:-无分数}"
    echo "$out" | grep -E "未通过" -A 2 | head -12 | sed 's/^/        /'
    fail=$((fail+1))
  fi
}

echo "================================================================"
echo "  k8s-quest 全关卡回归"
echo "================================================================"

run_level L01 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl set env deployment/checkout-service -n ecommerce-prod DATABASE_URL=mysql://orderdb:3306/orders'

run_level L02 \
  'kubectl get pods -n ecommerce-prod -l app=inventory-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get resourcequota -n ecommerce-prod' \
  "kubectl patch deployment/inventory-service -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"inventory-service\",\"resources\":{\"requests\":{\"cpu\":\"250m\",\"memory\":\"512Mi\"},\"limits\":{\"cpu\":\"1\",\"memory\":\"1Gi\"}}}]}}}}'"

run_level L03 \
  'kubectl get endpoints product-page-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service' \
  'kubectl describe svc product-page-service -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service --show-labels' \
  'kubectl apply -f lab/manifests/L03/service-fixed.yaml -n ecommerce-prod'

run_level L04 \
  'kubectl get pods -n ecommerce-prod -l app=payment-service' \
  'kubectl describe pod payment-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl logs payment-service-7c9d4f6b8-m9z7q -n ecommerce-prod --tail=30' \
  'kubectl exec payment-service-7c9d4f6b8-m9z7q -n ecommerce-prod -- cat /etc/resolv.conf' \
  'kubectl set env deployment/payment-service -n ecommerce-prod DNS_RESOLVER_CONF=10.96.0.10'

run_level L05 \
  'kubectl get pods -n ecommerce-prod -l app=order-service' \
  'kubectl describe pod order-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get configmaps -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L05/configmap.yaml -n ecommerce-prod'

run_level L06 \
  'kubectl get pods -n ecommerce-prod -l app=payment-service' \
  'kubectl describe pod payment-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment payment-service -n ecommerce-prod' \
  "kubectl patch deployment/payment-service -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"payment-service\",\"livenessProbe\":{\"httpGet\":{\"path\":\"/actuator/health/liveness\",\"port\":8080},\"initialDelaySeconds\":30,\"periodSeconds\":10,\"timeoutSeconds\":3,\"failureThreshold\":3}}]}}}}'"

run_level L07 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  "kubectl patch deployment/checkout-service -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"checkout-service\",\"resources\":{\"requests\":{\"cpu\":\"500m\",\"memory\":\"1Gi\"},\"limits\":{\"cpu\":\"2\",\"memory\":\"2Gi\"}}}]}}}}'"

run_level L08 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  "kubectl patch deployment/checkout-service -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"tolerations\":[{\"key\":\"special\",\"operator\":\"Equal\",\"value\":\"true\",\"effect\":\"NoSchedule\"}]}}}}'"

run_level L09 \
  'kubectl get pods -n ecommerce-prod -l app=order-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pvc -n ecommerce-prod' \
  'kubectl describe deployment order-service -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L09/pvc.yaml -n ecommerce-prod'

run_level L10 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl set image deployment/checkout-service checkout-service=registry.internal.ecommerce-prod/checkout-service:v1.3.0-rc1 -n ecommerce-prod'

run_level L11 \
  'kubectl get pods -n ecommerce-prod -l app=order-service' \
  'kubectl describe deployment order-service -n ecommerce-prod' \
  'kubectl describe pod order-service-7c9d4f6b8-x2k4p -n ecommerce-prod' \
  'kubectl logs order-service-7c9d4f6b8-x2k4p -n ecommerce-prod --tail=20' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get deployment order-service -n ecommerce-prod -o jsonpath={.spec.template.spec.containers[0].env[*].name}' \
  'kubectl set env deployment/order-service -n ecommerce-prod ORDER_V2_FEATURE_FLAG=true ORDER_V2_ENDPOINT=https://order-v2-gateway.internal'

run_level L12 \
  'kubectl get pods -n ecommerce-prod -l app=order-processor' \
  'kubectl get endpoints order-processor -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get svc order-processor -n ecommerce-prod -o yaml' \
  'kubectl describe svc order-processor -n ecommerce-prod' \
  "kubectl patch service order-processor -n ecommerce-prod -p '{\"spec\":{\"ports\":[{\"name\":\"http\",\"port\":80,\"targetPort\":9090,\"protocol\":\"TCP\"}]}}'"

run_level L13 \
  'kubectl get pods -n ecommerce-prod -l app=order-processor' \
  "kubectl get pod -n ecommerce-prod -l app=order-processor -o jsonpath='{.items[*].status.containerStatuses[*].restartCount}'" \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get endpoints order-processor -n ecommerce-prod' \
  'kubectl logs -n ecommerce-prod -l app=order-processor --tail=20' \
  'kubectl describe lease order-processor-leader -n ecommerce-prod' \
  'kubectl scale deployment/order-processor --replicas=1 -n ecommerce-prod'

run_level L14 \
  'kubectl get pods -n ecommerce-prod -l app=pricing-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get endpoints pricing-service -n ecommerce-prod' \
  'kubectl get netpol -n ecommerce-prod' \
  'kubectl describe netpol default-deny -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L14/networkpolicy-fixed.yaml -n ecommerce-prod'

run_level L15 \
  'kubectl get pods -n ecommerce-prod -l app=promotion-service' \
  'kubectl get endpoints promotion-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get ing -n ecommerce-prod' \
  'kubectl describe ing shop-frontend -n ecommerce-prod' \
  'kubectl get svc -n ecommerce-prod' \
  'kubectl get configmap shop-frontend-config -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L15/ingress-fixed.yaml -n ecommerce-prod'

run_level L16 \
  'kubectl get pods -n ecommerce-prod -l app=order-api' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pdb -n ecommerce-prod' \
  'kubectl describe pdb order-api-pdb -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L16/pdb-fixed.yaml -n ecommerce-prod'

run_level L17 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=order-api' \
  'kubectl describe deployment order-api -n ecommerce-prod' \
  'kubectl get nodes' \
  "kubectl patch deployment/order-api -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"affinity\":{\"nodeAffinity\":{\"requiredDuringSchedulingIgnoredDuringExecution\":{\"nodeSelectorTerms\":[]}}}}}}}'"

run_level L18 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get hpa -n ecommerce-prod' \
  'kubectl describe hpa product-search-hpa -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=product-search' \
  'kubectl describe deployment product-search -n ecommerce-prod' \
  "kubectl patch hpa product-search-hpa -n ecommerce-prod -p '{\"spec\":{\"behavior\":{\"scaleDown\":{\"stabilizationWindowSeconds\":600}}}}'"

run_level L19 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe pod checkout-service-7c9d4f6b8-x2k4p -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl get deployment checkout-service -n ecommerce-prod -o yaml' \
  "kubectl patch deployment/checkout-service -n ecommerce-prod -p '{\"spec\":{\"template\":{\"spec\":{\"terminationGracePeriodSeconds\":90,\"containers\":[{\"name\":\"checkout-service\",\"lifecycle\":{\"preStop\":{\"exec\":{\"command\":[\"sh\",\"-c\",\"sleep\",\"15\"]}}}}]}}}}'"

run_level L20 \
  'cat /proc/sys/fs/file-nr' \
  'ls /proc/3871/fd | wc -l' \
  'free -m' \
  'df -h' \
  'top -bn1' \
  'cat /var/log/app/order-service.log' \
  'ulimit -n' \
  'curl -s http://127.0.0.1:8080/health' \
  'systemctl restart order-service'

run_level L34 \
  "mysql -e 'SHOW FULL PROCESSLIST'" \
  "mysql -e 'SHOW ENGINE INNODB STATUS'" \
  "mysql -e 'SHOW GLOBAL STATUS'" \
  "mysql -e 'SHOW VARIABLES'" \
  "mysql -e 'KILL 4188'"

echo "----------------------------------------------------------------"
printf '通过 %d 关，失败 %d 关\n' "$pass" "$fail"
[ "$fail" -eq 0 ] || exit 1
