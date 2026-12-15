# -*- coding: utf-8 -*-
"""云端监控采集诊断（必须 bootstrap .env，否则会误连空 SQLite）。

用法（云机 · 必须用 venv，系统 python3 无 psycopg2）:
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/diag_user_watch.py
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/diag_user_watch.py --recompute
"""
from __future__ import annotations

import argparse
import json
import os
import sys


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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--recompute", action="store_true")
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

    # 直接查 snaps / watchlist 规模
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
                   FROM member_watchlist GROUP BY 1 ORDER BY n DESC LIMIT 10"""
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
        out = db.recompute_member_watch_metrics()
        print("[diag] recompute", json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
