# -*- coding: utf-8 -*-
"""云端比货 Ledger：轻量排序索引 + 按页读分片（适配 1.6GiB 小机）。

不在内存驻留 26 万 lean 行（会 OOM）；只持 scalar/orders，翻页时按 shard LRU 取行。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any

_LOCK = threading.RLock()
_LRU_LOCK = threading.RLock()
_CACHE: dict[str, Any] = {"key": "", "built_at": 0.0, "index": None}
_SHARD_LRU: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
_LEAN_LRU: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
_SPARK_LRU: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_PAGE_LRU: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_FILTER_ORDER_LRU: "OrderedDict[str, list[int]]" = OrderedDict()
_LRU_CAP = 4  # 肥 items 仅建 lean 旁路时用；列表路径不进
_LEAN_LRU_CAP = 12  # 小机 1.6G：降 lean 保温，防 MEMCG OOM
_SPARK_LRU_CAP = 4
_PAGE_LRU_CAP = 16
_FILTER_ORDER_CAP = 6  # 同筛深翻页复用候选序（禁每次扫 26 万）
_SHARD_LOAD_WORKERS = 2  # 小机并行降压，避免建旁路/深页尖峰 OOM
_INDEX_FILE = ".ledger_index_v14.pkl"
_INDEX_VER = 15  # v15：store_ids 列，支持按店筛商品（监控店铺种子）

SAAS_LABELS: dict[str, str] = {
    "doc_gen_tpl": "模板生成",
    "exam_quiz_sys": "刷题系统",
    "ai_tool": "AI工具",
    "calc_table_sys": "台账算价",
    "app_software": "效率插件",
}
_SAAS_EXCLUDE_RE = re.compile(
    r"(?:直充|代充|账号出租|租号|共享账号|微博\s*·?\s*vip|svip高级会员|腾讯视频|爱奇艺|优酷|芒果tv|b站大会员|网易云|qq音乐|百度网盘会员|迅雷会员|代拍|人工精修|婚纱照精修|情侣旅游跟拍|盲盒|实体书|纸质书)",
    re.I,
)
_SAAS_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("ai_tool", re.compile(r"(?:AI|智能体|工作流|coze|扣子|dify|提示词|prompt|deepseek|chatgpt|gpt|claude|midjourney|comfyui|换脸|配音|数字人|语音合成|生图|去水印|修图软件)", re.I)),
    ("calc_table_sys", re.compile(r"(?:excel|wps|自动计算|函数|宏|vba|进销存|记账|财务报表|排班|考勤|薪酬|绩效|报价单|erp|crm|管理台账|甘特图|看板模板)", re.I)),
    ("app_software", re.compile(r"(?:软件|app|小程序|插件|脚本|爬虫|自动化|工具箱|桌面|客户端|exe|mac版|win版|安卓版|ios版|激活码|api|saas|系统源码|源码)", re.I)),
    ("doc_gen_tpl", re.compile(r"(?:简历模板|ppt模板|合同模板|标书|流程图|思维导图|xmind|notion|飞书|多维表格|obsidian|手账模板|排版|生成器|一键生成)", re.I)),
    ("exam_quiz_sys", re.compile(r"(?:题库|刷题|模拟考试|在线测试|答题|真题|押题|背诵|记忆卡|anki|单词|四六级|考研|考公|教资|一建|二建|驾考|计算机二级|软考)", re.I)),
]


def classify_saas_title(title: str) -> str:
    t = str(title or "").strip()
    if not t or _SAAS_EXCLUDE_RE.search(t):
        return ""
    for key, rx in _SAAS_RULES:
        if rx.search(t):
            return key
    return ""
_LEAN_PROJECTION = "lean"
# v3：比货目录补 shelf_time / shop_sales / fans_count / shop_fans
# v4：店粉/店销归一整数（fans_n / shop_sales_n）便于筛选
# v5：店铺粉丝/店销稀疏观测窗增量（设计包42；非日更）
_LEAN_FILE_VER = 5
_LEAN_BUILD_GUARD = threading.Lock()
_LEAN_BUILD_LOCKS: dict[str, threading.Lock] = {}

_LEAN_KEYS = (
    "goods_id",
    "title",
    "sold",
    "price",
    "delta",
    "delta_1d",
    "delta_3d",
    "delta_7d",
    "delta_15d",
    "delta_30d",
    "delta_all",
    "image_url",
    "scene_l1",
    "scene_l2",
    "scene_l3",
    "ops_niche_l1",
    "ops_niche_l2",
    "delivery_type",
    "classify_ver",
    "channel_lane",
    "channel_lane_label",
    "is_virtual",
    "keyword",
    "keyword_category",
    "carry_score",
    "carry_action",
    "actual_gr",
    "a_3d",
    "detail_url",
    "store_name",
    "store_id",
    "shelf_time",
    "shop_sales",
    "fans_count",
    "shop_fans",
    "shop_fans_delta",
    "shop_sales_delta",
    "shop_fans_delta_30d",
    "shop_sales_delta_30d",
    "shop_metrics_span_days",
    "shop_metrics_from",
    "shop_metrics_to",
    "shop_metrics_fresh_days",
    "fit_domestic",
    "fit_pinterest",
    "content_bucket",
    "content_bucket_label",
    "library_age",
    "first_snap",
    "last_snap",
    "active_days_30d",
    "days_tracked",
    "ip_risk",
)


def _boards_latest() -> str:
    for key in ("XHS_CHANNEL_BOARD_LATEST", "XHS_CHANNEL_BOARD_DIR"):
        override = (os.environ.get(key) or "").strip()
        if override and os.path.isdir(override):
            return override
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "channel_boards", "latest")


def _stamp_key(latest: str) -> str:
    marker = os.path.join(latest, "latest.json")
    boot = os.path.join(latest, "board_boot_pointer.json")
    bits = [latest]
    for p in (marker, boot):
        try:
            bits.append(str(os.path.getmtime(p)))
        except OSError:
            bits.append("0")
    return "|".join(bits)


def _shard_paths(latest: str) -> tuple[list[str], int]:
    man_path = os.path.join(latest, "shards", "manifest.json")
    with open(man_path, encoding="utf-8") as f:
        man = json.load(f)
    names = list(man.get("shards") or [])
    per = int(man.get("items_per_shard") or 2500)
    if not names:
        raise FileNotFoundError("manifest.shards 为空")
    return names, per


def _count_n(it: dict[str, Any]) -> tuple[int, int]:
    """店铺粉丝/店销整数下限；与采集 parse_sold_text 同口径。"""
    try:
        from xhs_count_parse import effective_fans, effective_shop_sales

        fans_n = effective_fans(it.get("fans_count"), it.get("shop_fans"))
        sales_n = effective_shop_sales(
            it.get("shop_sales"), it.get("shop_total_sales"), it.get("store_sales")
        )
        return int(fans_n or 0), int(sales_n or 0)
    except Exception:
        try:
            return int(it.get("fans_count") or 0), 0
        except (TypeError, ValueError):
            return 0, 0


def _lean_row(it: dict[str, Any]) -> dict[str, Any]:
    row = {k: it.get(k) for k in _LEAN_KEYS}
    if row.get("sold") is None and it.get("sold_num") is not None:
        row["sold"] = it.get("sold_num")
    if row.get("price") is None and it.get("deal_price") is not None:
        row["price"] = it.get("deal_price")
    fans_n, sales_n = _count_n(it)
    if fans_n > 0:
        row["fans_count"] = fans_n
        row["fans_n"] = fans_n
        row["shop_fans"] = str(fans_n)
    if sales_n > 0:
        row["shop_sales"] = str(sales_n)
        row["shop_sales_n"] = sales_n
    # 目录列读 sum_delta_*；旁路只存 delta_*，此处镜像以免显示变 0（不改 UI）
    for src, alias in (
        ("delta_1d", "sum_delta_1d"),
        ("delta_3d", "sum_delta_3d"),
        ("delta_7d", "sum_delta_7d"),
        ("delta_15d", "sum_delta_15d"),
        ("delta_30d", "sum_delta_30d"),
        ("delta_all", "sum_delta_all"),
    ):
        if row.get(alias) is None and row.get(src) is not None:
            row[alias] = row.get(src)
    try:
        sold = float(row.get("sold") or 0)
        price = float(row.get("price") or 0)
        row["sold_amount"] = round(sold * price, 2)
    except (TypeError, ValueError):
        row["sold_amount"] = 0
    return row


def _parse_shelf_ts(it: dict[str, Any]) -> int:
    raw = str(it.get("shelf_time") or it.get("on_shelf_time") or "").strip()
    if not raw or raw in ("-", "—", "None", "null"):
        return 0
    if raw.isdigit() and len(raw) in (10, 13):
        val = int(raw)
        return val // 1000 if len(raw) == 13 else val
    import re
    from datetime import datetime, timezone

    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", raw)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return 0
    return 0


def _build_index(latest: str) -> dict[str, Any]:
    """只建排序用 scalar，不堆积 lean 行。"""
    names, per = _shard_paths(latest)
    gids: list[str] = []
    titles: list[str] = []
    store_ids: list[str] = []
    l2s: list[str] = []
    l3s: list[str] = []
    ip_risks: list[str] = []
    sold: list[int] = []
    d1: list[int] = []
    d3: list[int] = []
    d7: list[int] = []
    d15: list[int] = []
    d30: list[int] = []
    dall: list[int] = []
    gr: list[float] = []
    a3: list[float] = []
    price: list[float] = []
    fans_n: list[int] = []
    shop_sales_n: list[int] = []
    shop_fans_delta: list[int] = []
    shop_sales_delta: list[int] = []
    shop_fans_delta_30d: list[float] = []
    shop_sales_delta_30d: list[float] = []
    carry: list[float] = []
    days_n: list[int] = []
    shelf_ts: list[int] = []
    saas_types: list[str] = []
    shard_of: list[int] = []
    local_of: list[int] = []
    gid_to_pos: dict[str, int] = {}

    shard_dir = os.path.join(latest, "shards")
    for si, name in enumerate(names):
        path = os.path.join(shard_dir, name)
        with open(path, encoding="utf-8") as f:
            pack = json.load(f)
        items = pack.get("items") if isinstance(pack, dict) else None
        if not isinstance(items, list):
            continue
        for li, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            gid = str(it.get("goods_id") or "").strip()
            if not gid:
                continue
            pos = len(gids)
            gid_to_pos[gid] = pos
            gids.append(gid)
            titles.append(str(it.get("title") or it.get("name") or "")[:80])
            store_ids.append(
                str(it.get("store_id") or it.get("seller_id") or "").strip().lower()[:32]
            )
            l2s.append(str(it.get("scene_l2") or "")[:48])
            l3s.append(str(it.get("scene_l3") or "")[:48])
            ip_risks.append(str(it.get("ip_risk") or "")[:4])
            sold_i = int(it.get("sold") or it.get("sold_num") or 0)
            d1_i = int(it.get("delta_1d") or it.get("delta") or 0)
            d3_i = int(it.get("delta_3d") or it.get("sum_delta_3d") or 0)
            d7_i = int(it.get("delta_7d") or it.get("sum_delta_7d") or 0)
            d15_i = int(it.get("delta_15d") or it.get("sum_delta_15d") or 0)
            d30_i = int(it.get("delta_30d") or it.get("sum_delta_30d") or 0)
            dall_i = int(it.get("delta_all") or it.get("sum_delta_all") or 0)
            try:
                gr_i = float(it.get("actual_gr") or 0)
            except (TypeError, ValueError):
                gr_i = 0.0
            try:
                a3_i = float(it.get("a_3d") or 0)
            except (TypeError, ValueError):
                a3_i = 0.0
            try:
                price_i = float(it.get("price") or it.get("deal_price") or 0)
            except (TypeError, ValueError):
                price_i = 0.0
            try:
                carry_i = float(it.get("carry_score") or 0)
            except (TypeError, ValueError):
                carry_i = 0.0
            try:
                days_i = int(
                    it.get("days_tracked")
                    or it.get("library_age")
                    or it.get("active_days_30d")
                    or 0
                )
            except (TypeError, ValueError):
                days_i = 0
            fn_i, ss_i = _count_n(it)
            try:
                sfd_i = int(it["shop_fans_delta"]) if it.get("shop_fans_delta") is not None else None
            except (TypeError, ValueError):
                sfd_i = None
            try:
                ssd_i = int(it["shop_sales_delta"]) if it.get("shop_sales_delta") is not None else None
            except (TypeError, ValueError):
                ssd_i = None
            try:
                sfd30_i = (
                    float(it["shop_fans_delta_30d"])
                    if it.get("shop_fans_delta_30d") is not None
                    else None
                )
            except (TypeError, ValueError):
                sfd30_i = None
            try:
                ssd30_i = (
                    float(it["shop_sales_delta_30d"])
                    if it.get("shop_sales_delta_30d") is not None
                    else None
                )
            except (TypeError, ValueError):
                ssd30_i = None
            sold.append(sold_i)
            d1.append(d1_i)
            d3.append(d3_i)
            d7.append(d7_i)
            d15.append(d15_i)
            d30.append(d30_i)
            dall.append(dall_i)
            gr.append(gr_i)
            a3.append(a3_i)
            price.append(price_i)
            fans_n.append(fn_i)
            shop_sales_n.append(ss_i)
            shop_fans_delta.append(-(10**18) if sfd_i is None else sfd_i)
            shop_sales_delta.append(-(10**18) if ssd_i is None else ssd_i)
            shop_fans_delta_30d.append(-1e18 if sfd30_i is None else sfd30_i)
            shop_sales_delta_30d.append(-1e18 if ssd30_i is None else ssd30_i)
            carry.append(carry_i)
            days_n.append(days_i)
            shelf_ts.append(_parse_shelf_ts(it))
            saas_types.append(classify_saas_title(str(it.get("title") or it.get("name") or "")))
            shard_of.append(si)
            local_of.append(li)

    n = len(gids)
    order_s7 = sorted(range(n), key=lambda i: (d7[i], dall[i], sold[i]), reverse=True)
    order_s3 = sorted(range(n), key=lambda i: (d3[i], d7[i], sold[i]), reverse=True)
    order_s15 = sorted(range(n), key=lambda i: (d15[i], d7[i], sold[i]), reverse=True)
    order_sold = sorted(range(n), key=lambda i: (sold[i], d7[i]), reverse=True)
    order_amount = sorted(
        range(n), key=lambda i: (sold[i] * price[i], sold[i], d7[i]), reverse=True
    )
    order_s30 = sorted(range(n), key=lambda i: (d30[i], dall[i], sold[i]), reverse=True)
    order_sall = sorted(range(n), key=lambda i: (dall[i], d7[i], sold[i]), reverse=True)
    order_a3 = sorted(range(n), key=lambda i: (a3[i], d7[i], sold[i]), reverse=True)
    order_gr = sorted(range(n), key=lambda i: (gr[i], d7[i], sold[i]), reverse=True)
    order_fans = sorted(range(n), key=lambda i: (fans_n[i], d7[i], sold[i]), reverse=True)
    order_shopsales = sorted(
        range(n), key=lambda i: (shop_sales_n[i], d7[i], sold[i]), reverse=True
    )
    order_shopfansdelta = sorted(
        range(n), key=lambda i: (shop_fans_delta[i], d7[i], sold[i]), reverse=True
    )
    order_shopsalesdelta = sorted(
        range(n), key=lambda i: (shop_sales_delta[i], d7[i], sold[i]), reverse=True
    )
    order_shopfansdelta30 = sorted(
        range(n),
        key=lambda i: (shop_fans_delta_30d[i], shop_fans_delta[i], sold[i]),
        reverse=True,
    )
    order_shopsalesdelta30 = sorted(
        range(n),
        key=lambda i: (shop_sales_delta_30d[i], shop_sales_delta[i], sold[i]),
        reverse=True,
    )

    def _sold_gr(di: int, si: int) -> float:
        prev = si - di
        if di <= 0 or si <= 0 or prev <= 0:
            return -1.0
        return float(di) / float(prev)

    order_gr3 = sorted(
        range(n), key=lambda i: (_sold_gr(d3[i], sold[i]), d3[i]), reverse=True
    )
    order_gr7 = sorted(
        range(n), key=lambda i: (_sold_gr(d7[i], sold[i]), d7[i]), reverse=True
    )
    order_gr15 = sorted(
        range(n), key=lambda i: (_sold_gr(d15[i], sold[i]), d15[i]), reverse=True
    )
    order_da3 = sorted(
        range(n), key=lambda i: (d3[i] * price[i], d3[i]), reverse=True
    )
    order_da7 = sorted(
        range(n), key=lambda i: (d7[i] * price[i], d7[i]), reverse=True
    )
    order_da15 = sorted(
        range(n), key=lambda i: (d15[i] * price[i], d15[i]), reverse=True
    )
    order_fansold = sorted(
        range(n),
        key=lambda i: (
            (sold[i] / fans_n[i]) if fans_n[i] > 0 else 0.0,
            sold[i],
        ),
        reverse=True,
    )
    order_carry = sorted(
        range(n), key=lambda i: (carry[i], d7[i], sold[i]), reverse=True
    )
    order_days = sorted(
        range(n), key=lambda i: (days_n[i], d7[i], sold[i]), reverse=True
    )
    order_shelf = sorted(
        range(n), key=lambda i: (shelf_ts[i], d7[i], sold[i]), reverse=True
    )

    return {
        "ver": _INDEX_VER,
        "names": names,
        "per": per,
        "n": n,
        "gids": gids,
        "titles": titles,
        "store_ids": store_ids,
        "l2s": l2s,
        "l3s": l3s,
        "ip_risks": ip_risks,
        "sold": sold,
        "d1": d1,
        "d3": d3,
        "d7": d7,
        "d15": d15,
        "d30": d30,
        "dall": dall,
        "gr": gr,
        "a3": a3,
        "price": price,
        "fans_n": fans_n,
        "shop_sales_n": shop_sales_n,
        "shop_fans_delta": shop_fans_delta,
        "shop_sales_delta": shop_sales_delta,
        "shop_fans_delta_30d": shop_fans_delta_30d,
        "shop_sales_delta_30d": shop_sales_delta_30d,
        "carry": carry,
        "days_n": days_n,
        "shelf_ts": shelf_ts,
        "saas_types": saas_types,
        "shard_of": shard_of,
        "local_of": local_of,
        "gid_to_pos": gid_to_pos,
        "orders": {
            "s7": order_s7,
            "s3": order_s3,
            "s15": order_s15,
            "s30": order_s30,
            "sall": order_sall,
            "sold": order_sold,
            "amount": order_amount,
            "a3": order_a3,
            "fans": order_fans,
            "shopsales": order_shopsales,
            "shopfansdelta": order_shopfansdelta,
            "shopsalesdelta": order_shopsalesdelta,
            "shopfansdelta30": order_shopfansdelta30,
            "shopsalesdelta30": order_shopsalesdelta30,
            "fansold": order_fansold,
            "gr": order_gr,
            "gr3": order_gr3,
            "gr7": order_gr7,
            "gr15": order_gr15,
            "da3": order_da3,
            "da7": order_da7,
            "da15": order_da15,
            "carry": order_carry,
            "carry_score": order_carry,
            "days": order_days,
            "shelf": order_shelf,
            "last": order_s7,
            "first": order_s7,
            "first_snap": order_s7,
            "vsr": sorted(
                range(n),
                key=lambda i: (d7[i] / max(sold[i], 1), d7[i]),
                reverse=True,
            ),
            # 近3增量占比 = d3÷sold（对齐比货「增量占比」列）
            "vsr3": sorted(
                range(n),
                key=lambda i: (d3[i] / max(sold[i], 1), d3[i]),
                reverse=True,
            ),
            "price": sorted(range(n), key=lambda i: (price[i], sold[i]), reverse=True),
        },
    }


def _index_path(latest: str) -> str:
    return os.path.join(latest, "shards", _INDEX_FILE)


def _try_load_disk_index(latest: str, key: str) -> dict[str, Any] | None:
    import pickle

    path = _index_path(latest)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            blob = pickle.load(f)
        if not isinstance(blob, dict) or blob.get("key") != key:
            return None
        idx = blob.get("index")
        if not isinstance(idx, dict) or int(idx.get("ver") or 0) < _INDEX_VER:
            return None
        if not idx.get("gids") or not idx.get("orders"):
            return None
        # 拒绝旧版带 lean 的大索引；v7 起必须有 l2/l3/ip + gr/a3/d1（信号/每日）
        if idx.get("lean"):
            return None
        if not isinstance(idx.get("l2s"), list) or len(idx["l2s"]) != len(idx["gids"]):
            return None
        if not isinstance(idx.get("l3s"), list) or len(idx["l3s"]) != len(idx["gids"]):
            return None
        if not isinstance(idx.get("ip_risks"), list) or len(idx["ip_risks"]) != len(
            idx["gids"]
        ):
            return None
        n_g = len(idx["gids"])
        for col in ("gr", "a3", "d1"):
            if not isinstance(idx.get(col), list) or len(idx[col]) != n_g:
                return None
        idx["latest"] = latest
        idx["from_disk"] = True
        return idx
    except Exception:
        return None


def _save_disk_index(latest: str, key: str, idx: dict[str, Any]) -> None:
    import pickle

    path = _index_path(latest)
    tmp = path + ".tmp"
    payload = {
        "key": key,
        "index": {k: v for k, v in idx.items() if k not in ("latest",)},
        "saved_at": time.time(),
    }
    try:
        with open(tmp, "wb") as f:
            pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass


def get_index(*, force: bool = False) -> dict[str, Any]:
    latest = _boards_latest()
    key = _stamp_key(latest)
    with _LOCK:
        if (
            not force
            and _CACHE.get("index") is not None
            and _CACHE.get("key") == key
        ):
            return _CACHE["index"]
        if not force:
            disk = _try_load_disk_index(latest, key)
            if disk is not None:
                _CACHE["key"] = key
                _CACHE["built_at"] = time.time()
                _CACHE["index"] = disk
                return disk
        t0 = time.time()
        idx = _build_index(latest)
        idx["latest"] = latest
        idx["built_in_s"] = round(time.time() - t0, 2)
        idx["from_disk"] = False
        _save_disk_index(latest, key, idx)
        _CACHE["key"] = key
        _CACHE["built_at"] = time.time()
        _CACHE["index"] = idx
        _SHARD_LRU.clear()
        _LEAN_LRU.clear()
        _SPARK_LRU.clear()
        _PAGE_LRU.clear()
        _FILTER_ORDER_LRU.clear()
        return idx


def _lru_get(cache: OrderedDict, key: str) -> Any | None:
    with _LRU_LOCK:
        if key not in cache:
            return None
        cache.move_to_end(key)
        return cache[key]


def _lru_put(cache: OrderedDict, key: str, value: Any, *, cap: int | None = None) -> None:
    with _LRU_LOCK:
        if cap is not None:
            limit = cap
        elif cache is _PAGE_LRU:
            limit = _PAGE_LRU_CAP
        elif cache is _SPARK_LRU:
            limit = _SPARK_LRU_CAP
        elif cache is _FILTER_ORDER_LRU:
            limit = _FILTER_ORDER_CAP
        elif cache is _LEAN_LRU:
            limit = _LEAN_LRU_CAP
        else:
            limit = _LRU_CAP
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _lean_shard_name(items_name: str) -> str:
    name = str(items_name or "")
    if name.startswith("items_"):
        return "lean_" + name[len("items_") :]
    return "lean_" + name


def _lean_shard_path(latest: str, items_name: str) -> str:
    return os.path.join(latest, "shards", _lean_shard_name(items_name))


def _lean_sidecar_current(lean_path: str, items_path: str) -> bool:
    """mtime 新且 lean 文件头 ver==_LEAN_FILE_VER 才算可用（避免全量 parse）。"""
    if not os.path.isfile(lean_path):
        return False
    try:
        if os.path.isfile(items_path) and os.path.getmtime(lean_path) < os.path.getmtime(
            items_path
        ):
            return False
    except OSError:
        return False
    try:
        with open(lean_path, encoding="utf-8") as f:
            head = f.read(220)
        marker = f'"ver":{_LEAN_FILE_VER}'
        marker_sp = f'"ver": {_LEAN_FILE_VER}'
        return marker in head or marker_sp in head
    except OSError:
        return False


def _shard_build_lock(key: str) -> threading.Lock:
    with _LEAN_BUILD_GUARD:
        lock = _LEAN_BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LEAN_BUILD_LOCKS[key] = lock
        return lock


def _write_lean_shard(latest: str, items_name: str, lean_items: list[dict[str, Any]]) -> str:
    path = _lean_shard_path(latest, items_name)
    tmp = path + ".tmp"
    payload = {
        "ok": True,
        "ver": _LEAN_FILE_VER,
        "projection": _LEAN_PROJECTION,
        "source": items_name,
        "n": len(lean_items),
        "items": lean_items,
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    return path


def _build_lean_shard_from_items(latest: str, items_name: str) -> list[dict[str, Any]]:
    """从肥 items 抽 lean 旁路；一次只持一个分片，适配小机。"""
    items_path = os.path.join(latest, "shards", items_name)
    if not os.path.isfile(items_path):
        return []
    with open(items_path, encoding="utf-8") as f:
        pack = json.load(f)
    raw = pack.get("items") if isinstance(pack, dict) else None
    if not isinstance(raw, list):
        return []
    lean_items = [_lean_row(it) if isinstance(it, dict) else {} for it in raw]
    try:
        _write_lean_shard(latest, items_name, lean_items)
    except OSError:
        pass
    return lean_items


def ensure_lean_sidecars(
    *, latest: str | None = None, limit: int = 0
) -> dict[str, Any]:
    """为 items_*.json 生成 lean_*.json 旁路（缺则建；items 更新则重建）。"""
    root = latest or _boards_latest()
    names, _per = _shard_paths(root)
    built = 0
    skipped = 0
    errors = 0
    bytes_in = 0
    bytes_out = 0
    cap = int(limit or 0)
    for i, name in enumerate(names):
        if cap > 0 and i >= cap:
            break
        items_path = os.path.join(root, "shards", name)
        lean_path = _lean_shard_path(root, name)
        try:
            bytes_in += os.path.getsize(items_path)
        except OSError:
            errors += 1
            continue
        if _lean_sidecar_current(lean_path, items_path):
            skipped += 1
            try:
                bytes_out += os.path.getsize(lean_path)
            except OSError:
                pass
            continue
        lock = _shard_build_lock(f"{root}::{name}")
        with lock:
            # 双检：别的线程可能刚写完
            if _lean_sidecar_current(lean_path, items_path):
                skipped += 1
                continue
            lean_items = _build_lean_shard_from_items(root, name)
            if lean_items:
                built += 1
                try:
                    bytes_out += os.path.getsize(lean_path)
                except OSError:
                    pass
            else:
                errors += 1
    return {
        "ok": True,
        "latest": root,
        "shards": len(names),
        "built": built,
        "skipped": skipped,
        "errors": errors,
        "bytes_in": bytes_in,
        "bytes_out": bytes_out,
        "lean_file_ver": _LEAN_FILE_VER,
    }


def _match_signal(idx: dict[str, Any], i: int, signal: str) -> bool:
    """与前端 matchSignalPreset 同口径（burst/accel/climb）。"""
    if not signal:
        return True
    d3 = idx.get("d3") or []
    d7 = idx.get("d7") or []
    d15 = idx.get("d15") or []
    grs = idx.get("gr") or []
    a3s = idx.get("a3") or []
    d3v = int(d3[i] or 0) if i < len(d3) else 0
    d7v = int(d7[i] or 0) if i < len(d7) else 0
    d15v = int(d15[i] or 0) if i < len(d15) else 0
    gr = float(grs[i] or 0) if i < len(grs) else 0.0
    a3 = float(a3s[i] or 0) if i < len(a3s) else 0.0
    if signal == "burst":
        burst_base = d3v >= 8 if d3v > 0 else d7v >= 10
        if gr > 0:
            return burst_base and gr >= 5
        return burst_base
    if signal == "accel":
        if a3 != 0:
            return a3 > 0
        return d7v >= 20
    if signal == "climb":
        climb_base = d15v >= 15 if d15v > 0 else d7v >= 5
        if gr > 0:
            return gr >= 3 and climb_base
        return climb_base
    return True


def _coerce_sort_key_dir(raw: str) -> tuple[str, str]:
    """把 sort= 收成 (orders键, asc|desc)。

    实锤：旧实现 orders.get(sort)||orders.get('s7')；前端若传 s3:desc / amount:asc
    会整段 miss，全员掉进 s7 →「只有近7对 / 升降无效 / 销售额乱」。
    裸键 s3/amount/sold 与带 :desc/:asc 都要认。
    """
    text = (raw or "s7").strip().lower() or "s7"
    if ":" in text:
        key_raw, dir_raw = text.split(":", 1)
        direction = (
            "asc"
            if str(dir_raw).strip().lower() in ("asc", "ascending", "up", "1")
            else "desc"
        )
        key = (key_raw or "s7").strip() or "s7"
    else:
        key, direction = text, "desc"
    if key in ("sold_amount", "amount"):
        key = "amount"
    elif key in ("sold_num", "sold"):
        key = "sold"
    elif key in ("sum_delta_3d", "delta3", "dailysold3"):
        key = "s3"
    elif key in ("sum_delta_7d", "delta7", "dailysold7", "delta"):
        key = "s7"
    elif key in ("sum_delta_15d", "delta15", "dailysold15"):
        key = "s15"
    elif key in ("sum_delta_30d", "delta30", "dailysold30"):
        key = "s30"
    elif key in ("sum_delta_all", "delta_all", "sall"):
        key = "sall"
    elif key in ("a_3d", "a3"):
        key = "a3"
    elif key in ("actual_gr", "gr"):
        key = "gr"
    elif key in ("carry_score", "carry"):
        key = "carry"
    elif key in ("deal_price", "price"):
        key = "price"
    elif key in ("fans", "fans_count", "fans_n"):
        key = "fans"
    elif key in ("shopsales", "shop_sales", "shop_sales_n", "shopsales"):
        key = "shopsales"
    elif key in ("shopfansdelta", "shop_fans_delta", "shopfansdelta"):
        key = "shopfansdelta"
    elif key in ("shopsalesdelta", "shop_sales_delta", "shopsalesdelta"):
        key = "shopsalesdelta"
    elif key in ("shopfansdelta30", "shop_fans_delta_30d"):
        key = "shopfansdelta30"
    elif key in ("shopsalesdelta30", "shop_sales_delta_30d"):
        key = "shopsalesdelta30"
    elif key in ("fansold", "fans_sold", "fanssold"):
        key = "fansold"
    elif key in ("gr3", "soldgr3", "amountgr3"):
        key = "gr3"
    elif key in ("gr7", "soldgr7", "amountgr7"):
        key = "gr7"
    elif key in ("gr15", "soldgr15", "amountgr15"):
        key = "gr15"
    elif key in ("da3", "dailyamount3"):
        key = "da3"
    elif key in ("da7", "dailyamount7"):
        key = "da7"
    elif key in ("da15", "dailyamount15"):
        key = "da15"
    elif key in ("days", "days_tracked"):
        key = "days"
    elif key in ("shelf", "shelf_time", "on_shelf_time"):
        key = "shelf"
    elif key in ("vsr3", "actualvsr", "actual_vsr"):
        key = "vsr3"
    return key, direction


def _filtered_order(
    idx: dict[str, Any],
    *,
    sort: str,
    q: str,
    scene_l2: str,
    scene_l3: str = "",
    store_id: str = "",
    min_delta7: int,
    only_low_ip: bool = False,
    signal: str = "",
    daily_only: bool = False,
    min_sold: int | None = None,
    max_sold: int | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_gr: float | None = None,
    min_a3: float | None = None,
    min_fans: int | None = None,
    max_fans: int | None = None,
    min_shop_sales: int | None = None,
    max_shop_sales: int | None = None,
    saas_type: str = "",
) -> list[int]:
    """有筛时缓存候选序；无筛直接返回 orders 引用（禁止 list 全拷）。"""
    orders = idx.get("orders") or {}
    sort, direction = _coerce_sort_key_dir(sort)
    base = orders.get(sort) or orders.get("s7") or []
    scene_l3 = (scene_l3 or "").strip()
    store_id = str(store_id or "").strip().lower()
    signal = (signal or "").strip().lower()
    if signal not in ("burst", "accel", "climb"):
        signal = ""
    saas_type = (saas_type or "").strip().lower()
    if saas_type not in ("all", *SAAS_LABELS.keys()):
        saas_type = ""
    if (
        not q
        and not scene_l2
        and not scene_l3
        and not store_id
        and min_delta7 <= 0
        and not only_low_ip
        and not signal
        and not daily_only
        and not saas_type
        and min_sold is None
        and max_sold is None
        and min_price is None
        and max_price is None
        and min_gr is None
        and min_a3 is None
        and min_fans is None
        and max_fans is None
        and min_shop_sales is None
        and max_shop_sales is None
    ):
        # 升序必须拷贝再反转，禁止 reverse 污染全库 orders 引用
        if direction == "asc":
            return list(reversed(base))
        return base
    fkey = (
        f"{sort}:{direction}|q={q}|l2={scene_l2}|l3={scene_l3}|sid={store_id}|md7={min_delta7}"
        f"|sold={min_sold}-{max_sold}|price={min_price}-{max_price}"
        f"|gr={min_gr}|a3={min_a3}"
        f"|fans={min_fans}-{max_fans}|ss={min_shop_sales}-{max_shop_sales}"
        f"|ip={'low' if only_low_ip else ''}|sig={signal}|day={'1' if daily_only else ''}"
        f"|saas={saas_type}"
    )
    hit = _lru_get(_FILTER_ORDER_LRU, fkey)
    if hit is not None:
        return hit
    order: list[int] = []
    titles = idx.get("titles") or []
    gids = idx.get("gids") or []
    store_ids = idx.get("store_ids") or []
    l2s = idx.get("l2s") or []
    l3s = idx.get("l3s") or []
    d1 = idx.get("d1") or []
    d3 = idx.get("d3") or []
    d7 = idx.get("d7") or []
    solds = idx.get("sold") or []
    prices = idx.get("price") or []
    grs = idx.get("gr") or []
    a3s = idx.get("a3") or []
    fans_arr = idx.get("fans_n") or []
    shop_sales_arr = idx.get("shop_sales_n") or []
    ips = idx.get("ip_risks") or []
    saas_arr = idx.get("saas_types") or []
    none_keys = ("(未划分)", "未划分", "_none", "unclassified")
    none_l3 = ("(未标L3)", "未标L3", "_none_l3", "未细分")
    low_ip = ("L0", "L1")
    for i in base:
        if store_id:
            sid_i = store_ids[i] if i < len(store_ids) else ""
            if sid_i != store_id:
                continue
        if q:
            if q not in (titles[i] if i < len(titles) else "").lower() and q not in (
                gids[i] if i < len(gids) else ""
            ).lower():
                continue
        if scene_l2:
            l2 = (l2s[i] if i < len(l2s) else "") or ""
            if scene_l2 in none_keys:
                if l2.strip():
                    continue
            elif l2 != scene_l2:
                continue
        if scene_l3:
            l3 = (l3s[i] if i < len(l3s) else "") or ""
            if scene_l3 in none_l3:
                if l3.strip():
                    continue
            elif l3 != scene_l3:
                continue
        if min_delta7 > 0:
            if i >= len(d7) or int(d7[i] or 0) < min_delta7:
                continue
        if min_sold is not None or max_sold is not None:
            sv = int(solds[i] or 0) if i < len(solds) else 0
            if min_sold is not None and sv < min_sold:
                continue
            if max_sold is not None and sv > max_sold:
                continue
        if min_price is not None or max_price is not None:
            try:
                pv = float(prices[i] or 0) if i < len(prices) else 0.0
            except (TypeError, ValueError):
                pv = 0.0
            if min_price is not None and pv < min_price:
                continue
            if max_price is not None and pv > max_price:
                continue
        if min_gr is not None and min_gr > 0:
            try:
                grv = float(grs[i] or 0) if i < len(grs) else 0.0
            except (TypeError, ValueError):
                grv = 0.0
            if grv < min_gr:
                continue
        if min_a3 is not None:
            try:
                a3v = float(a3s[i] or 0) if i < len(a3s) else 0.0
            except (TypeError, ValueError):
                a3v = 0.0
            if a3v < min_a3:
                continue
        if min_fans is not None or max_fans is not None:
            fv = int(fans_arr[i] or 0) if i < len(fans_arr) else 0
            if min_fans is not None and fv < min_fans:
                continue
            if max_fans is not None and fv > max_fans:
                continue
        if min_shop_sales is not None or max_shop_sales is not None:
            ssv = int(shop_sales_arr[i] or 0) if i < len(shop_sales_arr) else 0
            if min_shop_sales is not None and ssv < min_shop_sales:
                continue
            if max_shop_sales is not None and ssv > max_shop_sales:
                continue
        if only_low_ip:
            ip = (ips[i] if i < len(ips) else "") or ""
            if ip not in low_ip:
                continue
        if daily_only:
            d1v = int(d1[i] or 0) if i < len(d1) else 0
            d3v = int(d3[i] or 0) if i < len(d3) else 0
            d7v = int(d7[i] or 0) if i < len(d7) else 0
            if not (d7v > 0 or d1v > 0 or d3v > 0):
                continue
        if signal and not _match_signal(idx, i, signal):
            continue
        if saas_type:
            st_val = (saas_arr[i] if i < len(saas_arr) else "") or ""
            if saas_type == "all":
                if not st_val:
                    continue
            elif st_val != saas_type:
                continue
        order.append(i)
    if direction == "asc":
        order.reverse()
    _lru_put(_FILTER_ORDER_LRU, fkey, order)
    return order


def _board_stamp(latest: str) -> str:
    """同代指纹：给前端拒混代用。"""
    return _stamp_key(latest)


def _load_items_shard(latest: str, name: str) -> list[dict[str, Any]]:
    """肥 items（仅旁路缺失时回退）；列表主路径请用 _load_lean_shard。"""
    cache_key = f"{latest}::{name}"
    hit = _lru_get(_SHARD_LRU, cache_key)
    if hit is not None:
        return hit
    path = os.path.join(latest, "shards", name)
    if not os.path.isfile(path):
        _lru_put(_SHARD_LRU, cache_key, [])
        return []
    with open(path, encoding="utf-8") as f:
        pack = json.load(f)
    items = pack.get("items") if isinstance(pack, dict) else None
    out = items if isinstance(items, list) else []
    _lru_put(_SHARD_LRU, cache_key, out)
    return out


def _load_lean_shard(latest: str, items_name: str) -> list[dict[str, Any]]:
    """列表 hydrate：只读 lean 旁路；缺失则现场从肥 items 抽出并落盘。"""
    lean_name = _lean_shard_name(items_name)
    cache_key = f"{latest}::lean::{lean_name}"
    hit = _lru_get(_LEAN_LRU, cache_key)
    if hit is not None:
        return hit

    lean_path = _lean_shard_path(latest, items_name)
    items_path = os.path.join(latest, "shards", items_name)
    use_file = _lean_sidecar_current(lean_path, items_path)

    out: list[dict[str, Any]] = []
    if use_file:
        try:
            with open(lean_path, encoding="utf-8") as f:
                pack = json.load(f)
            items = pack.get("items") if isinstance(pack, dict) else None
            if isinstance(items, list):
                out = items
        except Exception:
            out = []

    if not out:
        lock = _shard_build_lock(cache_key)
        with lock:
            hit2 = _lru_get(_LEAN_LRU, cache_key)
            if hit2 is not None:
                return hit2
            # 再读一次旁路，避免并发双建
            if _lean_sidecar_current(lean_path, items_path):
                try:
                    with open(lean_path, encoding="utf-8") as f:
                        pack = json.load(f)
                    items = pack.get("items") if isinstance(pack, dict) else None
                    if isinstance(items, list) and items:
                        out = items
                except Exception:
                    out = []
            if not out:
                out = _build_lean_shard_from_items(latest, items_name)

    _lru_put(_LEAN_LRU, cache_key, out)
    return out


def _rows_for_positions(idx: dict[str, Any], page_pos: list[int]) -> list[dict[str, Any]]:
    """按排序位取行：只 hydrate lean 旁路（id/pos→薄行），禁止灌肥 items JSON。"""
    latest = idx["latest"]
    names = idx["names"]
    shard_of = idx["shard_of"]
    local_of = idx["local_of"]
    n = int(idx.get("n") or 0)
    by_shard: dict[int, list[tuple[int, int]]] = {}
    for out_i, pos in enumerate(page_pos):
        if not (0 <= pos < n):
            continue
        si = int(shard_of[pos])
        by_shard.setdefault(si, []).append((out_i, int(local_of[pos])))
    slots: list[dict[str, Any] | None] = [None] * len(page_pos)
    shard_ids = list(by_shard.keys())
    loaded: dict[int, list[dict[str, Any]]] = {}
    if len(shard_ids) <= 1:
        for si in shard_ids:
            loaded[si] = _load_lean_shard(latest, names[si])
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        workers = min(_SHARD_LOAD_WORKERS, len(shard_ids))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(_load_lean_shard, latest, names[si]): si for si in shard_ids
            }
            for fut in as_completed(futs):
                si = futs[fut]
                try:
                    loaded[si] = fut.result()
                except Exception:
                    loaded[si] = []
    for si, pairs in by_shard.items():
        items = loaded.get(si) or []
        for out_i, li in pairs:
            if 0 <= li < len(items) and isinstance(items[li], dict):
                # 旁路已是 lean；缺 sold_amount 时补算
                row = items[li]
                if "sold_amount" not in row:
                    row = _lean_row(row)
                slots[out_i] = row
    return [r for r in slots if r is not None]


def _load_spark_series(latest: str, name: str) -> dict[str, Any]:
    spark_name = str(name).replace("items_", "sparks_", 1)
    cache_key = f"{latest}::{spark_name}"
    hit = _lru_get(_SPARK_LRU, cache_key)
    if hit is not None:
        return hit
    path = os.path.join(latest, "shards", spark_name)
    if not os.path.isfile(path):
        _lru_put(_SPARK_LRU, cache_key, {})
        return {}
    with open(path, encoding="utf-8") as f:
        pack = json.load(f)
    series = pack.get("series") if isinstance(pack, dict) else None
    out = series if isinstance(series, dict) else {}
    _lru_put(_SPARK_LRU, cache_key, out)
    return out


def _compact_spark(sp: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in ("axis_30d", "spark_labels", "spark_sold_14d", "spark_hit_14d", "spark_14d"):
        v = sp.get(k)
        if v is not None:
            out[k] = v
    return out


def _opt_int(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return n


def _opt_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n < 0:
        return None
    return n


def query_goods_ledger(
    *,
    q: str = "",
    sort: str = "s7",
    limit: int = 50,
    offset: int = 0,
    replica: str = "all",
    with_sparks: bool = False,
    # 小 ECS（MemoryMax≈1G）默认禁止邻页预热：每次 /goods 起线程易顶满 → 首屏转圈/翻页空
    warm_neighbors: bool = False,
    scene_l2: str = "",
    scene_l3: str = "",
    store_id: str = "",
    min_delta7: int = 0,
    fields: str = "lean",
    only_low_ip: bool = False,
    signal: str = "",
    daily_only: bool = False,
    min_sold: int | None = None,
    max_sold: int | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_gr: float | None = None,
    min_a3: float | None = None,
    min_fans: int | None = None,
    max_fans: int | None = None,
    min_shop_sales: int | None = None,
    max_shop_sales: int | None = None,
    saas_type: str = "",
    include_saas: bool = False,
) -> dict[str, Any]:
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    sort_key, sort_dir = _coerce_sort_key_dir(sort)
    # 带方向传给 _filtered_order（内部再 coerce 一次也幂等）
    sort = f"{sort_key}:{sort_dir}"
    q = (q or "").strip().lower()
    scene_l2 = (scene_l2 or "").strip()
    scene_l3 = (scene_l3 or "").strip()
    store_id = str(store_id or "").strip().lower()
    signal = (signal or "").strip().lower()
    if signal not in ("burst", "accel", "climb"):
        signal = ""
    try:
        min_delta7 = max(0, int(min_delta7 or 0))
    except (TypeError, ValueError):
        min_delta7 = 0
    min_sold = _opt_int(min_sold)
    max_sold = _opt_int(max_sold)
    min_price = _opt_float(min_price)
    max_price = _opt_float(max_price)
    min_gr = _opt_float(min_gr)
    min_a3 = _opt_float(min_a3)
    min_fans = _opt_int(min_fans)
    max_fans = _opt_int(max_fans)
    min_shop_sales = _opt_int(min_shop_sales)
    max_shop_sales = _opt_int(max_shop_sales)
    # 增速阈值 0 视为未设；加速度允许 0（筛掉负加速）
    if min_gr is not None and min_gr <= 0:
        min_gr = None
    only_low_ip = bool(only_low_ip)
    daily_only = bool(daily_only)
    include_saas = bool(include_saas)
    saas_type = (saas_type or "").strip().lower() if include_saas else ""
    if saas_type not in ("all", *SAAS_LABELS.keys()):
        saas_type = ""
    replica = (replica or "all").strip().lower() or "all"
    # 列表恒 lean；fields 仅作契约标记（禁回肥字段）
    fields = (fields or "lean").strip().lower() or "lean"
    if fields not in ("lean", "list", "minimal"):
        fields = "lean"
    cache_key = (
        f"{sort}|{limit}|{offset}|{q}|{replica}|l2={scene_l2}|l3={scene_l3}|sid={store_id}"
        f"|md7={min_delta7}|sold={min_sold}-{max_sold}|price={min_price}-{max_price}"
        f"|gr={min_gr}|a3={min_a3}"
        f"|fans={min_fans}-{max_fans}|ss={min_shop_sales}-{max_shop_sales}"
        f"|ip={'low' if only_low_ip else ''}"
        f"|sig={signal}|day={'1' if daily_only else ''}"
        f"|saas={saas_type}|sv={'1' if include_saas else '0'}"
        f"|sp={1 if with_sparks else 0}|f={fields}"
    )
    hit = _lru_get(_PAGE_LRU, cache_key)
    if hit is not None:
        return hit

    idx = get_index()
    order = _filtered_order(
        idx,
        sort=sort,
        q=q,
        scene_l2=scene_l2,
        scene_l3=scene_l3,
        store_id=store_id,
        min_delta7=min_delta7,
        only_low_ip=only_low_ip,
        signal=signal,
        daily_only=daily_only,
        min_sold=min_sold,
        max_sold=max_sold,
        min_price=min_price,
        max_price=max_price,
        min_gr=min_gr,
        min_a3=min_a3,
        min_fans=min_fans,
        max_fans=max_fans,
        min_shop_sales=min_shop_sales,
        max_shop_sales=max_shop_sales,
        saas_type=saas_type,
    )
    total = len(order)
    page_pos = order[offset : offset + limit]
    # 邻页 cursor 提示（顺序翻用；页码跳转仍走 offset）
    next_offset = offset + limit if (offset + limit) < total else None
    prev_offset = offset - limit if offset > 0 else None
    if prev_offset is not None and prev_offset < 0:
        prev_offset = 0

    out_items = _rows_for_positions(idx, list(page_pos))
    if include_saas and out_items:
        saas_arr = idx.get("saas_types") or []
        for row_i, pos in enumerate(page_pos):
            if row_i >= len(out_items):
                break
            st_val = saas_arr[pos] if 0 <= pos < len(saas_arr) else ""
            if st_val:
                out_items[row_i]["saas_type"] = st_val
                out_items[row_i]["saas_label"] = SAAS_LABELS.get(st_val, st_val)
    series: dict[str, Any] = {}
    if with_sparks and out_items:
        latest = idx["latest"]
        names = idx["names"]
        shard_of = idx["shard_of"]
        gids_all = idx["gids"]
        by_shard: dict[int, list[tuple[int, str]]] = {}
        for row_i, pos in enumerate(page_pos):
            if row_i >= len(out_items):
                break
            if not (0 <= pos < len(gids_all)):
                continue
            gid = str(gids_all[pos])
            si = int(shard_of[pos])
            by_shard.setdefault(si, []).append((row_i, gid))
        for si, pairs in by_shard.items():
            pack = _load_spark_series(latest, names[si])
            for row_i, gid in pairs:
                sp = pack.get(gid)
                if not isinstance(sp, dict):
                    continue
                compact = _compact_spark(sp)
                if not compact:
                    continue
                series[gid] = compact
                out_items[row_i].update(compact)

    payload = {
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "next_offset": next_offset,
        "prev_offset": prev_offset,
        "mode": "",
        "replica": replica,
        "sort": sort,
        "q": q,
        "scene_l2": scene_l2,
        "scene_l3": scene_l3,
        "min_delta7": min_delta7,
        "min_sold": min_sold,
        "max_sold": max_sold,
        "min_price": min_price,
        "max_price": max_price,
        "min_gr": min_gr,
        "min_a3": min_a3,
        "only_low_ip": only_low_ip,
        "signal": signal,
        "daily_only": daily_only,
        "fields": _LEAN_PROJECTION,
        "projection": _LEAN_PROJECTION,
        "source": "channel_board_shards_ptr",
        "board_stamp": _board_stamp(str(idx.get("latest") or "")),
        "index_n": idx.get("n"),
        "index_built_in_s": idx.get("built_in_s"),
        "index_from_disk": bool(idx.get("from_disk")),
        "index_ver": _INDEX_VER,
        "items": out_items,
        "series": series if with_sparks else {},
        "sparks_inline": bool(with_sparks),
    }
    _lru_put(_PAGE_LRU, cache_key, payload)

    # 空闲预热邻页（±1）：含筛条件；填 PAGE_LRU + shard LRU
    if warm_neighbors and not with_sparks:
        def _bg() -> None:
            try:
                warm_page_neighbors(
                    sort=sort,
                    limit=limit,
                    offset=offset,
                    pages=1,
                    q=q,
                    scene_l2=scene_l2,
                    scene_l3=scene_l3,
                    min_delta7=min_delta7,
                    only_low_ip=only_low_ip,
                    signal=signal,
                    daily_only=daily_only,
                )
            except Exception:
                pass

        threading.Thread(
            target=_bg, name="ledger-warm-nb", daemon=True
        ).start()
    return payload


def goods_spark_ledger(*, ids: list[str], days: int = 120) -> dict[str, Any]:
    want = [str(x or "").strip() for x in (ids or []) if str(x or "").strip()]
    want = want[:80]
    days = max(14, min(int(days or 120), 120))
    if not want:
        return {"ok": True, "series": {}, "days": days, "n_ids": 0, "n_hit": 0}
    idx = get_index()
    latest = idx["latest"]
    names = idx["names"]
    gid_to_pos = idx["gid_to_pos"]
    by_shard: dict[int, list[str]] = {}
    for gid in want:
        pos = gid_to_pos.get(gid)
        if pos is None:
            continue
        si = int(idx["shard_of"][pos])
        by_shard.setdefault(si, []).append(gid)
    series: dict[str, Any] = {}
    for si, gids in by_shard.items():
        pack = _load_spark_series(latest, names[si])
        for gid in gids:
            sp = pack.get(gid)
            if isinstance(sp, dict):
                series[gid] = _compact_spark(sp) or sp
    return {
        "ok": True,
        "series": series,
        "days": days,
        "n_ids": len(want),
        "n_hit": len(series),
        "source": "channel_board_sparks",
    }


def seed_watch_snaps_payload(goods_ids: list[str]) -> list[dict[str, Any]]:
    """从比货底库 sparks_ 分片抽取历史快照（axis_30d），供加入监控时立即带出历史数据。"""
    want = [str(g or "").strip() for g in (goods_ids or []) if len(str(g or "").strip()) == 24]
    if not want:
        return []
    idx = get_index()
    latest = idx["latest"]
    names = idx["names"]
    gid_to_pos = idx["gid_to_pos"]
    prices = idx.get("price") or []
    by_shard: dict[int, list[tuple[str, float]]] = {}
    for gid in want:
        pos = gid_to_pos.get(gid)
        if pos is None:
            continue
        si = int(idx["shard_of"][pos])
        pr = float(prices[pos] or 0) if pos < len(prices) else 0.0
        by_shard.setdefault(si, []).append((gid, pr))
    rows: list[dict[str, Any]] = []
    for si, pairs in by_shard.items():
        pack = _load_spark_series(latest, names[si])
        for gid, pr in pairs:
            sp = pack.get(gid)
            if not isinstance(sp, dict):
                continue
            axis = sp.get("axis_30d")
            if not isinstance(axis, list):
                continue
            for pt in axis:
                if not isinstance(pt, dict):
                    continue
                day = str(pt.get("d") or "")[:10]
                if len(day) < 8:
                    continue
                rows.append(
                    {
                        "goods_id": gid,
                        "snap_date": day,
                        "sold_num": int(pt.get("sold") or 0),
                        "delta_1d": int(pt.get("delta") or 0),
                        "price": pr,
                        "fetch_status": "board_seed",
                    }
                )
    return rows


def warm_index(*, force: bool = False, ensure_lean: bool = True) -> dict[str, Any]:
    """默认 force=False：优先读磁盘索引；并可补齐 lean 旁路。"""
    idx = get_index(force=bool(force))
    lean_info: dict[str, Any] | None = None
    if ensure_lean:
        try:
            lean_info = ensure_lean_sidecars(latest=str(idx.get("latest") or ""))
        except Exception as e:
            lean_info = {"ok": False, "error": str(e)}
    return {
        "ok": True,
        "n": idx.get("n"),
        "built_in_s": idx.get("built_in_s"),
        "from_disk": bool(idx.get("from_disk")),
        "shards": len(idx.get("names") or []),
        "ver": idx.get("ver"),
        "lean_file_ver": _LEAN_FILE_VER,
        "index_file": _index_path(idx.get("latest") or _boards_latest()),
        "lean": lean_info,
    }


def warm_page_neighbors(
    *,
    sort: str = "s7",
    limit: int = 20,
    offset: int = 0,
    pages: int = 2,
    q: str = "",
    scene_l2: str = "",
    scene_l3: str = "",
    min_delta7: int = 0,
    only_low_ip: bool = False,
    signal: str = "",
    daily_only: bool = False,
) -> dict[str, Any]:
    """预热当前页 ±N 的页缓存与涉及 shard（不进浏览器；运维/首屏后调用）。"""
    sort = (sort or "s7").strip().lower() or "s7"
    limit = max(1, min(int(limit or 20), 200))
    offset = max(0, int(offset or 0))
    pages = max(0, min(int(pages or 2), 3))
    warmed = []
    for delta in range(-pages, pages + 1):
        off = offset + delta * limit
        if off < 0:
            continue
        payload = query_goods_ledger(
            q=q or "",
            sort=sort,
            limit=limit,
            offset=off,
            replica="all",
            with_sparks=False,
            warm_neighbors=False,
            scene_l2=scene_l2 or "",
            scene_l3=scene_l3 or "",
            min_delta7=int(min_delta7 or 0),
            fields="lean",
            only_low_ip=bool(only_low_ip),
            signal=signal or "",
            daily_only=bool(daily_only),
        )
        warmed.append(
            {
                "offset": off,
                "n": len(payload.get("items") or []),
                "total": payload.get("total"),
            }
        )
    return {
        "ok": True,
        "sort": sort,
        "limit": limit,
        "center_offset": offset,
        "warmed": warmed,
        "shard_lru": len(_SHARD_LRU),
        "page_lru": len(_PAGE_LRU),
    }
