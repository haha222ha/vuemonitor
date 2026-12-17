# -*- coding: utf-8 -*-
"""垂类场景深度透视：同款聚类 / 店铺榜 / 价格带 / 大盘 overview。

零详情额度：只吃列表字段（title/price/sold/delta|inc_7d/store_*）。
算法口径见主人方案：标题去噪 + 中文 2-gram Jaccard。
"""
from __future__ import annotations

import re
from typing import Any

NOISE_PATTERNS = [
    r"【[^】]*】",
    r"\[[^\]]*\]",
    r"\([^)]*(自动|秒发|发货|网盘|电子|下载|手机|电脑)[^)]*\)",
    r"(自动发货|24h?自动发货|24小时发货|秒发|拍下秒发|下单秒发|无需等待)",
    r"(电子版|电子版本|电子资料|高清电子版|可编辑|可打印|直接打印|手机编辑|电脑编辑)",
    r"(百度网盘|夸克网盘|网盘发货|网盘链接|不限次数下载|永久有效|持续更新)",
    r"(pdf|word|ppt|excel|psd|png|jpg|mp3|mp4|doc|docx|xlsx)",
    r"(大全|合集|全套|整理|汇总|必备|精选|超全|最新版|202\d年?)",
    r"\d+\s*(套|份|款|本|篇|集|G|GB|MB|页|\+)",
]
NOISE_REGEX = re.compile("|".join(NOISE_PATTERNS), flags=re.IGNORECASE)
NON_ALNUM_CN = re.compile(r"[^\u4e00-\u9fa5a-zA-Z0-9]+")

PRICE_BANDS = (
    ("0-2", 0.0, 2.0),
    ("2-10", 2.0, 10.0),
    ("10-30", 10.0, 30.0),
    ("30+", 30.0, None),
)


def clean_title(title: str) -> str:
    if not title:
        return ""
    text = str(title).lower()
    text = NOISE_REGEX.sub(" ", text)
    text = NON_ALNUM_CN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def extract_tokens(cleaned_text: str) -> set[str]:
    tokens: set[str] = set()
    if not cleaned_text:
        return tokens
    for word in re.findall(r"[a-z0-9]+", cleaned_text):
        if len(word) >= 2:
            tokens.add(word)
    for chunk in re.findall(r"[\u4e00-\u9fa5]+", cleaned_text):
        if len(chunk) == 1:
            tokens.add(chunk)
        else:
            for i in range(len(chunk) - 1):
                tokens.add(chunk[i : i + 2])
    return tokens


def jaccard_similarity(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    inter = len(set_a & set_b)
    union = len(set_a | set_b)
    return inter / union if union else 0.0


def _inc7(it: dict[str, Any]) -> float:
    for k in ("inc_7d", "sum_delta_7d", "d_7d", "delta"):
        try:
            v = float(it.get(k) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v:
            return v
    return 0.0


def _sold(it: dict[str, Any]) -> float:
    try:
        return float(it.get("sold") if it.get("sold") is not None else it.get("sold_num") or 0)
    except (TypeError, ValueError):
        return 0.0


def _price(it: dict[str, Any]) -> float:
    try:
        return float(it.get("price") if it.get("price") is not None else it.get("deal_price") or 0)
    except (TypeError, ValueError):
        return 0.0


def _fans(it: dict[str, Any]) -> float:
    for k in ("shop_fans", "fans_count", "fans", "shop_fans_n", "fans_n"):
        try:
            v = float(it.get(k) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v:
            return v
    return 0.0


def cluster_same_products(
    items: list[dict[str, Any]],
    *,
    similarity_threshold: float = 0.55,
) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for item in items or []:
        raw_title = str(item.get("title") or "")
        cleaned = clean_title(raw_title)
        prepared.append(
            {
                "raw": item,
                "cleaned": cleaned,
                "tokens": extract_tokens(cleaned),
                "inc_7d": _inc7(item),
                "sales": _sold(item),
                "price": _price(item),
                "shop": str(item.get("store_name") or item.get("shop_name") or "未知店铺"),
            }
        )
    prepared.sort(key=lambda x: (x["inc_7d"], x["sales"]), reverse=True)

    clusters: list[dict[str, Any]] = []
    for entry in prepared:
        matched = None
        best_sim = 0.0
        for cluster in clusters:
            sim = jaccard_similarity(entry["tokens"], cluster["_rep_tokens"])
            if sim >= similarity_threshold and sim > best_sim:
                best_sim = sim
                matched = cluster
        if matched is not None:
            matched["_entries"].append(entry)
        else:
            clusters.append(
                {
                    "_rep_tokens": entry["tokens"],
                    "_rep_title": entry["raw"].get("title", ""),
                    "_rep_cleaned": entry["cleaned"],
                    "_entries": [entry],
                }
            )

    result: list[dict[str, Any]] = []
    for idx, c in enumerate(clusters, start=1):
        entries = c["_entries"]
        prices = [e["price"] for e in entries if e["price"] > 0]
        shops = {e["shop"] for e in entries}
        total_inc = sum(e["inc_7d"] for e in entries)
        total_sales = sum(e["sales"] for e in entries)
        entries.sort(key=lambda x: (x["inc_7d"], x["sales"]), reverse=True)
        slim_items = []
        for e in entries:
            it = e["raw"]
            slim_items.append(
                {
                    "goods_id": it.get("goods_id"),
                    "title": it.get("title"),
                    "store_name": e["shop"],
                    "store_id": it.get("store_id") or "",
                    "price": e["price"],
                    "sold": e["sales"],
                    "inc_7d": int(e["inc_7d"]),
                    "delta": it.get("delta"),
                    "shop_fans": _fans(it),
                    "actual_gr": it.get("actual_gr"),
                }
            )
        result.append(
            {
                "cluster_id": f"c_{idx}",
                "cluster_name": c["_rep_cleaned"] or c["_rep_title"],
                "sample_title": c["_rep_title"],
                "sku_count": len(entries),
                "seller_count": len(shops),
                "min_price": min(prices) if prices else 0,
                "max_price": max(prices) if prices else 0,
                "total_inc_7d": int(total_inc),
                "total_sales": int(total_sales),
                "items": slim_items,
            }
        )
    result.sort(
        key=lambda x: (x["total_inc_7d"], x["seller_count"], x["total_sales"]),
        reverse=True,
    )
    return result


def build_price_bands(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for lab, lo, hi in PRICE_BANDS:
        n = 0
        inc = 0.0
        for it in items or []:
            p = _price(it)
            if p <= 0:
                continue
            if hi is None:
                ok = p >= lo
            else:
                ok = lo <= p < hi
            if not ok:
                continue
            n += 1
            inc += _inc7(it)
        out.append({"band": lab, "sku_count": n, "inc_7d": int(inc)})
    return out


def build_shop_ranking(items: list[dict[str, Any]], *, limit: int = 40) -> list[dict[str, Any]]:
    shops: dict[str, dict[str, Any]] = {}
    for it in items or []:
        sid = str(it.get("store_id") or "").strip()
        sname = str(it.get("store_name") or it.get("shop_name") or "未知店铺").strip() or "未知店铺"
        key = sid or sname
        slot = shops.setdefault(
            key,
            {
                "shop_id": sid,
                "shop_name": sname,
                "fans": 0.0,
                "niche_sku_count": 0,
                "niche_total_sales": 0.0,
                "niche_inc_7d": 0.0,
                "price_sum": 0.0,
                "price_n": 0,
                "top_sku": None,
                "_top_sold": -1.0,
            },
        )
        sold = _sold(it)
        inc = _inc7(it)
        price = _price(it)
        slot["niche_sku_count"] += 1
        slot["niche_total_sales"] += sold
        slot["niche_inc_7d"] += inc
        fans = _fans(it)
        if fans > slot["fans"]:
            slot["fans"] = fans
        if price > 0:
            slot["price_sum"] += price
            slot["price_n"] += 1
        if sold > slot["_top_sold"]:
            slot["_top_sold"] = sold
            slot["top_sku"] = {
                "goods_id": it.get("goods_id"),
                "title": it.get("title"),
                "sold": sold,
                "inc_7d": int(inc),
                "price": price,
            }
    rows = []
    for slot in shops.values():
        avg = (slot["price_sum"] / slot["price_n"]) if slot["price_n"] else 0
        rows.append(
            {
                "shop_id": slot["shop_id"],
                "shop_name": slot["shop_name"],
                "fans": int(slot["fans"]),
                "niche_sku_count": slot["niche_sku_count"],
                "niche_total_sales": int(slot["niche_total_sales"]),
                "niche_inc_7d": int(slot["niche_inc_7d"]),
                "avg_price": round(avg, 2) if avg else 0,
                "top_sku": slot["top_sku"],
            }
        )
    rows.sort(key=lambda x: (x["niche_inc_7d"], x["niche_total_sales"]), reverse=True)
    return rows[: max(5, min(int(limit or 40), 80))]


def build_overview(items: list[dict[str, Any]]) -> dict[str, Any]:
    items = list(items or [])
    shops = {
        str(it.get("store_id") or "").strip() or str(it.get("store_name") or it.get("shop_name") or "")
        for it in items
    }
    shops.discard("")
    total_sales = sum(_sold(it) for it in items)
    inc_7d = sum(_inc7(it) for it in items)
    gmv = 0.0
    for it in items:
        gmv += _inc7(it) * max(_price(it), 0)
    shop_sales: dict[str, float] = {}
    for it in items:
        key = str(it.get("store_id") or "").strip() or str(it.get("store_name") or "")
        if not key:
            continue
        shop_sales[key] = shop_sales.get(key, 0.0) + _sold(it)
    top3 = sorted(shop_sales.values(), reverse=True)[:3]
    cr3 = (sum(top3) / total_sales) if total_sales > 0 else 0.0
    bands = build_price_bands(items)
    dominant = max(bands, key=lambda x: x["sku_count"]) if bands else None
    return {
        "sku_count": len(items),
        "shop_count": len(shops),
        "total_sales": int(total_sales),
        "inc_7d_sales": int(inc_7d),
        "inc_7d_gmv": int(round(gmv)),
        "cr3_ratio": round(cr3, 4),
        "price_bands": bands,
        "main_price_band": (dominant or {}).get("band") or "—",
    }


def enrich_vertical_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """在既有 vertical-niche 响上附加深度透视字段（幂等）。"""
    data = dict(payload or {})
    if not data.get("ok"):
        return data
    items = list(data.get("items") or [])
    # 统一 inc_7d 别名，便于前后端同口径
    for it in items:
        if isinstance(it, dict) and it.get("inc_7d") is None:
            it["inc_7d"] = int(_inc7(it))
    overview = build_overview(items)
    clusters = cluster_same_products(items, similarity_threshold=0.55)
    shops = build_shop_ranking(items)
    data["overview"] = overview
    data["same_product_clusters"] = clusters[:60]
    data["shop_ranking"] = shops
    data["price_bands"] = overview.get("price_bands") or []
    # 兼容旧 summary 卡片
    summary = dict(data.get("summary") or {})
    summary.setdefault("seller_n", overview.get("shop_count"))
    summary.setdefault("sku_n", overview.get("sku_count"))
    summary.setdefault("sum_delta", overview.get("inc_7d_sales"))
    summary["cr3_ratio"] = overview.get("cr3_ratio")
    summary["inc_7d_gmv"] = overview.get("inc_7d_gmv")
    summary["main_price_band"] = overview.get("main_price_band")
    data["summary"] = summary
    data["insight_version"] = "scene_depth_v1"
    return data
