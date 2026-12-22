# -*- coding: utf-8 -*-
"""私密 · 选品作战台：SaaS 会员鉴权（账号/授权码）+ 运维密码兜底；增量库 + 任务台只读镜像。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from cloud_deploy.cloud_api.auth import (
    resolve_member_token,
    user_from_token,
    verify_sync_key,
)

router = APIRouter(tags=["channel-board"])

_NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}
# data.js 动辄上百 MB；禁止再对静态资源套 no-store，否则每次点开都整包重下
# 用 private：同浏览器可复用；不让共享 CDN 把会员底账缓存给未登录访客
_STATIC_CACHE = {"Cache-Control": "private, max-age=86400"}
_STATIC_CACHE_LONG = {"Cache-Control": "private, max-age=604800, immutable"}
_STATIC_CACHE_SHORT = {"Cache-Control": "private, max-age=120, must-revalidate"}


def _board_file_cache_headers(rel: str) -> dict[str, str]:
    """看板静态缓存：HTML 不缓存；分片/JS 可浏览器缓存（跨境弱网第二次打开才不至于整包重下）。"""
    low = (rel or "").replace("\\", "/").lower().lstrip("/")
    base = os.path.basename(low)
    if low.endswith(".html") or base in ("", "index.html", "hub.html"):
        return {**_NO_STORE, "X-Channel-Board": "1"}
    # 读壳/索引会随发版变，短缓存
    if base in (
        "manifest.json",
        "boot_shell.json",
        "boot.json",
        "channel_board_data.json",
        "channel_board_data.js",
    ) or low.endswith("/manifest.json") or "/home_snap/" in low:
        return {**_STATIC_CACHE_SHORT, "X-Channel-Board": "1"}
    # 内容分片与版本戳脚本：同机复访可直接吃磁盘缓存
    if (
        "/shards/" in f"/{low}"
        or low.startswith("shards/")
        or low.endswith(".js")
        or low.endswith(".css")
        or low.endswith(".woff2")
        or low.endswith(".png")
        or low.endswith(".webp")
        or low.endswith(".jpg")
        or low.endswith(".jpeg")
        or low.endswith(".svg")
        or low.endswith(".map")
    ):
        # items_/lean_/spark_ 文件名随代际变，可长缓存
        if (
            base.startswith("items_")
            or base.startswith("lean_")
            or base.startswith("spark_")
            or ".min." in base
            or "channel_board_app.js" in base
            or "report_growth_ui.js" in base
            or "report_filter_engine.js" in base
        ):
            return {**_STATIC_CACHE_LONG, "X-Channel-Board": "1"}
        return {**_STATIC_CACHE, "X-Channel-Board": "1"}
    return {**_STATIC_CACHE, "X-Channel-Board": "1"}

# Cloudflare Free/Pro 单请求约 100MB；分片默认 16MB，留足余量
_DEFAULT_CHUNK_SIZE = 16 * 1024 * 1024
_MAX_CHUNK_SIZE = 32 * 1024 * 1024
_SESSION_TTL_HOURS = 24


class BoardInventoryUpsertBody(BaseModel):
    batch_id: str = ""
    rows: list[dict[str, Any]] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    final_batch: bool = False


class UploadSessionInitBody(BaseModel):
    # channel_board | channel_workbench | cycle_report | member_custom_zip
    kind: str = "channel_board"
    filename: str = "channel_board.zip"
    size: int = Field(..., ge=1)
    sha256: str = ""
    # 线上 nginx 默认约 12MB；未拉高 client_max_body_size 前分片用 8MB
    chunk_size: int = Field(default=8 * 1024 * 1024, ge=1024 * 1024, le=_MAX_CHUNK_SIZE)


def _password() -> str:
    """运维一门口令：必须显式配置；禁止源码默认口令。"""
    return (
        os.environ.get("XHS_CHANNEL_BOARD_PASSWORD")
        or os.environ.get("XHS_PRIVATE_BOARD_PASSWORD")
        or os.environ.get("XHS_PSYCHE_BOARD_PASSWORD")
        or ""
    ).strip()


def _ops_gate_enabled() -> bool:
    """一门页是否展示运维密码入口。默认：仅当已配置口令且未显式关闭。"""
    flag = (os.environ.get("XHS_CHANNEL_OPS_GATE") or "").strip().lower()
    if flag in ("0", "false", "off", "no"):
        return False
    if flag in ("1", "true", "yes", "on"):
        return bool(_password())
    return bool(_password())


def _token(password: str = "") -> str:
    raw = (password or _password()).strip()
    if not raw:
        return ""
    return hashlib.sha256(f"xhs-channel-board|{raw}".encode("utf-8")).hexdigest()


def _is_channel_host(request: Request) -> bool:
    """独立子域 channel.* 用根路径；旧 monitor/channel 仍走 /channel 前缀。"""
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host == "channel.xhs365.cn" or host.startswith("channel."):
        return True
    flag = (os.environ.get("XHS_CHANNEL_ROOT_URLS") or "").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _ui_prefix(request: Request) -> str:
    """浏览器可见前缀：子域为 ''，同域旧链为 '/channel'。"""
    return "" if _is_channel_host(request) else "/channel"


def _trailing_slash_redirect(request: Request, prefix: str, leaf: str) -> RedirectResponse | None:
    """仅「无尾斜杠」时 302 到带斜杠；已是 /leaf/ 则不跳，避免 /board/→/board/ 自指死循环。"""
    raw = request.url.path or ""
    bases = {f"{prefix}/{leaf}", f"/{leaf}", f"/channel/{leaf}"}
    if raw.rstrip("/") not in bases:
        return None
    if raw.endswith("/"):
        return None
    dest = f"{prefix}/{leaf}/" if prefix else f"/{leaf}/"
    q = request.url.query
    if q:
        dest = f"{dest}?{q}"
    return RedirectResponse(url=dest, status_code=302)


def _ops_cookie_ok(request: Request) -> bool:
    """运维一门一密（未配置口令时一律拒绝）。"""
    expect = _token()
    if not expect:
        return False
    got = request.cookies.get("channel_board_auth") or ""
    if not got:
        return False
    try:
        return hmac.compare_digest(got, expect)
    except Exception:
        return False


def _gate_response(request: Request, prefix: str) -> HTMLResponse:
    """一门页：若带坏掉的会员/运维 cookie，顺手清掉，避免浏览器卡在跳转环。"""
    resp = HTMLResponse(_gate_html(prefix), headers={**_NO_STORE, "X-Channel-Board": "1"})
    token = (request.cookies.get("xhs_member_session") or "").strip()
    if token and not _member_ok(request):
        resp.delete_cookie("xhs_member_session", path="/", samesite="lax", secure=True)
    ops = (request.cookies.get("channel_board_auth") or "").strip()
    if ops and not _ops_cookie_ok(request):
        resp.delete_cookie("channel_board_auth", path="/", samesite="lax", secure=True)
    return resp


def _member_channel_allowed(user_id: int) -> bool:
    """在期会员默认可进；note 显式 channel_board_enabled=false 则拒。

    设 XHS_CHANNEL_REQUIRE_ENTITLEMENT=1 时，必须 entitlements.channel_board_enabled
    或 products.channel_board.enabled 为真（便于只给指定授权码开通道）。
    """
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api.member_entitlements import enrich_member_profile

    profile = db.get_active_member(user_id)
    if not profile:
        return False
    enriched = enrich_member_profile(profile, user_id) or {}
    ent = enriched.get("entitlements") or {}
    if ent.get("channel_board_enabled") is False:
        return False
    products = ent.get("products") if isinstance(ent.get("products"), dict) else {}
    ch = products.get("channel_board") if isinstance(products.get("channel_board"), dict) else {}
    if ch.get("enabled") is False:
        return False
    require = (os.environ.get("XHS_CHANNEL_REQUIRE_ENTITLEMENT") or "").strip() == "1"
    if require:
        return bool(ent.get("channel_board_enabled") or ch.get("enabled"))
    return True


def _member_ok(request: Request) -> bool:
    """SaaS 底座会员会话（与 /member 同一 Cookie / JWT）。"""
    token = resolve_member_token(None, request)
    if not token:
        return False
    try:
        user = user_from_token(token)
        return _member_channel_allowed(int(user["id"]))
    except Exception:
        return False


def _access_ok(request: Request) -> bool:
    return _ops_cookie_ok(request) or _member_ok(request)


# 旧名兼容（内部若有引用）
_cookie_ok = _access_ok


def _shortlist_owner(request: Request) -> str:
    """短名单按登录身份分桶：运维共用 ops；会员用 member_{id}。"""
    if _ops_cookie_ok(request):
        return "ops"
    token = resolve_member_token(None, request)
    if token:
        try:
            user = user_from_token(token)
            uid = int(user["id"])
            return f"member_{uid}"
        except Exception:
            pass
    return "anon"


def _boards_root() -> str:
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "channel_boards")


def _workbench_root() -> str:
    return os.path.join(_boards_root(), "workbench")


def _note_boards_root() -> str:
    """爆款笔记静态包（与 channel_boards 商品包分流；勿盖 shards）。"""
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "note_boards")


def _store_boards_root() -> str:
    """店铺信息静态包（与商品/笔记包分流）。"""
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "store_boards")


def _cycle_report_root() -> str:
    return os.path.join(_boards_root(), "cycle_report")


def _vertical_landing_html() -> str:
    """④ 垂类入口：云端先给可导航落地页；深挖写回仍回本机 8765/vertical。"""
    return """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>垂类多卖家 · 选品作战台</title>
<style>
:root{--bg:#eef3f8;--card:#fff;--text:#101828;--muted:#3d4f63;--line:#c5d0dc;--accent:#14708f;--accent-soft:#e2f3f8;--accent-deep:#0a4f66}
*{box-sizing:border-box}
body{margin:0;font-family:"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:var(--text);min-height:100vh;background:linear-gradient(180deg,#f7fafc,var(--bg))}
.wrap{max-width:720px;margin:0 auto;padding:40px 24px 64px}
.eyebrow{font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--accent);text-transform:uppercase;margin:0 0 8px}
h1{margin:0 0 10px;font-size:1.75rem}
.lead{color:var(--muted);line-height:1.55;margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;margin:0 0 14px;box-shadow:0 1px 3px rgba(16,24,40,.05)}
.card h2{margin:0 0 8px;font-size:1.05rem}
.card p,.card li{margin:0;color:var(--muted);font-size:13px;line-height:1.55}
.card ul{margin:8px 0 0;padding-left:1.2rem}
.nav{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0 0}
.nav a{display:inline-block;padding:9px 14px;border-radius:999px;border:1px solid rgba(20,112,143,.28);background:var(--accent-soft);color:var(--accent-deep);font-weight:700;font-size:13px;text-decoration:none}
.nav a.primary{background:var(--accent);color:#fff;border-color:transparent}
</style></head><body><div class="wrap">
<div class="eyebrow">四看板 · ① 垂类多卖家</div>
<h1>垂类搜词 · 多卖家对照</h1>
<p class="lead">云端这一页是导航与口径说明。带热库搜词挂载的深挖表仍在本机任务台 <code>/vertical/</code>（8765），避免云端直连热库。</p>
<div class="card">
  <h2>本入口做什么</h2>
  <ul>
    <li>锁一个垂类词 → 看多卖家表与增长曲线</li>
    <li>挂词组 <code>vertical_niche_probe</code>；本机命令：<code>python tools/pin_vertical_niche_keywords.py --niche … --apply</code></li>
    <li>与增量比货 / 任务台 / 周期包同一视觉世界，不另起主题</li>
  </ul>
</div>
<div class="card">
  <h2>接下来去哪</h2>
  <div class="nav">
    <a class="primary" href="/channel/hub/">回四看板入口</a>
    <a href="/channel/board/">② 增量比货库</a>
    <a href="/channel/workbench/">③ 选品任务台</a>
    <a href="/channel/report/">④ 周期完整包</a>
  </div>
</div>
</div></body></html>"""


def _safe_file(root: str, rel: str) -> str:
    rel = (rel or "").strip().lstrip("/").replace("\\", "/")
    if not rel or rel.endswith("/"):
        rel = "index.html"
    root_real = os.path.realpath(root)
    target_real = os.path.realpath(os.path.join(root_real, rel))
    try:
        if os.path.commonpath([root_real, target_real]) != root_real:
            raise HTTPException(status_code=400, detail="bad path")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bad path") from exc
    return target_real


def _header_ascii(value: str, *, limit: int = 120) -> str:
    """HTTP 响应头必须 latin-1；中文包名改成百分号编码，避免 500。"""
    from urllib.parse import quote

    s = str(value or "").strip() or "cycle"
    try:
        s.encode("latin-1")
        return s[:limit]
    except UnicodeEncodeError:
        return quote(s, safe=":/._-+=@")[:limit]


def _media_type(rel: str) -> str | None:
    low = (rel or "").lower()
    if low.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if low.endswith(".json"):
        return "application/json; charset=utf-8"
    if low.endswith(".html"):
        return "text/html; charset=utf-8"
    if low.endswith(".css"):
        return "text/css; charset=utf-8"
    return None


_HUB_HTML_TMPL = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>选品作战台 · 四看板</title>
<style>
:root{--bg:#eef3f8;--elev:#fff;--text:#101828;--muted:#3d4f63;--line:#c5d0dc;--accent:#14708f;--accent-soft:#e2f3f8;--accent-deep:#0a4f66;--v1:#0a4f66;--v2:#14708f;--v3:#0d7a5f;--v4:#8a5a12;--ease:cubic-bezier(.4,0,.2,1);--dur:180ms}
*{box-sizing:border-box}html,body{height:100%;margin:0;overflow:hidden}
body{font-family:"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:var(--text);background:var(--bg);-webkit-font-smoothing:antialiased}
#app{display:flex;flex-direction:column;height:100%}
.topbar{flex-shrink:0;padding:8px 16px;background:rgba(255,255,255,.92);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-bottom:1px solid var(--line);z-index:10}
.top-row{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:6px}
.brand{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;min-width:0}
.brand .eyebrow{font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--accent);text-transform:uppercase;margin:0}
.brand h1{margin:0;font-size:1.05rem;letter-spacing:-.02em;font-weight:780}
.stamp{margin:0;padding:4px 8px;border-radius:8px;background:var(--accent-soft);border:1px solid rgba(20,112,143,.22);font-size:11px;color:var(--accent-deep);line-height:1.35;max-width:22rem}
.stamp:empty{display:none}.stamp b{font-family:ui-monospace,Consolas,monospace;font-weight:700}
.kbd-hint{font-size:11px;color:var(--muted);white-space:nowrap}
.kbd-hint kbd{display:inline-block;padding:1px 5px;margin:0 1px;border:1px solid var(--line);border-radius:4px;background:#f4f7fb;font-size:10px;font-family:ui-monospace,Consolas,monospace}
.view-menu{display:inline-flex;flex-wrap:wrap;gap:4px;padding:4px;background:#e4ebf3;border:1px solid var(--line);border-radius:12px;max-width:100%}
.view-menu button{appearance:none;border:1px solid transparent;background:transparent;color:var(--muted);padding:7px 14px;font-size:13px;font-weight:650;cursor:pointer;border-radius:9px;font-family:inherit;white-space:nowrap;transition:color var(--dur) var(--ease),background var(--dur) var(--ease),border-color var(--dur) var(--ease),box-shadow var(--dur) var(--ease)}
.view-menu button:hover{color:var(--text);background:rgba(255,255,255,.55)}
.view-menu button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.view-menu button.active{background:var(--elev);color:var(--accent-deep);font-weight:780;border-color:rgba(20,112,143,.22);box-shadow:0 1px 2px rgba(16,24,40,.06),0 1px 3px rgba(16,24,40,.04)}
.view-menu button[data-view="workbench"].active{color:var(--v3);border-color:rgba(13,122,95,.28)}
.view-menu button[data-view="ops"].active{color:var(--v2);border-color:rgba(20,112,143,.28)}
.view-menu button[data-view="vertical"].active{color:var(--v1);border-color:rgba(10,79,102,.28)}
.view-menu button[data-view="cycle"].active{color:var(--v4);border-color:rgba(138,90,18,.28)}
.hint{font-size:11px;color:var(--muted);padding:6px 0 0;line-height:1.4}
.frame-wrap{flex:1;min-height:0;position:relative;background:#e8eef5}
.frame-wrap iframe{position:absolute;inset:0;width:100%;height:100%;border:0;background:var(--elev);opacity:0;pointer-events:none;transition:opacity var(--dur) var(--ease)}
.frame-wrap iframe.is-active{opacity:1;pointer-events:auto}.frame-wrap iframe.is-loading{opacity:.35}
.foot-mini{position:absolute;right:12px;bottom:8px;z-index:5;font-size:11px;color:var(--muted);background:rgba(255,255,255,.85);padding:4px 8px;border-radius:6px;border:1px solid var(--line)}
.foot-mini a{color:var(--accent);font-weight:700;text-decoration:none}
@media (prefers-reduced-motion:reduce){.view-menu button,.frame-wrap iframe{transition:none}}
</style></head><body>
<div id="app">
  <div class="topbar">
    <div class="top-row">
      <div class="brand">
        <div class="eyebrow">一门一密</div>
        <h1>选品作战台</h1>
      </div>
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;justify-content:flex-end">
        __STAMP__
        <div class="kbd-hint">快捷 <kbd>1</kbd>–<kbd>4</kbd> · <kbd>←</kbd><kbd>→</kbd></div>
      </div>
    </div>
    <div class="view-menu" role="tablist" aria-label="四看板菜单" id="viewMenu"></div>
    <div class="hint" id="hint"></div>
  </div>
  <div class="frame-wrap" id="frameWrap">
    <div class="foot-mini">数据包：<a href="/member#datapacks">会员中心</a></div>
  </div>
</div>
<script>
(function(){
  // 比货默认 shards=1：云端无分页 API 时禁止掉进 Top200 展示包冒充全量
  var PATHS={workbench:"__PREFIX__/workbench/?embed=1",ops:"__PREFIX__/board/?embed=1&shards=1",vertical:"__PREFIX__/board/vertical_niche.html?embed=1",cycle:"__PREFIX__/report/?embed=1"};
  var TABS=[
    {id:"workbench",label:"1 任务台",hint:"今日拍板 · 云端只读；人判/可搬请回本机 8765"},
    {id:"ops",label:"2 比货",hint:"全量静态分片 · 非瘦包 · 约 34 万底账"},
    {id:"vertical",label:"3 垂类",hint:"原独立垂类页 · 任意搜词"},
    {id:"cycle",label:"4 周期包",hint:"周期包列表 · 点开选品报告"}
  ];
  var TAB_IDS=TABS.map(function(t){return t.id});
  var ALIAS={workbench:"workbench",home:"workbench",task:"workbench",ops:"ops",board:"ops",matrix:"ops",vertical:"vertical",niche:"vertical",cycle:"cycle",report:"cycle","1":"workbench","2":"ops","3":"vertical","4":"cycle"};
  var loaded={},view="workbench",buttons={},frames={};
  var menu=document.getElementById("viewMenu"),wrap=document.getElementById("frameWrap"),hintEl=document.getElementById("hint");
  function resolveView(raw){var k=String(raw||"").replace(/^#/,"").toLowerCase();return ALIAS[k]||null}
  function initialView(){try{var q=new URLSearchParams(location.search).get("view")||new URLSearchParams(location.search).get("tab");var a=resolveView(q);if(a)return a;var b=resolveView(location.hash);if(b)return b}catch(e){}return "workbench"}
  function isTypingTarget(el){if(!el||!el.tagName)return false;var tag=el.tagName.toUpperCase();return tag==="INPUT"||tag==="TEXTAREA"||tag==="SELECT"||!!el.isContentEditable}
  function ensureFrame(id){
    if(frames[id])return frames[id];
    var iframe=document.createElement("iframe");
    iframe.setAttribute("data-view",id);
    iframe.title=(TABS.find(function(t){return t.id===id})||{}).label||id;
    iframe.src="about:blank";
    iframe.addEventListener("load",function(){
      iframe.classList.remove("is-loading");
      try{var win=iframe.contentWindow;if(win&&!win.__hubKeysBound){win.addEventListener("keydown",onHubKey);win.__hubKeysBound=true}}catch(e){}
    });
    wrap.insertBefore(iframe, wrap.firstChild);
    frames[id]=iframe;
    return iframe;
  }
  function switchView(id){
    if(!PATHS[id])id="workbench";
    view=id;
    if(!loaded[id]){loaded[id]=true;var fr=ensureFrame(id);fr.classList.add("is-loading");fr.src=PATHS[id]}
    else{ensureFrame(id)}
    TAB_IDS.forEach(function(tid){
      var btn=buttons[tid],fr=frames[tid];
      if(btn){var on=tid===id;btn.classList.toggle("active",on);btn.setAttribute("aria-selected",on?"true":"false")}
      if(fr)fr.classList.toggle("is-active",tid===id);
    });
    var tab=TABS.find(function(t){return t.id===id});
    if(hintEl)hintEl.textContent=tab?tab.hint:"";
    try{var url=new URL(location.href);url.searchParams.set("view",id);url.hash="";history.replaceState(null,"",url.toString())}catch(e){}
  }
  function stepView(delta){var i=TAB_IDS.indexOf(view);if(i<0)i=0;switchView(TAB_IDS[(i+delta+TAB_IDS.length)%TAB_IDS.length])}
  function onHubKey(e){if(e.defaultPrevented||e.altKey||e.ctrlKey||e.metaKey||isTypingTarget(e.target))return;var k=e.key;if(k>="1"&&k<="4"){var id=ALIAS[k];if(id){e.preventDefault();switchView(id)}return}if(k==="ArrowLeft"){e.preventDefault();stepView(-1);return}if(k==="ArrowRight"){e.preventDefault();stepView(1)}}
  TABS.forEach(function(t){
    var btn=document.createElement("button");
    btn.type="button";btn.setAttribute("role","tab");btn.setAttribute("data-view",t.id);btn.textContent=t.label;
    btn.addEventListener("click",function(){switchView(t.id)});
    menu.appendChild(btn);buttons[t.id]=btn;
  });
  window.addEventListener("keydown",onHubKey);
  window.addEventListener("hashchange",function(){var v=resolveView(location.hash);if(v)switchView(v)});
  switchView(initialView());
})();
</script>
</body></html>"""

_CYCLE_EMBED_SNIPPET = """<script>(function(){
try{
  var emb=/(?:\\?|&)embed=1(?:&|$)/.test(location.search)||(window.self!==window.top);
  if(!emb)return;
  document.documentElement.classList.add('hub-embed');
  var css=document.createElement('style');
  css.textContent=[
    'html.hub-embed header .nav,html.hub-embed .nav,html.hub-embed .hub-nav{display:none!important}',
    'html.hub-embed header{padding:8px 16px!important}',
    'html.hub-embed header h1,.hub-embed .topbar h1{font-size:1.05rem!important}',
    'html.hub-embed header .sub,html.hub-embed .topbar .lead,html.hub-embed .view-tabs,html.hub-embed .hint{display:none!important}',
    'html.hub-embed .topbar{padding:6px 12px 0!important}',
    '.cycle-back-list{position:sticky;top:0;z-index:40;display:flex;align-items:center;gap:10px;padding:8px 12px;background:rgba(238,243,248,.96);border-bottom:1px solid #c5d0dc;font:650 12px/1.4 Segoe UI,PingFang SC,Microsoft YaHei,sans-serif}',
    '.cycle-back-list a{color:#0a4f66;text-decoration:none}',
    '.cycle-back-list a:hover{text-decoration:underline}'
  ].join('');
  document.head.appendChild(css);
  if(/\\/channel\\/report\\/p\\//.test(location.pathname||'')){
    var bar=document.createElement('div');
    bar.className='cycle-back-list';
    bar.innerHTML='<a href=\"/channel/report/?embed=1\">← 周期包列表</a><span style=\"color:#3d4f63\">当前报告</span>';
    document.body.insertBefore(bar, document.body.firstChild);
  }
}catch(_){}
})();</script>"""


def _inject_cycle_embed_chrome(raw: bytes) -> bytes:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="ignore")
    if "hub-embed" in text and "CYCLE_EMBED" in text:
        return text.encode("utf-8")
    snip = "<!--CYCLE_EMBED-->" + _CYCLE_EMBED_SNIPPET
    low = text.lower()
    idx = low.find("</head>")
    if idx >= 0:
        text = text[:idx] + snip + text[idx:]
    else:
        text = snip + text
    return text.encode("utf-8")


def _hub_stamp_html() -> str:
    """读 latest 标记，展示导入时间 / 周期漏斗摘要 / 报告浏览包。"""
    latest = os.path.join(_boards_root(), "latest")
    marker: dict[str, Any] = {}
    funnel: dict[str, Any] = {}
    report_marker: dict[str, Any] = {}
    for name in ("channel_board.json", "cycle_funnel.json"):
        path = os.path.join(latest, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f) or {}
            if name == "channel_board.json" and isinstance(raw, dict):
                marker = raw
            elif isinstance(raw, dict):
                funnel = raw
        except Exception:
            continue
    for _mk in ("cycle_report_full_cloud.json", "cycle_report_cloud.json"):
        report_marker_path = os.path.join(_cycle_report_root(), "latest", _mk)
        if not os.path.isfile(report_marker_path):
            continue
        try:
            with open(report_marker_path, encoding="utf-8") as f:
                raw = json.load(f) or {}
            if isinstance(raw, dict):
                report_marker = raw
                break
        except Exception:
            pass
    imported = (
        marker.get("cloud_imported_at")
        or marker.get("imported_at")
        or funnel.get("cloud_imported_at")
        or funnel.get("imported_at")
        or report_marker.get("cloud_imported_at")
        or report_marker.get("imported_at")
        or ""
    )
    window = marker.get("cycle_window") or funnel.get("cycle_window") or ""
    cf = marker.get("cycle_funnel") if isinstance(marker.get("cycle_funnel"), dict) else None
    if cf is None and isinstance(funnel.get("cycle_funnel"), dict):
        cf = funnel["cycle_funnel"]
    bits = []
    if imported:
        bits.append(f"导入时间 <b>{imported}</b>")
    if window:
        bits.append(f"周期窗 {window}")
    if isinstance(cf, dict):
        try:
            touched = int(cf.get("touched_virtual") or 0)
            delta = int(cf.get("delta_ge1_unique") or 0)
            pool = int(cf.get("opportunity_pool") or 0)
            if touched or delta or pool:
                bits.append(
                    f"触达虚品 {touched:,} · 正增量 {delta:,} · 入选 {pool:,}"
                )
        except Exception:
            pass
    try:
        cloud_n = int(report_marker.get("cloud_count") or 0)
        full_n = int(report_marker.get("full_count") or report_marker.get("opportunity_pool") or 0)
        if cloud_n or full_n:
            bits.append(f"报告浏览包 Top{cloud_n:,} / 完整入选 {full_n:,}")
    except Exception:
        pass
    if not bits:
        return ""
    return f'<div class="stamp">{" · ".join(bits)}</div>'


def _hub_html(prefix: str = "/channel") -> str:
    """优先读看板 latest/hub.html（本机 publish 即可改入口）；缺则用内置模板。"""
    p = prefix or ""

    def _apply(text: str) -> str:
        stamp = _hub_stamp_html()
        if stamp and "__STAMP__" in text:
            text = text.replace("__STAMP__", stamp)
        text = text.replace("__PREFIX__", p)
        if p == "":
            # 子域根路径：旧绝对链 /channel/xxx → /xxx
            text = text.replace('"/channel/', '"/').replace("'/channel/", "'/")
            text = text.replace("=/channel/", "=/").replace("(/channel/", "(/")
        return text

    latest_hub = os.path.join(_boards_root(), "latest", "hub.html")
    if os.path.isfile(latest_hub):
        try:
            with open(latest_hub, encoding="utf-8") as f:
                text = f.read()
            return _apply(text)
        except Exception:
            pass
    return _apply(_HUB_HTML_TMPL)


def _gate_html(prefix: str = "/channel") -> str:
    p = prefix or ""
    html = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>选品作战台</title>
<style>
:root{--bg:#eef3f8;--card:#fff;--text:#101828;--muted:#3d4f63;--line:#c5d0dc;--accent:#14708f;--accent-soft:#e2f3f8;--danger:#b12e3c}
*{box-sizing:border-box}
body{font-family:"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:radial-gradient(900px 360px at 12% -10%,rgba(20,112,143,.10),transparent 55%),linear-gradient(180deg,#f7fafc,#eef3f8);color:var(--text);display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:24px}
.box{width:420px;max-width:100%;padding:28px 24px;background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:0 10px 28px rgba(16,24,40,.06)}
.eyebrow{font-size:11px;font-weight:700;letter-spacing:.06em;color:var(--accent);margin:0 0 6px}
h1{font-size:22px;margin:0 0 8px;letter-spacing:-.02em}
.lead{color:var(--muted);font-size:13px;line-height:1.55;margin:0 0 16px}
.tabs{display:flex;gap:6px;margin:0 0 14px}
.tabs button{flex:1;margin:0;padding:9px 8px;border:1px solid var(--line);border-radius:10px;background:#f8fbfd;color:var(--muted);font-weight:600;font-size:13px;cursor:pointer}
.tabs button.active{background:var(--accent-soft);border-color:rgba(20,112,143,.35);color:#0a4f66}
.pane{display:none}.pane.active{display:block}
label{display:block;font-size:12px;font-weight:600;color:var(--muted);margin:0 0 6px}
input{width:100%;padding:12px;border-radius:10px;border:1px solid var(--line);background:#f8fbfd;color:var(--text);margin:0 0 12px}
.btn{width:100%;padding:11px;border:0;border-radius:10px;background:var(--accent);color:#fff;font-weight:700;cursor:pointer;margin-top:4px}
.btn:disabled{opacity:.6;cursor:wait}
.err{display:none;margin:0 0 12px;padding:10px 12px;border-radius:10px;background:#fdecee;border:1px solid #f3c4cb;color:var(--danger);font-size:13px;line-height:1.4}
.err.show{display:block}
.hint{margin:14px 0 0;font-size:12px;color:var(--muted);line-height:1.5}
.hint a{color:var(--accent);font-weight:600;text-decoration:none}
details{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
summary{cursor:pointer;color:var(--muted);font-size:12px;font-weight:600}
</style></head><body><div class="box">
<div class="eyebrow">SaaS 会员 · 共用授权</div>
<h1>选品作战台</h1>
<p class="lead">用会员账号或授权码进入；与官网会员中心同一套登录。增量比货库 + 选品任务台（云端只读）。</p>
<div id="err" class="err" role="alert"></div>
<div class="tabs" role="tablist">
  <button type="button" class="active" data-tab="account" id="tabAccount">账号登录</button>
  <button type="button" data-tab="code" id="tabCode">授权码</button>
</div>
<div class="pane active" id="paneAccount">
  <label for="username">用户名</label>
  <input id="username" autocomplete="username" placeholder="会员用户名"/>
  <label for="password">密码</label>
  <input id="password" type="password" autocomplete="current-password" placeholder="登录密码" onkeydown="if(event.key==='Enter')doAccount()"/>
  <button class="btn" type="button" id="btnAccount" onclick="doAccount()">登录进入</button>
</div>
<div class="pane" id="paneCode">
  <label for="authCode">授权码</label>
  <input id="authCode" autocomplete="off" placeholder="XHS-XXXX-XXXX-XXXX" onkeydown="if(event.key==='Enter')doCode()"/>
  <button class="btn" type="button" id="btnCode" onclick="doCode()">授权码进入</button>
</div>
<p class="hint">没有账号？可先到 <a href="/member" target="_blank" rel="noopener">会员中心</a> 开通；客服发的授权码也可直接在此登录。</p>
__OPS_GATE__
</div>
<script>
(function(){
  var KEY='xhs_channel_device_id';
  function uid(){
    try{
      var raw=localStorage.getItem(KEY);
      if(!raw||raw.length<8){
        raw=(window.crypto&&crypto.randomUUID)?crypto.randomUUID().replace(/-/g,'').slice(0,32).toUpperCase()
          :(Date.now().toString(36)+Math.random().toString(36).slice(2)).replace(/[^A-Z0-9]/gi,'').slice(0,32).toUpperCase();
        localStorage.setItem(KEY,raw);
      }
      return 'web:'+String(raw).toUpperCase();
    }catch(e){ return 'web:CHANNEL'+String(Date.now()); }
  }
  function showErr(msg){
    var el=document.getElementById('err');
    if(!el) return;
    el.textContent=msg||'登录失败';
    el.classList.add('show');
  }
  function clearErr(){
    var el=document.getElementById('err');
    if(!el) return;
    el.textContent='';
    el.classList.remove('show');
  }
  function setBusy(btn, on){
    if(!btn) return;
    btn.disabled=!!on;
    btn.textContent=on?'登录中…':(btn.id==='btnCode'?'授权码进入':'登录进入');
  }
  document.querySelectorAll('.tabs button').forEach(function(b){
    b.addEventListener('click', function(){
      document.querySelectorAll('.tabs button').forEach(function(x){ x.classList.remove('active'); });
      document.querySelectorAll('.pane').forEach(function(x){ x.classList.remove('active'); });
      b.classList.add('active');
      var pane=document.getElementById(b.dataset.tab==='code'?'paneCode':'paneAccount');
      if(pane) pane.classList.add('active');
      clearErr();
    });
  });
  async function postLogin(url, body, btn){
    clearErr();
    setBusy(btn, true);
    try{
      var r=await fetch(url,{
        method:'POST',
        headers:{'Content-Type':'application/json'},
        credentials:'same-origin',
        body:JSON.stringify(Object.assign({device_id:uid(), device_label:'选品作战台网页'}, body))
      });
      var data=null;
      try{ data=await r.json(); }catch(_e){}
      if(!r.ok){
        var detail=(data&&(data.detail||data.message))||('HTTP '+r.status);
        if(Array.isArray(detail)) detail=detail.map(function(x){return x.msg||JSON.stringify(x);}).join('; ');
        throw new Error(String(detail));
      }
      /* 禁止在 iframe 内再开一层 Hub（会出现双左侧栏） */
      var dest='__PREFIX__/hub/';
      try{
        var n=new URLSearchParams(location.search||'').get('next')||'';
        if(n && n.charAt(0)==='/' && n.indexOf('//')<0) dest=n;
      }catch(_n){}
      try{ (window.top||window).location.href=dest; }
      catch(_t){ location.href=dest; }
    }catch(e){
      showErr(e&&e.message?e.message:'登录失败');
      setBusy(btn, false);
    }
  }
  window.doAccount=function(){
    var u=(document.getElementById('username')||{}).value||'';
    var p=(document.getElementById('password')||{}).value||'';
    if(!u.trim()||!p){ showErr('请输入用户名和密码'); return; }
    postLogin('/api/v1/auth/login',{username:u.trim(),password:p}, document.getElementById('btnAccount'));
  };
  window.doCode=function(){
    var c=(document.getElementById('authCode')||{}).value||'';
    if(c.trim().length<8){ showErr('请输入有效授权码'); return; }
    postLogin('/api/v1/auth/login-code',{auth_code:c.trim()}, document.getElementById('btnCode'));
  };
})();
</script>
</body></html>"""
    ops_block = ""
    if _ops_gate_enabled():
        ops_block = """<details>
  <summary>运维密码（本机内部兜底）</summary>
  <form method="post" action="__PREFIX__/login" target="_top" style="margin-top:12px">
    <label for="opsPassword">访问密码</label>
    <input id="opsPassword" name="password" type="password" placeholder="运维一门一密" autocomplete="off"/>
    <button class="btn" type="submit">密码进入</button>
  </form>
</details>""".replace("__PREFIX__", p)
    return html.replace("__PREFIX__", p).replace("__OPS_GATE__", ops_block)


def _sessions_root() -> str:
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "upload_sessions")


def _session_dir(upload_id: str) -> str:
    safe = "".join(c for c in (upload_id or "") if c.isalnum() or c in "-_")
    if not safe or safe != upload_id:
        raise HTTPException(status_code=400, detail="invalid upload_id")
    return os.path.join(_sessions_root(), safe)


def _read_session_meta(upload_id: str) -> dict[str, Any]:
    meta_path = os.path.join(_session_dir(upload_id), "meta.json")
    if not os.path.isfile(meta_path):
        raise HTTPException(status_code=404, detail="upload session 不存在或已过期")
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    if not isinstance(meta, dict):
        raise HTTPException(status_code=400, detail="session meta 损坏")
    return meta


def _write_session_meta(upload_id: str, meta: dict[str, Any]) -> None:
    meta_path = os.path.join(_session_dir(upload_id), "meta.json")
    tmp = meta_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    os.replace(tmp, meta_path)


def _list_received_chunks(upload_id: str, chunk_count: int) -> list[int]:
    root = _session_dir(upload_id)
    got: list[int] = []
    for i in range(int(chunk_count)):
        if os.path.isfile(os.path.join(root, "chunks", f"{i:06d}.part")):
            got.append(i)
    return got


def _assemble_session_zip(upload_id: str, meta: dict[str, Any]) -> str:
    root = _session_dir(upload_id)
    chunk_count = int(meta.get("chunk_count") or 0)
    size = int(meta.get("size") or 0)
    want_sha = str(meta.get("sha256") or "").strip().lower()
    missing = [i for i in range(chunk_count) if i not in set(_list_received_chunks(upload_id, chunk_count))]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"缺分片 {len(missing)} 个，首个 index={missing[0]}",
        )
    out_zip = os.path.join(root, meta.get("filename") or "assembled.zip")
    h = hashlib.sha256()
    written = 0
    with open(out_zip, "wb") as out:
        for i in range(chunk_count):
            part = os.path.join(root, "chunks", f"{i:06d}.part")
            with open(part, "rb") as inp:
                while True:
                    buf = inp.read(1024 * 1024)
                    if not buf:
                        break
                    out.write(buf)
                    h.update(buf)
                    written += len(buf)
    if written != size:
        raise HTTPException(
            status_code=400,
            detail=f"拼装大小不符：got={written} want={size}",
        )
    digest = h.hexdigest()
    if want_sha and want_sha != digest:
        raise HTTPException(
            status_code=400,
            detail=f"sha256 不符：got={digest} want={want_sha}",
        )
    meta["assembled_sha256"] = digest
    meta["assembled_at"] = datetime.now().isoformat(timespec="seconds")
    _write_session_meta(upload_id, meta)
    return out_zip


def _ingest_channel_board_zip(zip_path: str) -> dict[str, Any]:
    """解压全量看板 zip → channel_boards/{date} + latest + archive（与单次 upload 同口径）。"""
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api.config import get_settings
    try:
        from cloud_deploy.reporting.constants import ARCHIVE_CHANNEL_BOARD
    except ImportError:  # 旧机 constants 未含此符号时兜底，避免 commit 500
        ARCHIVE_CHANNEL_BOARD = "private_channel_board_zip"

    if not str(zip_path).lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")
    if not os.path.isfile(zip_path):
        raise HTTPException(status_code=400, detail="zip 不存在")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-board-")
    try:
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
            has_json = "channel_board.json" in files
            has_html = "index.html" in files
            has_boot_js = "channel_board_data.js" in files
            has_shards = os.path.isfile(os.path.join(root, "shards", "manifest.json"))
            # 全量数据包可跳过壳（保留云端顶栏）：json + shards 即可
            # 旧瘦包 / 整包：index + json + (boot js | shards)
            if has_json and has_shards:
                report_dir = root
                break
            if has_html and has_json and (has_boot_js or has_shards):
                report_dir = root
                break
        if not report_dir:
            raise HTTPException(
                status_code=400,
                detail="zip 内未找到增量商品库看板目录（需 channel_board.json + shards/，或 index.html + channel_board.json + boot js）",
            )

        with open(os.path.join(report_dir, "channel_board.json"), encoding="utf-8") as f:
            marker = json.load(f)
        if not isinstance(marker, dict):
            marker = {}
        report_date = str(marker.get("report_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")
        server_imported = datetime.now().isoformat(timespec="seconds")
        boards_root = _boards_root()
        latest = os.path.join(boards_root, "latest")
        overlay = bool(marker.get("overlay"))
        # 数据包跳壳：禁止 rmtree(latest)，否则现网 index/app.js 被清掉
        if not os.path.isfile(os.path.join(report_dir, "index.html")):
            overlay = True
            marker["overlay"] = True
            marker["data_pack_skip_shell"] = True

        # 壳 overlay：保留线上周期窗/导入时间，禁止把推送时刻写成「新导入」
        if overlay and os.path.isdir(latest):
            prev_marker: dict = {}
            prev_path = os.path.join(latest, "channel_board.json")
            if os.path.isfile(prev_path):
                try:
                    with open(prev_path, encoding="utf-8") as f:
                        prev_marker = json.load(f) or {}
                except Exception:
                    prev_marker = {}
            if not isinstance(prev_marker, dict):
                prev_marker = {}
            keep_keys = (
                "imported_at",
                "cloud_imported_at",
                "generated_at",
                "cycle_window",
                "data_as_of",
                "funnel_kind",
                "cycle_funnel",
                "items_exported",
                "total",
            )
            slim = bool(marker.get("shell_overlay_only"))
            # include_funnel：允许用本包纠正周期窗/导入履历，勿被线上旧窗盖回
            include_funnel = bool(marker.get("include_funnel"))
            funnel_meta_keys = {
                "imported_at",
                "cloud_imported_at",
                "generated_at",
                "cycle_window",
                "data_as_of",
                "funnel_kind",
                "cycle_funnel",
            }
            for k in keep_keys:
                if (
                    include_funnel
                    and k in funnel_meta_keys
                    and marker.get(k) is not None
                ):
                    continue
                if prev_marker.get(k) is not None and (slim or marker.get(k) is None):
                    marker[k] = prev_marker[k]
            marker["shell_overlay_at"] = server_imported
            if not marker.get("imported_at"):
                marker["imported_at"] = server_imported
            if not marker.get("cloud_imported_at"):
                marker["cloud_imported_at"] = marker.get("imported_at") or server_imported
        else:
            marker["imported_at"] = server_imported
            marker["cloud_imported_at"] = server_imported

        marker["report_date"] = report_date
        with open(os.path.join(report_dir, "channel_board.json"), "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False, indent=2)
        funnel_path = os.path.join(report_dir, "cycle_funnel.json")
        slim_skip_funnel = (
            overlay
            and bool(marker.get("shell_overlay_only"))
            and not bool(marker.get("include_funnel"))
        )
        if os.path.isfile(funnel_path) and not slim_skip_funnel:
            try:
                with open(funnel_path, encoding="utf-8") as f:
                    funnel_obj = json.load(f) or {}
            except Exception:
                funnel_obj = {}
            if isinstance(funnel_obj, dict):
                # 纠正窗时保留包内 imported_at；仅缺省才用 marker/server
                if not funnel_obj.get("imported_at"):
                    funnel_obj["imported_at"] = marker.get("imported_at") or server_imported
                if not funnel_obj.get("cloud_imported_at"):
                    funnel_obj["cloud_imported_at"] = (
                        marker.get("cloud_imported_at")
                        or funnel_obj.get("imported_at")
                        or server_imported
                    )
                with open(funnel_path, "w", encoding="utf-8") as f:
                    json.dump(funnel_obj, f, ensure_ascii=False, indent=2)

        # overlay=true：只覆盖 zip 内文件，保留已有 shards/facets（修壳/JS 不必重传 500MB+）
        if overlay and os.path.isdir(latest):
            for root, _dirs, files in os.walk(report_dir):
                for name in files:
                    # 瘦壳禁止覆盖线上漏斗/履历；显式 include_funnel 才放行
                    if (
                        bool(marker.get("shell_overlay_only"))
                        and not bool(marker.get("include_funnel"))
                        and name
                        in (
                            "cycle_funnel.json",
                            "import_history.json",
                        )
                    ):
                        continue
                    src = os.path.join(root, name)
                    rel = os.path.relpath(src, report_dir)
                    dst = os.path.join(latest, rel)
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(src, dst)
            # 写回合并后的 marker（含保留的周期窗）
            try:
                with open(os.path.join(latest, "channel_board.json"), "w", encoding="utf-8") as f:
                    json.dump(marker, f, ensure_ascii=False, indent=2)
            except Exception:
                pass
            dest_live = latest
            # 同步一份到日期目录（有则合并，无则跳过）
            dest_date = os.path.join(boards_root, report_date)
            if os.path.isdir(dest_date):
                for root, _dirs, files in os.walk(report_dir):
                    for name in files:
                        src = os.path.join(root, name)
                        rel = os.path.relpath(src, report_dir)
                        dst = os.path.join(dest_date, rel)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.copy2(src, dst)
        else:
            dest_live = os.path.join(boards_root, report_date)
            os.makedirs(boards_root, exist_ok=True)
            if os.path.isdir(dest_live):
                shutil.rmtree(dest_live)
            shutil.copytree(report_dir, dest_live)

            if os.path.isdir(latest):
                shutil.rmtree(latest)
            shutil.copytree(dest_live, latest)

        archive_dir = get_settings().xhs_report_archive_dir
        os.makedirs(archive_dir, exist_ok=True)
        dest_zip = os.path.join(
            archive_dir, f"channel_board_{report_date.replace('-', '')}.zip"
        )
        shutil.copy2(zip_path, dest_zip)
        h = hashlib.sha256()
        with open(dest_zip, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)

        db.init_db()
        db.upsert_report_archive(
            report_date=report_date,
            archive_type=ARCHIVE_CHANNEL_BOARD,
            storage_path=dest_zip,
            file_name=os.path.basename(dest_zip),
            file_size=int(os.path.getsize(dest_zip)),
            sha256=h.hexdigest(),
            row_count=int(marker.get("items_exported") or marker.get("total") or 0),
            meta={
                "report_kind": "channel_incremental_board",
                "private": True,
                "view_path": "/channel/board/",
                **marker,
            },
        )
        return {
            "ok": True,
            "report_date": report_date,
            "imported_at": server_imported,
            "view_url": "/channel/hub/",
            "live_dir": dest_live,
            "row_count": int(marker.get("items_exported") or 0),
            "cycle_window": marker.get("cycle_window") or "",
            "funnel_kind": marker.get("funnel_kind") or "",
            "sha256": h.hexdigest(),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/channel-board-upload")
async def sync_channel_board_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """兼容旧客户端：单次整包上传（≤CF 限额时可用）。大包请走 upload-session 分片。"""
    filename = os.path.basename(file.filename or "channel-board.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-board-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        return _ingest_channel_board_zip(zip_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/upload-session")
async def sync_upload_session_init(
    body: UploadSessionInitBody,
    _: None = Depends(verify_sync_key),
):
    """开分片续传会话（绕过 Cloudflare 单请求 100MB 上限）。"""
    kind = (body.kind or "channel_board").strip()
    if kind not in (
        "channel_board",
        "channel_workbench",
        "cycle_report",
        "member_custom_zip",
    ):
        raise HTTPException(
            status_code=400,
            detail="kind 仅支持 channel_board|channel_workbench|cycle_report|member_custom_zip",
        )
    filename = os.path.basename(body.filename or f"{kind}.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")
    chunk_size = int(body.chunk_size or _DEFAULT_CHUNK_SIZE)
    chunk_size = max(1024 * 1024, min(chunk_size, _MAX_CHUNK_SIZE))
    size = int(body.size)
    chunk_count = (size + chunk_size - 1) // chunk_size
    upload_id = uuid.uuid4().hex
    root = _session_dir(upload_id)
    os.makedirs(os.path.join(root, "chunks"), exist_ok=True)
    meta = {
        "ok": True,
        "upload_id": upload_id,
        "kind": kind,
        "filename": filename,
        "size": size,
        "sha256": str(body.sha256 or "").strip().lower(),
        "chunk_size": chunk_size,
        "chunk_count": chunk_count,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "expires_at": (datetime.now() + timedelta(hours=_SESSION_TTL_HOURS)).isoformat(
            timespec="seconds"
        ),
        "received": [],
    }
    _write_session_meta(upload_id, meta)
    return {
        "ok": True,
        "upload_id": upload_id,
        "kind": kind,
        "chunk_size": chunk_size,
        "chunk_count": chunk_count,
        "size": size,
        "expires_at": meta["expires_at"],
    }


@router.put("/api/v1/sync/upload-session/{upload_id}/chunk/{index}")
async def sync_upload_session_chunk(
    upload_id: str,
    index: int,
    request: Request,
    _: None = Depends(verify_sync_key),
):
    """上传第 index 片（0-based）；body=原始字节。"""
    meta = _read_session_meta(upload_id)
    chunk_count = int(meta.get("chunk_count") or 0)
    chunk_size = int(meta.get("chunk_size") or _DEFAULT_CHUNK_SIZE)
    if index < 0 or index >= chunk_count:
        raise HTTPException(status_code=400, detail=f"index 越界 0..{chunk_count-1}")
    raw = await request.body()
    if not raw:
        raise HTTPException(status_code=400, detail="空分片")
    is_last = index == chunk_count - 1
    if not is_last and len(raw) != chunk_size:
        raise HTTPException(
            status_code=400,
            detail=f"非末片长度须={chunk_size}，got={len(raw)}",
        )
    if is_last:
        expect = int(meta["size"]) - chunk_size * (chunk_count - 1)
        if len(raw) != expect:
            raise HTTPException(
                status_code=400,
                detail=f"末片长度须={expect}，got={len(raw)}",
            )
    part_path = os.path.join(_session_dir(upload_id), "chunks", f"{index:06d}.part")
    tmp = part_path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, part_path)
    received = _list_received_chunks(upload_id, chunk_count)
    meta["received"] = received
    meta["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _write_session_meta(upload_id, meta)
    return {
        "ok": True,
        "upload_id": upload_id,
        "index": index,
        "bytes": len(raw),
        "received_n": len(received),
        "chunk_count": chunk_count,
    }


@router.get("/api/v1/sync/upload-session/{upload_id}")
async def sync_upload_session_status(
    upload_id: str,
    _: None = Depends(verify_sync_key),
):
    meta = _read_session_meta(upload_id)
    chunk_count = int(meta.get("chunk_count") or 0)
    received = _list_received_chunks(upload_id, chunk_count)
    missing = [i for i in range(chunk_count) if i not in set(received)]
    return {
        "ok": True,
        "upload_id": upload_id,
        "kind": meta.get("kind"),
        "size": meta.get("size"),
        "chunk_size": meta.get("chunk_size"),
        "chunk_count": chunk_count,
        "received": received,
        "missing": missing,
        "complete": not missing,
    }


@router.post("/api/v1/sync/upload-session/{upload_id}/commit")
async def sync_upload_session_commit(
    upload_id: str,
    _: None = Depends(verify_sync_key),
):
    """拼装分片并按 kind 落盘。

    - channel_board → /channel/board/
    - cycle_report → /channel/report/（选品报告整包解压打开）
    - member_custom_zip → report_archives + 会员预览解压缓存
    """
    meta = _read_session_meta(upload_id)
    kind = str(meta.get("kind") or "channel_board")
    zip_path = _assemble_session_zip(upload_id, meta)
    try:
        if kind == "channel_board":
            result = _ingest_channel_board_zip(zip_path)
        elif kind == "cycle_report":
            result = _ingest_cycle_report_zip(zip_path)
        elif kind == "member_custom_zip":
            from cloud_deploy.cloud_api.report_upload_service import ingest_report_zip_file

            result = ingest_report_zip_file(zip_path, force=True)
            if isinstance(result, dict):
                result["ok"] = True
                result["view_url"] = "/channel/report/"
                result["archive_type"] = result.get("archive_type") or "member_custom_zip"
        else:
            raise HTTPException(
                status_code=400,
                detail=f"kind={kind} 暂请用对应单次 upload",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"commit ingest 失败 kind={kind}: {e}") from e
    result["upload_id"] = upload_id
    result["via"] = "upload-session"
    result["kind"] = kind
    # 成功才清会话；失败保留分片便于续传/重 commit
    shutil.rmtree(_session_dir(upload_id), ignore_errors=True)
    return result


@router.post("/api/v1/sync/channel-workbench-upload")
async def sync_channel_workbench_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """本机 8765 任务台静态包（home_workbench + home_snap）→ /channel/workbench/。"""
    filename = os.path.basename(file.filename or "channel-workbench.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-workbench-")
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
        for root, dirs, files in os.walk(extract_root):
            if "index.html" in files and "snap" in dirs:
                report_dir = root
                break
            if "index.html" in files and "workbench.json" in files:
                report_dir = root
                break
        if not report_dir:
            raise HTTPException(status_code=400, detail="zip 内未找到任务台目录（需 index.html + snap/）")

        marker_path = os.path.join(report_dir, "workbench_cloud.json")
        marker: dict[str, Any] = {}
        if os.path.isfile(marker_path):
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f) or {}
        report_date = str(marker.get("report_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")

        wb_root = _workbench_root()
        dest_live = os.path.join(wb_root, report_date)
        os.makedirs(wb_root, exist_ok=True)
        if os.path.isdir(dest_live):
            shutil.rmtree(dest_live)
        shutil.copytree(report_dir, dest_live)

        latest = os.path.join(wb_root, "latest")
        if os.path.isdir(latest):
            shutil.rmtree(latest)
        shutil.copytree(dest_live, latest)

        return {
            "ok": True,
            "report_date": report_date,
            "view_url": "/channel/workbench/",
            "live_dir": dest_live,
            "hub_url": "/channel/hub/",
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _ingest_note_board_zip(zip_path: str) -> dict[str, Any]:
    """爆款笔记静态包 → note_boards/{date}+latest；对外 /channel/notes/。"""
    if not str(zip_path).lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")
    if not os.path.isfile(zip_path):
        raise HTTPException(status_code=400, detail="zip 不存在")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-notes-")
    try:
        extract_root = os.path.join(tmp_dir, "extract")
        os.makedirs(extract_root, exist_ok=True)
        from cloud_deploy.cloud_api.zip_safe import safe_extractall

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                safe_extractall(zf, extract_root)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        report_dir = ""
        for root, dirs, files in os.walk(extract_root):
            if "index.html" in files and "shards" in dirs:
                report_dir = root
                break
            if "index.html" in files and "note_board_cloud.json" in files:
                report_dir = root
                break
        if not report_dir:
            raise HTTPException(
                status_code=400,
                detail="zip 内未找到爆款笔记目录（需 index.html + shards/）",
            )

        man_path = os.path.join(report_dir, "shards", "manifest.json")
        if not os.path.isfile(man_path):
            raise HTTPException(status_code=400, detail="缺 shards/manifest.json")
        try:
            with open(man_path, encoding="utf-8") as f:
                man = json.load(f) or {}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"manifest 无法解析: {e}") from e
        if isinstance(man, dict) and (man.get("slim") or man.get("full_coverage") is False):
            raise HTTPException(status_code=400, detail="拒绝非全量/瘦包笔记 manifest")

        marker_path = os.path.join(report_dir, "note_board_cloud.json")
        marker: dict[str, Any] = {}
        if os.path.isfile(marker_path):
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f) or {}
        report_date = str(marker.get("report_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")

        nb_root = _note_boards_root()
        dest_live = os.path.join(nb_root, report_date)
        os.makedirs(nb_root, exist_ok=True)
        if os.path.isdir(dest_live):
            shutil.rmtree(dest_live)
        shutil.copytree(report_dir, dest_live)

        latest = os.path.join(nb_root, "latest")
        if os.path.isdir(latest):
            shutil.rmtree(latest)
        shutil.copytree(dest_live, latest)

        items_n = 0
        try:
            items_n = int(man.get("items_exported") or man.get("items_total") or 0)
        except Exception:
            items_n = 0

        return {
            "ok": True,
            "report_date": report_date,
            "view_url": "/channel/notes/",
            "live_dir": dest_live,
            "hub_url": "/channel/hub/?view=ops&lane=notes",
            "items_exported": items_n,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/channel-notes-upload")
async def sync_channel_notes_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """本机爆款笔记静态包 → /channel/notes/（独立 note_boards，勿盖商品 channel_boards）。"""
    filename = os.path.basename(file.filename or "channel-notes.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-notes-up-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        return _ingest_note_board_zip(zip_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _ingest_store_board_zip(zip_path: str) -> dict[str, Any]:
    """店铺信息静态包 → store_boards/{date}+latest；对外 /channel/stores/。"""
    if not str(zip_path).lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")
    if not os.path.isfile(zip_path):
        raise HTTPException(status_code=400, detail="zip 不存在")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-stores-")
    try:
        extract_root = os.path.join(tmp_dir, "extract")
        os.makedirs(extract_root, exist_ok=True)
        from cloud_deploy.cloud_api.zip_safe import safe_extractall

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                safe_extractall(zf, extract_root)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        report_dir = ""
        for root, dirs, files in os.walk(extract_root):
            if "index.html" in files and "shards" in dirs:
                report_dir = root
                break
            if "index.html" in files and "store_board_cloud.json" in files:
                report_dir = root
                break
        if not report_dir:
            raise HTTPException(
                status_code=400,
                detail="zip 内未找到店铺信息目录（需 index.html + shards/）",
            )

        man_path = os.path.join(report_dir, "shards", "manifest.json")
        if not os.path.isfile(man_path):
            raise HTTPException(status_code=400, detail="缺 shards/manifest.json")
        try:
            with open(man_path, encoding="utf-8") as f:
                man = json.load(f) or {}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"manifest 无法解析: {e}") from e
        if isinstance(man, dict) and (man.get("slim") or man.get("full_coverage") is False):
            raise HTTPException(status_code=400, detail="拒绝非全量/瘦包店铺 manifest")

        marker_path = os.path.join(report_dir, "store_board_cloud.json")
        marker: dict[str, Any] = {}
        if os.path.isfile(marker_path):
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f) or {}
        report_date = str(marker.get("report_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")

        sb_root = _store_boards_root()
        dest_live = os.path.join(sb_root, report_date)
        os.makedirs(sb_root, exist_ok=True)
        if os.path.isdir(dest_live):
            shutil.rmtree(dest_live)
        shutil.copytree(report_dir, dest_live)

        latest = os.path.join(sb_root, "latest")
        if os.path.isdir(latest):
            shutil.rmtree(latest)
        shutil.copytree(dest_live, latest)

        items_n = 0
        try:
            items_n = int(man.get("items_exported") or man.get("items_total") or 0)
        except Exception:
            items_n = 0

        return {
            "ok": True,
            "report_date": report_date,
            "view_url": "/channel/stores/",
            "live_dir": dest_live,
            "hub_url": "/channel/hub/?view=ops&lane=stores",
            "items_exported": items_n,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/channel-stores-upload")
async def sync_channel_stores_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """本机店铺信息静态包 → /channel/stores/（独立 store_boards）。"""
    filename = os.path.basename(file.filename or "channel-stores.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-channel-stores-up-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        return _ingest_store_board_zip(zip_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _ingest_cycle_report_zip(zip_path: str) -> dict[str, Any]:
    """选品报告整包 → /channel/report/（解压打开；同套 index.html + data.js）。"""
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api.config import get_settings
    try:
        from cloud_deploy.reporting.constants import ARCHIVE_CYCLE_REPORT
    except ImportError:
        ARCHIVE_CYCLE_REPORT = "private_cycle_report_zip"

    if not str(zip_path).lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")
    if not os.path.isfile(zip_path):
        raise HTTPException(status_code=400, detail="zip 不存在")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-cycle-report-")
    try:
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
            has_marker = (
                "cycle_report_full_cloud.json" in files or "cycle_report_cloud.json" in files
            )
            if "index.html" in files and "data.js" in files and has_marker:
                report_dir = root
                break
        # 兼容：顶层就是选品报告目录（无 marker 时补写）
        if not report_dir:
            for root, _dirs, files in os.walk(extract_root):
                if "index.html" in files and "data.js" in files:
                    report_dir = root
                    break
        if not report_dir:
            raise HTTPException(
                status_code=400,
                detail="zip 内未找到选品报告（需 index.html + data.js）",
            )

        marker_path = os.path.join(report_dir, "cycle_report_full_cloud.json")
        if not os.path.isfile(marker_path):
            marker_path = os.path.join(report_dir, "cycle_report_cloud.json")
        marker: dict[str, Any] = {}
        if os.path.isfile(marker_path):
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f) or {}
        if not isinstance(marker, dict):
            marker = {}
        report_date = str(marker.get("report_date") or "")[:10]
        if not report_date:
            report_date = datetime.now().strftime("%Y-%m-%d")
        server_imported = datetime.now().isoformat(timespec="seconds")
        pack_id = _cycle_pack_id({**marker, "report_date": report_date})
        marker["imported_at"] = server_imported
        marker["cloud_imported_at"] = server_imported
        marker["report_date"] = report_date
        marker["pack_id"] = pack_id
        marker["view_path"] = f"/channel/report/p/{pack_id}/"
        marker["product"] = marker.get("product") or "productanalyzer_full_pack"
        marker["pack_kind"] = marker.get("pack_kind") or "selection_report_full"
        with open(marker_path, "w", encoding="utf-8") as f:
            json.dump(marker, f, ensure_ascii=False, indent=2)
        compat = os.path.join(report_dir, "cycle_report_cloud.json")
        if os.path.abspath(compat) != os.path.abspath(marker_path):
            with open(compat, "w", encoding="utf-8") as f:
                json.dump(marker, f, ensure_ascii=False, indent=2)

        dl_name = str(marker.get("download_name") or "cycle_report_cloud.zip")
        embedded_zip = os.path.join(report_dir, dl_name)
        fallback_zip = os.path.join(report_dir, "cycle_report_cloud.zip")
        if not os.path.isfile(embedded_zip) and not os.path.isfile(fallback_zip):
            shutil.copy2(zip_path, fallback_zip)

        cr_root = _cycle_report_root()
        dest_live = os.path.join(cr_root, pack_id)
        os.makedirs(cr_root, exist_ok=True)
        if os.path.isdir(dest_live):
            shutil.rmtree(dest_live)
        shutil.copytree(report_dir, dest_live)

        latest = os.path.join(cr_root, "latest")
        if os.path.isdir(latest):
            shutil.rmtree(latest)
        shutil.copytree(dest_live, latest)

        # 同逻辑包名的旧日期目录 / 续传分片目录一并清掉，只留这一份
        _prune_cycle_pack_siblings(pack_id, keep_dirs={pack_id, "latest"})

        archive_dir = get_settings().xhs_report_archive_dir
        os.makedirs(archive_dir, exist_ok=True)
        dest_zip = os.path.join(
            archive_dir, f"cycle_report_hub_{report_date.replace('-', '')}.zip"
        )
        src_full = embedded_zip if os.path.isfile(embedded_zip) else fallback_zip
        if os.path.isfile(src_full):
            shutil.copy2(src_full, dest_zip)
        else:
            shutil.copy2(zip_path, dest_zip)
        h = hashlib.sha256()
        with open(dest_zip, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)

        db.init_db()
        db.upsert_report_archive(
            report_date=report_date,
            archive_type=ARCHIVE_CYCLE_REPORT,
            storage_path=dest_zip,
            file_name=os.path.basename(dest_zip),
            file_size=int(os.path.getsize(dest_zip)),
            sha256=h.hexdigest(),
            row_count=int(marker.get("full_count") or marker.get("cloud_count") or 0),
            meta={
                "report_kind": "cycle_report_full_pack",
                "private": True,
                "view_path": f"/channel/report/p/{pack_id}/",
                "product": "productanalyzer_full_pack",
                **marker,
            },
        )
        download_url = (
            f"/channel/report/p/{pack_id}/{dl_name}"
            if os.path.isfile(os.path.join(dest_live, dl_name))
            else f"/channel/report/p/{pack_id}/cycle_report_cloud.zip"
        )
        return {
            "ok": True,
            "report_date": report_date,
            "pack_id": pack_id,
            "imported_at": server_imported,
            "view_url": f"/channel/report/p/{pack_id}/",
            "list_url": "/channel/report/",
            "hub_url": "/channel/hub/",
            "download_url": download_url,
            "live_dir": dest_live,
            "cloud_count": int(marker.get("cloud_count") or marker.get("full_count") or 0),
            "full_count": int(marker.get("full_count") or 0),
            "source_name": marker.get("source_name") or "",
            "product": "productanalyzer_full_pack",
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/channel-cycle-report-upload")
async def sync_channel_cycle_report_upload(
    file: UploadFile = File(...),
    _: None = Depends(verify_sync_key),
):
    """周期/选品报告整包 → /channel/report/（小包直传；大包请走 upload-session kind=cycle_report）。"""
    filename = os.path.basename(file.filename or "cycle_report_cloud.zip")
    if not filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="仅支持 zip")

    tmp_dir = tempfile.mkdtemp(prefix="xhs-cycle-report-")
    zip_path = os.path.join(tmp_dir, filename)
    try:
        with open(zip_path, "wb") as out:
            shutil.copyfileobj(file.file, out)
        return _ingest_cycle_report_zip(zip_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.post("/api/v1/sync/board-inventory-upsert")
def sync_board_inventory_upsert(
    body: BoardInventoryUpsertBody,
    _: None = Depends(verify_sync_key),
):
    """本机 board_inventory_goods → 云端 PG（同构；禁止搬热库全表）。"""
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    if not body.rows and not body.final_batch and not body.meta:
        raise HTTPException(status_code=400, detail="rows 为空")
    if len(body.rows) > 5000:
        raise HTTPException(status_code=400, detail="单批最多 5000 行")

    from cloud_deploy.cloud_api.board_inventory_sync_service import apply_board_inventory_batch
    from cloud_deploy.cloud_api.database_pg import _conn, init_db

    init_db()
    conn = _conn()
    try:
        return apply_board_inventory_batch(
            conn,
            body.rows,
            meta=body.meta or None,
            final_batch=bool(body.final_batch),
        )
    finally:
        conn.close()


@router.get("/api/v1/sync/board-inventory-stats")
def sync_board_inventory_stats(_: None = Depends(verify_sync_key)):
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    from cloud_deploy.cloud_api.board_inventory_sync_service import board_inventory_stats
    from cloud_deploy.cloud_api.database_pg import _conn, init_db

    init_db()
    conn = _conn()
    try:
        return board_inventory_stats(conn)
    finally:
        conn.close()


@router.get("/", response_class=HTMLResponse)
@router.get("/channel", response_class=HTMLResponse)
@router.get("/channel/", response_class=HTMLResponse)
def channel_gate(request: Request):
    # 根路径 / 仅服务 channel.* 子域，避免抢其它 Host 的首页
    if request.url.path in ("/", "") and not _is_channel_host(request):
        raise HTTPException(status_code=404, detail="Not Found")
    p = _ui_prefix(request)
    if _cookie_ok(request):
        return RedirectResponse(url=f"{p}/hub/", status_code=302)
    return _gate_response(request, p)


@router.get("/hub", response_class=HTMLResponse)
@router.get("/hub/", response_class=HTMLResponse)
@router.get("/channel/hub", response_class=HTMLResponse)
@router.get("/channel/hub/", response_class=HTMLResponse)
def channel_hub(request: Request):
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        # 未登录直接出一门页（200），禁止再 302 回 /，避免与 gate「已登录→/hub/」形成死循环
        return _gate_response(request, p)
    return HTMLResponse(_hub_html(p), headers={**_NO_STORE, "X-Channel-Board": "1"})


@router.post("/login")
@router.post("/channel/login")
async def channel_login(request: Request):
    from cloud_deploy.cloud_api.auth import (
        clear_auth_fails,
        client_ip,
        rate_limit_auth,
        record_auth_fail,
    )

    p = _ui_prefix(request)
    expect = _token()
    if not expect:
        return HTMLResponse(
            "<h3 style='font-family:sans-serif;color:#b12e3c'>运维一门未配置</h3>"
            "<p style='font-family:sans-serif;color:#3d4f63'>请在服务器设置 XHS_CHANNEL_BOARD_PASSWORD</p>"
            f"<a href='{p}/'>返回</a>",
            status_code=503,
        )
    ip = client_ip(request)
    try:
        rate_limit_auth(ip, bucket="channel-ops")
    except HTTPException as e:
        return HTMLResponse(
            f"<h3 style='font-family:sans-serif;color:#b12e3c'>{e.detail}</h3>"
            f"<a href='{p}/'>返回</a>",
            status_code=int(e.status_code or 429),
        )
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

    got = _token(password)
    if not got or not hmac.compare_digest(got, expect):
        record_auth_fail(ip, bucket="channel-ops")
        return HTMLResponse(
            "<h3 style='font-family:sans-serif;color:#b12e3c'>密码错误</h3>"
            f"<a href='{p}/'>返回</a>",
            status_code=401,
        )
    clear_auth_fails(ip, bucket="channel-ops")
    resp = RedirectResponse(url=f"{p}/hub/", status_code=302)
    resp.set_cookie(
        key="channel_board_auth",
        value=expect,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=86400 * 14,
        path="/",
    )
    return resp


@router.get("/board/{path:path}")
@router.get("/board")
@router.get("/board/")
@router.get("/channel/board/{path:path}")
@router.get("/channel/board")
@router.get("/channel/board/")
def channel_board_files(request: Request, path: str = ""):
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        # embed/iframe 内禁止 302/顶跳登录门（会嵌套双侧栏，或把 Hub 默认比货劫持成提交搜词死循环）
        embed = (request.query_params.get("embed") or "") == "1"
        dest_hdr = (request.headers.get("sec-fetch-dest") or "").lower()
        if embed or dest_hdr == "iframe":
            html = (
                "<!DOCTYPE html><html><head><meta charset='utf-8'/>"
                "<title>需要登录</title></head><body>"
                "<p style='font:14px/1.5 sans-serif;padding:24px;color:#3d4f63'>"
                "需要登录选品作战台后，再从左侧打开本页。"
                "<br/><a href='"
                + (p or "/channel")
                + "/hub/?view=ops' target='_top' rel='noopener' "
                "style='color:#14708f;font-weight:700'>回比货入口</a>"
                "</p></body></html>"
            )
            return HTMLResponse(html, headers={**_NO_STORE, "X-Channel-Board": "1"})
        return RedirectResponse(url=f"{p}/", status_code=302)
    slash = _trailing_slash_redirect(request, p, "board")
    if slash is not None:
        return slash
    root = os.path.join(_boards_root(), "latest")
    if not os.path.isdir(root):
        return HTMLResponse(
            "<h3>看板尚未上传</h3><p>请本机生成后运行 publish_channel_board_cloud.py</p>",
            status_code=404,
        )
    rel = (path or "").strip().lstrip("/")
    if not rel or rel.endswith("/"):
        rel = "index.html"
    target = _safe_file(root, rel)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        target,
        media_type=_media_type(rel),
        headers=_board_file_cache_headers(rel),
    )


@router.api_route("/workbench/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
@router.api_route("/workbench/api", methods=["GET", "POST"])
@router.api_route("/channel/workbench/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
@router.api_route("/channel/workbench/api", methods=["GET", "POST"])
async def channel_workbench_api_stub(request: Request, path: str = ""):
    """云端任务台：默认只读 stub；关心货 shortlist 例外（与 /api/workbench-shortlist 同源）。"""
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        return RedirectResponse(url=f"{p}/", status_code=302)
    rel = (path or "").strip().lstrip("/")
    # 旧壳把 /api/workbench-shortlist 改写成 /workbench/api/workbench-shortlist
    if rel == "workbench-shortlist" or rel.startswith("workbench-shortlist?"):
        return await channel_workbench_shortlist_api(request)
    return JSONResponse(
        {
            "ok": False,
            "cloud_readonly": True,
            "error": "云端任务台为只读静态快照；人判/可搬/钻取请回本机 http://127.0.0.1:8765/",
            "path": path or "",
            "items": [],
            "series": {},
        },
        headers=_NO_STORE,
    )


@router.get("/workbench/{path:path}")
@router.get("/workbench")
@router.get("/workbench/")
@router.get("/channel/workbench/{path:path}")
@router.get("/channel/workbench")
@router.get("/channel/workbench/")
def channel_workbench_files(request: Request, path: str = ""):
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        return RedirectResponse(url=f"{p}/", status_code=302)
    slash = _trailing_slash_redirect(request, p, "workbench")
    if slash is not None:
        return slash
    root = os.path.join(_workbench_root(), "latest")
    if not os.path.isdir(root):
        return HTMLResponse(
            "<h3>任务台尚未上传</h3>"
            "<p>请本机运行 <code>python tools/publish_channel_workbench_cloud.py</code></p>"
            f"<p><a href='{p}/hub/'>返回入口</a></p>",
            status_code=404,
        )
    rel = (path or "").strip().lstrip("/")
    if not rel or rel.endswith("/"):
        rel = "index.html"
    if rel == "index.html":
        board_home = os.path.join(_boards_root(), "latest", "home_workbench.html")
        if os.path.isfile(board_home):
            return FileResponse(
                board_home,
                media_type="text/html; charset=utf-8",
                headers={**_NO_STORE, "X-Channel-Board": "1"},
            )
    target = _safe_file(root, rel)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        target,
        media_type=_media_type(rel),
        headers=_board_file_cache_headers(rel),
    )


def _notes_rel_wants_data(rel: str) -> bool:
    """分片/曲线等数据请求：禁止 302 成登录 HTML（前端会 JSON.parse 炸）。"""
    low = (rel or "").strip().lstrip("/").lower()
    if not low:
        return False
    return low.endswith((".json", ".js", ".css", ".map", ".woff2", ".png", ".jpg", ".webp"))


def _serve_note_board_file(request: Request, path: str = "", *, api_style: bool = False):
    """爆款笔记静态文件：note_boards/latest。api_style 时未登录/缺文件一律 JSON。"""
    p = _ui_prefix(request)
    rel = (path or "").strip().lstrip("/")
    wants_data = _notes_rel_wants_data(rel) or api_style
    if not _cookie_ok(request):
        if wants_data:
            raise HTTPException(status_code=401, detail="未登录")
        return RedirectResponse(url=f"{p}/", status_code=302)
    if not api_style:
        slash = _trailing_slash_redirect(request, p, "notes")
        if slash is not None:
            return slash
    root = os.path.join(_note_boards_root(), "latest")
    if not os.path.isdir(root):
        if wants_data:
            raise HTTPException(status_code=404, detail="note board not uploaded")
        return HTMLResponse(
            "<h3>爆款笔记尚未上传</h3>"
            "<p>请本机运行 <code>python tools/run_note_board_cloud_publish.py</code></p>"
            f"<p><a href='{p}/hub/?view=ops'>返回比货</a></p>",
            status_code=404,
        )
    # 禁止把 *.json 误落到 index.html（nginx/旧 SPA 回退同源症状）
    if not rel or (rel.endswith("/") and not wants_data):
        rel = "index.html"
    # 防逆向：禁止非高阶会员直接静态下载全量 hot_note_skus.json（必须走 /api/v1/hot-skus 后端物理截断分页）
    if os.path.basename(rel).lower() == "hot_note_skus.json" and not _has_pro_access(request):
        raise HTTPException(status_code=403, detail="需高阶版或管理员权限")
    if rel.endswith("/") and wants_data:
        raise HTTPException(status_code=404, detail="not found")
    target = _safe_file(root, rel)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="not found")
    # 双保险：数据路径不得回 HTML 壳
    if wants_data and str(target).lower().endswith((".html", ".htm")):
        raise HTTPException(status_code=404, detail="not a data file")
    # 防逆向：普通会员拉 shards/items_*.json → 剥离笔记挂品 + SVIP 高阶字段（磁盘缓存）
    base_name = os.path.basename(rel)
    if base_name.startswith("items_") and base_name.endswith(".json") and not _has_pro_access(request):
        try:
            cache_dir = os.path.join(os.path.dirname(target), ".public_member_lite")
            os.makedirs(cache_dir, exist_ok=True)
            cached = os.path.join(cache_dir, base_name)
            if (not os.path.isfile(cached)) or (os.path.getmtime(cached) < os.path.getmtime(target)):
                with open(target, "r", encoding="utf-8") as rf:
                    obj = json.load(rf)
                for it in obj.get("items") or []:
                    if isinstance(it, dict):
                        _strip_public_member_item_fields(it)
                tmp_c = cached + ".tmp"
                with open(tmp_c, "w", encoding="utf-8") as wf:
                    json.dump(obj, wf, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp_c, cached)
            target = cached
        except Exception:
            pass
    return FileResponse(
        target,
        media_type=_media_type(rel),
        headers=_board_file_cache_headers(rel),
    )


@router.get("/notes/{path:path}")
@router.get("/notes")
@router.get("/notes/")
@router.get("/channel/notes/{path:path}")
@router.get("/channel/notes")
@router.get("/channel/notes/")
def channel_notes_files(request: Request, path: str = ""):
    """爆款笔记静态栏（Hub boardLane=notes）；数据根 = note_boards/latest。"""
    return _serve_note_board_file(request, path, api_style=False)


@router.get("/api/notes-board/{path:path}")
@router.get("/channel/api/notes-board/{path:path}")
def channel_notes_board_api_files(request: Request, path: str = ""):
    """笔记分片备用入口（走 /api，避开部分 nginx 把 /notes/*.json 回成 HTML）。"""
    return _serve_note_board_file(request, path, api_style=True)


def _serve_store_board_file(request: Request, path: str = "", *, api_style: bool = False):
    """店铺信息静态文件：store_boards/latest。"""
    p = _ui_prefix(request)
    rel = (path or "").strip().lstrip("/")
    wants_data = _notes_rel_wants_data(rel) or api_style
    if not _cookie_ok(request):
        if wants_data:
            raise HTTPException(status_code=401, detail="未登录")
        return RedirectResponse(url=f"{p}/", status_code=302)
    if not api_style:
        slash = _trailing_slash_redirect(request, p, "stores")
        if slash is not None:
            return slash
    root = os.path.join(_store_boards_root(), "latest")
    if not os.path.isdir(root):
        if wants_data:
            raise HTTPException(status_code=404, detail="store board not uploaded")
        return HTMLResponse(
            "<h3>店铺信息尚未上传</h3>"
            "<p>请本机运行 <code>python tools/publish_store_board_cloud.py</code></p>"
            f"<p><a href='{p}/hub/?view=ops'>返回比货</a></p>",
            status_code=404,
        )
    if not rel or (rel.endswith("/") and not wants_data):
        rel = "index.html"
    # 防逆向（P0）：爆发店透视 mode=surge_pro 仅高阶版/管理员可访问
    is_pro = _has_pro_access(request)
    if (request.query_params.get("mode") or "").strip().lower() == "surge_pro" and not is_pro:
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/><meta name='viewport' content='width=device-width,initial-scale=1'/>"
            "<title>爆发店透视 · 高阶版专属</title>"
            "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;color:#0f172a}"
            ".card{max-width:440px;padding:28px 26px;background:#fff;border:1px solid #e2e8f0;border-radius:14px;box-shadow:0 12px 32px rgba(15,23,42,.08);text-align:center}"
            ".tag{display:inline-block;padding:3px 10px;border-radius:999px;background:#fef3c7;color:#92400e;font-size:12px;font-weight:700;margin-bottom:10px}"
            "h2{margin:0 0 10px;font-size:18px}p{margin:0;font-size:13.5px;color:#475569;line-height:1.65}</style></head>"
            "<body><div class='card'><div class='tag'>PRO 高阶版专属</div><h2>爆发店透视已锁定</h2>"
            "<p>「爆发店透视」提供头部爆发店铺 Top20 爆品拆解与异动信号，仅对高阶版（PRO/SVIP）与管理员开放。<br/>如需解锁全量高阶功能，请联系升级高阶版。</p></div></body></html>",
            status_code=200,
            headers=_NO_STORE,
        )
    if rel.endswith("/") and wants_data:
        raise HTTPException(status_code=404, detail="not found")
    target = _safe_file(root, rel)
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="not found")
    if wants_data and str(target).lower().endswith((".html", ".htm")):
        raise HTTPException(status_code=404, detail="not a data file")
    # 防逆向（P0）：非高阶会员拉取店铺分片时，后端物理剥离 burst_top20 等爆发店 PRO 字段
    if not is_pro and rel.lower().endswith(".json") and (
        "shards/" in rel.lower() or os.path.basename(rel).lower().startswith("items_")
    ):
        try:
            with open(target, encoding="utf-8") as f:
                data = json.load(f)
            rows = data if isinstance(data, list) else (data.get("items") if isinstance(data, dict) else None)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        for k in list(row.keys()):
                            if k == "burst_top20" or k.startswith("surge_") or k.startswith("burst_"):
                                row.pop(k, None)
            return JSONResponse(data, headers=_NO_STORE)
        except Exception:
            pass
    return FileResponse(
        target,
        media_type=_media_type(rel),
        headers=_board_file_cache_headers(rel),
    )


@router.get("/stores/{path:path}")
@router.get("/stores")
@router.get("/stores/")
@router.get("/channel/stores/{path:path}")
@router.get("/channel/stores")
@router.get("/channel/stores/")
def channel_stores_files(request: Request, path: str = ""):
    """店铺信息静态栏（Hub boardLane=stores）。"""
    return _serve_store_board_file(request, path, api_style=False)


@router.get("/api/stores-board/{path:path}")
@router.get("/channel/api/stores-board/{path:path}")
def channel_stores_board_api_files(request: Request, path: str = ""):
    """店铺分片备用入口（走 /api）。"""
    return _serve_store_board_file(request, path, api_style=True)


class StoreDeepWatchBody(BaseModel):
    store_id: str = Field(..., min_length=1)
    sales_delta: int = 0
    hidden_delta_gap: int = 0


@router.post("/api/store-deep-watch")
@router.post("/channel/api/store-deep-watch")
async def channel_store_deep_watch_add(request: Request, body: StoreDeepWatchBody):
    """店铺看板 · 手动加入全店深采监控池（写热库 PG）。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    sid = str(body.store_id or "").strip()
    if not sid:
        raise HTTPException(status_code=400, detail="store_id_required")
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="XHS_DATABASE_URL 未配置")
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db

        init_db()
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS store_deep_watch_pool (
                        store_id            TEXT PRIMARY KEY,
                        source              TEXT NOT NULL DEFAULT 'auto_surge',
                        sales_delta         INT NOT NULL DEFAULT 0,
                        hidden_delta_gap    INT NOT NULL DEFAULT 0,
                        fans_delta          INT NOT NULL DEFAULT 0,
                        surge_level         TEXT NOT NULL DEFAULT 'normal',
                        added_at            TIMESTAMPTZ DEFAULT NOW(),
                        last_deep_crawled_at TIMESTAMPTZ,
                        status              TEXT NOT NULL DEFAULT 'pending'
                    )
                    """
                )
                cur.execute(
                    """
                    INSERT INTO store_deep_watch_pool (
                      store_id, source, sales_delta, hidden_delta_gap, status, added_at
                    ) VALUES (%s, 'manual', %s, %s, 'pending', NOW())
                    ON CONFLICT (store_id) DO UPDATE SET
                      source = 'manual',
                      status = 'pending',
                      sales_delta = GREATEST(store_deep_watch_pool.sales_delta, EXCLUDED.sales_delta),
                      hidden_delta_gap = GREATEST(store_deep_watch_pool.hidden_delta_gap, EXCLUDED.hidden_delta_gap)
                    """,
                    (sid, int(body.sales_delta or 0), int(body.hidden_delta_gap or 0)),
                )
            conn.commit()
        finally:
            conn.close()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)[:200]) from e
    return JSONResponse({"ok": True, "store_id": sid})


def _member_user_from_request(request: Request) -> dict | None:
    """登录会员（非运维 ops）；监控名单权威 = member_watchlist。"""
    if _ops_cookie_ok(request):
        return None
    token = resolve_member_token(None, request)
    if not token:
        return None
    try:
        user = user_from_token(token)
        if not user or not user.get("id"):
            return None
        if not _member_channel_allowed(int(user["id"])):
            return None
        return user
    except Exception:
        return None


@router.api_route("/api/workbench-shortlist", methods=["GET", "POST"])
@router.api_route("/channel/api/workbench-shortlist", methods=["GET", "POST"])
async def channel_workbench_shortlist_api(request: Request):
    """比货勾选 → 加入监控。

    会员登录：读写 **member_watchlist**（与监控商品页同源，避免加入后查不到）。
    运维 cookie：仍走文件短名单（运维不消费监控数据）。
    """
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    from cloud_deploy.cloud_api import channel_workbench_shortlist as wbs
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api.member_watch_metrics import DEFAULT_PAGE_SIZE, MAX_MEMBER_WATCHLIST

    owner = _shortlist_owner(request)
    member = _member_user_from_request(request)

    if request.method == "GET":
        if member is not None and hasattr(db, "list_member_watchlist_page"):
            off = 0
            lim = DEFAULT_PAGE_SIZE
            try:
                off = max(0, int(request.query_params.get("offset") or 0))
            except Exception:
                off = 0
            try:
                lim = max(1, min(int(request.query_params.get("limit") or DEFAULT_PAGE_SIZE), MAX_MEMBER_WATCHLIST))
            except Exception:
                lim = DEFAULT_PAGE_SIZE
            page = db.list_member_watchlist_page(int(member["id"]), offset=off, limit=lim)
            page["store"] = "member_watchlist"
            page["max_items"] = MAX_MEMBER_WATCHLIST
            return JSONResponse(page, headers=_NO_STORE)
        data = wbs.list_shortlist(owner)
        items = data.get("items") or []
        if items and hasattr(db, "compute_watch_metrics_for_ids"):
            try:
                gids = [str(it.get("goods_id") or "").strip() for it in items if isinstance(it, dict) and it.get("goods_id")]
                mres = db.compute_watch_metrics_for_ids(gids)
                mmap = (mres or {}).get("items") or {}
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    m = mmap.get(str(it.get("goods_id") or "").strip())
                    if isinstance(m, dict):
                        for k, v in m.items():
                            if v is not None and (k not in it or it.get(k) in (None, "", 0)):
                                it[k] = v
                        if m.get("sold_num") is not None:
                            it["sold_num"] = m["sold_num"]
                        if m.get("track_mini_series"):
                            it["track_mini_series"] = m["track_mini_series"]
            except Exception:
                pass
        return JSONResponse(data, headers=_NO_STORE)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    action = str(body.get("action") or "add").strip().lower()
    if action in ("remove", "batch_remove"):
        gids = body.get("goods_ids") if isinstance(body.get("goods_ids"), list) else []
        gid = str(body.get("goods_id") or "").strip()
        if gid and gid not in gids:
            gids = [gid] + list(gids)
        gids = [str(g).strip() for g in gids if str(g).strip()]
        if member is not None and hasattr(db, "delete_member_watchlist"):
            removed = db.delete_member_watchlist(int(member["id"]), gids)
            for g in gids:
                try:
                    wbs.remove_item(owner, g)
                except Exception:
                    pass
            payload = {
                "ok": True,
                "removed": gids[0] if len(gids) == 1 and removed else None,
                "removed_count": int(removed or 0),
                "count": None,
                "store": "member_watchlist",
            }
            if hasattr(db, "list_member_watchlist_page"):
                page = db.list_member_watchlist_page(int(member["id"]), offset=0, limit=1)
                payload["count"] = int(page.get("total") or 0)
                payload["remaining"] = max(0, MAX_MEMBER_WATCHLIST - int(page.get("total") or 0))
        else:
            last_res: dict = {"ok": True, "removed_count": 0}
            for g in gids:
                r = wbs.remove_item(owner, g)
                if r.get("ok"):
                    last_res["removed_count"] = int(last_res.get("removed_count") or 0) + 1
                last_res["count"] = r.get("count")
            payload = last_res
    elif action in ("toggle_track", "batch_track"):
        gids = body.get("goods_ids") if isinstance(body.get("goods_ids"), list) else []
        gid = str(body.get("goods_id") or "").strip()
        if gid and gid not in gids:
            gids = [gid] + list(gids)
        gids = [str(g).strip() for g in gids if str(g).strip()]
        auto_track = bool(body.get("auto_track", True))
        if member is not None and hasattr(db, "upsert_member_watchlist"):
            rows_upd = [{"goods_id": g, "auto_track": auto_track} for g in gids]
            payload = db.upsert_member_watchlist(int(member["id"]), rows_upd, source="toggle_track")
            payload["store"] = "member_watchlist"
        else:
            payload = {"ok": True, "auto_track": auto_track, "updated_count": len(gids)}
    else:
        rows = body.get("items")
        if not isinstance(rows, list):
            one = {
                k: body.get(k)
                for k in (
                    "goods_id",
                    "title",
                    "image_url",
                    "cover",
                    "scene_l2",
                    "scene_l3",
                    "sum_delta_7d",
                    "sold_num",
                    "note",
                    "source",
                )
            }
            rows = [one] if one.get("goods_id") else []
        if member is not None and hasattr(db, "upsert_member_watchlist"):
            result = db.upsert_member_watchlist(
                int(member["id"]),
                rows,
                source=str((rows[0] or {}).get("source") if rows else "") or "board_catalog",
            )
            if result.get("ok") is False:
                raise HTTPException(status_code=400, detail=result.get("error") or "加入监控失败")
            # 自动把比货底库历史快照（axis_30d）带入 watch_goods_snaps 并重算指标
            try:
                from cloud_deploy.cloud_api.channel_board_ledger import seed_watch_snaps_payload

                gids = [str(r.get("goods_id") or "").strip() for r in rows if isinstance(r, dict)]
                seed_rows = seed_watch_snaps_payload(gids)
                if seed_rows and hasattr(db, "ingest_watch_goods_snaps"):
                    db.ingest_watch_goods_snaps(seed_rows, overwrite_existing=False)
                if hasattr(db, "recompute_member_watch_metrics"):
                    db.recompute_member_watch_metrics(user_id=int(member["id"]))
            except Exception:
                pass
            # 文件桶兼容备份（非权威）
            try:
                wbs.add_items(owner, rows)
            except Exception:
                pass
            payload = {
                "ok": True,
                "added": int(result.get("added") or 0),
                "updated": int(result.get("updated") or 0),
                "count": int(result.get("count") or 0),
                "max_items": MAX_MEMBER_WATCHLIST,
                "remaining": int(result.get("remaining") if result.get("remaining") is not None else max(0, MAX_MEMBER_WATCHLIST - int(result.get("count") or 0))),
                "store": "member_watchlist",
                "message": "已加入监控商品",
            }
        else:
            payload = wbs.add_items(owner, rows)
            try:
                from cloud_deploy.cloud_api.channel_board_ledger import seed_watch_snaps_payload

                gids = [str(r.get("goods_id") or "").strip() for r in rows if isinstance(r, dict)]
                seed_rows = seed_watch_snaps_payload(gids)
                if seed_rows and hasattr(db, "ingest_watch_goods_snaps"):
                    db.ingest_watch_goods_snaps(seed_rows, overwrite_existing=False)
            except Exception:
                pass
    code = 200 if payload.get("ok") else 400
    return JSONResponse(payload, status_code=code, headers=_NO_STORE)


@router.api_route("/api/watchlist/schedule", methods=["GET", "POST"])
@router.api_route("/channel/api/watchlist/schedule", methods=["GET", "POST"])
async def channel_watchlist_schedule_api(request: Request):
    """云端监控定时配置（兼容运维口令模式与会员模式）。默认开启每日自动更新。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    try:
        from cloud_deploy.cloud_api.config import get_settings

        sched_dir = os.path.join(get_settings().xhs_data_dir or "/opt/xhs-cloud/data", "web_bf")
        try:
            os.makedirs(sched_dir, exist_ok=True)
            sched_path = os.path.join(sched_dir, "watch_schedule.json")
        except OSError:
            sched_dir = "/tmp"
            sched_path = "/tmp/xhs_watch_schedule.json"
        today = time.strftime("%Y-%m-%d")

        def _load() -> dict[str, Any]:
            # 写死默认开启；仅当配置文件显式 enabled=false 才关闭
            base = {
                "enabled": True,
                "hhmm": "09:15",
                "cloud_enqueue": True,
                "manual_run_date": "",
                "manual_run_at": "",
            }
            try:
                if os.path.isfile(sched_path):
                    with open(sched_path, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if isinstance(d, dict):
                        base.update(d)
            except Exception:
                pass
            if "enabled" not in base or base.get("enabled") is None:
                base["enabled"] = True
            else:
                base["enabled"] = bool(base.get("enabled"))
            base["manual_run_done_today"] = str(base.get("manual_run_date") or "") == today
            base["ok"] = True
            return base

        if request.method == "GET":
            return JSONResponse(_load(), headers=_NO_STORE)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        cur = _load()
        if "enabled" in body:
            cur["enabled"] = bool(body["enabled"])
        else:
            cur["enabled"] = True
        if body.get("hhmm"):
            cur["hhmm"] = str(body["hhmm"])[:5]
        if "cloud_enqueue" in body:
            cur["cloud_enqueue"] = bool(body["cloud_enqueue"])
        cur["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(sched_path, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
        except OSError:
            with open("/tmp/xhs_watch_schedule.json", "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
        cur["manual_run_done_today"] = str(cur.get("manual_run_date") or "") == today
        cur["ok"] = True
        return JSONResponse(cur, headers=_NO_STORE)
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(
            {"ok": False, "enabled": True, "hhmm": "09:15", "error": f"定时配置失败: {e}"},
            status_code=500,
            headers=_NO_STORE,
        )


@router.post("/api/watchlist/run")
@router.post("/channel/api/watchlist/run")
async def channel_watchlist_run_api(request: Request):
    """云端运维口令模式「立即更新今日」：入队 user_watch，由 xhs-user-watch 1x3 采集。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    try:
        from cloud_deploy.cloud_api import channel_workbench_shortlist as wbs
        from cloud_deploy.cloud_api import web_bf_store
        from cloud_deploy.cloud_api.config import get_settings

        sched_dir = os.path.join(get_settings().xhs_data_dir or "/opt/xhs-cloud/data", "web_bf")
        try:
            os.makedirs(sched_dir, exist_ok=True)
            sched_path = os.path.join(sched_dir, "watch_schedule.json")
        except OSError:
            sched_path = "/tmp/xhs_watch_schedule.json"
        today = time.strftime("%Y-%m-%d")
        cur: dict[str, Any] = {}
        try:
            if os.path.isfile(sched_path):
                with open(sched_path, "r", encoding="utf-8") as f:
                    cur = json.load(f) or {}
        except Exception:
            cur = {}
        if str(cur.get("manual_run_date") or "") == today:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "MANUAL_RUN_USED_TODAY",
                    "manual_run_done_today": True,
                    "error": "当天已经使用完毕，今日定时更新已标记为已完成",
                },
                status_code=400,
                headers=_NO_STORE,
            )
        # 会员会话：权威名单 = member_watchlist（禁止只读运维 shortlist 导致「点了更新却 0 入队」）
        member = _member_user_from_request(request)
        gids: list[str] = []
        if member is not None:
            from cloud_deploy.cloud_api import database as db

            items = db.list_member_watchlist(int(member["id"]), limit=100) if hasattr(db, "list_member_watchlist") else []
            gids = [
                str(it.get("goods_id") or "").strip()
                for it in (items or [])
                if isinstance(it, dict)
                and it.get("auto_track", True) is not False
                and len(str(it.get("goods_id") or "").strip()) == 24
            ]
        if not gids:
            owner = _shortlist_owner(request)
            items = (wbs.list_shortlist(owner) or {}).get("items") or []
            gids = [
                str(it.get("goods_id") or "").strip()
                for it in items
                if isinstance(it, dict) and len(str(it.get("goods_id") or "").strip()) == 24
            ]
        if not gids:
            return JSONResponse({"ok": False, "error": "当前监控列表为空"}, status_code=400, headers=_NO_STORE)
        res = web_bf_store.enqueue_batch(
            gids[:100],
            scheme="1x3",
            workers=3,
            rotate_every=0,
            queue_mode="user_watch",
            ttl_sec=43200,
            note=f"ops_manual n={len(gids)}",
        )
        if not res.get("ok"):
            return JSONResponse(
                {"ok": False, "error": res.get("error") or "入队失败"},
                status_code=400,
                headers=_NO_STORE,
            )
        cur["manual_run_date"] = today
        cur["manual_run_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(sched_path, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
        except OSError:
            try:
                with open("/tmp/xhs_watch_schedule.json", "w", encoding="utf-8") as f:
                    json.dump(cur, f, ensure_ascii=False, indent=2)
            except OSError:
                pass
        return JSONResponse(
            {
                "ok": True,
                "enqueued_ids": len(gids),
                "due_n": len(gids),
                "workers": 3,
                "queue_mode": "user_watch",
                "manual_run_done_today": True,
                "batch_id": res.get("batch_id"),
            },
            headers=_NO_STORE,
        )
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(
            {"ok": False, "error": f"立即更新失败: {e}"},
            status_code=500,
            headers=_NO_STORE,
        )


def _member_admin_ops_role(request: Request) -> str:
    """会员会话下的 admin/ops 角色；无则空串。"""
    member = _member_user_from_request(request)
    if not isinstance(member, dict):
        token = resolve_member_token(None, request)
        if not token:
            return ""
        try:
            from cloud_deploy.cloud_api import database as db
            from cloud_deploy.cloud_api.member_entitlements import enrich_member_profile

            user = user_from_token(token)
            profile = enrich_member_profile(db.get_member_profile(int(user["id"])), int(user["id"])) or {}
            member = {**user, **profile}
        except Exception:
            return ""
    role = str(member.get("role") or "").strip().lower()
    if role in ("admin", "ops"):
        return role
    plan = str(member.get("plan_code") or "").strip().lower()
    if plan in ("admin", "ops"):
        return plan
    uname = str(member.get("username") or "").strip().lower()
    if uname == "admin" or bool(member.get("is_admin")) or plan == "admin":
        return "admin"
    return ""


def _is_ai_saas_admin(request: Request) -> bool:
    if _ops_cookie_ok(request):
        return True
    return _member_admin_ops_role(request) in ("admin", "ops")


def _is_ops_or_admin(request: Request) -> bool:
    """运维一门 Cookie 或会员 admin/ops（含历史 admin 判定）。"""
    if _ops_cookie_ok(request):
        return True
    return _member_admin_ops_role(request) in ("admin", "ops")


_PRO_PLAN_CODES = frozenset({"pro", "pro_monthly", "pro_yearly", "svip", "vip_pro"})

# 比货 SVIP 灌包字段（与爬虫 xhs_board_svip_metrics 写出一致）；普通会员静态分片必须剥离
_PRO_ONLY_ITEM_FIELDS = frozenset(
    {
        "hot_note_48h_n",
        "hot_note_max_liked",
        "intraday_delta",
        "top_notes",
        "cold_start_speed",
        "is_fast_new",
        "same_style_store_n",
        "same_style_price_median",
        "competition_tag",
        "shelf_days",
    }
)


def _strip_public_member_item_fields(it: dict) -> None:
    """非高阶会员：防 F12 直拉 shards/items_*.json 拿到 PRO 情报。"""
    for k in _PRO_ONLY_ITEM_FIELDS:
        it.pop(k, None)
    it.pop("related_sku_ids", None)
    it.pop("related_goods", None)


def _has_pro_access(request: Request) -> bool:
    """管理员/运维 或 在期高阶版会员（plan_code 属于 pro/svip）返回 True。"""
    if _is_ops_or_admin(request):
        return True
    member = _member_user_from_request(request)
    if isinstance(member, dict):
        pc = str(member.get("plan_code") or "").strip().lower()
        if pc in _PRO_PLAN_CODES:
            return True
    return False


_SHOP_WATCH_TABLE_READY = False
MAX_MEMBER_SHOP_WATCH = 20
_STORE_BOARD_META_CACHE: dict[str, dict[str, Any]] | None = None
_STORE_BOARD_META_BUILT_AT = 0.0


def _ensure_shop_watch_tables():
    global _SHOP_WATCH_TABLE_READY
    if _SHOP_WATCH_TABLE_READY:
        return
    from cloud_deploy.cloud_api import database_pg as db
    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS member_shop_watchlist (
                    user_id BIGINT NOT NULL,
                    store_id VARCHAR(64) NOT NULL,
                    store_name TEXT DEFAULT '',
                    fans_count BIGINT DEFAULT 0,
                    shop_sales BIGINT DEFAULT 0,
                    goods_count INT DEFAULT 0,
                    new_7d_count INT DEFAULT 0,
                    last_crawled_at TIMESTAMPTZ,
                    added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (user_id, store_id)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shop_goods_snapshot (
                    store_id VARCHAR(64) NOT NULL,
                    goods_id VARCHAR(64) NOT NULL,
                    title TEXT DEFAULT '',
                    price NUMERIC(12,2) DEFAULT 0,
                    sold BIGINT DEFAULT 0,
                    shelf_time TEXT DEFAULT '',
                    image_url TEXT DEFAULT '',
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (store_id, goods_id)
                )
            """)
            try:
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS shelf_time TEXT DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS image_url TEXT DEFAULT ''"
                )
            except Exception:
                pass
            cur.execute("CREATE INDEX IF NOT EXISTS idx_sgs_store_first ON shop_goods_snapshot (store_id, first_seen_at DESC)")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sgs_store_shelf ON shop_goods_snapshot (store_id, shelf_time DESC)"
            )
    _SHOP_WATCH_TABLE_READY = True


def _resolve_watch_uid(request: Request) -> int:
    member = _member_user_from_request(request)
    if isinstance(member, dict) and int(member.get("id") or 0) > 0:
        return int(member["id"])
    if _ops_cookie_ok(request):
        return 1
    raise HTTPException(status_code=401, detail="请先登录会员账号")


def _extract_store_ids(raw: Any) -> list[str]:
    if isinstance(raw, list):
        text = " ".join(str(x or "") for x in raw)
    else:
        text = str(raw or "")
    out: list[str] = []
    seen: set[str] = set()
    for m in re.findall(r"[0-9a-fA-F]{24}", text):
        sid = m.lower()
        if sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def _parse_shop_int(v: Any) -> int:
    if v is None or v is False:
        return 0
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        try:
            n = int(v)
            return n if n > 0 else 0
        except Exception:
            return 0
    s = str(v).strip().replace(",", "").replace("+", "").replace(" ", "")
    if not s:
        return 0
    try:
        if s.endswith(("万", "w", "W")):
            return int(float(s[:-1]) * 10000)
        return int(float(s))
    except Exception:
        return 0


def _ensure_store_board_meta_index() -> dict[str, dict[str, Any]]:
    """从云端店铺信息静态包建 store_id → 粉丝/店销/在库数 索引（进程内缓存）。"""
    global _STORE_BOARD_META_CACHE, _STORE_BOARD_META_BUILT_AT
    now = time.time()
    if _STORE_BOARD_META_CACHE is not None and (now - _STORE_BOARD_META_BUILT_AT) < 1800:
        return _STORE_BOARD_META_CACHE
    root = os.path.join(_store_boards_root(), "latest")
    shard_dir = os.path.join(root, "shards")
    if not os.path.isdir(shard_dir):
        shard_dir = root
    idx: dict[str, dict[str, Any]] = {}
    try:
        names = sorted(
            n
            for n in os.listdir(shard_dir)
            if n.startswith("items_") and n.endswith(".json")
        )
    except OSError:
        names = []
    for name in names:
        path = os.path.join(shard_dir, name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        rows = data if isinstance(data, list) else (data.get("items") if isinstance(data, dict) else None)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("store_id") or row.get("seller_id") or "").strip().lower()
            if len(sid) != 24:
                continue
            # 仅店级字段；禁止 store_sold / 裸 fans（常是单品销量或噪声）冒充店粉店销
            fans = _parse_shop_int(row.get("fans_count") or row.get("store_fans") or row.get("fans_n"))
            sales = _parse_shop_int(
                row.get("shop_sales_n")
                if row.get("shop_sales_n") is not None
                else row.get("shop_sales")
            )
            goods_n = _parse_shop_int(row.get("goods_n") or row.get("goods_count") or row.get("goods_detail_n"))
            new7 = _parse_shop_int(row.get("new_7d_n") or row.get("new_7d_count"))
            prev = idx.get(sid) or {}
            name = str(row.get("store_name") or row.get("shop_name") or "").strip()[:120]
            idx[sid] = {
                "store_name": name or str(prev.get("store_name") or ""),
                "fans_count": max(int(prev.get("fans_count") or 0), fans),
                "shop_sales": max(int(prev.get("shop_sales") or 0), sales),
                "goods_count": max(int(prev.get("goods_count") or 0), goods_n),
                "new_7d_count": max(int(prev.get("new_7d_count") or 0), new7),
            }
    _STORE_BOARD_META_CACHE = idx
    _STORE_BOARD_META_BUILT_AT = now
    return idx


def _lookup_store_board_meta(store_id: str) -> dict[str, Any]:
    sid = str(store_id or "").strip().lower()
    if not sid:
        return {}
    return dict((_ensure_store_board_meta_index().get(sid) or {}))


def _merge_shop_watch_meta(body: dict | None, sid: str, store_name: str = "") -> dict[str, Any]:
    """前端传入 +「店铺信息」看板店级粉/销/在售回填（权威底数；巡检再按监控商品同源刷新）。"""
    b = body if isinstance(body, dict) else {}
    meta = {
        "store_name": (store_name or str(b.get("store_name") or b.get("shop_name") or "").strip())[:120],
        # 禁止 store_sold（单品销量）；店粉店销用看板 fans_count / shop_sales(_n)
        "fans_count": _parse_shop_int(
            b.get("fans_count") if b.get("fans_count") is not None else b.get("store_fans")
        ),
        "shop_sales": _parse_shop_int(
            b.get("shop_sales_n") if b.get("shop_sales_n") is not None else b.get("shop_sales")
        ),
        "goods_count": _parse_shop_int(b.get("goods_count") or b.get("goods_n")),
        "new_7d_count": _parse_shop_int(b.get("new_7d_count") or b.get("new_7d_n")),
    }
    board = _lookup_store_board_meta(sid)
    if board:
        if not meta["store_name"]:
            meta["store_name"] = str(board.get("store_name") or "")[:120]
        if meta["fans_count"] <= 0:
            meta["fans_count"] = int(board.get("fans_count") or 0)
        if meta["shop_sales"] <= 0:
            meta["shop_sales"] = int(board.get("shop_sales") or 0)
        if meta["goods_count"] <= 0:
            meta["goods_count"] = int(board.get("goods_count") or 0)
        if meta["new_7d_count"] <= 0:
            meta["new_7d_count"] = int(board.get("new_7d_count") or 0)
    return meta


def _shop_manual_run_state_path(user_id: int) -> str:
    from cloud_deploy.cloud_api.config import get_settings

    root = get_settings().xhs_data_dir or "/opt/xhs-cloud/data"
    d = os.path.join(root, "web_bf", "member_shop_manual_run")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = "/tmp/xhs_member_shop_manual_run"
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"u_{int(user_id)}.json")


def _shop_manual_done_today(user_id: int) -> tuple[bool, str]:
    p = _shop_manual_run_state_path(user_id)
    today = datetime.now().strftime("%Y-%m-%d")
    if not os.path.isfile(p):
        return False, ""
    try:
        raw = json.loads(open(p, encoding="utf-8").read())
        d = str((raw or {}).get("date") or "")[:10]
        return (d == today), str((raw or {}).get("at") or "")
    except Exception:
        return False, ""


def _persist_shop_watch_from_snap(store_id: str, snap: dict[str, Any]) -> dict[str, Any]:
    """Web 全店列表写入 shop_goods_snapshot（含上架时间/主图）+ 回写店表。

    sold 以当次为准覆盖（禁止 GREATEST）；上新优先按 shelf_time 近 7 日。
    """
    sid = str(store_id or "").strip().lower()
    goods = snap.get("goods") or []
    from cloud_deploy.cloud_api import database_pg as db

    with db._conn() as c:
        with c.cursor() as cur:
            try:
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS shelf_time TEXT DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS image_url TEXT DEFAULT ''"
                )
            except Exception:
                pass
            for g in goods:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("goods_id") or "").strip()
                if len(gid) != 24:
                    continue
                cur.execute(
                    """
                    INSERT INTO shop_goods_snapshot
                      (store_id, goods_id, title, price, sold, shelf_time, image_url, first_seen_at, last_seen_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                    ON CONFLICT (store_id, goods_id) DO UPDATE
                    SET title = COALESCE(NULLIF(EXCLUDED.title, ''), shop_goods_snapshot.title),
                        price = CASE WHEN EXCLUDED.price > 0 THEN EXCLUDED.price ELSE shop_goods_snapshot.price END,
                        sold = EXCLUDED.sold,
                        shelf_time = COALESCE(NULLIF(EXCLUDED.shelf_time, ''), shop_goods_snapshot.shelf_time),
                        image_url = COALESCE(NULLIF(EXCLUDED.image_url, ''), shop_goods_snapshot.image_url),
                        last_seen_at = NOW()
                    """,
                    (
                        sid,
                        gid,
                        str(g.get("title") or "")[:120],
                        float(g.get("price") or 0),
                        int(g.get("sold") or 0),
                        str(g.get("shelf_time") or "")[:32],
                        str(g.get("image_url") or "")[:500],
                    ),
                )
            cur.execute(
                """
                SELECT COUNT(*),
                       COUNT(*) FILTER (
                         WHERE CASE
                           WHEN shelf_time IS NOT NULL AND length(trim(shelf_time)) >= 10
                             THEN left(trim(shelf_time), 10)::date >= (CURRENT_DATE - 7)
                           ELSE first_seen_at >= NOW() - INTERVAL '7 days'
                         END
                       )
                FROM shop_goods_snapshot
                WHERE store_id = %s
                """,
                (sid,),
            )
            g_cnt, new_7d = cur.fetchone() or (0, 0)
            fans = _parse_shop_int(snap.get("fans_count"))
            sales = _parse_shop_int(snap.get("shop_sales"))
            sname = str(snap.get("store_name") or "").strip()[:120]
            # 粉销：仅 >0 覆盖（底数来自店铺信息；最新来自监控商品同源详情）。禁止用 0 盖掉看板数。
            cur.execute(
                """
                UPDATE member_shop_watchlist
                SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                    fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                    shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END,
                    goods_count = %s,
                    new_7d_count = %s,
                    last_crawled_at = NOW()
                WHERE store_id = %s
                """,
                (sname, fans, fans, sales, sales, int(g_cnt or 0), int(new_7d or 0), sid),
            )
    return {
        "store_id": sid,
        "goods": len(goods),
        "goods_count": int(g_cnt or 0),
        "new_7d_count": int(new_7d or 0),
        "fans_count": fans,
        "shop_sales": sales,
        "catalog_ok": bool(snap.get("catalog_ok")),
    }


def _seed_shop_watch_from_board(store_id: str, *, max_n: int = 1500) -> dict[str, Any]:
    """只读「商品信息」Ledger，按 store_id 把已有商品灌进私有 shop_goods_snapshot。

    不写回比货底账；已有巡检字段（shelf_time/image）优先保留，缺则用看板补。
    """
    sid = str(store_id or "").strip().lower()
    if len(sid) != 24:
        return {"ok": False, "seeded": 0, "error": "bad_store_id"}
    try:
        from cloud_deploy.cloud_api.channel_board_ledger import query_goods_ledger
    except Exception as e:
        return {"ok": False, "seeded": 0, "error": str(e)[:120]}
    seeded = 0
    offset = 0
    lim = 200
    from cloud_deploy.cloud_api import database_pg as db

    _ensure_shop_watch_tables()
    with db._conn() as c:
        with c.cursor() as cur:
            try:
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS shelf_time TEXT DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE shop_goods_snapshot ADD COLUMN IF NOT EXISTS image_url TEXT DEFAULT ''"
                )
            except Exception:
                pass
            while seeded < max_n:
                try:
                    payload = query_goods_ledger(
                        store_id=sid,
                        sort="sold",
                        limit=lim,
                        offset=offset,
                        warm_neighbors=False,
                        fields="lean",
                    )
                except Exception as e:
                    return {"ok": False, "seeded": seeded, "error": str(e)[:160]}
                items = (payload or {}).get("items") or []
                if not items:
                    break
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    gid = str(it.get("goods_id") or "").strip()
                    if len(gid) != 24:
                        continue
                    title = str(it.get("title") or it.get("name") or "")[:120]
                    try:
                        price = float(it.get("price") or it.get("deal_price") or 0)
                    except (TypeError, ValueError):
                        price = 0.0
                    try:
                        sold = int(it.get("sold") or it.get("sold_num") or 0)
                    except (TypeError, ValueError):
                        sold = 0
                    shelf = str(it.get("shelf_time") or "")[:32]
                    img = str(it.get("image_url") or it.get("image") or it.get("cover") or "")[:500]
                    cur.execute(
                        """
                        INSERT INTO shop_goods_snapshot
                          (store_id, goods_id, title, price, sold, shelf_time, image_url, first_seen_at, last_seen_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                        ON CONFLICT (store_id, goods_id) DO UPDATE
                        SET title = COALESCE(NULLIF(EXCLUDED.title, ''), shop_goods_snapshot.title),
                            price = CASE WHEN EXCLUDED.price > 0 THEN EXCLUDED.price ELSE shop_goods_snapshot.price END,
                            sold = CASE
                                     WHEN shop_goods_snapshot.last_seen_at IS NOT NULL
                                          AND shop_goods_snapshot.last_seen_at > NOW() - INTERVAL '2 days'
                                       THEN shop_goods_snapshot.sold
                                     ELSE EXCLUDED.sold
                                   END,
                            shelf_time = COALESCE(NULLIF(shop_goods_snapshot.shelf_time, ''), EXCLUDED.shelf_time),
                            image_url = COALESCE(NULLIF(shop_goods_snapshot.image_url, ''), EXCLUDED.image_url)
                        """,
                        (sid, gid, title, price, sold, shelf, img),
                    )
                    seeded += 1
                    if seeded >= max_n:
                        break
                total = int((payload or {}).get("total") or 0)
                offset += lim
                if offset >= total or len(items) < lim:
                    break
            cur.execute(
                """
                SELECT COUNT(*),
                       COUNT(*) FILTER (
                         WHERE CASE
                           WHEN shelf_time IS NOT NULL AND length(trim(shelf_time)) >= 10
                             THEN left(trim(shelf_time), 10)::date >= (CURRENT_DATE - 7)
                           ELSE first_seen_at >= NOW() - INTERVAL '7 days'
                         END
                       )
                FROM shop_goods_snapshot WHERE store_id = %s
                """,
                (sid,),
            )
            g_cnt, new_7d = cur.fetchone() or (0, 0)
            cur.execute(
                """
                UPDATE member_shop_watchlist
                SET goods_count = GREATEST(%s, goods_count),
                    new_7d_count = CASE WHEN %s > new_7d_count THEN %s ELSE new_7d_count END
                WHERE store_id = %s
                """,
                (int(g_cnt or 0), int(new_7d or 0), int(new_7d or 0), sid),
            )
    return {"ok": True, "seeded": seeded, "goods_count": int(g_cnt or 0), "source": "board_ledger"}


def _bg_scan_shop_watch_sids(sids: list[str]) -> None:
    """后台巡检：先从商品信息带入该店已有货，再 Web 全店列表补上新/上架时间。"""
    try:
        from cloud_deploy.scripts.run_user_watch_worker import _fetch_vendor_web_snapshot
    except Exception as e:
        print(f"[shop-watch] import fetch failed: {e}", flush=True)
        return
    for sid in sids:
        try:
            _seed_shop_watch_from_board(sid)
        except Exception as e:
            print(f"[shop-watch] seed fail store={sid}: {e}", flush=True)
        try:
            snap = _fetch_vendor_web_snapshot(sid)
            meta = _persist_shop_watch_from_snap(sid, snap if isinstance(snap, dict) else {})
            print(
                f"[shop-watch] scanned store={sid} goods={meta.get('goods')} "
                f"catalog_ok={meta.get('catalog_ok')} fans={meta.get('fans_count')} "
                f"sales={meta.get('shop_sales')}",
                flush=True,
            )
        except Exception as e:
            print(f"[shop-watch] crawl fail store={sid}: {e}", flush=True)
            continue
        time.sleep(1.2)


def _apply_store_board_metrics_to_watch(store_id: str) -> dict[str, Any]:
    """把「店铺信息」粉/销/在售底数写入监控店表（仅 >0 覆盖）。"""
    sid = str(store_id or "").strip().lower()
    board = _lookup_store_board_meta(sid)
    if not board:
        return {}
    from cloud_deploy.cloud_api import database_pg as db

    try:
        with db._conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    """
                    UPDATE member_shop_watchlist
                    SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                        fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                        shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END,
                        goods_count = CASE WHEN %s > 0 AND goods_count <= 0 THEN %s ELSE goods_count END,
                        new_7d_count = CASE WHEN %s > 0 THEN %s ELSE new_7d_count END
                    WHERE store_id = %s
                    """,
                    (
                        board.get("store_name") or "",
                        int(board.get("fans_count") or 0),
                        int(board.get("fans_count") or 0),
                        int(board.get("shop_sales") or 0),
                        int(board.get("shop_sales") or 0),
                        int(board.get("goods_count") or 0),
                        int(board.get("goods_count") or 0),
                        int(board.get("new_7d_count") or 0),
                        int(board.get("new_7d_count") or 0),
                        sid,
                    ),
                )
    except Exception:
        pass
    return board


def _sync_refresh_shop_watch(store_id: str) -> dict[str, Any]:
    """单店同步：店铺信息底数 → seed → Web 全店列表 + 监控商品同源粉销 → 写快照。"""
    sid = str(store_id or "").strip().lower()
    board = _apply_store_board_metrics_to_watch(sid)
    seed_meta: dict[str, Any] = {}
    try:
        seed_meta = _seed_shop_watch_from_board(sid)
    except Exception as e:
        seed_meta = {"ok": False, "error": str(e)[:160]}
    try:
        from cloud_deploy.scripts.run_user_watch_worker import _fetch_vendor_web_snapshot
    except Exception as e:
        return {
            "ok": False,
            "store_id": sid,
            "error": f"fetch_import:{e}"[:160],
            "seeded": int(seed_meta.get("seeded") or 0),
            "fans_count": int((board or {}).get("fans_count") or 0),
            "shop_sales": int((board or {}).get("shop_sales") or 0),
        }
    try:
        snap = _fetch_vendor_web_snapshot(sid)
    except Exception as e:
        return {
            "ok": False,
            "store_id": sid,
            "error": f"crawl:{e}"[:160],
            "seeded": int(seed_meta.get("seeded") or 0),
            "fans_count": int((board or {}).get("fans_count") or 0),
            "shop_sales": int((board or {}).get("shop_sales") or 0),
        }
    if not isinstance(snap, dict):
        snap = {}
    meta = _persist_shop_watch_from_snap(sid, snap)
    # 响应粉销：本次采到用采到的，否则回落店铺信息底数
    fans = int(meta.get("fans_count") or 0) or int((board or {}).get("fans_count") or 0)
    sales = int(meta.get("shop_sales") or 0) or int((board or {}).get("shop_sales") or 0)
    return {
        "ok": True,
        "store_id": sid,
        "seeded": int(seed_meta.get("seeded") or 0),
        "goods": int(meta.get("goods") or 0),
        "goods_count": int(meta.get("goods_count") or 0),
        "new_7d_count": int(meta.get("new_7d_count") or 0),
        "fans_count": fans,
        "shop_sales": sales,
        "catalog_ok": bool(meta.get("catalog_ok")),
        "header_ok": bool(snap.get("header_ok")),
        "catalog_risk": bool(snap.get("catalog_risk")),
        "metrics_from": str(snap.get("metrics_from") or ("store_board" if board else "")),
    }


@router.get("/api/v1/member/shop-watchlist")
@router.get("/channel/api/v1/member/shop-watchlist")
def member_shop_watchlist_list(request: Request):
    """列出当前登录会员私有的监控店铺（严格按 user_id 隔离，上限 20 家）。"""
    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    from cloud_deploy.cloud_api import database_pg as db
    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                """
                SELECT store_id, store_name, fans_count, shop_sales, goods_count, new_7d_count,
                       last_crawled_at, added_at
                FROM member_shop_watchlist
                WHERE user_id = %s
                ORDER BY added_at DESC
                """,
                (uid,),
            )
            rows = cur.fetchall() or []
    items = [
        {
            "store_id": r[0],
            "store_name": r[1] or "",
            "fans_count": int(r[2] or 0),
            "shop_sales": int(r[3] or 0),
            "goods_count": int(r[4] or 0),
            "new_7d_count": int(r[5] or 0),
            "last_crawled_at": r[6].isoformat() if r[6] else "",
            "added_at": r[7].isoformat() if r[7] else "",
        }
        for r in rows
    ]
    # 粉/销/店名缺则从「店铺信息」带回；在售：有快照用实数，无快照用看板 goods_n 作底
    try:
        with db._conn() as c:
            with c.cursor() as cur:
                for it in items:
                    sid = str(it.get("store_id") or "")
                    cur.execute(
                        "SELECT COUNT(*) FROM shop_goods_snapshot WHERE store_id = %s",
                        (sid,),
                    )
                    snap_n = int((cur.fetchone() or (0,))[0] or 0)
                    board = _lookup_store_board_meta(sid) if (
                        not (it.get("store_name") or "").strip()
                        or int(it.get("fans_count") or 0) <= 0
                        or int(it.get("shop_sales") or 0) <= 0
                        or snap_n <= 0
                    ) else {}
                    if board:
                        if not (it.get("store_name") or "").strip() and board.get("store_name"):
                            it["store_name"] = str(board.get("store_name") or "")[:120]
                        if int(it.get("fans_count") or 0) <= 0 and int(board.get("fans_count") or 0) > 0:
                            it["fans_count"] = int(board["fans_count"])
                        if int(it.get("shop_sales") or 0) <= 0 and int(board.get("shop_sales") or 0) > 0:
                            it["shop_sales"] = int(board["shop_sales"])
                        if int(it.get("new_7d_count") or 0) <= 0 and int(board.get("new_7d_count") or 0) > 0:
                            it["new_7d_count"] = int(board["new_7d_count"])
                    # 有快照 → 在售=实数；无快照 → 保留/补看板在售底数
                    if snap_n > 0:
                        it["goods_count"] = snap_n
                    elif int(it.get("goods_count") or 0) <= 0 and board:
                        it["goods_count"] = int(board.get("goods_count") or 0)
                    cur.execute(
                        """
                        UPDATE member_shop_watchlist
                        SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                            fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                            shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END,
                            goods_count = CASE
                              WHEN %s > 0 THEN %s
                              WHEN %s > 0 THEN %s
                              ELSE goods_count
                            END,
                            new_7d_count = CASE WHEN %s > 0 THEN %s ELSE new_7d_count END
                        WHERE user_id = %s AND store_id = %s
                        """,
                        (
                            it.get("store_name") or "",
                            int(it.get("fans_count") or 0),
                            int(it.get("fans_count") or 0),
                            int(it.get("shop_sales") or 0),
                            int(it.get("shop_sales") or 0),
                            snap_n,
                            snap_n,
                            int(it.get("goods_count") or 0),
                            int(it.get("goods_count") or 0),
                            int(it.get("new_7d_count") or 0),
                            int(it.get("new_7d_count") or 0),
                            uid,
                            sid,
                        ),
                    )
    except Exception:
        pass
    done_today, run_at = _shop_manual_done_today(uid)
    return JSONResponse(
        {
            "ok": True,
            "cap": MAX_MEMBER_SHOP_WATCH,
            "used": len(items),
            "items": items,
            "manual_run_done_today": done_today,
            "manual_run_at": run_at,
        },
        headers=_NO_STORE,
    )


@router.post("/api/v1/member/shop-watchlist")
@router.post("/channel/api/v1/member/shop-watchlist")
async def member_shop_watchlist_add(request: Request):
    """添加监控店铺（支持店铺 ID / 链接，多用户隔离，每用户上限 20 家）。

    写入时优先用请求体里的粉丝/店销/在售，缺则从「店铺信息」静态包回填。
    """
    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    sids = _extract_store_ids(body.get("store_ids") or body.get("store_id") or body.get("text") or "")
    sname = str(body.get("store_name") or "").strip()[:120]
    if not sids:
        raise HTTPException(status_code=400, detail="请输入有效的小红书店铺 ID 或店铺链接")
    from cloud_deploy.cloud_api import database_pg as db
    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM member_shop_watchlist WHERE user_id = %s", (uid,))
            used = int((cur.fetchone() or [0])[0])
            added = 0
            for sid in sids:
                meta = _merge_shop_watch_meta(body if len(sids) == 1 else {}, sid, sname if len(sids) == 1 else "")
                cur.execute(
                    "SELECT 1 FROM member_shop_watchlist WHERE user_id = %s AND store_id = %s",
                    (uid, sid),
                )
                if cur.fetchone():
                    cur.execute(
                        """
                        UPDATE member_shop_watchlist
                        SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                            fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                            shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END,
                            goods_count = CASE WHEN %s > 0 THEN %s ELSE goods_count END,
                            new_7d_count = CASE WHEN %s > 0 THEN %s ELSE new_7d_count END
                        WHERE user_id = %s AND store_id = %s
                        """,
                        (
                            meta["store_name"],
                            meta["fans_count"],
                            meta["fans_count"],
                            meta["shop_sales"],
                            meta["shop_sales"],
                            meta["goods_count"],
                            meta["goods_count"],
                            meta["new_7d_count"],
                            meta["new_7d_count"],
                            uid,
                            sid,
                        ),
                    )
                    continue
                if used + added >= MAX_MEMBER_SHOP_WATCH:
                    break
                cur.execute(
                    """
                    INSERT INTO member_shop_watchlist
                        (user_id, store_id, store_name, fans_count, shop_sales, goods_count, new_7d_count)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, store_id) DO NOTHING
                    """,
                    (
                        uid,
                        sid,
                        meta["store_name"],
                        int(meta["fans_count"] or 0),
                        int(meta["shop_sales"] or 0),
                        int(meta["goods_count"] or 0),
                        int(meta["new_7d_count"] or 0),
                    ),
                )
                added += 1
    if added == 0 and used >= MAX_MEMBER_SHOP_WATCH:
        raise HTTPException(status_code=400, detail=f"已达监控店铺上限（最多 {MAX_MEMBER_SHOP_WATCH} 家），请先移出部分店铺")
    # 加入后立刻从「商品信息」按店带入已有货（后台，不挡响应）；巡检再补上新
    if sids:
        import threading

        def _seed_added(ids: list[str]) -> None:
            for x in ids:
                try:
                    _seed_shop_watch_from_board(x)
                except Exception:
                    continue

        threading.Thread(target=_seed_added, args=(list(sids),), daemon=True).start()
    return JSONResponse({"ok": True, "added": added, "used": used + added, "cap": MAX_MEMBER_SHOP_WATCH}, headers=_NO_STORE)


@router.post("/api/v1/member/shop-watchlist/run-today")
@router.post("/channel/api/v1/member/shop-watchlist/run-today")
def member_shop_watchlist_run_today(request: Request):
    """会员手动「立即更新今日」监控店铺：每日 1 次，后台巡检全店商品并回写粉丝/店销/上新。"""
    import threading

    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    done_today, run_at = _shop_manual_done_today(uid)
    if done_today:
        return JSONResponse(
            {
                "ok": False,
                "code": "MANUAL_RUN_USED_TODAY",
                "manual_run_done_today": True,
                "manual_run_at": run_at,
                "error": "当天已经使用完毕，今日巡检已标记为已完成",
            },
            status_code=400,
            headers=_NO_STORE,
        )
    from cloud_deploy.cloud_api import database_pg as db

    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "SELECT store_id FROM member_shop_watchlist WHERE user_id = %s ORDER BY added_at DESC",
                (uid,),
            )
            sids = [str(r[0]).strip().lower() for r in (cur.fetchall() or []) if r and r[0]]
    if not sids:
        return JSONResponse({"ok": False, "error": "当前没有监控店铺"}, status_code=400, headers=_NO_STORE)
    # 先从「店铺信息」带回粉/销/在售底数，再后台：全店列表 + 监控商品同源详情刷新粉销
    for sid in sids:
        board = _lookup_store_board_meta(sid)
        if not board:
            continue
        try:
            with db._conn() as c:
                with c.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE member_shop_watchlist
                        SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                            fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                            shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END,
                            goods_count = CASE WHEN %s > 0 THEN %s ELSE goods_count END,
                            new_7d_count = CASE WHEN %s > 0 THEN %s ELSE new_7d_count END
                        WHERE user_id = %s AND store_id = %s
                        """,
                        (
                            board.get("store_name") or "",
                            int(board.get("fans_count") or 0),
                            int(board.get("fans_count") or 0),
                            int(board.get("shop_sales") or 0),
                            int(board.get("shop_sales") or 0),
                            int(board.get("goods_count") or 0),
                            int(board.get("goods_count") or 0),
                            int(board.get("new_7d_count") or 0),
                            int(board.get("new_7d_count") or 0),
                            uid,
                            sid,
                        ),
                    )
        except Exception:
            pass
    threading.Thread(target=_bg_scan_shop_watch_sids, args=(sids,), daemon=True).start()
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today = now_s[:10]
    try:
        with open(_shop_manual_run_state_path(uid), "w", encoding="utf-8") as f:
            json.dump({"date": today, "at": now_s, "n": len(sids)}, f, ensure_ascii=False)
    except Exception:
        pass
    return JSONResponse(
        {
            "ok": True,
            "n": len(sids),
            "manual_run_done_today": True,
            "manual_run_at": now_s,
            "message": f"已触发 {len(sids)} 家：已带店铺信息粉销，后台拉全店列表并刷新最新粉销",
        },
        headers=_NO_STORE,
    )


@router.post("/api/v1/member/shop-watchlist/{store_id}/refresh")
@router.post("/channel/api/v1/member/shop-watchlist/{store_id}/refresh")
def member_shop_watchlist_refresh_one(request: Request, store_id: str):
    """单店同步拉取：不占「立即更新今日」日额度；用于纠错空列表/脏粉销。"""
    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    sid = str(store_id or "").strip().lower()
    if len(sid) != 24:
        raise HTTPException(status_code=400, detail="无效店铺 ID")
    from cloud_deploy.cloud_api import database_pg as db

    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM member_shop_watchlist WHERE user_id = %s AND store_id = %s",
                (uid, sid),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="该店铺不在你的监控列表中")
    meta = _sync_refresh_shop_watch(sid)
    if not meta.get("ok"):
        return JSONResponse(
            {"ok": False, "error": meta.get("error") or "拉取失败", **meta},
            status_code=502,
            headers=_NO_STORE,
        )
    tip = f"已拉取 {meta.get('goods_count') or 0} 件"
    if meta.get("catalog_risk"):
        tip = "列表接口风控，请稍后再试"
    elif not meta.get("catalog_ok") and int(meta.get("goods_count") or 0) == 0:
        tip = "未采到商品列表（网络或风控），请稍后重试"
    return JSONResponse({**meta, "message": tip}, headers=_NO_STORE)


@router.delete("/api/v1/member/shop-watchlist/{store_id}")
@router.delete("/channel/api/v1/member/shop-watchlist/{store_id}")
def member_shop_watchlist_delete(request: Request, store_id: str):
    """移出监控店铺。"""
    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    sid = str(store_id or "").strip().lower()
    from cloud_deploy.cloud_api import database_pg as db
    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute("DELETE FROM member_shop_watchlist WHERE user_id = %s AND store_id = %s", (uid, sid))
    return JSONResponse({"ok": True, "store_id": sid}, headers=_NO_STORE)


def _shop_watch_schedule_path() -> str:
    from cloud_deploy.cloud_api.config import get_settings

    root = get_settings().xhs_data_dir or "/opt/xhs-cloud/data"
    d = os.path.join(root, "web_bf")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = "/tmp"
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, "shop_watch_schedule.json")


def _read_shop_watch_schedule() -> dict[str, Any]:
    p = _shop_watch_schedule_path()
    default = {"enabled": True, "hhmm": "06:00"}
    if not os.path.isfile(p):
        return dict(default)
    try:
        raw = json.loads(open(p, encoding="utf-8").read())
        if not isinstance(raw, dict):
            return dict(default)
        out = dict(default)
        if "enabled" in raw:
            out["enabled"] = bool(raw.get("enabled"))
        hhmm = str(raw.get("hhmm") or "").strip()
        if len(hhmm) >= 4 and ":" in hhmm:
            out["hhmm"] = hhmm[:5]
        return out
    except Exception:
        return dict(default)


@router.api_route("/api/v1/member/shop-watchlist/schedule", methods=["GET", "POST"])
@router.api_route("/channel/api/v1/member/shop-watchlist/schedule", methods=["GET", "POST"])
async def member_shop_watchlist_schedule(request: Request):
    """监控店铺定时（独立于监控商品 schedule）：自动拉 Web 全店列表发现上新。"""
    _resolve_watch_uid(request)
    if request.method == "GET":
        sch = _read_shop_watch_schedule()
        return JSONResponse({"ok": True, **sch}, headers=_NO_STORE)
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    cur = _read_shop_watch_schedule()
    if "enabled" in body:
        cur["enabled"] = bool(body.get("enabled"))
    hhmm = str(body.get("hhmm") or body.get("time") or "").strip()
    if len(hhmm) >= 4 and ":" in hhmm:
        cur["hhmm"] = hhmm[:5]
    cur["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(_shop_watch_schedule_path(), "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"定时保存失败: {e}") from e
    return JSONResponse({"ok": True, **cur}, headers=_NO_STORE)


@router.get("/api/v1/member/shop-watchlist/{store_id}/goods")
@router.get("/channel/api/v1/member/shop-watchlist/{store_id}/goods")
def member_shop_watchlist_goods(request: Request, store_id: str):
    """展开区：先可读商品信息底账种子，再叠 Web 巡检快照（分页；含上架时间）。"""
    uid = _resolve_watch_uid(request)
    _ensure_shop_watch_tables()
    sid = str(store_id or "").strip().lower()
    try:
        offset = max(0, int(request.query_params.get("offset") or 0))
    except Exception:
        offset = 0
    try:
        limit = max(1, min(100, int(request.query_params.get("limit") or 50)))
    except Exception:
        limit = 50
    sort = str(request.query_params.get("sort") or "shelf_time").strip().lower()
    force_seed = str(request.query_params.get("seed") or "").strip() in ("1", "true", "yes")
    order_sql = {
        "shelf_time": "shelf_time DESC NULLS LAST, last_seen_at DESC",
        "sold": "sold DESC, last_seen_at DESC",
        "first_seen": "first_seen_at DESC",
        "price": "price DESC",
    }.get(sort, "shelf_time DESC NULLS LAST, last_seen_at DESC")
    from cloud_deploy.cloud_api import database_pg as db
    from cloud_deploy.cloud_api.member_watch_metrics import MAX_MEMBER_WATCHLIST

    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM member_shop_watchlist WHERE user_id = %s AND store_id = %s",
                (uid, sid),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="该店铺不在你的监控列表中")
            cur.execute("SELECT COUNT(*) FROM shop_goods_snapshot WHERE store_id = %s", (sid,))
            total = int((cur.fetchone() or (0,))[0] or 0)
    seed_meta: dict[str, Any] = {}
    refresh_meta: dict[str, Any] = {}
    force_refresh = str(request.query_params.get("refresh") or "").strip() in ("1", "true", "yes")
    if total == 0 or force_seed:
        seed_meta = _seed_shop_watch_from_board(sid)
        with db._conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM shop_goods_snapshot WHERE store_id = %s", (sid,))
                total = int((cur.fetchone() or (0,))[0] or 0)
    # 种子仍空或显式 refresh：同步 Web 全店列表（纠「在售有数、展开空」）
    if total == 0 or force_refresh:
        refresh_meta = _sync_refresh_shop_watch(sid)
        with db._conn() as c:
            with c.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM shop_goods_snapshot WHERE store_id = %s", (sid,))
                total = int((cur.fetchone() or (0,))[0] or 0)

    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                f"""
                SELECT goods_id, title, price, sold,
                       COALESCE(shelf_time, ''), COALESCE(image_url, ''),
                       first_seen_at, last_seen_at
                FROM shop_goods_snapshot
                WHERE store_id = %s
                ORDER BY {order_sql}
                OFFSET %s LIMIT %s
                """,
                (sid, offset, limit),
            )
            rows = cur.fetchall() or []
            # 本页是否已在「监控商品」
            gids = [str(r[0]) for r in rows if r and r[0]]
            watched: set[str] = set()
            max_items = MAX_MEMBER_WATCHLIST
            used = 0
            remaining = MAX_MEMBER_WATCHLIST
            try:
                if hasattr(db, "list_member_watchlist_page"):
                    page = db.list_member_watchlist_page(uid, offset=0, limit=MAX_MEMBER_WATCHLIST)
                    for it in page.get("items") or []:
                        if isinstance(it, dict):
                            wg = str(it.get("goods_id") or "").strip()
                            if len(wg) == 24:
                                watched.add(wg)
                    max_items = int(page.get("max_items") or MAX_MEMBER_WATCHLIST)
                    used = int(page.get("total") or len(watched))
                    remaining = int(page.get("remaining") if page.get("remaining") is not None else max(0, max_items - used))
                elif hasattr(db, "list_member_watchlist"):
                    wl = db.list_member_watchlist(uid, limit=MAX_MEMBER_WATCHLIST) or []
                    for it in wl:
                        if isinstance(it, dict):
                            wg = str(it.get("goods_id") or "").strip()
                            if len(wg) == 24:
                                watched.add(wg)
                    used = len(watched)
                    remaining = max(0, max_items - used)
            except Exception:
                pass
            _ = gids  # 本页 ids 已在 rows；watched 用全量名单标记「已监控」
    items = [
        {
            "goods_id": r[0],
            "title": r[1] or "",
            "price": float(r[2] or 0),
            "deal_price": float(r[2] or 0),
            "sold": int(r[3] or 0),
            "sold_num": int(r[3] or 0),
            "shelf_time": r[4] or "",
            "image_url": r[5] or "",
            "first_seen_at": r[6].isoformat() if r[6] else "",
            "last_seen_at": r[7].isoformat() if r[7] else "",
            "watched": str(r[0]) in watched,
        }
        for r in rows
    ]
    return JSONResponse(
        {
            "ok": True,
            "store_id": sid,
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": items,
            "watch_max_items": max_items,
            "watch_used": used,
            "watch_remaining": remaining,
            "seeded_from_board": int(seed_meta.get("seeded") or 0) if seed_meta else 0,
            "seed_source": seed_meta.get("source") if seed_meta else "",
            "refreshed": bool(refresh_meta.get("ok")),
            "catalog_ok": bool(refresh_meta.get("catalog_ok")) if refresh_meta else None,
            "catalog_risk": bool(refresh_meta.get("catalog_risk")) if refresh_meta else None,
        },
        headers=_NO_STORE,
    )


@router.post("/channel/logout")
@router.post("/logout")
def channel_board_logout_api():
    """同时清除运维 HttpOnly Cookie（channel_board_auth）与会员 Cookie（xhs_member_session）。"""
    resp = JSONResponse({"ok": True}, headers=_NO_STORE)
    for cname in ("channel_board_auth", "xhs_member_session"):
        for p in ("/", "/channel"):
            resp.delete_cookie(cname, path=p, httponly=True, secure=True, samesite="lax")
    return resp


@router.get("/api/ops-role")
@router.get("/channel/api/ops-role")
def channel_ops_role_api(request: Request):
    """返回当前会话是否为运维/管理员（运维 Cookie 或 admin 会员账号为真；普通会员为假）。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    return JSONResponse(
        {
            "ok": True,
            "is_ops_admin": _is_ops_or_admin(request),
            "is_ai_saas_admin": _is_ai_saas_admin(request),
            "is_pro": _has_pro_access(request),
        },
        headers={**_NO_STORE, "X-Channel-Board": "1"},
    )


_NOTES_BOARD_CACHE: dict[str, Any] = {"path": "", "mtime": 0.0, "items": [], "facets": {}, "generated_at": ""}


def _load_notes_board_cached(root: str) -> tuple[list[dict], dict, str]:
    man_fp = os.path.join(root, "shards", "manifest.json")
    st = os.stat(man_fp)
    if (
        _NOTES_BOARD_CACHE["path"] == man_fp
        and _NOTES_BOARD_CACHE["mtime"] == st.st_mtime
        and _NOTES_BOARD_CACHE["items"]
    ):
        return _NOTES_BOARD_CACHE["items"], _NOTES_BOARD_CACHE["facets"], _NOTES_BOARD_CACHE["generated_at"]
    with open(man_fp, "r", encoding="utf-8") as f:
        man = json.load(f) or {}
    items: list[dict] = []
    for name in man.get("shards") or []:
        sfp = os.path.join(root, "shards", os.path.basename(str(name)))
        if not os.path.isfile(sfp):
            continue
        with open(sfp, "r", encoding="utf-8") as sf:
            part = json.load(sf)
        if isinstance(part, list):
            items.extend(part)
        elif isinstance(part, dict) and isinstance(part.get("items"), list):
            items.extend(part["items"])
    facets = man.get("facets") or {}
    gen_at = str(man.get("generated_at") or man.get("exported_at") or "")
    _NOTES_BOARD_CACHE.update({"path": man_fp, "mtime": st.st_mtime, "items": items, "facets": facets, "generated_at": gen_at})
    return items, facets, gen_at


@router.get("/api/v1/notes-board")
@router.get("/channel/api/v1/notes-board")
def channel_notes_board_paginated_api(
    request: Request,
    q: str = "",
    scene_l2: str = "",
    fans_band: str = "",
    note_type: str = "",
    time_win: str = "",
    preset: str = "",
    liked_min: int = 0,
    sort: str = "liked",
    sort_dir: str = "desc",
    page: int = 1,
    page_size: int = 50,
):
    """爆款笔记后端分页接口：每次仅返回当前页 50 条（~25KB），国内弱网秒开且防全量拖库。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    root = os.path.join(_note_boards_root(), "latest")
    man_fp = os.path.join(root, "shards", "manifest.json")
    if not os.path.isfile(man_fp):
        raise HTTPException(status_code=404, detail="note board not uploaded")
    all_items, facets, gen_at = _load_notes_board_cached(root)
    q_low = (q or "").strip().lower()
    sc_l2 = (scene_l2 or "").strip()
    fb = (fans_band or "").strip().lower()
    nt = (note_type or "").strip()
    tw = (time_win or "").strip().lower()
    pr = (preset or "").strip().lower()
    lmin = int(liked_min or 0)
    cut_sec = 0
    if tw in ("24h", "1d"):
        cut_sec = 86400
    elif tw in ("48h", "2d") or pr == "48h":
        cut_sec = 2 * 86400
    elif tw.endswith("d") and tw[:-1].isdigit():
        cut_sec = int(tw[:-1]) * 86400
    bj_now = datetime.now(timezone(timedelta(hours=8)))
    cut_iso = (bj_now - timedelta(seconds=cut_sec)).strftime("%Y-%m-%d %H:%M:%S") if cut_sec else ""

    filtered: list[dict] = []
    for it in all_items:
        if sc_l2:
            cur_sc = (it.get("scene_l2") or "").strip() or "未分类"
            if sc_l2 == "__none__":
                if cur_sc != "未分类":
                    continue
            elif cur_sc != sc_l2:
                continue
        if fb:
            fv = int(it.get("store_fans") or it.get("fans_count") or 0)
            if fb == "le500" and not (0 < fv <= 500):
                continue
            if fb == "le1000" and not (0 < fv <= 1000):
                continue
            if fb == "le5000" and not (0 < fv <= 5000):
                continue
            if fb == "gt5000" and fv <= 5000:
                continue
        if nt and (it.get("type") or "").strip() != nt:
            continue
        if cut_iso:
            ct = str(it.get("create_time_iso") or it.get("create_time") or "")
            if not ct or ct < cut_iso:
                continue
        if lmin > 0 and int(it.get("liked_count") or 0) < lmin:
            continue
        if pr == "high_collect" and int(it.get("collected_count") or 0) < 20:
            continue
        if pr == "liked50" and int(it.get("liked_count") or 0) < 50:
            continue
        if pr == "hot_cmt" and int(it.get("comments_count") or 0) < 10:
            continue
        if pr == "high_er":
            vw = int(it.get("view_count") or 0)
            eng = int(it.get("liked_count") or 0) + int(it.get("collected_count") or 0) + int(it.get("comments_count") or 0)
            if vw < 100 or (eng * 100.0 / vw) < 5.0:
                continue
        if q_low:
            blob = " ".join(
                str(it.get(k) or "") for k in ("title", "desc", "nickname", "store_name", "note_id", "scene_l2", "scene_l3")
            ).lower()
            if q_low not in blob:
                continue
        filtered.append(it)

    def _er_val(x: dict) -> float:
        vw = int(x.get("view_count") or 0)
        if vw < 50:
            return -1.0
        eng = int(x.get("liked_count") or 0) + int(x.get("collected_count") or 0) + int(x.get("comments_count") or 0)
        return (eng * 100.0) / vw

    sort_map = {
        "liked": lambda x: int(x.get("liked_count") or 0),
        "d_liked": lambda x: int(x.get("d_liked") or 0),
        "collected": lambda x: int(x.get("collected_count") or 0),
        "d_collected": lambda x: int(x.get("d_collected") or 0),
        "comments": lambda x: int(x.get("comments_count") or 0),
        "d_comments": lambda x: int(x.get("d_comments") or 0),
        "share": lambda x: int(x.get("share_count") or 0),
        "view": lambda x: int(x.get("view_count") or 0),
        "engage_rate": _er_val,
        "image_count": lambda x: int(x.get("image_count") or 0),
        "create_time": lambda x: str(x.get("create_time_iso") or x.get("create_time") or ""),
    }
    key_fn = sort_map.get(sort or "liked", sort_map["liked"])
    filtered.sort(key=key_fn, reverse=(sort_dir != "asc"))

    p = max(1, int(page or 1))
    ps = max(10, min(100, int(page_size or 50)))
    total = len(filtered)
    pages = max(1, (total + ps - 1) // ps)
    if p > pages:
        p = pages
    start = (p - 1) * ps
    page_items = filtered[start : start + ps]
    if not _has_pro_access(request):
        page_items = [
            {k: v for k, v in row.items() if k not in ("related_sku_ids", "related_goods")}
            for row in page_items
        ]
    return JSONResponse(
        {
            "ok": True,
            "total": total,
            "all_total": len(all_items),
            "page": p,
            "pages": pages,
            "page_size": ps,
            "facets": facets,
            "generated_at": gen_at,
            "items": page_items,
        },
        headers={**_NO_STORE, "X-Channel-Board": "1"},
    )


_HOT_SKUS_CACHE: dict[str, Any] = {"path": "", "mtime": 0.0, "raw": None, "scenes": []}


def _load_hot_skus_cached(fp: str) -> tuple[dict, list]:
    st = os.stat(fp)
    if (
        _HOT_SKUS_CACHE["path"] == fp
        and _HOT_SKUS_CACHE["mtime"] == st.st_mtime
        and _HOT_SKUS_CACHE["raw"] is not None
    ):
        return _HOT_SKUS_CACHE["raw"], _HOT_SKUS_CACHE["scenes"]
    with open(fp, "r", encoding="utf-8") as f:
        raw = json.load(f)
    scenes_cnt: dict[str, int] = {}
    for x in raw.get("items") or []:
        k = (x.get("scene_l2") or "").strip() or "未分类"
        scenes_cnt[k] = scenes_cnt.get(k, 0) + 1
    scenes_sorted = sorted(scenes_cnt.items(), key=lambda kv: -kv[1])
    _HOT_SKUS_CACHE.update({"path": fp, "mtime": st.st_mtime, "raw": raw, "scenes": scenes_sorted})
    return raw, scenes_sorted


@router.get("/api/v1/hot-skus")
@router.get("/channel/api/v1/hot-skus")
def channel_hot_skus_api(
    request: Request,
    q: str = "",
    scene: str = "",
    shop_sales: str = "",
    store_fans: str = "",
    price_band: str = "",
    shelf_days: str = "",
    preset: str = "",
    sort: str = "priority",
    page: int = 1,
    page_size: int = 50,
):
    """笔记挂品后端分页接口：普通会员物理截断仅返回第 1 页（50 条），防 F12/AI 扒全量。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    is_ops = _has_pro_access(request)
    p = max(1, int(page or 1))
    ps = max(10, min(100, int(page_size or 50)))
    if not is_ops and p > 1:
        return JSONResponse(
            {"ok": False, "locked": True, "detail": "普通会员仅支持预览第 1 页，升级高阶版解锁全量"},
            status_code=403,
            headers={**_NO_STORE, "X-Channel-Board": "1"},
        )
    fp = os.path.join(_note_boards_root(), "latest", "hot_note_skus.json")
    if not os.path.isfile(fp):
        raise HTTPException(status_code=404, detail="hot_note_skus.json 未上传")
    raw, scenes_sorted = _load_hot_skus_cached(fp)
    all_items = raw.get("items") or []
    q_low = (q or "").strip().lower()
    sc_val = (scene or "").strip()
    ss_f = (shop_sales or "").strip()
    sf_f = (store_fans or "").strip()
    pb_f = (price_band or "").strip()
    sd_lim = int(shelf_days) if (shelf_days or "").strip().isdigit() else 0
    sd_cutoff = (
        (datetime.now(timezone.utc) - timedelta(days=sd_lim)).strftime("%Y-%m-%d")
        if sd_lim > 0
        else ""
    )
    pr_val = (preset or "").strip()
    filtered = []
    for x in all_items:
        if sc_val and ((x.get("scene_l2") or "").strip() or "未分类") != sc_val:
            continue
        if ss_f:
            ss_v = int(x.get("shop_sales") or 0)
            if ss_f == "lt500" and not (0 < ss_v < 500):
                continue
            if ss_f == "lt2000" and not (0 < ss_v < 2000):
                continue
            if ss_f == "gte1000" and ss_v < 1000:
                continue
            if ss_f == "gte5000" and ss_v < 5000:
                continue
            if ss_f == "gte10000" and ss_v < 10000:
                continue
        if sf_f:
            sf_v = int(x.get("store_fans") or 0)
            if sf_f == "lt500" and not (0 < sf_v < 500):
                continue
            if sf_f == "lt2000" and not (0 < sf_v < 2000):
                continue
            if sf_f == "gte1000" and sf_v < 1000:
                continue
            if sf_f == "gte5000" and sf_v < 5000:
                continue
            if sf_f == "gte10000" and sf_v < 10000:
                continue
        if pb_f:
            p_v = float(x.get("price") or 0)
            if pb_f == "gte19" and p_v < 19:
                continue
            if pb_f == "gte39" and p_v < 39:
                continue
            if pb_f == "gte99" and p_v < 99:
                continue
            if pb_f == "lt19" and not (0 < p_v < 19):
                continue
        if sd_cutoff:
            st_v = str(x.get("shelf_time") or "").strip()[:10]
            if not st_v or st_v < sd_cutoff:
                continue
        if pr_val == "delta_pos" and int(x.get("delta_1d") or 0) <= 0:
            continue
        if pr_val == "rookie_hot":
            sf_r = int(x.get("store_fans") or 0)
            if not (int(x.get("delta_1d") or 0) > 0 and 0 < sf_r < 2000):
                continue
        if pr_val == "48h" and not x.get("has_48h"):
            continue
        if pr_val == "multi" and int(x.get("note_count") or 0) < 2:
            continue
        if pr_val == "liked50" and int(x.get("max_liked") or 0) < 50:
            continue
        if pr_val == "col20" and int(x.get("max_collected") or 0) < 20:
            continue
        if pr_val == "high_er" and (int(x.get("max_view") or 0) < 100 or float(x.get("max_er") if x.get("max_er") is not None else -1) < 5.0):
            continue
        if pr_val == "new_crawl" and x.get("title"):
            continue
        if q_low:
            blob = " ".join(
                str(x.get(k) or "") for k in ("goods_id", "title", "store_name", "top_note_title", "scene_l2")
            ).lower()
            if q_low not in blob:
                continue
        filtered.append(x)
    if sort == "delta_1d":
        filtered.sort(key=lambda x: float(x.get("delta_1d") if x.get("delta_1d") is not None else -1e9), reverse=True)
    elif sort == "delta_7d":
        filtered.sort(key=lambda x: float(x.get("delta_7d") if x.get("delta_7d") is not None else -1e9), reverse=True)
    elif sort == "actual_gr":
        filtered.sort(key=lambda x: float(x.get("actual_gr") if x.get("actual_gr") is not None else -1e9), reverse=True)
    elif sort == "a_3d":
        filtered.sort(key=lambda x: float(x.get("a_3d") if x.get("a_3d") is not None else -1e9), reverse=True)
    elif sort == "note_count":
        filtered.sort(key=lambda x: (int(x.get("note_count") or 0), int(x.get("max_liked") or 0)), reverse=True)
    elif sort == "max_liked":
        filtered.sort(key=lambda x: int(x.get("max_liked") or 0), reverse=True)
    elif sort == "max_collected":
        filtered.sort(key=lambda x: int(x.get("max_collected") or 0), reverse=True)
    elif sort == "max_view":
        filtered.sort(key=lambda x: int(x.get("max_view") or 0), reverse=True)
    elif sort == "max_er":
        filtered.sort(key=lambda x: float(x.get("max_er") if x.get("max_er") is not None else -1), reverse=True)
    elif sort == "sold":
        filtered.sort(key=lambda x: int(x.get("sold") or 0), reverse=True)
    elif sort == "shelf_time":
        filtered.sort(key=lambda x: str(x.get("shelf_time") or ""), reverse=True)
    elif sort == "shop_sales":
        filtered.sort(key=lambda x: int(x.get("shop_sales") or 0), reverse=True)
    elif sort == "store_fans":
        filtered.sort(key=lambda x: int(x.get("store_fans") or 0), reverse=True)
    total = len(filtered)
    pages = max(1, (total + ps - 1) // ps)
    if not is_ops:
        p = 1
    start = (p - 1) * ps
    page_items = filtered[start : start + ps]
    return JSONResponse(
        {
            "ok": True,
            "is_ops_admin": is_ops,
            "generated_at": raw.get("generated_at") or "",
            "total": total,
            "all_total": len(all_items),
            "page": p,
            "pages": pages,
            "page_size": ps,
            "scenes": scenes_sorted,
            "items": page_items,
        },
        headers={**_NO_STORE, "X-Channel-Board": "1"},
    )


@router.get("/api/goods")
@router.get("/channel/api/goods")
def channel_ledger_goods_api(
    request: Request,
    q: str = "",
    sort: str = "s7",
    limit: int = 50,
    offset: int = 0,
    replica: str = "all",
    sparks: int = 0,
    scene_l2: str = "",
    scene_l3: str = "",
    store_id: str = "",
    min_delta7: int = 0,
    fields: str = "lean",
    only_low_ip: int = 0,
    signal: str = "",
    daily: int = 0,
    min_sold: int | None = None,
    max_sold: int | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_gr: float | None = None,
    min_a3: float | None = None,
    min_fans: int | None = None,
    max_fans: int | None = None,
    min_shop_sales: int | None = None,
    max_shop_sales: int | None = None,
    match_scope: str = "goods",
    saas_type: str = "",
):
    """云端底账分页：从静态 shards 出页（成熟 Ledger；禁止默认灌全量）。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    is_ops_admin = _is_ops_or_admin(request)
    try:
        from cloud_deploy.cloud_api.channel_board_ledger import query_goods_ledger

        payload = query_goods_ledger(
            q=q or "",
            sort=sort or "s7",
            limit=int(limit or 50),
            offset=int(offset or 0),
            replica=replica or "all",
            with_sparks=bool(int(sparks or 0)),
            warm_neighbors=False,
            scene_l2=scene_l2 or "",
            scene_l3=scene_l3 or "",
            store_id=store_id or "",
            min_delta7=int(min_delta7 or 0),
            fields=fields or "lean",
            only_low_ip=bool(int(only_low_ip or 0)),
            signal=signal or "",
            daily_only=bool(int(daily or 0)),
            min_sold=min_sold,
            max_sold=max_sold,
            min_price=min_price,
            max_price=max_price,
            min_gr=min_gr,
            min_a3=min_a3,
            min_fans=min_fans,
            max_fans=max_fans,
            min_shop_sales=min_shop_sales,
            max_shop_sales=max_shop_sales,
            saas_type=(saas_type or "") if is_ops_admin else "",
            include_saas=is_ops_admin,
        )
        if isinstance(payload, dict):
            payload["match_scope"] = "goods"
            payload["dedupe_mode"] = "title_keep_max_sold"
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=f"看板分片未就绪: {e}") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ledger goods 失败: {e}") from e
    return JSONResponse(payload, headers={**_NO_STORE, "X-Channel-Board": "1"})


@router.get("/api/goods-children")
@router.get("/channel/api/goods-children")
def channel_goods_children_api(
    request: Request,
    parent_id: str = "",
    limit: int = 10,
    offset: int = 0,
    min_sold: float | None = None,
    max_sold: float | None = None,
    min_delta7: int = 0,
    hits_only: int = 0,
):
    """设计包39：多规格展开已废止；保留路由兼容，恒返回空。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    payload = {
        "ok": True,
        "parent_id": parent_id or "",
        "items": [],
        "total": 0,
        "limit": int(limit or 10),
        "offset": int(offset or 0),
        "disabled": True,
        "note": "设计包39 · 同标题只留最高销 · 无展开",
    }
    return JSONResponse(payload, headers={**_NO_STORE, "X-Channel-Board": "1"})


@router.get("/api/goods-spark")
@router.get("/channel/api/goods-spark")
def channel_ledger_goods_spark_api(
    request: Request,
    ids: str = "",
    days: int = 120,
):
    """可见行短名单曲线；禁止前端触发全库 sparks 下载。

    若该货在 watch_goods_snaps 有日更，叠到轴上（全员生效，防底账末采落后）。
    """
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    id_list = [x.strip() for x in str(ids or "").split(",") if x.strip()]
    try:
        from cloud_deploy.cloud_api.channel_board_ledger import goods_spark_ledger
        from cloud_deploy.cloud_api.member_watch_metrics import overlay_watch_on_spark_series

        payload = goods_spark_ledger(ids=id_list, days=int(days or 120))
        if isinstance(payload, dict) and isinstance(payload.get("series"), dict):
            payload["series"] = overlay_watch_on_spark_series(payload["series"])
            # 底账未命中但有监控快照的 id 也补上
            miss = [g for g in id_list if g not in (payload.get("series") or {})]
            if miss:
                extra = overlay_watch_on_spark_series({g: {} for g in miss})
                payload["series"].update({k: v for k, v in extra.items() if v})
                payload["n_hit"] = len(payload["series"])
            payload["watch_overlay"] = True
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=f"sparks 分片未就绪: {e}") from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ledger spark 失败: {e}") from e
    return JSONResponse(payload, headers={**_NO_STORE, "X-Channel-Board": "1"})


@router.get("/api/vertical-niche")
@router.get("/channel/api/vertical-niche")
def channel_vertical_niche_api(
    request: Request,
    q: str = "",
    niche: str = "",
    goods_id: str = "",
    limit: int = 80,
):
    """原独立垂类看板合同：任意搜词 → PG。hub 只做导航，业务不另起炉灶。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        raise HTTPException(status_code=503, detail="未配置 XHS_DATABASE_URL")
    try:
        from cloud_deploy.cloud_api.database_pg import init_db
        from cloud_deploy.cloud_api.vertical_niche_query import query_vertical_niche

        init_db()
        payload = query_vertical_niche(
            q=q or "",
            niche=niche or "",
            goods_id=goods_id or "",
            limit=int(limit or 80),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"vertical-niche 失败: {e}") from e
    code = 200 if (payload or {}).get("ok", True) else 400
    return JSONResponse(payload, status_code=code, headers={**_NO_STORE, "X-Channel-Board": "1"})


def _cycle_index_prefix(gid: str) -> str:
    g = str(gid or "").strip()
    if len(g) >= 2:
        return g[:2].lower()
    return g.lower() or "_"


def _load_cycle_hits_from_board(goods_id: str) -> list[dict[str, Any]]:
    """只读看板静态 goods_cycle_index；禁止连 sold_history。"""
    gid = str(goods_id or "").strip()
    if not gid:
        return []
    root = os.path.join(_boards_root(), "latest", "goods_cycle_index", "by_prefix")
    path = os.path.join(root, f"{_cycle_index_prefix(gid)}.json")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        return []
    hits = obj.get(gid) if isinstance(obj, dict) else None
    if not isinstance(hits, list):
        return []
    return [h for h in hits if isinstance(h, dict)]


def _board_row_from_pg(goods_id: str) -> dict[str, Any] | None:
    gid = str(goods_id or "").strip()
    if not gid:
        return None
    if not os.environ.get("XHS_DATABASE_URL", "").startswith("postgres"):
        return None
    try:
        from cloud_deploy.cloud_api.database_pg import _conn, init_db

        init_db()
        conn = _conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT goods_id, COALESCE(title,''), COALESCE(scene_l2,''), COALESCE(scene_l3,''),
                           COALESCE(abc_class,''), COALESCE(sum_delta_7d,0), COALESCE(sum_delta_30d,0),
                           COALESCE(sum_delta_all,0), COALESCE(sold_num,0), COALESCE(deal_price,0)
                    FROM board_inventory_goods
                    WHERE goods_id=%s
                    LIMIT 1
                    """,
                    (gid,),
                )
                row = cur.fetchone()
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if not row:
            return None
        return {
            "goods_id": str(row[0]),
            "title": str(row[1] or ""),
            "scene_l2": str(row[2] or ""),
            "scene_l3": str(row[3] or ""),
            "abc_class": str(row[4] or ""),
            "sum_delta_7d": float(row[5] or 0),
            "sum_delta_30d": float(row[6] or 0),
            "sum_delta_all": float(row[7] or 0),
            "sold": float(row[8] or 0),
            "price": float(row[9] or 0),
        }
    except Exception:
        return None


@router.get("/channel/api/goods-dossier")
def channel_goods_dossier_api(
    request: Request,
    id: str = "",
    goods_id: str = "",
    days: int = 90,
):
    """切片㊿：云端商品档案（周期命中索引 + 可选底账行；无 sold_history 长轴）。"""
    if not _cookie_ok(request):
        raise HTTPException(status_code=401, detail="未登录")
    gid = str(id or goods_id or "").strip()
    if not gid:
        return JSONResponse(
            {"ok": False, "error": "缺少 goods_id", "goods_id": ""},
            status_code=400,
            headers={**_NO_STORE, "X-Channel-Board": "1"},
        )
    hits = _load_cycle_hits_from_board(gid)
    board = _board_row_from_pg(gid)
    spark: dict[str, Any] = {}
    try:
        from cloud_deploy.cloud_api.channel_board_ledger import goods_spark_ledger
        from cloud_deploy.cloud_api.member_watch_metrics import overlay_watch_on_spark_series

        pack = goods_spark_ledger(ids=[gid], days=max(14, min(int(days or 90), 120)))
        series = overlay_watch_on_spark_series((pack or {}).get("series") or {gid: {}})
        if isinstance(series.get(gid), dict):
            spark = series[gid]
    except Exception:
        try:
            from cloud_deploy.cloud_api.member_watch_metrics import (
                load_watch_snap_points_by_goods,
                merge_watch_points_into_spark,
            )

            pts = (load_watch_snap_points_by_goods([gid]) or {}).get(gid) or []
            if pts:
                spark = merge_watch_points_into_spark({}, pts)
        except Exception:
            spark = {}
    payload = {
        "ok": True,
        "goods_id": gid,
        "board": board,
        "spark": spark,
        "cycle_hits": hits,
        "cycle_hits_n": len(hits),
        "served_from": "cycle_index+board_pg+watch_overlay",
        "note": "日序=比货 spark ∪ 监控 watch_goods_snaps（全员）",
        "days": max(14, min(int(days or 90), 120)),
        "watch_overlay": bool(spark.get("watch_overlay")),
    }
    return JSONResponse(payload, headers={**_NO_STORE, "X-Channel-Board": "1"})


@router.get("/vertical")
@router.get("/vertical/")
@router.get("/vertical/{path:path}")
@router.get("/channel/vertical")
@router.get("/channel/vertical/")
@router.get("/channel/vertical/{path:path}")
def channel_vertical_landing(request: Request, path: str = ""):
    """四看板①：导航到原 vertical_niche 页（不另做空壳业务页）。"""
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        return RedirectResponse(url=f"{p}/", status_code=302)
    rel = (path or "").strip().lstrip("/")
    if not rel or rel.endswith("/"):
        target = f"{p}/board/vertical_niche.html"
        q = request.url.query
        if q:
            target = f"{target}?{q}"
        elif (request.query_params.get("embed") or "") == "1":
            target = f"{target}?embed=1"
        return RedirectResponse(url=target, status_code=302)
    return RedirectResponse(url=f"{p}/board/vertical_niche.html", status_code=302)


_CYCLE_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CYCLE_CORE_NAME_RE = re.compile(r"(周期\d+)", re.UNICODE)
_CYCLE_PART_SUFFIX_RE = re.compile(
    r"(_部分|_partial|_part|_chunk|_续传|_分片)\d*$",
    re.IGNORECASE | re.UNICODE,
)


def _cycle_slug(raw: str) -> str:
    slug = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", (raw or "").strip(), flags=re.UNICODE)
    slug = slug.strip("._")[:80] or "cycle"
    if slug.lower() in {"latest", "p", "api", "list"}:
        slug = f"pack_{slug}"
    return slug


def _cycle_canonical_source_name(raw: str) -> str:
    """把续传/分片文件名收成同一逻辑包：周期13075_部分2341 → 周期13075。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    # 标题里常带「周期全量 · 周期13075」
    m = _CYCLE_CORE_NAME_RE.search(s)
    if m:
        return m.group(1)
    s = _CYCLE_PART_SUFFIX_RE.sub("", s).strip("._")
    return s or str(raw or "").strip()


def _cycle_pack_id(marker: dict[str, Any] | None = None, *, dir_name: str = "") -> str:
    """周期包目录名：按源文件名合并（同周期=同一包），不用上传日期拆多份。"""
    marker = marker or {}
    src = str(marker.get("source_name") or "").strip()
    title = str(marker.get("title") or marker.get("filter_label") or "").strip()
    raw = _cycle_canonical_source_name(src) or _cycle_canonical_source_name(title)
    if not raw:
        # 旧目录名若是日期，不要当 pack_id；交给调用方用 marker/date 兜底
        if dir_name and not _CYCLE_DATE_DIR_RE.match(dir_name) and dir_name != "latest":
            raw = _cycle_canonical_source_name(dir_name) or dir_name
    if not raw:
        date = str(marker.get("report_date") or "")[:10]
        raw = date or dir_name or "cycle"
    return _cycle_slug(raw)


def _cycle_pack_is_openable(root: str) -> bool:
    if not os.path.isdir(root):
        return False
    if not os.path.isfile(os.path.join(root, "data.js")):
        return False
    return any(
        os.path.isfile(os.path.join(root, name))
        for name in ("index.html", "index_with_gr.html", "index_vue.html")
    )


def _read_cycle_pack_marker(root: str) -> dict[str, Any]:
    for name in ("cycle_report_full_cloud.json", "cycle_report_cloud.json"):
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f) or {}
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return {}


def _cycle_pack_mtime(root: str) -> float:
    try:
        return float(os.path.getmtime(os.path.join(root, "data.js")))
    except OSError:
        try:
            return float(os.path.getmtime(root))
        except OSError:
            return 0.0


def _iter_cycle_pack_dirs(*, include_latest: bool = True) -> list[tuple[str, str, dict[str, Any]]]:
    """返回 [(dir_name, root, marker), ...]。"""
    cr_root = _cycle_report_root()
    if not os.path.isdir(cr_root):
        return []
    out: list[tuple[str, str, dict[str, Any]]] = []
    for name in os.listdir(cr_root):
        if name in {"p", "api"} or name.startswith("."):
            continue
        if name == "latest" and not include_latest:
            continue
        root = os.path.join(cr_root, name)
        if not _cycle_pack_is_openable(root):
            continue
        out.append((name, root, _read_cycle_pack_marker(root)))
    return out


def _prune_cycle_pack_siblings(pack_id: str, *, keep_dirs: set[str] | None = None) -> None:
    """删除同一逻辑包名下的多余目录（旧按日归档 / 续传分片）。"""
    pack_id = (pack_id or "").strip()
    if not pack_id:
        return
    keep = set(keep_dirs or set()) | {pack_id, "latest", "p", "api"}
    cr_root = _cycle_report_root()
    if not os.path.isdir(cr_root):
        return
    for name, root, marker in _iter_cycle_pack_dirs(include_latest=True):
        if name in keep:
            continue
        logical = _cycle_pack_id(marker, dir_name=name)
        if logical != pack_id and name != pack_id:
            continue
        try:
            shutil.rmtree(root)
        except OSError:
            pass


def _consolidate_cycle_packs() -> None:
    """把旧「按日期目录」迁到包名目录；同名只留最新，续传分片按文件名合并。"""
    cr_root = _cycle_report_root()
    if not os.path.isdir(cr_root):
        return
    groups: dict[str, list[tuple[float, str, str, dict[str, Any]]]] = {}
    for name, root, marker in _iter_cycle_pack_dirs(include_latest=False):
        pid = _cycle_pack_id(marker, dir_name=name)
        groups.setdefault(pid, []).append((_cycle_pack_mtime(root), name, root, marker))

    # 已是「一包一名目录」且无旁支时跳过，避免列表请求反复搬文件
    dirty = False
    for pack_id, rows in groups.items():
        if len(rows) > 1 or rows[0][1] != pack_id:
            dirty = True
            break
    if not dirty:
        return

    newest_overall: tuple[float, str] | None = None
    for pack_id, rows in groups.items():
        rows.sort(key=lambda x: x[0], reverse=True)
        mtime, keep_name, keep_root, keep_marker = rows[0]
        dest = os.path.join(cr_root, pack_id)
        try:
            keep_marker = dict(keep_marker or {})
            keep_marker["pack_id"] = pack_id
            if not keep_marker.get("source_name"):
                keep_marker["source_name"] = pack_id
            mk_path = os.path.join(keep_root, "cycle_report_full_cloud.json")
            if not os.path.isfile(mk_path):
                mk_path = os.path.join(keep_root, "cycle_report_cloud.json")
            with open(mk_path, "w", encoding="utf-8") as f:
                json.dump(keep_marker, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

        if os.path.abspath(keep_root) != os.path.abspath(dest):
            if os.path.isdir(dest):
                try:
                    if _cycle_pack_mtime(dest) <= mtime:
                        shutil.rmtree(dest)
                    else:
                        keep_root = dest
                        keep_name = pack_id
                        mtime = _cycle_pack_mtime(dest)
                except OSError:
                    shutil.rmtree(dest, ignore_errors=True)
            if os.path.abspath(keep_root) != os.path.abspath(dest) and not os.path.isdir(dest):
                try:
                    shutil.move(keep_root, dest)
                    keep_root = dest
                    keep_name = pack_id
                except OSError:
                    try:
                        shutil.copytree(keep_root, dest)
                        shutil.rmtree(keep_root, ignore_errors=True)
                        keep_root = dest
                        keep_name = pack_id
                    except OSError:
                        pass

        for _, name, root, _marker in rows[1:]:
            if name in {"latest", pack_id}:
                continue
            if os.path.abspath(root) == os.path.abspath(keep_root):
                continue
            try:
                shutil.rmtree(root)
            except OSError:
                pass

        if _cycle_pack_is_openable(dest if os.path.isdir(dest) else keep_root):
            use_root = dest if os.path.isdir(dest) else keep_root
            use_mtime = _cycle_pack_mtime(use_root)
            if newest_overall is None or use_mtime >= newest_overall[0]:
                newest_overall = (use_mtime, use_root)

    # 只在发生合并时刷新 latest（整包复制成本高，不做无谓刷新）
    if newest_overall and dirty:
        src_latest = newest_overall[1]
        latest = os.path.join(cr_root, "latest")
        try:
            if os.path.isdir(latest):
                shutil.rmtree(latest)
            shutil.copytree(src_latest, latest)
        except OSError:
            pass


def _peek_cycle_data_meta(root: str) -> dict[str, Any]:
    """轻量读 data.js 头部 meta：出报时刻 / 周期窗口说明。"""
    path = os.path.join(root, "data.js")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(131072)
    except Exception:
        return {}
    out: dict[str, Any] = {}
    m = re.search(r'"date"\s*:\s*"([^"]+)"', head)
    if m:
        out["date"] = m.group(1)[:10]
    m = re.search(r'"time"\s*:\s*"([^"]+)"', head)
    if m:
        out["time"] = m.group(1).strip()[:19]
    m = re.search(r'"count"\s*:\s*(\d+)', head)
    if m:
        out["count"] = int(m.group(1))
    def _unquote_js(s: str) -> str:
        return (
            s.replace(r"\/", "/")
            .replace(r"\"", '"')
            .replace(r"\n", "\n")
            .replace(r"\\", "\\")
        )

    m = re.search(r'"filter_label"\s*:\s*"((?:\\.|[^"\\])*)"', head)
    if m:
        out["filter_label"] = _unquote_js(m.group(1))
    m = re.search(r'"scan_label"\s*:\s*"((?:\\.|[^"\\])*)"', head)
    if m:
        out["scan_label"] = _unquote_js(m.group(1))
    # 「近39日」/「周期#13075」等窗口线索
    blob = str(out.get("filter_label") or "") + " " + str(out.get("scan_label") or "")
    wm = re.search(r"近\s*(\d+)\s*日", blob)
    if wm:
        out["window_days"] = int(wm.group(1))
        out["period_label"] = f"近{wm.group(1)}日销量增量窗口"
    cm = re.search(r"周期#?\s*(\d+)", blob)
    if cm:
        out["cycle_no"] = cm.group(1)
    return out


def _cycle_pack_list_item(name: str, root: str, marker: dict[str, Any] | None = None) -> dict[str, Any]:
    marker = marker if isinstance(marker, dict) else _read_cycle_pack_marker(root)
    pack_id = _cycle_pack_id(marker, dir_name=name)
    src = str(marker.get("source_name") or "").strip()
    cycle_name = _cycle_canonical_source_name(src) or pack_id
    meta = _peek_cycle_data_meta(root)

    report_date = (
        str(meta.get("date") or marker.get("report_date") or "")[:10]
    )
    report_time = str(meta.get("time") or "").strip()
    if not report_time and report_date:
        built = str(marker.get("built_at") or "")[:19].replace("T", " ")
        report_time = built or report_date

    count = int(marker.get("full_count") or marker.get("cloud_count") or meta.get("count") or 0)
    period_label = str(meta.get("period_label") or "").strip()
    if not period_label:
        fl = str(meta.get("filter_label") or marker.get("filter_label") or "")
        wm = re.search(r"近\s*(\d+)\s*日", fl)
        period_label = f"近{wm.group(1)}日销量增量窗口" if wm else "关键词周期累计增量"
    cycle_no = str(meta.get("cycle_no") or "")
    if not cycle_no:
        cm = re.search(r"(\d+)", cycle_name)
        cycle_no = cm.group(1) if cm else ""

    # 展示名：出报时间优先，方便对照哪天的包
    if report_date:
        title = f"{report_date} 出报 · 周期#{cycle_no or cycle_name}"
    else:
        title = f"周期#{cycle_no or cycle_name}"

    summary = period_label
    if report_time:
        summary = f"{period_label} · 出报 {report_time}"

    return {
        "pack_id": pack_id,
        "dir_name": name,
        "title": title,
        "summary": summary,
        "period_label": period_label,
        "cycle_no": cycle_no,
        "source_name": src or cycle_name,
        "report_date": report_date,
        "report_time": report_time,
        "full_count": count,
        "imported_at": str(marker.get("imported_at") or marker.get("cloud_imported_at") or ""),
        "view_url": f"/channel/report/p/{pack_id}/",
        "mtime": _cycle_pack_mtime(root),
    }


def _list_cycle_report_packs() -> list[dict[str, Any]]:
    """按逻辑包名去重：同周期/同文件名只展示最新一份。"""
    try:
        _consolidate_cycle_packs()
    except Exception:
        pass

    items_by_id: dict[str, dict[str, Any]] = {}
    for name, root, marker in _iter_cycle_pack_dirs(include_latest=False):
        it = _cycle_pack_list_item(name, root, marker)
        pid = str(it.get("pack_id") or "")
        if not pid:
            continue
        prev = items_by_id.get(pid)
        if not prev or float(it.get("mtime") or 0) >= float(prev.get("mtime") or 0):
            items_by_id[pid] = it

    if not items_by_id:
        latest = os.path.join(_cycle_report_root(), "latest")
        if _cycle_pack_is_openable(latest):
            marker = _read_cycle_pack_marker(latest)
            it = _cycle_pack_list_item("latest", latest, marker)
            items_by_id[str(it["pack_id"])] = it

    items = list(items_by_id.values())
    items.sort(key=lambda x: (x.get("mtime") or 0), reverse=True)
    return items


def _resolve_cycle_pack_root(pack_id: str) -> tuple[str, str]:
    """按逻辑包名解析；兼容旧日期目录，同名多份取最新。"""
    pack_id = (pack_id or "").strip().strip("/")
    if not pack_id or ".." in pack_id or "/" in pack_id or "\\" in pack_id:
        raise HTTPException(status_code=400, detail="无效 pack_id")
    cr_root = _cycle_report_root()
    root = os.path.join(cr_root, pack_id)
    if _cycle_pack_is_openable(root):
        return root, f"cycle_report:{pack_id}"

    candidates: list[tuple[float, str, str]] = []
    for name, cand, marker in _iter_cycle_pack_dirs(include_latest=True):
        logical = _cycle_pack_id(marker, dir_name=name)
        mid = str(marker.get("pack_id") or "")
        if name == pack_id or mid == pack_id or logical == pack_id:
            candidates.append((_cycle_pack_mtime(cand), name, cand))
        elif name == "latest" and pack_id == "latest":
            candidates.append((_cycle_pack_mtime(cand), name, cand))
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        _mt, name, cand = candidates[0]
        return cand, f"cycle_report:{name}"
    raise HTTPException(status_code=404, detail=f"周期包不存在: {pack_id}")


def _cycle_report_catalog_html(*, embed: bool = False) -> str:
    items = _list_cycle_report_packs()
    rows = []
    for it in items:
        n = int(it.get("full_count") or 0)
        count_s = f"{n:,}" if n else "—"
        date_s = it.get("report_date") or "—"
        time_s = (it.get("report_time") or date_s or "")[:19]
        period = it.get("period_label") or "关键词周期累计增量"
        imported = (it.get("imported_at") or "")[:19].replace("T", " ")
        open_url = it["view_url"] + ("?embed=1" if embed else "")
        rows.append(
            "<article class='card'>"
            f"<div class='tag'>出报 {_html_escape(date_s)}</div>"
            f"<h2>{_html_escape(it.get('title') or it['pack_id'])}</h2>"
            f"<p class='desc'>{_html_escape(period)}"
            f"{(' · 出报时刻 ' + _html_escape(time_s)) if time_s else ''}</p>"
            f"<div class='meta'>入选 <b>{count_s}</b>"
            f"{(' · 入库 ' + _html_escape(imported)) if imported else ''}"
            f" · 包名 {_html_escape(it.get('source_name') or it['pack_id'])}</div>"
            f"<a class='btn' href='{_html_escape(open_url)}'>打开报告</a>"
            "</article>"
        )
    body_cards = (
        "".join(rows)
        if rows
        else (
            "<div class='empty'><h2>还没有周期包</h2>"
            "<p>本机运行 <code>python tools/publish_cycle_report_cloud.py</code> "
            "上传选品报告 zip 后，会出现在这里。</p></div>"
        )
    )
    embed_cls = " hub-embed" if embed else ""
    return f"""<!DOCTYPE html>
<html lang="zh-CN" class="{embed_cls.strip()}">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>周期包列表</title>
<style>
:root{{--bg:#eef3f8;--card:#fff;--text:#101828;--muted:#3d4f63;--line:#c5d0dc;--accent:#14708f;--accent-soft:#e2f3f8;--accent-deep:#0a4f66}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;color:var(--text);background:linear-gradient(180deg,#f7fafc,#eef3f8);min-height:100vh}}
.wrap{{max-width:920px;margin:0 auto;padding:28px 20px 48px}}
.hub-embed .wrap{{padding:12px 14px 28px}}
.eyebrow{{font-size:11px;font-weight:700;letter-spacing:.08em;color:var(--accent);text-transform:uppercase;margin:0 0 6px}}
h1{{margin:0 0 8px;font-size:1.45rem;letter-spacing:-.02em}}
.hub-embed h1{{font-size:1.15rem}}
.sub{{margin:0 0 18px;color:var(--muted);font-size:13px;line-height:1.5}}
.grid{{display:grid;gap:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 18px 16px;box-shadow:0 1px 2px rgba(16,24,40,.04)}}
.tag{{display:inline-block;font-size:11px;font-weight:700;color:var(--accent-deep);background:var(--accent-soft);border:1px solid rgba(20,112,143,.22);border-radius:999px;padding:3px 10px;margin-bottom:8px}}
.card h2{{margin:0 0 6px;font-size:1.08rem;letter-spacing:-.01em}}
.desc{{margin:0 0 10px;font-size:13px;color:var(--muted);line-height:1.5}}
.meta{{font-size:12px;color:var(--muted);margin-bottom:14px;line-height:1.45}}
.meta b{{color:var(--text);font-variant-numeric:tabular-nums}}
.btn{{display:inline-block;padding:9px 14px;border-radius:10px;background:var(--accent);color:#fff;text-decoration:none;font-weight:700;font-size:13px}}
.btn:hover{{background:var(--accent-deep)}}
.empty{{background:var(--card);border:1px dashed var(--line);border-radius:14px;padding:28px 20px;text-align:center}}
.empty h2{{margin:0 0 8px;font-size:1.05rem}}
.empty p{{margin:0;color:var(--muted);font-size:13px;line-height:1.55}}
code{{font-family:ui-monospace,Consolas,monospace;font-size:12px;background:#f0f5f8;padding:1px 6px;border-radius:6px}}
.foot{{margin-top:18px;font-size:12px;color:var(--muted)}}
.foot a{{color:var(--accent);font-weight:650;text-decoration:none}}
</style>
</head>
<body>
<div class="wrap">
  <div class="eyebrow">选品作战台 · ④</div>
  <h1>周期包列表</h1>
  <p class="sub">按出报时间命名；同周期包名自动合并为最新一份，并标注数据时间窗口。</p>
  <div class="grid">{body_cards}</div>
  <div class="foot"><a href="/channel/hub/">返回四看板</a> · 共 {len(items)} 份</div>
</div>
<script>
(function(){{
  // 鼠标悬停/触摸「打开报告」时预热 data.js（约百兆）；配合可缓存头，点开更快
  function warm(href){{
    try{{
      var u=new URL(href, location.href);
      u.search="";
      if(!/\\/p\\//.test(u.pathname)) return;
      u.pathname=u.pathname.replace(/\\/?$/,"/")+"data.js";
      if(window.__cycleWarm===u.href) return;
      window.__cycleWarm=u.href;
      fetch(u.href, {{credentials:"same-origin", cache:"force-cache", priority:"low"}}).catch(function(){{}});
    }}catch(_){{}}
  }}
  document.querySelectorAll("a.btn").forEach(function(a){{
    a.addEventListener("mouseenter", function(){{ warm(a.href); }}, {{once:true}});
    a.addEventListener("touchstart", function(){{ warm(a.href); }}, {{once:true, passive:true}});
  }});
  // 只有一份时：列表出现后稍候自动预热，接近以前「进④就加载」的体感
  var only=document.querySelectorAll("a.btn");
  if(only.length===1){{
    setTimeout(function(){{ warm(only[0].href); }}, 400);
  }}
}})();
</script>
</body>
</html>"""


def _html_escape(s: str) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _serve_cycle_pack_file(
    request: Request,
    *,
    root: str,
    source: str,
    rel: str,
) -> FileResponse | HTMLResponse:
    rel = (rel or "").strip().lstrip("/")
    if not rel or rel.endswith("/"):
        for name in ("index.html", "index_with_gr.html", "index_vue.html"):
            if os.path.isfile(os.path.join(root, name)):
                rel = name
                break
        else:
            rel = "index.html"

    try:
        target = _safe_file(root, rel)
    except Exception:
        target = ""
    if not target or not os.path.isfile(target):
        alt_map = {
            "index.html": ("index_with_gr.html", "index_vue.html"),
            "_view_table.html": ("index_with_gr.html",),
            "_view_cards.html": ("index_vue.html",),
        }
        found = ""
        for name in alt_map.get(rel, ()):
            cand = os.path.join(root, name)
            if os.path.isfile(cand):
                found = cand
                rel = name
                break
        if not found:
            raise HTTPException(status_code=404, detail="not found")
        target = found

    low = rel.lower()
    media = _media_type(rel)
    if low.endswith(".zip"):
        media = "application/zip"
    is_html = low.endswith((".html", ".htm"))
    headers = {
        "X-Channel-Board": "1",
        "X-Cycle-Report-Source": _header_ascii(source, limit=80),
    }
    if is_html:
        headers.update(_NO_STORE)
    else:
        # data.js / 静态资源：按文件 mtime 做 ETag，浏览器可复用，避免每次点开重下百兆
        headers.update(_STATIC_CACHE)
        try:
            st = os.stat(target)
            headers["ETag"] = f'W/"{int(st.st_mtime)}-{st.st_size}"'
            headers["Last-Modified"] = (
                __import__("email.utils", fromlist=["formatdate"]).formatdate(
                    st.st_mtime, usegmt=True
                )
            )
        except OSError:
            pass
        # 条件请求：未变更直接 304，秒开
        inm = (request.headers.get("if-none-match") or "").strip()
        if inm and headers.get("ETag") and inm == headers["ETag"]:
            from fastapi.responses import Response

            return Response(status_code=304, headers=headers)
    if low.endswith(".zip"):
        from urllib.parse import quote as _q

        fname = os.path.basename(target)
        ascii_name = "cycle_report.zip"
        headers["Content-Disposition"] = (
            f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{_q(fname)}"
        )

    embed = (request.query_params.get("embed") or "") == "1"
    if embed and is_html:
        try:
            with open(target, "rb") as f:
                raw = f.read()
            return HTMLResponse(
                _inject_cycle_embed_chrome(raw).decode("utf-8", errors="ignore"),
                media_type=media or "text/html; charset=utf-8",
                headers=headers,
            )
        except Exception:
            pass
    return FileResponse(target, media_type=media, headers=headers)


@router.get("/report/{path:path}")
@router.get("/report")
@router.get("/report/")
@router.get("/channel/report/{path:path}")
@router.get("/channel/report")
@router.get("/channel/report/")
def channel_cycle_report_files(request: Request, path: str = ""):
    """④ 周期包：先列表自选；/p/{pack_id}/ 打开对应选品报告整包。"""
    p = _ui_prefix(request)
    if not _cookie_ok(request):
        return RedirectResponse(url=f"{p}/", status_code=302)
    slash = _trailing_slash_redirect(request, p, "report")
    if slash is not None:
        return slash

    rel = (path or "").strip().lstrip("/")
    embed = (request.query_params.get("embed") or "") == "1"

    # JSON 列表
    if rel in {"api/list", "api/list.json", "list.json"}:
        return JSONResponse(
            {"ok": True, "items": _list_cycle_report_packs()},
            headers=_NO_STORE,
        )

    # 目录页
    if not rel or rel in {"list", "index", "index.html"}:
        return HTMLResponse(
            _cycle_report_catalog_html(embed=embed),
            headers={**_NO_STORE, "X-Channel-Board": "1", "X-Cycle-Report-Source": "catalog"},
        )

    # /p/{pack_id}/...
    if rel == "p" or rel.startswith("p/"):
        rest = rel[1:].lstrip("/") if rel.startswith("p") else ""
        if not rest:
            return RedirectResponse(url=f"{p}/report/", status_code=302)
        pack_id, _, file_rel = rest.partition("/")
        root, source = _resolve_cycle_pack_root(pack_id)
        return _serve_cycle_pack_file(request, root=root, source=source, rel=file_rel)

    # 兼容：旧直链 /channel/report/data.js → 最新包
    latest = os.path.join(_cycle_report_root(), "latest")
    if _cycle_pack_is_openable(latest):
        return _serve_cycle_pack_file(
            request, root=latest, source="cycle_report_latest", rel=rel
        )

    return HTMLResponse(
        "<h3>周期选品报告尚未上传</h3>"
        "<p>请本机运行 <code>python tools/publish_cycle_report_cloud.py</code> 上传后，"
        "本页会列出可选周期包。</p>"
        f"<p><a href='{p}/hub/'>返回入口</a></p>",
        status_code=404,
    )
