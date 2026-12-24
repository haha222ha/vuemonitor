# -*- coding: utf-8 -*-
"""Mac Cursor 复核结果上报云端（落地页可公开读）。

用法（在 Mac 工作根目录）:
  python3 tools/web_bf_mac_audit_upload.py --file /tmp/mac_audit_report.json
  python3 tools/web_bf_mac_audit_upload.py --stdin < report.json

JSON 建议字段:
  hostname, worker_id, all_green, prefer_modes, summary, checks[], markdown, claim_once{}
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="上报 Mac 复核到云端落地页")
    ap.add_argument("--file", default="", help="报告 JSON 路径")
    ap.add_argument("--stdin", action="store_true")
    args = ap.parse_args(argv)

    raw = ""
    if args.stdin or not str(args.file or "").strip():
        raw = sys.stdin.read()
    else:
        raw = Path(args.file).read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        print(json.dumps({"ok": False, "error": "need_object"}, ensure_ascii=False))
        return 2

    data.setdefault("hostname", platform.node())
    try:
        from tools.web_bf_cloud_client import req

        out = req("POST", "/api/v1/sync/mac-audit-report", data, timeout=60)
    except Exception as e:
        # 兼容旧云：退回 pipeline-event
        try:
            from tools.pipeline_ops_client import emit_event

            out = emit_event(
                "mac_cursor_audit",
                status="done" if data.get("all_green") is not False else "error",
                detail=data,
                role="mac",
                quiet=False,
            )
            out = {"ok": bool(out.get("ok")), "fallback": "pipeline-event", "event": out}
        except Exception as e2:
            print(
                json.dumps(
                    {"ok": False, "error": str(e)[:200], "fallback_error": str(e2)[:200]},
                    ensure_ascii=False,
                )
            )
            return 1

    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    public = "https://channel.xhs365.cn/web-bf/mac-audit-latest"
    print(f"\n[public] {public}", flush=True)
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
