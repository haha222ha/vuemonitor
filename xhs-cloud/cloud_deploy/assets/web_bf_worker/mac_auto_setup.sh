#!/usr/bin/env bash
# Mac 从机 · 零人工下包：curl 全量 zip → 解压 → bootstrap → LaunchAgent
# 落地页一键脚本（可管道执行）：
#   curl -fsSL "https://channel.xhs365.cn/assets/web_bf_worker/mac_auto_setup.sh" | bash -s -- "你的Sync-Key"
set -euo pipefail

FULL_ZIP_URL="${XHS_WEB_BF_FULL_ZIP_URL:-https://channel.xhs365.cn/web-bf/worker-pack-full.zip?v=auto1222}"
INSTALL_ROOT="${XHS_WEB_BF_INSTALL_ROOT:-$HOME/xhs-web-bf-worker}"
SYNC_KEY="${1:-${XHS_CLOUD_SYNC_KEY:-}}"

echo "[web-bf] install_root=$INSTALL_ROOT"
mkdir -p "$INSTALL_ROOT"
TMPZIP="$(mktemp -t web_bf_full.XXXXXX.zip)"
trap 'rm -f "$TMPZIP"' EXIT

echo "[web-bf] download $FULL_ZIP_URL"
curl -fsSL "$FULL_ZIP_URL" -o "$TMPZIP"

WORK="$INSTALL_ROOT/_unpack"
rm -rf "$WORK"
mkdir -p "$WORK"
unzip -q -o "$TMPZIP" -d "$WORK"

# zip 内可能有一层目录
ROOT="$WORK"
if [[ $(find "$WORK" -maxdepth 1 -type d | wc -l | tr -d ' ') -eq 2 ]]; then
  SUB="$(find "$WORK" -maxdepth 1 -mindepth 1 -type d | head -1)"
  if [[ -f "$SUB/tools/web_bf_mac_bootstrap.py" ]]; then
    ROOT="$SUB"
  fi
fi
if [[ ! -f "$ROOT/tools/web_bf_mac_bootstrap.py" ]]; then
  # 扁平：文件直接在 unpack 根
  if [[ -f "$WORK/tools/web_bf_mac_bootstrap.py" ]]; then
    ROOT="$WORK"
  else
    echo "ERROR: 包内缺 tools/web_bf_mac_bootstrap.py"
    exit 2
  fi
fi

rm -rf "${INSTALL_ROOT:?}"/*
cp -R "$ROOT"/. "$INSTALL_ROOT"/
cd "$INSTALL_ROOT"

PY="$(command -v python3)"
echo "[web-bf] python=$PY root=$INSTALL_ROOT"

# 已装过机：env 里已有口令则人类不必再贴 Key
if [[ -z "$SYNC_KEY" ]] && [[ -f "$INSTALL_ROOT/local_sync.env" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$INSTALL_ROOT/local_sync.env"
  set +a
  SYNC_KEY="${XHS_CLOUD_SYNC_KEY:-}"
fi

SET_KEY_ARGS=()
if [[ -n "$SYNC_KEY" ]]; then
  SET_KEY_ARGS=(--set-sync-key "$SYNC_KEY")
else
  echo "WARN: 无 Sync-Key；若本机从未配过，请由主电脑给一条带 KEY 的安装命令（见 Windows: python tools/emit_mac_setup_oneliner.py）"
fi

exec "$PY" tools/web_bf_mac_bootstrap.py "${SET_KEY_ARGS[@]}" --install-hang