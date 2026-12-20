# -*- coding: utf-8 -*-
"""AI SaaS 立项引擎 — 仅 admin/ops 会话可见。"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from cloud_deploy.cloud_api import database as db
from cloud_deploy.cloud_api.auth import resolve_member_token, user_from_token
from cloud_deploy.cloud_api.channel_board_routes import _ops_cookie_ok, _is_ops_or_admin
from cloud_deploy.cloud_api import admin_ai_saas_service as svc

router = APIRouter(tags=["admin-ai-saas"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _member_role(user_id: int) -> str:
    profile = db.get_member_profile(user_id) or {}
    if profile.get("is_admin"):
        return "admin"
    uname = str(profile.get("username") or "").strip().lower()
    if uname == "admin":
        return "admin"
    role = str(profile.get("role") or "").strip().lower()
    if role in ("admin", "ops", "superadmin"):
        return role
    plan = str(profile.get("plan_code") or "").strip().lower()
    if plan in ("admin", "ops"):
        return plan
    return role or plan


def is_ai_saas_admin_request(request: Request) -> bool:
    if _ops_cookie_ok(request) or _is_ops_or_admin(request):
        return True
    token = resolve_member_token(None, request)
    if not token:
        return False
    try:
        user = user_from_token(token)
        if str(user.get("role") or "").strip().lower() in ("admin", "ops", "superadmin"):
            return True
        if str(user.get("username") or "").strip().lower() == "admin":
            return True
        role = _member_role(int(user["id"]))
        return role in ("admin", "ops", "superadmin")
    except Exception:
        return False


def require_ai_saas_admin(request: Request) -> None:
    if not is_ai_saas_admin_request(request):
        raise HTTPException(status_code=403, detail="需要 admin/ops 权限")


class EvaluateBody(BaseModel):
    goods_id: str | None = None
    goods_ids: list[str] = Field(default_factory=list)
    top_n: int | None = None
    mock: bool = False
    force: bool = False


class ExportPackBody(BaseModel):
    goods_id: str


class StatusBody(BaseModel):
    goods_id: str
    status: str = "approved"


def _mock_default(request: Request, body_mock: bool) -> bool:
    if body_mock:
        return True
    if os.environ.get("XHS_AI_SAAS_MOCK", "").strip() in ("1", "true", "yes"):
        return True
    if not os.environ.get("XHS_AI_API_KEY", "").strip():
        return True
    return False


@router.get("/api/v1/admin/ai-saas/candidates")
def ai_saas_candidates(request: Request, limit: int = 50, mock: bool = False):
    require_ai_saas_admin(request)
    use_mock = _mock_default(request, mock)
    try:
        data = svc.list_candidates_with_evals(limit=min(100, max(1, limit)), mock=use_mock)
        return JSONResponse({"ok": True, **data}, headers=_NO_STORE)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=500, headers=_NO_STORE)


@router.post("/api/v1/admin/ai-saas/evaluate")
def ai_saas_evaluate(request: Request, body: EvaluateBody):
    require_ai_saas_admin(request)
    use_mock = _mock_default(request, body.mock)
    gids: list[str] = []
    if body.goods_id:
        gids.append(body.goods_id.strip())
    for g in body.goods_ids or []:
        g = str(g or "").strip()
        if g:
            gids.append(g)
    if body.top_n and body.top_n > 0:
        pool = svc.fetch_l1_candidates(limit=body.top_n, mock=use_mock)
        for it in pool:
            gid = str(it.get("goods_id") or "").strip()
            if gid:
                gids.append(gid)
    gids = list(dict.fromkeys(gids))
    if not gids:
        raise HTTPException(status_code=400, detail="需 goods_id / goods_ids / top_n")
    results = []
    errors = []
    for gid in gids[:20]:
        try:
            results.append(svc.run_evaluate(gid, mock=use_mock, force=body.force))
        except Exception as e:
            errors.append({"goods_id": gid, "error": str(e)[:200]})
    return JSONResponse(
        {"ok": True, "evaluated": results, "errors": errors, "mock": use_mock},
        headers=_NO_STORE,
    )


@router.post("/api/v1/admin/ai-saas/export-pack")
def ai_saas_export_pack(request: Request, body: ExportPackBody):
    require_ai_saas_admin(request)
    try:
        out = svc.export_pack(body.goods_id.strip())
        return JSONResponse({"ok": True, **out}, headers=_NO_STORE)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/api/v1/admin/ai-saas/approve")
def ai_saas_approve(request: Request, body: StatusBody):
    require_ai_saas_admin(request)
    try:
        out = svc.set_status(body.goods_id.strip(), body.status or "approved")
        return JSONResponse({"ok": True, **out}, headers=_NO_STORE)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/api/v1/admin/ai-saas/role-check")
def ai_saas_role_check(request: Request):
    """前端探测：是否展示 AI 孵化入口。"""
    if not resolve_member_token(None, request) and not _ops_cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    return JSONResponse(
        {"ok": True, "is_ai_saas_admin": is_ai_saas_admin_request(request)},
        headers=_NO_STORE,
    )