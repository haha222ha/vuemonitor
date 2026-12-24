# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import zipfile
from datetime import datetime

CRAWLER_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if CRAWLER_ROOT not in sys.path:
    sys.path.insert(0, CRAWLER_ROOT)

from cloud_deploy.scripts.bootstrap_env import bootstrap

bootstrap()

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from cloud_deploy.cloud_api import database as db
from cloud_deploy.cloud_api.auth import (
    change_member_password,
    change_member_username,
    clear_auth_fails,
    clear_member_cookie_response,
    client_ip,
    current_member,
    current_user,
    decode_token,
    decode_token_graceful,
    issue_member_token,
    login_member,
    login_member_by_code,
    member_auth_response,
    optional_user,
    rate_limit_auth,
    record_auth_fail,
    refresh_member_token,
    resolve_member_token,
    security,
    verify_agent_access,
    verify_admin_key,
    verify_sync_key,
)
from cloud_deploy.cloud_api.config import get_settings
from cloud_deploy.cloud_api import payment_service as pay
from cloud_deploy.cloud_api.email_service import smtp_configured
from cloud_deploy.cloud_api.password_reset_service import (
    request_password_reset,
    reset_password_with_token,
)
from cloud_deploy.cloud_api.insight_routes import router as insight_router
from cloud_deploy.cloud_api.advisor_member_routes import router as advisor_member_router
from cloud_deploy.cloud_api.advisor_routes import router as advisor_internal_router
from cloud_deploy.cloud_api.takeon_board_routes import router as takeon_board_router
from cloud_deploy.cloud_api.channel_board_routes import router as channel_board_router
from cloud_deploy.cloud_api.portal_admin import router as portal_admin_router
from cloud_deploy.cloud_api.admin_ai_saas_routes import router as admin_ai_saas_router
from cloud_deploy.cloud_api.public_catalog import router as public_catalog_router
from cloud_deploy.cloud_api.member_entitlements import (
    assert_legacy_zip_allowed,
    enrich_member_profile,
)

_ASSETS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets")

app = FastAPI(title="XHS 选品云服务", version="1.1.0")
app.include_router(insight_router)
app.include_router(advisor_member_router)
app.include_router(advisor_internal_router)
app.include_router(takeon_board_router)
app.include_router(channel_board_router)
app.include_router(portal_admin_router)
app.include_router(public_catalog_router)
app.include_router(admin_ai_saas_router)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """基础安全响应头；鉴权面禁止缓存。"""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=()",
    )
    path = request.url.path or ""
    if (
        path.startswith("/api/v1/auth/")
        or path.startswith("/api/v1/admin/")
        or path.startswith("/api/v1/sync/")
        or path.startswith("/api/v1/member/change-")
    ):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


@app.on_event("startup")
def _startup():
    db.init_db()
    db.ensure_admin()
    try:
        from cloud_deploy.cloud_api.auth import _is_weak_secret

        s = get_settings()
        weak = []
        if _is_weak_secret(s.xhs_cloud_sync_key):
            weak.append("XHS_CLOUD_SYNC_KEY")
        if _is_weak_secret(s.xhs_cloud_jwt_secret):
            weak.append("XHS_CLOUD_JWT_SECRET")
        if _is_weak_secret(s.xhs_cloud_admin_pass):
            weak.append("XHS_CLOUD_ADMIN_PASS")
        if weak:
            print(f"[security] WARNING weak/default secrets: {', '.join(weak)}")
        if not (s.xhs_admin_api_key or "").strip():
            print("[security] INFO XHS_ADMIN_API_KEY unset; /api/v1/admin/* still accepts Sync Key (compat)")
        elif _is_weak_secret(s.xhs_admin_api_key):
            print("[security] WARNING XHS_ADMIN_API_KEY is weak; ignored — admin routes fall back to Sync Key")
    except Exception:
        pass
    try:
        from cloud_deploy.scripts.insight_llm_runtime import apply_admin_insight_llm

        apply_admin_insight_llm(log_prefix="startup")
    except Exception:
        pass


class DeviceAuthBody(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=160)
    device_label: str = Field(default="", max_length=64)


class LoginBody(DeviceAuthBody):
    username: str
    password: str


class LoginCodeBody(DeviceAuthBody):
    auth_code: str = Field(..., min_length=8, max_length=64)


class ChangePasswordBody(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=128)
    current_password: str = Field(..., min_length=1, max_length=128)


class ChangeUsernameBody(BaseModel):
    new_username: str = Field(..., min_length=3, max_length=64)
    current_password: str = Field(..., min_length=1, max_length=128)


class RegisterBody(DeviceAuthBody):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    auth_code: str = Field(..., min_length=8, max_length=64)


class ActivateBody(BaseModel):
    auth_code: str = Field(..., min_length=8, max_length=64)


class RenewWithCodeBody(DeviceAuthBody):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)
    auth_code: str = Field(..., min_length=8, max_length=64)


class PaymentCreateBody(BaseModel):
    plan_code: str = Field(..., min_length=3, max_length=32)
    channel: str = Field(default="wxpay", pattern="^(wxpay|alipay)$")


class PaymentCompleteBody(DeviceAuthBody):
    mode: str = Field(..., pattern="^(register|login)$")
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=6, max_length=128)


class ForgotPasswordBody(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)


class ResetPasswordBody(DeviceAuthBody):
    token: str = Field(..., min_length=16, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class BindEmailBody(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if forwarded:
        return forwarded
    if request.client:
        return request.client.host or ""
    return "127.0.0.1"


def _renew_message(profile: dict) -> str:
    stack = profile.get("renew_stack") or {}
    expires = profile.get("expires_at") or stack.get("expires_at") or ""
    if stack.get("stacked"):
        prev = int(stack.get("previous_days_remaining") or 0)
        added = int(stack.get("days_added") or 0)
        return f"续费成功：已叠加剩余 {prev} 天 + 新授权 {added} 天，到期 {expires}"
    if stack.get("days_added"):
        return f"续费成功：会员已延长 {stack['days_added']} 天，到期 {expires}"
    return f"续费成功，到期时间 {expires}" if expires else "续费成功"


class WatchlistUpsertBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list, max_length=500)
    items: list[dict] = Field(default_factory=list, max_length=500)
    source: str = ""


class WatchlistDeleteBody(BaseModel):
    goods_ids: list[str] = Field(..., min_length=1, max_length=500)


class MemberFeedbackBody(BaseModel):
    category: str = Field(default="suggestion", max_length=32)
    content: str = Field(..., min_length=4, max_length=8000)
    contact: str = Field(default="", max_length=255)
    app_version: str = Field(default="", max_length=32)
    machine_id: str = Field(default="", max_length=64)


class MemberKeywordRequestBody(BaseModel):
    keywords: str = Field(..., min_length=1, max_length=4000)
    note: str = Field(default="", max_length=2000)
    app_version: str = Field(default="", max_length=32)
    machine_id: str = Field(default="", max_length=64)


class CustomAnalysisSubmitBody(BaseModel):
    keywords: str = Field(..., min_length=1, max_length=4000)
    note: str = Field(default="", max_length=2000)
    app_version: str = Field(default="", max_length=32)
    machine_id: str = Field(default="", max_length=64)


class AdminFeedbackUpdateBody(BaseModel):
    status: str | None = Field(default=None, max_length=16)
    admin_note: str | None = Field(default=None, max_length=2000)


class GenerateCodesBody(BaseModel):
    count: int = Field(default=1, ge=1, le=100)
    plan_code: str = "monthly"
    duration_days: int = Field(default=30, ge=1, le=36500)
    max_activations: int = Field(default=1, ge=1, le=1000)
    note: str = ""


class DailyReportSyncBody(BaseModel):
    report_date: str
    meta: dict = Field(default_factory=dict)
    items: list
    source: str = "local_gen_report"


class SoldHistorySyncBody(BaseModel):
    batch_id: str = ""
    rows: list[dict]
    final_batch: bool = False


class SoldSnapshotsSyncBody(BaseModel):
    batch_id: str = ""
    rows: list[dict]
    final_batch: bool = False


class PremiumUpsertBody(BaseModel):
    client_id: str = ""
    sync_version: int = 0
    rows: list[dict]


class PremiumSnapshotsBackfillBody(BaseModel):
    client_id: str = ""
    goods_id: str
    goods_daily: list[dict] = Field(default_factory=list)
    store_daily: list[dict] = Field(default_factory=list)


class PremiumCatalogBody(BaseModel):
    local_ids: list[str] = Field(default_factory=list)
    since_date: str = ""


class PeriodReportTriggerBody(BaseModel):
    scope: str = Field(..., pattern="^(weekly|monthly)$")
    end_date: str = ""
    page: int = 0
    page_size: int = 5000


class PremiumFetchBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list)


class PremiumDailyFetchBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list)
    since_date: str = ""
    max_rows: int = 25000


class PremiumBatchSyncBody(BaseModel):
    batch_id: str = ""
    rows: list[dict]
    final_batch: bool = False


class AgentScanRow(BaseModel):
    goods_id: str
    status: str
    sold: int | None = None
    engine: str = "playwright"
    message: str = ""
    ms: int = 0
    deal_price: float | None = None
    detail: dict = Field(default_factory=dict)


class AgentScanUploadBody(BaseModel):
    batch_id: str = ""
    agent_id: str = ""
    scan_date: str = ""
    rows: list[AgentScanRow] = Field(default_factory=list)


@app.get("/api/v1/agent/risk-worklist")
def agent_risk_worklist(
    limit: int = 100,
    scan_date: str = "",
    include_pending: int = 0,
    agent_id: str = "",
    min_age_hours: float = 2.0,
    _: None = Depends(verify_agent_access),
):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from datetime import date

    from cloud_deploy.cloud_api.agent_service import (
        DEFAULT_CLAIM_TTL_MINUTES,
        list_risk_worklist,
    )
    from cloud_deploy.cloud_api.database_pg import _conn, init_db

    limit = max(1, min(int(limit), 1000))
    day = (scan_date or date.today().isoformat())[:10]
    init_db()
    conn = _conn()
    try:
        return list_risk_worklist(
            conn,
            day,
            limit,
            include_pending=bool(include_pending),
            agent_id=agent_id.strip(),
            min_age_hours=max(0.0, float(min_age_hours)),
            claim_ttl_minutes=DEFAULT_CLAIM_TTL_MINUTES,
        )
    finally:
        conn.close()


@app.post("/api/v1/agent/scan-results")
def agent_scan_results(body: AgentScanUploadBody, _: None = Depends(verify_agent_access)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    if not body.rows:
        raise HTTPException(status_code=400, detail="rows 为空")
    if len(body.rows) > 500:
        raise HTTPException(status_code=400, detail="单批最多 500 条")
    from cloud_deploy.cloud_api.agent_service import apply_local_scan_batch
    from cloud_deploy.cloud_api.database_pg import _conn, init_db

    init_db()
    conn = _conn()
    try:
        payload = [r.model_dump() for r in body.rows]
        return apply_local_scan_batch(
            conn,
            payload,
            agent_id=body.agent_id,
            batch_id=body.batch_id,
        )
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
@app.get("/member", response_class=HTMLResponse)
def member_portal_page():
    path = os.path.join(_ASSETS, "member_portal.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="会员看板未部署")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/account", response_class=HTMLResponse)
@app.get("/account/", response_class=HTMLResponse)
def member_account_page():
    """独立静态「我的会员」：授权查询/改密/授权码续费；不挂 AI 顾问 /member 壳。"""
    path = os.path.join(_ASSETS, "member_account.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="会员查询页未部署")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/admin/ai-incubator", response_class=HTMLResponse)
@app.get("/admin/ai-incubator/", response_class=HTMLResponse)
def admin_ai_incubator_page():
    path = os.path.join(_ASSETS, "admin_ai_incubator", "index.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="AI 孵化台未部署")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/admin", response_class=HTMLResponse)
@app.get("/admin/", response_class=HTMLResponse)
@app.get("/admin/index.html", response_class=HTMLResponse)
def admin_portal_page():
    path = os.path.join(_ASSETS, "admin_portal", "index.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="运营后台未部署")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.api_route("/api/v1/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}


@app.post("/api/v1/auth/login")
def login(body: LoginBody, request: Request):
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="member-login")
    try:
        payload = login_member(body.username, body.password, body.device_id, body.device_label)
    except HTTPException:
        record_auth_fail(ip, bucket="member-login")
        raise
    clear_auth_fails(ip, bucket="member-login")
    return member_auth_response(payload)


@app.post("/api/v1/auth/login-code")
def login_with_code(body: LoginCodeBody, request: Request):
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="member-login-code")
    try:
        payload = login_member_by_code(body.auth_code, body.device_id, body.device_label)
    except HTTPException:
        record_auth_fail(ip, bucket="member-login-code")
        raise
    clear_auth_fails(ip, bucket="member-login-code")
    return member_auth_response(payload)


@app.get("/api/v1/auth/password-reset-available")
def password_reset_available():
    return {"available": smtp_configured()}


@app.post("/api/v1/auth/forgot-password")
def forgot_password(body: ForgotPasswordBody, request: Request):
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="member-forgot-password")
    try:
        out = request_password_reset(body.email)
    except ValueError as e:
        record_auth_fail(ip, bucket="member-forgot-password")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        record_auth_fail(ip, bucket="member-forgot-password")
        raise HTTPException(status_code=503, detail=str(e)) from e
    # 防刷邮箱：成功也计入窗口（枚举面仍由服务层统一文案）
    record_auth_fail(ip, bucket="member-forgot-password")
    return out


@app.post("/api/v1/auth/reset-password")
def reset_password(body: ResetPasswordBody, request: Request):
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="member-reset-password")
    try:
        result = reset_password_with_token(body.token, body.new_password)
    except ValueError as e:
        record_auth_fail(ip, bucket="member-reset-password")
        raise HTTPException(status_code=400, detail=str(e)) from e
    clear_auth_fails(ip, bucket="member-reset-password")
    username = result.get("username") or ""
    membership = result.get("membership") or {}
    token = issue_member_token(
        int(membership["id"]),
        username,
        body.device_id,
        body.device_label,
    )
    return member_auth_response({
        "access_token": token,
        "token_type": "bearer",
        "membership": membership,
        "message": result.get("message") or "密码已重置",
    })


@app.post("/api/v1/auth/register")
def register(body: RegisterBody, request: Request):
    ip = client_ip(request)
    rate_limit_auth(ip, bucket="member-register")
    try:
        profile = db.register_with_auth_code(body.username, body.password, body.auth_code)
    except ValueError as e:
        record_auth_fail(ip, bucket="member-register")
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        record_auth_fail(ip, bucket="member-register")
        raise HTTPException(status_code=500, detail=f"开通失败: {e}") from e
    try:
        token = issue_member_token(profile["id"], profile["username"], body.device_id, body.device_label)
    except HTTPException:
        record_auth_fail(ip, bucket="member-register")
        raise
    except Exception as e:
        record_auth_fail(ip, bucket="member-register")
        raise HTTPException(status_code=500, detail=f"登录令牌生成失败: {e}") from e
    clear_auth_fails(ip, bucket="member-register")
    return member_auth_response({
        "access_token": token,
        "token_type": "bearer",
        "membership": profile,
    })


@app.post("/api/v1/auth/logout")
def logout_member(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    """清 Cookie，并抬升会话版本，使其它端 / 已泄露 JWT 立即失效。"""
    token = resolve_member_token(cred, request)
    if token:
        try:
            payload = decode_token(token)
            uid = int(payload.get("sub") or 0)
            if uid > 0:
                db.invalidate_all_member_sessions(uid)
        except Exception:
            try:
                payload = decode_token_graceful(token)
                uid = int(payload.get("sub") or 0)
                if uid > 0:
                    db.invalidate_all_member_sessions(uid)
            except Exception:
                pass
    return clear_member_cookie_response()


@app.post("/api/v1/auth/activate")
def activate_code(request: Request, body: ActivateBody, user: dict = Depends(current_user)):
    rate_limit_auth(_client_ip(request), bucket="member-activate")
    try:
        profile = db.renew_with_auth_code(user["id"], body.auth_code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"membership": profile, "message": _renew_message(profile)}


@app.post("/api/v1/auth/renew-with-code")
def renew_with_code(request: Request, body: RenewWithCodeBody):
    """已注册用户：账号密码 + 新授权码续费（支持剩余天数叠加）。"""
    rate_limit_auth(_client_ip(request), bucket="member-renew")
    try:
        profile = db.renew_with_credentials(body.username, body.password, body.auth_code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    token = issue_member_token(profile["id"], profile["username"], body.device_id, body.device_label)
    return member_auth_response({
        "access_token": token,
        "token_type": "bearer",
        "membership": profile,
        "message": _renew_message(profile),
    })


@app.post("/api/v1/auth/refresh")
def refresh_token(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
    access_token: str = "",
):
    token = resolve_member_token(cred, request, access_token)
    if not token:
        raise HTTPException(status_code=401, detail="需要登录")
    return member_auth_response(refresh_member_token(token))


@app.get("/api/v1/payment/channels")
def payment_channels():
    return {"channels": pay.list_payment_channels()}


@app.get("/api/v1/payment/plans")
def payment_plans():
    return pay.list_public_plans()


@app.post("/api/v1/payment/orders")
def payment_create_order(
    body: PaymentCreateBody,
    request: Request,
    user: dict | None = Depends(optional_user),
):
    try:
        order = pay.create_order(
            plan_code=body.plan_code,
            user_id=user["id"] if user else None,
            client_ip=_client_ip(request),
            channel=body.channel,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return order


@app.get("/api/v1/payment/orders/{order_no}")
def payment_get_order(order_no: str):
    row = pay.get_order_public(order_no)
    if not row:
        raise HTTPException(status_code=404, detail="订单不存在")
    return row


@app.post("/api/v1/payment/orders/{order_no}/claim")
def payment_claim_order(order_no: str, user: dict = Depends(current_user)):
    try:
        return pay.claim_paid_order(order_no, user["id"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/api/v1/payment/orders/{order_no}/complete")
def payment_complete_order(order_no: str, body: PaymentCompleteBody):
    """支付成功后：新用户注册开通 / 老用户登录绑定（无需授权码）。"""
    try:
        result = pay.complete_paid_order(
            order_no,
            mode=body.mode,
            username=body.username,
            password=body.password,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    token = issue_member_token(result["membership"]["id"], result["username"], body.device_id, body.device_label)
    return member_auth_response({
        "access_token": token,
        "token_type": "bearer",
        "membership": result["membership"],
        "message": result["message"],
    })


@app.get("/api/v1/payment/qrcode")
def payment_qrcode_image(data: str = ""):
    """服务端生成支付二维码（不依赖前端 CDN）。"""
    text = (data or "").strip()
    if not text or len(text) > 2048:
        raise HTTPException(status_code=400, detail="无效的二维码内容")
    try:
        import io

        import segno

        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="png", scale=6, border=1)
        return Response(content=buf.getvalue(), media_type="image/png")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"二维码生成失败: {e}") from e


@app.api_route("/api/v1/payment/notify/hwxun", methods=["GET", "POST"])
async def payment_notify_hwxun(request: Request):
    if request.method == "POST":
        form = await request.form()
        params = dict(form)
    else:
        params = dict(request.query_params)
    result = pay.handle_hwxun_notify(params)
    return PlainTextResponse(result)


@app.get("/api/v1/member/profile")
def member_profile(user: dict = Depends(current_user)):
    profile = db.get_member_profile(user["id"])
    if not profile:
        raise HTTPException(status_code=404, detail="用户不存在")
    return enrich_member_profile(profile, user["id"])


@app.get("/api/v1/member/broadcast")
def member_broadcast(user: dict = Depends(current_user)):
    """当前站内广播；有效会员且未 ack 时 show_popup=true。"""
    from cloud_deploy.cloud_api.member_broadcast import member_broadcast_payload

    profile = db.get_member_profile(user["id"])
    is_active = bool(profile and profile.get("is_active"))
    return member_broadcast_payload(user["id"], is_active=is_active)


class BroadcastAckBody(BaseModel):
    broadcast_id: str = Field(..., min_length=1, max_length=64)


@app.post("/api/v1/member/broadcast/ack")
def member_broadcast_ack(body: BroadcastAckBody, user: dict = Depends(current_user)):
    from cloud_deploy.cloud_api.member_broadcast import get_active_broadcast

    active = get_active_broadcast()
    bid = (body.broadcast_id or "").strip()
    if not active or active.get("id") != bid:
        raise HTTPException(status_code=400, detail="无效的广播 ID")
    db.ack_member_broadcast(user["id"], bid)
    return {"message": "已记录", "broadcast_id": bid, "acknowledged": True}


@app.post("/api/v1/member/change-password")
def member_change_password(
    body: ChangePasswordBody,
    request: Request,
    user: dict = Depends(current_user),
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    current = body.current_password.strip() or None
    token = resolve_member_token(cred, request)
    device_id = ""
    try:
        if token:
            device_id = str(decode_token(token).get("did") or "").strip()
    except HTTPException:
        device_id = ""
    new_token = change_member_password(
        user["id"],
        body.new_password,
        current_password=current,
        device_id=device_id,
        device_label="password-change",
        rotate_session=True,
    )
    if new_token:
        profile = db.get_member_profile(user["id"]) or {"id": user["id"], "username": user["username"]}
        return member_auth_response({
            "message": "密码已更新，其它端已下线",
            "access_token": new_token,
            "token_type": "bearer",
            "membership": profile,
        })
    return {"message": "密码已更新，请重新登录"}


@app.post("/api/v1/member/change-username")
def member_change_username(
    body: ChangeUsernameBody,
    request: Request,
    user: dict = Depends(current_user),
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    """自助改用户名；授权码登录同一账号的能力保持不变。"""
    token = resolve_member_token(cred, request)
    device_id = ""
    try:
        if token:
            device_id = str(decode_token(token).get("did") or "").strip()
    except HTTPException:
        device_id = ""
    new_token = change_member_username(
        user["id"],
        body.new_username,
        body.current_password,
        device_id=device_id,
        device_label="username-change",
    )
    profile = db.get_member_profile(user["id"]) or {
        "id": user["id"],
        "username": body.new_username.strip(),
    }
    return member_auth_response({
        "message": "用户名已更新；授权码仍可登录本账号",
        "access_token": new_token,
        "token_type": "bearer",
        "membership": profile,
    })


@app.post("/api/v1/member/bind-email")
def member_bind_email(body: BindEmailBody, user: dict = Depends(current_user)):
    try:
        db.set_user_email(user["id"], body.email)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    addr = body.email.strip().lower()
    return {"message": "邮箱已绑定，可用于找回密码", "email": addr}


@app.get("/api/v1/member/reports")
def member_reports(
    archive_type: str = "member_daily_zip",
    user: dict = Depends(current_member),
):
    """报告列表（ProductAnalyzer / 旧客户端）。custom 全量包始终可列；日周月受 legacy 门控。"""
    assert_legacy_zip_allowed(user["id"], archive_type)
    return {"items": db.list_archives(archive_type=archive_type), "user": user["username"]}


@app.get("/api/v1/member/reports/{report_date}/download")
def download_report(
    report_date: str,
    archive_type: str = "member_daily_zip",
    access_token: str = "",
    request: Request = None,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    """方案 B 整包下载 — ProductAnalyzer cloud_client.download_report_zip 主入口。"""
    from cloud_deploy.cloud_api.auth import member_from_token

    # Cookie / Bearer 优先；query access_token 仅兼容旧客户端，新前端不再往 URL 塞 JWT
    token = resolve_member_token(cred, request, access_token)
    if not token:
        raise HTTPException(status_code=401, detail="需要登录")
    user = member_from_token(token)
    assert_legacy_zip_allowed(user["id"], archive_type)
    if not db.member_can_download_report(user["id"], report_date, archive_type):
        raise HTTPException(
            status_code=403,
            detail="体验授权码仅可下载指定报告，请联系管理员开通完整会员",
        )
    path = db.get_archive_path(report_date, archive_type)
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="报告不存在")
    ip = request.client.host if request and request.client else ""
    db.log_download(user["id"], report_date, archive_type, ip)
    return FileResponse(
        path,
        media_type="application/zip",
        filename=os.path.basename(path),
    )


@app.get("/member/preview", response_class=HTMLResponse)
def member_preview_page():
    """多用户在线看整包（iframe）；下载走同套 /reports/{date}/download。"""
    path = os.path.join(_ASSETS, "member_preview.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="预览页未部署")
    return FileResponse(
        path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/v1/member/reports/{report_date}/view/{file_path:path}")
def member_report_view_file(
    report_date: str,
    file_path: str,
    archive_type: str = "member_daily_zip",
    access_token: str = "",
    request: Request = None,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    """在线预览 zip 内静态文件（供 /member/preview iframe + 旧客户端）。"""
    from cloud_deploy.cloud_api.auth import member_from_token
    from cloud_deploy.cloud_api.member_report_preview import read_member_report_file

    token = resolve_member_token(cred, request, access_token)
    if not token:
        raise HTTPException(status_code=401, detail="需要登录")
    user = member_from_token(token)
    assert_legacy_zip_allowed(user["id"], archive_type)
    if not db.member_can_download_report(user["id"], report_date, archive_type):
        raise HTTPException(status_code=403, detail="无权预览该报告")
    try:
        # 预览子资源走同站 Cookie，HTML 改写不再嵌入 JWT
        path, media_type, rewritten = read_member_report_file(
            report_date,
            archive_type,
            file_path,
            access_token="",
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e) or "文件不存在") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    ip = request.client.host if request and request.client else ""
    try:
        db.log_download(user["id"], report_date, archive_type, ip)
    except Exception:
        pass
    if rewritten is not None:
        return HTMLResponse(content=rewritten, media_type=media_type)
    return FileResponse(path, media_type=media_type)


@app.get("/api/v1/member/library")
def member_library(user: dict = Depends(current_user)):
    """全部历史报告库（含定制全量包 → ProductAnalyzer）。"""
    import logging

    logger = logging.getLogger(__name__)
    try:
        profile = db.get_member_profile(user["id"])
        if not profile:
            raise HTTPException(status_code=404, detail="用户不存在")
        ent = db.get_member_entitlements(user["id"])
        if ent:
            profile = dict(profile)
            profile["entitlements"] = ent
            profile["plan_label"] = db.PLAN_LABELS.get("experience", "体验会员")
        if not profile.get("is_active"):
            return {
                "membership": profile,
                "library": {"daily": [], "weekly": [], "monthly": [], "custom": []},
                "expired": True,
            }
        library = db.list_report_library(user["id"])
        return {"membership": profile, "library": library}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("member_library failed for user_id=%s", user.get("id"))
        raise HTTPException(status_code=500, detail=f"报告库加载失败: {e}") from e


@app.get("/api/v1/member/watchlist")
def member_watchlist(
    limit: int = 20,
    offset: int = 0,
    user: dict = Depends(current_member),
):
    """本人监控商品分页；指标由云端对快照做差后写入，只读本账号。"""
    from cloud_deploy.cloud_api.member_watch_metrics import DEFAULT_PAGE_SIZE, MAX_MEMBER_WATCHLIST

    lim = min(max(int(limit or DEFAULT_PAGE_SIZE), 1), MAX_MEMBER_WATCHLIST)
    off = max(int(offset or 0), 0)
    if hasattr(db, "list_member_watchlist_page"):
        page = db.list_member_watchlist_page(user["id"], offset=off, limit=lim)
        return page
    items = db.list_member_watchlist(user["id"], limit=lim)
    return {
        "ok": True,
        "items": items,
        "count": len(items),
        "total": len(items),
        "offset": off,
        "limit": lim,
        "max_items": MAX_MEMBER_WATCHLIST,
        "remaining": max(0, MAX_MEMBER_WATCHLIST - len(items)),
    }


@app.post("/api/v1/member/watchlist")
def member_watchlist_upsert(body: WatchlistUpsertBody, user: dict = Depends(current_member)):
    items = body.items or []
    if body.goods_ids and not items:
        items = [{"goods_id": gid.strip()} for gid in body.goods_ids if str(gid).strip()]
    if not items:
        raise HTTPException(status_code=400, detail="缺少 goods_ids 或 items")
    result = db.upsert_member_watchlist(user["id"], items, source=body.source or "")
    if result.get("ok") is False:
        raise HTTPException(status_code=400, detail=result.get("error") or "加入失败")
    try:
        from cloud_deploy.cloud_api.channel_board_ledger import seed_watch_snaps_payload

        gids = [
            str(it.get("goods_id") or it.get("product_id") or "").strip()
            for it in items
            if isinstance(it, dict)
        ]
        seed_rows = seed_watch_snaps_payload(gids)
        if seed_rows and hasattr(db, "ingest_watch_goods_snaps"):
            db.ingest_watch_goods_snaps(seed_rows, overwrite_existing=False)
        if hasattr(db, "recompute_member_watch_metrics"):
            db.recompute_member_watch_metrics(user_id=int(user["id"]))
    except Exception:
        pass
    return {"message": "监控已同步", **result}


@app.delete("/api/v1/member/watchlist")
def member_watchlist_delete(body: WatchlistDeleteBody, user: dict = Depends(current_member)):
    removed = db.delete_member_watchlist(user["id"], body.goods_ids)
    return {"message": f"已移除 {removed} 项", "removed": removed}


def _member_manual_run_state_path(user_id: int) -> str:
    from cloud_deploy.cloud_api.config import get_settings

    root = get_settings().xhs_data_dir or "/opt/xhs-cloud/data"
    d = os.path.join(root, "web_bf", "member_manual_run")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = "/tmp/xhs_member_manual_run"
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"u_{int(user_id)}.json")


def _member_manual_done_today(user_id: int) -> tuple[bool, str]:
    p = _member_manual_run_state_path(user_id)
    today = datetime.now().strftime("%Y-%m-%d")
    if not os.path.isfile(p):
        return False, ""
    try:
        import json as _j

        raw = _j.loads(open(p, encoding="utf-8").read())
        d = str((raw or {}).get("date") or "")[:10]
        return (d == today), str((raw or {}).get("at") or "")
    except Exception:
        return False, ""


@app.get("/api/v1/member/watchlist/schedule-status")
def member_watchlist_schedule_status(user: dict = Depends(current_member)):
    import json as _j

    uid = int(user["id"])
    done_today, run_at = _member_manual_done_today(uid)
    enabled = True
    hhmm = "09:15"
    # 先读 worker 实际用的全局文件，再被会员 cfg 覆盖（保存时会双向同步）
    try:
        from cloud_deploy.cloud_api.config import get_settings

        gp = os.path.join(get_settings().xhs_data_dir or "/opt/xhs-cloud/data", "web_bf", "watch_schedule.json")
        if os.path.isfile(gp):
            gcfg = _j.loads(open(gp, encoding="utf-8").read())
            if isinstance(gcfg, dict):
                if "enabled" in gcfg:
                    enabled = bool(gcfg["enabled"])
                if gcfg.get("hhmm"):
                    hhmm = str(gcfg["hhmm"])[:5]
    except Exception:
        pass
    p = _member_manual_run_state_path(uid) + ".cfg.json"
    try:
        if os.path.isfile(p):
            cfg = _j.loads(open(p, encoding="utf-8").read())
            if isinstance(cfg, dict):
                if "enabled" in cfg:
                    enabled = bool(cfg["enabled"])
                if cfg.get("hhmm"):
                    hhmm = str(cfg["hhmm"])[:5]
    except Exception:
        pass
    return {
        "ok": True,
        "enabled": enabled,
        "hhmm": hhmm,
        "manual_run_done_today": done_today,
        "manual_run_at": run_at,
        "workers_cap": 3,
        "scheme": "1x3",
    }


def _sync_global_watch_schedule(cfg: dict) -> None:
    """会员页保存的 enabled/hhmm 同步到 worker 实际读取的 watch_schedule.json。"""
    import json as _j

    try:
        from cloud_deploy.cloud_api.config import get_settings

        sched_dir = os.path.join(get_settings().xhs_data_dir or "/opt/xhs-cloud/data", "web_bf")
        os.makedirs(sched_dir, exist_ok=True)
        sched_path = os.path.join(sched_dir, "watch_schedule.json")
    except Exception:
        sched_path = "/tmp/xhs_watch_schedule.json"
    cur: dict = {"enabled": True, "hhmm": "09:15", "cloud_enqueue": True}
    try:
        if os.path.isfile(sched_path):
            old = _j.loads(open(sched_path, encoding="utf-8").read())
            if isinstance(old, dict):
                cur.update(old)
    except Exception:
        pass
    if "enabled" in cfg:
        cur["enabled"] = bool(cfg.get("enabled"))
    if cfg.get("hhmm"):
        cur["hhmm"] = str(cfg.get("hhmm"))[:5]
    cur["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur["updated_from"] = "member_schedule"
    try:
        with open(sched_path, "w", encoding="utf-8") as f:
            _j.dump(cur, f, ensure_ascii=False, indent=2)
    except OSError:
        try:
            with open("/tmp/xhs_watch_schedule.json", "w", encoding="utf-8") as f:
                _j.dump(cur, f, ensure_ascii=False, indent=2)
        except OSError:
            pass


@app.post("/api/v1/member/watchlist/schedule")
async def member_watchlist_schedule_save(request: Request, user: dict = Depends(current_member)):
    import json as _j

    uid = int(user["id"])
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    p = _member_manual_run_state_path(uid) + ".cfg.json"
    cur = {"enabled": True, "hhmm": "09:15"}
    try:
        if os.path.isfile(p):
            old = _j.loads(open(p, encoding="utf-8").read())
            if isinstance(old, dict):
                cur.update(old)
    except Exception:
        pass
    if "enabled" in body:
        cur["enabled"] = bool(body["enabled"])
    if body.get("hhmm"):
        cur["hhmm"] = str(body["hhmm"])[:5]
    try:
        with open(p, "w", encoding="utf-8") as f:
            _j.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"保存失败: {e}"}, status_code=500)
    # worker 只读全局 watch_schedule.json；会员设定必须落到同一文件，否则 UI 时刻无效
    _sync_global_watch_schedule(cur)
    done_today, run_at = _member_manual_done_today(uid)
    return {
        "ok": True,
        "enabled": bool(cur.get("enabled", True)),
        "hhmm": str(cur.get("hhmm") or "09:15"),
        "manual_run_done_today": done_today,
        "manual_run_at": run_at,
    }


@app.post("/api/v1/member/watchlist/run-today")
def member_watchlist_run_today(user: dict = Depends(current_member)):
    """会员手动「立即更新今日」：每日限用 1 次，直接置顶入队 user_watch (1x3, workers<=3)。"""
    uid = int(user["id"])
    done_today, run_at = _member_manual_done_today(uid)
    if done_today:
        return JSONResponse(
            {
                "ok": False,
                "code": "MANUAL_RUN_USED_TODAY",
                "manual_run_done_today": True,
                "manual_run_at": run_at,
                "error": "当天已经使用完毕，今日定时更新已标记为已完成",
            },
            status_code=400,
        )
    from cloud_deploy.cloud_api import web_bf_store

    items = db.list_member_watchlist(uid, limit=100)
    gids = [
        str(it.get("goods_id") or "").strip()
        for it in (items or [])
        if it.get("auto_track", True) is not False and len(str(it.get("goods_id") or "").strip()) == 24
    ]
    if not gids:
        return {"ok": False, "error": "当前没有开启自动更新的监控商品"}
    res = web_bf_store.enqueue_batch(
        gids[:100],
        scheme="1x3",
        workers=3,
        rotate_every=0,
        queue_mode="user_watch",
        ttl_sec=43200,
        note=f"member_manual u={uid} n={len(gids)}",
    )
    if res.get("ok"):
        import json as _j

        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today = now_s[:10]
        p = _member_manual_run_state_path(uid)
        with open(p, "w", encoding="utf-8") as f:
            _j.dump({"date": today, "at": now_s, "n": len(gids)}, f, ensure_ascii=False)
        return {
            "ok": True,
            "enqueued_ids": len(gids),
            "due_n": len(gids),
            "workers": 3,
            "queue_mode": "user_watch",
            "manual_run_done_today": True,
            "manual_run_at": now_s,
            "batch_id": res.get("batch_id"),
        }
    return JSONResponse({"ok": False, "error": res.get("error") or "入队失败"}, status_code=400)


class WatchSnapsBody(BaseModel):
    snaps: list[dict] = Field(default_factory=list, max_length=5000)


@app.post("/api/v1/sync/watch-snaps")
def sync_watch_snaps(body: WatchSnapsBody, _: None = Depends(verify_sync_key)):
    """本机 apply 后推日销量快照；云端去重存储，供监控指标重算。"""
    if not hasattr(db, "ingest_watch_goods_snaps"):
        raise HTTPException(status_code=501, detail="当前库未实现 watch snaps")
    return db.ingest_watch_goods_snaps(body.snaps or [])


@app.post("/api/v1/ops/recompute-watch-metrics")
def ops_recompute_watch_metrics(
    user_id: int | None = None,
    _: None = Depends(verify_sync_key),
):
    """云主机定时：只对监控名单相关 snaps 做差，更新各用户可见指标。"""
    if not hasattr(db, "recompute_member_watch_metrics"):
        raise HTTPException(status_code=501, detail="当前库未实现指标重算")
    return db.recompute_member_watch_metrics(user_id=user_id)


class ComputeWatchMetricsBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list, max_length=100)


@app.post("/api/v1/ops/compute-watch-metrics")
def ops_compute_watch_metrics(
    body: ComputeWatchMetricsBody,
    _: None = Depends(verify_sync_key),
):
    """本机监控页拉云端即时指标（只读 snaps 计算）；禁止本机重算。"""
    if not hasattr(db, "compute_watch_metrics_for_ids"):
        raise HTTPException(status_code=501, detail="当前库未实现云端监控指标")
    return db.compute_watch_metrics_for_ids(body.goods_ids or [])


class WatchlistMirrorBody(BaseModel):
    user_id: int | None = None
    items: list[dict] = Field(default_factory=list, max_length=100)
    source: str = "local_ops_mirror"


@app.post("/api/v1/sync/watchlist-mirror")
def sync_watchlist_mirror(body: WatchlistMirrorBody, _: None = Depends(verify_sync_key)):
    """已废弃：监控是会员自用，禁止本机运维镜像灌名单。请走会员登录 API。"""
    raise HTTPException(
        status_code=410,
        detail="监控商品仅供登录会员自用；本机运维不得镜像名单。请用 POST /api/v1/member/watchlist",
    )


@app.post("/api/v1/member/feedback")
def member_submit_feedback(body: MemberFeedbackBody, request: Request, user: dict = Depends(current_member)):
    try:
        result = db.create_member_feedback(
            user_id=int(user["id"]),
            username=str(user.get("username") or ""),
            category=body.category.strip() or "suggestion",
            content=body.content.strip(),
            contact=(body.contact or "").strip(),
            app_version=(body.app_version or "").strip(),
            machine_id=(body.machine_id or "").strip(),
            client_ip=_client_ip(request),
        )
        return {"message": "感谢反馈，我们已收到", **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"提交失败: {e}") from e


@app.post("/api/v1/member/keyword-requests")
def member_submit_keyword_request(body: MemberKeywordRequestBody, request: Request, user: dict = Depends(current_member)):
    keywords = (body.keywords or "").strip()
    if not keywords:
        raise HTTPException(status_code=400, detail="请填写关键词")
    try:
        result = db.create_member_keyword_request(
            user_id=int(user["id"]),
            username=str(user.get("username") or ""),
            keywords=keywords,
            note=(body.note or "").strip(),
            app_version=(body.app_version or "").strip(),
            machine_id=(body.machine_id or "").strip(),
            client_ip=_client_ip(request),
        )
        return {
            "message": "关键词已提交，将纳入监控词库排队；先小范围试采，不保证出货",
            **result,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"提交失败: {e}") from e


@app.get("/api/v1/member/keyword-requests")
def member_list_my_keyword_requests(
    limit: int = 50,
    user: dict = Depends(current_member),
):
    """会员查看自己提交的搜词排队（仅本人）。"""
    try:
        items = db.list_member_keyword_requests_for_user(
            user_id=int(user["id"]),
            limit=min(max(int(limit or 50), 1), 100),
        )
        return {"ok": True, "items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取失败: {e}") from e


@app.post("/api/v1/member/custom-analysis/submit")
def member_submit_custom_analysis(
    body: CustomAnalysisSubmitBody, request: Request, user: dict = Depends(current_member)
):
    keywords = (body.keywords or "").strip()
    if not keywords:
        raise HTTPException(status_code=400, detail="请填写关键词或需求描述")
    credits = db.get_addon_credits(int(user["id"]), "custom_analysis")
    if credits <= 0:
        raise HTTPException(status_code=402, detail="无可用定制分析次数，请先购买")
    if not db.consume_addon_credit(int(user["id"]), "custom_analysis"):
        raise HTTPException(status_code=402, detail="无可用定制分析次数，请先购买")
    note = (body.note or "").strip()
    full_note = "[定制分析] " + note if note else "[定制分析]"
    try:
        result = db.create_member_keyword_request(
            user_id=int(user["id"]),
            username=str(user.get("username") or ""),
            keywords=keywords,
            note=full_note[:2000],
            app_version=(body.app_version or "").strip(),
            machine_id=(body.machine_id or "").strip(),
            client_ip=_client_ip(request),
        )
        remaining = db.get_addon_credits(int(user["id"]), "custom_analysis")
        return {
            "message": "定制分析需求已提交，已扣减 1 次额度",
            "credits_remaining": remaining,
            **result,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"提交失败: {e}") from e


@app.get("/public/trial/preview")
def public_trial_preview_page():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/public/advisor-demo", status_code=302)


@app.get("/public/trial/{file_name}")
def public_trial_static_asset(file_name: str):
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/public/advisor-demo", status_code=302)


@app.get("/public/trial")
def public_trial_redirect():
    from fastapi.responses import RedirectResponse

    return RedirectResponse(url="/public/advisor-demo", status_code=302)


_TRIAL_REPORT_GONE = {
    "detail": "表格体验包已下线，请使用 AI 选品样例",
    "migration_url": "/public/advisor-demo",
}


@app.get("/api/v1/public/trial-report/info")
def public_trial_report_info():
    raise HTTPException(status_code=410, detail=_TRIAL_REPORT_GONE)


@app.get("/api/v1/public/trial-report/download")
def public_trial_report_download():
    raise HTTPException(status_code=410, detail=_TRIAL_REPORT_GONE)


@app.get("/api/v1/public/trial-report/view/{file_name}")
def public_trial_report_view_file(file_name: str):
    raise HTTPException(status_code=410, detail=_TRIAL_REPORT_GONE)


@app.get("/public/advisor-demo", response_class=HTMLResponse)
def public_advisor_demo_shell():
    from cloud_deploy.cloud_api.advisor_demo_service import demo_shell_response

    return demo_shell_response()


@app.get("/api/v1/public/advisor-demo/info")
def public_advisor_demo_info():
    from cloud_deploy.cloud_api.advisor_demo_service import demo_info

    return demo_info()


@app.get("/api/v1/public/advisor-demo/directions")
def public_advisor_demo_directions():
    from cloud_deploy.cloud_api.advisor_demo_service import demo_directions

    return demo_directions()


@app.get("/api/v1/public/advisor-demo/view")
def public_advisor_demo_view(date: str = "", category: str = ""):
    from cloud_deploy.cloud_api.advisor_demo_service import demo_view_response

    return demo_view_response(date, category)


@app.get("/api/v1/public/advisor-demo/advice")
def public_advisor_demo_advice():
    """返回静态样例 advice.json（后 15 方向内容替换为加锁文案）。"""
    from cloud_deploy.cloud_api.advisor_demo_service import demo_advice_response

    return demo_advice_response()


@app.post("/api/v1/admin/auth-codes")
def admin_generate_codes(body: GenerateCodesBody, _: None = Depends(verify_admin_key)):
    codes = db.generate_auth_codes(
        count=body.count,
        plan_code=body.plan_code,
        duration_days=body.duration_days,
        max_activations=body.max_activations,
        note=body.note,
    )
    return {
        "codes": codes,
        "plan_code": body.plan_code,
        "duration_days": body.duration_days,
        "max_activations": body.max_activations,
    }


@app.get("/api/v1/admin/auth-codes")
def admin_list_codes(
    _: None = Depends(verify_admin_key),
    limit: int = 100,
    status: str | None = None,
):
    try:
        items = db.list_auth_codes(limit=limit, status=status or None)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    return {"items": items}


@app.post("/api/v1/admin/auth-codes/{code}/revoke")
def admin_revoke_code(code: str, _: None = Depends(verify_admin_key)):
    try:
        return db.revoke_auth_code(code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e


class AdminMemberTargetBody(BaseModel):
    user_id: int | None = None
    username: str = Field(default="", max_length=64)


@app.post("/api/v1/admin/members/kick-sessions")
def admin_kick_member_sessions(body: AdminMemberTargetBody, _: None = Depends(verify_admin_key)):
    """运维：仅踢下线（不改会员资格）。"""
    try:
        return db.admin_kick_member_sessions(
            user_id=body.user_id,
            username=(body.username or "").strip() or None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e


@app.post("/api/v1/admin/members/disable")
def admin_disable_member(body: AdminMemberTargetBody, _: None = Depends(verify_admin_key)):
    """运维：停用在期会员 + 踢会话。"""
    try:
        return db.admin_disable_member(
            user_id=body.user_id,
            username=(body.username or "").strip() or None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e


@app.get("/api/v1/admin/stats")
def admin_stats(_: None = Depends(verify_admin_key)):
    try:
        stats = db.get_admin_stats()
        archives = db.list_archives()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    pool_size = 0
    pending_backfill = 0
    pending_snapshots = 0
    if os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        try:
            from cloud_deploy.cloud_api.database_pg import _conn

            conn = _conn()
            with conn.cursor() as c:
                c.execute("SET search_path TO xhs_monitor, public")
                c.execute("SELECT COUNT(*) FROM monitor_goods WHERE monitor_status='active'")
                pool_size = c.fetchone()[0]
                c.execute(
                    "SELECT COUNT(*) FROM goods_sync_state WHERE sold_daily_backfill_done=FALSE"
                )
                pending_backfill = c.fetchone()[0]
                c.execute(
                    "SELECT COUNT(*) FROM goods_sync_state WHERE sold_snapshots_backfill_done=FALSE"
                )
                pending_snapshots = c.fetchone()[0]
            conn.close()
        except Exception:
            pass
    return {
        **stats,
        "archive_count_sync": len(archives),
        "latest_archive": archives[0] if archives else None,
        "monitor_pool_active": pool_size,
        "sold_history_pending_backfill": pending_backfill,
        "sold_snapshots_pending_backfill": pending_snapshots,
    }


@app.get("/api/v1/admin/member-feedback")
def admin_list_member_feedback(
    limit: int = 100,
    status: str | None = None,
    _: None = Depends(verify_admin_key),
):
    try:
        items = db.list_member_feedback(limit=min(max(limit, 1), 500), status=status)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    return {"items": items, "total": len(items)}


@app.patch("/api/v1/admin/member-feedback/{item_id}")
def admin_update_member_feedback(
    item_id: int,
    body: AdminFeedbackUpdateBody,
    _: None = Depends(verify_admin_key),
):
    try:
        ok = db.update_member_feedback(
            item_id,
            status=body.status,
            admin_note=body.admin_note,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在或无变更")
    return {"message": "已更新"}


@app.get("/api/v1/admin/member-keyword-requests")
def admin_list_member_keyword_requests(
    limit: int = 100,
    status: str | None = None,
    _: None = Depends(verify_admin_key),
):
    try:
        items = db.list_member_keyword_requests(limit=min(max(limit, 1), 500), status=status)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    return {"items": items, "total": len(items)}


@app.patch("/api/v1/admin/member-keyword-requests/{item_id}")
def admin_update_member_keyword_request(
    item_id: int,
    body: AdminFeedbackUpdateBody,
    _: None = Depends(verify_admin_key),
):
    try:
        ok = db.update_member_keyword_request(
            item_id,
            status=body.status,
            admin_note=body.admin_note,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"数据库未就绪: {e}") from e
    if not ok:
        raise HTTPException(status_code=404, detail="记录不存在或无变更")
    return {"message": "已更新"}


class InsightLlmConfigBody(BaseModel):
    enabled: bool | None = None
    provider: str | None = Field(default=None, max_length=32)
    base_url: str | None = Field(default=None, max_length=256)
    model: str | None = Field(default=None, max_length=64)
    api_key: str | None = Field(default=None, max_length=512)
    thinking_disabled: bool | None = None
    budget_tokens_per_day: int | None = Field(default=None, ge=1000, le=10_000_000)


@app.get("/api/v1/admin/insight-llm-config")
def admin_get_insight_llm_config(_: None = Depends(verify_admin_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="需要 PostgreSQL")
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db
        from cloud_deploy.cloud_api.insight_settings import get_public_config

        init_db()
        conn = _conn()
        try:
            return {"config": get_public_config(conn)}
        finally:
            conn.close()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"读取配置失败: {e}") from e


@app.put("/api/v1/admin/insight-llm-config")
def admin_put_insight_llm_config(body: InsightLlmConfigBody, _: None = Depends(verify_admin_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="需要 PostgreSQL")
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db
        from cloud_deploy.cloud_api.insight_settings import save_config

        init_db()
        conn = _conn()
        try:
            cfg = save_config(conn, body.model_dump(exclude_unset=True))
            return {"message": "已保存", "config": cfg}
        finally:
            conn.close()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"保存配置失败: {e}") from e


@app.post("/api/v1/admin/insight-llm-config/test")
def admin_test_insight_llm_config(_: None = Depends(verify_admin_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="需要 PostgreSQL")
    try:
        from cloud_deploy.cloud_api.database_pg import init_db
        from cloud_deploy.cloud_api.insight_settings import apply_runtime_env, describe_public, resolve_runtime_config
        from cloud_deploy.reporting.insight_llm_client import LLMError, chat_json_with_usage

        init_db()
        cfg = apply_runtime_env(resolve_runtime_config())
        if not cfg.get("api_key"):
            raise HTTPException(status_code=400, detail="未配置 API Key")
        parsed, usage = chat_json_with_usage(
            "你是助手。",
            '回复 JSON：{"ok":true,"message":"pong"}',
            temperature=0,
        )
        return {
            "ok": bool(parsed.get("ok")),
            "message": parsed.get("message") or "连接成功",
            "usage": {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "model": usage.model,
            },
            "config": describe_public(cfg),
        }
    except HTTPException:
        raise
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"测试失败: {e}") from e


# ===== 会员联系配置（微信二维码） =====
class MemberContactBody(BaseModel):
    wechat_qr_url: str = ""
    wechat_label: str = "扫码联系客服"
    contact_text: str = "开通会员 / 定制分析 / 技术支持"
    float_icon_url: str = ""


@app.get("/api/v1/public/member-contact")
def public_get_member_contact():
    """公开接口 — 未登录用户读取微信二维码配置。"""
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        return {"config": {}}
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db
        from cloud_deploy.cloud_api.member_contact_settings import get_public_config

        init_db()
        conn = _conn()
        try:
            return {"config": get_public_config(conn)}
        finally:
            conn.close()
    except Exception as e:
        return {"config": {}, "error": str(e)}


@app.get("/api/v1/admin/member-contact")
def admin_get_member_contact(_: None = Depends(verify_admin_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="需要 PostgreSQL")
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db
        from cloud_deploy.cloud_api.member_contact_settings import get_public_config

        init_db()
        conn = _conn()
        try:
            return {"config": get_public_config(conn)}
        finally:
            conn.close()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"读取配置失败: {e}") from e


@app.put("/api/v1/admin/member-contact")
def admin_put_member_contact(body: MemberContactBody, _: None = Depends(verify_admin_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="需要 PostgreSQL")
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db
        from cloud_deploy.cloud_api.member_contact_settings import save_config

        init_db()
        conn = _conn()
        try:
            cfg = save_config(conn, body.model_dump(exclude_unset=True))
            return {"message": "已保存", "config": cfg}
        finally:
            conn.close()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"保存配置失败: {e}") from e


@app.post("/api/v1/admin/member-contact/upload")
async def admin_upload_member_contact_qr(
    file: UploadFile = File(...),
    _: None = Depends(verify_admin_key),
):
    """Admin 后台上传微信二维码图片 → 保存到 assets/uploads/，返回可访问 URL。"""
    if not file.filename:
        raise HTTPException(status_code=400, detail="缺少上传文件")
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="图片超过 5MB 限制")
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        raise HTTPException(status_code=400, detail="仅支持 png/jpg/jpeg/gif/webp 格式")
    uploads_dir = os.path.join(_ASSETS, "uploads")
    os.makedirs(uploads_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    short_ext = ext.lstrip(".") or "png"
    filename = f"wechat_qr_{ts}.{short_ext}"
    save_path = os.path.join(uploads_dir, filename)
    with open(save_path, "wb") as f:
        f.write(raw)
    url = f"/assets/uploads/{filename}"
    return {"url": url, "filename": filename, "size": len(raw)}


# ========== A/B 测试指标 API ==========

class AbTestScoreBody(BaseModel):
    test_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    ranking_key: str = Field(..., min_length=1, max_length=128)
    mode: str = Field(..., pattern=r"^[AB]$")
    accuracy_score: int | None = Field(default=None, ge=1, le=5)
    insight_score: int | None = Field(default=None, ge=1, le=5)
    hallucination: int | None = Field(default=None, ge=0, le=1)


@app.get("/api/v1/admin/ab-test/metrics")
def admin_ab_test_metrics(
    date_from: str | None = None,
    date_to: str | None = None,
    ranking_key: str | None = None,
    mode: str | None = None,
    limit: int = 1000,
    _: None = Depends(verify_admin_key),
):
    """查询 A/B 测试指标（明细）。"""
    try:
        from cloud_deploy.rank_engine.ab_test import list_metrics

        items = list_metrics(
            date_from=date_from,
            date_to=date_to,
            ranking_key=ranking_key,
            mode=mode,
            limit=limit,
        )
        return {"items": items, "count": len(items)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查询指标失败: {e}") from e


@app.get("/api/v1/admin/ab-test/aggregate")
def admin_ab_test_aggregate(
    date_from: str | None = None,
    date_to: str | None = None,
    _: None = Depends(verify_admin_key),
):
    """A/B 测试聚合指标（按日 + 总计）。"""
    try:
        from cloud_deploy.rank_engine.ab_test import aggregate_daily, aggregate_total

        return {
            "daily": aggregate_daily(date_from=date_from, date_to=date_to),
            "total": aggregate_total(date_from=date_from, date_to=date_to),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"聚合指标失败: {e}") from e


@app.get("/api/v1/admin/ab-test/dates")
def admin_ab_test_dates(_: None = Depends(verify_admin_key)):
    """列出有 A/B 测试数据的日期（下拉选择用）。"""
    try:
        from cloud_deploy.rank_engine.ab_test import list_test_dates

        return {"dates": list_test_dates(limit=60)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"列日期失败: {e}") from e


@app.put("/api/v1/admin/ab-test/score")
def admin_ab_test_score(body: AbTestScoreBody, _: None = Depends(verify_admin_key)):
    """人工评分录入（准确率/洞察/幻觉标记）。"""
    try:
        from cloud_deploy.rank_engine.ab_test import update_quality_score

        affected = update_quality_score(
            test_date=body.test_date,
            ranking_key=body.ranking_key,
            mode=body.mode,
            accuracy_score=body.accuracy_score,
            insight_score=body.insight_score,
            hallucination=body.hallucination,
        )
        return {"affected": affected, "message": "已更新" if affected else "未找到记录"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"评分录入失败: {e}") from e


@app.get("/api/v1/admin/ab-test/report")
def admin_ab_test_report(
    report_date: str,
    mode: str = "A",
    _: None = Depends(verify_admin_key),
):
    """读取指定日期 + 模式的 advice.json（用于 admin 并排预览 A/B 报告）。"""
    import re as _re

    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", report_date):
        raise HTTPException(status_code=400, detail="report_date 格式应为 YYYY-MM-DD")
    if mode not in ("A", "B"):
        raise HTTPException(status_code=400, detail="mode 必须是 A 或 B")
    cloud_root = os.environ.get("XHS_CLOUD_ROOT", "/opt/xhs-cloud")
    advice_path = os.path.join(
        cloud_root, "data", "advisor_published", report_date, f"mode_{mode.lower()}", "advice.json"
    )
    if not os.path.isfile(advice_path):
        raise HTTPException(status_code=404, detail=f"未找到报告: {advice_path}")
    try:
        with open(advice_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取报告失败: {e}") from e


@app.get("/api/v1/sync/status")
def sync_status(_: None = Depends(verify_sync_key)):
    from cloud_deploy.reporting.constants import ARCHIVE_DAILY, ARCHIVE_MONTHLY, ARCHIVE_WEEKLY

    daily_archives = db.list_archives(archive_type=ARCHIVE_DAILY)
    weekly_archives = db.list_archives(archive_type=ARCHIVE_WEEKLY)
    monthly_archives = db.list_archives(archive_type=ARCHIVE_MONTHLY)
    archives = daily_archives
    pool_size = 0
    pending_backfill = 0
    pending_snapshots = 0
    if os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        try:
            from cloud_deploy.cloud_api.database_pg import _conn

            conn = _conn()
            with conn.cursor() as c:
                c.execute("SET search_path TO xhs_monitor, public")
                c.execute("SELECT COUNT(*) FROM monitor_goods WHERE monitor_status='active'")
                pool_size = c.fetchone()[0]
                c.execute(
                    "SELECT COUNT(*) FROM goods_sync_state WHERE sold_daily_backfill_done=FALSE"
                )
                pending_backfill = c.fetchone()[0]
                c.execute(
                    "SELECT COUNT(*) FROM goods_sync_state WHERE sold_snapshots_backfill_done=FALSE"
                )
                pending_snapshots = c.fetchone()[0]
            conn.close()
        except Exception:
            pass
    return {
        "archive_count": len(archives),
        "latest": daily_archives[0] if daily_archives else None,
        "library": {
            "daily": daily_archives[:5],
            "weekly": weekly_archives[:5],
            "monthly": monthly_archives[:5],
        },
        "latest_weekly": weekly_archives[0] if weekly_archives else None,
        "latest_monthly": monthly_archives[0] if monthly_archives else None,
        "monitor_pool_active": pool_size,
        "sold_history_pending_backfill": pending_backfill,
        "sold_snapshots_pending_backfill": pending_snapshots,
    }


@app.post("/api/v1/sync/trigger-period-report")
def sync_trigger_period_report(body: PeriodReportTriggerBody, _: None = Depends(verify_sync_key)):
    """本地编排触发云端周报/月报（PG 聚合 → 同日报 HTML 模板 → zip 登记）。"""
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.scripts.cloud_period_report import generate_period_report

    try:
        result = generate_period_report(body.scope, body.end_date)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    latest = result.get("report_date") or result.get("end_date") or ""
    return {
        "ok": True,
        "scope": body.scope,
        "report_date": latest,
        "row_count": result.get("row_count"),
        "file_name": result.get("file_name"),
        "output_dir": result.get("output_dir"),
        "archive_type": result.get("archive_type"),
    }


@app.post("/api/v1/sync/daily-report")
def sync_daily_report(body: DailyReportSyncBody, _: None = Depends(verify_sync_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.sync_service import apply_daily_report

    init_db()
    conn = _conn()
    try:
        return apply_daily_report(conn, body.report_date, body.meta, body.items, source=body.source)
    finally:
        conn.close()


@app.post("/api/v1/sync/report-upload")
async def sync_report_upload(
    request: Request,
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """方案 B：本地 zip → ingest → 会员/ProductAnalyzer 可下载。

    - 默认拒绝（防误推全量日报）。
    - 全量数据包：请求头 X-Upload-Full-Pack=1 放行（Sync-Key 已校验）。
    - 紧急全开：XHS_REPORT_UPLOAD_DISABLED=0。
    """
    full_pack = (request.headers.get("X-Upload-Full-Pack") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    disabled = os.environ.get("XHS_REPORT_UPLOAD_DISABLED", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    if disabled and not full_pack:
        raise HTTPException(
            status_code=403,
            detail="选品报告上传已关闭；全量数据包请带 X-Upload-Full-Pack=1，或设 XHS_REPORT_UPLOAD_DISABLED=0",
        )
    from cloud_deploy.cloud_api.ingest_guard import ingest_force_enabled

    if not file.filename:
        raise HTTPException(status_code=400, detail="缺少上传文件")
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    default_max = "400" if full_pack else "200"
    max_mb = int(os.environ.get("XHS_REPORT_UPLOAD_MAX_MB", default_max) or default_max)
    if len(raw) > max_mb * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"文件超过 {max_mb}MB 限制")
    force = ingest_force_enabled(header_value=request.headers.get("X-Upload-Force", "")) or full_pack
    try:
        from cloud_deploy.cloud_api.report_upload_service import ingest_report_upload_bytes

        result = ingest_report_upload_bytes(raw, filename=file.filename or "report.zip", force=force)
        if isinstance(result, dict):
            result["full_pack"] = full_pack
        return result
    except zipfile.BadZipFile as e:
        raise HTTPException(status_code=400, detail=f"无效 zip: {e}") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ingest 失败: {e}") from e


def _psyche_board_password() -> str:
    return (
        os.environ.get("XHS_PSYCHE_BOARD_PASSWORD")
        or os.environ.get("XHS_PRIVATE_BOARD_PASSWORD")
        or "psyche2026"
    ).strip()


def _psyche_board_token(password: str = "") -> str:
    import hashlib

    raw = (password or _psyche_board_password()).strip()
    return hashlib.sha256(f"xhs-psyche-board|{raw}".encode("utf-8")).hexdigest()


def _psyche_boards_root() -> str:
    s = get_settings()
    return os.path.join(s.xhs_data_dir, "psyche_boards")


def _psyche_cookie_ok(request: Request) -> bool:
    import hmac

    got = request.cookies.get("psyche_board_auth") or ""
    return bool(got) and hmac.compare_digest(got, _psyche_board_token())


try:
    from cloud_deploy.cloud_api.psyche_intel_api import register_psyche_intel_routes

    register_psyche_intel_routes(
        app,
        get_settings=get_settings,
        cookie_ok=_psyche_cookie_ok,
        board_token=_psyche_board_token,
        board_password=_psyche_board_password,
    )
except Exception:
    pass


@app.post("/api/v1/sync/psyche-board-upload")
async def sync_psyche_board_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """接收测评私密选品看板 zip，解压到 data/psyche_boards/{date}/。"""
    import hashlib
    import shutil
    import tempfile

    from cloud_deploy.reporting.constants import ARCHIVE_PSYCHE_BOARD

    filename = os.path.basename(file.filename or "psyche-board.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-psyche-board-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)

        extract_root = os.path.join(tmp_dir, "extract")
        os.makedirs(extract_root, exist_ok=True)
        from cloud_deploy.cloud_api.zip_safe import safe_extractall

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                safe_extractall(zf, extract_root)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        report_dir = ""
        for root, _dirs, files in os.walk(extract_root):
            if "index.html" in files and "psyche_board.json" in files and "data.js" in files:
                report_dir = root
                break
        if not report_dir:
            raise HTTPException(status_code=400, detail="zip 内未找到测评看板目录")

        marker_path = os.path.join(report_dir, "psyche_board.json")
        with open(marker_path, encoding="utf-8") as f:
            marker = json.load(f)
        report_date = str(marker.get("report_date") or marker.get("scan_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")

        boards_root = _psyche_boards_root()
        dest_live = os.path.join(boards_root, report_date)
        os.makedirs(boards_root, exist_ok=True)
        if os.path.isdir(dest_live):
            shutil.rmtree(dest_live)
        shutil.copytree(report_dir, dest_live)

        latest = os.path.join(boards_root, "latest")
        if os.path.isdir(latest):
            shutil.rmtree(latest)
        shutil.copytree(dest_live, latest)

        archive_dir = get_settings().xhs_report_archive_dir
        os.makedirs(archive_dir, exist_ok=True)
        dest_zip = os.path.join(archive_dir, f"psyche_board_{report_date.replace('-', '')}.zip")
        shutil.copy2(zip_path, dest_zip)
        h = hashlib.sha256()
        with open(dest_zip, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)

        db.init_db()
        row_count = int(marker.get("psyche_goods") or 0)
        db.upsert_report_archive(
            report_date=report_date,
            archive_type=ARCHIVE_PSYCHE_BOARD,
            storage_path=dest_zip,
            file_name=os.path.basename(dest_zip),
            file_size=int(os.path.getsize(dest_zip)),
            sha256=h.hexdigest(),
            row_count=row_count,
            meta={
                "report_kind": "psyche_select_board",
                "private": True,
                "view_path": "/psyche/",
                **marker,
            },
        )
        return {
            "ok": True,
            "report_date": report_date,
            "archive_type": ARCHIVE_PSYCHE_BOARD,
            "view_url": "/psyche/",
            "live_dir": dest_live,
            "row_count": row_count,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------- 闲鱼选品云端人工审核（本地 OCR 通过后推送） ----------

def _listing_review_password() -> str:
    """审核台口令：仅认独立环境变量，禁止回落 admin / psyche 口令。"""
    return (os.environ.get("XHS_LISTING_REVIEW_PASSWORD") or "").strip()


def _listing_cookie_token(password: str = "") -> str:
    raw = (password or _listing_review_password()).strip()
    if not raw:
        return ""
    pepper = (get_settings().xhs_cloud_jwt_secret or "listing").strip()
    return hashlib.sha256(f"xhs-listing-review|{pepper}|{raw}".encode("utf-8")).hexdigest()


def _listing_cookie_ok(request: Request) -> bool:
    pw = _listing_review_password()
    if not pw:
        return False
    got = (request.cookies.get("xhs_listing_review") or "").strip()
    if not got:
        return False
    expect = _listing_cookie_token(pw)
    return bool(expect) and hmac.compare_digest(got, expect)


@app.post("/api/v1/sync/listing-review-upload")
async def sync_listing_review_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """接收本地 OCR 通过批次 zip（内含 ledger_slice.json）。"""
    import shutil
    import tempfile
    import zipfile

    from cloud_deploy.cloud_api import listing_review_store as lrs

    filename = os.path.basename(file.filename or "listing-review.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-listing-review-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        extract_root = os.path.join(tmp_dir, "extract")
        os.makedirs(extract_root, exist_ok=True)
        from cloud_deploy.cloud_api.zip_safe import safe_extractall

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                safe_extractall(zf, extract_root)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        slice_path = ""
        for root, _dirs, files in os.walk(extract_root):
            if "ledger_slice.json" in files:
                slice_path = os.path.join(root, "ledger_slice.json")
                break
        if not slice_path:
            raise HTTPException(status_code=400, detail="zip 内未找到 ledger_slice.json")

        with open(slice_path, encoding="utf-8") as f:
            slice_data = json.load(f)
        if not isinstance(slice_data, dict):
            raise HTTPException(status_code=400, detail="ledger_slice.json 格式错误")

        os.makedirs(lrs._root(), exist_ok=True)
        arch = os.path.join(
            lrs._root(),
            f"upload_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip",
        )
        shutil.copy2(zip_path, arch)

        result = lrs.merge_upload_slice(slice_data)
        result["archive"] = os.path.basename(arch)
        result["view_url"] = "/listing-review/"
        return result
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/api/v1/sync/listing-review-pull")
def sync_listing_review_pull(_: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return lrs.export_decisions()


@app.get("/api/v1/sync/listing-queue")
def sync_listing_queue(
    limit: int = 50,
    batch_no: int | None = None,
    _: None = Depends(verify_sync_key),
):
    """上架 worker：查看人工 keep 且可领的队列。"""
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return lrs.list_ready_for_listing(limit=limit, batch_no=batch_no)


class ListingClaimBody(BaseModel):
    worker_id: str = "worker"
    item_ids: list[str] = Field(default_factory=list)
    limit: int = 10
    ttl_sec: int = 1800


@app.post("/api/v1/sync/listing-claim")
def sync_listing_claim(body: ListingClaimBody, _: None = Depends(verify_sync_key)):
    """上架 worker：原子领任务。"""
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return lrs.claim_for_listing(
        worker_id=body.worker_id,
        item_ids=body.item_ids or None,
        limit=body.limit,
        ttl_sec=body.ttl_sec,
    )


class ListingResultBody(BaseModel):
    item_id: str
    worker_id: str = ""
    xianyu_item_id: str = ""
    ok: bool = True
    error: str = ""


@app.post("/api/v1/sync/listing-result")
def sync_listing_result(body: ListingResultBody, _: None = Depends(verify_sync_key)):
    """上架 worker：回写成功/失败。"""
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return lrs.mark_listed(
        item_id=body.item_id,
        worker_id=body.worker_id,
        xianyu_item_id=body.xianyu_item_id,
        ok=body.ok,
        error=body.error,
    )


# ---- Web 回填三机分布式（领单 + zip 回填）----


class WebBfEnqueueBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list)
    batch_id: str = ""
    scheme: str = "1x3"
    workers: int = 3
    rotate_every: int = 0
    queue_mode: str = "mixed"
    ttl_sec: int = 43200  # 大批 2 万条默认 12h
    note: str = ""


class WebBfClaimBody(BaseModel):
    worker_id: str = "worker"
    batch_id: str = ""
    ttl_sec: int | None = None
    resume: bool = False
    # 空=兼容旧行为任意 pending；云节点建议 ["user_watch","hot_tail"]；Mac 建议 ["board_refresh"]
    prefer_modes: list[str] = Field(default_factory=list)


class WebBfHeartbeatBody(BaseModel):
    worker_id: str = "worker"
    batch_id: str
    done: int = 0
    total: int = 0


class WebBfResumeBody(BaseModel):
    worker_id: str = "worker"
    batch_id: str = ""


class WebBfAckBody(BaseModel):
    result_id: str
    ok: bool = True
    note: str = ""


class PrioritySkuListBody(BaseModel):
    list_name: str = "hot_note_skus"
    goods_ids: list[str] = Field(default_factory=list)


class WebBfRequeueBody(BaseModel):
    batch_id: str = ""
    force_all: bool = False


class WebBfReopenBody(BaseModel):
    batch_id: str
    to_pending: bool = True


class WebBfDropPendingBody(BaseModel):
    reason: str = "drop_pending"
    keep_claimed: bool = True


class WebBfLapSeedBody(BaseModel):
    goods_ids: list[str] = Field(default_factory=list)
    lap_id: str = ""
    replace: bool = True
    append: bool = False
    final: bool = True
    chunk: int = 20000
    scheme: str = "1x3"
    workers: int = 3
    queue_mode: str = "board_refresh"
    ttl_sec: int = 43200
    note: str = ""


class PipelineEventBody(BaseModel):
    node: str
    machine_id: str = "unknown"
    status: str = "running"
    detail: dict = Field(default_factory=dict)
    day: str = ""
    role: str = ""


class MacAuditReportBody(BaseModel):
    """Mac Cursor 完整复核回传（可含 checks 表 / markdown）。"""

    hostname: str = ""
    worker_id: str = ""
    all_green: bool | None = None
    prefer_modes: str = ""
    summary: str = ""
    checks: list = Field(default_factory=list)
    markdown: str = ""
    claim_once: dict = Field(default_factory=dict)
    extra: dict = Field(default_factory=dict)
    status: str = "done"


@app.get("/api/v1/sync/web-bf-worker-profile")
def sync_web_bf_worker_profile(_: None = Depends(verify_sync_key)):
    """Mac 从机拉取备份库 PG 等环境（不下发落地页；云机维护 worker_profile.json）。"""
    from cloud_deploy.cloud_api import web_bf_worker_profile as prof

    data = prof.load_worker_profile()
    if not data.get("ok"):
        raise HTTPException(status_code=503, detail=data)
    return data


@app.get("/api/v1/sync/web-bf-status")
@app.get("/api/v1/sync/web-bf-queue")
def sync_web_bf_status(_: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.status_summary()


@app.post("/api/v1/sync/pipeline-event")
def sync_pipeline_event(body: PipelineEventBody, _: None = Depends(verify_sync_key)):
    """中控打点：日节点 / 机器心跳（不写热库）。"""
    try:
        from cloud_deploy.cloud_api import pipeline_ops_store as pops

        return pops.record_event(
            node=body.node,
            machine_id=body.machine_id or "unknown",
            status=body.status or "running",
            detail=dict(body.detail or {}),
            day=body.day or "",
            role=body.role or "",
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"pipeline_event:{e}") from e


@app.post("/api/v1/sync/mac-audit-report")
def sync_mac_audit_report(body: MacAuditReportBody, _: None = Depends(verify_sync_key)):
    """Mac Cursor 复核整包上报 → pipeline_ops/mac_audit_latest.json + 日账本打点。"""
    try:
        from cloud_deploy.cloud_api import pipeline_ops_store as pops

        mid = (body.worker_id or body.hostname or "mac").strip()[:80] or "mac"
        detail = {
            "hostname": (body.hostname or "")[:120],
            "prefer_modes": (body.prefer_modes or "")[:200],
            "all_green": body.all_green,
            "summary": (body.summary or "")[:2000],
            "checks": list(body.checks or [])[:40],
            "markdown": (body.markdown or "")[:12000],
            "claim_once": dict(body.claim_once or {}),
            "extra": dict(body.extra or {}),
        }
        saved = pops.save_mac_audit(
            {
                "machine_id": mid,
                "role": "mac",
                "status": (body.status or "done").strip().lower() or "done",
                **detail,
            }
        )
        ev = pops.record_event(
            node="mac_cursor_audit",
            machine_id=mid,
            status="done" if body.all_green is not False else "error",
            detail={
                "hostname": detail["hostname"],
                "prefer_modes": detail["prefer_modes"],
                "all_green": detail["all_green"],
                "summary": (detail["summary"] or "")[:240],
                "checks_n": len(detail["checks"]),
            },
            role="mac",
        )
        return {"ok": True, "saved": saved, "event": ev}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"mac_audit_report:{e}") from e


@app.get("/api/v1/sync/mac-audit-latest")
def sync_mac_audit_latest(_: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import pipeline_ops_store as pops

    return pops.load_mac_audit()


@app.get("/web-bf/mac-audit-latest")
@app.get("/web-bf/mac-audit-latest.json")
def web_bf_mac_audit_latest_public():
    """落地页公开读最新 Mac 复核（无 Key；报告内不得含口令）。"""
    from cloud_deploy.cloud_api import pipeline_ops_store as pops

    return pops.load_mac_audit()


@app.get("/api/v1/sync/pipeline-day")
def sync_pipeline_day(
    day: str = "",
    _: None = Depends(verify_sync_key),
):
    """中控日账本 + 队列/清单摘要 + 告警。"""
    try:
        from cloud_deploy.cloud_api import pipeline_ops_store as pops

        return pops.day_snapshot(day or None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"pipeline_day:{e}") from e


@app.post("/api/v1/sync/pipeline-ops-refresh")
def sync_pipeline_ops_refresh(
    day: str = "",
    _: None = Depends(verify_sync_key),
):
    """重算告警写回日账本（云轻量调度）。"""
    try:
        from cloud_deploy.cloud_api import pipeline_ops_store as pops

        return pops.refresh_alerts_only(day or None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"pipeline_refresh:{e}") from e


@app.get("/api/v1/sync/web-bf-inflight-ids")
def sync_web_bf_inflight_ids(_: None = Depends(verify_sync_key)):
    """pending+claimed 在途 goods_id，供本机一次填满剩余队列时去重。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.inflight_goods_ids()


@app.get("/api/v1/sync/web-bf-lap-status")
def sync_web_bf_lap_status(_: None = Depends(verify_sync_key)):
    """全量盯梢圈进度（池 cursor / 是否采完）。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.lap_status()


@app.post("/api/v1/sync/web-bf-lap-seed")
def sync_web_bf_lap_seed(body: WebBfLapSeedBody, _: None = Depends(verify_sync_key)):
    """本机一次（可分卷）上传 keep 全量 ID；claim 时空队列自切批。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.seed_lap_pool(
        body.goods_ids,
        lap_id=body.lap_id or "",
        replace=bool(body.replace),
        append=bool(body.append),
        final=bool(body.final),
        chunk=int(body.chunk or 20000),
        scheme=body.scheme,
        workers=body.workers,
        queue_mode=body.queue_mode,
        ttl_sec=body.ttl_sec,
        note=body.note,
    )


@app.post("/api/v1/sync/web-bf-enqueue")
def sync_web_bf_enqueue(body: WebBfEnqueueBody, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.enqueue_batch(
        body.goods_ids,
        batch_id=body.batch_id or None,
        scheme=body.scheme,
        workers=body.workers,
        rotate_every=body.rotate_every,
        queue_mode=body.queue_mode,
        ttl_sec=body.ttl_sec,
        note=body.note,
    )


@app.post("/api/v1/sync/web-bf-claim")
def sync_web_bf_claim(body: WebBfClaimBody, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.claim_batch(
        body.worker_id,
        batch_id=body.batch_id or None,
        ttl_sec=body.ttl_sec,
        resume=bool(body.resume),
        prefer_modes=list(body.prefer_modes or []),
    )


@app.post("/api/v1/sync/web-bf-resume")
def sync_web_bf_resume(body: WebBfResumeBody, _: None = Depends(verify_sync_key)):
    """同 worker 已 claimed 批再下发 goods_ids（杀进程丢内存后续采）。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.resume_claimed_batch(
        body.worker_id,
        batch_id=body.batch_id or "",
    )


@app.post("/api/v1/sync/web-bf-heartbeat")
def sync_web_bf_heartbeat(body: WebBfHeartbeatBody, _: None = Depends(verify_sync_key)):
    """从机采集中心跳续租：大批次以「采完上传」结案，不靠开跑钟点死掐。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.heartbeat_batch(
        body.worker_id,
        batch_id=body.batch_id,
        done=int(body.done or 0),
        total=int(body.total or 0),
    )


@app.post("/api/v1/sync/web-bf-requeue")
def sync_web_bf_requeue(body: WebBfRequeueBody, _: None = Depends(verify_sync_key)):
    """卡住的 claimed → pending（TTL 兜底或 force_all）。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.requeue_claimed(
        batch_id=body.batch_id or None,
        force_all=bool(body.force_all),
    )


@app.post("/api/v1/sync/web-bf-reopen")
def sync_web_bf_reopen(body: WebBfReopenBody, _: None = Depends(verify_sync_key)):
    """误标 done / 全失败结案的批：保留 goods_ids 重开为 pending。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.reopen_batch(body.batch_id, to_pending=bool(body.to_pending))


@app.post("/api/v1/sync/web-bf-drop-pending")
def sync_web_bf_drop_pending(
    body: WebBfDropPendingBody, _: None = Depends(verify_sync_key)
):
    """丢掉未领取的 pending 批（默认保留 claimed）。纠偏误投日刷批时用。"""
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.drop_pending_batches(
        reason=str(body.reason or "drop_pending"),
        keep_claimed=bool(body.keep_claimed),
    )


@app.post("/api/v1/sync/web-bf-result-upload")
async def sync_web_bf_result_upload(
    file: UploadFile = File(...),
    worker_id: str = "",
    _: None = Depends(verify_sync_key),
):
    """从机上传结果 zip（manifest.json + rows.jsonl）。"""
    import shutil
    import tempfile

    from cloud_deploy.cloud_api import web_bf_store as wbf

    filename = os.path.basename(file.filename or "web-bf-result.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-web-bf-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        with open(zip_path, "rb") as f:
            raw = f.read()
        result = wbf.save_result_zip(
            raw, filename=filename, worker_id=worker_id or ""
        )
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=result.get("error") or "upload_failed")
        return result
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@app.get("/api/v1/sync/web-bf-result-list")
def sync_web_bf_result_list(
    status: str = "pending",
    limit: int = 50,
    worker_id: str = "",
    newest_first: bool = True,
    _: None = Depends(verify_sync_key),
):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.list_results(
        status=status,
        limit=limit,
        worker_id=worker_id,
        newest_first=newest_first,
    )


@app.get("/api/v1/sync/web-bf-result-pull")
def sync_web_bf_result_pull(result_id: str, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    path = wbf.result_zip_path(result_id)
    if not path:
        raise HTTPException(status_code=404, detail="result_not_found")
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"{result_id}.zip",
    )


@app.post("/api/v1/sync/web-bf-result-ack")
def sync_web_bf_result_ack(body: WebBfAckBody, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api import web_bf_store as wbf

    return wbf.ack_result(body.result_id, ok=body.ok, note=body.note)


@app.post("/api/v1/sync/priority-sku-list")
async def sync_priority_sku_list_post(
    request: Request,
    _: None = Depends(verify_sync_key),
):
    """Windows 推重点清单；Body 支持 JSON 或纯文本（每行一个 goods_id）。"""
    from cloud_deploy.cloud_api import priority_list_store as pls

    ct = (request.headers.get("content-type") or "").lower()
    list_name = (request.query_params.get("list_name") or "").strip()
    try:
        if "application/json" in ct:
            raw = await request.json()
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail="json_body_must_be_object")
            name = str(raw.get("list_name") or list_name or "hot_note_skus").strip()
            ids = raw.get("goods_ids") or []
            if not isinstance(ids, list):
                raise HTTPException(status_code=400, detail="goods_ids_must_be_array")
            return pls.save_list(name, [str(x) for x in ids])
        text = (await request.body()).decode("utf-8", errors="replace")
        name = list_name or "hot_note_skus"
        return pls.save_list(name, pls.parse_goods_ids(text))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/api/v1/sync/priority-sku-list")
def sync_priority_sku_list_get(
    request: Request,
    list_name: str = "hot_note_skus",
    format: str = "",
    _: None = Depends(verify_sync_key),
):
    """Mac 拉清单；支持 If-None-Match / ETag（sha256）。"""
    from cloud_deploy.cloud_api import priority_list_store as pls

    try:
        data = pls.get_list_meta(list_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if not data.get("ok"):
        raise HTTPException(status_code=404, detail=data.get("error") or "not_found")

    etag = str(data.get("etag") or "").strip()
    inm = (request.headers.get("if-none-match") or "").strip()
    if etag and inm and inm == etag:
        return Response(status_code=304)

    if str(format or "").strip().lower() in ("txt", "text", "plain"):
        resp = PlainTextResponse(
            str(data.get("text") or ""),
            media_type="text/plain; charset=utf-8",
        )
        if etag:
            resp.headers["ETag"] = etag
        return resp

    body = {k: v for k, v in data.items() if k not in ("text", "etag")}
    resp = Response(
        content=json.dumps(body, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
    )
    if etag:
        resp.headers["ETag"] = etag
    return resp


def _web_bf_worker_asset(*parts: str) -> str:
    return os.path.join(_ASSETS, "web_bf_worker", *parts)


@app.get("/web-bf/worker", response_class=HTMLResponse)
@app.get("/web-bf/worker/", response_class=HTMLResponse)
def web_bf_worker_land():
    """从机落地页：下包 + Cursor Prompt 深链（无密钥）。"""
    path = _web_bf_worker_asset("index.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="worker_land_missing")
    return FileResponse(path, media_type="text/html; charset=utf-8")


@app.get("/web-bf/ops", response_class=HTMLResponse)
@app.get("/web-bf/ops/", response_class=HTMLResponse)
def web_bf_ops_land(day: str = ""):
    """采集中控只读页：服务端注入当日摘要（无密钥、无 goods_id）。"""
    path = _web_bf_worker_asset("ops.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="ops_land_missing")
    try:
        with open(path, encoding="utf-8") as f:
            html = f.read()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ops_read:{e}") from e
    try:
        from cloud_deploy.cloud_api import pipeline_ops_store as pops

        snap = pops.day_snapshot(day or None)
    except Exception as e:
        snap = {"ok": False, "error": str(e)[:300], "nodes": [], "machines": [], "alerts": [], "queue": {}, "lists": {}, "events": []}
    payload = json.dumps(snap, ensure_ascii=False, default=str)
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e")
    html = html.replace("__PIPELINE_DAY_JSON__", payload)
    return HTMLResponse(html)


@app.head("/web-bf/worker")
@app.head("/web-bf/worker/")
def web_bf_worker_land_head():
    """health / curl -I 验收用（与 GET 同存在性）。"""
    path = _web_bf_worker_asset("index.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="worker_land_missing")
    return Response(status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})


@app.get("/web-bf/worker-pack.zip")
def web_bf_worker_pack_zip():
    """公开下载从机薄包（仅 HANDOFF/env 模板/脚本，无 Sync-Key/Cookie）。"""
    path = _web_bf_worker_asset("pack.zip")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="worker_pack_missing")
    return FileResponse(
        path,
        media_type="application/zip",
        filename="web_bf_worker_pack.zip",
    )


@app.get("/web-bf/worker-pack-full.zip")
def web_bf_worker_pack_full_zip():
    """公开下载从机全量可采包（采集脚本子集 + 跨平台挂机；仍无 Sync-Key/Cookie）。"""
    path = _web_bf_worker_asset("pack_full.zip")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="worker_pack_full_missing")
    return FileResponse(
        path,
        media_type="application/zip",
        filename="web_bf_worker_pack_full.zip",
    )


@app.get("/api/v1/sync/web-bf-worker-meta")
def sync_web_bf_worker_meta(_: None = Depends(verify_sync_key)):
    """主电脑查看从机落地资源是否齐（需 Sync-Key）。"""
    land = _web_bf_worker_asset("index.html")
    pack = _web_bf_worker_asset("pack.zip")
    pack_full = _web_bf_worker_asset("pack_full.zip")
    deeplink = _web_bf_worker_asset("prompt_deeplink.txt")
    link = ""
    if os.path.isfile(deeplink):
        try:
            with open(deeplink, encoding="utf-8") as f:
                link = (f.read() or "").strip().splitlines()[0] if True else ""
        except Exception:
            link = ""
    return {
        "ok": True,
        "land_url": "/web-bf/worker",
        "pack_url": "/web-bf/worker-pack.zip",
        "pack_full_url": "/web-bf/worker-pack-full.zip",
        "land_ok": os.path.isfile(land),
        "pack_ok": os.path.isfile(pack),
        "pack_full_ok": os.path.isfile(pack_full),
        "pack_bytes": os.path.getsize(pack) if os.path.isfile(pack) else 0,
        "pack_full_bytes": os.path.getsize(pack_full) if os.path.isfile(pack_full) else 0,
        "deeplink_chars": len(link),
        "deeplink_preview": (link[:96] + "…") if len(link) > 96 else link,
    }


def _agent_task_password() -> str:
    return (
        os.environ.get("XHS_AGENT_TASK_PASSWORD")
        or os.environ.get("XHS_LISTING_REVIEW_PASSWORD")
        or os.environ.get("XHS_PSYCHE_BOARD_PASSWORD")
        or get_settings().xhs_cloud_admin_pass
        or ""
    )


def _agent_task_cookie_ok(request: Request) -> bool:
    pw = _agent_task_password()
    if not pw:
        return False
    return request.cookies.get("xhs_agent_task") == pw


class AgentTaskSubmitBody(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=20000)
    target_device_id: str = Field(default="", max_length=80)
    target_label: str = Field(default="", max_length=64)


class AgentTaskClaimBody(BaseModel):
    worker_id: str = "cursor-worker"
    limit: int = 1
    ttl_sec: int = 3600


class AgentTaskResultBody(BaseModel):
    task_id: str
    worker_id: str = ""
    ok: bool = True
    result: str = ""
    error: str = ""


class AgentTaskWorkerStatusBody(BaseModel):
    phase: str = "idle"
    worker_id: str = ""
    task_id: str = ""
    hint: str = ""
    message: str = ""
    chain: int = 0
    detail: str = ""
    device_label: str = ""
    hostname: str = ""
    phone_action: str = ""


@app.post("/api/v1/agent-task/submit")
def agent_task_submit(body: AgentTaskSubmitBody, request: Request):
    """手机页提交任务（cookie 鉴权）；可指定 target_device_id。"""
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    try:
        from cloud_deploy.cloud_api import agent_task_store as ats

        out = ats.submit(
            body.prompt,
            source="web",
            target_device_id=body.target_device_id,
            target_label=body.target_label,
        )
    except HTTPException:
        raise
    except Exception as e:
        # 必须 JSON detail，避免 nginx/CF 泛成「500 Internal Server Error」白页
        raise HTTPException(
            status_code=500,
            detail=f"提交写队列失败: {type(e).__name__}: {e}",
        ) from e
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=out.get("error") or "submit failed")
    return out


@app.get("/api/v1/agent-task/list")
def agent_task_list(request: Request, limit: int = 30):
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    from cloud_deploy.cloud_api import agent_task_store as ats

    return {"ok": True, "tasks": ats.list_tasks(limit=limit)}


@app.get("/api/v1/agent-task/devices")
def agent_task_devices(request: Request):
    """手机遥控页：在线/离线设备列表，用于指定发单。"""
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    from cloud_deploy.cloud_api import agent_task_store as ats

    return ats.list_devices()


@app.get("/api/v1/agent-task/worker-status")
def agent_task_worker_status(request: Request):
    """手机遥控页：本机正在跑 / 等你下一步指令（含多机 devices）。"""
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    from cloud_deploy.cloud_api import agent_task_store as ats

    return ats.get_worker_status()


@app.get("/api/v1/agent-task/{task_id}")
def agent_task_get(task_id: str, request: Request):
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    from cloud_deploy.cloud_api import agent_task_store as ats

    row = ats.get_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail="no task")
    return {"ok": True, "task": row}


@app.post("/api/v1/agent-task/{task_id}/cancel")
def agent_task_cancel(task_id: str, request: Request):
    """遥控页撤销：排队中直接取消；执行中通知本机 worker 停止等落盘。"""
    if not _agent_task_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录遥控台")
    from cloud_deploy.cloud_api import agent_task_store as ats

    out = ats.cancel(task_id)
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=out.get("error") or "cancel failed")
    return out


@app.post("/api/v1/sync/agent-task-submit")
def sync_agent_task_submit(body: AgentTaskSubmitBody, _: None = Depends(verify_sync_key)):
    """本机/脚本用 Sync Key 代提交（网页 500 时的兜底通道）。"""
    try:
        from cloud_deploy.cloud_api import agent_task_store as ats

        out = ats.submit(
            body.prompt,
            source="sync",
            target_device_id=body.target_device_id,
            target_label=body.target_label,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"提交写队列失败: {type(e).__name__}: {e}",
        ) from e
    if not out.get("ok"):
        raise HTTPException(status_code=400, detail=out.get("error") or "submit failed")
    return out


@app.post("/api/v1/sync/agent-task-claim")
def sync_agent_task_claim(body: AgentTaskClaimBody, _: None = Depends(verify_sync_key)):
    """本机 Cursor worker：领取任务。"""
    from cloud_deploy.cloud_api import agent_task_store as ats

    return ats.claim(worker_id=body.worker_id, limit=body.limit, ttl_sec=body.ttl_sec)


@app.get("/api/v1/sync/agent-task/{task_id}")
def sync_agent_task_get(task_id: str, _: None = Depends(verify_sync_key)):
    """本机 worker：查任务状态（用于检测遥控页「撤销」）。"""
    from cloud_deploy.cloud_api import agent_task_store as ats

    row = ats.get_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail="no task")
    return {"ok": True, "task": row}


@app.post("/api/v1/sync/agent-task-result")
def sync_agent_task_result(body: AgentTaskResultBody, _: None = Depends(verify_sync_key)):
    """本机 Cursor worker：回写结果。"""
    from cloud_deploy.cloud_api import agent_task_store as ats

    return ats.mark_result(
        task_id=body.task_id,
        worker_id=body.worker_id,
        ok=body.ok,
        result=body.result,
        error=body.error,
    )


@app.post("/api/v1/sync/agent-task-worker-status")
def sync_agent_task_worker_status(
    body: AgentTaskWorkerStatusBody, _: None = Depends(verify_sync_key)
):
    """本机 worker：上报相位（执行中 / 等下一步指令）。"""
    from cloud_deploy.cloud_api import agent_task_store as ats

    return ats.set_worker_status(
        phase=body.phase,
        worker_id=body.worker_id,
        task_id=body.task_id,
        hint=body.hint,
        message=body.message,
        chain=body.chain,
        detail=body.detail,
        device_label=body.device_label,
        hostname=body.hostname,
        phone_action=body.phone_action,
    )


@app.get("/agent-task", response_class=HTMLResponse)
@app.get("/agent-task/", response_class=HTMLResponse)
def agent_task_gate(request: Request):
    if _agent_task_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/agent-task/app/", status_code=302)
    err = ""
    if request.query_params.get("e") == "1":
        err = "<p style='color:#f07178'>密码错误</p>"
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-CN"><head><meta charset=utf-8>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Cursor 遥控 · 登录</title>
<style>
body{{font-family:system-ui,Microsoft YaHei,sans-serif;background:#0f1419;color:#e8eef4;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
.box{{width:min(420px,92vw);padding:28px;background:#1a222c;border:1px solid #2a3542;border-radius:14px}}
h1{{font-size:20px;margin:0 0 8px}}p{{color:#8b9aab;font-size:13px}}
input,button{{width:100%;padding:12px;border-radius:10px;border:1px solid #2a3542;
background:#0c1117;color:#fff;box-sizing:border-box;font-size:16px;margin:6px 0}}
button{{border:0;background:#3d9cf0;font-weight:700;cursor:pointer}}
</style></head><body><div class="box">
<h1>Cursor 遥控</h1>
<p>密码与审核台相同（或设 XHS_AGENT_TASK_PASSWORD）。</p>
{err}
<form method="post" action="/agent-task/login">
<input type="password" name="password" placeholder="访问密码" autofocus>
<button type="submit">进入</button>
</form>
</div></body></html>"""
    )


@app.post("/agent-task/login")
async def agent_task_login(request: Request):
    from fastapi.responses import RedirectResponse

    form = await request.form()
    pw = str(form.get("password") or "")
    expect = _agent_task_password()
    if not expect or pw != expect:
        return RedirectResponse(url="/agent-task/?e=1", status_code=302)
    resp = RedirectResponse(url="/agent-task/app/", status_code=302)
    # path=/ 才能带到 /api/v1/agent-task/*；HTTPS 下带 Secure，防丢 cookie 后误显示成提交失败
    secure = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower() == "https"
    resp.set_cookie(
        "xhs_agent_task",
        expect,
        httponly=True,
        max_age=7 * 86400,
        path="/",
        samesite="lax",
        secure=secure,
    )
    return resp


@app.get("/agent-task/app/")
@app.get("/agent-task/app/{path:path}")
def agent_task_app(request: Request, path: str = ""):
    if not _agent_task_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/agent-task/", status_code=302)
    rel = (path or "index.html").lstrip("/\\") or "index.html"
    if ".." in rel.replace("\\", "/").split("/"):
        raise HTTPException(status_code=400, detail="非法路径")
    target = os.path.join(_ASSETS, "agent_task", rel)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="遥控页未部署")
    return FileResponse(
        target,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Agent-Task": "1",
        },
    )


@app.get("/api/v1/listing-review/batches")
def listing_review_batches(request: Request):
    if not _listing_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录审核台")
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return {"ok": True, "batches": lrs.list_batches()}


@app.get("/api/v1/listing-review/batch/{no}")
def listing_review_batch(no: int, request: Request):
    if not _listing_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录审核台")
    from cloud_deploy.cloud_api import listing_review_store as lrs

    b = lrs.get_batch(no)
    if not b:
        raise HTTPException(status_code=404, detail="no batch")
    return {"ok": True, **b}


class ListingReviewBody(BaseModel):
    keep: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


@app.post("/api/v1/listing-review/batch/{no}/review")
def listing_review_save(no: int, body: ListingReviewBody, request: Request):
    if not _listing_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录审核台")
    from cloud_deploy.cloud_api import listing_review_store as lrs

    return lrs.apply_review(no, body.keep, body.remove)


@app.get("/listing-review", response_class=HTMLResponse)
@app.get("/listing-review/", response_class=HTMLResponse)
@app.head("/listing-review")
@app.head("/listing-review/")
def listing_review_gate(request: Request):
    if request.method == "HEAD":
        return HTMLResponse(
            content="",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "X-Listing-Review": "1",
            },
        )
    if _listing_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/listing-review/app/", status_code=302)
    err = ""
    if request.query_params.get("e") == "1":
        err = "<p style='color:#c00'>密码错误</p>"
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset=utf-8>
<title>闲鱼选品 · 云端人工筛选</title>
<script>(function killHostileSW(){{try{{if("serviceWorker" in navigator){{navigator.serviceWorker.getRegistrations().then(function(rs){{rs.forEach(function(r){{r.unregister();}});}}).catch(function(){{}});}}if(window.caches&&caches.keys){{caches.keys().then(function(keys){{keys.forEach(function(k){{caches.delete(k);}});}}).catch(function(){{}});}}}}catch(e){{}}}})();</script>
<style>body{{font-family:system-ui;max-width:420px;margin:60px auto;padding:0 16px}}
input,button{{font-size:16px;padding:8px 12px;width:100%;box-sizing:border-box;margin:6px 0}}
</style></head><body>
<h1>闲鱼选品 · 云端人工筛选</h1>
<p>仅显示本地 OCR 通过后推送的批次。</p>
{err}
<form method="post" action="/listing-review/login">
<input type="password" name="password" placeholder="审核密码" autofocus>
<button type="submit">进入</button>
</form>
</body></html>""",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Listing-Review": "1",
        },
    )


@app.post("/listing-review/login")
async def listing_review_login(request: Request):
    from fastapi.responses import RedirectResponse

    ip = client_ip(request)
    try:
        rate_limit_auth(ip, bucket="listing-login")
    except HTTPException:
        return RedirectResponse(url="/listing-review/?e=1", status_code=302)
    form = await request.form()
    pw = str(form.get("password") or "")
    expect_pw = _listing_review_password()
    if not expect_pw:
        return HTMLResponse(
            "<h3>审核台未配置 XHS_LISTING_REVIEW_PASSWORD</h3>",
            status_code=503,
        )
    if not pw or not hmac.compare_digest(pw, expect_pw):
        record_auth_fail(ip, bucket="listing-login")
        return RedirectResponse(url="/listing-review/?e=1", status_code=302)
    clear_auth_fails(ip, bucket="listing-login")
    token = _listing_cookie_token(expect_pw)
    resp = RedirectResponse(url="/listing-review/app/", status_code=302)
    resp.set_cookie(
        "xhs_listing_review",
        token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=7 * 86400,
        path="/",
    )
    return resp


@app.get("/listing-review/app/")
@app.get("/listing-review/app/{path:path}")
def listing_review_app(request: Request, path: str = ""):
    if not _listing_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/listing-review/", status_code=302)
    rel = (path or "index.html").lstrip("/\\") or "index.html"
    if ".." in rel.replace("\\", "/").split("/"):
        raise HTTPException(status_code=400, detail="非法路径")
    target = os.path.join(_ASSETS, "listing_review_cloud", rel)
    if not os.path.isfile(target):
        target = os.path.join(_ASSETS, "listing_review_cloud.html")
        if rel != "index.html" or not os.path.isfile(target):
            raise HTTPException(status_code=404, detail="审核页未部署")
    return FileResponse(
        target,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Listing-Review": "1",
        },
    )


@app.get("/psyche", response_class=HTMLResponse)
@app.get("/psyche/", response_class=HTMLResponse)
def psyche_board_gate(request: Request):
    """测评看板密码门；通过后跳到 /psyche/board/。"""
    if _psyche_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/psyche/board/", status_code=302)
    return HTMLResponse(
        """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>
<title>测评看板入口</title>
<style>
body{font-family:Segoe UI,Microsoft YaHei,sans-serif;background:#0f1419;color:#e8eef4;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}
.box{width:360px;padding:28px;background:#1a222c;border:1px solid #2a3542;border-radius:14px}
h1{font-size:20px;margin:0 0 8px}p{color:#8b9aab;font-size:13px}
input{width:100%;padding:12px;border-radius:10px;border:1px solid #2a3542;background:#0c1117;color:#fff;box-sizing:border-box}
button{margin-top:12px;width:100%;padding:11px;border:0;border-radius:10px;background:#3d9cf0;color:#fff;font-weight:700;cursor:pointer}
.err{color:#f07178;font-size:12px;min-height:18px;margin-top:8px}
</style></head><body><div class="box">
<h1>心理测评情报 OS</h1>
<p>私密入口 · 选品情报驾驶舱</p>
<form method="post" action="/psyche/login">
<input name="password" type="password" placeholder="访问密码" autofocus/>
<button type="submit">进入</button>
</form>
<div class="err"></div>
</div></body></html>"""
    )


@app.post("/psyche/login")
async def psyche_board_login(request: Request):
    import hmac

    from fastapi.responses import RedirectResponse

    ctype = (request.headers.get("content-type") or "").lower()
    password = ""
    if "application/json" in ctype:
        try:
            body = await request.json()
            password = str((body or {}).get("password") or "")
        except Exception:
            password = ""
    else:
        form = await request.form()
        password = str(form.get("password") or "")

    if not hmac.compare_digest(_psyche_board_token(password), _psyche_board_token()):
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;background:#0f1419;color:#f07178;padding:40px'>"
            "密码错误 · <a href='/psyche/' style='color:#3d9cf0'>返回</a></body></html>",
            status_code=401,
        )
    resp = RedirectResponse(url="/psyche/board/", status_code=302)
    resp.set_cookie(
        key="psyche_board_auth",
        value=_psyche_board_token(),
        httponly=True,
        samesite="lax",
        max_age=7 * 24 * 3600,
    )
    return resp


@app.get("/psyche/board/{path:path}")
@app.get("/psyche/board")
@app.get("/psyche/board/")
def psyche_board_files(request: Request, path: str = ""):
    if not _psyche_cookie_ok(request):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/psyche/", status_code=302)
    # 无尾斜杠时相对 script(src="data.js") 会解析成 /psyche/data.js → 404
    # 仅无尾斜杠时补 /；勿 rstrip(/channel/board/) 否则 ERR_TOO_MANY_REDIRECTS
    if request.url.path == "/psyche/board" and not (path or "").strip():
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url="/psyche/board/", status_code=302)
    root = os.path.join(_psyche_boards_root(), "latest")
    if not os.path.isdir(root):
        raise HTTPException(
            status_code=404,
            detail="暂无情报看板，请本机运行 gen_psyche_intel_board.py 后推送",
        )
    rel = (path or "index.html").lstrip("/\\")
    if ".." in rel.replace("\\", "/").split("/"):
        raise HTTPException(status_code=400, detail="非法路径")
    target = os.path.join(root, rel)
    if os.path.isdir(target):
        target = os.path.join(target, "index.html")
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="文件不存在")
    media = None
    low = rel.lower()
    if low.endswith(".js"):
        media = "application/javascript; charset=utf-8"
    elif low.endswith(".json"):
        media = "application/json; charset=utf-8"
    elif low.endswith(".html"):
        media = "text/html; charset=utf-8"
    return FileResponse(
        target,
        media_type=media,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.post("/api/v1/sync/sold-history")
def sync_sold_history(body: SoldHistorySyncBody, _: None = Depends(verify_sync_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.sync_service import apply_sold_history_batch

    init_db()
    conn = _conn()
    try:
        n = apply_sold_history_batch(conn, body.rows)
        return {"batch_id": body.batch_id, "rows_upserted": n, "final_batch": body.final_batch}
    finally:
        conn.close()


@app.post("/api/v1/sync/sold-snapshots")
def sync_sold_snapshots(body: SoldSnapshotsSyncBody, _: None = Depends(verify_sync_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.sync_service import apply_sold_snapshots_batch

    init_db()
    conn = _conn()
    try:
        n = apply_sold_snapshots_batch(conn, body.rows)
        return {"batch_id": body.batch_id, "rows_upserted": n, "final_batch": body.final_batch}
    finally:
        conn.close()


@app.post("/api/v1/sync/prune-snapshots")
def sync_prune_snapshots(_: None = Depends(verify_sync_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.retention_policy import (
        retention_policy_summary,
        snapshot_prune_enabled,
    )
    from cloud_deploy.cloud_api.sync_service import prune_sold_snapshots

    if not snapshot_prune_enabled():
        return {
            "deleted_rows": 0,
            "skipped": "retention_disabled",
            **retention_policy_summary(),
        }

    init_db()
    conn = _conn()
    try:
        deleted = prune_sold_snapshots(conn)
        return {"deleted_rows": deleted, **retention_policy_summary()}
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-upsert")
def sync_premium_upsert(body: PremiumUpsertBody, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import apply_premium_upsert

    init_db()
    conn = _conn()
    try:
        result = apply_premium_upsert(conn, body.rows, client_id=body.client_id)
        conn.commit()
        return result
    finally:
        conn.close()


@app.get("/api/v1/sync/premium-changes")
def sync_premium_changes(
    since: int = 0,
    limit: int = 500,
    _: None = Depends(verify_sync_key),
):
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import get_premium_changes

    init_db()
    conn = _conn()
    try:
        return get_premium_changes(conn, since=since, limit=limit)
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-snapshots-backfill")
def sync_premium_snapshots_backfill(
    body: PremiumSnapshotsBackfillBody,
    _: None = Depends(verify_sync_key),
):
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import apply_snapshots_backfill

    init_db()
    conn = _conn()
    try:
        result = apply_snapshots_backfill(
            conn, body.goods_id, body.goods_daily, body.store_daily
        )
        conn.commit()
        return result
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-catalog")
def sync_premium_catalog(body: PremiumCatalogBody, _: None = Depends(verify_sync_key)):
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import apply_premium_catalog

    init_db()
    conn = _conn()
    try:
        return apply_premium_catalog(
            conn,
            body.local_ids,
            since_date=body.since_date,
            page=body.page,
            page_size=body.page_size,
        )
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-fetch")
def sync_premium_fetch(body: PremiumFetchBody, _: None = Depends(verify_sync_key)):
    """按 goods_id 拉取云精品行（本地缺的 cloud_only 商品）。"""
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import fetch_premium_goods_by_ids

    init_db()
    conn = _conn()
    try:
        rows = fetch_premium_goods_by_ids(conn, body.goods_ids[:2000])
        return {"rows": rows, "count": len(rows)}
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-daily-fetch")
def sync_premium_daily_fetch(body: PremiumDailyFetchBody, _: None = Depends(verify_sync_key)):
    """按 goods_id 批量拉取云 premium_goods_daily 日快照。"""
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import fetch_premium_goods_daily_by_ids

    init_db()
    conn = _conn()
    try:
        return fetch_premium_goods_daily_by_ids(
            conn,
            body.goods_ids[:500],
            since_date=body.since_date,
            max_rows=body.max_rows,
        )
    finally:
        conn.close()


@app.post("/api/v1/sync/premium-daily-upsert")
def sync_premium_daily_upsert(body: PremiumBatchSyncBody, _: None = Depends(verify_sync_key)):
    """批量推送 premium_goods_daily 日快照（本地历史 → 云 PG）。"""
    from cloud_deploy.cloud_api.premium_cloud_policy import (
        PREMIUM_CLOUD_SYNC_DISABLED_MSG,
        premium_cloud_sync_enabled,
    )

    if not premium_cloud_sync_enabled():
        raise HTTPException(status_code=410, detail=PREMIUM_CLOUD_SYNC_DISABLED_MSG)
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    if not body.rows:
        raise HTTPException(status_code=400, detail="rows 为空")
    if len(body.rows) > 2000:
        raise HTTPException(status_code=400, detail="单批最多 2000 行")
    from cloud_deploy.cloud_api.database_pg import _conn, init_db
    from cloud_deploy.cloud_api.premium_sync_service import apply_premium_goods_daily_batch

    init_db()
    conn = _conn()
    try:
        n = apply_premium_goods_daily_batch(conn, body.rows)
        conn.commit()
        return {
            "batch_id": body.batch_id,
            "rows_upserted": n,
            "final_batch": body.final_batch,
        }
    finally:
        conn.close()


app.mount("/assets", StaticFiles(directory=_ASSETS), name="member_assets")


def main():
    s = get_settings()
    import uvicorn

    uvicorn.run(
        "cloud_deploy.cloud_api.main:app",
        host=s.xhs_cloud_host,
        port=s.xhs_cloud_port,
        reload=False,
        workers=1,
    )


if __name__ == "__main__":
    main()
