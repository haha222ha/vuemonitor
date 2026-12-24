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

_thread_lock = threading.RLock()
_lock_depth = threading.local()


class _CoordLock:
    """线程 RLock + 跨进程 flock（API 与 xhs-user-watch 不同进程会同时改 queue.json）。"""

    def __enter__(self):
        depth = int(getattr(_lock_depth, "n", 0) or 0)
        _thread_lock.acquire()
        try:
            if depth == 0:
                self._fh = None
                try:
                    root = _root()
                    os.makedirs(root, exist_ok=True)
                    self._fh = open(os.path.join(root, ".web_bf.lock"), "a+", encoding="utf-8")
                    if os.name != "nt":
                        import fcntl

                        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
                except Exception:
                    self._fh = None
            _lock_depth.n = depth + 1
            return self
        except Exception:
            _thread_lock.release()
            raise

    def __exit__(self, exc_type, exc, tb):
        depth = int(getattr(_lock_depth, "n", 1) or 1)
        _lock_depth.n = depth - 1
        if depth == 1:
            fh = getattr(self, "_fh", None)
            self._fh = None
            if fh is not None:
                try:
                    if os.name != "nt":
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fh.close()
                except Exception:
                    pass
        _thread_lock.release()
        return False


_lock = _CoordLock()


def _root() -> str:
    return os.path.join(get_settings().xhs_data_dir, "web_bf")


def _queue_path() -> str:
    return os.path.join(_root(), "queue.json")


def _results_dir() -> str:
    return os.path.join(_root(), "results")


def _results_index_path() -> str:
    return os.path.join(_root(), "results_index.json")


def _lap_pool_path() -> str:
    """全量盯梢圈 ID 池：本机一次 seed，claim 时空队列时自切 2 万批。"""
    return os.path.join(_root(), "lap_pool.json")


DEFAULT_LAP_CHUNK = 20000


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _empty_queue() -> dict[str, Any]:
    return {"version": 1, "updated_at": "", "batches": {}}


def _empty_index() -> dict[str, Any]:
    return {"version": 1, "updated_at": "", "results": {}}


def _empty_lap_pool() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": "",
        "lap_id": "",
        "status": "idle",  # idle|running|done
        "goods_ids": [],
        "n": 0,
        "cursor": 0,
        "chunk": DEFAULT_LAP_CHUNK,
        "batches_cut": 0,
        "scheme": "1x3",
        "workers": 3,
        "queue_mode": "board_refresh",
        "ttl_sec": 43200,
        "note": "",
        "seeded_at": "",
        "finished_at": "",
    }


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
    """原子写：每进程唯一 .tmp，避免 API/user-watch 抢固定 queue.json.tmp 导致 rename Errno 2。"""
    dirname = os.path.dirname(path) or "."
    os.makedirs(dirname, exist_ok=True)
    data["updated_at"] = _now()
    tmp = os.path.join(dirname, f".{os.path.basename(path)}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass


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
        by_mode: dict[str, dict[str, int]] = {}
        batch_brief: list[dict[str, Any]] = []
        for bid, b in batches.items():
            if not isinstance(b, dict):
                continue
            st = str(b.get("status") or "other")
            qm = str(b.get("queue_mode") or "mixed").strip().lower() or "mixed"
            counts[st if st in counts else "other"] += 1
            m_bucket = by_mode.setdefault(qm, {"pending": 0, "claimed": 0, "done": 0, "other": 0})
            m_bucket[st if st in m_bucket else "other"] += 1
            batch_brief.append(
                {
                    "batch_id": bid,
                    "status": st,
                    "queue_mode": qm,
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
        pool = _load_json(_lap_pool_path(), _empty_lap_pool())
        return {
            "ok": True,
            "updated_at": q.get("updated_at") or "",
            "queue": counts,
            "by_mode": by_mode,
            "results": res_counts,
            "batch_n": len(batches),
            "expired_ttl": expired,
            "batches": batch_brief[:30],
            "lap": _lap_brief(pool, queue_counts=counts),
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


def _lap_brief(pool: dict[str, Any], *, queue_counts: dict[str, Any] | None = None) -> dict[str, Any]:
    n = int(pool.get("n") or 0)
    cur = int(pool.get("cursor") or 0)
    remain = max(0, n - cur)
    st = str(pool.get("status") or "idle")
    q = queue_counts or {}
    pending = int(q.get("pending") or 0)
    claimed = int(q.get("claimed") or 0)
    complete = bool(st == "done" or (st == "running" and remain <= 0 and pending <= 0 and claimed <= 0))
    return {
        "lap_id": str(pool.get("lap_id") or ""),
        "status": "done" if complete and st != "idle" else st,
        "n": n,
        "cursor": cur,
        "remain": remain,
        "chunk": int(pool.get("chunk") or DEFAULT_LAP_CHUNK),
        "batches_cut": int(pool.get("batches_cut") or 0),
        "queue_mode": str(pool.get("queue_mode") or "board_refresh"),
        "seeded_at": str(pool.get("seeded_at") or ""),
        "finished_at": str(pool.get("finished_at") or ""),
        "complete": complete,
        "pending": pending,
        "claimed": claimed,
        "note": str(pool.get("note") or "")[:200],
    }


def lap_status() -> dict[str, Any]:
    with _lock:
        pool = _load_json(_lap_pool_path(), _empty_lap_pool())
        q = _load_json(_queue_path(), _empty_queue())
        batches = q.setdefault("batches", {})
        _expire_stale(batches)
        counts = {"pending": 0, "claimed": 0, "done": 0, "other": 0}
        for b in batches.values():
            if not isinstance(b, dict):
                continue
            st = str(b.get("status") or "other")
            counts[st if st in counts else "other"] += 1
        brief = _lap_brief(pool, queue_counts=counts)
        # 自动标 done（池耗尽且无在途）
        if (
            str(pool.get("status") or "") == "running"
            and brief.get("complete")
            and int(pool.get("n") or 0) > 0
        ):
            pool["status"] = "done"
            pool["finished_at"] = pool.get("finished_at") or _now()
            _save_json(_lap_pool_path(), pool)
            brief = _lap_brief(pool, queue_counts=counts)
        return {"ok": True, "lap": brief, "updated_at": _now()}


def seed_lap_pool(
    goods_ids: list[str],
    *,
    lap_id: str = "",
    replace: bool = True,
    append: bool = False,
    chunk: int = DEFAULT_LAP_CHUNK,
    scheme: str = "1x3",
    workers: int = 3,
    queue_mode: str = "board_refresh",
    ttl_sec: int = 43200,
    note: str = "",
    final: bool = True,
) -> dict[str, Any]:
    """本机一次（或分卷）上传全量 keep ID。

    - replace=True：新开圈，覆盖池并 cursor=0
    - append=True：同 lap_id 追加 ID（分卷上传）；final=True 后 status=running
    """
    incoming: list[str] = []
    seen_in: set[str] = set()
    for g in goods_ids or []:
        gid = str(g or "").strip()
        if len(gid) != 24 or gid in seen_in:
            continue
        seen_in.add(gid)
        incoming.append(gid)
    if not incoming and replace:
        return {"ok": False, "error": "empty_goods_ids"}

    with _lock:
        os.makedirs(_root(), exist_ok=True)
        old = _load_json(_lap_pool_path(), _empty_lap_pool())
        lid = str(lap_id or "").strip() or (
            f"lap-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        do_append = bool(append) and (not replace) and str(old.get("lap_id") or "") == lid
        if do_append:
            ids = list(old.get("goods_ids") or [])
            have = {str(x).strip() for x in ids}
            added = 0
            for g in incoming:
                if g not in have:
                    ids.append(g)
                    have.add(g)
                    added += 1
            cursor = int(old.get("cursor") or 0)
            batches_cut = int(old.get("batches_cut") or 0)
            seeded_at = str(old.get("seeded_at") or _now())
        else:
            ids = list(incoming)
            added = len(ids)
            cursor = 0
            batches_cut = 0
            seeded_at = _now()

        chunk_use = max(1000, int(chunk or DEFAULT_LAP_CHUNK))
        pool = {
            "version": 1,
            "lap_id": lid,
            "status": "running" if final else "seeding",
            "goods_ids": ids,
            "n": len(ids),
            "cursor": cursor,
            "chunk": chunk_use,
            "batches_cut": batches_cut,
            "scheme": str(scheme or "1x3"),
            "workers": int(workers or 3),
            "queue_mode": str(queue_mode or "board_refresh"),
            "ttl_sec": int(ttl_sec or 43200),
            "note": str(note or "")[:300],
            "seeded_at": seeded_at,
            "finished_at": "",
        }
        _save_json(_lap_pool_path(), pool)
        return {
            "ok": True,
            "lap_id": lid,
            "n": len(ids),
            "added": added,
            "chunk": chunk_use,
            "status": pool["status"],
            "final": bool(final),
            "appended": bool(do_append),
        }


def _materialize_lap_chunk_locked(
    batches: dict[str, Any],
    pool: dict[str, Any],
) -> tuple[str, dict[str, Any]] | None:
    """从 lap 池切一块写入 pending；调用方已持 _lock。"""
    if str(pool.get("status") or "") != "running":
        return None
    ids_all = list(pool.get("goods_ids") or [])
    n = len(ids_all)
    cur = int(pool.get("cursor") or 0)
    if cur >= n or n <= 0:
        pool["status"] = "done"
        pool["finished_at"] = pool.get("finished_at") or _now()
        _save_json(_lap_pool_path(), pool)
        return None
    chunk = max(1000, int(pool.get("chunk") or DEFAULT_LAP_CHUNK))
    slice_ids = [str(x).strip() for x in ids_all[cur : cur + chunk] if str(x).strip()]
    if not slice_ids:
        pool["cursor"] = n
        pool["status"] = "done"
        pool["finished_at"] = _now()
        _save_json(_lap_pool_path(), pool)
        return None
    bid = f"wbf-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    n_ids = len(slice_ids)
    ttl_use = max(DEFAULT_COMPAT_GRACE_SEC, int(pool.get("ttl_sec") or 43200))
    row: dict[str, Any] = {
        "batch_id": bid,
        "status": "pending",
        "scheme": str(pool.get("scheme") or "1x3"),
        "workers": int(pool.get("workers") or 3),
        "rotate_every": 0,
        "queue_mode": str(pool.get("queue_mode") or "board_refresh"),
        "ttl_sec": int(ttl_use),
        "goods_ids": slice_ids,
        "n": n_ids,
        "created_at": _now(),
        "claimed_by": "",
        "claimed_at": "",
        "expires_at": "",
        "expires_ts": 0,
        "note": f"lap_auto {pool.get('lap_id')} cursor={cur}+{n_ids}",
        "lap_id": str(pool.get("lap_id") or ""),
        "lease_mode": "heartbeat",
        "idle_grace_sec": DEFAULT_IDLE_GRACE_SEC,
        "compat_grace_sec": int(ttl_use),
        "abs_max_sec": DEFAULT_ABS_MAX_SEC,
    }
    batches[bid] = row
    pool["cursor"] = cur + n_ids
    pool["batches_cut"] = int(pool.get("batches_cut") or 0) + 1
    if pool["cursor"] >= n:
        # 池切完，等在途结案后 lap_status 标 done
        pass
    _save_json(_lap_pool_path(), pool)
    return bid, row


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
            "workers": max(1, min(int(workers or 3), 3)),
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


def _normalize_prefer_modes(prefer_modes: list[str] | None) -> list[str]:
    """claim 优先队列：按顺序匹配 queue_mode；空=兼容旧行为（任意 pending）。"""
    out: list[str] = []
    seen: set[str] = set()
    for m in prefer_modes or []:
        mode = str(m or "").strip().lower()
        if not mode or mode in seen:
            continue
        seen.add(mode)
        out.append(mode)
    return out


def claim_batch(
    worker_id: str,
    *,
    batch_id: str | None = None,
    ttl_sec: int | None = None,
    resume: bool = False,
    prefer_modes: list[str] | None = None,
) -> dict[str, Any]:
    wid = str(worker_id or "").strip() or "worker"
    want = str(batch_id or "").strip()
    prefer = _normalize_prefer_modes(prefer_modes)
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
                qm = str(row.get("queue_mode") or "").strip().lower()
                if (not prefer) or (qm in prefer):
                    picked = (want, row)
        if picked is None:
            pending = [
                (str(b.get("created_at") or ""), bid, b)
                for bid, b in batches.items()
                if isinstance(b, dict) and str(b.get("status") or "") == "pending"
            ]
            pending.sort(key=lambda x: x[0])
            if prefer:
                # 硬约束：除盯梢专用 board_refresh* 外，只要队列有 user_watch 必须绝对置顶优先
                eff_prefer = list(prefer)
                prefer_all_refresh = bool(eff_prefer) and all(
                    str(m).startswith("board_refresh") for m in eff_prefer
                )
                if (not prefer_all_refresh) and "user_watch" not in eff_prefer:
                    eff_prefer = ["user_watch"] + eff_prefer
                by_mode: dict[str, list[tuple[str, str, dict]]] = {}
                for item in pending:
                    qm = str(item[2].get("queue_mode") or "").strip().lower() or "mixed"
                    by_mode.setdefault(qm, []).append(item)
                for mode in eff_prefer:
                    cands = by_mode.get(mode) or []
                    if cands:
                        _c, bid, row = cands[0]
                        picked = (bid, row)
                        break
            elif pending:
                # 未指定 prefer_modes 时仍保证 user_watch 绝对置顶，hot_tail 垫后
                by_mode_def: dict[str, list[tuple[str, str, dict]]] = {}
                for item in pending:
                    qm = str(item[2].get("queue_mode") or "").strip().lower() or "mixed"
                    by_mode_def.setdefault(qm, []).append(item)
                for mode in (
                    "user_watch",
                    "board_refresh_mac",
                    "board_refresh_win",
                    "board_refresh",
                    "mixed",
                    "hot_tail",
                ):
                    cands = by_mode_def.get(mode) or []
                    if cands:
                        _c, bid, row = cands[0]
                        picked = (bid, row)
                        break
                if picked is None:
                    _c, bid, row = pending[0]
                    picked = (bid, row)

        if picked is None:
            # 无 pending：从全量 lap 池自切一块再领（仅当未限制 mode，或允许 board_refresh*）
            allow_lap = (not prefer) or any(
                str(m).startswith("board_refresh") for m in prefer
            )
            if allow_lap:
                pool = _load_json(_lap_pool_path(), _empty_lap_pool())
                cut = _materialize_lap_chunk_locked(batches, pool)
                if cut is not None:
                    picked = cut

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
        # 日本机 push 路径：任务不经云 claim，上传时按 manifest 自动登记 stub 批
        if not isinstance(row, dict):
            qm = str(man.get("queue_mode") or "").strip() or (
                "p05_shop_probe" if str(bid).startswith("p05jp-") else "board_refresh"
            )
            row = {
                "batch_id": bid,
                "status": "claimed",
                "scheme": str(man.get("scheme") or "1x3"),
                "workers": 3,
                "rotate_every": 0,
                "queue_mode": qm,
                "ttl_sec": 43200,
                "goods_ids": [],
                "n": int(ok_n + fail_n),
                "created_at": _now(),
                "claimed_by": wid,
                "claimed_at": _now(),
                "note": "auto_stub_from_result_upload",
                "source": "jp_probe_inbox" if str(bid).startswith("p05jp-") else "orphan_upload",
            }
            batches[bid] = row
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

    # orphan/push 上传：结果已落盘 pending 即可 apply；仅真·全失败才标 rejected
    if all_fail:
        ret_status = "rejected_all_fail"
    elif batch_finalized:
        ret_status = "pending"
    else:
        ret_status = "pending"
    return {
        "ok": True,
        "result_id": rid,
        "batch_id": bid,
        "worker_id": wid,
        "bytes": len(raw),
        "status": ret_status,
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


def list_results(
    *,
    status: str = "pending",
    limit: int = 50,
    worker_id: str = "",
    newest_first: bool = True,
) -> dict[str, Any]:
    """列出中转仓结果。

    - worker_id 非空时精确/前缀过滤（如 jp-store-board）
    - 默认 newest_first：避免海量旧 Mac pending 淹没当日店铺包
    """
    want = str(status or "pending").strip()
    wid_filter = str(worker_id or "").strip().lower()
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
            wid = str(row.get("worker_id") or "").strip()
            if wid_filter:
                wl = wid.lower()
                if wid_filter not in wl and not wl.startswith(wid_filter):
                    man = row.get("manifest") if isinstance(row.get("manifest"), dict) else {}
                    qm = str((man or {}).get("queue_mode") or "").lower()
                    kind = str((man or {}).get("kind") or "").lower()
                    bid = str(row.get("batch_id") or "").lower()
                    if (
                        wid_filter not in qm
                        and wid_filter not in kind
                        and wid_filter not in bid
                    ):
                        continue
            rows.append(
                {
                    "result_id": row.get("result_id"),
                    "batch_id": row.get("batch_id"),
                    "worker_id": wid,
                    "status": st,
                    "bytes": row.get("bytes"),
                    "created_at": row.get("created_at"),
                    "manifest": row.get("manifest") or {},
                }
            )
        rows.sort(
            key=lambda r: str(r.get("created_at") or ""),
            reverse=bool(newest_first),
        )
        lim = max(1, min(int(limit or 50), 500))
        sliced = rows[:lim]
        return {
            "ok": True,
            "n": len(sliced),
            "total_matched": len(rows),
            "items": sliced,
        }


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
