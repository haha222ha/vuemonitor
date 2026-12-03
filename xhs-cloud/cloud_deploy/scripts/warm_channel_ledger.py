#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端比货 Ledger 预热（部署后必跑，避免首次 /api/goods 卡 60s+ / 截断）。

用法（云主机）:
  cd /opt/xhs-cloud && sudo python3 cloud_deploy/scripts/warm_channel_ledger.py
"""
from __future__ import annotations

import json
import os
import sys


def main() -> int:
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    os.chdir(root)

    from cloud_deploy.cloud_api.channel_board_ledger import query_goods_ledger, warm_index

    warm = warm_index(force=False, ensure_lean=True)
    page = query_goods_ledger(
        q="",
        sort="sold",
        limit=20,
        offset=0,
        replica="all",
        with_sparks=False,
        warm_neighbors=False,
        fields="lean",
    )
    out = {
        "warm": warm,
        "sample": {
            "ok": page.get("ok"),
            "total": page.get("total"),
            "items": len(page.get("items") or []),
        },
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    total = int(page.get("total") or 0)
    if total < 1000:
        print("WARN: total too small; check shards under data/channel_boards/latest/", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
