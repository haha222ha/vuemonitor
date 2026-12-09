# -*- coding: utf-8 -*-
"""Zip 安全解压：拒绝绝对路径与 .. 穿越（Zip Slip）。"""
from __future__ import annotations

import os
import zipfile


def safe_extractall(zf: zipfile.ZipFile, dest_dir: str) -> None:
    """校验每个成员落在 dest_dir 内后再解压。"""
    dest_abs = os.path.abspath(dest_dir)
    os.makedirs(dest_abs, exist_ok=True)
    for info in zf.infolist():
        name = (info.filename or "").replace("\\", "/")
        if not name or name.startswith("/") or name.startswith("../") or "/../" in f"/{name}":
            raise ValueError(f"非法 zip 路径: {info.filename!r}")
        # Windows 盘符 / 绝对路径
        if len(name) >= 2 and name[1] == ":":
            raise ValueError(f"非法 zip 路径: {info.filename!r}")
        target = os.path.abspath(os.path.join(dest_abs, name))
        if target != dest_abs and not target.startswith(dest_abs + os.sep):
            raise ValueError(f"zip 路径越界: {info.filename!r}")
    zf.extractall(dest_abs)
