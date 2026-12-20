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


_DOMESTIC_KW = (
    "公考",
    "国考",
    "省考",
    "事业单位",
    "考研",
    "教资",
    "教师资格证",
    "中小学",
    "高考",
    "中考",
    "公务员",
    "行测",
    "申论",
    "编制",
)


def _guess_market_from_title(title: str) -> str:
    t = (title or "").strip()
    for kw in _DOMESTIC_KW:
        if kw in t:
            return "domestic_only"
    return "global_ready"


def _mock_eval_json(snap: dict) -> dict[str, Any]:
    title = str(snap.get("title") or "")
    market = _guess_market_from_title(title)
    if market == "domestic_only":
        return {
            "dimensions": {
                "pay_willingness": 17,
                "tool_feasibility": 18,
                "agent_dev_difficulty": 12,
                "xhs_note_reuse": 10,
                "moat_repurchase": 14,
                "global_readiness": 4,
            },
            "total_score": 71,
            "grade": "A",
            "current_level": "Level2",
            "target_form": "国内考公/教辅资料包 + 轻量刷题（仅国内参考）",
            "mvp_days": 14,
            "competitor_angle": "深耕本土考纲与真题更新节奏。",
            "ultimate_design": "仅限大陆考情；不建议出海。",
            "market_attribution": "domestic_only",
            "market_label_zh": "仅国内参考",
            "global_readiness_note": "强本土考试/教材限定，出海适配度低。",
        }
    return {
        "dimensions": {
            "pay_willingness": 17,
            "tool_feasibility": 22,
            "agent_dev_difficulty": 15,
            "xhs_note_reuse": 12,
            "moat_repurchase": 16,
            "global_readiness": 18,
        },
        "total_score": 82,
        "grade": "A",
        "current_level": "Level3",
        "target_form": "AI 测评 / 模板生成器 · 英文主站 + 按次解锁",
        "mvp_days": 3,
        "competitor_angle": "比通用 ChatGPT 更垂直、更短路径出结果，TikTok 15 秒演示转化。",
        "ultimate_design": "Landing → 单次测评/生成 → 支付解锁完整报告 → 分享卡回流。",
        "market_attribution": "global_ready",
        "market_label_zh": "🌍 推荐出海",
        "global_readiness_note": "全球通用人性痛点，可英文 SEO + 短视频引流。",
        "global_positioning_en": "Instant AI personality & aesthetics toolkit for creators — quiz results worth sharing on TikTok & IG.",
        "overseas_pricing": "$4.99 per report · $14.99/mo lite sub · $19.99 lifetime intro bundle",
        "country_monetization_plan": {
            "primary_market": "🇺🇸 欧美（美/英/加/澳）",
            "pricing_by_region": "🇺🇸 $4.99-$19.99 按次/买断 | 🇭🇰🇹🇼 NT$150-690 | 🇯🇵 ¥800-2,500 | 🇸🇬 东南亚免费+AdSense",
            "payment_rail": "LemonSqueezy / Paddle (MoR 代扣税，信用卡+Apple Pay+PayPal)",
            "acquisition_channels": "TikTok 短视频 + Reddit 垂类社区 + Pinterest + Google SEO（二期用 next-intl 切繁体打台湾 Threads / 日文打日本 X）",
        },
        "tiktok_ig_hooks": [
            "POV: You finally understand your aesthetic in 60 seconds — link in bio.",
            "This free quiz roasted my style然后给了改妆清单… paid unlock = full PDF.",
            "Stop scrolling: 3 questions → your creator archetype + monetization angle.",
        ],
    }


EVAL_SYSTEM = """你是小红书虚拟资料赛道的产品总监，专注「付费验证过的需求 → AI 工具 / 微 SaaS」立项，并评估出海适配度。
根据商品快照输出严格 JSON：

dimensions（六项国内立项 + 出海硬维度，共七项；total_score 只合计前六项，满分 100）:
{
  pay_willingness:0-20,
  tool_feasibility:0-25,
  agent_dev_difficulty:0-20,
  xhs_note_reuse:0-15,
  moat_repurchase:0-20,
  global_readiness:0-20
}
total_score: 前六项加权合计 0-100（不要把 global_readiness 加入 total_score）
grade: S/A/B/C（S≥85,A70-84,B55-69,C<55）
current_level: Level1|Level2|Level3|Level4
target_form: 小红书场景下终极高杠杆产品形态
mvp_days: 整数
competitor_angle: 竞品切入点
ultimate_design: 字符串

【出海适配度 · 硬维度】
market_attribution: "domestic_only" | "global_ready"
  - domestic_only: 强中国本土限定（国内公考/事业单位/国内中小学教材/考研等）→ market_label_zh 固定写「仅国内参考」
  - global_ready: 全球通用人性痛点（心理人格美学测评、AI简历面试、摄影修图风格诊断、效率模板生成器、育儿创意工具等）→ market_label_zh 固定写「🌍 推荐出海」
global_readiness_note: 一句话说明归属判断

当 market_attribution=global_ready 时还必须输出：
global_positioning_en: 英文产品定位与卖点（适配 TikTok/Instagram/Pinterest/Google SEO）
overseas_pricing: 海外定价策略（示例 $4.99 按次 / $9.99–$19.99 买断或轻订阅）
country_monetization_plan: 对象 {primary_market, pricing_by_region, payment_rail, acquisition_channels}，按 🇺🇸欧美($4.99-29.99/LemonSqueezy/TikTok+Reddit+SEO) / 🇯🇵🇰🇷日韩(¥500-3000/高颜值诊断/IG+X) / 🇭🇰🇹🇼港澳台(NT$150-690/Threads+IG) / 🇸🇬东南亚(免费+AdSense) 给出最适合本品的首选切入国家与变现路径
tiktok_ig_hooks: 恰好 3 条英文或中英混搭短视频引流脚本

当 market_attribution=domestic_only 时：不要输出 global_positioning_en / overseas_pricing / country_monetization_plan / tiktok_ig_hooks（可省略或空）。"""


def _normalize_eval_parsed(parsed: dict[str, Any], snap: dict | None = None) -> dict[str, Any]:
    """补齐市场归属与 global_ready 必填字段。"""
    out = dict(parsed or {})
    dims = out.get("dimensions") or {}
    if not isinstance(dims, dict):
        dims = {}
    dims.setdefault("global_readiness", 0)
    out["dimensions"] = dims

    ma = str(out.get("market_attribution") or "").strip().lower()
    if ma not in ("domestic_only", "global_ready"):
        ma = _guess_market_from_title(str((snap or {}).get("title") or ""))
        out["market_attribution"] = ma
    if out["market_attribution"] == "domestic_only":
        out["market_label_zh"] = "仅国内参考"
        gr = float(dims.get("global_readiness") or 0)
        if gr > 12:
            dims["global_readiness"] = min(gr, 12)
    else:
        out["market_attribution"] = "global_ready"
        out["market_label_zh"] = "🌍 推荐出海"
        out.setdefault("global_positioning_en", "")
        out.setdefault("overseas_pricing", "")
        hooks = out.get("tiktok_ig_hooks")
        if not isinstance(hooks, list):
            hooks = []
        while len(hooks) < 3:
            hooks.append("")
        out["tiktok_ig_hooks"] = hooks[:3]

    core_keys = (
        "pay_willingness",
        "tool_feasibility",
        "agent_dev_difficulty",
        "xhs_note_reuse",
        "moat_repurchase",
    )
    if out.get("total_score") is None:
        out["total_score"] = sum(float(dims.get(k) or 0) for k in core_keys)
    if not out.get("grade"):
        out["grade"] = _grade_from_score(float(out["total_score"]))
    return out


OVERSEAS_GOLDEN_STACK_SPEC = """## 海外轻工具黄金开发技术栈（写死 · 禁止擅自替换）

- **框架**：Next.js（App Router）+ TypeScript + Tailwind CSS + shadcn/ui
- **多语言**：`next-intl`（默认 `en` 英文主站，预留 ja / ko / es / zh-Hant 扩展位）
- **数据与登录**：Supabase（Postgres + Google OAuth，按功能需要启用）
- **海外收款**：LemonSqueezy 或 Paddle（MoR 代理收单；Webhook 验签后解锁权益；支持按次付费与买断）
- **部署与 SEO**：Vercel 一键部署 + 完整 OpenGraph / Sitemap / Meta SEO
- **分国家变现落地策略**：
  - **第 1 站（🇺🇸 欧美英文主站）**：LemonSqueezy / Paddle 按次 `$4.99-$14.99` 或买断 `$19.99`，主攻 TikTok + Reddit + Pinterest + Google SEO
  - **第 2 站（复制放大）**：`next-intl` 一键扩展繁体中文（打台湾 Threads / IG，`NT$150-690`）与日文（打日本 X / IG，`¥800-2,500`）
  - **东南亚走量**：免费工具页 + Google AdSense 广告变现
- **交付标准**：Cursor / Antigravity **1～3 天**内可独立跑通完整 MVP：
  - 营销 Landing Page
  - 核心工具交互页（输入 → AI 生成 → 预览）
  - 支付解锁闭环（未付模糊/限额，付后完整导出）

.env.example 必须包含：NEXT_PUBLIC_SUPABASE_*、OPENAI_COMPAT_*、LEMON_SQUEEZY_WEBHOOK_SECRET 或 PADDLE_WEBHOOK_SECRET。"""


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

    parsed = _normalize_eval_parsed(parsed, snap)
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
    bundle = build_export_bundle(gid, snap, row)
    row["agent_prompt"] = bundle.get("pack_preview") or ""
    _persist_eval_row(row, parsed)
    row["eval_json"] = parsed
    return row


def _ai_configured() -> bool:
    from cloud_deploy.cloud_api.xhs_ai_llm_client import ai_configured

    return ai_configured()


def _eval_dict(eval_row: dict) -> dict[str, Any]:
    ev = eval_row.get("eval_json") if isinstance(eval_row.get("eval_json"), dict) else eval_row
    return ev if isinstance(ev, dict) else {}


def build_export_files(goods_id: str, snap: dict, eval_row: dict) -> dict[str, str]:
    ev = _eval_dict(eval_row)
    ma = str(ev.get("market_attribution") or "domestic_only")
    f01 = "\n".join(
        [
            "# 01 商品快照",
            "",
            f"- goods_id: `{goods_id}`",
            f"- 标题：{snap.get('title')}",
            f"- 店铺：{snap.get('store_name')}",
            f"- 成交价约：¥{snap.get('deal_price')}",
            f"- 近30天增量：{snap.get('sum_delta_30d')}",
            f"- 持续付费天数：{snap.get('sustained_pay_days')}",
            f"- 估算30天GMV：¥{snap.get('est_30d_gmv')}",
            f"- 同款竞争店数：{snap.get('same_style_store_n')}",
            "",
            "## 30天增量曲线",
            "```json",
            json.dumps(snap.get("curve_30d") or [], ensure_ascii=False, indent=2),
            "```",
        ]
    )

    global_lines = [
        "# 02 立项评估与出海适配",
        "",
        f"- 综合评级：**{eval_row.get('grade')}** · 总分 **{eval_row.get('total_score')}**",
        f"- 现状层级：{eval_row.get('current_level') or ev.get('current_level')}",
        f"- 目标形态：{eval_row.get('target_form') or ev.get('target_form')}",
        f"- 市场归属：**{ev.get('market_label_zh') or ('🌍 推荐出海' if ma == 'global_ready' else '仅国内参考')}** (`{ma}`)",
        f"- 出海适配度得分：{((ev.get('dimensions') or {}).get('global_readiness', '—'))} / 20",
        f"- 说明：{ev.get('global_readiness_note') or ev.get('ultimate_design') or ''}",
        "",
        "## 六维 + 出海维度",
        "```json",
        json.dumps(
            {
                "dimensions": ev.get("dimensions"),
                "competitor_angle": ev.get("competitor_angle"),
                "mvp_days": ev.get("mvp_days"),
            },
            ensure_ascii=False,
            indent=2,
        ),
        "```",
    ]
    if ma == "global_ready":
        global_lines.extend(
            [
                "",
                "## 🌍 英文定位 & 卖点",
                ev.get("global_positioning_en") or "",
                "",
                "## 海外定价",
                ev.get("overseas_pricing") or "",
                "",
                "## TikTok / IG 引流钩子（3 条）",
            ]
        )
        for i, hook in enumerate(ev.get("tiktok_ig_hooks") or [], 1):
            global_lines.append(f"{i}. {hook}")
    f02 = "\n".join(global_lines)

    prompt_lines = [
        "# 03 AI Agent 一键开发提示词",
        "",
        OVERSEAS_GOLDEN_STACK_SPEC,
        "",
        "## 联网竞品调研（必须先做）",
        "1. 用英文核心词 + tool / quiz / generator 在 Google、Product Hunt、Pinterest 搜索；",
        "2. 列出 3 个海外直接竞品 + 定价 + 功能差一句；",
        "3. 对齐小红书已验证痛点，强化「更短路径出结果 + 可分享卡片」。",
        "",
        "## MVP 产品要求",
        f"- 源需求标题：{snap.get('title')}",
        f"- 终极形态：{ev.get('ultimate_design') or eval_row.get('target_form')}",
        f"- 预计工期：{ev.get('mvp_days', 3)} 人日（海外轻工具 1～3 天闭环）",
        f"- 竞品切入：{ev.get('competitor_angle', '')}",
    ]
    if ma == "global_ready":
        prompt_lines.extend(
            [
                "",
                "## 🌍 Global GTM（必须实现英文主站）",
                f"- Positioning: {ev.get('global_positioning_en') or ''}",
                f"- Pricing: {ev.get('overseas_pricing') or ''}",
                "- Short-video hooks:",
            ]
        )
        for hook in ev.get("tiktok_ig_hooks") or []:
            prompt_lines.append(f"  - {hook}")

    prompt_lines.extend(
        [
            "",
            "## 一键开发 Prompt（粘贴给 Cursor / Antigravity）",
            "",
            "```",
            f"Build a production-ready overseas micro-SaaS MVP validated on Xiaohongshu: {snap.get('title')}",
            "Follow the locked stack: Next.js App Router + TS + Tailwind + shadcn/ui + next-intl (default en),",
            "Supabase auth/data, LemonSqueezy or Paddle checkout with signed webhooks, deploy on Vercel with full SEO.",
            "Pages: (1) marketing landing with OG tags (2) core tool flow input→AI→preview (3) paywall unlock.",
            f"Product outcome: {ev.get('ultimate_design') or eval_row.get('target_form')}",
            "Deliver runnable repo, README, .env.example, and webhook unlock tests in 1-3 days.",
            "```",
        ]
    )
    f03 = "\n".join(prompt_lines)
    return {
        "01_商品快照.md": f01,
        "02_立项评估与出海适配.md": f02,
        "03_AI_Agent一键开发提示词.md": f03,
    }


def build_export_bundle(goods_id: str, snap: dict, eval_row: dict) -> dict[str, Any]:
    files = build_export_files(goods_id, snap, eval_row)
    pack_preview = "\n\n---\n\n".join(files[k] for k in sorted(files.keys()))
    return {"files": files, "pack_preview": pack_preview, "primary_file": "03_AI_Agent一键开发提示词.md"}


def build_agent_pack(goods_id: str, snap: dict, eval_row: dict) -> str:
    return build_export_bundle(goods_id, snap, eval_row)["pack_preview"]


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
        snap = _goods_snapshot(gid, mock=gid.startswith("mock"))
        bundle = build_export_bundle(gid, snap, ev)
        files = bundle["files"]
        primary = files.get("03_AI_Agent一键开发提示词.md") or bundle["pack_preview"]
        return {
            "goods_id": gid,
            "grade": ev.get("grade"),
            "market_attribution": (_eval_dict(ev).get("market_attribution")),
            "files": files,
            "pack": primary,
            "pack_full": bundle["pack_preview"],
        }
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