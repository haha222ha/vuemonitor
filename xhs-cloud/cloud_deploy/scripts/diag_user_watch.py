# -*- coding: utf-8 -*-
"""云端监控采集诊断（必须 bootstrap .env，否则会误连空 SQLite）。

用法（云机 · 必须用 venv，系统 python3 无 psycopg2）:
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/diag_user_watch.py
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/diag_user_watch.py --recompute
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/diag_user_watch.py --audit-all --recompute
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date


def _reexec_venv_if_needed() -> None:
    """系统 python3 常无 psycopg2；与 xhs-cloud-api / xhs-user-watch 同款 venv 再跑。"""
    try:
        import psycopg2  # noqa: F401

        return
    except ImportError:
        pass
    script = os.path.abspath(__file__)
    here = os.path.dirname(script)
    cloud_root = os.path.dirname(os.path.dirname(here))
    vpy = os.path.join(cloud_root, "venv", "bin", "python")
    if not os.path.isfile(vpy):
        print(
            "[diag] ERROR: 当前解释器无 psycopg2，且找不到 "
            f"{vpy}。请改用: sudo /opt/xhs-cloud/venv/bin/python {script} --recompute",
            flush=True,
        )
        raise SystemExit(3)
    if os.path.samefile(sys.executable, vpy):
        print("[diag] ERROR: venv python 仍无 psycopg2，请先 host-update 装依赖", flush=True)
        raise SystemExit(3)
    print(f"[diag] re-exec venv: {vpy}", flush=True)
    os.execv(vpy, [vpy, script, *sys.argv[1:]])


_reexec_venv_if_needed()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CLOUD_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
if CLOUD_ROOT not in sys.path:
    sys.path.insert(0, CLOUD_ROOT)

from cloud_deploy.scripts.bootstrap_env import bootstrap  # noqa: E402


def _audit_all_users() -> dict:
    """逐用户、逐监控货筛查：增量口径、末采日、今日是否有快照。全员共用同一套逻辑。"""
    import psycopg2.extras
    from cloud_deploy.cloud_api.database_pg import _conn
    from cloud_deploy.cloud_api.member_watch_metrics import flatten_watch_row, metrics_from_snaps

    today = date.today().isoformat()
    conn = _conn()
    issues: list[dict] = []
    rows_out: list[dict] = []
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute(
                """
                SELECT user_id, goods_id, title, meta_json, created_at, updated_at
                  FROM member_watchlist
                 ORDER BY user_id, updated_at DESC
                """
            )
            watch_rows = list(c.fetchall() or [])
            gids = sorted({str(r["goods_id"]) for r in watch_rows})
            snaps_by: dict[str, list] = {}
            last_snap_by: dict[str, str] = {}
            if gids:
                c.execute(
                    """
                    SELECT goods_id, snap_date::text AS snap_date, sold_num, delta_1d,
                           COALESCE(price, 0) AS price
                      FROM watch_goods_snaps
                     WHERE goods_id = ANY(%s)
                     ORDER BY goods_id, snap_date ASC
                    """,
                    (gids,),
                )
                for sr in c.fetchall() or []:
                    gid = str(sr["goods_id"])
                    day = str(sr["snap_date"])[:10]
                    snaps_by.setdefault(gid, []).append(
                        {
                            "snap_date": day,
                            "sold_num": int(sr["sold_num"] or 0),
                            "delta_1d": int(sr["delta_1d"] or 0),
                            "price": float(sr["price"] or 0),
                        }
                    )
                    last_snap_by[gid] = day
            c.execute(
                """
                SELECT u.id AS user_id, u.username, COUNT(w.goods_id) AS n
                  FROM users u
                  LEFT JOIN member_watchlist w ON w.user_id = u.id
                 GROUP BY u.id, u.username
                 HAVING COUNT(w.goods_id) > 0
                 ORDER BY n DESC, u.id
                """
            )
            users = [dict(r) for r in (c.fetchall() or [])]
    finally:
        conn.close()

    for wr in watch_rows:
        uid = int(wr["user_id"])
        gid = str(wr["goods_id"])
        hist = snaps_by.get(gid) or []
        live = metrics_from_snaps(hist, created_at=wr.get("created_at"))
        flat = flatten_watch_row(wr)
        sold_after = live.get("sold_after")
        sold_before = live.get("sold_before")
        d1 = live.get("track_delta_1d")
        raw_ok = True
        if sold_before is not None and sold_after is not None and d1 is not None:
            raw_ok = int(d1) == int(sold_after) - int(sold_before)
        last_d = str(live.get("track_last_date") or last_snap_by.get(gid) or "")[:10]
        stale_today = bool(last_d and last_d < today)
        meta_delta = flat.get("track_delta_1d")
        meta_drift = meta_delta is not None and d1 is not None and int(meta_delta) != int(d1)
        row = {
            "user_id": uid,
            "goods_id": gid,
            "title": str(wr.get("title") or flat.get("title") or "")[:40],
            "snap_n": len(hist),
            "track_last_date": last_d,
            "sold_before": sold_before,
            "sold_after": sold_after,
            "track_delta_1d": d1,
            "delta_matches_pair": raw_ok,
            "stale_vs_today": stale_today,
            "meta_delta_drift": meta_drift,
            "auto_track": flat.get("auto_track", True) is not False,
        }
        rows_out.append(row)
        if (not raw_ok) or meta_drift:
            issues.append({**row, "issue": "delta_mismatch"})
        if stale_today and flat.get("auto_track", True) is not False:
            issues.append({**row, "issue": "missing_today_snap"})

    return {
        "ok": True,
        "today": today,
        "users_with_watch": users,
        "watchlist_rows": len(watch_rows),
        "unique_goods": len(gids),
        "issues_n": len(issues),
        "issues": issues[:50],
        "sample_rows": rows_out[:30],
        "note": "delta 必须= sold_after-sold_before；stale_vs_today 表示监控日更尚未采到今日（与比货底账末采无关）",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recompute", action="store_true")
    ap.add_argument("--audit-all", action="store_true", help="逐用户逐货筛查增量口径与今日快照")
    args = ap.parse_args()
    bootstrap()

    url = (os.environ.get("XHS_DATABASE_URL") or "").strip()
    backend = "postgres" if url.startswith("postgres") else "sqlite"
    print(f"[diag] backend={backend} url_set={bool(url)}", flush=True)
    if backend != "postgres":
        print(
            "[diag] ERROR: 未加载到 XHS_DATABASE_URL，会连空 SQLite。"
            "请用 systemd 同款 EnvironmentFile，或本脚本（已 bootstrap）。",
            flush=True,
        )
        return 2

    from cloud_deploy.cloud_api import database as db

    gids = []
    if hasattr(db, "list_all_auto_track_watchlist_goods_ids"):
        gids = db.list_all_auto_track_watchlist_goods_ids() or []
    print(f"[diag] auto_track_goods={len(gids)} sample={gids[:5]}", flush=True)

    try:
        from cloud_deploy.cloud_api.database_pg import _conn
        import psycopg2.extras

        conn = _conn()
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute("SELECT COUNT(*) AS n FROM member_watchlist")
            wl = int(c.fetchone()["n"])
            c.execute("SELECT COUNT(*) AS n FROM watch_goods_snaps")
            sn = int(c.fetchone()["n"])
            c.execute(
                """SELECT snap_date::text AS d, COUNT(*) AS n
                   FROM watch_goods_snaps
                   GROUP BY 1 ORDER BY 1 DESC LIMIT 7"""
            )
            by_day = [dict(r) for r in c.fetchall()]
            c.execute(
                """SELECT user_id, COUNT(*) AS n
                   FROM member_watchlist GROUP BY 1 ORDER BY n DESC LIMIT 20"""
            )
            by_user = [dict(r) for r in c.fetchall()]
        conn.close()
        print(
            json.dumps(
                {
                    "member_watchlist_rows": wl,
                    "watch_goods_snaps_rows": sn,
                    "snaps_by_day": by_day,
                    "watchlist_by_user": by_user,
                    "scope": "all_members_share_same_watch_snaps_and_ui",
                },
                ensure_ascii=False,
                indent=2,
            ),
            flush=True,
        )
    except Exception as e:
        print(f"[diag] query fail: {e}", flush=True)
        return 1

    if args.recompute and hasattr(db, "recompute_member_watch_metrics"):
        # 无 user_id → 全员 member_watchlist 重算（管理员/普通会员同一路径）
        out = db.recompute_member_watch_metrics()
        print("[diag] recompute", json.dumps(out, ensure_ascii=False), flush=True)

    if args.audit_all:
        audit = _audit_all_users()
        print("[diag] audit-all", json.dumps(audit, ensure_ascii=False, indent=2), flush=True)
        if audit.get("issues_n"):
            return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
