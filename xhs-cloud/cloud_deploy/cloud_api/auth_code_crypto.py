# -*- coding: utf-8 -*-
"""授权码生成与哈希（登录仍可用码；库内可按 hash 查找）。"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets


def normalize_auth_code(code: str) -> str:
    return (code or "").strip().upper().replace(" ", "").replace("-", "")


def auth_code_pepper() -> str:
    """独立 Pepper 优先；未配时回落 JWT secret（勿用 Sync Key）。"""
    raw = (os.environ.get("XHS_AUTH_CODE_PEPPER") or "").strip()
    if raw:
        return raw
    try:
        from cloud_deploy.cloud_api.config import get_settings

        return (get_settings().xhs_cloud_jwt_secret or "change-me").strip()
    except Exception:
        return (os.environ.get("XHS_CLOUD_JWT_SECRET") or "change-me").strip()


def hash_auth_code(code: str) -> str:
    norm = normalize_auth_code(code)
    if not norm:
        return ""
    return hmac.new(
        auth_code_pepper().encode("utf-8"),
        norm.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def gen_auth_code() -> str:
    """约 128 bit 熵：XHS-XXXXXXXX-XXXXXXXX-XXXXXXXX-XXXXXXXX。"""
    parts = [secrets.token_hex(4).upper() for _ in range(4)]
    return "XHS-" + "-".join(parts)
