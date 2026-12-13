# -*- coding: utf-8 -*-
"""云端任务台短名单（比货勾选 → 按登录身份落盘，可写）。

本机 8765 用 crawl_data/workbench_shortlist；云端按 ops / member_{id} 分文件。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _root() -> str:
    from cloud_deploy.cloud_api.config import get_settings

    return os.path.join(get_settings().xhs_data_dir, "channel_boards", "workbench_shortlist")


def _safe_key(key: str) -> str:
    k = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(key or "").strip())[:80]
    return k or "anon"


def _path(owner_key: str) -> str:
    return os.path.join(_root(), f"{_safe_key(owner_key)}.json")


def _empty() -> dict[str, Any]:
    return {"version": 1, "updated_at": _now(), "items": {}}


def _load(owner_key: str) -> dict[str, Any]:
    path = _path(owner_key)
    if not os.path.isfile(path):
        return _empty()
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return _empty()
        if not isinstance(raw.get("items"), dict):
            raw["items"] = {}
        return raw
    except Exception:
        return _empty()


def _save(owner_key: str, store: dict[str, Any]) -> None:
    os.makedirs(_root(), exist_ok=True)
    store["updated_at"] = _now()
    path = _path(owner_key)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def list_shortlist(owner_key: str) -> dict[str, Any]:
    store = _load(owner_key)
    items: list[dict[str, Any]] = []
    for gid, row in (store.get("items") or {}).items():
        if not isinstance(row, dict):
            continue
        items.append(
            {
                "goods_id": gid,
                "title": row.get("title") or "",
                "image_url": row.get("image_url") or row.get("cover") or "",
                "cover": row.get("cover") or row.get("image_url") or "",
                "scene_l2": row.get("scene_l2") or "",
                "scene_l3": row.get("scene_l3") or "",
                "sum_delta_7d": row.get("sum_delta_7d"),
                "sold_num": row.get("sold_num"),
                "added_at": row.get("added_at") or "",
                "note": row.get("note") or "",
                "source": row.get("source") or "board",
            }
        )
    items.sort(key=lambda x: str(x.get("added_at") or ""), reverse=True)
    n = len(items)
    return {
        "ok": True,
        "count": n,
        "total": n,
        "offset": 0,
        "limit": n or 20,
        "page": 1,
        "pages": 1,
        "items": items,
        "owner": _safe_key(owner_key),
        "updated_at": store.get("updated_at"),
    }


def add_items(owner_key: str, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    store = _load(owner_key)
    items = store.setdefault("items", {})
    added = 0
    updated = 0
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("goods_id") or "").strip()
        if not gid:
            continue
        prev = items.get(gid) if isinstance(items.get(gid), dict) else None
        title = str(raw.get("title") or (prev or {}).get("title") or "").strip()
        image = str(
            raw.get("image_url")
            or raw.get("cover")
            or (prev or {}).get("image_url")
            or (prev or {}).get("cover")
            or ""
        ).strip()
        row = {
            "goods_id": gid,
            "title": title,
            "image_url": image,
            "cover": image,
            "scene_l2": str(raw.get("scene_l2") or (prev or {}).get("scene_l2") or ""),
            "scene_l3": str(raw.get("scene_l3") or (prev or {}).get("scene_l3") or ""),
            "sum_delta_7d": raw.get("sum_delta_7d")
            if raw.get("sum_delta_7d") is not None
            else (prev or {}).get("sum_delta_7d"),
            "sold_num": raw.get("sold_num")
            if raw.get("sold_num") is not None
            else (prev or {}).get("sold_num"),
            "note": str(raw.get("note") or (prev or {}).get("note") or ""),
            "source": str(raw.get("source") or (prev or {}).get("source") or "board"),
            "added_at": (prev or {}).get("added_at") or _now(),
            "updated_at": _now(),
        }
        if prev:
            updated += 1
        else:
            added += 1
        items[gid] = row
    _save(owner_key, store)
    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "count": len(items),
        "owner": _safe_key(owner_key),
    }


def remove_item(owner_key: str, goods_id: str) -> dict[str, Any]:
    gid = str(goods_id or "").strip()
    store = _load(owner_key)
    items = store.setdefault("items", {})
    if gid and gid in items:
        del items[gid]
        _save(owner_key, store)
        return {"ok": True, "removed": gid, "count": len(items), "owner": _safe_key(owner_key)}
    return {"ok": False, "error": "not found", "count": len(items), "owner": _safe_key(owner_key)}
