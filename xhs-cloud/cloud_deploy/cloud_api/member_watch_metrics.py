# -*- coding: utf-8 -*-
"""会员监控商品 · 云端快照与指标重算（按 user 隔离展示 · 全局 snaps 去重）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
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


def compute_signal_from_snaps(snaps_asc: list[dict[str, Any]]) -> tuple[int, int, float, str]:
    """与本机 watchlist_auto_tracker 同口径：返回 delta_1d, sum_delta_3d, a_3d, signal。"""
    if not snaps_asc:
        return 0, 0, 0.0, "seed"
    deltas: list[int] = []
    for i, row in enumerate(snaps_asc):
        raw_d = row.get("delta_1d")
        if raw_d is None and i > 0:
            try:
                raw_d = int(row.get("sold_num") or 0) - int(snaps_asc[i - 1].get("sold_num") or 0)
            except (TypeError, ValueError):
                raw_d = 0
        try:
            deltas.append(int(raw_d or 0))
        except (TypeError, ValueError):
            deltas.append(0)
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
    if not snaps_asc or days <= 0:
        return 0
    chunk = snaps_asc[-int(days) :]
    total = 0
    for i, row in enumerate(chunk):
        raw = row.get("delta_1d")
        if raw is None:
            try:
                sold = int(row.get("sold_num") or 0)
                abs_i = len(snaps_asc) - len(chunk) + i
                if abs_i > 0:
                    prev = int(snaps_asc[abs_i - 1].get("sold_num") or 0)
                    raw = sold - prev
                else:
                    raw = 0
            except (TypeError, ValueError):
                raw = 0
        try:
            total += max(0, int(raw or 0))
        except (TypeError, ValueError):
            pass
    return int(total)


def metrics_from_snaps(hist: list[dict[str, Any]]) -> dict[str, Any]:
    if not hist:
        return {
            "sold_num": 0,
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
            "metrics_at": _now(),
        }
    d1, s3, a3, sig = compute_signal_from_snaps(hist)
    smeta = SIGNAL_META.get(sig, SIGNAL_META["seed"])
    latest = hist[-1]
    sold_now = int(latest.get("sold_num") or 0)
    sum3 = _sum_delta_window(hist, 3) or s3
    sum7 = _sum_delta_window(hist, 7) or sum3
    sum15 = _sum_delta_window(hist, 15)
    sum30 = _sum_delta_window(hist, 30)
    actual_gr = None
    actual_vsr = None
    if sold_now > 0 and d1 is not None:
        base = sold_now - int(d1)
        if base > 0:
            actual_gr = round((float(d1) / float(base)) * 100.0, 2)
        actual_vsr = round((float(d1) / float(sold_now)) * 100.0, 2)
    mini = [
        {
            "date": str(x.get("snap_date") or "")[:10],
            "sold": int(x.get("sold_num") or 0),
            "delta": int(x.get("delta_1d") or 0),
        }
        for x in hist[-7:]
    ]
    return {
        "sold_num": sold_now,
        "sold": sold_now,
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
        "track_signal": sig,
        "track_signal_label": smeta["label"],
        "track_signal_tone": smeta["tone"],
        "metrics_at": _now(),
    }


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
            "sold_num", "sold", "delta", "track_delta_1d",
            "sum_delta_3d", "sum_delta_7d", "sum_delta_15d", "sum_delta_30d",
            "actual_gr", "actual_vsr", "a_3d", "track_a_3d", "track_mini_series",
            "track_snap_days", "track_signal", "track_signal_label", "track_signal_tone",
            "metrics_at", "image_url", "cover", "scene_l2", "scene_l3", "auto_track",
        ):
            if k in meta and meta[k] is not None:
                item[k] = meta[k]
    if item.get("sold_num") is None and item.get("sold") is not None:
        item["sold_num"] = item["sold"]
    item["_max_items"] = MAX_MEMBER_WATCHLIST
    return item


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
