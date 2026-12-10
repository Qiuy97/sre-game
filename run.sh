#!/bin/bash
cd /opt/k8s-quest
export K8S_QUEST_HOST=0.0.0.0
export K8S_QUEST_PORT=6000
exec python3 web/server.py
