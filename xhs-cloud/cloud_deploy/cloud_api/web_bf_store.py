# -*- coding: utf-8 -*-
"""云端 Web 店铺回填分布式队列（自用三机：enqueue / claim / result zip）。

对齐 main.py 路由：
  status_summary / enqueue_batch / claim_batch /
  save_result_zip / list_results / result_zip_path / ack_result
"""
from __future__ import annotations

import io
import json
import os
import threading
import time
import uuid
import zipfile
from typing import Any

from cloud_deploy.cloud_api.config import get_settings

_lock = threading.RLock()


def _root() -> str:
    return os.path.join(get_settings().xhs_data_dir, "web_bf")


def _queue_path() -> str:
    return os.path.join(_root(), "queue.json")


def _results_dir() -> str:
    return os.path.join(_root(), "results")


def _results_index_path() -> str:
    return os.path.join(_root(), "results_index.json")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _empty_queue() -> dict[str, Any]:
    return {"version": 1, "updated_at": "", "batches": {}}


def _empty_index() -> dict[str, Any]:
    return {"version": 1, "updated_at": "", "results": {}}


def _load_json(path: str, empty: dict[str, Any]) -> dict[str, Any]:
    if not os.path.isfile(path):
        return dict(empty)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return dict(empty)
        return data
    except Exception:
        return dict(empty)


def _save_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data["updated_at"] = _now()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _parse_claimed_ts(row: dict[str, Any]) -> float:
    """claimed_at / created_at → epoch；解析失败返回 0。"""
    for key in ("claimed_at", "created_at"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return time.mktime(time.strptime(raw[:19], fmt))
            except Exception:
                continue
    return 0.0


# 大批次：不以「开跑钟点」死掐；Mac 心跳续租，上传完成即结案
DEFAULT_IDLE_GRACE_SEC = 3600  # 有心跳后：1h 无心跳才当挂机死了
DEFAULT_COMPAT_GRACE_SEC = 43200  # 旧从机无心跳：最多从领取起 12h
DEFAULT_ABS_MAX_SEC = 7 * 86400  # 绝对天花板 7 天


def _requeue_row(row: dict[str, Any], *, reason: str = "") -> None:
    row["status"] = "pending"
    row["claimed_by"] = ""
    row["claimed_at"] = ""
    row["expires_at"] = ""
    row["expires_ts"] = 0
    row["last_heartbeat_at"] = ""
    row["last_heartbeat_ts"] = 0
    row["requeued_at"] = _now()
    if reason:
        row["requeue_reason"] = str(reason)[:120]


def _lease_mode_of(row: dict[str, Any]) -> str:
    mode = str(row.get("lease_mode") or "").strip().lower()
    if mode in ("heartbeat", "until_upload", "until_done", "ttl"):
        return mode
    n = int(row.get("n") or 0)
    # 大批默认：采完上传结案（心跳续租）
    return "heartbeat" if n >= 5000 else "ttl"


def _set_expires(row: dict[str, Any], exp_ts: float) -> None:
    row["expires_ts"] = float(exp_ts)
    row["expires_at"] = time.strftime(
        "%Y-%m-%d %H:%M:%S", time.localtime(float(exp_ts))
    )


def _expire_stale(batches: dict[str, Any]) -> int:
    """回收卡住的 claimed。

    - 小批 ttl：按 expires_ts / claimed_at+ttl
    - 大批 heartbeat/until_upload：不靠开跑钟点掐死；
      有心跳 → 距上次心跳超过 idle_grace 才回队；
      无心跳（旧从机）→ 距领取超过 compat_grace（默认 12h）；
      另有 abs_max（默认 7 天）绝对天花板。
    上传 zip 会把 status=done，自然结束租约。
    """
    n = 0
    now_ts = time.time()
    for _bid, row in list(batches.items()):
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") != "claimed":
            continue
        base = _parse_claimed_ts(row)
        mode = _lease_mode_of(row)
        if mode in ("heartbeat", "until_upload", "until_done"):
            abs_max = max(3600, int(row.get("abs_max_sec") or DEFAULT_ABS_MAX_SEC))
            if base and now_ts > base + abs_max:
                _requeue_row(row, reason="abs_max_expire")
                n += 1
                continue
            hb = float(row.get("last_heartbeat_ts") or 0)
            if hb > 0:
                last = hb
                grace = max(300, int(row.get("idle_grace_sec") or DEFAULT_IDLE_GRACE_SEC))
            else:
                last = base or (now_ts - 1)
                grace = max(
                    300,
                    int(row.get("compat_grace_sec") or DEFAULT_COMPAT_GRACE_SEC),
                )
            want_exp = last + grace
            _set_expires(row, want_exp)
            if now_ts > want_exp:
                _requeue_row(row, reason="idle_expire" if hb > 0 else "compat_grace_expire")
                n += 1
            continue

        # 小批：经典 TTL
        exp = float(row.get("expires_ts") or 0)
        ttl = max(300, int(row.get("ttl_sec") or 7200))
        if base:
            want_exp = base + ttl
            if exp < want_exp:
                exp = want_exp
                _set_expires(row, want_exp)
        if not exp:
            exp = (base + ttl) if base else (now_ts - 1)
        if now_ts > exp:
            _requeue_row(row, reason="ttl_expire")
            n += 1
    return n


def requeue_claimed(
    *,
    batch_id: str | None = None,
    force_all: bool = False,
) -> dict[str, Any]:
    """把卡住的 claimed 退回 pending，供从机再领。

    - 默认：只跑 TTL/_expire_stale（含 expires_ts=0 旧批兜底）
    - force_all=True：全部 claimed 强制回队
    - batch_id：只退指定批
    """
    want = str(batch_id or "").strip()
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        expired = _expire_stale(batches)
        forced = 0
        details: list[dict[str, Any]] = []
        for bid, row in list(batches.items()):
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "") != "claimed":
                continue
            if want and bid != want:
                continue
            if not want and not force_all:
                continue
            who = str(row.get("claimed_by") or "")
            _requeue_row(row, reason="force_requeue")
            forced += 1
            details.append({"batch_id": bid, "n": int(row.get("n") or 0), "was_claimed_by": who})
        _save_json(_queue_path(), q)
        counts = {"pending": 0, "claimed": 0, "done": 0, "other": 0}
        for b in batches.values():
            if not isinstance(b, dict):
                continue
            st = str(b.get("status") or "other")
            counts[st if st in counts else "other"] += 1
        return {
            "ok": True,
            "expired_ttl": expired,
            "forced": forced,
            "queue": counts,
            "batches": details[:20],
        }


def status_summary() -> dict[str, Any]:
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        expired = _expire_stale(batches)
        counts = {"pending": 0, "claimed": 0, "done": 0, "other": 0}
        batch_brief: list[dict[str, Any]] = []
        for bid, b in batches.items():
            if not isinstance(b, dict):
                continue
            st = str(b.get("status") or "other")
            counts[st if st in counts else "other"] += 1
            batch_brief.append(
                {
                    "batch_id": bid,
                    "status": st,
                    "n": int(b.get("n") or 0),
                    "ttl_sec": int(b.get("ttl_sec") or 0),
                    "lease_mode": _lease_mode_of(b) if st == "claimed" else str(b.get("lease_mode") or ""),
                    "claimed_by": b.get("claimed_by") or "",
                    "claimed_at": b.get("claimed_at") or "",
                    "expires_at": b.get("expires_at") or "",
                    "expires_ts": float(b.get("expires_ts") or 0),
                    "last_heartbeat_at": b.get("last_heartbeat_at") or "",
                    "progress_done": b.get("progress_done"),
                    "progress_total": b.get("progress_total"),
                    "note": str(b.get("note") or "")[:80],
                }
            )
        batch_brief.sort(key=lambda x: str(x.get("claimed_at") or x.get("batch_id") or ""))
        idx = _load_json(_results_index_path(), _empty_index())
        res_counts = {"pending": 0, "imported": 0, "import_failed": 0, "other": 0}
        for r in (idx.get("results") or {}).values():
            if not isinstance(r, dict):
                continue
            st = str(r.get("status") or "other")
            # normalize pending_import → pending for summary
            if st == "pending_import":
                st = "pending"
            res_counts[st if st in res_counts else "other"] += 1
        _save_json(_queue_path(), q)
        return {
            "ok": True,
            "updated_at": q.get("updated_at") or "",
            "queue": counts,
            "results": res_counts,
            "batch_n": len(batches),
            "expired_ttl": expired,
            "batches": batch_brief[:30],
        }


def inflight_goods_ids() -> dict[str, Any]:
    """pending + claimed 批里尚未结案的 goods_id（供本机填队列去重）。"""
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        expired = _expire_stale(batches)
        if expired:
            q["batches"] = batches
            _save_json(_queue_path(), q)
        ids: list[str] = []
        seen: set[str] = set()
        batch_n = 0
        pending_n = 0
        claimed_n = 0
        for _bid, row in batches.items():
            if not isinstance(row, dict):
                continue
            st = str(row.get("status") or "")
            if st not in ("pending", "claimed"):
                continue
            batch_n += 1
            if st == "pending":
                pending_n += 1
            else:
                claimed_n += 1
            for g in row.get("goods_ids") or []:
                gid = str(g or "").strip()
                if not gid or gid in seen:
                    continue
                seen.add(gid)
                ids.append(gid)
        return {
            "ok": True,
            "n": len(ids),
            "batch_n": batch_n,
            "pending": pending_n,
            "claimed": claimed_n,
            "goods_ids": ids,
            "expired_requeued": int(expired or 0),
            "updated_at": _now(),
        }


def enqueue_batch(
    goods_ids: list[str],
    *,
    batch_id: str | None = None,
    scheme: str = "1x3",
    workers: int = 3,
    rotate_every: int = 0,
    queue_mode: str = "mixed",
    ttl_sec: int = 43200,
    note: str = "",
) -> dict[str, Any]:
    ids: list[str] = []
    seen: set[str] = set()
    for g in goods_ids or []:
        gid = str(g or "").strip()
        if not gid or gid in seen:
            continue
        seen.add(gid)
        ids.append(gid)
    if not ids:
        return {"ok": False, "error": "empty_goods_ids"}

    n_ids = len(ids)
    large = n_ids >= 5000
    # 大批：租约=采完上传；ttl_sec 仅作无心跳兼容窗 / 展示，不再当「开跑必须跑完的死线」
    ttl_use = int(ttl_sec or 0)
    if ttl_use <= 0:
        ttl_use = DEFAULT_COMPAT_GRACE_SEC if large else 7200
    if large:
        ttl_use = max(ttl_use, DEFAULT_COMPAT_GRACE_SEC)

    bid = str(batch_id or "").strip() or (
        f"wbf-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    )
    with _lock:
        os.makedirs(_root(), exist_ok=True)
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        prev = batches.get(bid)
        if isinstance(prev, dict) and str(prev.get("status") or "") in (
            "pending",
            "claimed",
        ):
            return {"ok": False, "error": "batch_exists", "batch_id": bid}
        row: dict[str, Any] = {
            "batch_id": bid,
            "status": "pending",
            "scheme": str(scheme or "1x3"),
            "workers": int(workers or 3),
            "rotate_every": int(rotate_every or 0),
            "queue_mode": str(queue_mode or "mixed"),
            "ttl_sec": int(ttl_use),
            "goods_ids": ids,
            "n": n_ids,
            "created_at": _now(),
            "claimed_by": "",
            "claimed_at": "",
            "expires_at": "",
            "expires_ts": 0,
            "note": str(note or "")[:300],
        }
        if large:
            row["lease_mode"] = "heartbeat"
            row["idle_grace_sec"] = DEFAULT_IDLE_GRACE_SEC
            row["compat_grace_sec"] = int(ttl_use)
            row["abs_max_sec"] = DEFAULT_ABS_MAX_SEC
        else:
            row["lease_mode"] = "ttl"
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
    return {
        "ok": True,
        "batch_id": bid,
        "n": len(ids),
        "scheme": scheme,
        "workers": int(workers or 3),
        "lease_mode": row.get("lease_mode") or "ttl",
    }


def _batch_payload(bid: str, row: dict[str, Any], *, resumed: bool = False) -> dict[str, Any]:
    mode = _lease_mode_of(row)
    return {
        "ok": True,
        "claimed": 1,
        "resumed": bool(resumed),
        "batch": {
            "batch_id": bid,
            "goods_ids": list(row.get("goods_ids") or []),
            "scheme": row.get("scheme") or "1x3",
            "workers": int(row.get("workers") or 3),
            "rotate_every": int(row.get("rotate_every") or 0),
            "queue_mode": row.get("queue_mode") or "mixed",
            "claimed_by": row.get("claimed_by") or "",
            "expires_at": row.get("expires_at"),
            "n": int(row.get("n") or len(row.get("goods_ids") or [])),
            "lease_mode": row.get("lease_mode") or mode,
            "idle_grace_sec": int(row.get("idle_grace_sec") or 0),
            "progress_done": int(row.get("progress_done") or 0),
            "progress_total": int(row.get("progress_total") or 0),
        },
    }


def resume_claimed_batch(worker_id: str, *, batch_id: str = "") -> dict[str, Any]:
    """已领取批再下发 goods_ids（同 worker；进程丢内存后续采）。"""
    wid = str(worker_id or "").strip() or "worker"
    want = str(batch_id or "").strip()
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        _expire_stale(batches)
        candidates: list[tuple[str, dict[str, Any]]] = []
        for bid, row in batches.items():
            if not isinstance(row, dict):
                continue
            if str(row.get("status") or "") != "claimed":
                continue
            if str(row.get("claimed_by") or "").strip() != wid:
                continue
            if want and bid != want:
                continue
            candidates.append((bid, row))
        if not candidates:
            _save_json(_queue_path(), q)
            return {"ok": True, "claimed": 0, "resumed": False, "batch": None}
        # 同 worker 多批时取最早 claimed
        candidates.sort(key=lambda x: str(x[1].get("claimed_at") or x[1].get("created_at") or ""))
        bid, row = candidates[0]
        now_ts = time.time()
        row["last_heartbeat_ts"] = now_ts
        row["last_heartbeat_at"] = _now()
        grace = max(300, int(row.get("idle_grace_sec") or DEFAULT_IDLE_GRACE_SEC))
        _set_expires(row, now_ts + grace)
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
        return _batch_payload(bid, row, resumed=True)


def claim_batch(
    worker_id: str,
    *,
    batch_id: str | None = None,
    ttl_sec: int | None = None,
    resume: bool = False,
) -> dict[str, Any]:
    wid = str(worker_id or "").strip() or "worker"
    want = str(batch_id or "").strip()
    with _lock:
        os.makedirs(_root(), exist_ok=True)
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        _expire_stale(batches)

        # 进程重启：优先把「本人已 claimed」整批 goods_ids 再发一遍
        if resume or not want:
            own = [
                (str(b.get("claimed_at") or b.get("created_at") or ""), bid, b)
                for bid, b in batches.items()
                if isinstance(b, dict)
                and str(b.get("status") or "") == "claimed"
                and str(b.get("claimed_by") or "").strip() == wid
                and (not want or bid == want)
            ]
            if own:
                own.sort(key=lambda x: x[0])
                _c, bid, row = own[0]
                now_ts = time.time()
                row["last_heartbeat_ts"] = now_ts
                row["last_heartbeat_at"] = _now()
                grace = max(300, int(row.get("idle_grace_sec") or DEFAULT_IDLE_GRACE_SEC))
                _set_expires(row, now_ts + grace)
                batches[bid] = row
                q["batches"] = batches
                _save_json(_queue_path(), q)
                return _batch_payload(bid, row, resumed=True)

        if want:
            row = batches.get(want)
            if isinstance(row, dict):
                st = str(row.get("status") or "")
                owner = str(row.get("claimed_by") or "").strip()
                if st == "claimed" and owner == wid:
                    now_ts = time.time()
                    row["last_heartbeat_ts"] = now_ts
                    row["last_heartbeat_at"] = _now()
                    grace = max(300, int(row.get("idle_grace_sec") or DEFAULT_IDLE_GRACE_SEC))
                    _set_expires(row, now_ts + grace)
                    batches[want] = row
                    q["batches"] = batches
                    _save_json(_queue_path(), q)
                    return _batch_payload(want, row, resumed=True)

        picked = None
        if want:
            row = batches.get(want)
            if isinstance(row, dict) and str(row.get("status") or "") == "pending":
                picked = (want, row)
        if picked is None:
            pending = [
                (str(b.get("created_at") or ""), bid, b)
                for bid, b in batches.items()
                if isinstance(b, dict) and str(b.get("status") or "") == "pending"
            ]
            pending.sort(key=lambda x: x[0])
            if pending:
                _c, bid, row = pending[0]
                picked = (bid, row)

        if picked is None:
            _save_json(_queue_path(), q)
            return {"ok": True, "claimed": 0, "resumed": False, "batch": None}

        bid, row = picked
        n_ids = int(row.get("n") or len(row.get("goods_ids") or []))
        mode = _lease_mode_of(row)
        if n_ids >= 5000 and mode == "ttl":
            mode = "heartbeat"
            row["lease_mode"] = "heartbeat"
        now_ts = time.time()
        row["status"] = "claimed"
        row["claimed_by"] = wid
        row["claimed_at"] = _now()
        row["last_heartbeat_at"] = ""
        row["last_heartbeat_ts"] = 0
        if mode in ("heartbeat", "until_upload", "until_done"):
            row["lease_mode"] = mode
            row.setdefault("idle_grace_sec", DEFAULT_IDLE_GRACE_SEC)
            row.setdefault(
                "compat_grace_sec",
                max(DEFAULT_COMPAT_GRACE_SEC, int(row.get("ttl_sec") or 0) or 0),
            )
            row.setdefault("abs_max_sec", DEFAULT_ABS_MAX_SEC)
            # 展示用：先按兼容窗；有心跳后改成滑动 idle_grace
            grace = max(300, int(row.get("compat_grace_sec") or DEFAULT_COMPAT_GRACE_SEC))
            _set_expires(row, now_ts + grace)
        else:
            batch_ttl = int(row.get("ttl_sec") or 7200)
            req_ttl = int(ttl_sec) if ttl_sec is not None else batch_ttl
            ttl = max(batch_ttl, req_ttl, 300)
            _set_expires(row, now_ts + ttl)
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
        return _batch_payload(bid, row, resumed=False)


def heartbeat_batch(
    worker_id: str,
    *,
    batch_id: str,
    done: int = 0,
    total: int = 0,
) -> dict[str, Any]:
    """从机采集中心跳：滑动续租。上传完成前可持续续，不必死守开跑钟点。"""
    wid = str(worker_id or "").strip() or "worker"
    bid = str(batch_id or "").strip()
    if not bid:
        return {"ok": False, "error": "missing_batch_id"}
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        row = batches.get(bid)
        if not isinstance(row, dict):
            return {"ok": False, "error": "batch_not_found"}
        if str(row.get("status") or "") != "claimed":
            return {
                "ok": False,
                "error": "not_claimed",
                "status": row.get("status"),
                "batch_id": bid,
            }
        owner = str(row.get("claimed_by") or "").strip()
        if owner and owner != wid:
            return {"ok": False, "error": "owner_mismatch", "claimed_by": owner}
        now_ts = time.time()
        row["lease_mode"] = _lease_mode_of(row)
        if row["lease_mode"] == "ttl" and int(row.get("n") or 0) >= 5000:
            row["lease_mode"] = "heartbeat"
        row.setdefault("idle_grace_sec", DEFAULT_IDLE_GRACE_SEC)
        row.setdefault("compat_grace_sec", DEFAULT_COMPAT_GRACE_SEC)
        row.setdefault("abs_max_sec", DEFAULT_ABS_MAX_SEC)
        row["last_heartbeat_ts"] = now_ts
        row["last_heartbeat_at"] = _now()
        row["heartbeat_worker"] = wid
        if total:
            row["progress_total"] = int(total)
        if done >= 0:
            row["progress_done"] = int(done)
        grace = max(300, int(row.get("idle_grace_sec") or DEFAULT_IDLE_GRACE_SEC))
        _set_expires(row, now_ts + grace)
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
        return {
            "ok": True,
            "batch_id": bid,
            "lease_mode": row.get("lease_mode"),
            "expires_at": row.get("expires_at"),
            "idle_grace_sec": grace,
            "progress_done": row.get("progress_done"),
            "progress_total": row.get("progress_total"),
        }


def _parse_manifest_from_zip(raw: bytes) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
            man_name = None
            for n in names:
                if n.replace("\\", "/").endswith("manifest.json"):
                    man_name = n
                    break
            if not man_name:
                return {}
            return json.loads(zf.read(man_name).decode("utf-8"))
    except Exception:
        return {}


def save_result_zip(
    raw: bytes,
    *,
    filename: str = "",
    worker_id: str = "",
) -> dict[str, Any]:
    if not raw:
        return {"ok": False, "error": "empty_zip"}
    man = _parse_manifest_from_zip(raw)
    bid = str(man.get("batch_id") or "").strip()
    wid = str(worker_id or man.get("worker_id") or "").strip() or "worker"
    if not bid:
        return {"ok": False, "error": "manifest_missing_batch_id"}

    # light validate rows.jsonl exists
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            has_rows = any(
                n.replace("\\", "/").endswith("rows.jsonl") for n in zf.namelist()
            )
        if not has_rows:
            return {"ok": False, "error": "zip_missing_rows_jsonl"}
    except Exception as e:
        return {"ok": False, "error": f"bad_zip:{e}"}

    rid = f"res-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    os.makedirs(_results_dir(), exist_ok=True)
    out_path = os.path.join(_results_dir(), f"{rid}.zip")
    with open(out_path, "wb") as f:
        f.write(raw)

    ok_n = int(man.get("ok_n") or 0)
    fail_n = int(man.get("fail_n") or 0)
    all_fail = False
    batch_finalized = False

    with _lock:
        idx = _load_json(_results_index_path(), _empty_index())
        results = idx.setdefault("results", {})
        results[rid] = {
            "result_id": rid,
            "batch_id": bid,
            "worker_id": wid,
            "filename": os.path.basename(filename or f"{rid}.zip"),
            "path": f"{rid}.zip",
            "bytes": len(raw),
            "status": "pending",
            "created_at": _now(),
            "manifest": {
                "ok_n": man.get("ok_n"),
                "fail_n": man.get("fail_n"),
                "scheme": man.get("scheme"),
                "created_at": man.get("created_at"),
            },
        }
        idx["results"] = results
        _save_json(_results_index_path(), idx)

        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        row = batches.get(bid)
        n_ids = int(
            (row or {}).get("n")
            or len((row or {}).get("goods_ids") or [])
            or (ok_n + fail_n)
        )
        # 大包全失败：收结果但不结案，避免「空转/杀进程」误把批标 done
        all_fail = ok_n <= 0 and fail_n >= max(1000, n_ids) and n_ids >= 1000
        if isinstance(row, dict) and not all_fail:
            row["status"] = "done"
            row["done_at"] = _now()
            row["result_worker"] = wid
            row["result_id"] = rid
            batches[bid] = row
            q["batches"] = batches
            _save_json(_queue_path(), q)
            batch_finalized = True
        elif isinstance(row, dict) and all_fail:
            row["last_bad_result_id"] = rid
            row["last_bad_result_at"] = _now()
            row["last_bad_ok_n"] = ok_n
            row["last_bad_fail_n"] = fail_n
            # 保持 claimed，方便同 worker resume；若已非 claimed 则退回 pending
            if str(row.get("status") or "") != "claimed":
                _requeue_row(row, reason="all_fail_zip")
            batches[bid] = row
            q["batches"] = batches
            _save_json(_queue_path(), q)
            results[rid]["status"] = "rejected_all_fail"
            idx["results"] = results
            _save_json(_results_index_path(), idx)

    return {
        "ok": True,
        "result_id": rid,
        "batch_id": bid,
        "worker_id": wid,
        "bytes": len(raw),
        "status": "pending" if batch_finalized else "rejected_all_fail",
        "batch_finalized": batch_finalized,
        "all_fail": all_fail,
    }


def reopen_batch(batch_id: str, *, to_pending: bool = True) -> dict[str, Any]:
    """把误标 done / 卡住的批重新打开（保留 goods_ids）。"""
    bid = str(batch_id or "").strip()
    if not bid:
        return {"ok": False, "error": "missing_batch_id"}
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        row = batches.get(bid)
        if not isinstance(row, dict):
            return {"ok": False, "error": "batch_not_found"}
        ids = list(row.get("goods_ids") or [])
        if not ids:
            return {"ok": False, "error": "empty_goods_ids", "batch_id": bid}
        was = str(row.get("status") or "")
        if to_pending:
            _requeue_row(row, reason="reopen")
        else:
            row["status"] = "claimed"
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
        return {
            "ok": True,
            "batch_id": bid,
            "was_status": was,
            "status": row.get("status"),
            "n": len(ids),
            "claimed_by": row.get("claimed_by") or "",
        }


def drop_pending_batches(
    *,
    reason: str = "drop_pending",
    keep_claimed: bool = True,
) -> dict[str, Any]:
    """丢掉尚未领取的 pending 批（默认保留 claimed，避免打断 Mac 正在采的那批）。

    用于纠偏：误投 sold_stale/日刷批后，改回只投 missing_store。
    """
    dropped: list[dict[str, Any]] = []
    kept_claimed = 0
    goods_n = 0
    with _lock:
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        for bid, row in list(batches.items()):
            if not isinstance(row, dict):
                continue
            st = str(row.get("status") or "")
            if st == "claimed" and keep_claimed:
                kept_claimed += 1
                continue
            if st != "pending":
                continue
            n = int(row.get("n") or len(row.get("goods_ids") or []) or 0)
            goods_n += n
            dropped.append(
                {
                    "batch_id": str(bid),
                    "n": n,
                    "note": str(row.get("note") or "")[:120],
                    "queue_mode": str(row.get("queue_mode") or ""),
                }
            )
            row["status"] = "cancelled"
            row["cancelled_at"] = _now()
            row["cancel_reason"] = str(reason or "drop_pending")[:120]
            # 释放 ID 体积：cancelled 不必再持有整表 goods_ids
            row["goods_ids_dropped"] = n
            row["goods_ids"] = []
            batches[bid] = row
        q["batches"] = batches
        q["updated_at"] = _now()
        _save_json(_queue_path(), q)
    return {
        "ok": True,
        "dropped_n": len(dropped),
        "goods_ids_n": goods_n,
        "kept_claimed": int(kept_claimed),
        "reason": str(reason or "")[:120],
        "dropped": dropped[:40],
        "updated_at": _now(),
    }


def list_results(*, status: str = "pending", limit: int = 50) -> dict[str, Any]:
    want = str(status or "pending").strip()
    with _lock:
        idx = _load_json(_results_index_path(), _empty_index())
        rows = []
        for _rid, row in (idx.get("results") or {}).items():
            if not isinstance(row, dict):
                continue
            st = str(row.get("status") or "")
            if st == "pending_import":
                st = "pending"
            if want and st != want:
                continue
            rows.append(
                {
                    "result_id": row.get("result_id"),
                    "batch_id": row.get("batch_id"),
                    "worker_id": row.get("worker_id"),
                    "status": st,
                    "bytes": row.get("bytes"),
                    "created_at": row.get("created_at"),
                    "manifest": row.get("manifest") or {},
                }
            )
        rows.sort(key=lambda r: str(r.get("created_at") or ""))
        lim = max(1, min(int(limit or 50), 200))
        sliced = rows[:lim]
        return {"ok": True, "n": len(sliced), "items": sliced}


def result_zip_path(result_id: str) -> str | None:
    rid = str(result_id or "").strip()
    if not rid:
        return None
    with _lock:
        idx = _load_json(_results_index_path(), _empty_index())
        row = (idx.get("results") or {}).get(rid)
        if not isinstance(row, dict):
            # allow bare filename
            path = os.path.join(_results_dir(), f"{rid}.zip")
            return path if os.path.isfile(path) else None
        path = os.path.join(_results_dir(), str(row.get("path") or f"{rid}.zip"))
        return path if os.path.isfile(path) else None


def ack_result(result_id: str, *, ok: bool = True, note: str = "") -> dict[str, Any]:
    rid = str(result_id or "").strip()
    if not rid:
        return {"ok": False, "error": "missing_result_id"}
    with _lock:
        idx = _load_json(_results_index_path(), _empty_index())
        results = idx.setdefault("results", {})
        row = results.get(rid)
        if not isinstance(row, dict):
            return {"ok": False, "error": "not_found"}
        row["status"] = "imported" if ok else "import_failed"
        row["acked_at"] = _now()
        if note:
            row["ack_note"] = str(note)[:500]
        results[rid] = row
        idx["results"] = results
        _save_json(_results_index_path(), idx)
    return {"ok": True, "result_id": rid, "status": row["status"]}
