# -*- coding: utf-8 -*-
"""Web-BF 从机侧 PG 等配置（Sync-Key 拉取，不下发到落地页正文）。

权威文件（云机一次写好）：
  /opt/xhs-cloud/data/web_bf/worker_profile.json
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
    if not os.path.isfile(path):
        return {
            "ok": False,
            "error": "missing_worker_profile",
            "hint": f"云机创建 {path}（仅 Mac 店铺串行用备份库 PG）",
        }
    try:
        raw = json.loads(open(path, encoding="utf-8").read())
    except Exception as e:
        return {"ok": False, "error": f"profile_parse:{e}"}
    if not isinstance(raw, dict):
        return {"ok": False, "error": "profile_not_object"}
    host = str(raw.get("pg_host") or raw.get("XHS_PG_HOST") or "").strip()
    if not host:
        return {"ok": False, "error": "profile_missing_pg_host"}
    out = {
        "ok": True,
        "XHS_DB_BACKEND": "postgres",
        "XHS_PG_HOST": host,
        "XHS_PG_PORT": str(raw.get("pg_port") or raw.get("XHS_PG_PORT") or "5432"),
        "XHS_PG_USER": str(raw.get("pg_user") or raw.get("XHS_PG_USER") or "").strip(),
        "XHS_PG_PASSWORD": str(raw.get("pg_password") or raw.get("XHS_PG_PASSWORD") or ""),
        "XHS_PG_DATABASE": str(
            raw.get("pg_database") or raw.get("XHS_PG_DATABASE") or "xhs_monitor"
        ).strip(),
        "XHS_CUSTOM_PG_DATABASE": str(
            raw.get("custom_pg_database")
            or raw.get("XHS_CUSTOM_PG_DATABASE")
            or "xhs_monitor_archive"
        ).strip(),
        "XHS_WEB_BF_PREFER_MODES": str(
            raw.get("prefer_modes")
            or raw.get("XHS_WEB_BF_PREFER_MODES")
            or "board_refresh,p05_shop_probe,hot_note_priority"
        ),
        "XHS_WEB_SHOP_PREFER_SOURCES": str(
            raw.get("shop_prefer_sources")
            or raw.get("XHS_WEB_SHOP_PREFER_SOURCES")
            or "pipeline_p1,pipeline_top30,store_surge_1d"
        ),
    }
    if not out["XHS_PG_USER"]:
        return {"ok": False, "error": "profile_missing_pg_user"}
    return out