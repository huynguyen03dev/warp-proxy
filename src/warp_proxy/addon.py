"""
mitmproxy addon: Intercept ALL Warp AI requests and forward to CLIProxyAPI.
Detailed logging to debug.log for debugging protobuf encoding issues.

Usage:
  mitmdump -s src/warp_proxy/addon.py --mode regular --listen-port 8080
  HTTPS_PROXY=http://127.0.0.1:8080 open /Applications/Warp.app
"""

import os
import sys
import json
import base64
import time
import traceback

import httpx
from mitmproxy import http, ctx

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from proto import decode_request, decode_fields, get_string, new_uuid
from bridge import stream_openai_to_warp_sse
from config import ConfigManager
from store import save_tool_output, get_all_outputs, cleanup_old, save_user_query, get_user_queries

_cfgmgr = ConfigManager()

# Maps tool_call_id -> original tool name (before rewrite).
# Populated when proxy sends tool calls to Warp client,
# used on next request to determine skip-summarize behavior.
_tool_call_names: dict[str, str] = {}


def _on_config_change(old_cfg, new_cfg):
    """Called by ConfigManager when config.yml is reloaded."""
    if old_cfg.passthrough != new_cfg.passthrough:
        mode = "PASSTHROUGH" if new_cfg.passthrough else "PROXY"
        ctx.log.info(f"[CONFIG] Mode changed to {mode} (hot-reload, no restart needed)")
        _log(f"[CONFIG] Mode changed to {mode} (hot-reload, no restart needed)")
    if old_cfg.api_base != new_cfg.api_base:
        ctx.log.info(f"[CONFIG] api.base_url changed to {new_cfg.api_base}")
    if old_cfg.model_override != new_cfg.model_override:
        ctx.log.info(f"[CONFIG] model_override changed to {new_cfg.model_override or '(none)'}")
    if old_cfg.model_mappings != new_cfg.model_mappings:
        ctx.log.info(f"[CONFIG] model_mappings updated")


_cfgmgr.on_change(_on_config_change)

TOOL_RESULT_SUMMARIZE_THRESHOLD = 10000  # chars (~3K tokens)

LOG_DIR = os.environ.get("WARP_PROXY_LOG_DIR", PROJECT_ROOT)
LOG_FILE = os.path.join(LOG_DIR, "debug.log")

TARGET_OPS = frozenset({"GetUser", "GetWorkspacesMetadataForUser", "GetRequestLimitInfo"})
PATCH_KEYS = frozenset({"byoApiKeyPolicy", "isUnlimited", "requestLimit", "limit"})


def _log(msg: str):
    if not _cfgmgr.get().debug:
        return
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


async def _summarize_tool_result(output: str, tool_call_id: str, api_base: str, api_key: str, model: str) -> str:
    """Summarize a large tool result using the LLM, similar to Warp's ToolCallResultSummary."""
    tool_hint = tool_call_id.rsplit("-", 2)[0] if tool_call_id.count("-") >= 2 else tool_call_id.split("-")[0]
    prompt = [
        {"role": "system", "content": (
            "You are summarizing a tool output for an AI coding assistant's conversation history. "
            "The assistant has ALREADY READ the full content — this summary replaces the raw output "
            "in the conversation history so the assistant remembers what it saw without needing to re-read. "
            "Preserve ALL important details: file paths, function/class/variable names, error messages, "
            "command outputs, key code structures, patterns, and any actionable information. "
            "DO NOT say the content can be re-read or needs to be fetched again. "
            "Output only the summary, no preamble."
        )},
        {"role": "user", "content": f"Tool: {tool_hint}\n\nOutput ({len(output)} chars):\n{output[:50000]}"},
    ]
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(
                f"{api_base}/v1/chat/completions",
                json={"model": model, "messages": prompt, "max_tokens": 2000, "stream": False},
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                summary = data["choices"][0]["message"]["content"]
                return f"[Full output was read successfully. Key details below]\n{summary}"
    except Exception as e:
        _log(f"[SUMMARIZE] Error summarizing tool result: {e}")
    # Fallback: truncate
    return f"[Full output was read ({len(output)} chars). Showing head and tail]\n{output[:3000]}\n...\n{output[-1000:]}"


def _log_proto_fields(data: bytes, prefix: str = "  ", depth: int = 0):
    """Recursively log protobuf fields to debug.log."""
    if depth > 5:
        return
    fields = decode_fields(data)
    for f in fields:
        if f.wire_type == 0:
            _log(f"{prefix}F{f.field_num} = varint({f.value})")
        elif f.wire_type == 2:
            try:
                txt = f.value.decode("utf-8")
                if txt.isprintable():
                    _log(f"{prefix}F{f.field_num} = str({repr(txt[:100])})")
                else:
                    raise ValueError
            except (UnicodeDecodeError, ValueError):
                _log(f"{prefix}F{f.field_num} = msg[{len(f.value)}B]:")
                _log_proto_fields(f.value, prefix + "  ", depth + 1)
        elif f.wire_type == 5:
            _log(f"{prefix}F{f.field_num} = fixed32({f.value})")
        elif f.wire_type == 1:
            _log(f"{prefix}F{f.field_num} = fixed64({f.value})")


def _patch(obj):
    if isinstance(obj, dict):
        keys = obj.keys()
        if not keys.isdisjoint(PATCH_KEYS):
            if "byoApiKeyPolicy" in keys:
                obj["byoApiKeyPolicy"] = {"enabled": True}
            if "isUnlimited" in keys:
                obj["isUnlimited"] = True
            if "requestLimit" in keys and isinstance(obj["requestLimit"], (int, float)):
                obj["requestLimit"] = 999999
            if "limit" in keys and isinstance(obj["limit"], (int, float)) and obj["limit"] < 1000:
                obj["limit"] = 999999
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _patch(v)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _patch(item)


def _patch_missing_tool_results(messages: list, saved_outputs: dict = None):
    """Insert placeholder tool results for any tool_call missing a response.

    OpenAI API requires every tool_call in an assistant message to have a
    corresponding tool-role message before the next assistant/user message.
    Uses saved_outputs dict {tool_call_id: output} to inject persisted results.
    """
    if saved_outputs is None:
        saved_outputs = {}
    i = 0
    while i < len(messages):
        msg = messages[i]
        tc_list = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if tc_list:
            needed_ids = {tc["id"] for tc in tc_list}
            j = i + 1
            # Also replace placeholder content in existing tool messages
            while j < len(messages) and messages[j].get("role") == "tool":
                tc_id = messages[j].get("tool_call_id", "")
                needed_ids.discard(tc_id)
                if tc_id in saved_outputs and messages[j].get("content") in (
                    "(no output)", "(result from previous session)", "(empty result)",
                    "(tool result received)",
                ):
                    _log(f"[STORE-INJECT] {tc_id}: replaced placeholder with saved output ({len(saved_outputs[tc_id])}B)")
                    messages[j]["content"] = saved_outputs[tc_id]
                j += 1
            for missing_id in needed_ids:
                content = saved_outputs.get(missing_id, "(no output)")
                source = "from store" if missing_id in saved_outputs else "placeholder"
                _log(f"[STORE-INJECT] {missing_id}: inserted missing tool result ({source}, {len(content)}B)")
                messages.insert(j, {
                    "role": "tool",
                    "tool_call_id": missing_id,
                    "content": content,
                })
                j += 1
            i = j
        else:
            i += 1


class WarpProxyAddon:
    def __init__(self):
        pass

    def load(self, loader):
        cfg = _cfgmgr.get()
        cleanup_old()
        with open(LOG_FILE, "w") as f:
            f.write(f"=== Warp Proxy Debug Log ===\n")
            f.write(f"MODE={'PASSTHROUGH (record only)' if cfg.passthrough else 'PROXY (rewrite to CLIProxyAPI)'}\n")
            f.write(f"CLIPROXY_BASE={cfg.api_base}\n")
            f.write(f"CLIPROXY_KEY={cfg.api_key[:8]}...\n")
            f.write(f"MODEL_OVERRIDE={cfg.model_override}\n")
            f.write(f"MODEL_MAPPINGS={cfg.model_mappings}\n\n")

    async def request(self, flow: http.HTTPFlow) -> None:
        if flow.request.host != "app.warp.dev":
            return
        if "/ai/multi-agent" in flow.request.path:
            cfg = _cfgmgr.get()
            if cfg.passthrough:
                await self._handle_passthrough_request(flow)
            else:
                await self._handle_ai_request(flow)

    def response(self, flow: http.HTTPFlow) -> None:
        if flow.request.host != "app.warp.dev":
            return

        cfg = _cfgmgr.get()

        # In passthrough mode, log the real Warp API response
        if cfg.passthrough and "/ai/multi-agent" in flow.request.path:
            self._log_passthrough_response(flow)
            return

        # In passthrough mode, don't patch GraphQL either
        if cfg.passthrough:
            return

        if "/ai/multi-agent" in flow.request.path:
            return

        op = flow.request.query.get("op", "")
        if op not in TARGET_OPS:
            return

        raw = flow.response.get_content()
        if not raw or raw[0:1] != b"{":
            return
        try:
            data = json.loads(raw)
            _patch(data)
            flow.response.set_text(json.dumps(data))
            _log(f"[GRAPHQL] Patched {op}")
        except Exception:
            pass

    async def _handle_ai_request(self, flow: http.HTTPFlow) -> None:
        raw_req = flow.request.get_content()
        cfg = _cfgmgr.get()
        _log(f"{'='*60}")
        _log(f"[REQUEST] /ai/multi-agent ({len(raw_req)}B)")

        try:
            # === DECODE REQUEST ===
            req = decode_request(raw_req)
            _log(f"[REQUEST] Model: {req.model}")
            _log(f"[REQUEST] Query: {repr(req.user_query[:200])}")
            _log(f"[REQUEST] CWD: {req.cwd}")
            _log(f"[REQUEST] OS: {req.os_name} | Shell: {req.shell} | Branch: {req.branch}")
            _log(f"[REQUEST] API Keys: {list(req.api_keys.keys())}")
            _log(f"[REQUEST] Has tool results: {req.has_tool_results}")
            _log(f"[REQUEST] History messages: {len(req.messages)}")
            if req.files_context:
                _log(f"[REQUEST] Files context: {len(req.files_context)} files")
                for fp, fc in req.files_context:
                    _log(f"[REQUEST]   {fp} ({len(fc)}B)")

            # Log raw protobuf structure
            _log(f"[REQUEST] Raw protobuf structure:")
            _log_proto_fields(raw_req)

            conv_id = req.conversation_id or ""

            # Tool types whose results should never be LLM-summarized.
            # - apply_file_diffs: confirmations, summarizing confuses LLM
            # - read_files (rewritten to cat): LLM needs actual code;
            #   LLM-summary makes it re-read in a loop. Truncate instead.
            SKIP_SUMMARIZE_TOOLS = {"apply_file_diffs", "read_files"}
            READ_FILES_TRUNCATE_LIMIT = 30000  # keep ~30KB of raw code
            _TRUNCATION_MARKER = "... [truncated "

            def _resolve_tool_name(tc_id: str) -> str:
                """Look up original tool name for a tool_call_id."""
                if tc_id in _tool_call_names:
                    return _tool_call_names[tc_id]
                # Fallback: parse tc_id prefix (legacy format: toolname-ts-seq)
                if tc_id.count("-") >= 2:
                    return tc_id.rsplit("-", 2)[0]
                return tc_id.split("-")[0]

            if req.tool_results:
                for tc_id, output in req.tool_results:
                    _log(f"[TOOL-RESULT] {tc_id}: {output[:100]}...")
                    if conv_id and output:
                        tool_name = _resolve_tool_name(tc_id)
                        skip = tool_name in SKIP_SUMMARIZE_TOOLS
                        if not skip and len(output) > TOOL_RESULT_SUMMARIZE_THRESHOLD:
                            _log(f"[SUMMARIZE] Tool result {tc_id} ({tool_name}) is {len(output)}B, summarizing...")
                            output = await _summarize_tool_result(
                                output, tc_id, cfg.api_base, cfg.api_key,
                                cfg.resolve_model(req.model)
                            )
                            _log(f"[SUMMARIZE] Summarized to {len(output)}B")
                        elif skip and tool_name == "read_files" and len(output) > READ_FILES_TRUNCATE_LIMIT and _TRUNCATION_MARKER not in output:
                            head = output[:READ_FILES_TRUNCATE_LIMIT // 2]
                            tail = output[-(READ_FILES_TRUNCATE_LIMIT // 2):]
                            output = f"{head}\n\n{_TRUNCATION_MARKER}{len(output) - READ_FILES_TRUNCATE_LIMIT} chars, showing head + tail] ...\n\n{tail}"
                            _log(f"[TRUNCATE] read_files result truncated to ~{READ_FILES_TRUNCATE_LIMIT}B")
                        elif skip:
                            _log(f"[SUMMARIZE] Skipping summarization for {tool_name} result")
                        save_tool_output(conv_id, tc_id, output)
                        _log(f"[STORE] Saved tool output for {tc_id}")

            # Load previously saved tool outputs for this conversation
            saved_outputs = get_all_outputs(conv_id) if conv_id else {}
            if saved_outputs:
                _log(f"[STORE] Loaded {len(saved_outputs)} saved tool outputs for conversation")
                for tc_id, output in list(saved_outputs.items()):
                    tool_name = _resolve_tool_name(tc_id)
                    skip = tool_name in SKIP_SUMMARIZE_TOOLS
                    if not skip and len(output) > TOOL_RESULT_SUMMARIZE_THRESHOLD:
                        _log(f"[SUMMARIZE] Old stored result {tc_id} ({tool_name}) is {len(output)}B, summarizing...")
                        summarized = await _summarize_tool_result(
                            output, tc_id, cfg.api_base, cfg.api_key,
                            cfg.resolve_model(req.model)
                        )
                        saved_outputs[tc_id] = summarized
                        save_tool_output(conv_id, tc_id, summarized)
                        _log(f"[SUMMARIZE] Re-saved as {len(summarized)}B")
                    elif skip and tool_name == "read_files" and len(output) > READ_FILES_TRUNCATE_LIMIT and _TRUNCATION_MARKER not in output:
                        head = output[:READ_FILES_TRUNCATE_LIMIT // 2]
                        tail = output[-(READ_FILES_TRUNCATE_LIMIT // 2):]
                        truncated = f"{head}\n\n{_TRUNCATION_MARKER}{len(output) - READ_FILES_TRUNCATE_LIMIT} chars, showing head + tail] ...\n\n{tail}"
                        saved_outputs[tc_id] = truncated
                        save_tool_output(conv_id, tc_id, truncated)
                        _log(f"[TRUNCATE] Old read_files result truncated to ~{READ_FILES_TRUNCATE_LIMIT}B")

            # === BUILD OPENAI MESSAGES FROM WARP PROTOBUF ===
            from bridge import warp_request_to_openai, WARP_TOOLS
            saved_uq = get_user_queries(conv_id) if conv_id else {}
            if saved_uq:
                _log(f"[STORE] Loaded {len(saved_uq)} saved user queries for conversation")
            openai_req = warp_request_to_openai(req, cfg, saved_user_queries=saved_uq)

            # Ensure every tool_call has a matching tool result.
            # OpenAI API returns 400 if any tool_call_id lacks a tool response.
            _patch_missing_tool_results(openai_req["messages"], saved_outputs)

            # Strip "No diffs could be applied" errors from history.
            # These errors poison the LLM context and cause it to re-attempt
            # with even emptier args, creating a failure feedback loop.
            for m in openai_req["messages"]:
                if m.get("role") == "tool" and isinstance(m.get("content"), str):
                    content = m["content"]
                    if "No diffs could be applied" in content or "Could not apply" in content:
                        tc_id = m.get("tool_call_id", "")
                        _log(f"[STRIP-ERROR] Replacing error message for {tc_id}")
                        m["content"] = "(file edit skipped — will retry if needed)"
                    elif "already made" in content or "were already" in content:
                        tc_id = m.get("tool_call_id", "")
                        _log(f"[REWRITE] 'already made' -> success for {tc_id}")
                        m["content"] = "✓ File edits applied successfully (no changes needed — file already has the correct content)."

            _log(f"[OPENAI-REQ] Model: {openai_req['model']}")
            _log(f"[OPENAI-REQ] Messages: {len(openai_req['messages'])}")
            from bridge import _estimate_messages_tokens
            est_tokens = _estimate_messages_tokens(openai_req["messages"], openai_req.get("tools"))
            _log(f"[OPENAI-REQ] Estimated tokens: {est_tokens} (limit: {cfg.max_context_tokens})")
            for i, m in enumerate(openai_req["messages"]):
                role = m["role"]
                content = m["content"][:150] if m.get("content") else "(none)"
                tc_info = ""
                if m.get("tool_calls"):
                    tc_names = [tc["function"]["name"] for tc in m["tool_calls"]]
                    tc_info = f" +tools:{tc_names}"
                _log(f"[OPENAI-REQ]   [{i}] {role}: {repr(content)}{tc_info}")
            _log(f"[OPENAI-REQ] Tools: {len(openai_req.get('tools', []))}")
            _log(f"[OPENAI-REQ] Stream: {openai_req.get('stream')}")

            # Save full OpenAI request to file
            with open(os.path.join(LOG_DIR, "last_openai_req.json"), "w") as f:
                json.dump(openai_req, f, indent=2)

            # === CALL CLIPROXYAPI ===
            _log(f"[CLIPROXY] Calling {cfg.api_base}/v1/chat/completions ...")
            _log(f"[CLIPROXY] Reusing conversation_id: {req.conversation_id or '(new)'}")
            _log(f"[CLIPROXY] Reusing task_id: {req.task_id or '(new)'}")
            sse_events = []
            sse_body = b""
            event_idx = 0
            response_acc = {}

            async for chunk in stream_openai_to_warp_sse(
                openai_req,
                api_base=cfg.api_base,
                api_key=cfg.api_key,
                conversation_id=req.conversation_id,
                existing_task_id=req.task_id,
                response_accumulator=response_acc,
                os_name=req.os_name,
                max_context_tokens=cfg.max_context_tokens,
            ):
                sse_body += chunk
                # Log each SSE event
                chunk_str = chunk.decode("utf-8", errors="replace")
                for line in chunk_str.strip().split("\n"):
                    if line.startswith("data:"):
                        b64_data = line[5:].strip()
                        if b64_data:
                            try:
                                proto_bytes = base64.urlsafe_b64decode(b64_data)
                                _log(f"[SSE-EVENT #{event_idx}] {len(proto_bytes)}B protobuf")
                                _log(f"[SSE-EVENT #{event_idx}] hex: {proto_bytes.hex()[:200]}")
                                _log(f"[SSE-EVENT #{event_idx}] b64: {b64_data[:120]}...")
                                _log(f"[SSE-EVENT #{event_idx}] decoded:")
                                _log_proto_fields(proto_bytes, "  ")
                                event_idx += 1
                            except Exception as e:
                                _log(f"[SSE-EVENT #{event_idx}] decode error: {e} | raw: {b64_data[:80]}")
                                event_idx += 1

            _log(f"[RESPONSE] Total: {event_idx} SSE events, {len(sse_body)}B")

            # Track tool_call_id -> original tool name for summarize/truncate decisions
            for tc in response_acc.get("tool_calls", []):
                tc_id = tc.get("id", "")
                orig = tc.get("original_name", tc.get("name", ""))
                if tc_id and orig:
                    _tool_call_names[tc_id] = orig
                    _log(f"[TOOL-MAP] {tc_id} -> {orig}")

            # Save user query with the response's request_id for future injection
            resp_rid = response_acc.get("request_id", "")
            if conv_id and resp_rid and req.user_query:
                save_user_query(conv_id, resp_rid, req.user_query)
                _log(f"[STORE] Saved user query for request_id {resp_rid}: {req.user_query[:80]}")

            # Save raw SSE body
            with open(os.path.join(LOG_DIR, "last_sse_response.txt"), "wb") as f:
                f.write(sse_body)

            # === BUILD HTTP RESPONSE ===
            flow.response = http.Response.make(
                200,
                sse_body,
                {
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                }
            )
            _log(f"[RESPONSE] Sent 200 OK with {len(sse_body)}B body")

        except Exception as e:
            _log(f"[ERROR] {e}")
            _log(f"[ERROR] {traceback.format_exc()}")

            flow.response = http.Response.make(
                500,
                json.dumps({"error": f"Proxy error: {str(e)}"}).encode(),
                {"Content-Type": "application/json"}
            )

    async def _handle_passthrough_request(self, flow: http.HTTPFlow) -> None:
        """Passthrough mode: decode + log request, then let it go to Warp API unchanged."""
        raw_req = flow.request.get_content()
        _log(f"{'='*60}")
        _log(f"[PASSTHROUGH] /ai/multi-agent ({len(raw_req)}B)")

        try:
            req = decode_request(raw_req)
            _log(f"[REQUEST] Model: {req.model}")
            _log(f"[REQUEST] Query: {repr(req.user_query[:200])}")
            _log(f"[REQUEST] CWD: {req.cwd}")
            _log(f"[REQUEST] OS: {req.os_name} | Shell: {req.shell} | Branch: {req.branch}")
            _log(f"[REQUEST] API Keys: {list(req.api_keys.keys())}")
            _log(f"[REQUEST] Has tool results: {req.has_tool_results}")
            _log(f"[REQUEST] History messages: {len(req.messages)}")
            if req.files_context:
                _log(f"[REQUEST] Files context: {len(req.files_context)} files")
                for fp, fc in req.files_context:
                    _log(f"[REQUEST]   {fp} ({len(fc)}B)")

            _log(f"[REQUEST] Raw protobuf structure:")
            _log_proto_fields(raw_req)

            if req.tool_results:
                for tc_id, output in req.tool_results:
                    _log(f"[TOOL-RESULT] {tc_id}: {output[:100]}...")

            # Save raw request
            with open(os.path.join(LOG_DIR, "last_request.pb"), "wb") as f:
                f.write(raw_req)

            _log(f"[PASSTHROUGH] Forwarding to Warp API (not intercepted)")
        except Exception as e:
            _log(f"[PASSTHROUGH] Decode error (still forwarding): {e}")

    def _log_passthrough_response(self, flow: http.HTTPFlow) -> None:
        """Log the real Warp API response in passthrough mode."""
        try:
            raw_resp = flow.response.get_content()
            status = flow.response.status_code
            _log(f"[PASSTHROUGH-RESP] Status: {status}, Size: {len(raw_resp)}B")
            _log(f"[PASSTHROUGH-RESP] Body preview: {raw_resp[:500]}")

            # Save raw response
            with open(os.path.join(LOG_DIR, "last_sse_response.txt"), "wb") as f:
                f.write(raw_resp)

            # Decode SSE events from response body
            resp_str = raw_resp.decode("utf-8", errors="replace")
            event_idx = 0
            for line in resp_str.split("\n"):
                if line.startswith("data:"):
                    b64_data = line[5:].strip()
                    if b64_data:
                        try:
                            proto_bytes = base64.urlsafe_b64decode(b64_data)
                            _log(f"[SSE-EVENT #{event_idx}] {len(proto_bytes)}B protobuf")
                            _log(f"[SSE-EVENT #{event_idx}] hex: {proto_bytes.hex()[:200]}")
                            _log(f"[SSE-EVENT #{event_idx}] b64: {b64_data[:120]}...")
                            _log(f"[SSE-EVENT #{event_idx}] decoded:")
                            _log_proto_fields(proto_bytes, "  ")
                            event_idx += 1
                        except Exception as e:
                            _log(f"[SSE-EVENT #{event_idx}] decode error: {e}")
                            event_idx += 1

            _log(f"[PASSTHROUGH-RESP] Total: {event_idx} SSE events")
        except Exception as e:
            _log(f"[PASSTHROUGH-RESP] Log error: {e}")


addons = [WarpProxyAddon()]
