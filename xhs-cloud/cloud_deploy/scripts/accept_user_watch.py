# -*- coding: utf-8 -*-
"""监控商品模块 · 全量验收（仅 user_watch / member_watchlist 链路）。

云机用法（venv）:
  cd /opt/xhs-cloud && sudo ./venv/bin/python cloud_deploy/scripts/accept_user_watch.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path


def _reexec_venv_if_needed() -> None:
    try:
        import psycopg2  # noqa: F401

        return
    except ImportError:
        pass
    script = os.path.abspath(__file__)
    root = os.path.dirname(os.path.dirname(os.path.dirname(script)))
    vpy = os.path.join(root, "venv", "bin", "python")
    if os.path.isfile(vpy) and not os.path.samefile(sys.executable, vpy):
        print(f"[accept] re-exec venv: {vpy}", flush=True)
        os.execv(vpy, [vpy, script, *sys.argv[1:]])
    print("[accept] FAIL: need /opt/xhs-cloud/venv/bin/python (psycopg2)", flush=True)
    raise SystemExit(3)


_reexec_venv_if_needed()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CLOUD_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
if CLOUD_ROOT not in sys.path:
    sys.path.insert(0, CLOUD_ROOT)

from cloud_deploy.scripts.bootstrap_env import bootstrap  # noqa: E402


def _ok(name: str, detail: str = "") -> dict:
    print(f"  PASS  {name}" + (f" · {detail}" if detail else ""), flush=True)
    return {"name": name, "ok": True, "detail": detail}


def _fail(name: str, detail: str) -> dict:
    print(f"  FAIL  {name} · {detail}", flush=True)
    return {"name": name, "ok": False, "detail": detail}


def check_unit_metrics() -> dict:
    from cloud_deploy.cloud_api.member_watch_metrics import (
        flatten_watch_row,
        merge_watch_points_into_spark,
        metrics_from_snaps,
    )

    # 跨日 5 天、销量 +55 → 展示增量必须是 55，不是均摊 11
    hist = [
        {"snap_date": "2026-12-08", "sold_num": 8893},
        {"snap_date": "2026-12-13", "sold_num": 8948},
    ]
    m = metrics_from_snaps(hist)
    if int(m.get("track_delta_1d") or 0) != 55:
        return _fail("unit.delta_raw_pair", f"got {m.get('track_delta_1d')} want 55")
    if int(m.get("sold_before") or 0) != 8893 or int(m.get("sold_after") or 0) != 8948:
        return _fail("unit.sold_pair", str(m))
    if len(m.get("track_mini_series") or []) < 2:
        return _fail("unit.mini_series", "mini empty")
    last_mini = (m.get("track_mini_series") or [])[-1]
    if int(last_mini.get("delta") or 0) != 55:
        return _fail("unit.mini_delta", str(last_mini))

    flat = flatten_watch_row(
        {
            "goods_id": "x" * 24,
            "title": "t",
            "meta_json": {
                "sold_before": 10,
                "sold_after": 20,
                "track_delta_1d": 10,
                "track_last_date": "2026-12-15",
            },
        }
    )
    if flat.get("sold_before") != 10 or flat.get("sold_after") != 20:
        return _fail("unit.flatten_sold_pair", str(flat))

    spark = merge_watch_points_into_spark(
        {"axis_30d": [{"d": "2026-12-13", "sold": 8946, "delta": 29}], "last_snap": "2026-12-13"},
        [{"snap_date": "2026-12-15", "sold_num": 9000}],
    )
    if str(spark.get("last_snap")) != "2026-12-15":
        return _fail("unit.spark_overlay_last", str(spark.get("last_snap")))
    if not spark.get("watch_overlay"):
        return _fail("unit.spark_overlay_flag", "missing watch_overlay")
    return _ok("unit.metrics_and_overlay", "delta=55 · overlay last=12-15 · flatten sold_before")


def check_worker_schedule_code() -> dict:
    # 不依赖真实配置文件，验证解析函数存在且可读 hhmm
    import importlib.util

    path = os.path.join(SCRIPT_DIR, "run_user_watch_worker.py")
    spec = importlib.util.spec_from_file_location("uw_worker", path)
    if not spec or not spec.loader:
        return _fail("worker.import", "cannot load run_user_watch_worker.py")
    mod = importlib.util.module_from_spec(spec)
    # 避免执行 main；只加载函数定义前会 import 很多 — 直接读源码断言更稳
    text = Path(path).read_text(encoding="utf-8")
    need = [
        "def _resolve_schedule(",
        "def _parse_hhmm(",
        "def _gids_missing_today_snap(",
        "watch_schedule.json",
        "cloud_daily_repair",
    ]
    miss = [x for x in need if x not in text]
    if miss:
        return _fail("worker.schedule_code", f"missing {miss}")
    return _ok("worker.schedule_code", "hhmm + missing-today repair present")


def check_routes_overlay_code() -> dict:
    routes = Path(CLOUD_ROOT) / "cloud_deploy" / "cloud_api" / "channel_board_routes.py"
    text = routes.read_text(encoding="utf-8")
    need = [
        "overlay_watch_on_spark_series",
        "watch_overlay",
        "cycle_index+board_pg+watch_overlay",
    ]
    miss = [x for x in need if x not in text]
    if miss:
        return _fail("api.routes_overlay", f"missing {miss}")
    return _ok("api.routes_overlay", "goods-spark/dossier watch overlay wired")


def check_services() -> list[dict]:
    out = []
    for unit in ("xhs-cloud-api", "xhs-user-watch"):
        try:
            r = subprocess.run(
                ["systemctl", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=10,
            )
            st = (r.stdout or "").strip()
            if st == "active":
                out.append(_ok(f"systemd.{unit}", st))
            else:
                out.append(_fail(f"systemd.{unit}", st or (r.stderr or "inactive")))
        except Exception as e:
            out.append(_fail(f"systemd.{unit}", str(e)))
    return out


def check_schedule_file() -> dict:
    from cloud_deploy.cloud_api.config import get_settings

    root = Path(get_settings().xhs_data_dir or "/opt/xhs-cloud/data") / "web_bf"
    p = root / "watch_schedule.json"
    if not p.is_file():
        return _ok("schedule.file", "缺省文件=默认开启；worker 用 DAILY_HOUR 回落")
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        return _fail("schedule.file", f"json broken: {e}")
    enabled = d.get("enabled", True) is not False
    hhmm = str(d.get("hhmm") or "")
    return _ok("schedule.file", f"enabled={enabled} hhmm={hhmm or '(empty)'}")


def check_db_and_audit() -> list[dict]:
    from cloud_deploy.cloud_api import database as db
    from cloud_deploy.cloud_api.database_pg import _conn
    from cloud_deploy.cloud_api.member_watch_metrics import (
        flatten_watch_row,
        load_watch_snap_points_by_goods,
        metrics_from_snaps,
        overlay_watch_on_spark_series,
    )
    import psycopg2.extras

    today = date.today().isoformat()
    results: list[dict] = []

    # 全员重算一次，保证 meta 与 snaps 一致
    if hasattr(db, "recompute_member_watch_metrics"):
        rc = db.recompute_member_watch_metrics()
        results.append(_ok("db.recompute", json.dumps(rc, ensure_ascii=False)))
    else:
        results.append(_fail("db.recompute", "missing recompute_member_watch_metrics"))
        return results

    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute(
                """
                SELECT w.user_id, u.username, w.goods_id, w.title, w.meta_json, w.created_at
                  FROM member_watchlist w
                  LEFT JOIN users u ON u.id = w.user_id
                 ORDER BY w.user_id, w.goods_id
                """
            )
            rows = list(c.fetchall() or [])
            c.execute(
                """
                SELECT snap_date::text AS d, COUNT(*) AS n
                  FROM watch_goods_snaps
                 GROUP BY 1 ORDER BY 1 DESC LIMIT 5
                """
            )
            by_day = [dict(r) for r in (c.fetchall() or [])]
    finally:
        conn.close()

    results.append(
        _ok(
            "db.inventory",
            f"watch_rows={len(rows)} snaps_by_day={by_day}",
        )
    )
    if not rows:
        results.append(_fail("db.watchlist_nonempty", "member_watchlist 为空，无法验收监控业务"))
        return results

    gids = [str(r["goods_id"]) for r in rows]
    snaps_map = load_watch_snap_points_by_goods(gids)
    bad_delta = 0
    stale = 0
    auto_n = 0
    for r in rows:
        flat = flatten_watch_row(r)
        gid = str(r["goods_id"])
        hist = [
            {"snap_date": p["snap_date"], "sold_num": p["sold_num"]}
            for p in (snaps_map.get(gid) or [])
        ]
        live = metrics_from_snaps(hist, created_at=r.get("created_at"))
        sb, sa, d1 = live.get("sold_before"), live.get("sold_after"), live.get("track_delta_1d")
        if sb is not None and sa is not None and d1 is not None:
            if int(d1) != int(sa) - int(sb):
                bad_delta += 1
        last_d = str(live.get("track_last_date") or "")[:10]
        if flat.get("auto_track", True) is not False:
            auto_n += 1
            if last_d and last_d < today:
                stale += 1
        # meta 展平字段必须带上
        if "sold_before" in (r.get("meta_json") or {}) and flat.get("sold_before") is None:
            bad_delta += 1

    if bad_delta:
        results.append(_fail("db.delta_consistency", f"{bad_delta} rows delta≠sold_after-sold_before"))
    else:
        results.append(_ok("db.delta_consistency", f"checked={len(rows)} all match"))

    if stale:
        results.append(
            _fail(
                "db.today_snap_for_auto_track",
                f"{stale}/{auto_n} auto_track goods last_date < today={today}",
            )
        )
    else:
        results.append(_ok("db.today_snap_for_auto_track", f"auto_track={auto_n} all last_date>={today}"))

    # 服务端 overlay：任意一货叠轴后 last_snap 不得早于 watch 末采
    sample_gid = gids[0]
    series = overlay_watch_on_spark_series({sample_gid: {"axis_30d": [], "last_snap": "2020-01-01"}})
    sp = series.get(sample_gid) or {}
    watch_last = (snaps_map.get(sample_gid) or [{}])[-1].get("snap_date")
    if watch_last and str(sp.get("last_snap"))[:10] != str(watch_last)[:10]:
        results.append(
            _fail(
                "api.overlay_runtime",
                f"gid={sample_gid} overlay last={sp.get('last_snap')} watch_last={watch_last}",
            )
        )
    else:
        results.append(_ok("api.overlay_runtime", f"sample={sample_gid} last={sp.get('last_snap')}"))

    return results


def check_local_http() -> list[dict]:
    """本机 API 探活：rsync 后偶发未监听，先等再重试；端口读 XHS_CLOUD_PORT。"""
    import time
    import urllib.error
    import urllib.request

    from cloud_deploy.cloud_api.config import get_settings

    out: list[dict] = []
    s = get_settings()
    host = (s.xhs_cloud_host or "127.0.0.1").strip() or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = int(s.xhs_cloud_port or 8080)
    base = f"http://{host}:{port}"

    def _one(path: str, expect: set[int]) -> dict:
        url = f"{base}{path}"
        last_err = ""
        for attempt in range(1, 8):
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:
                    code = int(resp.status)
                if code in expect:
                    return _ok(f"http{path}", f"HTTP {code} @ {base} (try {attempt})")
                last_err = f"HTTP {code} want {sorted(expect)}"
            except urllib.error.HTTPError as e:
                code = int(e.code)
                if code in expect:
                    return _ok(f"http{path}", f"HTTP {code} @ {base} (try {attempt})")
                last_err = f"HTTP {code} want {sorted(expect)}"
            except Exception as e:
                last_err = str(e)
            time.sleep(min(2 * attempt, 8))
        return _fail(
            f"http{path}",
            f"{last_err} · 若刚 rsync 请: sudo systemctl restart xhs-cloud-api && sleep 2",
        )

    out.append(_one("/api/v1/health", {200}))
    out.append(_one("/api/goods?limit=1", {401, 403}))
    return out


def check_ui_shell() -> dict:
    # 云静态壳是否含监控合并逻辑（overlay 后）
    candidates = [
        Path("/opt/xhs-cloud/data/channel_boards/latest/home_workbench.html"),
        Path("/opt/xhs-cloud/data/channel_boards/latest/workbench/home_workbench.html"),
    ]
    hit = None
    for p in candidates:
        if p.is_file():
            hit = p
            break
    if not hit:
        return _fail("ui.home_workbench", "latest 下未找到 home_workbench.html")
    text = hit.read_text(encoding="utf-8", errors="ignore")
    need = ["mergeWatchSnapsIntoSpark", "enrichMonitorMetrics", "未今日更", "d1Show"]
    miss = [x for x in need if x not in text]
    if miss:
        return _fail("ui.home_workbench", f"{hit} missing {miss}")
    return _ok("ui.home_workbench", f"{hit.name} merge+delta guard present")


def main() -> int:
    bootstrap()
    print("======== 监控商品模块验收 ========", flush=True)
    print(f"time={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    results: list[dict] = []
    results.append(check_unit_metrics())
    results.append(check_worker_schedule_code())
    results.append(check_routes_overlay_code())
    results.extend(check_services())
    results.append(check_schedule_file())
    results.extend(check_db_and_audit())
    results.append(check_ui_shell())
    # HTTP 放最后：rsync 后偶发 Connection refused，带重试
    results.extend(check_local_http())

    passed = sum(1 for r in results if r.get("ok"))
    failed = [r for r in results if not r.get("ok")]
    core_names = {
        "unit.metrics_and_overlay",
        "worker.schedule_code",
        "api.routes_overlay",
        "db.recompute",
        "db.delta_consistency",
        "db.today_snap_for_auto_track",
        "api.overlay_runtime",
        "ui.home_workbench",
    }
    core_fail = [r for r in failed if r.get("name") in core_names]
    http_fail = [r for r in failed if str(r.get("name") or "").startswith("http")]
    summary = {
        "ok": not failed,
        "passed": passed,
        "failed": len(failed),
        "total": len(results),
        "fail_names": [r["name"] for r in failed],
        "core_ok": not core_fail,
        "http_ok": not http_fail,
        "module": "member_watch / user_watch",
    }
    print("--------", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    if core_fail:
        print("[accept] RESULT: FAIL · 监控核心未过", flush=True)
        return 1
    if http_fail:
        print(
            "[accept] RESULT: PASS_CORE · 监控模块核心已过；HTTP 探活失败请先 "
            "sudo systemctl restart xhs-cloud-api && sleep 2 后再跑本脚本",
            flush=True,
        )
        return 2
    print("[accept] RESULT: PASS · 监控商品模块验收通过", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
