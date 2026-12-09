# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

from fastapi import Depends, HTTPException, Header, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from cloud_deploy.cloud_api.config import get_settings
from cloud_deploy.cloud_api import database as db

security = HTTPBearer(auto_error=False)
MEMBER_COOKIE = "xhs_member_session"

# 登录防爆破（内存；多 worker 各自计数，仍显著抬高成本）
_login_attempts: dict[str, list[float]] = {}
_AUTH_MAX_ATTEMPTS = 5
_AUTH_LOCKOUT_SECONDS = 900


def client_ip(request: Request) -> str:
    """优先直连 peer；仅当显式信任反代时才读 X-Forwarded-For。"""
    trust = (os.environ.get("XHS_TRUST_X_FORWARDED_FOR") or "").strip().lower()
    if trust in ("1", "true", "yes", "on"):
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if forwarded:
            return forwarded
    if request.client:
        return request.client.host or "unknown"
    return "unknown"


def rate_limit_auth(ip: str, *, bucket: str = "login") -> None:
    """超过窗口内失败次数则拒绝（先检查再认证）。"""
    now = time.time()
    key = f"{bucket}:{(ip or 'unknown').strip() or 'unknown'}"
    attempts = [t for t in _login_attempts.get(key, []) if now - t < _AUTH_LOCKOUT_SECONDS]
    _login_attempts[key] = attempts
    if len(attempts) >= _AUTH_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail=f"登录尝试过多，请{_AUTH_LOCKOUT_SECONDS}秒后重试",
        )


def record_auth_fail(ip: str, *, bucket: str = "login") -> None:
    now = time.time()
    key = f"{bucket}:{(ip or 'unknown').strip() or 'unknown'}"
    attempts = [t for t in _login_attempts.get(key, []) if now - t < _AUTH_LOCKOUT_SECONDS]
    attempts.append(now)
    _login_attempts[key] = attempts


def clear_auth_fails(ip: str, *, bucket: str = "login") -> None:
    key = f"{bucket}:{(ip or 'unknown').strip() or 'unknown'}"
    _login_attempts.pop(key, None)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def create_token(
    user: dict,
    *,
    device_id: str = "",
    session_version: int = 0,
    ttl_hours: int | None = None,
) -> str:
    s = get_settings()
    if ttl_hours is None:
        ttl_hours = s.xhs_cloud_jwt_ttl_days * 24
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": str(user["id"]),
        "username": user["username"],
        "exp": int(time.time()) + ttl_hours * 3600,
    }
    if device_id and session_version > 0:
        payload["did"] = device_id
        payload["sv"] = int(session_version)
    h = _b64url(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(
        s.xhs_cloud_jwt_secret.encode(),
        f"{h}.{p}".encode(),
        hashlib.sha256,
    ).digest()
    return f"{h}.{p}.{_b64url(sig)}"


def decode_token(token: str) -> dict[str, Any]:
    return _decode_token_payload(token, allow_expired=False)


def decode_token_graceful(token: str, grace_seconds: int | None = None) -> dict[str, Any]:
    """允许 JWT 过期后在短宽限内刷新（默认 2 小时，可用 XHS_JWT_REFRESH_GRACE_SEC 覆盖）。"""
    if grace_seconds is None:
        try:
            grace_seconds = int(os.environ.get("XHS_JWT_REFRESH_GRACE_SEC") or 7200)
        except ValueError:
            grace_seconds = 7200
        grace_seconds = max(60, min(grace_seconds, 86400))
    return _decode_token_payload(token, allow_expired=True, grace_seconds=grace_seconds)


def _decode_token_payload(
    token: str,
    *,
    allow_expired: bool = False,
    grace_seconds: int = 0,
) -> dict[str, Any]:
    s = get_settings()
    try:
        h, p, sig = token.split(".")
        expect = hmac.new(
            s.xhs_cloud_jwt_secret.encode(),
            f"{h}.{p}".encode(),
            hashlib.sha256,
        ).digest()
        got = base64.urlsafe_b64decode(sig + "==")
        if not hmac.compare_digest(expect, got):
            raise ValueError("bad sig")
        pad = "=" * (-len(p) % 4)
        payload = json.loads(base64.urlsafe_b64decode(p + pad))
        exp = int(payload.get("exp", 0) or 0)
        now = int(time.time())
        if exp and exp < now:
            if not allow_expired or exp + grace_seconds < now:
                raise ValueError("expired")
        return payload
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"无效令牌: {e}") from e


_WEAK_SECRET_MARKERS = frozenset({
    "",
    "change-me",
    "change-me-sync-key-long-random",
    "change-me-jwt-secret-long-random",
    "change-me-settings-secret-long-random",
})


def _is_weak_secret(value: str | None) -> bool:
    v = (value or "").strip()
    if v in _WEAK_SECRET_MARKERS:
        return True
    return len(v) < 16


def verify_sync_key(
    request: Request,
    x_sync_key: str | None = Header(default=None, alias="X-Sync-Key"),
) -> None:
    """数据同步面鉴权（/api/v1/sync/*）；错误 Key 按 IP 限速。"""
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="sync-key")
    s = get_settings()
    if _is_weak_secret(s.xhs_cloud_sync_key):
        raise HTTPException(status_code=503, detail="Sync Key 未配置或过弱，拒绝鉴权")
    if not x_sync_key or not hmac.compare_digest(x_sync_key, s.xhs_cloud_sync_key):
        record_auth_fail(ip, bucket="sync-key")
        raise HTTPException(status_code=401, detail="Sync Key 无效")
    clear_auth_fails(ip, bucket="sync-key")


def verify_admin_key(
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    x_sync_key: str | None = Header(default=None, alias="X-Sync-Key"),
) -> None:
    """管理面鉴权（/api/v1/admin/*）。

    优先独立 `XHS_ADMIN_API_KEY`（请求头 `X-Admin-Key`，也可暂放在 `X-Sync-Key`）。
    未配置 Admin Key 时回落 Sync Key（兼容旧脚本）。
    设 `XHS_ADMIN_ALLOW_SYNC_FALLBACK=0` 且已配 Admin Key 时，禁止再用 Sync Key 调管理接口。
    """
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="admin-key")
    s = get_settings()
    admin_key = (s.xhs_admin_api_key or "").strip()
    presented = (x_admin_key or "").strip() or (x_sync_key or "").strip()

    if admin_key and not _is_weak_secret(admin_key):
        if presented and hmac.compare_digest(presented, admin_key):
            clear_auth_fails(ip, bucket="admin-key")
            return
        allow_sync = (os.environ.get("XHS_ADMIN_ALLOW_SYNC_FALLBACK") or "1").strip() != "0"
        if (
            allow_sync
            and (x_sync_key or "").strip()
            and not _is_weak_secret(s.xhs_cloud_sync_key)
            and hmac.compare_digest((x_sync_key or "").strip(), s.xhs_cloud_sync_key)
        ):
            clear_auth_fails(ip, bucket="admin-key")
            return
        record_auth_fail(ip, bucket="admin-key")
        raise HTTPException(status_code=401, detail="Admin Key 无效")

    # 未单独配置 Admin Key → 与旧行为一致，用 Sync Key
    if _is_weak_secret(s.xhs_cloud_sync_key):
        raise HTTPException(status_code=503, detail="Admin/Sync Key 未配置或过弱，拒绝鉴权")
    if not (x_sync_key or "").strip() or not hmac.compare_digest(
        (x_sync_key or "").strip(), s.xhs_cloud_sync_key
    ):
        record_auth_fail(ip, bucket="admin-key")
        raise HTTPException(status_code=401, detail="Sync Key 无效")
    clear_auth_fails(ip, bucket="admin-key")


def verify_agent_access(
    request: Request,
    x_agent_key: str | None = Header(default=None, alias="X-Agent-Key"),
) -> None:
    """本地采集 Agent 专用鉴权（禁止回落 Sync Key，可配 IP 白名单）。"""
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="agent-key")
    s = get_settings()
    expected = (s.xhs_local_agent_key or "").strip()
    if not expected or _is_weak_secret(expected):
        raise HTTPException(status_code=503, detail="未配置或过弱的 XHS_LOCAL_AGENT_KEY")
    if not x_agent_key or not hmac.compare_digest(x_agent_key, expected):
        record_auth_fail(ip, bucket="agent-key")
        raise HTTPException(status_code=401, detail="Agent Key 无效")
    clear_auth_fails(ip, bucket="agent-key")
    allowlist = (s.xhs_agent_ip_allowlist or "").strip()
    if not allowlist:
        return
    # Agent 白名单场景下需要真实客户端 IP：显式信任反代时才用 XFF
    allowed = {x.strip() for x in allowlist.split(",") if x.strip()}
    if ip not in allowed:
        raise HTTPException(status_code=403, detail="IP 未授权")


def resolve_member_token(
    cred: HTTPAuthorizationCredentials | None,
    request: Request | None = None,
    access_token: str = "",
) -> str:
    if cred and cred.credentials:
        return cred.credentials.strip()
    token = (access_token or "").strip()
    if token:
        return token
    if request is not None:
        cookie = (request.cookies.get(MEMBER_COOKIE) or "").strip()
        if cookie:
            return cookie
    return ""


def member_auth_response(payload: dict) -> JSONResponse:
    """登录/续期响应：写入 HttpOnly Cookie，浏览器刷新后仍可鉴权。"""
    s = get_settings()
    resp = JSONResponse(content=payload)
    token = (payload.get("access_token") or "").strip()
    if not token:
        return resp
    resp.set_cookie(
        key=MEMBER_COOKIE,
        value=token,
        max_age=max(int(s.xhs_cloud_jwt_ttl_days or 30), 1) * 86400,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return resp


def clear_member_cookie_response(payload: dict | None = None) -> JSONResponse:
    resp = JSONResponse(content=payload or {"message": "已退出"})
    # 须与 set_cookie(secure/samesite/path) 一致，否则 HTTPS 下清不掉
    resp.delete_cookie(MEMBER_COOKIE, path="/", samesite="lax", secure=True)
    return resp


def current_member(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict:
    user = current_user(request, cred)
    member = db.get_active_member(user["id"])
    if not member:
        raise HTTPException(status_code=402, detail="会员已过期或停用")
    return member


def current_user(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict:
    token = resolve_member_token(cred, request)
    if not token:
        raise HTTPException(status_code=401, detail="需要登录")
    return user_from_token(token)


def _device_kick_message(device_id: str) -> str:
    did = db.normalize_device_id(device_id)
    if did.startswith("pc:"):
        return "该账号已在别处登录（同一授权码同时仅允许一人在线），当前电脑会话已失效"
    if did.startswith("web:"):
        return "该账号已在别处登录（同一授权码同时仅允许一人在线），当前浏览器会话已失效"
    return "该账号已在别处登录（同一授权码同时仅允许一人在线），当前会话已失效"


def user_from_token(token: str) -> dict:
    payload = decode_token(token)
    uid = int(payload["sub"])
    username = str(payload.get("username") or "")
    if not username:
        profile = db.get_member_profile(uid)
        if profile:
            username = profile.get("username") or ""
    if not username:
        raise HTTPException(status_code=401, detail="用户不存在")
    did = str(payload.get("did") or "").strip()
    sv = int(payload.get("sv") or 0)
    if not did or sv <= 0:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    if not db.verify_member_session(uid, did, sv):
        raise HTTPException(status_code=401, detail=_device_kick_message(did))
    return {"id": uid, "username": username}


def optional_user(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
) -> dict | None:
    token = resolve_member_token(cred, request)
    if not token:
        return None
    try:
        return user_from_token(token)
    except HTTPException:
        return None


def issue_member_token(
    user_id: int,
    username: str,
    device_id: str,
    device_label: str = "",
) -> str:
    """签发会员 JWT：每次登录强制轮换会话，挤掉同账号其它在线端。"""
    try:
        sv = db.bind_member_session(
            user_id,
            device_id,
            device_label,
            force_rotate=True,
            exclusive=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    did = db.normalize_device_id(device_id)
    return create_token({"id": user_id, "username": username}, device_id=did, session_version=sv)


def login_member(
    username: str,
    password: str,
    device_id: str,
    device_label: str = "",
) -> dict:
    user = db.authenticate_user(username, password)
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = issue_member_token(user["id"], user["username"], device_id, device_label)
    profile = db.get_member_profile(user["id"]) or user
    return {
        "access_token": token,
        "token_type": "bearer",
        "membership": profile,
        "login_method": "password",
    }


def login_member_by_code(
    auth_code: str,
    device_id: str,
    device_label: str = "",
) -> dict:
    try:
        profile = db.login_with_auth_code(auth_code)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e
    token = issue_member_token(profile["id"], profile["username"], device_id, device_label)
    out = {
        "access_token": token,
        "token_type": "bearer",
        "membership": profile,
        "login_method": "auth_code",
    }
    if profile.get("provisioned_now"):
        out["provisioned_now"] = True
        out["message"] = profile.get("credential_hint") or (
            "已自动开通账号：初始用户名与密码均为本授权码，请尽快到会员中心修改"
        )
    return out


def refresh_member_token(token: str) -> dict:
    payload = decode_token_graceful(token)
    uid = int(payload["sub"])
    did = str(payload.get("did") or "").strip()
    sv = int(payload.get("sv") or 0)
    if not did or sv <= 0:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    if not db.verify_member_session(uid, did, sv):
        raise HTTPException(status_code=401, detail=_device_kick_message(did))
    profile = db.get_member_profile(uid)
    if not profile:
        raise HTTPException(status_code=401, detail="用户不存在")
    new_token = create_token(
        {"id": uid, "username": profile["username"]},
        device_id=did,
        session_version=sv,
    )
    return {
        "access_token": new_token,
        "token_type": "bearer",
        "membership": profile,
    }


def member_from_token(token: str) -> dict:
    user = user_from_token(token)
    member = db.get_active_member(user["id"])
    if not member:
        raise HTTPException(status_code=402, detail="会员已过期或停用")
    return member


def change_member_password(
    user_id: int,
    new_password: str,
    current_password: str | None = None,
    *,
    device_id: str = "",
    device_label: str = "",
    rotate_session: bool = True,
) -> str | None:
    """改密；默认抬升会话版本挤掉其它端。若提供 device_id 则签发新 JWT 给当前端。"""
    try:
        db.change_password(
            user_id,
            new_password,
            current_password=current_password,
            require_current=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not rotate_session:
        return None
    profile = db.get_member_profile(user_id) or {}
    username = (profile.get("username") or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="用户名缺失，无法轮换会话")
    did = (device_id or "").strip()
    if not did:
        # 无设备信息：仍抬升双槽，迫使全端重登
        try:
            db.bind_member_session(
                user_id,
                "web:PASSWORD-CHANGE",
                device_label or "password-change",
                force_rotate=True,
                exclusive=True,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return None
    return issue_member_token(user_id, username, did, device_label or "password-change")


def change_member_username(
    user_id: int,
    new_username: str,
    current_password: str,
    *,
    device_id: str = "",
    device_label: str = "",
) -> str:
    """改用户名并轮换会话；授权码仍可登录同一账号。"""
    try:
        username = db.change_username(user_id, new_username, current_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    did = (device_id or "").strip() or "web:USERNAME-CHANGE"
    # 抬升会话使旧 JWT（含旧 username claim）失效，并给当前端新票
    return issue_member_token(
        user_id,
        username,
        did,
        device_label or "username-change",
    )
