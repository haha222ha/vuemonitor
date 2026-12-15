# -*- coding: utf-8 -*-
"""会员监控商品 · 云端快照与指标重算（按 user 隔离展示 · 全局 snaps 去重）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

MAX_MEMBER_WATCHLIST = 100
DEFAULT_PAGE_SIZE = 20

SIGNAL_META = {
    "takeoff": {"label": "起飞", "tone": "good"},
    "surge": {"label": "猛增", "tone": "good"},
    "steady": {"label": "稳增", "tone": "ok"},
    "topping": {"label": "见顶", "tone": "warn"},
    "flat": {"label": "走平", "tone": "muted"},
    "seed": {"label": "待日更", "tone": "muted"},
}


def _now() -> str:
    return datetime.now().replace(microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def _parse_day(raw: Any) -> date | None:
    s = str(raw or "").strip()[:10]
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _snap_sold_diff(curr: dict[str, Any], prev: dict[str, Any]) -> int | None:
    try:
        return int(curr.get("sold_num") or 0) - int(prev.get("sold_num") or 0)
    except (TypeError, ValueError):
        return None


def _normalized_daily_series(snaps_asc: list[dict[str, Any]]) -> tuple[list[int], int]:
    """返回归一化每日速率序列（gap>1 且缺单日 delta 时按天均摊）及末段间隔天数。

    纠偏：上游曾把 delta_1d 写死 0（user-watch worker），此时必须以 sold_num 差为准，
    否则有采集也全显示增量 0 /「走平」。
    """
    deltas: list[int] = []
    last_gap = 1
    prev_day: date | None = None
    for i, row in enumerate(snaps_asc):
        cur_day = _parse_day(row.get("snap_date") or row.get("date"))
        gap = 1
        if prev_day is not None and cur_day is not None:
            gap = max(1, (cur_day - prev_day).days)
        raw_d = row.get("delta_1d")
        sold_diff = _snap_sold_diff(row, snaps_asc[i - 1]) if i > 0 else None
        if raw_d is None and i > 0:
            if sold_diff is None:
                raw_d = 0
            else:
                raw_d = round(sold_diff / gap) if gap > 1 else sold_diff
        elif raw_d is not None and i > 0 and sold_diff is not None:
            try:
                rd = int(raw_d)
            except (TypeError, ValueError):
                rd = 0
            # 写死 0 但销量确有变化 → 用销量差
            if rd == 0 and sold_diff != 0:
                raw_d = round(sold_diff / gap) if gap > 1 else sold_diff
            # 多日总差被塞进 delta_1d → 按天均摊
            elif gap > 1 and sold_diff > 0 and rd == sold_diff:
                raw_d = round(sold_diff / gap)
        try:
            deltas.append(int(raw_d or 0))
        except (TypeError, ValueError):
            deltas.append(0)
        if cur_day is not None:
            prev_day = cur_day
        last_gap = gap
    return deltas, last_gap


def compute_signal_from_snaps(snaps_asc: list[dict[str, Any]]) -> tuple[int, int, float, str]:
    """与本机 watchlist_auto_tracker 同口径：返回 delta_1d, sum_delta_3d, a_3d, signal（跨日快照已按日均归一化）。"""
    if not snaps_asc:
        return 0, 0, 0.0, "seed"
    deltas, _ = _normalized_daily_series(snaps_asc)
    if not deltas:
        return 0, 0, 0.0, "seed"
    delta_1d = int(deltas[-1])
    recent_3 = deltas[-3:] if len(deltas) >= 3 else deltas[-2:] if len(deltas) >= 2 else deltas
    sum_delta_3d = int(sum(max(0, x) for x in recent_3))
    if len(deltas) >= 3:
        a_3d = round((deltas[-1] - deltas[-3]) / 2.0, 2)
    elif len(deltas) >= 2:
        a_3d = round(float(deltas[-1] - deltas[-2]), 2)
    else:
        a_3d = 0.0
    prev_d = deltas[-2] if len(deltas) >= 2 else 0
    prev2_d = deltas[-3] if len(deltas) >= 3 else prev_d
    if len(deltas) >= 3 and deltas[-1] > 0 and deltas[-2] > 0 and sum_delta_3d >= 8 and a_3d >= 0:
        signal = "takeoff"
    elif delta_1d >= 15 and a_3d >= 0:
        signal = "surge"
    elif (
        len(deltas) >= 3
        and max(prev_d, prev2_d) >= 5
        and deltas[-1] < prev_d <= prev2_d
        and a_3d < 0
        and deltas[-1] <= max(1, int(prev2_d * 0.4))
    ):
        signal = "topping"
    elif prev_d >= 10 and delta_1d <= int(prev_d * 0.3) and a_3d <= -5:
        signal = "topping"
    elif delta_1d > 0 or sum_delta_3d > 0:
        signal = "steady"
    else:
        signal = "flat"
    return delta_1d, sum_delta_3d, a_3d, signal


def _sum_delta_window(snaps_asc: list[dict[str, Any]], days: int) -> int:
    """按真实自然日历窗口 [latest_day - (days-1), latest_day] 精确累加正增量（跨日区间按重叠天数比例分配）。"""
    if not snaps_asc or days <= 0:
        return 0
    latest_day = None
    for row in reversed(snaps_asc):
        latest_day = _parse_day(row.get("snap_date") or row.get("date"))
        if latest_day is not None:
            break
    if latest_day is None:
        return 0
    win_start = latest_day - timedelta(days=int(days) - 1)
    total = 0.0
    prev_day: date | None = None
    for i, row in enumerate(snaps_asc):
        cur_day = _parse_day(row.get("snap_date") or row.get("date"))
        raw = row.get("delta_1d")
        sold_diff = _snap_sold_diff(row, snaps_asc[i - 1]) if i > 0 else None
        if raw is None and i > 0:
            raw = 0 if sold_diff is None else sold_diff
        elif raw is not None and i > 0 and sold_diff is not None:
            try:
                rd = int(raw)
            except (TypeError, ValueError):
                rd = 0
            # 写死 0 但销量变了 → 用销量差（含隔日与同窗）
            if rd == 0 and sold_diff != 0:
                raw = sold_diff
        try:
            pos_d = max(0, int(raw or 0))
        except (TypeError, ValueError):
            pos_d = 0
        if pos_d > 0 and cur_day is not None:
            if prev_day is not None and cur_day > prev_day:
                gap = (cur_day - prev_day).days
                seg_start = prev_day + timedelta(days=1)
                ov_start = max(seg_start, win_start)
                ov_end = min(cur_day, latest_day)
                if ov_end >= ov_start:
                    ov_days = (ov_end - ov_start).days + 1
                    total += pos_d * (ov_days / float(gap))
            elif cur_day >= win_start:
                total += pos_d
        if cur_day is not None:
            prev_day = cur_day
    return int(round(total))


def _classify_watch_tier(
    *,
    hist_len: int,
    sig: str,
    streak_up: int,
    streak_flat: int,
    sum7: int,
    a3: float,
    recent_deltas: list[int],
    days_since_added: int | None,
) -> tuple[str, str]:
    """3 档分层盯盘：daily(每日必盯) / every_3d(3天巡检) / sleep(自动休眠)。"""
    if days_since_added is not None and days_since_added < 5:
        return "daily", "校准期·每日盯"
    if streak_flat >= 7:
        return "sleep", "已休眠·连续无增"
    if sig == "topping" and len(recent_deltas) >= 3 and max(recent_deltas[-3:]) <= 1:
        return "sleep", "已休眠·衰退见顶"
    if hist_len >= 14 and sig in ("steady", "flat") and 0 < sum7 <= 20 and abs(a3) < 2.0:
        return "every_3d", "低频巡检(3天)"
    return "daily", "高优·每日盯"


def metrics_from_snaps(
    hist: list[dict[str, Any]],
    *,
    created_at: Any = None,
) -> dict[str, Any]:
    days_since_added: int | None = None
    if created_at is not None:
        cday = _parse_day(created_at)
        if cday is not None:
            days_since_added = max(0, (datetime.now().date() - cday).days)
    if not hist:
        return {
            "sold_num": 0,
            "sold_before": None,
            "sold_after": 0,
            "delta": None,
            "track_delta_1d": None,
            "sum_delta_3d": 0,
            "sum_delta_7d": 0,
            "sum_delta_15d": 0,
            "sum_delta_30d": 0,
            "actual_gr": None,
            "actual_vsr": None,
            "a_3d": None,
            "track_a_3d": None,
            "track_mini_series": [],
            "track_snap_days": 0,
            "track_signal": "seed",
            "track_signal_label": "待日更",
            "streak_up": 0,
            "streak_flat": 0,
            "last_gap_days": 0,
            "watch_tier": "daily",
            "watch_tier_label": "校准期·每日盯",
            "metrics_at": _now(),
        }
    deltas, last_gap = _normalized_daily_series(hist)
    # 信号/加速度仍可用均摊序列；展示用「增量」必须=末两次采集销量原差（禁跨日均摊冒充）
    _d1_avg, s3, a3, sig = compute_signal_from_snaps(hist)
    smeta = SIGNAL_META.get(sig, SIGNAL_META["seed"])
    latest = hist[-1]
    sold_now = int(latest.get("sold_num") or 0)
    sold_before: int | None = None
    if len(hist) >= 2:
        try:
            sold_before = int(hist[-2].get("sold_num") or 0)
        except (TypeError, ValueError):
            sold_before = None
    # 监控表「增量」= 末次销量 − 上次采集销量（与「销量变化」同口径）
    if sold_before is not None:
        d1 = int(sold_now) - int(sold_before)
    elif len(deltas) >= 1:
        d1 = int(deltas[-1])
    else:
        d1 = 0
    sum3 = _sum_delta_window(hist, 3) or s3
    sum7 = _sum_delta_window(hist, 7) or sum3
    sum15 = _sum_delta_window(hist, 15)
    sum30 = _sum_delta_window(hist, 30)
    actual_gr = None
    actual_vsr = None
    if sold_now > 0 and d1 is not None:
        base = int(sold_before) if sold_before is not None else (sold_now - int(d1))
        if base > 0:
            actual_gr = round((float(d1) / float(base)) * 100.0, 2)
        actual_vsr = round((float(d1) / float(sold_now)) * 100.0, 2)
    streak_up = 0
    streak_flat = 0
    for dx in reversed(deltas):
        if dx > 0:
            if streak_flat == 0:
                streak_up += 1
            else:
                break
        elif dx == 0:
            if streak_up == 0:
                streak_flat += 1
            else:
                break
        else:
            break
    price_val = 0.0
    try:
        price_val = float(latest.get("price") or 0)
    except (TypeError, ValueError):
        price_val = 0.0
    est_amt_1d = round(float(d1) * price_val, 2) if (d1 is not None and d1 > 0 and price_val > 0) else None
    tier, tier_label = _classify_watch_tier(
        hist_len=len(hist),
        sig=sig,
        streak_up=streak_up,
        streak_flat=streak_flat,
        sum7=sum7,
        a3=float(a3 or 0),
        recent_deltas=deltas,
        days_since_added=days_since_added,
    )
    # 迷你/曲线序列：最近 30 个采集点；delta=相邻销量原差（与表「增量」同口径）
    mini = []
    hist_tail = list(enumerate(hist))[-30:]
    for idx, x in hist_tail:
        sold_i = int(x.get("sold_num") or 0)
        if idx > 0:
            try:
                raw_delta = sold_i - int(hist[idx - 1].get("sold_num") or 0)
            except (TypeError, ValueError):
                raw_delta = int(deltas[idx]) if idx < len(deltas) else int(x.get("delta_1d") or 0)
        else:
            raw_delta = 0
        mini.append(
            {
                "date": str(x.get("snap_date") or "")[:10],
                "sold": sold_i,
                "delta": int(raw_delta),
            }
        )
    out = {
        "sold_num": sold_now,
        "sold": sold_now,
        # 今日销量 = 最近一次采到的累计销量；销量变化 = 变化前→今日
        "sold_after": sold_now,
        "sold_before": sold_before,
        "delta": int(d1),
        "track_delta_1d": int(d1),
        "sum_delta_3d": sum3,
        "sum_delta_7d": sum7,
        "sum_delta_15d": sum15,
        "sum_delta_30d": sum30,
        "actual_gr": actual_gr,
        "actual_vsr": actual_vsr,
        "a_3d": a3 if len(hist) >= 2 else None,
        "track_a_3d": a3 if len(hist) >= 2 else None,
        "track_mini_series": mini,
        "track_snap_days": len(hist),
        "track_last_date": str(latest.get("snap_date") or "")[:10],
        "track_signal": sig,
        "track_signal_label": smeta["label"],
        "track_signal_tone": smeta["tone"],
        "streak_up": streak_up,
        "streak_flat": streak_flat,
        "last_gap_days": last_gap,
        "watch_tier": tier,
        "watch_tier_label": tier_label,
        "metrics_at": _now(),
    }
    if price_val > 0:
        out["price"] = round(price_val, 2)
    if est_amt_1d is not None:
        out["est_amount_1d"] = est_amt_1d
    return out


def ensure_watch_snaps_schema_sqlite(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS watch_goods_snaps (
            goods_id TEXT NOT NULL,
            snap_date TEXT NOT NULL,
            sold_num INTEGER DEFAULT 0,
            delta_1d INTEGER DEFAULT 0,
            price REAL DEFAULT 0,
            fetch_status TEXT DEFAULT 'ok',
            fetched_at TEXT,
            PRIMARY KEY (goods_id, snap_date)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_watch_snaps_gid_date ON watch_goods_snaps(goods_id, snap_date)"
    )


def flatten_watch_row(row: Any) -> dict[str, Any]:
    """把 DB row（含 meta_json）展平成监控表字段。"""
    def _get(key: str, default: Any = None) -> Any:
        if isinstance(row, dict):
            return row.get(key, default)
        try:
            return row[key]
        except Exception:
            return default

    item = {
        "goods_id": _get("goods_id"),
        "title": _get("title") or "",
        "store_name": _get("store_name") or "",
        "source": _get("source") or "",
        "created_at": str(_get("created_at") or ""),
        "updated_at": str(_get("updated_at") or ""),
        "auto_track": True,
    }
    raw_meta = _get("meta_json")
    meta: dict[str, Any] = {}
    if isinstance(raw_meta, dict):
        meta = dict(raw_meta)
    elif isinstance(raw_meta, str) and raw_meta.strip():
        try:
            meta = json.loads(raw_meta)
        except Exception:
            meta = {}
    if meta:
        item["meta"] = meta
        for k in (
            "sold_num", "sold", "sold_before", "sold_after", "delta", "track_delta_1d",
            "sum_delta_3d", "sum_delta_7d", "sum_delta_15d", "sum_delta_30d",
            "actual_gr", "actual_vsr", "a_3d", "track_a_3d", "track_mini_series",
            "track_snap_days", "track_last_date", "track_signal", "track_signal_label", "track_signal_tone",
            "price", "est_amount_1d", "streak_up", "streak_flat", "last_gap_days",
            "watch_tier", "watch_tier_label",
            "metrics_at", "image_url", "cover", "scene_l2", "scene_l3", "auto_track",
        ):
            if k in meta and meta[k] is not None:
                item[k] = meta[k]
    if item.get("sold_num") is None and item.get("sold") is not None:
        item["sold_num"] = item["sold"]
    item["_max_items"] = MAX_MEMBER_WATCHLIST
    return item


def merge_watch_points_into_spark(
    board_spark: dict[str, Any] | None,
    watch_points: list[dict[str, Any]],
) -> dict[str, Any]:
    """把 watch_goods_snaps 盖到比货 spark 轴上（全员共用；防底账末采落后盖掉监控日更）。"""
    base = dict(board_spark or {}) if isinstance(board_spark, dict) else {}
    by_day: dict[str, int] = {}
    for p in base.get("axis_30d") or []:
        if not isinstance(p, dict):
            continue
        d = str(p.get("d") or p.get("date") or "")[:10]
        if len(d) < 10 or p.get("sold") is None:
            continue
        try:
            by_day[d] = int(p.get("sold") or 0)
        except (TypeError, ValueError):
            continue
    for p in watch_points or []:
        if not isinstance(p, dict):
            continue
        d = str(p.get("snap_date") or p.get("date") or p.get("d") or "")[:10]
        if len(d) < 10:
            continue
        raw = p.get("sold_num")
        if raw is None:
            raw = p.get("sold")
        if raw is None:
            continue
        try:
            by_day[d] = int(raw or 0)
        except (TypeError, ValueError):
            continue
    days = sorted(by_day.keys())
    if not days:
        return base
    axis: list[dict[str, Any]] = []
    prev: int | None = None
    for d in days:
        sold = int(by_day[d])
        delta = 0 if prev is None else (sold - prev)
        axis.append({"d": d, "sold": sold, "delta": delta})
        prev = sold
    last30 = axis[-30:]
    last14 = axis[-14:]
    out = dict(base)
    out["axis_30d"] = last30
    out["first_snap"] = axis[0]["d"]
    out["last_snap"] = axis[-1]["d"]
    out["days_tracked"] = len(axis)
    out["spark_labels"] = [x["d"] for x in last14]
    out["spark_sold_14d"] = [x["sold"] for x in last14]
    out["spark_hit_14d"] = [1 for _ in last14]
    out["spark_14d"] = [max(0, int(x["delta"])) for x in last14]
    out["watch_overlay"] = True
    return out


def load_watch_snap_points_by_goods(goods_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """批量读 watch_goods_snaps（全库去重，不按 user 过滤）。"""
    clean = [str(g).strip() for g in (goods_ids or []) if len(str(g).strip()) == 24]
    if not clean:
        return {}
    try:
        from cloud_deploy.cloud_api.database_pg import _conn
        import psycopg2.extras
    except Exception:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute(
                """
                SELECT goods_id, snap_date::text AS snap_date, sold_num
                  FROM watch_goods_snaps
                 WHERE goods_id = ANY(%s)
                   AND COALESCE(fetch_status, 'ok') IN ('ok', 'board_seed')
                 ORDER BY goods_id, snap_date ASC
                """,
                (clean,),
            )
            for r in c.fetchall() or []:
                gid = str(r.get("goods_id") or "").strip()
                if not gid:
                    continue
                out.setdefault(gid, []).append(
                    {
                        "snap_date": str(r.get("snap_date") or "")[:10],
                        "sold_num": int(r.get("sold_num") or 0),
                    }
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return out


def overlay_watch_on_spark_series(series: dict[str, Any]) -> dict[str, Any]:
    """对 goods-spark 返回的 series 逐货叠监控快照（管理员/会员同一份）。"""
    if not isinstance(series, dict) or not series:
        return series or {}
    watch_by = load_watch_snap_points_by_goods(list(series.keys()))
    if not watch_by:
        return series
    merged: dict[str, Any] = {}
    for gid, sp in series.items():
        pts = watch_by.get(str(gid)) or []
        if not pts:
            merged[gid] = sp
            continue
        merged[gid] = merge_watch_points_into_spark(sp if isinstance(sp, dict) else {}, pts)
    # 底账无 spark 但有监控快照的货也补一条轴
    for gid, pts in watch_by.items():
        if gid in merged or not pts:
            continue
        merged[gid] = merge_watch_points_into_spark({}, pts)
    return merged


def merge_meta(old: Any, metrics: dict[str, Any]) -> str:
    base: dict[str, Any] = {}
    if isinstance(old, dict):
        base = dict(old)
    elif isinstance(old, str) and old.strip():
        try:
            base = json.loads(old)
        except Exception:
            base = {}
    base.update({k: v for k, v in metrics.items() if v is not None})
    return json.dumps(base, ensure_ascii=False)
