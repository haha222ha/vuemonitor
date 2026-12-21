#!/usr/bin/env bash
# 安装中控告警 timer（15 分钟；不采集、不写热库）
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# ROOT = cloud_deploy
UNIT_DIR=/etc/systemd/system
DATA_OPS="${XHS_DATA_DIR:-/opt/xhs-cloud/data}/pipeline_ops"
# API 以 admin 跑；禁止 root 独占目录（否则 Permission denied）
sudo mkdir -p "$DATA_OPS"
sudo chown -R admin:admin "$DATA_OPS" || sudo chown -R "$(id -un)":"$(id -gn)" "$DATA_OPS" || true
sudo chmod -R u+rwX,g+rwX "$DATA_OPS" || true
sudo cp "$ROOT/scripts/xhs-pipeline-ops-refresh.service" "$UNIT_DIR/"
sudo cp "$ROOT/scripts/xhs-pipeline-ops-refresh.timer" "$UNIT_DIR/"
sudo chmod +x "$ROOT/scripts/pipeline_ops_refresh.sh" || true
sudo systemctl daemon-reload
sudo systemctl enable --now xhs-pipeline-ops-refresh.timer
systemctl list-timers --all | grep -i pipeline-ops || true
echo "✓ xhs-pipeline-ops-refresh.timer"
