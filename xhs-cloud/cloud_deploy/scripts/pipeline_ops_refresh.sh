#!/usr/bin/env bash
# 中控告警刷新（云机可 cron；不写热库、不采集）
# 必须以 API 同用户跑（admin），勿 sudo python3 写坏目录属主
set -euo pipefail
cd /opt/xhs-cloud
export PYTHONPATH=/opt/xhs-cloud:${PYTHONPATH:-}
DATA_OPS="${XHS_DATA_DIR:-/opt/xhs-cloud/data}/pipeline_ops"
mkdir -p "$DATA_OPS" 2>/dev/null || true
python3 - <<'PY'
from cloud_deploy.cloud_api import pipeline_ops_store as pops
import json
print(json.dumps(pops.refresh_alerts_only(), ensure_ascii=False))
PY
