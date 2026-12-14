# -*- coding: utf-8 -*-
"""云主机专用：会员监控商品（user_watch）独立采集守护。

职责边界（写死）：
1. 只认 queue_mode='user_watch'，绝不领取 hot_tail / board_refresh / mixed / missing_store。
2. 并发硬上限 1x3（workers <= 3），默认仅用轻量 api 引擎（不启 Chromium，省 2c4g 内存）。
3. 采完直接写入 watch_goods_snaps 并重算 member_watchlist 指标，无需额外从机或本机中转。
4. 每日定时（默认 06:00 后首次轮询）自动把所有会员开启 auto_track 的监控商品入队一次。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import signal
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CLOUD_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
if CLOUD_ROOT not in sys.path:
    sys.path.insert(0, CLOUD_ROOT)
CRAWLER_RT = os.path.join(CLOUD_ROOT, "cloud_deploy", "crawler_runtime")
if CRAWLER_RT not in sys.path:
    sys.path.insert(0, CRAWLER_RT)

from cloud_deploy.scripts.bootstrap_env import bootstrap  # noqa: E402

WORKER_ID = (os.environ.get("XHS_USER_WATCH_WORKER_ID") or "cloud-user-watch").strip()
POLL_SEC = max(5, int(os.environ.get("XHS_USER_WATCH_POLL_SEC") or 15))
WORKERS = max(1, min(3, int(os.environ.get("XHS_USER_WATCH_WORKERS") or 3)))
DAILY_HOUR = max(0, min(23, int(os.environ.get("XHS_USER_WATCH_DAILY_HOUR") or 6)))
ALLOW_FALLBACK = os.environ.get("XHS_USER_WATCH_FALLBACK", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)

_STOP = False


def _on_sig(_sig, _frame):
    global _STOP
    _STOP = True


def _daily_state_path() -> Path:
    from cloud_deploy.cloud_api.config import get_settings

    root = Path(get_settings().xhs_data_dir or "/opt/xhs-cloud/data") / "web_bf"
    root.mkdir(parents=True, exist_ok=True)
    return root / "user_watch_daily_state.json"


def _schedule_enabled() -> bool:
    """读运维 watch_schedule.json；缺省开启。显式 enabled=false 才跳过每日入队。"""
    try:
        from cloud_deploy.cloud_api.config import get_settings

        p = Path(get_settings().xhs_data_dir or "/opt/xhs-cloud/data") / "web_bf" / "watch_schedule.json"
        if not p.is_file():
            return True
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and "enabled" in d:
            return bool(d.get("enabled"))
    except Exception:
        pass
    return True


def _maybe_daily_enqueue(db, web_bf_store) -> None:
    now = datetime.now()
    if now.hour < DAILY_HOUR:
        return
    if not _schedule_enabled():
        return
    today = now.strftime("%Y-%m-%d")
    sp = _daily_state_path()
    try:
        if sp.is_file():
            st = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("date") == today:
                return
    except Exception:
        pass

    if not hasattr(db, "list_all_auto_track_watchlist_goods_ids"):
        print("[user-watch] 每日入队跳过：库无 list_all_auto_track_watchlist_goods_ids", flush=True)
        return
    gids = db.list_all_auto_track_watchlist_goods_ids() or []
    if not gids:
        print(f"[user-watch] 每日入队：无 auto_track 监控货 date={today}", flush=True)
    enqueued_batches = 0
    if gids:
        for i in range(0, len(gids), 100):
            chunk = gids[i : i + 100]
            res = web_bf_store.enqueue_batch(
                chunk,
                scheme="1x3",
                workers=3,
                rotate_every=0,
                queue_mode="user_watch",
                ttl_sec=43200,
                note=f"cloud_daily_auto n={len(chunk)}",
            )
            if res.get("ok"):
                enqueued_batches += 1
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "date": today,
                "at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "goods_count": len(gids),
                "batches": enqueued_batches,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    tmp.replace(sp)
    print(
        f"[user-watch] 每日自动入队完成 date={today} goods={len(gids)} batches={enqueued_batches}",
        flush=True,
    )


def _build_zip_bytes(batch_id: str, rows: list[dict], ok_n: int, fail_n: int) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "batch_id": batch_id,
        "worker_id": WORKER_ID,
        "queue_mode": "user_watch",
        "scheme": "1x3",
        "ok_n": ok_n,
        "fail_n": fail_n,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    lines = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("rows.jsonl", lines)
    return buf.getvalue()


def _process_batch(batch: dict, db, web_bf_store) -> dict:
    from xhs_full_sold_fetch import fetch_sold_detail

    bid = str(batch.get("batch_id") or "").strip()
    gids = [str(x).strip() for x in (batch.get("goods_ids") or []) if len(str(x).strip()) == 24]
    today = datetime.now().strftime("%Y-%m-%d")
    rows: list[dict] = []
    snaps: list[dict] = []
    ok_n = 0
    fail_n = 0

    def _crawl_one(gid: str) -> tuple[str, dict | None, str, dict]:
        detail, status, meta = fetch_sold_detail(
            gid,
            engine="api",
            auto_fallback=ALLOW_FALLBACK,
        )
        return gid, detail, str(status or "fail"), dict(meta or {})

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = [pool.submit(_crawl_one, gid) for gid in gids]
        done_cnt = 0
        for fut in as_completed(futs):
            gid, detail, status, meta = fut.result()
            done_cnt += 1
            if status == "ok" and isinstance(detail, dict):
                ok_n += 1
                sold = int(detail.get("real_sales") or 0)
                price = float(detail.get("deal_price") or detail.get("product_price") or 0)
                rows.append(
                    {
                        "goods_id": gid,
                        "ok": True,
                        "status": "ok",
                        "sold_num": sold,
                        "price": price,
                        "shop_id": str(detail.get("shop_id") or ""),
                        "shop_name": str(detail.get("shop_name") or ""),
                    }
                )
                # 禁止写死 delta_1d=0：否则 metrics 会当成真零增量，有采也全显示走平。
                # 不传 delta_1d，交给 recompute/metrics_from_snaps 用相邻 sold_num 做差。
                snaps.append(
                    {
                        "goods_id": gid,
                        "snap_date": today,
                        "sold_num": sold,
                        "price": price,
                        "fetch_status": "ok",
                    }
                )
            else:
                fail_n += 1
                rows.append(
                    {
                        "goods_id": gid,
                        "ok": False,
                        "status": status,
                        "error": str(meta.get("message") or status),
                    }
                )
            if done_cnt % 20 == 0:
                try:
                    web_bf_store.heartbeat_batch(
                        bid,
                        worker_id=WORKER_ID,
                        progress_done=done_cnt,
                        progress_total=len(gids),
                    )
                except Exception:
                    pass

    if snaps and hasattr(db, "ingest_watch_goods_snaps"):
        db.ingest_watch_goods_snaps(snaps)
    if hasattr(db, "recompute_member_watch_metrics"):
        db.recompute_member_watch_metrics()

    zbytes = _build_zip_bytes(bid, rows, ok_n, fail_n)
    saved = web_bf_store.save_result_zip(zbytes, filename=f"{bid}.zip", worker_id=WORKER_ID)
    rid = str((saved or {}).get("result_id") or "").strip()
    if rid:
        web_bf_store.ack_result(rid, ok=True, note="cloud_user_watch_direct")

    print(
        f"[user-watch] 批次完成 batch={bid} total={len(gids)} ok={ok_n} fail={fail_n} snaps={len(snaps)}",
        flush=True,
    )
    return {"ok": True, "batch_id": bid, "ok_n": ok_n, "fail_n": fail_n, "snaps": len(snaps)}


def run_once() -> bool:
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api import web_bf_store

    _maybe_daily_enqueue(db, web_bf_store)
    claimed = web_bf_store.claim_batch(
        worker_id=WORKER_ID,
        prefer_modes=["user_watch"],
    )
    if not claimed.get("ok") or not int(claimed.get("claimed") or 0):
        return False
    batch = claimed.get("batch")
    if not isinstance(batch, dict) or not str(batch.get("batch_id") or "").strip():
        return False
    _process_batch(batch, db, web_bf_store)
    return True


def main() -> None:
    os.environ.setdefault("XHS_ENABLE_PLAYWRIGHT", "0")
    bootstrap()
    ap = argparse.ArgumentParser(description="Cloud User Watch Worker (user_watch only, 1x3)")
    ap.add_argument("--once", action="store_true", help="只执行一轮后退出")
    ap.add_argument("--loop", action="store_true", help="常驻轮询")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    print(
        f"[user-watch] 启动 worker={WORKER_ID} workers={WORKERS} poll={POLL_SEC}s daily_hour={DAILY_HOUR}",
        flush=True,
    )
    if args.once or not args.loop:
        run_once()
        return

    while not _STOP:
        try:
            did = run_once()
            if did:
                continue
        except Exception as e:
            print(f"[user-watch] 轮询异常: {e}", flush=True)
        for _ in range(POLL_SEC):
            if _STOP:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
