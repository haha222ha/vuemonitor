#!/usr/bin/env bash
# 中控告警刷新（云机可 cron；不写热库、不采集）
set -euo pipefail
cd /opt/xhs-cloud
export PYTHONPATH=/opt/xhs-cloud:${PYTHONPATH:-}
python3 - <<'PY'
from cloud_deploy.cloud_api import pipeline_ops_store as pops
import json
print(json.dumps(pops.refresh_alerts_only(), ensure_ascii=False))
PY
