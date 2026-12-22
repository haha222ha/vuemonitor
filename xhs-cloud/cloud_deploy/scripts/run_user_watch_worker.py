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
                shop_id = str(detail.get("shop_id") or detail.get("store_id") or "").strip().lower()
                rows.append(
                    {
                        "goods_id": gid,
                        "ok": True,
                        "status": "ok",
                        "sold_num": sold,
                        "price": price,
                        "shop_id": shop_id,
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
                # 另路：用户监控了该店商品 → 详情 sellerH5 粉销回写监控店铺（列表巡检不改粉销）
                try:
                    _update_shop_watch_metrics_from_goods_detail(detail)
                except Exception as e:
                    print(f"[user-watch] shop metrics backfill fail gid={gid}: {e}", flush=True)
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


def _update_shop_watch_metrics_from_goods_detail(detail: dict) -> None:
    """监控商品详情 → 回写 member_shop_watchlist 粉/销（仅该 store_id 已在监控店名单时）。"""
    if not isinstance(detail, dict):
        return
    sid = str(detail.get("shop_id") or detail.get("store_id") or "").strip().lower()
    if len(sid) != 24:
        return
    fans = _parse_cn_num_shop(detail.get("fans_count") or detail.get("store_followers") or 0)
    sales = _parse_cn_num_shop(
        detail.get("shop_total_sales") or detail.get("store_sales") or 0
    )
    sname = str(detail.get("shop_name") or detail.get("store_name") or "").strip()[:120]
    if fans <= 0 and sales <= 0 and not sname:
        return
    try:
        from cloud_deploy.cloud_api import database_pg as db
    except Exception:
        return
    with db._conn() as c:
        with c.cursor() as cur:
            cur.execute(
                """
                UPDATE member_shop_watchlist
                SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                    fans_count = CASE WHEN %s > 0 THEN %s ELSE fans_count END,
                    shop_sales = CASE WHEN %s > 0 THEN %s ELSE shop_sales END
                WHERE store_id = %s
                """,
                (sname, fans, fans, sales, sales, sid),
            )
            n = cur.rowcount if cur.rowcount is not None else 0
    if n:
        print(
            f"[user-watch] shop-watch metrics from goods_detail store={sid} "
            f"fans={fans} sales={sales} rows={n}",
            flush=True,
        )


SHOP_WATCH_MAX_PAGES = max(1, min(80, int(os.environ.get("XHS_SHOP_WATCH_MAX_PAGES") or 80)))
SHOP_WATCH_MAX_GOODS = max(50, min(1500, int(os.environ.get("XHS_SHOP_WATCH_MAX_GOODS") or 1500)))


def _shelf_time_str(raw) -> str:
    try:
        n = int(raw or 0)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n > 10_000_000_000:
        n = n // 1000
    try:
        return datetime.fromtimestamp(n).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def _norm_img(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    return s[:500]


def _extract_js_object_after(html: str, marker: str) -> str:
    """从 marker 后取配对大括号 JSON 对象（支持嵌套）。"""
    import re

    m = re.search(marker, html)
    if not m:
        return ""
    i = m.end()
    start = None
    depth = 0
    for j, ch in enumerate(html[i:], i):
        if ch == "{":
            if start is None:
                start = j
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                return html[start : j + 1]
    return ""


def _apply_store_index_metrics(out: dict, store_index: dict) -> None:
    """只从 StoreIndex 店头字段取粉/销；禁止递归扫商品树里的 soldQuantity。"""
    if not isinstance(store_index, dict):
        return
    brand = store_index.get("brand") if isinstance(store_index.get("brand"), dict) else {}
    seller = store_index.get("sellerInfo") if isinstance(store_index.get("sellerInfo"), dict) else {}
    popup = store_index.get("popupShopInfo") if isinstance(store_index.get("popupShopInfo"), dict) else {}

    if not out.get("store_name"):
        name = (
            str(popup.get("shopName") or "").strip()
            or str(seller.get("title") or seller.get("shopname") or seller.get("name") or "").strip()
            or str(brand.get("name") or "").strip()
        )
        if name:
            out["store_name"] = name[:120]

    # 店粉：与商品详情页一致。fansAmount → fansCount → brand.fansNum（个店页常见，例 1575）
    if not out.get("fans_count"):
        for src in (seller, popup, brand):
            n = _parse_cn_num_shop(
                src.get("fansAmount") if src.get("fansAmount") not in (None, "") else src.get("fans")
            )
            if n > 0:
                out["fans_count"] = n
                break
        if not out.get("fans_count"):
            for n in (
                _parse_cn_num_shop(seller.get("fansCount")),
                _parse_cn_num_shop(popup.get("fansCount")),
                _parse_cn_num_shop(brand.get("fansNum") or brand.get("fans_num")),
            ):
                if n > 0:
                    out["fans_count"] = n
                    break

    # 店销：salesVolume / salesCount；禁止商品树 soldQuantity。缺则留给商品详情 sellerH5
    if not out.get("shop_sales"):
        for src in (seller, popup, brand):
            n = _parse_cn_num_shop(
                src.get("salesVolume")
                if src.get("salesVolume") not in (None, "")
                else (src.get("salesCount") or src.get("sales"))
            )
            if n > 0:
                out["shop_sales"] = n
                break


def _fetch_vendor_header(store_id: str) -> dict:
    """店头：店名/粉/店销。权威 = vendor/shop 页 StoreIndex 的 fansAmount/salesVolume。"""
    import urllib.request

    out = {"store_name": "", "fans_count": 0, "shop_sales": 0, "header_ok": False}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    for url in (
        f"https://www.xiaohongshu.com/vendor/{store_id}",
        f"https://www.xiaohongshu.com/shop/{store_id}",
    ):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                html = r.read().decode("utf-8", errors="ignore")
        except Exception:
            continue
        for marker in (r"window\.__INITIAL_SSR_STATE__\s*=\s*", r"window\.__INITIAL_STATE__\s*=\s*"):
            raw = _extract_js_object_after(html, marker)
            if not raw:
                continue
            raw_js = raw.replace(":undefined", ":null")
            try:
                st = json.loads(raw_js)
            except Exception:
                continue
            if not isinstance(st, dict):
                continue
            si = st.get("StoreIndex") or st.get("ShopIndex") or {}
            if not isinstance(si, dict) or not si:
                # 少数包把 StoreIndex 摊在根上
                if any(k in st for k in ("sellerInfo", "popupShopInfo", "brand")):
                    si = st
                else:
                    continue
            _apply_store_index_metrics(out, si)
            out["header_ok"] = True
            if out.get("store_name") or out.get("fans_count") or out.get("shop_sales"):
                return out
        # HTML 兜底：仅匹配「N粉丝 / N总销量」文案，避免扫到商品销量
        import re

        if not out.get("fans_count"):
            m = re.search(r"([\d.]+万?)\s*粉丝", html)
            if m:
                out["fans_count"] = _parse_cn_num_shop(m.group(1))
                out["header_ok"] = True
        if not out.get("shop_sales"):
            m = re.search(r"([\d.]+万?)\s*(?:总销量|已售)", html)
            if m:
                out["shop_sales"] = _parse_cn_num_shop(m.group(1))
                out["header_ok"] = True
        if out.get("header_ok"):
            return out
    return out


def _fetch_skus_page(store_id: str, page: int) -> tuple[list[dict], bool, bool]:
    """Web 店铺商品列表一页。返回 (goods, has_more, risk)。"""
    import requests

    url = f"https://www.xiaohongshu.com/api/store/vs/{store_id}/skus?page={page}&anti_crawler=1"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": f"https://www.xiaohongshu.com/vendor/{store_id}",
    }
    try:
        r = requests.get(url, headers=headers, timeout=(5, 12))
    except Exception:
        return [], False, False
    if r.status_code in (403, 429, 461):
        return [], False, True
    if r.status_code != 200:
        return [], False, False
    try:
        data = r.json()
    except Exception:
        return [], False, False
    if data.get("error_code") == 461:
        return [], False, True
    if not (data.get("error_code") == 0 or data.get("success") is True):
        return [], False, False
    raw = data.get("data")
    if raw is None:
        return [], False, False
    if isinstance(raw, list):
        items = raw
        no_more = len(items) < 20
    elif isinstance(raw, dict):
        no_more = bool(raw.get("no_more_items"))
        items = raw.get("items") or raw.get("skus") or []
        if not isinstance(items, list):
            items = []
    else:
        return [], False, False
    goods: list[dict] = []
    for p in items:
        if not isinstance(p, dict):
            continue
        # 商品页主键是 id；item_id 常差末位，禁止优先 item_id
        gid = str(p.get("id") or p.get("item_id") or "").strip()
        if len(gid) != 24:
            continue
        pi = p.get("price_info") if isinstance(p.get("price_info"), dict) else {}
        ep = pi.get("expected_price") if isinstance(pi.get("expected_price"), dict) else {}
        sp = pi.get("sku_price") if isinstance(pi.get("sku_price"), dict) else {}
        try:
            price = float(ep.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        sold = _parse_cn_num_shop(
            p.get("sold_count") or p.get("soldCount") or p.get("sales") or p.get("sold") or 0
        )
        goods.append(
            {
                "goods_id": gid,
                "title": str(p.get("card_title") or p.get("desc") or "")[:120],
                "price": price,
                "sold": sold,
                "shelf_time": _shelf_time_str(p.get("on_shelf_time") or 0),
                "image_url": _norm_img(p.get("image") or p.get("image_url") or ""),
            }
        )
    has_more = (not no_more) and bool(items)
    return goods, has_more, False


def _enrich_shop_metrics_via_goods_detail(out: dict) -> None:
    """权威粉销 = 商品详情页 sellerH5（与监控商品同源），例：粉丝 1575 / 已售 2.9万。"""
    goods = out.get("goods") or []
    if not goods:
        return
    try:
        from xhs_full_sold_fetch import fetch_sold_detail
    except Exception as e:
        print(f"[shop-watch] import fetch_sold_detail fail: {e}", flush=True)
        return
    # 店头粉销值得降级链；api 461 时走 drissionpage（云端有 Cookie 时常通）
    engines = ("api", "drissionpage") if ALLOW_FALLBACK else ("api", "drissionpage")
    for g in goods[:3]:
        gid = str((g or {}).get("goods_id") or "").strip()
        if len(gid) != 24:
            continue
        detail = None
        status = "fail"
        for eng in engines:
            try:
                detail, status, meta = fetch_sold_detail(
                    gid, engine=eng, auto_fallback=False
                )
            except Exception as e:
                print(f"[shop-watch] detail fail gid={gid} eng={eng}: {e}", flush=True)
                continue
            if status == "ok" and isinstance(detail, dict):
                break
            print(
                f"[shop-watch] detail {status} gid={gid} eng={eng} "
                f"msg={(meta or {}).get('message', '')[:80]}",
                flush=True,
            )
            detail = None
        if not isinstance(detail, dict):
            continue
        fans = _parse_cn_num_shop(detail.get("fans_count") or detail.get("store_followers") or 0)
        sales = _parse_cn_num_shop(
            detail.get("shop_total_sales") or detail.get("store_sales") or 0
        )
        name = str(detail.get("shop_name") or detail.get("store_name") or "").strip()
        if fans > 0:
            out["fans_count"] = fans
        if sales > 0:
            out["shop_sales"] = sales
        if name:
            out["store_name"] = name[:120]
        if fans > 0 or sales > 0:
            out["metrics_from"] = "goods_detail"
            print(
                f"[shop-watch] metrics via goods_detail gid={gid} fans={fans} sales={sales}",
                flush=True,
            )
            return


def _fetch_vendor_web_snapshot(store_id: str) -> dict:
    """会员监控店铺：只采 Web 全店商品列表（上架时间）。

    写死：列表巡检不改店粉/店销（粉销来自「店铺信息」；最新粉销走监控商品详情另路）。
    """
    sid = str(store_id or "").strip().lower()
    out: dict = {
        "store_name": "",
        "fans_count": 0,
        "shop_sales": 0,
        "goods": [],
        "catalog_ok": False,
        "catalog_risk": False,
    }
    # 仅取店名，不把 header 粉销写入 snap（避免列表巡检改粉销）
    try:
        hdr = _fetch_vendor_header(sid)
        if isinstance(hdr, dict) and hdr.get("store_name"):
            out["store_name"] = str(hdr.get("store_name") or "")[:120]
    except Exception:
        pass
    seen: set[str] = set()
    for page in range(SHOP_WATCH_MAX_PAGES):
        if _STOP:
            break
        page_goods, has_more, risk = _fetch_skus_page(sid, page)
        if risk:
            out["catalog_risk"] = True
            print(f"[user-watch] 店铺列表风控 store={sid} page={page}", flush=True)
            break
        out["catalog_ok"] = True
        for g in page_goods:
            gid = g["goods_id"]
            if gid in seen:
                continue
            seen.add(gid)
            out["goods"].append(g)
            if len(out["goods"]) >= SHOP_WATCH_MAX_GOODS:
                has_more = False
                break
        if not has_more or not page_goods:
            break
        time.sleep(0.35)
    return out


def _persist_shop_watch_snap(store_id: str, snap: dict) -> dict:
    """写入 shop_goods_snapshot（含 shelf_time/image）并回写店表；sold 覆盖不写 GREATEST。"""
    sid = str(store_id or "").strip().lower()
    goods = snap.get("goods") or []
    from cloud_deploy.cloud_api import database_pg as db

    with db._conn() as c:
        with c.cursor() as cur:
            # 扩列（幂等）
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
            # Web 列表巡检：只回写在售/上新/巡检时间；店粉店销保持不动
            cur.execute(
                """
                UPDATE member_shop_watchlist
                SET store_name = COALESCE(NULLIF(%s, ''), store_name),
                    goods_count = %s,
                    new_7d_count = %s,
                    last_crawled_at = NOW()
                WHERE store_id = %s
                """,
                (
                    snap.get("store_name") or "",
                    int(g_cnt or 0),
                    int(new_7d or 0),
                    sid,
                ),
            )
    return {
        "store_id": sid,
        "goods": len(goods),
        "goods_count": int(g_cnt or 0),
        "new_7d_count": int(new_7d or 0),
        "catalog_ok": bool(snap.get("catalog_ok")),
    }


def _resolve_shop_schedule() -> tuple[bool, int, int]:
    """独立店铺定时：shop_watch_schedule.json；缺省跟监控商品时刻、默认开。"""
    enabled, hour, minute = _resolve_schedule()
    try:
        p = _web_bf_dir() / "shop_watch_schedule.json"
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if "enabled" in d:
                    enabled = bool(d.get("enabled"))
                if d.get("hhmm"):
                    hour, minute = _parse_hhmm(str(d.get("hhmm")), default_h=hour, default_m=minute)
    except Exception:
        pass
    return enabled, hour, minute


def _maybe_daily_shop_watch_scan() -> None:
    """按店铺定时巡检会员私有监控店：Web 全店列表（上新）；每轮最多 5 家。"""
    enabled, hour, minute = _resolve_shop_schedule()
    if not enabled:
        return
    now = datetime.now()
    if (now.hour, now.minute) < (hour, minute):
        return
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
            meta = _persist_shop_watch_snap(sid, snap)
            print(
                f"[user-watch] 监控店铺巡检完成 store={sid} "
                f"goods={meta.get('goods')} new_7d={meta.get('new_7d_count')}",
                flush=True,
            )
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
