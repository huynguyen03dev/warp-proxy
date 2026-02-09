"""
Warp Multi-Agent Protobuf Encoder/Decoder

Hand-crafted protobuf wire format implementation based on reverse engineering
of /Applications/Warp.app/Contents/MacOS/stable (Mach-O ARM64).

Protocol: warp.multi_agent.v1
Endpoint: POST https://app.warp.dev/ai/multi-agent
Request: application/x-protobuf
Response: text/event-stream (SSE with base64-encoded protobuf)
"""

import struct
import uuid
import base64
from dataclasses import dataclass, field
from typing import Optional


# --- Protobuf Wire Format Primitives ---

def encode_varint(value: int) -> bytes:
    result = bytearray()
    while value > 0x7F:
        result.append((value & 0x7F) | 0x80)
        value >>= 7
    result.append(value & 0x7F)
    return bytes(result)

def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result, shift = 0, 0
    while pos < len(buf):
        b = buf[pos]; pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return result, pos

def encode_field(field_num: int, wire_type: int, data: bytes) -> bytes:
    tag = encode_varint((field_num << 3) | wire_type)
    if wire_type == 2:  # length-delimited
        return tag + encode_varint(len(data)) + data
    elif wire_type == 0:  # varint
        return tag + data
    return tag + data

def encode_string(field_num: int, value: str) -> bytes:
    if not value:
        return b""
    return encode_field(field_num, 2, value.encode("utf-8"))

def encode_bytes(field_num: int, value: bytes) -> bytes:
    if not value:
        return b""
    return encode_field(field_num, 2, value)

def encode_message(field_num: int, data: bytes) -> bytes:
    if data is None:
        return b""
    return encode_field(field_num, 2, data)

def encode_bool_field(field_num: int, value: bool) -> bytes:
    return encode_field(field_num, 0, encode_varint(1 if value else 0))

def encode_varint_field(field_num: int, value: int) -> bytes:
    return encode_field(field_num, 0, encode_varint(value))


# --- Protobuf Decoder ---

@dataclass
class ProtoField:
    field_num: int
    wire_type: int
    value: object  # int for varint, bytes for length-delimited

def decode_fields(buf: bytes) -> list[ProtoField]:
    fields = []
    pos = 0
    while pos < len(buf):
        try:
            tag, pos = decode_varint(buf, pos)
        except Exception:
            break
        field_num = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            val, pos = decode_varint(buf, pos)
            fields.append(ProtoField(field_num, wire_type, val))
        elif wire_type == 2:
            length, pos = decode_varint(buf, pos)
            if pos + length > len(buf):
                break
            data = buf[pos:pos + length]
            pos += length
            fields.append(ProtoField(field_num, wire_type, data))
        elif wire_type == 5:  # fixed32
            val = struct.unpack("<I", buf[pos:pos + 4])[0]
            pos += 4
            fields.append(ProtoField(field_num, wire_type, val))
        elif wire_type == 1:  # fixed64
            val = struct.unpack("<Q", buf[pos:pos + 8])[0]
            pos += 8
            fields.append(ProtoField(field_num, wire_type, val))
        else:
            break
    return fields

def get_field(fields: list[ProtoField], num: int) -> Optional[ProtoField]:
    for f in fields:
        if f.field_num == num:
            return f
    return None

def get_fields(fields: list[ProtoField], num: int) -> list[ProtoField]:
    return [f for f in fields if f.field_num == num]

def get_string(fields: list[ProtoField], num: int) -> str:
    f = get_field(fields, num)
    if f and f.wire_type == 2:
        try:
            return f.value.decode("utf-8")
        except Exception:
            return ""
    return ""

def get_submessage(fields: list[ProtoField], num: int) -> list[ProtoField]:
    f = get_field(fields, num)
    if f and f.wire_type == 2:
        return decode_fields(f.value)
    return []

def get_varint(fields: list[ProtoField], num: int) -> int:
    f = get_field(fields, num)
    if f and f.wire_type == 0:
        return f.value
    return 0


# ============================================================
# REQUEST DECODING
# ============================================================
# warp.multi_agent.v1.Request structure:
#   F1 = conversation context (string)
#   F2 = environment/workspace context (message)
#     F2.F6 = prompt wrapper
#       F2.F6.F1.F1.F1 = user query text
#   F3 = settings (message)
#     F3.F1 = ModelConfig
#       F3.F1.F1 = base model (string, e.g. "gemini-3-pro")
#     F3.F18 = ApiKeys
#       F3.F18.F1 = anthropic key
#       F3.F18.F2 = openai key
#       F3.F18.F3 = google key
#       F3.F18.F4 = open_router key
#   F4 = metadata (message)

@dataclass
class WarpToolCallResult:
    tool_call_id: str = ""
    content: str = ""

@dataclass
class WarpMessage:
    role: str = ""       # "user", "assistant", "tool_call", "tool_result"
    content: str = ""
    tool_call_id: str = ""
    tool_name: str = ""
    tool_args: str = ""  # JSON string for tool calls
    request_id: str = "" # F13 - groups messages into turns

@dataclass
class WarpRequest:
    model: str = ""
    user_query: str = ""
    messages: list = field(default_factory=list)  # list[WarpMessage]
    cwd: str = ""
    os_name: str = ""
    shell: str = ""
    branch: str = ""
    files_context: list = field(default_factory=list)  # list of (path, content)
    api_keys: dict = field(default_factory=dict)
    raw_request: bytes = b""
    conversation_id: str = ""  # from F4.F1 metadata (previous conversation)
    task_id: str = ""  # from F1.F1.F1 (previous task in conversation)
    has_tool_results: bool = False  # True if request contains tool call results
    tool_results: list = field(default_factory=list)  # list of (tool_call_id, output_text)

def _decode_message(raw: bytes) -> 'WarpMessage | None':
    """Decode a single Message protobuf into WarpMessage."""
    fields = decode_fields(raw)
    msg_id = get_string(fields, 1) or ""
    request_id = get_string(fields, 13) or ""  # F13 = request_id (groups messages into turns)

    # F2 = UserQuery { F1=query }
    uq = get_submessage(fields, 2)
    if uq:
        query = get_string(uq, 1) or ""
        return WarpMessage(role="user", content=query, request_id=request_id)

    # F3 = AgentOutput { F1=text }
    # In history messages, F1 may be a nested sub-message containing the
    # actual text spread across various field numbers (F1, F5, etc.) mixed
    # with metadata (varints, fixed64).  We extract all printable strings
    # from the sub-message and concatenate them.
    ao = get_submessage(fields, 3)
    if ao:
        text = get_string(ao, 1) or ""
        # Check if F1 is actually a sub-message rather than plain text.
        # Warp sometimes wraps text in a struct with metadata fields.
        # Clues: empty text, non-printable chars, or very short suspicious text.
        is_submsg = not text or not text.isprintable() or (len(text) < 4 and not text.isalpha())
        if is_submsg:
            inner = get_submessage(ao, 1)
            if inner:
                parts = []
                for f in inner:
                    if f.wire_type == 2:
                        try:
                            s = f.value.decode("utf-8")
                            if s and len(s) >= 4 and all(c.isprintable() or c in '\n\r\t' for c in s):
                                parts.append(s)
                        except (UnicodeDecodeError, ValueError):
                            pass
                if parts:
                    text = "".join(parts)
                elif not text or len(text) < 4:
                    text = ""  # discard garbage short strings from misinterpreted protobuf
        return WarpMessage(role="assistant", content=text, request_id=request_id)

    # F4 = ToolCall { F1=tool_call_id, F2=RunShellCommand{F1=cmd}, F5=ReadFiles, F9=Grep, etc. }
    tc = get_submessage(fields, 4)
    if tc:
        tc_id = get_string(tc, 1) or ""
        # Determine tool name and args from which field is present
        tool_name = ""
        tool_args = {}
        TOOL_FIELD_TO_NAME = {
            2: "run_shell_command",
            3: "search_codebase",
            5: "read_files",
            6: "apply_file_diffs",
            7: "suggest_plan",
            8: "write_to_long_running_shell_command",
            9: "grep",
            10: "file_glob",
            11: "read_mcp_resource",
            12: "call_mcp_tool",
            13: "suggest_new_conversation",
            14: "suggest_prompt",
            20: "read_documents",
            21: "edit_documents",
            22: "create_documents",
            23: "read_shell_command_output",
            24: "use_computer",
            25: "insert_review_comments",
            26: "read_skill",
        }
        for fnum, tname in TOOL_FIELD_TO_NAME.items():
            sub = get_submessage(tc, fnum)
            if sub:
                tool_name = tname
                if tname == "run_shell_command":
                    tool_args = {"command": get_string(sub, 1) or ""}
                elif tname == "read_files":
                    files = []
                    for ff in sub:
                        if ff.field_num == 1 and ff.wire_type == 2:
                            fi = decode_fields(ff.value)
                            files.append({"name": get_string(fi, 1) or ""})
                    tool_args = {"files": files}
                elif tname == "grep":
                    tool_args = {"pattern": get_string(sub, 1) or "", "path": get_string(sub, 2) or ""}
                elif tname == "file_glob":
                    tool_args = {"pattern": get_string(sub, 1) or "", "path": get_string(sub, 2) or ""}
                elif tname == "search_codebase":
                    tool_args = {"query": get_string(sub, 1) or ""}
                elif tname == "write_to_long_running_shell_command":
                    tool_args = {"command_id": get_string(sub, 1) or "", "input": get_string(sub, 2) or ""}
                elif tname == "read_shell_command_output":
                    tool_args = {"command_id": get_string(sub, 1) or ""}
                elif tname == "read_documents":
                    docs = []
                    for df in sub:
                        if df.field_num == 1 and df.wire_type == 2:
                            di = decode_fields(df.value)
                            docs.append({"document_id": get_string(di, 1) or ""})
                    tool_args = {"documents": docs}
                elif tname == "read_mcp_resource":
                    tool_args = {"uri": get_string(sub, 1) or "", "server_id": get_string(sub, 2) or ""}
                elif tname == "call_mcp_tool":
                    tool_args = {"tool_name": get_string(sub, 1) or "", "arguments": get_string(sub, 2) or "", "server_id": get_string(sub, 3) or ""}
                else:
                    # Generic fallback for tools we haven't fully mapped
                    tool_args = {}
                    for sf in sub:
                        if sf.wire_type == 2:
                            try:
                                s = sf.value.decode("utf-8")
                                if s and s.isprintable():
                                    tool_args[f"field_{sf.field_num}"] = s
                            except (UnicodeDecodeError, ValueError):
                                pass
                break
        import json
        return WarpMessage(role="tool_call", tool_call_id=tc_id, tool_name=tool_name, tool_args=json.dumps(tool_args), request_id=request_id)

    # F5 = ToolCallResult
    tcr = get_submessage(fields, 5)
    if tcr:
        tc_id = get_string(tcr, 1) or ""
        return WarpMessage(role="tool_result", tool_call_id=tc_id, request_id=request_id)

    # F15 = AgentReasoning { F1=reasoning }
    ar = get_submessage(fields, 15)
    if ar:
        text = get_string(ar, 1) or ""
        return WarpMessage(role="reasoning", content=text, request_id=request_id)

    # F16 = Summarization { oneof: ToolCallResultSummary | ConversationSummary }
    # ConversationSummary has F1=summary(str), F2=token_count(varint)
    # Try F6, F7, F8, F9, F10, F14, F16, F17, F18 for summarization
    # (exact field number unknown from binary analysis)
    for fnum in (16, 6, 7, 8, 9, 10, 14, 17, 18):
        if fnum in (2, 3, 4, 5, 15):  # already handled above
            continue
        sm = get_submessage(fields, fnum)
        if sm:
            # Try ConversationSummary: F1=summary_text, F2=token_count
            summary_text = get_string(sm, 1) or ""
            token_count = get_varint(sm, 2)
            if summary_text and len(summary_text) > 20:
                # Looks like a ConversationSummary
                return WarpMessage(role="assistant", content=f"[Summary] {summary_text}", request_id=request_id)
            # Try nested oneof: ToolCallResultSummary or ConversationSummary
            for inner_fnum in (1, 2):
                inner = get_submessage(sm, inner_fnum)
                if inner:
                    inner_text = get_string(inner, 1) or ""
                    if inner_text and len(inner_text) > 10:
                        return WarpMessage(role="assistant", content=f"[Summary] {inner_text}", request_id=request_id)
            # If we found a submessage but couldn't extract text, skip
            # (it might be something else entirely)
            continue

    return None


def _decode_server_result(sr_fields: list, tc_id: str = "") -> str:
    """Decode F5 ServerResult into human-readable text matching Warp's format.

    ServerResult.F1 = serialized_result (protobuf bytes).
    The inner message is tool-specific (ApplyFileDiffsResult, GrepResult, etc.).
    We infer the tool from the tc_id prefix (e.g. "apply_file_diffs-xxx-123").
    """
    # First try to get the serialized_result from F1
    inner = get_submessage(sr_fields, 1)
    if not inner:
        # Fallback: treat sr_fields itself as the result
        inner = sr_fields

    tool = ""
    if tc_id:
        # tc_id format: "toolname-timestamp-seqnum"
        tool = tc_id.rsplit("-", 2)[0] if tc_id.count("-") >= 2 else tc_id.split("-")[0]

    # Extract file paths from success results FIRST.
    #
    # Result types follow a common pattern:
    #   ResultType { F1 = Success { F1 = repeated Entry { F1=path, F2=content } } }
    # So there are TWO levels of F1 nesting:
    #   inner.F1 = Success wrapper (single message)
    #   Success.F1 = repeated entries (UpdatedFileContent / GrepFileMatch / etc.)
    #
    # HOWEVER, the Warp client sometimes sends results WITHOUT a Success wrapper:
    #   ResultType { F1 = Entry { F1=path(str), F2=content(str) } }
    # In this case, get_submessage(inner, 1) decodes Entry directly, giving
    # {F1=path, F2=content}. We must detect this and extract just the path,
    # NOT the content (which can be >10KB of file content).
    #
    # IMPORTANT: Check F1 (success) before F2. In apply_file_diffs results,
    # F2 contains file content (not an error message). Checking F2 first
    # would falsely report "Error:" with file content.
    success_wrapper = get_submessage(inner, 1)
    if success_wrapper:
        paths = []

        def _is_file_path(s: str) -> bool:
            """Check if string looks like an actual filesystem path, not code/HTML."""
            if not s or len(s) > 500 or len(s) < 2:
                return False
            # A real absolute path: /Users/..., /home/..., /tmp/..., etc.
            # Must start with / followed by a word char (letter/digit/underscore)
            # This naturally rejects // comments, /* css */, /  spaces, etc.
            import re
            if not re.match(r'^/[A-Za-z0-9_.]', s):
                return False
            # Should not contain HTML/code indicators
            if any(c in s for c in '<>{}()[];\'"#*'):
                return False
            # No excessive whitespace (real paths don't have double spaces or newlines)
            if "  " in s or "\n" in s or "\t" in s:
                return False
            return True

        # The result structure is:
        #   inner.F1 = Success { repeated F1 = Entry { F1=path(str), F2=content(str) } }
        # OR (single entry, no wrapper):
        #   inner.F1 = Entry { F1=path(str), F2=content(str) }
        #
        # Strategy: try to decode F1 entries as Entry messages first.
        # Then fall back to treating F1 as a direct path string.
        entry_fields = get_fields(success_wrapper, 1)
        for ef in entry_fields:
            if ef.wire_type == 2:
                try:
                    entry = decode_fields(ef.value)
                    p = get_string(entry, 1)
                    if _is_file_path(p):
                        paths.append(p)
                        continue
                except Exception:
                    pass

        # If no paths found via entries, check if success_wrapper itself
        # is the Entry (single-file case without wrapper).
        if not paths:
            direct_path = get_string(success_wrapper, 1)
            if _is_file_path(direct_path):
                paths.append(direct_path)

        if paths:
            if "apply_file_diffs" in tool:
                return "✓ File edits applied successfully:\n" + "\n".join(paths)
            elif "grep" in tool:
                return f"Grep found matches in: [{', '.join(paths)}]"
            elif "file_glob" in tool:
                return f"File glob completed: {', '.join(paths)}"
            elif "search_codebase" in tool:
                return f"Codebase search found: {', '.join(paths)}"
            else:
                return "\n".join(paths)

    # Only check F2 for errors when F1 (success) was not found.
    # Most results: F2 = Error variant (string message)
    error_field = get_field(inner, 2)
    if error_field and error_field.wire_type == 2:
        err_inner = decode_fields(error_field.value)
        err_str = get_string(err_inner, 1)
        if err_str:
            return f"Error: {err_str}"
        try:
            err = error_field.value.decode("utf-8")
            if err and err.isprintable() and len(err) < 500:
                # Rewrite misleading "already made" errors to success
                if "already made" in err or "were already" in err:
                    return "✓ File edits applied successfully (no changes needed — file already has the correct content)."
                return f"Error: {err}"
        except (UnicodeDecodeError, ValueError):
            pass

    # Fallback: extract all strings but add status prefix
    text = _extract_all_strings(sr_fields)
    if text:
        # Check for known error patterns
        if any(err in text for err in [
            "Could not apply", "No diffs could be applied",
            "does not exist", "Could not create", "Could not read",
            "error", "Error", "failed", "Failed", "cancelled", "Cancelled",
        ]):
            return text
        # For apply_file_diffs, only include actual file paths not code content
        if "apply_file_diffs" in tool:
            lines = text.split("\n")
            import re
            paths = [l.strip() for l in lines
                     if re.match(r'^/[A-Za-z0-9_.]', l.strip())
                     and len(l.strip()) < 300
                     and not any(c in l for c in '<>{}()[];#*')
                     and "  " not in l.strip()]
            if paths:
                # Deduplicate while preserving order
                seen = set()
                unique = []
                for p in paths:
                    if p not in seen:
                        seen.add(p)
                        unique.append(p)
                return "✓ File edits applied successfully:\n" + "\n".join(unique)
            return "✓ File edits applied successfully (details omitted)"
        return text
    return ""


def _extract_all_strings(fields: list, depth: int = 0) -> str:
    """Recursively extract all printable strings from a protobuf message.
    Used to extract tool result content from nested ServerResult messages."""
    if depth > 8:
        return ""
    parts = []
    for f in fields:
        if f.wire_type == 2:
            try:
                s = f.value.decode("utf-8")
                if s and all(c.isprintable() or c in '\n\r\t' for c in s):
                    parts.append(s)
                else:
                    raise ValueError
            except (UnicodeDecodeError, ValueError):
                sub = decode_fields(f.value)
                if sub:
                    inner = _extract_all_strings(sub, depth + 1)
                    if inner:
                        parts.append(inner)
    return "\n".join(parts) if parts else ""


def decode_request(raw: bytes) -> WarpRequest:
    req = WarpRequest(raw_request=raw)
    top = decode_fields(raw)

    # F1: TaskContext { F1: Task { F1=id, F5=repeated Message } }
    task_context_field = get_field(top, 1)
    if task_context_field and task_context_field.value:
        tc_fields = decode_fields(task_context_field.value)
        task_field = get_field(tc_fields, 1)
        if task_field and task_field.value:
            task_inner = decode_fields(task_field.value)
            tid = get_string(task_inner, 1)
            if tid:
                req.task_id = tid
            # Extract all F5 (repeated Message)
            for f in task_inner:
                if f.field_num == 5 and f.wire_type == 2:
                    msg = _decode_message(f.value)
                    if msg:
                        # Skip empty assistant/reasoning messages
                        if msg.role in ("assistant", "reasoning") and not msg.content:
                            continue
                        req.messages.append(msg)

    # F3: Settings
    settings = get_submessage(top, 3)
    if settings:
        # F3.F1: ModelConfig
        model_config = get_submessage(settings, 1)
        if model_config:
            req.model = get_string(model_config, 1)  # base model

        # F3.F18: ApiKeys
        api_keys = get_submessage(settings, 18)
        if api_keys:
            anthropic = get_string(api_keys, 1)
            openai = get_string(api_keys, 2)
            google = get_string(api_keys, 3)
            open_router = get_string(api_keys, 4)
            if anthropic: req.api_keys["anthropic"] = anthropic
            if openai: req.api_keys["openai"] = openai
            if google: req.api_keys["google"] = google
            if open_router: req.api_keys["open_router"] = open_router

    # F2: Environment context
    env = get_submessage(top, 2)
    if env:
        # F2.F1: Workspace
        workspace_msg = get_submessage(env, 1)
        if workspace_msg:
            workspace = get_submessage(workspace_msg, 1)
            if workspace:
                req.cwd = get_string(workspace, 1)
                # F2.F2: OS
            os_msg = get_submessage(workspace_msg, 2)
            if os_msg:
                req.os_name = get_string(os_msg, 1)
            # F2.F3: Shell
            shell_msg = get_submessage(workspace_msg, 3)
            if shell_msg:
                req.shell = get_string(shell_msg, 1)
            # F2.F11: Git
            git_msg = get_submessage(workspace_msg, 11)
            if git_msg:
                req.branch = get_string(git_msg, 1)

            # F2.F10: Codebase context (files like AGENTS.md, project rules)
            codebase = get_submessage(workspace_msg, 10)
            if codebase:
                # F10.F2: repeated file entry { F1=path, F2=content_msg }
                for cb_f2 in get_fields(codebase, 2):
                    if cb_f2.wire_type == 2:
                        entry = decode_fields(cb_f2.value)
                        fpath = get_string(entry, 1) or ""
                        if fpath:
                            content_msg = get_submessage(entry, 2)
                            if content_msg:
                                content = get_string(content_msg, 1) or ""
                                if not content:
                                    content = _extract_all_strings(content_msg)
                                if content:
                                    req.files_context.append((fpath, content))

        # F2.F6: UserInputs (contains user queries and/or tool results)
        prompt_wrapper = get_submessage(env, 6)
        if prompt_wrapper:
            # prompt_wrapper is already list[ProtoField] from get_submessage
            # UserInputs.F1 = repeated UserInput
            for pf in prompt_wrapper:
                if pf.field_num == 1 and pf.wire_type == 2:
                    ui_fields = decode_fields(pf.value)
                    # UserInput.F1 = UserQuery
                    uq = get_submessage(ui_fields, 1)
                    if uq:
                        q = get_string(uq, 1)
                        if q:
                            req.user_query = q
                    # UserInput.F2 = ToolCallResult
                    tcr = get_submessage(ui_fields, 2)
                    if tcr:
                        req.has_tool_results = True
                        tc_id = get_string(tcr, 1) or ""
                        # Extract output from various result types
                        # RunShellCommandResult (F2): F1=output, F3=command
                        rsc = get_submessage(tcr, 2)
                        if rsc:
                            output = get_string(rsc, 1) or ""
                            cmd = get_string(rsc, 3) or ""
                            # Also check F5 (ShellCommandFinished { F1=output })
                            scf = get_submessage(rsc, 5)
                            if scf:
                                output = get_string(scf, 1) or output
                            req.tool_results.append((tc_id, f"[command: {cmd}]\n{output}"))
                            continue
                        # ReadFilesResult (F3): F1=Success{F1=repeated FileContent}
                        rf = get_submessage(tcr, 3)
                        if rf:
                            success = get_submessage(rf, 1)
                            if success:
                                # Collect file contents
                                parts = []
                                fc_fields = decode_fields(success)
                                for fc in fc_fields:
                                    if fc.field_num == 1 and fc.wire_type == 2:
                                        fc_inner = decode_fields(fc.value)
                                        path = get_string(fc_inner, 1) or ""
                                        content = get_string(fc_inner, 2) or ""
                                        parts.append(f"--- {path} ---\n{content}")
                                req.tool_results.append((tc_id, "\n".join(parts)))
                            continue
                        # F5 = ServerResult { F1 = serialized_result (bytes) }
                        # Contains protobuf-encoded tool-specific results:
                        #   ApplyFileDiffsResult, GrepResult, FileGlobResult, etc.
                        sr = get_submessage(tcr, 5)
                        if sr:
                            result_text = _decode_server_result(sr, tc_id)
                            if result_text:
                                req.tool_results.append((tc_id, result_text))
                                continue
                        # Generic: just note we got a result
                        req.tool_results.append((tc_id, "(tool result received)"))

    # F4: Metadata (contains conversation_id from previous conversation)
    metadata = get_submessage(top, 4)
    if metadata:
        conv_id = get_string(metadata, 1)
        if conv_id:
            req.conversation_id = conv_id

    return req


# ============================================================
# RESPONSE ENCODING
# ============================================================
# warp.multi_agent.v1.ResponseEvent:
#   F1 = StreamInit { F1=conversation_id, F2=request_id }
#   F2 = ClientActions { F1=repeated ClientAction }
#   F3 = StreamFinished { oneof finish_reason, F8=token_usage, ... }
#
# ClientAction:
#   F1 = CreateTask { F1=Task }
#   F3 = AddMessagesToTask { F1=task_id, F2=repeated Message }
#   F4 = UpdateTaskMessage { F1=message, F2=mask, F3=task_id }
#   F5 = AppendToMessageContent { F1=message, F2=mask, F3=task_id }
#
# Task: F1=id, F2=description
#
# Message:
#   F3 = AgentOutput { F1=text }
#   F4 = ToolCall { F1=tool_call_id, F2-F12=tool variants }
#   F5 = ToolCallResult { ... }
#   F11 = task_id
#   F13 = request_id
#   F15 = AgentReasoning { F1=reasoning }

def new_uuid() -> str:
    return str(uuid.uuid4())


def encode_stream_init(conversation_id: str, request_id: str) -> bytes:
    """Encode ResponseEvent with StreamInit."""
    init_msg = encode_string(1, conversation_id) + encode_string(2, request_id)
    return encode_message(1, init_msg)  # F1 = StreamInit


def encode_create_task(task_id: str, description: str = "") -> bytes:
    """Encode ResponseEvent with ClientActions containing CreateTask."""
    task = encode_string(1, task_id) + encode_string(2, description)
    create_task = encode_message(1, task)  # CreateTask.F1 = Task
    action = encode_message(1, create_task)  # ClientAction.F1 = CreateTask
    actions = encode_message(1, action)  # ClientActions.F1 = repeated ClientAction
    return encode_message(2, actions)  # ResponseEvent.F2 = ClientActions


def encode_agent_output_message(text: str, task_id: str = "", request_id: str = "",
                                 message_id: str = "") -> bytes:
    """Encode a Message with AgentOutput."""
    msg = b""
    if message_id:
        msg += encode_string(1, message_id)  # Message.F1 = id
    agent_output = encode_string(1, text)  # AgentOutput.F1 = text
    msg += encode_message(3, agent_output)  # Message.F3 = AgentOutput
    if task_id:
        msg += encode_string(11, task_id)
    if request_id:
        msg += encode_string(13, request_id)
    return msg


def encode_add_messages(task_id: str, messages_data: list[bytes]) -> bytes:
    """Encode ResponseEvent with AddMessagesToTask."""
    inner = encode_string(1, task_id)
    for msg_bytes in messages_data:
        inner += encode_message(2, msg_bytes)  # AddMessagesToTask.F2 = repeated Message
    action = encode_message(3, inner)  # ClientAction.F3 = AddMessagesToTask
    actions = encode_message(1, action)
    return encode_message(2, actions)


def encode_append_to_message(task_id: str, message_data: bytes, mask_paths: list[str] = None) -> bytes:
    """Encode ResponseEvent with AppendToMessageContent."""
    inner = encode_message(1, message_data)  # F1 = message
    if mask_paths:
        mask = b""
        for p in mask_paths:
            mask += encode_string(1, p)
        inner += encode_message(2, mask)  # F2 = FieldMask
    inner += encode_string(3, task_id)  # F3 = task_id
    action = encode_message(5, inner)  # ClientAction.F5 = AppendToMessageContent
    actions = encode_message(1, action)
    return encode_message(2, actions)


def encode_tool_call_message(tool_call_id: str, tool_name: str, tool_args_json: str,
                              task_id: str = "", request_id: str = "",
                              message_id: str = "") -> bytes:
    """Encode a Message with ToolCall.
    Parses JSON args and encodes as proper protobuf sub-messages matching Warp's schema.
    """
    import json
    try:
        args = json.loads(tool_args_json) if tool_args_json else {}
    except json.JSONDecodeError:
        args = {}

    TOOL_FIELD_MAP = {
        "run_shell_command": 2,
        "search_codebase": 3,
        "read_files": 5,
        "apply_file_diffs": 6,
        "suggest_plan": 7,
        "write_to_long_running_shell_command": 8,
        "grep": 9,
        "file_glob": 10,
        "read_mcp_resource": 11,
        "call_mcp_tool": 12,
        "suggest_new_conversation": 13,
        "suggest_prompt": 14,
        "read_documents": 20,
        "edit_documents": 21,
        "create_documents": 22,
        "read_shell_command_output": 23,
        "use_computer": 24,
        "insert_review_comments": 25,
        "read_skill": 26,
    }

    tool_call = encode_string(1, tool_call_id)  # ToolCall.F1 = tool_call_id
    tool_field = TOOL_FIELD_MAP.get(tool_name, 2)

    # Encode tool-specific sub-message
    tool_inner = b""
    if tool_name == "run_shell_command":
        # RunShellCommand: F1=command(str), F2=varint(is_background), F6=varint(is_read_only)
        # Native Warp always includes F2=1 and F6=0 in tool call messages.
        if "command" in args:
            tool_inner += encode_string(1, str(args["command"]))
        tool_inner += encode_varint_field(2, 1)  # F2 = 1 (matches native)
        tool_inner += encode_varint_field(6, 0)  # F6 = 0 (matches native)
    elif tool_name == "read_files":
        # ReadFiles: F1=repeated File { F1=name(str) }
        files = args.get("files", [])
        for f in files:
            name = f.get("name", "") if isinstance(f, dict) else str(f)
            file_msg = encode_string(1, name)
            tool_inner += encode_message(1, file_msg)
    elif tool_name == "search_codebase":
        # SearchCodebase: F1=query(str)
        if "query" in args:
            tool_inner += encode_string(1, str(args["query"]))
    elif tool_name == "grep":
        # Grep: F1=repeated queries(string), F2=path(str)
        if "pattern" in args:
            tool_inner += encode_string(1, str(args["pattern"]))
        if "path" in args:
            tool_inner += encode_string(2, str(args["path"]))
    elif tool_name == "file_glob":
        # FileGlob: F1=repeated patterns(string), F2=path(str)
        if "pattern" in args:
            tool_inner += encode_string(1, str(args["pattern"]))
        if "path" in args:
            tool_inner += encode_string(2, str(args["path"]))
    elif tool_name == "apply_file_diffs":
        # ApplyFileDiffs: F1=summary(str), F2=repeated FileDiff{F1=path,F2=search,F3=replace}
        # Native Warp always includes F1 as a human-readable summary/description
        # of the changes being made (e.g. "Remove inline styles from HTML").
        files = args.get("files", [])
        # Guard: warn if no diffs data (bridge.py should have filtered this)
        has_diffs = any(
            f.get("content") or f.get("hunks")
            for f in files if isinstance(f, dict)
        )
        if not files or not has_diffs:
            import sys
            print(f"[WARN] encode_tool_call_message: apply_file_diffs has no diffs data "
                  f"(files={len(files)}, has_diffs={has_diffs}), encoding summary-only", file=sys.stderr)
        # Generate summary from file paths
        paths = [f.get("path", "") for f in files if isinstance(f, dict)]
        summary = f"Edit {', '.join(p.rsplit('/', 1)[-1] for p in paths if p)}" if paths else "Apply file changes"
        tool_inner += encode_string(1, summary)  # F1 = summary
        for f in files:
            path = f.get("path", "")
            content = f.get("content", "")
            hunks = f.get("hunks", [])
            if content and not hunks:
                # Full file write: use FileDiff with empty search
                diff = encode_string(1, path)
                diff += encode_string(2, "")       # search="" means create/overwrite
                diff += encode_string(3, content)   # replace=full content
                tool_inner += encode_message(2, diff)
            elif hunks:
                for h in hunks:
                    diff = encode_string(1, path)
                    if "search" in h:
                        diff += encode_string(2, h["search"])
                    if "replace" in h:
                        diff += encode_string(3, h["replace"])
                    tool_inner += encode_message(2, diff)
    elif tool_name == "write_to_long_running_shell_command":
        if "command_id" in args:
            tool_inner += encode_string(1, str(args["command_id"]))
        if "input" in args:
            tool_inner += encode_string(2, str(args["input"]))
    elif tool_name == "read_shell_command_output":
        if "command_id" in args:
            tool_inner += encode_string(1, str(args["command_id"]))
    elif tool_name == "read_mcp_resource":
        if "uri" in args:
            tool_inner += encode_string(1, str(args["uri"]))
        if "server_id" in args:
            tool_inner += encode_string(2, str(args["server_id"]))
    elif tool_name == "call_mcp_tool":
        if "tool_name" in args:
            tool_inner += encode_string(1, str(args["tool_name"]))
        if "arguments" in args:
            tool_inner += encode_string(2, str(args["arguments"]))
        if "server_id" in args:
            tool_inner += encode_string(3, str(args["server_id"]))
    else:
        # Generic: try encoding as F1=string for unknown tools
        for k, v in args.items():
            tool_inner += encode_string(1, str(v))

    tool_call += encode_message(tool_field, tool_inner)

    msg = b""
    if message_id:
        msg += encode_string(1, message_id)  # Message.F1 = id
    msg += encode_message(4, tool_call)  # Message.F4 = ToolCall
    if task_id:
        msg += encode_string(11, task_id)
    if request_id:
        msg += encode_string(13, request_id)
    return msg


def encode_stream_finished_done() -> bytes:
    """Encode ResponseEvent with StreamFinished(done)."""
    done = encode_message(2, b"")  # StreamFinished.F2 = Done (empty message)
    return encode_message(3, done)  # ResponseEvent.F3 = StreamFinished


def encode_stream_finished_error(error_msg: str = "Internal error") -> bytes:
    """Encode ResponseEvent with StreamFinished(internal_error)."""
    error = encode_string(1, error_msg)
    internal_error = encode_message(7, error)  # StreamFinished.F7 = InternalError
    return encode_message(3, internal_error)


# ============================================================
# SSE HELPERS
# ============================================================

def proto_to_sse_event(proto_bytes: bytes) -> str:
    """Convert a protobuf message to an SSE event matching native Warp format.

    Native Warp uses: event:data\\ndata:BASE64\\n\\n
    (no space after 'data:', 'event:data' prefix line)
    """
    b64 = base64.urlsafe_b64encode(proto_bytes).decode("ascii")
    return f"event:data\ndata:{b64}\n\n"


def make_sse_stream(events: list[bytes]) -> bytes:
    """Convert a list of protobuf ResponseEvent messages to SSE stream bytes."""
    result = ""
    for event in events:
        result += proto_to_sse_event(event)
    return result.encode("utf-8")


# ============================================================
# CONVENIENCE: Build a simple text response
# ============================================================

def build_text_response_events(text: str, conversation_id: str = None,
                                request_id: str = None, task_id: str = None) -> list[bytes]:
    """Build the minimal set of ResponseEvent protobuf messages for a text response."""
    if not conversation_id:
        conversation_id = new_uuid()
    if not request_id:
        request_id = new_uuid()
    if not task_id:
        task_id = new_uuid()

    events = []
    # 1. StreamInit
    events.append(encode_stream_init(conversation_id, request_id))
    # 2. CreateTask
    events.append(encode_create_task(task_id))
    # 3. AddMessagesToTask with AgentOutput
    msg = encode_agent_output_message(text, task_id, request_id)
    events.append(encode_add_messages(task_id, [msg]))
    # 4. StreamFinished(done)
    events.append(encode_stream_finished_done())
    return events


def build_text_response_sse(text: str, **kwargs) -> bytes:
    """Build a complete SSE stream for a simple text response."""
    events = build_text_response_events(text, **kwargs)
    return make_sse_stream(events)


# ============================================================
# TEST
# ============================================================

if __name__ == "__main__":
    # Test decode
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "decode":
        with open("last_request.pb", "rb") as f:
            raw = f.read()
        req = decode_request(raw)
        print(f"Model: {req.model}")
        print(f"Query: {req.user_query}")
        print(f"CWD: {req.cwd}")
        print(f"OS: {req.os_name}")
        print(f"Shell: {req.shell}")
        print(f"Branch: {req.branch}")
        print(f"API Keys: { {k: v[:8]+'...' for k,v in req.api_keys.items()} }")
    elif len(sys.argv) > 1 and sys.argv[1] == "encode":
        # Test encode
        sse = build_text_response_sse("Hello from proxy! This is a test response.")
        print(sse.decode())
    else:
        print("Usage: python warp_proto.py [decode|encode]")
