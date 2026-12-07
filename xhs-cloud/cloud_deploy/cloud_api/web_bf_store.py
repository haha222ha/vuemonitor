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


def _requeue_row(row: dict[str, Any], *, reason: str = "") -> None:
    row["status"] = "pending"
    row["claimed_by"] = ""
    row["claimed_at"] = ""
    row["expires_at"] = ""
    row["expires_ts"] = 0
    row["requeued_at"] = _now()
    if reason:
        row["requeue_reason"] = str(reason)[:120]


def _expire_stale(batches: dict[str, Any]) -> int:
    """TTL 到期回 pending。expires_ts=0 的旧 claimed：按 claimed_at+ttl 兜底，再不行按 2h。

    另：若 enqueue 写了更长 ttl_sec，而旧从机 claim 时压短了 expires_ts，这里按
    claimed_at+batch.ttl_sec 回正（大批 5000 默认 6h）。
    """
    n = 0
    now_ts = time.time()
    for _bid, row in list(batches.items()):
        if not isinstance(row, dict):
            continue
        if str(row.get("status") or "") != "claimed":
            continue
        exp = float(row.get("expires_ts") or 0)
        ttl = max(300, int(row.get("ttl_sec") or 7200))
        base = _parse_claimed_ts(row)
        if base:
            want_exp = base + ttl
            if exp < want_exp:
                exp = want_exp
                row["expires_ts"] = want_exp
                row["expires_at"] = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(want_exp)
                )
        if not exp:
            # 旧批/中断批：无过期戳 → 用领取时间 + ttl；再无则默认 2h 前即过期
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
                    "claimed_by": b.get("claimed_by") or "",
                    "claimed_at": b.get("claimed_at") or "",
                    "expires_at": b.get("expires_at") or "",
                    "expires_ts": float(b.get("expires_ts") or 0),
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

    # 大批次（≥5000）默认至少 12h 租约，避免 1×3 跑不完被踢
    n_ids = len(ids)
    ttl_use = int(ttl_sec or 0)
    if ttl_use <= 0:
        ttl_use = 43200 if n_ids >= 5000 else 7200
    if n_ids >= 5000:
        ttl_use = max(ttl_use, 43200)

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
        batches[bid] = {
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
        q["batches"] = batches
        _save_json(_queue_path(), q)
    return {
        "ok": True,
        "batch_id": bid,
        "n": len(ids),
        "scheme": scheme,
        "workers": int(workers or 3),
    }


def claim_batch(
    worker_id: str,
    *,
    batch_id: str | None = None,
    ttl_sec: int | None = None,
) -> dict[str, Any]:
    wid = str(worker_id or "").strip() or "worker"
    want = str(batch_id or "").strip()
    with _lock:
        os.makedirs(_root(), exist_ok=True)
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        _expire_stale(batches)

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
            return {"ok": True, "claimed": 0, "batch": None}

        bid, row = picked
        # 大批次（如 5000）enqueue 会写长 TTL；旧从机若仍传 7200，不得压短
        batch_ttl = int(row.get("ttl_sec") or 7200)
        req_ttl = int(ttl_sec) if ttl_sec is not None else batch_ttl
        ttl = max(batch_ttl, req_ttl, 300)
        exp_ts = time.time() + ttl
        row["status"] = "claimed"
        row["claimed_by"] = wid
        row["claimed_at"] = _now()
        row["expires_ts"] = exp_ts
        row["expires_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp_ts))
        batches[bid] = row
        q["batches"] = batches
        _save_json(_queue_path(), q)
        return {
            "ok": True,
            "claimed": 1,
            "batch": {
                "batch_id": bid,
                "goods_ids": list(row.get("goods_ids") or []),
                "scheme": row.get("scheme") or "1x3",
                "workers": int(row.get("workers") or 3),
                "rotate_every": int(row.get("rotate_every") or 0),
                "queue_mode": row.get("queue_mode") or "mixed",
                "claimed_by": wid,
                "expires_at": row.get("expires_at"),
                "n": int(row.get("n") or 0),
            },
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
        if isinstance(row, dict):
            row["status"] = "done"
            row["done_at"] = _now()
            row["result_worker"] = wid
            row["result_id"] = rid
            batches[bid] = row
            q["batches"] = batches
            _save_json(_queue_path(), q)

    return {
        "ok": True,
        "result_id": rid,
        "batch_id": bid,
        "worker_id": wid,
        "bytes": len(raw),
        "status": "pending",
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
