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
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl set env deployment/checkout-service -n ecommerce-prod DATABASE_URL='\''mysql://orderdb.ecommerce-prod.svc.cluster.local:3306/orders?pool_size=20'\'''
run_level L02 \
  'kubectl get pods -n ecommerce-prod -l app=inventory-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment inventory-service -n ecommerce-prod' \
  'kubectl get resourcequota -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl get rs -n ecommerce-prod -l app=inventory-service' \
  'kubectl patch deployment/inventory-service -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"containers":[{"name":"inventory-service","resources":{"requests":{"cpu":"250m","memory":"512Mi"},"limits":{"cpu":"1","memory":"1Gi"}}}]}}}}'\'''
run_level L03 \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service' \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service --show-labels' \
  'kubectl describe service product-page-service -n ecommerce-prod' \
  'kubectl get endpoints product-page-service -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L03/service-fixed.yaml'
run_level L04 \
  'kubectl get pods -n ecommerce-prod -l app=payment-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe pod payment-service-73968694d-m9z7q -n ecommerce-prod' \
  'kubectl logs payment-service-73968694d-m9z7q -n ecommerce-prod --tail=30' \
  'kubectl get svc order-db -n ecommerce-prod' \
  'kubectl exec payment-service-73968694d-m9z7q -n ecommerce-prod -- cat /etc/resolv.conf' \
  'kubectl set env deployment/payment-service -n ecommerce-prod DNS_RESOLVER_CONF=10.96.0.10'
run_level L05 \
  'kubectl get pods -n ecommerce-prod -l app=order-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get configmaps -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L05/configmap.yaml'
run_level L06 \
  'kubectl get pods -n ecommerce-prod -l app=payment-service' \
  'kubectl describe pod payment-service-73968694d-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment payment-service -n ecommerce-prod' \
  'kubectl patch deployment/payment-service -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"containers":[{"name":"payment-service","livenessProbe":{"httpGet":{"path":"/actuator/health/liveness","port":8080},"initialDelaySeconds":30,"periodSeconds":10,"timeoutSeconds":3,"failureThreshold":3}}]}}}}'\'''
run_level L07 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl patch deployment/checkout-service -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"containers":[{"name":"checkout-service","resources":{"requests":{"cpu":"500m","memory":"1Gi"},"limits":{"cpu":"2","memory":"2Gi"}}}]}}}}'\'''
run_level L08 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl patch deployment/checkout-service -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"tolerations":[{"key":"special","operator":"Equal","value":"true","effect":"NoSchedule"}]}}}}'\'''
run_level L09 \
  'kubectl get pods -n ecommerce-prod -l app=order-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pvc -n ecommerce-prod' \
  'kubectl describe deployment order-service -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L09/pvc.yaml'
run_level L10 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl set image deployment/checkout-service checkout-service=registry.internal.ecommerce-prod/checkout-service:v1.3.0-rc1 -n ecommerce-prod'
run_level L11 \
  'kubectl describe deployment order-service -n ecommerce-prod' \
  'kubectl logs order-service-e1b4b21ce-x2k4p -n ecommerce-prod --tail=20' \
  'kubectl get deployment order-service -n ecommerce-prod -o jsonpath='\''{.spec.template.spec.containers[0].env[*].name}'\''' \
  'kubectl get events -n ecommerce-prod -o jsonpath='\''{.items[*].reason}'\''' \
  'kubectl set env deployment/order-service -n ecommerce-prod ORDER_V2_FEATURE_FLAG=true ORDER_V2_ENDPOINT=https://order-v2-gateway.internal'
run_level L12 \
  'kubectl get pods -n ecommerce-prod -l app=order-processor' \
  'kubectl get endpoints order-processor -n ecommerce-prod' \
  'kubectl describe svc order-processor -n ecommerce-prod' \
  'kubectl describe deployment order-processor -n ecommerce-prod' \
  'kubectl get svc order-processor -n ecommerce-prod -o jsonpath='\''{.spec.ports[0].targetPort}'\''' \
  'kubectl patch service/order-processor -n ecommerce-prod -p '\''{"spec":{"ports":[{"name":"http","port":80,"targetPort":9090,"protocol":"TCP"}]}}'\'''
run_level L13 \
  'kubectl get pods -n ecommerce-prod -l app=order-processor' \
  'kubectl get pod -n ecommerce-prod -l app=order-processor -o jsonpath='\''{.items[*].status.containerStatuses[*].restartCount}'\''' \
  'kubectl get events -n ecommerce-prod -o jsonpath='\''{.items[*].reason}'\''' \
  'kubectl get endpoints order-processor -n ecommerce-prod -o jsonpath='\''{.subsets[*].addresses[*].ip}'\''' \
  'kubectl logs -n ecommerce-prod -l app=order-processor --tail=20' \
  'kubectl describe lease order-processor-leader -n ecommerce-prod' \
  'kubectl scale deployment/order-processor -n ecommerce-prod --replicas=1'
run_level L14 \
  'kubectl get pods -n ecommerce-prod' \
  'kubectl get endpoints pricing-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get netpol -n ecommerce-prod' \
  'kubectl describe netpol default-deny -n ecommerce-prod' \
  'kubectl describe netpol allow-ops -n ecommerce-prod' \
  'kubectl logs -n ecommerce-prod -l app=pricing-service --tail=20' \
  'kubectl describe deployment pricing-service -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L14/networkpolicy-fixed.yaml -n ecommerce-prod'
run_level L15 \
  'kubectl get pods -n ecommerce-prod' \
  'kubectl get endpoints promotion-service -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get ing -n ecommerce-prod' \
  'kubectl describe ing shop-frontend -n ecommerce-prod' \
  'kubectl get svc -n ecommerce-prod' \
  'kubectl describe ing shop-legacy -n ecommerce-prod' \
  'kubectl get configmap shop-frontend-config -n ecommerce-prod -o yaml' \
  'kubectl get svc shop-api -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L15/ingress-fixed.yaml -n ecommerce-prod'
run_level L16 \
  'kubectl get pods -n ecommerce-prod' \
  'kubectl describe deployment order-api -n ecommerce-prod' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pdb -n ecommerce-prod' \
  'kubectl describe pdb order-api-pdb -n ecommerce-prod' \
  'kubectl describe pdb coupon-service-pdb -n ecommerce-prod' \
  'kubectl get endpoints order-api -n ecommerce-prod' \
  'kubectl apply -f lab/manifests/L16/pdb-fixed.yaml -n ecommerce-prod'
run_level L17 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=order-api' \
  'kubectl describe deployment order-api -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl get deployment order-api -n ecommerce-prod -o yaml' \
  'kubectl patch deployment/order-api -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"affinity":{"nodeAffinity":{"requiredDuringSchedulingIgnoredDuringExecution":null}}}}}}'\'''
run_level L18 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl get hpa -n ecommerce-prod' \
  'kubectl describe hpa product-search-hpa -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=product-search' \
  'kubectl describe deployment product-search -n ecommerce-prod' \
  'kubectl patch hpa product-search-hpa -n ecommerce-prod -p '\''{"spec":{"behavior":{"scaleDown":{"stabilizationWindowSeconds":600}}}}'\'''
run_level L19 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe pod checkout-service-7c9d4f6b8-x2k4p -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get deployment checkout-service -n ecommerce-prod -o yaml' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl patch deployment/checkout-service -n ecommerce-prod -p '\''{"spec":{"template":{"spec":{"terminationGracePeriodSeconds":90,"containers":[{"name":"checkout-service","lifecycle":{"preStop":{"exec":{"command":["sleep","15"]}}}}]}}}}'\'''
run_level L20 \
  'cat /proc/sys/fs/file-nr' \
  'ls /proc/3871/fd | wc -l' \
  'free -m' \
  'top -bn1' \
  'df -h' \
  'cat /var/log/app/order-service.log' \
  'systemctl restart order-service'
run_level L34 \
  'mysql -e '\''SHOW FULL PROCESSLIST'\''' \
  'mysql -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -e '\''SHOW VARIABLES'\''' \
  'mysql -e '\''SHOW ENGINE INNODB STATUS'\''' \
  'mysql -e '\''KILL 4188'\'''
run_level L56 \
  'deployctl events' \
  'mvn dependency:tree -Dverbose' \
  'deployctl runtime' \
  'cat /opt/app/config/application.yml' \
  'deployctl schema' \
  'deployctl history' \
  'deployctl pin-dependency com.ecommerce:common-model:2.9.0'
run_level L57 \
  'deployctl canary' \
  'deployctl status' \
  'deployctl events' \
  'deployctl history' \
  'deployctl set-config order.event-format=v1'
run_level L58 \
  'deployctl events' \
  'deployctl history' \
  'deployctl status' \
  'deployctl runtime' \
  'cat /opt/app/config/application.yml' \
  'deployctl schema' \
  'deployctl rollback 13'
run_level L59 \
  'deployctl connections' \
  'cat /opt/app/config/application.yml' \
  'deployctl set-config datasource.pool-size=12'
run_level L27 \
  'curl -i https://shop.internal/order/api' \
  'cat /var/log/nginx/error.log' \
  'nc -zv 10.20.3.44 8080' \
  'curl -i https://shop.internal/inventory/api' \
  'nc -zv 10.20.3.55 8080' \
  'dig shop.internal' \
  'ssh app-node-03 systemctl start order-api'
run_level L28 \
  'dig shop.internal' \
  'dig shop.internal +short' \
  'dig @10.96.0.11 shop.internal' \
  'cat /var/log/shop-gateway/gateway.log' \
  'cat /etc/resolv.conf' \
  'curl -sS -o /dev/null -w '\''%{time_total}'\'' https://shop.internal/pay/api' \
  'sed -i '\''/10.96.0.10/d'\'' /etc/resolv.conf'
run_level L29 \
  'dig shop.internal' \
  'dig @10.96.0.53 shop.internal' \
  'dig @10.96.0.11 shop.internal' \
  'ssh dns-node-01 systemctl status coredns' \
  'ssh dns-node-01 cat /var/log/coredns/error.log' \
  'ssh dns-node-01 cat /var/lib/coredns/zones/internal.ecommerce-prod.zone' \
  'ssh dns-node-01 cp /var/backups/dns/internal.ecommerce-prod.zone /var/lib/coredns/zones/internal.ecommerce-prod.zone && ssh dns-node-01 systemctl start coredns'
run_level L30 \
  'curl -sS https://shop.internal/pay/api' \
  'openssl s_client -connect shop.internal:443 -servername shop.internal' \
  'openssl s_client -connect shop.internal:443 -servername shop.internal | openssl x509 -noout -dates' \
  'openssl x509 -in /etc/nginx/ssl/shop.internal.pem -noout -dates' \
  'nc -zv 10.20.3.11 443' \
  'date' \
  'cp /opt/pki/shop.internal/fullchain.pem /etc/nginx/ssl/shop.internal.pem && nginx -s reload'
run_level L31 \
  'curl -sS http://10.20.3.44:8080/pay/api' \
  'ssh app-node-03 curl -sS http://10.20.3.44:8080/pay/api' \
  'ssh app-node-03 ss -lntp' \
  'ssh app-node-03 systemctl status payment-service' \
  'ssh app-node-03 systemctl start payment-service'
run_level L32 \
  'curl -sS http://10.20.3.44:8080/health' \
  'curl -sS --max-time 30 http://10.20.3.44:8080/order/api' \
  'curl -sS http://10.20.3.45:8080/order/api' \
  'ss -tanp | grep -c 10.20.3.44:8080' \
  'ss -tanp | grep -c 10.20.3.45:8080' \
  'cat /var/log/nginx/access.log' \
  'ssh app-node-03 systemctl restart order-api-01'
run_level L33 \
  'ping -c 10 10.20.3.44' \
  'traceroute 10.20.3.44' \
  'nstat -az TcpRetransSegs TcpOutSegs' \
  'mtr 10.20.3.44' \
  'ip route' \
  'top -bn1' \
  'ip route replace 10.20.3.0/24 dev eth0 proto kernel scope link src 10.20.3.11'
run_level L21 \
  'uptime' \
  'mpstat' \
  'vmstat' \
  'iostat' \
  'iotop' \
  'df -h' \
  'cat /var/log/app/search-service.log' \
  'kill -9 4470'
run_level L22 \
  'df -h' \
  'df -i' \
  'dmesg' \
  'cat /var/log/app/order-service.log' \
  'du -sh /data/logs' \
  'du -sh /var/log' \
  'rm -rf /data/logs/order-service/order-service-2026-11-30.log'
run_level L23 \
  'free -m' \
  'vmstat' \
  'dmesg' \
  'top -bn1' \
  'cat /var/log/app/payment-service.log' \
  'systemctl restart payment-service'
run_level L24 \
  'cat /proc/sys/fs/file-nr' \
  'cat /proc/6601/limits' \
  'ls /proc/6601/fd | wc -l' \
  'cat /var/log/app/payment-gateway.log' \
  'cat /opt/payment-gateway/start.sh' \
  'sed -i '\''s/ulimit -n 4096/ulimit -n 65536/'\'' /opt/payment-gateway/start.sh && systemctl restart payment-gateway'
run_level L25 \
  'cat /sys/fs/cgroup/system.slice/pids.max' \
  'cat /sys/fs/cgroup/system.slice/pids.current' \
  'cat /proc/loadavg' \
  'cat /var/log/app/order-service.log' \
  'free -m' \
  'uptime' \
  'ulimit -n' \
  'kill -9 7702'
run_level L26 \
  'journalctl' \
  'cat /var/log/app/trade-service.log' \
  'chronyc tracking' \
  'systemctl status chronyd' \
  'systemctl restart chronyd'
run_level L42 \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --describe --group order-processor' \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --describe --group order-processor --members' \
  'cat /var/log/kafka/kafka-server.log' \
  'cat /var/log/kafka/consumer-order-processor.log' \
  'systemctl start order-processor-consumer@2 order-processor-consumer@3 order-processor-consumer@4 order-processor-consumer@5 order-processor-consumer@6'
run_level L43 \
  'cat /opt/app/order-consumer/application.yml' \
  'cat /var/log/kafka/kafka-server.log' \
  'cat /var/log/kafka/consumer-order-processor.log' \
  'sed -i '\''s/max-poll-interval-ms: 12000/max-poll-interval-ms: 300000/'\'' /opt/app/order-consumer/application.yml && systemctl restart order-processor-consumer@1 order-processor-consumer@2 order-processor-consumer@3'
run_level L44 \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --describe --group order-processor' \
  'kafka-run-class.sh kafka.tools.GetOffsetShell --broker-list kafka-1:9092 --topic order-events --time -1' \
  'cat /var/log/kafka/producer-order-producer.log' \
  'sed -i '\''s/message-key: CONSTANT/message-key: order_id/'\'' /opt/app/order-producer/application.yml && systemctl restart order-producer'
run_level L45 \
  'mysql -h mysql-order-01 -e '\''SELECT order_no, kafka_offset, COUNT(*) AS c FROM orders GROUP BY order_no, kafka_offset HAVING c > 1'\''' \
  'cat /var/log/kafka/consumer-order-processor.log' \
  'cat /var/log/kafka/kafka-server.log' \
  'dmesg | grep -i '\''killed process'\''' \
  'mysql -h mysql-order-01 -e "DELETE o1 FROM orders o1 INNER JOIN orders o2 ON o1.order_no = o2.order_no AND o1.kafka_offset = o2.kafka_offset AND o1.id > o2.id" && mysql -h mysql-order-01 -e "ALTER TABLE orders ADD UNIQUE KEY uk_order_no (order_no)" && sed -i '\''s/write-mode: insert/write-mode: upsert/'\'' /opt/app/order-consumer/application.yml && systemctl restart order-processor-consumer@1 order-processor-consumer@2 order-processor-consumer@3'
run_level L46 \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --describe --group order-processor' \
  'mysql -h mysql-order-01 -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -h mysql-order-01 -e '\''SHOW VARIABLES'\''' \
  'mysql -h mysql-order-01 -e '\''SHOW FULL PROCESSLIST'\''' \
  'cat /var/log/kafka/consumer-order-processor.log' \
  'sed -i '\''s/maximum-pool-size: 200/maximum-pool-size: 20/'\'' /opt/app/order-consumer/application.yml && systemctl restart order-processor-consumer@1 order-processor-consumer@2 order-processor-consumer@3'
run_level L47 \
  'kafka-topics.sh --bootstrap-server kafka-1:9092 --describe --topic order-events' \
  'kafka-configs.sh --bootstrap-server kafka-1:9092 --describe --entity-type topics --entity-name order-events' \
  'kafka-run-class.sh kafka.tools.GetOffsetShell --broker-list kafka-1:9092 --topic order-events --time -1' \
  'cat /var/log/kafka/producer-order-producer.log' \
  'cat /var/log/kafka/kafka-server.log' \
  'cat /opt/app/order-producer/application.yml' \
  'kafka-configs.sh --bootstrap-server kafka-1:9092 --entity-type topics --entity-name order-events --alter --add-config min.insync.replicas=2 && sed -i '\''s/acks: 1/acks: -1/'\'' /opt/app/order-producer/application.yml && systemctl restart order-producer'
run_level L48 \
  'jstat -gcutil 3871 1000 3' \
  'jstat -gc 3871' \
  'jmap -histo:live 3871' \
  'as.sh 3871 sysprop' \
  'cat /var/log/app/order-service.log' \
  'as.sh 3871 sysprop order.snapshot.cache.maxSize 20000'
run_level L49 \
  'jstat -gcutil 3871 1000 3' \
  'jcmd 3871 GC.heap_info' \
  'jcmd 3871 VM.native_memory summary' \
  'as.sh 3871 dashboard' \
  'top -bn1' \
  'dmesg' \
  'systemctl restart checkout-service'
run_level L50 \
  'jcmd 3871 PerfCounter.print' \
  'jstack 3871' \
  'as.sh 3871 dashboard' \
  'as.sh 3871 thread -b' \
  'as.sh 3871 sysprop' \
  'as.sh 3871 sysprop order.inventory.circuit-breaker.enabled true'
run_level L51 \
  'jstack 3871' \
  'as.sh 3871 thread -b' \
  'as.sh 3871 dashboard' \
  'systemctl restart order-service'
run_level L52 \
  'jstack 3871' \
  'as.sh 3871 dashboard' \
  'as.sh 3871 mbean com.zaxxer.hikari:type=Pool' \
  'as.sh 3871 sysprop' \
  'as.sh 3871 sysprop order.report.async-enabled false && systemctl restart order-service'
run_level L53 \
  'jstat -gcutil 3871 1000 3' \
  'jstack 3871' \
  'top -bn1' \
  'as.sh 3871 profiler stop --file /tmp/cpu-flame.html' \
  'as.sh 3871 sysprop' \
  'as.sh 3871 sysprop order.sku.rebuild.enabled false'
run_level L54 \
  'jstat -gcutil 3871 1000 3' \
  'as.sh 3871 trace com.ecommerce.order.OrderService.submit' \
  'as.sh 3871 dashboard' \
  'as.sh 3871 sysprop' \
  'as.sh 3871 sysprop order.cache.retry.enabled false'
run_level L35 \
  'mysql -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -e '\''SHOW FULL PROCESSLIST'\''' \
  'mysql -e "EXPLAIN SELECT id, order_no, seller_id, created_at FROM orders WHERE seller_id = 8823 AND created_at > '\''2026-11-01'\'' ORDER BY created_at DESC LIMIT 200"' \
  'mysql -e '\''SHOW INDEX FROM orders'\''' \
  'mysql -e '\''ALTER TABLE orders ADD INDEX idx_seller_created (seller_id, created_at)'\'''
run_level L36 \
  'mysql -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -e '\''SHOW VARIABLES'\''' \
  'mysql -e "SELECT ID, USER, HOST, COMMAND, TIME, STATE, INFO FROM information_schema.processlist WHERE COMMAND = '\''Sleep'\'' ORDER BY TIME DESC LIMIT 10"' \
  'mysql -N -e "SELECT CONCAT('\''KILL '\'', id, '\'';'\'') FROM information_schema.processlist WHERE command = '\''Sleep'\'' AND host LIKE '\''10.20.3.17%'\'' AND time > 600" | mysql'
run_level L37 \
  'mysql -h db-primary-01 -e '\''SHOW FULL PROCESSLIST'\''' \
  'mysql -h db-replica-02 -e '\''SHOW REPLICA STATUS'\''' \
  'mysql -h db-primary-01 -e '\''SHOW MASTER STATUS'\''' \
  'mysql -h db-primary-01 -e '\''KILL 4120'\'''
run_level L38 \
  'redis-cli INFO stats' \
  'redis-cli SLOWLOG GET' \
  'redis-cli --bigkeys' \
  'redis-cli MEMORY USAGE wechat:user:followers:8823' \
  'redis-cli TYPE wechat:user:followers:8823' \
  'redis-cli UNLINK wechat:user:followers:8823'
run_level L39 \
  'redis-cli INFO memory' \
  'redis-cli INFO stats' \
  'redis-cli --bigkeys' \
  'redis-cli CONFIG GET maxmemory maxmemory-policy' \
  'redis-cli TTL report:sku:daily:20261110' \
  'redis-cli UNLINK report:sku:daily:20261110'
run_level L40 \
  'redis-cli INFO clients' \
  'redis-cli INFO stats' \
  'redis-cli CONFIG GET maxclients' \
  'redis-cli CLIENT LIST' \
  'redis-cli CLIENT KILL USER app-cache'
run_level L41 \
  'redis-cli INFO stats' \
  'redis-cli EXISTS product:1001:detail' \
  'mysql -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -e '\''SHOW FULL PROCESSLIST'\''' \
  'mysql -e '\''SHOW VARIABLES'\''' \
  'redis-cli SET product:1001:detail '\''{"id":1001,"stock":42}'\'' EX 600'
run_level L55 \
  'deployctl status' \
  'diff /opt/app/config/application.yml /etc/app/config/application.yml' \
  'deployctl history' \
  'deployctl rollback 11'
run_level Z01 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl get endpoints checkout-service -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl exec checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod -- curl -s localhost:8080/actuator/health/readiness'
run_level Z02 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get events -n ecommerce-prod' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod'
run_level Z03 \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service' \
  'kubectl get pods -n ecommerce-prod -l app=product-page-service --show-labels' \
  'kubectl describe service product-page-service -n ecommerce-prod' \
  'kubectl get endpoints product-page-service -n ecommerce-prod' \
  'kubectl get service product-page-service -n ecommerce-prod'
run_level C01 \
  'aliyun vpc DescribeVSwitches' \
  'aliyun ecs DescribeInstances' \
  'aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web' \
  'aliyun rds DescribeDBInstances' \
  'aliyun rds DescribeDBInstanceAttribute --DBInstanceId rm-bp1order' \
  'aliyun vpc CreateVSwitch --VpcId vpc-bp1prod --ZoneId cn-hangzhou-b --CidrBlock 10.0.2.0/24 --VSwitchName app-b && aliyun ecs RunInstances --InstanceType ecs.c7.xlarge --ImageId m-bp1appv3 --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1b --InstanceChargeType PostPaid --SystemDisk.Category cloud_essd --SystemDisk.PerformanceLevel PL1 --Amount 1 && aliyun slb AddBackendServers --LoadBalancerId lb-bp1web --BackendServers '\''[{"ServerId":"i-bp1app02","Port":"80","Weight":"100"}]'\'''
run_level C02 \
  'aliyun ecs DescribePrice --InstanceType ecs.t6-c1m1.large --PriceUnit Month' \
  'aliyun ecs DescribePrice --InstanceType ecs.c7.xlarge --PriceUnit Month' \
  'aliyun ecs DescribePrice --InstanceType ecs.r7.xlarge --PriceUnit Month' \
  'aliyun ecs DescribeInstances' \
  'aliyun rds DescribeDBInstances' \
  'aliyun slb DescribeLoadBalancers' \
  'aliyun ecs RunInstances --InstanceType ecs.c7.xlarge --ImageId m-bp1appv3 --SecurityGroupId sg-bp1web --VSwitchId vsw-bp1a --InstanceChargeType PostPaid --SystemDisk.Category cloud_essd --SystemDisk.PerformanceLevel PL1 --SystemDisk.Size 500 --Amount 2 && aliyun ecs RunInstances --InstanceType ecs.r7.xlarge --ImageId m-bp1dbv3 --SecurityGroupId sg-bp1db --VSwitchId vsw-bp1a --InstanceChargeType PostPaid --SystemDisk.Category cloud_essd --SystemDisk.PerformanceLevel PL1 --SystemDisk.Size 500 --Amount 1 && aliyun rds CreateDBInstance --Engine MySQL --EngineVersion 8.0 --DBInstanceClass mysql.x4.large.2c --Category HighAvailability --ZoneId cn-hangzhou-a --ZoneIdSlave1 cn-hangzhou-b && aliyun slb CreateLoadBalancer --AddressType internet --LoadBalancerSpec slb.s2.small --InternetChargeType paybytraffic'
run_level C03 \
  'aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1web' \
  'aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web' \
  'aliyun rds DescribeDBInstanceAttribute --DBInstanceId rm-bp1order' \
  'aliyun cdn DescribeUserDomains' \
  'aliyun ecs DescribeInstances' \
  'aliyun ecs AuthorizeSecurityGroup --SecurityGroupId sg-bp1web --IpProtocol tcp --PortRange 80/80 --SourceCidrIp 10.0.0.0/16 && aliyun slb CreateVServerGroup --LoadBalancerId lb-bp1web --VServerGroupName app-port80 --BackendServers '\''[{"ServerId":"i-bp1app01","Port":"80","Weight":"100"},{"ServerId":"i-bp1app02","Port":"80","Weight":"100"}]'\'' && aliyun slb SetLoadBalancerTCPListenerAttribute --LoadBalancerId lb-bp1web --ListenerPort 80 --VServerGroupId rsp-sim01 && aliyun rds ModifySecurityIps --DBInstanceId rm-bp1order --SecurityIps 10.0.1.0/24,10.0.2.0/24 && aliyun cdn ModifyDomain --DomainName static.example.com --Sources '\''[{"content":"47.98.12.34","port":"80","type":"ipaddr"}]'\'''
run_level C04 \
  'aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1web' \
  'aliyun ecs DescribeInstances' \
  'aliyun slb DescribeLoadBalancers' \
  'aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web' \
  'aliyun ecs AuthorizeSecurityGroup --SecurityGroupId sg-bp1web --IpProtocol tcp --PortRange 80/80 --SourceCidrIp 10.0.0.0/16'
run_level C05 \
  'aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web' \
  'aliyun ecs DescribeInstances' \
  'aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1web' \
  'aliyun slb CreateVServerGroup --LoadBalancerId lb-bp1web --VServerGroupName app-port80 --BackendServers '\''[{"ServerId":"i-bp1app01","Port":"80","Weight":"100"},{"ServerId":"i-bp1app02","Port":"80","Weight":"100"}]'\'' && aliyun slb SetLoadBalancerTCPListenerAttribute --LoadBalancerId lb-bp1web --ListenerPort 80 --VServerGroupId rsp-sim01'
run_level C06 \
  'aliyun ecs DescribeInstances' \
  'aliyun rds DescribeDBInstanceAttribute --DBInstanceId rm-bp1order' \
  'aliyun rds DescribeDBInstances' \
  'aliyun vpc DescribeVSwitches' \
  'aliyun vpc DescribeRouteTables --VpcId vpc-bp1prod' \
  'aliyun rds ModifySecurityIps --DBInstanceId rm-bp1order --SecurityIps 10.0.1.0/24,10.0.2.0/24'
run_level C07 \
  'aliyun ecs DescribeInstances' \
  'aliyun ecs DescribeInstanceAttribute --InstanceId i-bp1app01' \
  'aliyun ecs DescribePrice --InstanceType ecs.t6-c1m1.large --PriceUnit Month' \
  'aliyun ecs DescribePrice --InstanceType ecs.c7.xlarge --PriceUnit Month' \
  'aliyun ecs ModifyInstanceSpec --InstanceId i-bp1app01 --InstanceType ecs.c7.xlarge'
run_level C08 \
  'aliyun vpc DescribeVSwitches' \
  'aliyun vpc DescribeRouteTables --VpcId vpc-bp1prod' \
  'aliyun vpc DescribeNatGateways' \
  'aliyun vpc DescribeSnatTableEntries --NatGatewayId ngw-bp1out' \
  'aliyun vpc CreateSnatEntry --NatGatewayId ngw-bp1out --SourceVSwitchId vsw-bp1a --SnatIp 47.98.56.78'
run_level C09 \
  'aliyun oss GetAcl oss://prod-assets' \
  'aliyun oss Stat oss://prod-assets' \
  'aliyun bssopenapi DescribeInstanceBill --BillingCycle 2026-12' \
  'aliyun oss SetAcl oss://prod-assets private'
run_level C10 \
  'aliyun cdn DescribeUserDomains' \
  'aliyun slb DescribeLoadBalancers' \
  'aliyun ecs DescribeInstances' \
  'aliyun cdn ModifyDomain --DomainName static.example.com --Sources '\''[{"content":"47.98.12.34","port":"80","type":"ipaddr"}]'\'''
run_level C11 \
  'aliyun cs DescribeClusters' \
  'aliyun ecs DescribePrice --InstanceType ecs.c7.large --PriceUnit Month' \
  'aliyun ecs DescribePrice --InstanceType ecs.c7.xlarge --PriceUnit Month' \
  'aliyun cs ModifyClusterNodePool --ClusterId c-bp1prod --NodepoolId np-bp1app --InstanceType ecs.c7.xlarge && aliyun cs ModifyClusterNodePool --ClusterId c-bp1prod --NodepoolId np-bp1app --DesiredSize 6 && aliyun cs RemoveNodePoolNodes --ClusterId c-bp1prod --NodepoolId np-bp1app --InstanceIds '\''["i-bp1node01","i-bp1node02","i-bp1node03"]'\'' --Drain true'
run_level C12 \
  'aliyun ess DescribeScalingConfigurations --ScalingGroupId asg-bp1web' \
  'aliyun ess DescribeScalingGroups' \
  'aliyun ecs DescribeInstances' \
  'aliyun ess ModifyScalingConfiguration --ScalingConfigurationId asc-bp1webcfg --ImageId m-bp1appv3'
run_level C13 \
  'aliyun ecs DescribeDisks' \
  'aliyun ecs DescribeInstanceAttribute --InstanceId i-bp1db01' \
  'aliyun ecs DescribeInstances' \
  'aliyun ecs ModifyDiskSpec --DiskId d-i-bp1db01 --PerformanceLevel PL1'
run_level C14 \
  'ss -lntp' \
  'aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1ops' \
  'aliyun ecs DescribeInstanceAttribute --InstanceId i-bp1ops01' \
  'aliyun vpc DescribeEipAddresses' \
  'aliyun ecs AuthorizeSecurityGroup --SecurityGroupId sg-bp1ops --IpProtocol tcp --PortRange 22/22 --SourceCidrIp 0.0.0.0/0 && aliyun vpc AssociateEipAddress --AllocationId eip-bp1ssh --InstanceId i-bp1ops01'
run_level S01 \
  'slo show' \
  'promql query '\''sum(rate(checkout_errors_total[5m])) / sum(rate(checkout_requests_total[5m]))'\''' \
  'amtool alert list' \
  'slo set --target 0.999 --policy freeze --windows 1h,6h'
run_level S02 \
  'slo show' \
  'slo burn --window 1h' \
  'promql query '\''sum(rate(checkout_errors_total[5m])) / sum(rate(checkout_requests_total[5m]))'\''' \
  'slo set --target 0.999 --policy page --windows 1h,6h'
run_level S03 \
  'amtool alert list' \
  'promql query '\''sum(rate(checkout_errors_total[5m])) / sum(rate(checkout_requests_total[5m]))'\''' \
  'promql query '\''node_cpu_usage_percent'\''' \
  'amtool route --alert CheckoutCPUHigh --severity ticket --receiver noc-tickets && amtool route --alert CheckoutPodRestarts --severity ticket --receiver noc-tickets && amtool route --alert OrderQueueDepthHigh --severity ticket --receiver noc-tickets'
run_level S04 \
  'cap show --service checkout-service' \
  'promql query '\''sum(rate(checkout_requests_total[1m]))'\''' \
  'cap plan --service checkout-service --replicas 20'
run_level S05 \
  'cap show --service checkout-service' \
  'promql query '\''checkout:loadtest_saturation_qps'\''' \
  'promql query '\''checkout:loadtest_overload_error_ratio'\''' \
  'cap plan --service checkout-service --replicas 32'
run_level I01 \
  'ic status' \
  'ic declare --sev P0 && ic escalate --to 技术总监 && ic comms --cadence 5 --channel war-room-双12'
run_level I02 \
  'ic status' \
  'ic assign --role commander --person 周正 && ic assign --role comms --person 李娜 && ic assign --role ops --person 王强'
run_level I03 \
  'ic status' \
  'ic decide --action rollback --reason 发布已全量，对坏版本扩容是无效止血，立即回滚切断错误源，根因排查回滚后并行'
run_level I04 \
  'ic status' \
  'ic comms --cadence 10 --channel war-room-双12'
run_level I05 \
  'ic status' \
  'ic decide --action degrade --reason 关闭推荐与评论等非核心功能，腾出资源保住下单主链路余量 && ic decide --action failover --reason 支付主通道超时率超过三成，切换备用支付通道恢复成交能力 && ic decide --action rollback --reason 下单错误率随 checkout 新版本上升，回滚消除错误源，根因工单跟进'
run_level R01 \
  'res show --service checkout' \
  'res show --service payment' \
  'res show --service gateway' \
  'res cascade --trace' \
  'res set --service payment --retry-max 1 --timeout-ms 900 && res set --service checkout --retry-max 1 --timeout-ms 2000 && res set --service gateway --retry-max 0 --timeout-ms 800'
run_level R02 \
  'res show --service payment' \
  'res show --service gateway' \
  'res show --service checkout' \
  'res set --service payment --circuit-breaker on --threshold 50 --fallback backup_channel'
run_level R03 \
  'res show --service checkout' \
  'res show --service recommend' \
  'res show --service payment' \
  'res set --service checkout --bulkhead on --rate-limit 1200 && res set --service recommend --circuit-breaker on --timeout-ms 500 --retry-max 0 --fallback cached_list'
run_level R04 \
  'dr show' \
  'dr backup --run'
run_level R05 \
  'dr show' \
  'dr drill --run'
run_level E01 \
  'deployctl canary --analysis' \
  'deployctl set-criteria --error-rate 0.005 --burn 5.0 --auto-rollback off && deployctl rollback --revision r42'
run_level E02 \
  'deployctl canary --analysis' \
  'deployctl set-criteria --error-rate 0.005 --burn 5.0 --auto-rollback on && deployctl rollback --revision r57'
run_level E03 \
  'flag list' \
  'deployctl canary --analysis' \
  'flag set --flag new-pricing-engine --enabled false --rollout 0'
run_level E04 \
  'runbook show --id rb-scale-order' \
  'runbook lint --id rb-scale-order' \
  'runbook show --id rb-rollback-payment' \
  'runbook execute --id rb-scale-order --dry-run'
run_level Z04 \
  'kubectl get pods -n ecommerce-prod' \
  'kubectl get pods -n ecommerce-prod -o wide' \
  'kubectl get deployments -n ecommerce-prod' \
  'kubectl get svc -n ecommerce-prod'
run_level Z05 \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe deployment checkout-service -n ecommerce-prod'
run_level Z06 \
  'kubectl get events -n ecommerce-prod' \
  'kubectl logs checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod --tail=20'
run_level Z07 \
  'kubectl get endpoints checkout-service -n ecommerce-prod' \
  'kubectl get resourcequota -n ecommerce-prod' \
  'kubectl get nodes' \
  'kubectl get configmap checkout-service-config -n ecommerce-prod -o yaml'
run_level Z08 \
  'kubectl get pods -n ecommerce-prod --show-labels' \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl describe svc checkout-service -n ecommerce-prod' \
  'kubectl get rs -n ecommerce-prod'
run_level Z09 \
  'kubectl get pods -n ecommerce-prod -l app=checkout-service' \
  'kubectl get endpoints checkout-service -n ecommerce-prod' \
  'kubectl get configmap checkout-service-config -n ecommerce-prod -o yaml' \
  'kubectl describe node node-1'
run_level L60 \
  'top -bn1' \
  'free -m' \
  'df -h' \
  'vmstat 1 2' \
  'iostat -x 1 2' \
  'ls /proc/3871/fd | wc -l' \
  'ss -lntp'
run_level L61 \
  'dig shop.internal' \
  'nslookup shop.internal' \
  'openssl s_client -connect shop.internal:443' \
  'curl -s -o /dev/null -w '\''%{http_code}'\'' http://shop.internal/api/orders' \
  'ping -c 2 shop.internal'
run_level L62 \
  'mysql -e '\''SHOW FULL PROCESSLIST'\''' \
  'mysql -e '\''SHOW GLOBAL STATUS'\''' \
  'mysql -e '\''SHOW ENGINE INNODB STATUS'\''' \
  'mysql -e '\''SHOW VARIABLES'\'''
run_level L63 \
  'redis-cli INFO memory' \
  'redis-cli INFO clients' \
  'redis-cli INFO keyspace' \
  'redis-cli SLOWLOG GET 5'
run_level L64 \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --describe --group order-processor' \
  'kafka-consumer-groups.sh --bootstrap-server kafka-1:9092 --list' \
  'kafka-topics.sh --bootstrap-server kafka-1:9092 --describe --topic order-events' \
  'kafka-topics.sh --bootstrap-server kafka-1:9092 --list'
run_level L65 \
  'jstat -gcutil 3871 1000 2' \
  'jstack 3871' \
  'jcmd 3871 GC.heap_info'
run_level L66 \
  'deployctl history' \
  'deployctl canary' \
  'flag list'
run_level C15 \
  'aliyun ecs DescribeInstances' \
  'aliyun vpc DescribeVpcs' \
  'aliyun slb DescribeLoadBalancers' \
  'aliyun rds DescribeDBInstances'
run_level D01 \
  'dep graph' \
  'dep simulate --kill payment' \
  'dep show --service checkout'
run_level D02 \
  'dep show --service checkout' \
  'dep show --service payment' \
  'dep set --service checkout --timeout-ms 4500'
run_level D03 \
  'dep show --service checkout' \
  'dep simulate --kill payment' \
  'dep set --service checkout --retry-max 1'
run_level D04 \
  'dep show --service checkout' \
  'dep simulate --kill payment' \
  'dep set --service checkout --circuit on --fallback cached'
run_level D05 \
  'dep show --service checkout' \
  'dep set --service checkout --bulkhead on --rate-limit 200'
run_level D06 \
  'dep obs --show' \
  'dep obs --add payment_timeout --kind alert && dep obs --add pool_saturation --kind alert'
run_level D07 \
  'dep simulate --kill payment' \
  'dep show --service checkout' \
  'dep set --service checkout --timeout-ms 4500 --retry-max 1 --circuit on --fallback cached'
run_level K01 \
  'kubectl describe pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod' \
  'kubectl get rs -n ecommerce-prod' \
  'kubectl delete pod checkout-service-7c9d4f6b8-m9z7q -n ecommerce-prod'
run_level K02 \
  'kubectl describe deployment checkout-service -n ecommerce-prod' \
  'kubectl delete deployment checkout-service -n ecommerce-prod'
run_level K03 \
  'kubectl get deployments -n ecommerce-prod' \
  'kubectl scale deployment/checkout-service -n ecommerce-prod --replicas=3'
run_level C16 \
  'aliyun vpc DescribeVSwitches' \
  'aliyun vpc CreateVSwitch --VpcId vpc-bp1prod --ZoneId cn-hangzhou-b --CidrBlock 10.0.2.0/24 --VSwitchName app-b'
run_level C17 \
  'aliyun slb DescribeLoadBalancerAttribute --LoadBalancerId lb-bp1web' \
  'aliyun slb CreateVServerGroup --LoadBalancerId lb-bp1web --VServerGroupName app-port80 --BackendServers '\''[{"ServerId":"i-bp1app01","Port":"80","Weight":"100"},{"ServerId":"i-bp1app02","Port":"80","Weight":"100"}]'\'' && aliyun slb SetLoadBalancerTCPListenerAttribute --LoadBalancerId lb-bp1web --ListenerPort 80 --VServerGroupId rsp-sim01'
run_level C18 \
  'aliyun ecs DescribeSecurityGroupAttribute --SecurityGroupId sg-bp1web' \
  'aliyun ecs AuthorizeSecurityGroup --SecurityGroupId sg-bp1web --IpProtocol tcp --PortRange 443/443 --SourceCidrIp 10.0.0.0/16'
run_level C19 \
  'aliyun vpc DescribeSnatTableEntries --NatGatewayId ngw-bp1out' \
  'aliyun vpc CreateSnatEntry --NatGatewayId ngw-bp1out --SourceVSwitchId vsw-bp1a --SnatIp 47.98.56.78'
run_level G01 \
  "arch show --constraints" \
  "arch verify" \
  "arch decide --id zone --pick multi-az-2 && arch decide --id data --pick single-writer-replica && arch decide --id degradation --pick cached && arch decide --id conflict --pick none && arch verify"
run_level G02 \
  "arch show --constraints" \
  "arch verify" \
  "arch decide --id zone --pick multi-az-2 && arch decide --id data --pick read-write-split && arch decide --id ratelimit --pick tiered && arch decide --id degradation --pick cached && arch verify"
run_level G03 \
  "arch show --constraints" \
  "arch verify" \
  "arch decide --id zone --pick cross-region-warm && arch decide --id data --pick async-replica && arch decide --id failover --pick auto-switch && arch decide --id drill --pick quarterly-drill && arch decide --id degradation --pick cached && arch verify"
run_level H01 \
  "chaos status" \
  "chaos triage --incident coupon_loss --action freeze && chaos triage --incident payment_cascade --action degrade && chaos advance && chaos triage --incident search_disk --action fix && chaos advance && chaos report"
run_level H02 \
  "chaos status" \
  "chaos triage --incident refund_loss --action freeze && chaos triage --incident inventory_lock --action degrade && chaos advance && chaos triage --incident alert_storm --action ignore && chaos advance && chaos report"
run_level M01 \
  "mech show" \
  "mech build --mechanism alert-ledger && mech build --mechanism rule-governance && mech build --mechanism runbook-auto && mech build --mechanism tier-routing && mech report"
run_level M02 \
  "mech show" \
  "mech build --mechanism runbook-auto && mech build --mechanism self-healing && mech build --mechanism tier-routing && mech build --mechanism alert-ledger && mech show && mech report"

echo "----------------------------------------------------------------"
printf '通过 %d 关，失败 %d 关\n' "$pass" "$fail"
[ "$fail" -eq 0 ] || exit 1
