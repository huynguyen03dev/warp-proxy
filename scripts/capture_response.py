"""
Temporary script: capture a REAL successful Warp AI response.
Forward to Warp server normally, save SSE response to file for analysis.

Usage:
  mitmdump -s warp_capture_response.py --mode regular --listen-port 8080
  HTTPS_PROXY=http://127.0.0.1:8080 open /Applications/Warp.app
"""

import os
import base64
from mitmproxy import http, ctx

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DUMP_FILE = os.path.join(SCRIPT_DIR, "captured_response.txt")


def response(flow: http.HTTPFlow) -> None:
    if flow.request.host != "app.warp.dev":
        return

    if "/ai/multi-agent" not in flow.request.path:
        return

    raw_resp = flow.response.get_content()
    status = flow.response.status_code
    content_type = flow.response.headers.get("content-type", "")
    ctx.log.info(f"[CAPTURE] /ai/multi-agent -> {status} | {content_type} | {len(raw_resp)}B")

    with open(DUMP_FILE, "wb") as f:
        f.write(f"STATUS: {status}\n".encode())
        f.write(f"CONTENT-TYPE: {content_type}\n".encode())
        f.write(f"BODY-LENGTH: {len(raw_resp)}\n".encode())
        f.write(b"---RAW-BODY---\n")
        f.write(raw_resp)

    # Also try to decode SSE events
    if b"data:" in raw_resp or status == 200:
        ctx.log.info(f"[CAPTURE] Saved response to {DUMP_FILE}")
        # Try decode as text
        try:
            text = raw_resp.decode("utf-8", errors="replace")
            lines = text.split("\n")
            for i, line in enumerate(lines[:20]):
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data:
                        try:
                            decoded = base64.b64decode(data)
                            ctx.log.info(f"[CAPTURE] Event {i}: {len(decoded)}B protobuf (hex: {decoded[:30].hex()})")
                        except Exception:
                            ctx.log.info(f"[CAPTURE] Event {i}: {data[:100]}")
        except Exception as e:
            ctx.log.info(f"[CAPTURE] Raw bytes, not text: {e}")
    else:
        ctx.log.info(f"[CAPTURE] Non-200 response saved: {raw_resp[:200]}")
