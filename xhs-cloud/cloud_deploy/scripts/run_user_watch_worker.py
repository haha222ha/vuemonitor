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


def _web_bf_dir() -> Path:
    from cloud_deploy.cloud_api.config import get_settings

    root = Path(get_settings().xhs_data_dir or "/opt/xhs-cloud/data") / "web_bf"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _daily_state_path() -> Path:
    return _web_bf_dir() / "user_watch_daily_state.json"


def _parse_hhmm(raw: str | None, *, default_h: int = 6, default_m: int = 0) -> tuple[int, int]:
    s = str(raw or "").strip()
    if len(s) >= 4 and ":" in s:
        try:
            hh, mm = s.split(":", 1)[:2]
            return max(0, min(23, int(hh))), max(0, min(59, int(mm[:2])))
        except (TypeError, ValueError):
            pass
    return default_h, default_m


def _resolve_schedule() -> tuple[bool, int, int]:
    """读 watch_schedule.json 的 enabled + hhmm；缺省开启、时刻回落 DAILY_HOUR:00。

    会员页保存的 hhmm 会同步写到此文件；禁止只认环境变量小时而忽略 UI 设定。
    """
    enabled = True
    hour, minute = DAILY_HOUR, 0
    try:
        p = _web_bf_dir() / "watch_schedule.json"
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if "enabled" in d:
                    enabled = bool(d.get("enabled"))
                if d.get("hhmm"):
                    hour, minute = _parse_hhmm(str(d.get("hhmm")), default_h=DAILY_HOUR, default_m=0)
    except Exception:
        pass
    return enabled, hour, minute


def _gids_missing_today_snap(db, gids: list[str], today: str) -> list[str]:
    """今日尚无成功快照的监控货 → 允许补入队（防「写了 daily_state 但采失败/未采」假完成）。"""
    if not gids:
        return []
    try:
        import psycopg2.extras
        from cloud_deploy.cloud_api.database_pg import _conn

        conn = _conn()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
                c.execute("SET search_path TO xhs_monitor, public")
                c.execute(
                    """
                    SELECT DISTINCT goods_id
                      FROM watch_goods_snaps
                     WHERE snap_date = %s::date
                       AND goods_id = ANY(%s)
                       AND COALESCE(fetch_status, 'ok') = 'ok'
                    """,
                    (today, list(gids)),
                )
                have = {
                    str(r.get("goods_id") or "").strip()
                    for r in (c.fetchall() or [])
                    if r and r.get("goods_id")
                }
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return [g for g in gids if g not in have]
    except Exception as e:
        print(f"[user-watch] 查今日快照失败，按全量补入队: {e}", flush=True)
        return list(gids)


def _maybe_daily_enqueue(db, web_bf_store) -> None:
    now = datetime.now()
    enabled, hour, minute = _resolve_schedule()
    if not enabled:
        return
    if (now.hour, now.minute) < (hour, minute):
        return
    today = now.strftime("%Y-%m-%d")
    sp = _daily_state_path()
    already_marked = False
    try:
        if sp.is_file():
            st = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("date") == today:
                already_marked = True
    except Exception:
        pass

    if not hasattr(db, "list_all_auto_track_watchlist_goods_ids"):
        print("[user-watch] 每日入队跳过：库无 list_all_auto_track_watchlist_goods_ids", flush=True)
        return
    all_gids = [str(x).strip() for x in (db.list_all_auto_track_watchlist_goods_ids() or []) if len(str(x).strip()) == 24]
    if already_marked:
        # 当天已入过队：只补「仍无今日快照」的货，避免假完成后销量停在前几天
        gids = _gids_missing_today_snap(db, all_gids, today)
        if not gids:
            return
        note_prefix = "cloud_daily_repair"
        print(
            f"[user-watch] 补入队缺今日快照 goods={len(gids)}/{len(all_gids)} hhmm={hour:02d}:{minute:02d}",
            flush=True,
        )
    else:
        gids = all_gids
        note_prefix = "cloud_daily_auto"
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
                note=f"{note_prefix} n={len(chunk)}",
            )
            if res.get("ok"):
                enqueued_batches += 1
    tmp = sp.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "date": today,
                "at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "hhmm": f"{hour:02d}:{minute:02d}",
                "goods_count": len(gids),
                "all_auto_track": len(all_gids),
                "batches": enqueued_batches,
                "mode": note_prefix,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    tmp.replace(sp)
    print(
        f"[user-watch] 每日自动入队完成 date={today} hhmm={hour:02d}:{minute:02d} "
        f"goods={len(gids)} batches={enqueued_batches} mode={note_prefix}",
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


def _parse_cn_num_shop(v) -> int:
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else 0
    s = str(v).strip().replace(",", "").replace("+", "").replace(" ", "")
    if not s:
        return 0
    try:
        if s.endswith(("万", "w", "W")):
            return int(float(s[:-1]) * 10000)
        return int(float(s))
    except Exception:
        return 0


def _fetch_vendor_web_snapshot(store_id: str) -> dict:
    """轻量 HTTP 拉取小红书 Web 店铺页，提取店名/店粉/店销与商品列表（仅服务用户私有监控店铺）。"""
    import re
    import urllib.request

    url = f"https://www.xiaohongshu.com/vendor/{store_id}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        html = r.read().decode("utf-8", errors="ignore")
    out = {"store_name": "", "fans_count": 0, "shop_sales": 0, "goods": []}
    m_state = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if m_state:
        raw_js = m_state.group(1).replace(":undefined", ":null")
        try:
            st = json.loads(raw_js)
        except Exception:
            st = {}
        # 递归轻量提取店名/粉丝/店销及商品项
        def _walk(obj):
            if isinstance(obj, dict):
                if not out["store_name"] and obj.get("sellerName"):
                    out["store_name"] = str(obj.get("sellerName")).strip()
                if not out["store_name"] and obj.get("shopName"):
                    out["store_name"] = str(obj.get("shopName")).strip()
                if not out["fans_count"] and obj.get("fansCount") is not None:
                    out["fans_count"] = _parse_cn_num_shop(obj.get("fansCount"))
                if not out["shop_sales"] and obj.get("soldQuantity") is not None:
                    out["shop_sales"] = _parse_cn_num_shop(obj.get("soldQuantity"))
                gid = str(obj.get("itemId") or obj.get("goodsId") or obj.get("goods_id") or "").strip()
                title = str(obj.get("title") or obj.get("name") or obj.get("itemName") or "").strip()
                if len(gid) == 24 and title:
                    price = _parse_cn_num_shop(obj.get("price") or obj.get("dealPrice") or 0)
                    if price > 10000:
                        price = round(price / 100.0, 2)
                    sold = _parse_cn_num_shop(obj.get("soldCount") or obj.get("sales") or obj.get("sold") or 0)
                    out["goods"].append({"goods_id": gid, "title": title[:120], "price": price, "sold": sold})
                for v in obj.values():
                    if isinstance(v, (dict, list)):
                        _walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    if isinstance(v, (dict, list)):
                        _walk(v)
        _walk(st)
    # 去重 goods
    uniq_g = {}
    for g in out["goods"]:
        uniq_g[g["goods_id"]] = g
    out["goods"] = list(uniq_g.values())
    return out


def _maybe_daily_shop_watch_scan() -> None:
    """每日轻量巡检会员私有监控店铺（member_shop_watchlist），每轮最多 5 家，并发<=2，不碰高阶功能。"""
    try:
        from cloud_deploy.cloud_api import database_pg as db
        with db._conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT store_id
                    FROM member_shop_watchlist
                    WHERE last_crawled_at IS NULL OR last_crawled_at < NOW() - INTERVAL '20 hours'
                    LIMIT 5
                    """
                )
                sids = [str(r[0]).strip() for r in (cur.fetchall() or []) if r and r[0]]
    except Exception:
        return
    if not sids:
        return
    for sid in sids:
        if _STOP:
            break
        try:
            snap = _fetch_vendor_web_snapshot(sid)
            goods = snap.get("goods") or []
            from cloud_deploy.cloud_api import database_pg as db
            with db._conn() as c:
                with c.cursor() as cur:
                    for g in goods:
                        cur.execute(
                            """
                            INSERT INTO shop_goods_snapshot (store_id, goods_id, title, price, sold, first_seen_at, last_seen_at)
                            VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
                            ON CONFLICT (store_id, goods_id) DO UPDATE
                            SET title = COALESCE(NULLIF(EXCLUDED.title, ''), shop_goods_snapshot.title),
                                price = CASE WHEN EXCLUDED.price > 0 THEN EXCLUDED.price ELSE shop_goods_snapshot.price END,
                                sold = GREATEST(shop_goods_snapshot.sold, EXCLUDED.sold),
                                last_seen_at = NOW()
                            """,
                            (sid, g["goods_id"], g["title"], g["price"], g["sold"]),
                        )
                    cur.execute(
                        """
                        SELECT COUNT(*),
                               COUNT(*) FILTER (WHERE first_seen_at >= NOW() - INTERVAL '7 days')
                        FROM shop_goods_snapshot
                        WHERE store_id = %s
                        """,
                        (sid,),
                    )
                    g_cnt, new_7d = cur.fetchone() or (0, 0)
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
                        (
                            snap.get("store_name") or "",
                            int(snap.get("fans_count") or 0),
                            int(snap.get("fans_count") or 0),
                            int(snap.get("shop_sales") or 0),
                            int(snap.get("shop_sales") or 0),
                            int(g_cnt or 0),
                            int(new_7d or 0),
                            sid,
                        ),
                    )
            print(f"[user-watch] 监控店铺巡检完成 store={sid} goods={len(goods)} new_7d={new_7d}", flush=True)
        except Exception as e:
            print(f"[user-watch] 监控店铺巡检失败 store={sid} err={e}", flush=True)
        time.sleep(2)


def run_once() -> bool:
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api import web_bf_store

    _maybe_daily_enqueue(db, web_bf_store)
    _maybe_daily_shop_watch_scan()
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

    en, hh, mm = _resolve_schedule()
    print(
        f"[user-watch] 启动 worker={WORKER_ID} workers={WORKERS} poll={POLL_SEC}s "
        f"schedule={'on' if en else 'off'}@{hh:02d}:{mm:02d} (env_fallback_h={DAILY_HOUR})",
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
