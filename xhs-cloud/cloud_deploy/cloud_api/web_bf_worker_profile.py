# -*- coding: utf-8 -*-
"""Web-BF 从机调参（Sync-Key 拉取）。**不含 PG** — 从机零 PG 写死。

可选文件：/opt/xhs-cloud/data/web_bf/worker_profile.json
  只允许 prefer_modes / shop_prefer_sources 等非密钥字段。
"""
from __future__ import annotations

import json
import os
from typing import Any

from cloud_deploy.cloud_api.config import get_settings


def _profile_path() -> str:
    data = get_settings().xhs_data_dir or "/opt/xhs-cloud/data"
    return os.path.join(data, "web_bf", "worker_profile.json")


def load_worker_profile() -> dict[str, Any]:
    path = _profile_path()
    raw: dict[str, Any] = {}
    if os.path.isfile(path):
        try:
            loaded = json.loads(open(path, encoding="utf-8").read())
            if isinstance(loaded, dict):
                raw = loaded
        except Exception as e:
            return {"ok": False, "error": f"profile_parse:{e}"}
    return {
        "ok": True,
        "XHS_WEB_BF_PREFER_MODES": str(
            raw.get("prefer_modes")
            or raw.get("XHS_WEB_BF_PREFER_MODES")
            or "p05_jp_mac_assist,board_refresh_mac,p05_shop_probe,hot_note_priority"
        ),
        "note": "从机禁止 PG；店铺队列与写库仅在主电脑 Windows；Mac 须置顶 p05_jp_mac_assist",
    }