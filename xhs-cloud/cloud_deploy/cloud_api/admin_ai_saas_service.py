# -*- coding: utf-8 -*-
"""AI SaaS 立项：L1 候选 + L2 评估落库 + Agent 任务包。"""
from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from typing import Any

from cloud_deploy.cloud_api import database as db


def _uses_pg() -> bool:
    return (os.environ.get("XHS_DATABASE_URL") or "").strip().startswith("postgres")


def _db_conn():
    if _uses_pg():
        from cloud_deploy.cloud_api.database_pg import _conn as pg_conn

        return pg_conn()
    from cloud_deploy.cloud_api.database_sqlite import _conn as lite_conn

    return lite_conn()


def ensure_admin_ai_saas_evals_table(conn) -> None:
    if _uses_pg():
        with conn.cursor() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS public.admin_ai_saas_evals (
                    goods_id TEXT PRIMARY KEY,
                    model TEXT,
                    total_score DOUBLE PRECISION,
                    grade TEXT,
                    current_level TEXT,
                    target_form TEXT,
                    eval_json JSONB,
                    agent_prompt TEXT,
                    status TEXT NOT NULL DEFAULT 'evaluated',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE INDEX IF NOT EXISTS idx_admin_ai_saas_grade
                    ON public.admin_ai_saas_evals (grade, total_score DESC NULLS LAST);
                """
            )
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_ai_saas_evals (
            goods_id TEXT PRIMARY KEY,
            model TEXT,
            total_score REAL,
            grade TEXT,
            current_level TEXT,
            target_form TEXT,
            eval_json TEXT,
            agent_prompt TEXT,
            status TEXT NOT NULL DEFAULT 'evaluated',
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )


def _grade_from_score(score: float) -> str:
    s = float(score or 0)
    if s >= 85:
        return "S"
    if s >= 70:
        return "A"
    if s >= 55:
        return "B"
    return "C"


def _crawler_root() -> str:
    return (os.environ.get("XHS_CRAWLER_ROOT") or "").strip()


def fetch_l1_candidates(*, limit: int = 50, mock: bool = False) -> list[dict[str, Any]]:
    if mock:
        root = _crawler_root()
        if root and root not in sys.path:
            sys.path.insert(0, root)
        try:
            from tools.ai_saas_candidate_filter import mock_candidates

            return mock_candidates(limit)
        except ImportError:
            return _mock_candidates_fallback(limit)
    root = _crawler_root()
    if root and root not in sys.path:
        sys.path.insert(0, root)
    try:
        from tools.ai_saas_candidate_filter import fetch_candidates_from_hot_pg

        return fetch_candidates_from_hot_pg(limit=limit)
    except Exception:
        return fetch_l1_from_cloud_board(limit=limit)


def _mock_candidates_fallback(limit: int) -> list[dict[str, Any]]:
    return [
        {
            "goods_id": "mock_001",
            "title": "烟测 · AI 简历优化模板生成器",
            "deal_price": 29.9,
            "sum_delta_30d": 66,
            "sustained_pay_days": 6,
            "est_30d_gmv": 1973.4,
            "tool_potential_score": 58.0,
            "same_style_store_n": 4,
            "hot_note_48h_n": 2,
        }
    ][:limit]


def fetch_l1_from_cloud_board(*, limit: int = 50) -> list[dict[str, Any]]:
    """云端无热库挂载时：board_inventory_goods + goods_sold_daily 近似 L1。"""
    if not _uses_pg():
        return _mock_candidates_fallback(min(limit, 5))
    conn = _db_conn()
    try:
        since = date.today() - timedelta(days=30)
        with conn.cursor() as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute(
                """
                WITH pay AS (
                    SELECT goods_id,
                           COUNT(DISTINCT snapshot_date) FILTER (WHERE COALESCE(delta, 0) >= 1) AS sustained_pay_days
                      FROM goods_sold_daily
                     WHERE snapshot_date >= %s
                     GROUP BY goods_id
                )
                SELECT b.goods_id::text,
                       COALESCE(b.title, '') AS title,
                       COALESCE(b.store_name, '') AS store_name,
                       COALESCE(b.deal_price, 0)::float AS deal_price,
                       COALESCE(b.sum_delta_30d, 0)::bigint AS sum_delta_30d,
                       COALESCE(b.active_days_30d, 0)::int AS active_days_30d,
                       COALESCE(b.scene_l2, '') AS scene_l2,
                       COALESCE(b.scene_l3, '') AS scene_l3,
                       COALESCE(p.sustained_pay_days, b.active_days_30d, 0)::int AS sustained_pay_days
                  FROM board_inventory_goods b
                  LEFT JOIN pay p ON p.goods_id = b.goods_id
                 WHERE COALESCE(b.is_virtual, 1) = 1
                   AND COALESCE(b.sum_delta_30d, 0) > 0
                """,
                (since,),
            )
            cols = [d[0] for d in c.description]
            rows = [dict(zip(cols, row)) for row in c.fetchall()]
        scored = []
        for r in rows:
            spd = int(r.get("sustained_pay_days") or 0)
            if spd < 3:
                continue
            sd30 = int(r.get("sum_delta_30d") or 0)
            price = float(r.get("deal_price") or 0)
            title = str(r.get("title") or "")
            tps = _simple_tool_score(title, sd30)
            r["est_30d_gmv"] = round(sd30 * price, 2)
            r["tool_potential_score"] = tps
            r["same_style_store_n"] = 5
            r["hot_note_48h_n"] = 0
            scored.append(r)
        scored.sort(
            key=lambda x: (
                -float(x.get("tool_potential_score") or 0),
                -float(x.get("est_30d_gmv") or 0),
            )
        )
        return scored[:limit]
    finally:
        conn.close()


def _simple_tool_score(title: str, sum_delta_30d: int) -> float:
    try:
        root = _crawler_root()
        if root and root not in sys.path:
            sys.path.insert(0, root)
        from tools.ai_saas_candidate_filter import tool_potential_score

        return tool_potential_score(
            title=title,
            scene_l2="",
            scene_l3="",
            same_style_store_n=5,
            hot_note_48h_n=0,
            sum_delta_30d=sum_delta_30d,
        )
    except Exception:
        bonus = min(20.0, float(sum_delta_30d) / 5.0)
        return round(18.0 + bonus, 2)


def _load_eval_map(conn, goods_ids: list[str]) -> dict[str, dict]:
    if not goods_ids:
        return {}
    out: dict[str, dict] = {}
    if _uses_pg():
        with conn.cursor() as c:
            c.execute(
                """
                SELECT goods_id, model, total_score, grade, current_level, target_form,
                       eval_json, agent_prompt, status, updated_at
                  FROM public.admin_ai_saas_evals
                 WHERE goods_id = ANY(%s)
                """,
                (goods_ids,),
            )
            cols = [d[0] for d in c.description]
            for row in c.fetchall():
                d = dict(zip(cols, row))
                if d.get("updated_at"):
                    d["updated_at"] = d["updated_at"].isoformat()
                if isinstance(d.get("eval_json"), str):
                    try:
                        d["eval_json"] = json.loads(d["eval_json"])
                    except Exception:
                        pass
                out[str(d["goods_id"])] = d
        return out
    qmarks = ",".join("?" for _ in goods_ids)
    cur = conn.execute(
        f"SELECT goods_id, model, total_score, grade, current_level, target_form, eval_json, agent_prompt, status, updated_at FROM admin_ai_saas_evals WHERE goods_id IN ({qmarks})",
        goods_ids,
    )
    for row in cur.fetchall():
        d = dict(row)
        if isinstance(d.get("eval_json"), str):
            try:
                d["eval_json"] = json.loads(d["eval_json"])
            except Exception:
                pass
        out[str(d["goods_id"])] = d
    return out


def list_candidates_with_evals(*, limit: int = 50, mock: bool = False) -> dict[str, Any]:
    items = fetch_l1_candidates(limit=limit, mock=mock)
    gids = [str(i.get("goods_id") or "").strip() for i in items if i.get("goods_id")]
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        if _uses_pg():
            conn.commit()
        else:
            conn.commit()
        eval_map = _load_eval_map(conn, gids)
    finally:
        conn.close()
    for it in items:
        gid = str(it.get("goods_id") or "")
        ev = eval_map.get(gid)
        it["eval"] = ev
    s_graded = []
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        if _uses_pg():
            with conn.cursor() as c:
                c.execute(
                    """
                    SELECT goods_id, model, total_score, grade, current_level, target_form,
                           eval_json, status, updated_at
                      FROM public.admin_ai_saas_evals
                     WHERE grade IN ('S', 'A') AND status IN ('evaluated', 'approved')
                     ORDER BY total_score DESC NULLS LAST, updated_at DESC
                     LIMIT 30
                    """
                )
                cols = [d[0] for d in c.description]
                s_graded = [dict(zip(cols, row)) for row in c.fetchall()]
        else:
            cur = conn.execute(
                """
                SELECT goods_id, model, total_score, grade, current_level, target_form,
                       eval_json, status, updated_at
                  FROM admin_ai_saas_evals
                 WHERE grade IN ('S', 'A') AND status IN ('evaluated', 'approved')
                 ORDER BY total_score DESC, updated_at DESC
                 LIMIT 30
                """
            )
            s_graded = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    return {"candidates": items, "s_tier": s_graded, "count": len(items)}


def _goods_snapshot(goods_id: str, mock: bool) -> dict[str, Any]:
    if mock and goods_id.startswith("mock"):
        return {
            "goods_id": goods_id,
            "title": "烟测商品 · SaaS 化评估",
            "deal_price": 25.0,
            "sum_delta_30d": 40,
            "sustained_pay_days": 5,
            "est_30d_gmv": 1000.0,
            "same_style_store_n": 3,
            "hot_notes": ["爆款笔记标题 A", "爆款笔记标题 B"],
            "curve_30d": [{"date": str(date.today()), "delta": 4}],
        }
    pool = fetch_l1_candidates(limit=200, mock=False)
    for it in pool:
        if str(it.get("goods_id")) == goods_id:
            return _enrich_snapshot(goods_id, it)
    if not _uses_pg():
        raise ValueError(f"商品 {goods_id} 不在 mock 池（请用 mock goods_id 或配置热库）")
    conn = _db_conn()
    try:
        with conn.cursor() as c:
            c.execute("SET search_path TO xhs_monitor, public")
            c.execute(
                """
                SELECT goods_id::text, title, deal_price, sum_delta_30d, active_days_30d,
                       scene_l2, scene_l3, store_name
                  FROM board_inventory_goods WHERE goods_id = %s LIMIT 1
                """,
                (goods_id,),
            )
            row = c.fetchone()
            if not row:
                raise ValueError(f"商品 {goods_id} 不在底账")
            cols = [d[0] for d in c.description]
            base = dict(zip(cols, row))
    finally:
        conn.close()
    return _enrich_snapshot(goods_id, base)


def _enrich_snapshot(goods_id: str, base: dict) -> dict[str, Any]:
    curve: list[dict] = []
    hot_notes: list[str] = []
    spd = int(base.get("sustained_pay_days") or base.get("active_days_30d") or 0)
    sd30 = int(base.get("sum_delta_30d") or 0)
    price = float(base.get("deal_price") or 0)
    if _uses_pg():
        conn = _db_conn()
        try:
            since = date.today() - timedelta(days=30)
            with conn.cursor() as c:
                c.execute("SET search_path TO xhs_monitor, public")
                c.execute(
                    """
                    SELECT snapshot_date::text, COALESCE(delta, 0)
                      FROM goods_sold_daily
                     WHERE goods_id = %s AND snapshot_date >= %s
                     ORDER BY snapshot_date
                    """,
                    (goods_id, since),
                )
                for d, dv in c.fetchall():
                    curve.append({"date": d, "delta": int(dv or 0)})
        except Exception:
            pass
        finally:
            conn.close()
    snap = {
        "goods_id": goods_id,
        "title": base.get("title"),
        "deal_price": price,
        "sum_delta_30d": sd30,
        "sustained_pay_days": spd,
        "est_30d_gmv": round(sd30 * price, 2),
        "same_style_store_n": base.get("same_style_store_n", 5),
        "store_name": base.get("store_name"),
        "scene_l2": base.get("scene_l2"),
        "scene_l3": base.get("scene_l3"),
        "curve_30d": curve,
        "hot_notes": hot_notes[:3],
    }
    tops = base.get("top_notes")
    if isinstance(tops, list):
        for n in tops[:3]:
            if isinstance(n, dict) and n.get("title"):
                hot_notes.append(str(n["title"]))
            elif isinstance(n, str):
                hot_notes.append(n)
        snap["hot_notes"] = hot_notes[:3]
    return snap


def _mock_eval_json(snap: dict) -> dict[str, Any]:
    return {
        "dimensions": {
            "pay_willingness": 16,
            "tool_feasibility": 20,
            "agent_dev_difficulty": 14,
            "xhs_note_reuse": 11,
            "moat_repurchase": 15,
        },
        "total_score": 76,
        "grade": "A",
        "current_level": "Level2",
        "target_form": "垂类 Web 小程序 + 模板一键生成（小红书引流复用爆款笔记结构）",
        "mvp_days": 14,
        "competitor_angle": "从「资料包」升级为「可输入即出结果」的轻 SaaS，定价略高于资料但低于通用工具。",
        "ultimate_design": "用户粘贴小红书场景需求 → Agent 生成可下载成果 + 分享卡片回流。",
    }


EVAL_SYSTEM = """你是小红书虚拟资料赛道的产品总监，专注「付费验证过的需求 → AI 工具 / 微 SaaS」立项。
根据商品快照输出严格 JSON，字段：
dimensions: { pay_willingness:0-20, tool_feasibility:0-25, agent_dev_difficulty:0-20, xhs_note_reuse:0-15, moat_repurchase:0-20 }
total_score: 0-100 加权合计
grade: S/A/B/C（S≥85,A70-84,B55-69,C<55）
current_level: Level1|Level2|Level3|Level4
target_form: 小红书场景下终极高杠杆产品形态（一句话 + 3 行要点 ultimate_design）
mvp_days: 整数
competitor_angle: 竞品切入点
ultimate_design: 字符串"""


def _persist_eval_row(row: dict[str, Any], parsed: dict[str, Any]) -> None:
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        if _uses_pg():
            with conn.cursor() as c:
                c.execute(
                    """
                    INSERT INTO public.admin_ai_saas_evals
                        (goods_id, model, total_score, grade, current_level, target_form,
                         eval_json, agent_prompt, status, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,'evaluated',NOW())
                    ON CONFLICT (goods_id) DO UPDATE SET
                        model=EXCLUDED.model,
                        total_score=EXCLUDED.total_score,
                        grade=EXCLUDED.grade,
                        current_level=EXCLUDED.current_level,
                        target_form=EXCLUDED.target_form,
                        eval_json=EXCLUDED.eval_json,
                        agent_prompt=EXCLUDED.agent_prompt,
                        status=CASE WHEN admin_ai_saas_evals.status='approved' THEN admin_ai_saas_evals.status ELSE 'evaluated' END,
                        updated_at=NOW()
                    """,
                    (
                        row["goods_id"],
                        row["model"],
                        row["total_score"],
                        row["grade"],
                        row["current_level"],
                        row["target_form"],
                        json.dumps(parsed, ensure_ascii=False),
                        row["agent_prompt"],
                    ),
                )
            conn.commit()
            return
        conn.execute(
            """
            INSERT INTO admin_ai_saas_evals
                (goods_id, model, total_score, grade, current_level, target_form, eval_json, agent_prompt, status, updated_at)
            VALUES (?,?,?,?,?,?,?,?, 'evaluated', datetime('now'))
            ON CONFLICT(goods_id) DO UPDATE SET
                model=excluded.model,
                total_score=excluded.total_score,
                grade=excluded.grade,
                current_level=excluded.current_level,
                target_form=excluded.target_form,
                eval_json=excluded.eval_json,
                agent_prompt=excluded.agent_prompt,
                status=CASE WHEN admin_ai_saas_evals.status='approved' THEN admin_ai_saas_evals.status ELSE 'evaluated' END,
                updated_at=datetime('now')
            """,
            (
                row["goods_id"],
                row["model"],
                row["total_score"],
                row["grade"],
                row["current_level"],
                row["target_form"],
                json.dumps(parsed, ensure_ascii=False),
                row["agent_prompt"],
            ),
        )
        conn.commit()
    finally:
        conn.close()


def run_evaluate(goods_id: str, *, mock: bool = False, force: bool = False) -> dict[str, Any]:
    gid = str(goods_id or "").strip()
    if not gid:
        raise ValueError("goods_id 必填")
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        conn.commit()
        if not force:
            existing = _load_eval_map(conn, [gid]).get(gid)
            if existing and existing.get("eval_json"):
                return existing
    finally:
        conn.close()

    snap = _goods_snapshot(gid, mock=mock)
    use_mock = mock or not _ai_configured()
    model = os.environ.get("XHS_AI_MODEL", "mock")
    if use_mock:
        parsed = _mock_eval_json(snap)
        usage = None
        model = "mock"
    else:
        from cloud_deploy.cloud_api.xhs_ai_llm_client import chat_json_with_usage

        user_payload = json.dumps({"product_snapshot": snap}, ensure_ascii=False, indent=2)
        parsed, usage = chat_json_with_usage(EVAL_SYSTEM, user_payload)
        model = usage.model

    dims = parsed.get("dimensions") or {}
    total = parsed.get("total_score")
    if total is None:
        total = sum(float(dims.get(k) or 0) for k in dims)
    total = float(total)
    grade = parsed.get("grade") or _grade_from_score(total)
    row = {
        "goods_id": gid,
        "model": model,
        "total_score": total,
        "grade": grade,
        "current_level": parsed.get("current_level") or "Level2",
        "target_form": parsed.get("target_form") or "",
        "eval_json": parsed,
        "agent_prompt": "",
        "status": "evaluated",
    }
    row["agent_prompt"] = build_agent_pack(gid, snap, row)
    _persist_eval_row(row, parsed)
    row["eval_json"] = parsed
    return row


def _ai_configured() -> bool:
    from cloud_deploy.cloud_api.xhs_ai_llm_client import ai_configured

    return ai_configured()


def build_agent_pack(goods_id: str, snap: dict, eval_row: dict) -> str:
    ev = eval_row.get("eval_json") if isinstance(eval_row.get("eval_json"), dict) else eval_row
    if not isinstance(ev, dict):
        ev = {}
    lines = [
        "# AI Agent 全自动开发任务包",
        "",
        f"## 源商品（小红书付费验证） goods_id={goods_id}",
        f"- 标题：{snap.get('title')}",
        f"- 成交价约：¥{snap.get('deal_price')}",
        f"- 近30天增量：{snap.get('sum_delta_30d')} · 持续付费天数：{snap.get('sustained_pay_days')}",
        f"- 估算30天GMV：¥{snap.get('est_30d_gmv')}",
        f"- 同款竞争店数：{snap.get('same_style_store_n')}",
        "",
        "## 联网竞品调研（必须先做）",
        "1. 用标题核心词 +「工具/小程序/SaaS」在 Google / ProductHunt / 国内同类产品站搜索；",
        "2. 列出 3 个直接竞品 + 定价 + 核心功能差一句；",
        "3. 明确我们相对小红书原品的差异化：更快交付 / 更强个性化 / 更适合笔记引流。",
        "",
        "## MVP 范围",
        f"- 目标形态：{eval_row.get('target_form') or ev.get('target_form')}",
        f"- 评级：{eval_row.get('grade')} · 总分 {eval_row.get('total_score')}",
        f"- 预计开发：{ev.get('mvp_days', 14)} 人日",
        f"- 竞品切入：{ev.get('competitor_angle', '')}",
        "",
        "## 架构建议",
        "- 前端：Vue3 或 Next 单页 + 微信/小红书分享卡片",
        "- 后端：FastAPI / Node + OpenAI 兼容 API",
        "- 数据：PostgreSQL 用户表 + 生成任务表；核心 prompt 模板化",
        "",
        "## 一键开发 Prompt（交给 Cursor / Antigravity）",
        "```",
        f"请基于以下小红书已验证需求实现 MVP 微 SaaS：{snap.get('title')}",
        f"终极形态：{ev.get('ultimate_design') or eval_row.get('target_form')}",
        "必须包含：用户输入 → AI 生成 → 可下载/可复制结果 → 简单订阅或按次付费占位。",
        "技术栈自选但须可本地 docker compose 起服务；写清 README 与 .env.example。",
        "```",
    ]
    return "\n".join(lines)


def export_pack(goods_id: str) -> dict[str, Any]:
    gid = str(goods_id or "").strip()
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        ev = _load_eval_map(conn, [gid]).get(gid)
        if not ev:
            raise ValueError("请先完成 AI 评估")
        if ev.get("grade") not in ("S", "A") and ev.get("status") != "approved":
            raise ValueError("仅 S/A 级或已批准立项可导出任务包")
        pack = ev.get("agent_prompt") or ""
        if not pack:
            snap = _goods_snapshot(gid, mock=False)
            pack = build_agent_pack(gid, snap, ev)
        return {"goods_id": gid, "grade": ev.get("grade"), "pack": pack}
    finally:
        conn.close()


def set_status(goods_id: str, status: str) -> dict[str, Any]:
    if status not in ("approved", "rejected", "evaluated"):
        raise ValueError("非法 status")
    conn = _db_conn()
    try:
        ensure_admin_ai_saas_evals_table(conn)
        if _uses_pg():
            with conn.cursor() as c:
                c.execute(
                    """
                    UPDATE public.admin_ai_saas_evals
                       SET status=%s, updated_at=NOW()
                     WHERE goods_id=%s
                    RETURNING goods_id, status, grade, total_score
                    """,
                    (status, goods_id),
                )
                row = c.fetchone()
                if not row:
                    raise ValueError("无评估记录")
            conn.commit()
            return {"goods_id": row[0], "status": row[1], "grade": row[2], "total_score": row[3]}
        cur = conn.execute(
            """
            UPDATE admin_ai_saas_evals
               SET status=?, updated_at=datetime('now')
             WHERE goods_id=?
            """,
            (status, goods_id),
        )
        if cur.rowcount <= 0:
            raise ValueError("无评估记录")
        row = conn.execute(
            "SELECT goods_id, status, grade, total_score FROM admin_ai_saas_evals WHERE goods_id=?",
            (goods_id,),
        ).fetchone()
        conn.commit()
        return dict(row)
    finally:
        conn.close()