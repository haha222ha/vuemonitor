#!/usr/bin/env bash
# 安装中控告警 timer（15 分钟；不采集、不写热库）
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# ROOT = cloud_deploy
UNIT_DIR=/etc/systemd/system
sudo cp "$ROOT/scripts/xhs-pipeline-ops-refresh.service" "$UNIT_DIR/"
sudo cp "$ROOT/scripts/xhs-pipeline-ops-refresh.timer" "$UNIT_DIR/"
sudo chmod +x "$ROOT/scripts/pipeline_ops_refresh.sh" || true
sudo systemctl daemon-reload
sudo systemctl enable --now xhs-pipeline-ops-refresh.timer
systemctl list-timers --all | grep -i pipeline-ops || true
echo "✓ xhs-pipeline-ops-refresh.timer"
