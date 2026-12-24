# -*- coding: utf-8 -*-
"""采集中控：日计划账本 + 节点事件 + 机器心跳（不写热库、不采集）。"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from typing import Any

_LOCK = threading.RLock()

ALLOWED_NODES = frozenset(
    {
        "seed_lists",
        "jp_morning",
        "jp_handoff",
        "mac_jp_assist",
        "mac_keep_p0",
        "b_claim",
        "win_online",
        "win_apply",
        "apply_caught_up",
        "jp_ingest",
        "jp_evening",
        "jp_settle",
        "win_publish",
        "frida_stage1",
        "frida_stage2",
        "frida_stage3",
        "machine_heartbeat",
        # Mac Cursor 完整复核回传（落地页可读）
        "mac_cursor_audit",
    }
)

# 固定日序（展示用）
DAY_NODES: list[dict[str, str]] = [
    {"id": "seed_lists", "label": "本机投种/清单"},
    {"id": "jp_morning", "label": "日本早班"},
    {"id": "jp_handoff", "label": "失败交 Mac"},
    {"id": "mac_jp_assist", "label": "Mac 补日本失败"},
    {"id": "mac_keep_p0", "label": "Mac keep/P0"},
    {"id": "b_claim", "label": "B电 Win 轨"},
    {"id": "win_apply", "label": "本机 apply 追赶"},
    {"id": "jp_evening", "label": "日本晚班"},
    {"id": "jp_settle", "label": "日本 settle 交本机"},
    {"id": "win_publish", "label": "本机推云（含店铺包）"},
    {"id": "frida_stage1", "label": "Frida①笔记"},
    {"id": "frida_stage2", "label": "Frida②拓店"},
    {"id": "frida_stage3", "label": "Frida③出报"},
]


def _root() -> str:
    # 与 web_bf / priority_lists 同口径（get_settings().xhs_data_dir）
    try:
        from cloud_deploy.cloud_api.config import get_settings

        return os.path.join(get_settings().xhs_data_dir, "pipeline_ops")
    except Exception:
        base = os.environ.get("XHS_PIPELINE_OPS_DIR") or os.environ.get("XHS_DATA_DIR")
        if base:
            return os.path.join(base, "pipeline_ops")
        here = os.path.dirname(os.path.abspath(__file__))
        deploy = os.path.dirname(here)
        cloud = os.path.dirname(deploy)
        return os.path.join(cloud, "data", "pipeline_ops")


def _day_path(day: str) -> str:
    return os.path.join(_root(), f"day_{day}.json")


def _machines_path() -> str:
    return os.path.join(_root(), "machines.json")


def _mac_audit_path() -> str:
    return os.path.join(_root(), "mac_audit_latest.json")


def save_mac_audit(report: dict[str, Any]) -> dict[str, Any]:
    """Mac Cursor 复核整包落盘；供落地页 / Agent 直读（不含 Sync-Key）。"""
    if not isinstance(report, dict):
        return {"ok": False, "error": "report_not_object"}
    clean = dict(report)
    for bad in ("sync_key", "cookie", "password", "XHS_CLOUD_SYNC_KEY", "key"):
        clean.pop(bad, None)
    # 嵌套 detail 再剥一层
    det = clean.get("detail")
    if isinstance(det, dict):
        for bad in ("sync_key", "cookie", "password", "XHS_CLOUD_SYNC_KEY"):
            det.pop(bad, None)
    payload = {
        "ok": True,
        "kind": "mac_cursor_audit",
        "saved_at": _now(),
        "report": clean,
    }
    with _LOCK:
        _save_json(_mac_audit_path(), payload)
    return {"ok": True, "path": _mac_audit_path(), "saved_at": payload["saved_at"]}


def load_mac_audit() -> dict[str, Any]:
    with _LOCK:
        raw = _load_json(_mac_audit_path(), None)
    if not isinstance(raw, dict) or not raw.get("ok"):
        return {
            "ok": False,
            "empty": True,
            "msg": "尚无 Mac 复核回传；请在落地页复制①-b 到 Mac Cursor 执行并上报",
        }
    return raw


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _ensure_dir() -> None:
    os.makedirs(_root(), exist_ok=True)


def _empty_day(day: str) -> dict[str, Any]:
    nodes = {
        n["id"]: {"status": "pending", "updated_at": "", "detail": {}}
        for n in DAY_NODES
    }
    return {
        "ok": True,
        "day": day,
        "updated_at": _now(),
        "nodes": nodes,
        "events": [],
        "alerts": [],
    }


def _load_json(path: str, default: Any) -> Any:
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default


def _save_json(path: str, data: Any) -> None:
    _ensure_dir()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_day(day: str | None = None) -> dict[str, Any]:
    d = (day or _today()).strip() or _today()
    with _LOCK:
        data = _load_json(_day_path(d), None)
        if not isinstance(data, dict):
            data = _empty_day(d)
        data.setdefault("day", d)
        data.setdefault("nodes", {})
        data.setdefault("events", [])
        data.setdefault("alerts", [])
        for n in DAY_NODES:
            data["nodes"].setdefault(
                n["id"], {"status": "pending", "updated_at": "", "detail": {}}
            )
        return data


def load_machines() -> dict[str, Any]:
    with _LOCK:
        raw = _load_json(_machines_path(), {"machines": {}})
        if not isinstance(raw, dict):
            raw = {"machines": {}}
        raw.setdefault("machines", {})
        return raw


def _touch_machine(
    machines: dict[str, Any],
    *,
    machine_id: str,
    role: str,
    status: str,
    node: str,
    detail: dict[str, Any] | None,
) -> None:
    mid = (machine_id or "unknown").strip()[:80] or "unknown"
    row = machines.setdefault("machines", {}).setdefault(mid, {})
    row["machine_id"] = mid
    row["role"] = (role or row.get("role") or "").strip()[:40]
    row["last_seen"] = _now()
    row["last_ts"] = time.time()
    row["last_node"] = node
    row["last_status"] = status
    if detail:
        # 只留浅字段
        keep = {
            k: detail[k]
            for k in (
                "prefer_modes",
                "batch_id",
                "queue_mode",
                "progress_done",
                "progress_total",
                "hostname",
            )
            if k in detail
        }
        if keep:
            row["detail"] = keep


def record_event(
    *,
    node: str,
    machine_id: str,
    status: str,
    detail: dict[str, Any] | None = None,
    day: str | None = None,
    role: str = "",
) -> dict[str, Any]:
    node_s = str(node or "").strip()
    if node_s not in ALLOWED_NODES:
        return {"ok": False, "error": f"bad_node:{node_s}"}
    st = str(status or "").strip().lower() or "running"
    if st not in ("start", "running", "done", "error", "skip"):
        st = "running"
    d = (day or _today()).strip() or _today()
    detail = dict(detail or {})
    # 剥敏感
    for bad in ("sync_key", "cookie", "password", "XHS_CLOUD_SYNC_KEY"):
        detail.pop(bad, None)

    with _LOCK:
        data = load_day(d)
        display_ids = {n["id"] for n in DAY_NODES}
        # 非展示节点 → 映射到日条
        alias_to = {
            "apply_caught_up": "win_apply",
            "jp_ingest": "jp_evening",
            "win_online": "win_apply",
            "mac_cursor_audit": "mac_keep_p0",
        }
        target_node = alias_to.get(node_s, node_s if node_s in display_ids else "")

        # Mac 复核：仅当 detail 已带 checks/markdown 整包时另存；
        # 摘要打点（只有 checks_n）不得覆盖已有完整报告。
        if node_s == "mac_cursor_audit":
            try:
                has_full = bool(detail.get("checks") or detail.get("markdown"))
                if has_full:
                    save_mac_audit(
                        {
                            "machine_id": (machine_id or "")[:80],
                            "role": (role or "mac")[:40],
                            "status": st,
                            "day": d,
                            **detail,
                        }
                    )
            except Exception:
                pass

        if node_s != "machine_heartbeat" and target_node:
            cur = data["nodes"].setdefault(
                target_node, {"status": "pending", "updated_at": "", "detail": {}}
            )
            mapped_st = st if st != "start" else "running"
            if st == "done":
                mapped_st = "done"
            elif st == "error":
                mapped_st = "error"
            elif st == "skip":
                mapped_st = "skip"
            # win_online 只把 pending→running，不覆盖已 done
            if node_s == "win_online" and cur.get("status") == "done":
                pass
            else:
                cur["status"] = mapped_st
                cur["updated_at"] = _now()
                cur["detail"] = {
                    k: detail[k]
                    for k in list(detail.keys())[:20]
                    if not str(k).lower().endswith("key")
                }
                data["nodes"][target_node] = cur

        ev = {
            "at": _now(),
            "ts": time.time(),
            "node": node_s,
            "machine_id": (machine_id or "")[:80],
            "role": (role or "")[:40],
            "status": st,
            "detail": {
                k: detail[k]
                for k in list(detail.keys())[:15]
                if not str(k).lower().endswith("key")
            },
        }
        events = list(data.get("events") or [])
        events.append(ev)
        data["events"] = events[-200:]
        data["updated_at"] = _now()

        machines = load_machines()
        _touch_machine(
            machines,
            machine_id=machine_id,
            role=role,
            status=st,
            node=node_s,
            detail=detail,
        )
        _save_json(_machines_path(), machines)
        _save_json(_day_path(d), data)
        return {"ok": True, "day": d, "event": ev, "node": data["nodes"].get(node_s)}


def _queue_brief() -> dict[str, Any]:
    try:
        from cloud_deploy.cloud_api import web_bf_store as wbf

        st = wbf.status_summary()
        q = st.get("queue") or {}
        r = st.get("results") or {}
        by = st.get("by_mode") or {}
        jp = by.get("p05_jp_mac_assist") or {}
        return {
            "queue_pending": int(q.get("pending") or 0),
            "queue_claimed": int(q.get("claimed") or 0),
            "results_pending": int(r.get("pending") or 0),
            "results_imported": int(r.get("imported") or 0),
            "jp_assist_pending": int(jp.get("pending") or 0),
            "jp_assist_claimed": int(jp.get("claimed") or 0),
            "by_mode_keys": sorted(by.keys()) if isinstance(by, dict) else [],
        }
    except Exception as e:
        return {"error": str(e)[:160]}


def _lists_brief() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        from cloud_deploy.cloud_api import priority_list_store as pls

        for name in ("board_keep_mac", "hot_note_skus", "p05_shop_probes"):
            try:
                meta = pls.get_list_meta(name)
                out[name] = {
                    "ok": bool(meta.get("ok")),
                    "count": meta.get("count"),
                    "updated_at": meta.get("updated_at"),
                    "error": meta.get("error"),
                }
            except Exception as e:
                out[name] = {"ok": False, "error": str(e)[:120]}
    except Exception as e:
        out["error"] = str(e)[:160]
    return out


def compute_alerts(day_data: dict[str, Any], queue: dict[str, Any]) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    now = datetime.now()
    hour = now.hour
    rp = int(queue.get("results_pending") or 0)
    if rp >= 50:
        alerts.append(
            {
                "level": "red" if rp >= 100 else "yellow",
                "code": "results_backlog",
                "msg": f"results.pending={rp}（本机需开机 apply）",
            }
        )
    qp = int(queue.get("queue_pending") or 0)
    if qp >= 200:
        alerts.append(
            {
                "level": "yellow",
                "code": "queue_backlog",
                "msg": f"queue.pending={qp}",
            }
        )
    nodes = day_data.get("nodes") or {}
    handoff = (nodes.get("jp_handoff") or {}).get("status") or "pending"
    if hour >= 16 and handoff in ("pending",):
        alerts.append(
            {
                "level": "yellow",
                "code": "jp_handoff_missing",
                "msg": "已过 16:00 仍无 jp_handoff 打点",
            }
        )
    machines = (load_machines().get("machines") or {})
    online = 0
    for m in machines.values():
        ts = float(m.get("last_ts") or 0)
        if ts and (time.time() - ts) < 900:
            online += 1
    if online == 0 and hour >= 9:
        alerts.append(
            {
                "level": "red",
                "code": "no_machine_heartbeat",
                "msg": "15 分钟内无任何机器心跳/打点",
            }
        )
    win = None
    for m in machines.values():
        if str(m.get("role") or "").lower() in ("windows", "win", "win-main"):
            win = m
            break
    if win:
        ts = float(win.get("last_ts") or 0)
        if rp > 0 and ts and (time.time() - ts) > 3600:
            alerts.append(
                {
                    "level": "yellow",
                    "code": "win_offline_with_backlog",
                    "msg": "有 zip 积压且本机超过 1h 无心跳",
                }
            )
    return alerts


def day_snapshot(day: str | None = None) -> dict[str, Any]:
    d = (day or _today()).strip() or _today()
    data = load_day(d)
    queue = _queue_brief()
    lists = _lists_brief()
    alerts = compute_alerts(data, queue)
    with _LOCK:
        data["alerts"] = alerts
        data["updated_at"] = _now()
        _save_json(_day_path(d), data)
    machines = load_machines()
    # online flag
    now_ts = time.time()
    mac_cards = []
    for mid, row in sorted((machines.get("machines") or {}).items()):
        ts = float(row.get("last_ts") or 0)
        mac_cards.append(
            {
                **{k: row.get(k) for k in ("machine_id", "role", "last_seen", "last_node", "last_status", "detail")},
                "online": bool(ts and (now_ts - ts) < 900),
            }
        )
    node_bar = []
    for n in DAY_NODES:
        st = (data.get("nodes") or {}).get(n["id"]) or {}
        node_bar.append(
            {
                "id": n["id"],
                "label": n["label"],
                "status": st.get("status") or "pending",
                "updated_at": st.get("updated_at") or "",
            }
        )
    return {
        "ok": True,
        "day": d,
        "updated_at": data.get("updated_at"),
        "nodes": node_bar,
        "events": list(reversed(list(data.get("events") or [])[-40:])),
        "alerts": alerts,
        "queue": queue,
        "lists": lists,
        "machines": mac_cards,
        "day_nodes_def": DAY_NODES,
    }


def refresh_alerts_only(day: str | None = None) -> dict[str, Any]:
    """切片3：只重算告警并写回日账本。"""
    snap = day_snapshot(day)
    return {"ok": True, "day": snap.get("day"), "alerts": snap.get("alerts"), "queue": snap.get("queue")}
