# -*- coding: utf-8 -*-
"""云端重点 SKU 清单（Windows 推 / Mac 拉）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from typing import Any

from cloud_deploy.cloud_api.config import get_settings

_lock = threading.RLock()

ALLOWED_LISTS = frozenset(
    {
        "hot_note_skus",
        "p05_shop_probes",
        "board_keep_mac",  # Mac 日更全量 keep：一次投放，仅增量再推
    }
)
_GID_RE = re.compile(r"^[0-9a-fA-F]{24}$")


def _root() -> str:
    return os.path.join(get_settings().xhs_data_dir, "priority_lists")


def _meta_path() -> str:
    return os.path.join(_root(), "meta.json")


def _list_path(list_name: str) -> str:
    return os.path.join(_root(), f"{list_name}.txt")


def _norm_name(list_name: str) -> str:
    name = str(list_name or "").strip()
    if name not in ALLOWED_LISTS:
        raise ValueError(f"bad_list_name:{name}")
    return name


def _load_meta() -> dict[str, Any]:
    path = _meta_path()
    if not os.path.isfile(path):
        return {"version": 1, "lists": {}}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            raw.setdefault("version", 1)
            raw.setdefault("lists", {})
            return raw
    except Exception:
        return {"version": 1, "lists": {}}


def _save_meta(meta: dict[str, Any]) -> None:
    os.makedirs(_root(), exist_ok=True)
    path = _meta_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def parse_goods_ids(raw_lines: str | list[str]) -> list[str]:
    """去重保序；仅保留 24 位 hex goods_id。"""
    if isinstance(raw_lines, str):
        lines = raw_lines.replace("\r\n", "\n").split("\n")
    else:
        lines = list(raw_lines)
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        s = str(line).strip()
        if not s or s.startswith("#"):
            continue
        if "," in s:
            s = s.split(",", 1)[0].strip()
        if not _GID_RE.match(s):
            continue
        low = s.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(low)
    return out


def save_list(list_name: str, goods_ids: list[str]) -> dict[str, Any]:
    name = _norm_name(list_name)
    ids = parse_goods_ids(goods_ids)
    body = "\n".join(ids) + ("\n" if ids else "")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    from datetime import datetime

    updated_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(_root(), exist_ok=True)
    lp = _list_path(name)
    tmp = lp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(body)
    os.replace(tmp, lp)
    with _lock:
        meta = _load_meta()
        meta["lists"][name] = {
            "list_name": name,
            "updated_at": updated_at,
            "count": len(ids),
            "sha256": digest,
        }
        meta["updated_at"] = updated_at
        _save_meta(meta)
    return {
        "ok": True,
        "list_name": name,
        "updated_at": updated_at,
        "count": len(ids),
        "sha256": digest,
        "path": lp,
    }


def get_list_meta(list_name: str) -> dict[str, Any]:
    name = _norm_name(list_name)
    with _lock:
        meta = _load_meta()
        row = dict((meta.get("lists") or {}).get(name) or {})
    lp = _list_path(name)
    if not row and os.path.isfile(lp):
        body = open(lp, encoding="utf-8").read()
        ids = parse_goods_ids(body)
        digest = hashlib.sha256(
            ("\n".join(ids) + ("\n" if ids else "")).encode("utf-8")
        ).hexdigest()
        row = {
            "list_name": name,
            "updated_at": "",
            "count": len(ids),
            "sha256": digest,
        }
    if not os.path.isfile(lp):
        return {"ok": False, "error": "list_not_found", "list_name": name}
    body = open(lp, encoding="utf-8").read()
    ids = parse_goods_ids(body)
    digest = hashlib.sha256(
        ("\n".join(ids) + ("\n" if ids else "")).encode("utf-8")
    ).hexdigest()
    row.setdefault("count", len(ids))
    row.setdefault("sha256", digest)
    row["list_name"] = name
    return {
        "ok": True,
        **row,
        "goods_ids": ids,
        "text": "\n".join(ids) + ("\n" if ids else ""),
        "etag": f'"{digest}"',
    }