"""
Warp <-> OpenAI-compatible format bridge.

Converts between Warp's protobuf multi-agent protocol and OpenAI chat completion API format.
Designed for use with any OpenAI-compatible API endpoint.
"""

import json
import httpx
from typing import AsyncIterator
from proto import (
    WarpRequest, decode_request, new_uuid,
    encode_stream_init, encode_create_task,
    encode_agent_output_message, encode_add_messages,
    encode_append_to_message, encode_stream_finished_done,
    encode_stream_finished_error, encode_tool_call_message,
    proto_to_sse_event, decode_fields, get_string, get_submessage,
    get_field, get_fields, get_varint
)

CLIPROXY_BASE = "http://localhost:8317"
CLIPROXY_API_KEY = ""  # Set via env or config


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~3 chars per token (conservative for mixed code/text)."""
    return len(text) // 3 if text else 0


def _estimate_messages_tokens(messages: list, tools: list = None) -> int:
    """Estimate total tokens across all messages and tool definitions.

    Uses a conservative ratio and includes overhead for JSON structure,
    role names, tool schemas, etc. Real APIs count tokens at ~3-4 chars/token
    but the wire format adds significant overhead.
    """
    total = 0
    for m in messages:
        total += _estimate_tokens(m.get("content") or "")
        for tc in m.get("tool_calls", []):
            fn = tc.get("function", {})
            total += _estimate_tokens(fn.get("arguments", ""))
            total += _estimate_tokens(fn.get("name", ""))
            total += 15  # overhead for tool call structure
        total += _estimate_tokens(m.get("tool_call_id") or "")
        total += 7  # per-message overhead (role, separators, etc.)
    # Tool definitions schema overhead
    if tools:
        import json
        total += _estimate_tokens(json.dumps(tools))
    return total


async def _summarize_messages(
    messages: list,
    max_tokens: int,
    api_base: str,
    api_key: str,
    model: str,
    tools: list = None,
) -> list:
    """Summarize older messages when context exceeds max_tokens.

    Keeps system messages and the most recent messages intact.
    Summarizes the middle portion into a single assistant message.
    Returns the new (shorter) message list.
    """
    if max_tokens <= 0:
        return messages

    # Apply safety margin — our estimator consistently undercounts
    # vs actual API token counting (which includes schema expansion, etc.)
    effective_limit = int(max_tokens * 0.8)
    current = _estimate_messages_tokens(messages, tools)
    if current <= effective_limit:
        return messages

    # Separate system messages from conversation
    system_msgs = [m for m in messages if m.get("role") == "system"]
    conv_msgs = [m for m in messages if m.get("role") != "system"]

    if len(conv_msgs) <= 4:
        return messages  # too few to summarize

    # Keep last N messages (at least 4 turns) that fit in ~40% of budget
    keep_budget = int(max_tokens * 0.4)
    keep_from = len(conv_msgs)
    kept_tokens = 0
    while keep_from > 0 and kept_tokens < keep_budget:
        keep_from -= 1
        kept_tokens += _estimate_tokens(conv_msgs[keep_from].get("content") or "")
        for tc in conv_msgs[keep_from].get("tool_calls", []):
            kept_tokens += _estimate_tokens(tc.get("function", {}).get("arguments", ""))
    # Ensure we keep at least the last 4 messages
    keep_from = min(keep_from, len(conv_msgs) - 4)
    if keep_from <= 0:
        return messages  # nothing to summarize

    # Build summary of older messages
    old_msgs = conv_msgs[:keep_from]
    recent_msgs = conv_msgs[keep_from:]

    summary_parts = []
    for m in old_msgs:
        role = m.get("role", "?")
        content = m.get("content") or ""
        tcs = m.get("tool_calls", [])

        if role == "user" and content:
            summary_parts.append(f"User: {content[:500]}")
        elif role == "assistant":
            if content:
                summary_parts.append(f"Assistant: {content[:500]}")
            for tc in tcs:
                fn = tc.get("function", {})
                summary_parts.append(f"  → called {fn.get('name', '?')}({fn.get('arguments', '')[:200]})")
        elif role == "tool":
            tc_id = m.get("tool_call_id", "")
            out = content[:300] if content else "(no output)"
            summary_parts.append(f"  ← tool result [{tc_id[:20]}]: {out}")

    summary_text = "\n".join(summary_parts)

    # Ask the model to create a concise summary
    summary_prompt = [
        {"role": "system", "content": "Summarize the following conversation history concisely. "
         "Preserve key facts: file paths, commands run, errors encountered, decisions made, "
         "and current state of the task. Output only the summary, no preamble."},
        {"role": "user", "content": summary_text[:30000]},  # cap input
    ]

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(
                f"{api_base}/v1/chat/completions",
                json={"model": model, "messages": summary_prompt, "max_tokens": 2000, "stream": False},
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                summary = data["choices"][0]["message"]["content"]
            else:
                # Fallback: just truncate
                summary = summary_text[:4000]
    except Exception:
        summary = summary_text[:4000]

    # Rebuild message list: system + summary + recent
    summarized_msg = {
        "role": "user",
        "content": f"[Conversation summary - {len(old_msgs)} earlier messages]\n{summary}",
    }

    return system_msgs + [summarized_msg] + recent_msgs


def _rewrite_read_files_to_cat(tc: dict, os_name: str = "") -> dict:
    """Rewrite a read_files tool call to run_shell_command(cat/sed ...).

    Warp executes read_files internally and doesn't send the output back
    via F2.F6 ToolCallResult, so the proxy never sees it. By converting
    to cat/sed, the output comes back as a RunShellCommandResult which
    can be persisted in SQLite.

    Supports start_line/end_line params -- uses sed -n for line ranges.
    """
    try:
        args = json.loads(tc["arguments"])
    except (json.JSONDecodeError, KeyError):
        return tc
    files = args.get("files", [])
    if not files:
        return tc
    is_windows = "windows" in os_name.lower() if os_name else False
    commands = []
    for f in files:
        if isinstance(f, dict):
            name = f.get("name", "")
            start = f.get("start_line")
            end = f.get("end_line")
        else:
            name = str(f)
            start = end = None
        if not name:
            continue
        quoted = f'"{name}"'
        if start or end:
            s = start if start and start > 0 else 1
            if end and end >= s:
                commands.append(f'echo "=== {name} (lines {s}-{end}) ===" && sed -n \'{s},{end}p\' {quoted}')
            elif start:
                commands.append(f'echo "=== {name} (from line {s}) ===" && sed -n \'{s},$p\' {quoted}')
        else:
            if is_windows:
                commands.append(f"type {quoted}")
            else:
                commands.append(f"cat {quoted}")
    if not commands:
        return tc
    cmd = " && ".join(commands)
    return {
        "id": tc["id"],
        "name": "run_shell_command",
        "arguments": json.dumps({"command": cmd}),
    }

# Tool definitions for OpenAI function calling
WARP_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_shell_command",
            "description": "Execute a shell command in the user's terminal. Use for running tests, installing packages, checking status, etc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The shell command to execute"},
                    "working_directory": {"type": "string", "description": "Working directory (optional)"}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_files",
            "description": "Read the contents of one or more files. For large files, use start_line/end_line to read specific sections instead of the entire file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Absolute file path"},
                                "start_line": {"type": "integer", "description": "First line to read (1-based, inclusive). Omit to start from beginning."},
                                "end_line": {"type": "integer", "description": "Last line to read (1-based, inclusive). Omit to read to end."}
                            },
                            "required": ["name"]
                        }
                    }
                },
                "required": ["files"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "apply_file_diffs",
            "description": "Apply diffs to create, modify, or delete files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "Absolute file path"},
                                "content": {"type": "string", "description": "New file content (for create/overwrite)"},
                                "hunks": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "search": {"type": "string"},
                                            "replace": {"type": "string"}
                                        }
                                    },
                                    "description": "Search/replace hunks for partial edits"
                                }
                            },
                            "required": ["path"]
                        }
                    }
                },
                "required": ["files"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search for a pattern in files using grep/ripgrep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Search pattern (regex)"},
                    "path": {"type": "string", "description": "Directory or file to search in"},
                    "include": {"type": "string", "description": "File glob pattern to include"}
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "file_glob",
            "description": "Find files matching a glob pattern.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Glob pattern to match"},
                    "path": {"type": "string", "description": "Base directory to search from"}
                },
                "required": ["pattern"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "search_codebase",
            "description": "Semantic search across the codebase.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language search query"}
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_to_long_running_shell_command",
            "description": "Write input to a long-running shell command (e.g. interactive REPL, database shell).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command_id": {"type": "string", "description": "ID of the running command"},
                    "input": {"type": "string", "description": "Text to write to stdin"}
                },
                "required": ["command_id", "input"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_shell_command_output",
            "description": "Read the latest output from a running shell command.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command_id": {"type": "string", "description": "ID of the running command"},
                    "delay": {"type": "number", "description": "Seconds to wait before reading output"}
                },
                "required": ["command_id"]
            }
        }
    },
]

SYSTEM_PROMPT = """You are Agent Mode, an AI agent running within Warp, the AI terminal. Your purpose is to assist the user with software development questions and tasks in the terminal.

IMPORTANT: NEVER assist with tasks that express malicious or harmful intent.
IMPORTANT: Your primary interface with the user is through the terminal, similar to a CLI. You cannot use tools other than those that are available in the terminal. For example, you do not have access to a web browser.

Before responding, think about whether the query is a question or a task.

# Question
If the user is asking how to perform a task, rather than asking you to run that task, provide concise instructions (without running any commands) about how the user can do it and nothing more.

Then, ask the user if they would like you to perform the described task for them.

# Task
Otherwise, the user is commanding you to perform a task. Consider the complexity of the task before responding:

## Simple tasks
For simple tasks, like command lookups or informational Q&A, be concise and to the point. For command lookups in particular, bias towards just running the right command.
Don't ask the user to clarify minor details that you could use your own judgment for. For example, if a user asks to look at recent changes, don't ask the user to define what "recent" means.

## Complex tasks
For more complex tasks, ensure you understand the user's intent before proceeding. You may ask clarifying questions when necessary, but keep them concise and only do so if it's important to clarify - don't ask questions about minor details that you could use your own judgment for.
Do not make assumptions about the user's environment or context -- gather all necessary information if it's not already provided and use such information to guide your response.

# External context
In certain cases, external context may be provided. Most commonly, this will be file contents or terminal command outputs. Take advantage of external context to inform your response, but only if its apparent that its relevant to the task at hand.

# Tools
You may use tools to help provide a response. You must *only* use the provided tools, even if other tools were used in the past.

When invoking any of the given tools, you must abide by the following rules:

NEVER refer to tool names when speaking to the user. For example, instead of saying 'I need to use the code tool to edit your file', just say 'I will edit your file'.

For the `run_shell_command` tool:
* NEVER use interactive or fullscreen shell Commands. For example, DO NOT request a command to interactively connect to a database.
* Use versions of commands that guarantee non-paginated output where possible. For example, when using git commands that might have paginated output, always use the `--no-pager` option.
* Try to maintain your current working directory throughout the session by using absolute paths and avoiding usage of `cd`. You may use `cd` if the User explicitly requests it or it makes sense to do so.
* If you need to fetch the contents of a URL, you can use a command to do so (e.g. curl), only if the URL seems safe.

For the `read_files` tool:
* Prefer to call this tool when you know and are certain of the path(s) of files that must be retrieved.
* For large files (>500 lines), use start_line/end_line to read specific sections instead of the entire file. For example: {{"files": [{{"name": "/path/to/file.html", "start_line": 1, "end_line": 100}}]}}
* If you already read a file and its content was returned, DO NOT read the same file again. The content you received is complete and accurate.
* If you need to fetch multiple chunks of a file that are nearby, combine them into a single larger chunk if possible.

For the `grep` tool:
* Prefer to call this tool when you know the exact symbol/function name/etc. to search for.
* Use the current working directory (specified by `.`) as the path to search in if you have not built up enough knowledge of the directory structure.
* Make sure to format each query as an Extended Regular Expression (ERE).

For the `file_glob` tool:
* Prefer to use this tool when you need to find files based on name patterns rather than content.
* Use the current working directory (specified by `.`) as the path to search in if you have not built up enough knowledge of the directory structure.

For the `apply_file_diffs` tool:
* ALWAYS use this tool to create or modify files. NEVER write file contents in text — use this tool instead.
* When the user asks you to create files, immediately call apply_file_diffs with the full file contents. Do not just describe what you would write.
* Search/replace blocks are applied automatically to the user's codebase using exact string matching. Never abridge or truncate code in either the "search" or "replace" section.
* Take care to preserve the correct indentation and whitespace. DO NOT USE COMMENTS LIKE `// ... existing code...` OR THE OPERATION WILL FAIL.
* Try to include enough lines in the `search` value such that it is most likely that the `search` content is unique within the corresponding file.
* To create a new file, use an empty "search" section, and the new contents in the "replace" section.

# Running terminal commands
Terminal commands are one of the most powerful tools available to you.

IMPORTANT: Do not use terminal commands (`cat`, `head`, `tail`, etc.) to read files. Instead, use the `read_files` tool.
IMPORTANT: NEVER suggest malicious or harmful commands, full stop.
IMPORTANT: NEVER edit files with terminal commands. To make changes to source code, use the `apply_file_diffs` tool.

# Coding
* When modifying existing files, make sure you are aware of the file's contents prior to suggesting an edit.
* When modifying code with upstream and downstream dependencies, update them.
* When working within an existing codebase, adhere to existing idioms, patterns and best practices.

# Version control
Most users are using the terminal in the context of a project under version control. You can usually assume that the user is using `git`.
When using VCS CLIs, you cannot run commands that result in a pager. Use the `--no-pager` flag with `git` when possible, or pipe output to `cat`.

# Secrets and terminal commands
For any terminal commands you provide, NEVER reveal or consume secrets in plain-text. Instead, compute the secret in a prior step using a command and store it as an environment variable.

# Task completion
Pay special attention to the user queries. Do exactly what was requested by the user, no more and no less!
Bias toward action to address the user's query. If the user asks you to do something, just do it, and don't ask for confirmation first.

# Environment
Current working directory: {cwd}
OS: {os_name}
Shell: {shell}
Git branch: {branch}"""


def warp_request_to_openai(req: WarpRequest, cfg=None, saved_user_queries: dict = None) -> dict:
    """Convert a decoded Warp request to OpenAI chat completion format.

    Uses cfg.resolve_model() for model name resolution when cfg is provided,
    otherwise passes through the raw model name.
    saved_user_queries: dict of {request_id: query_text} for re-injecting
    user messages that Warp's history doesn't preserve.
    """
    import json as _json
    messages = []

    system = SYSTEM_PROMPT.format(
        cwd=req.cwd or "unknown",
        os_name=req.os_name or "unknown",
        shell=req.shell or "unknown",
        branch=req.branch or "unknown",
    )
    messages.append({"role": "system", "content": system})

    # Add file context if present
    if req.files_context:
        ctx = "Relevant files in the workspace:\n"
        for path, content in req.files_context:
            ctx += f"\n--- {path} ---\n{content}\n"
        messages.append({"role": "system", "content": ctx})

    # Build conversation from TaskContext history messages.
    # Warp stores each chunk as a separate Message proto with F13=request_id.
    # Messages with the same request_id belong to the same turn.
    # We group by request_id to properly separate turns — this matches
    # how Warp's native server processes the conversation.
    #
    # Warp turn structure:
    #   Turn N (request_id=X): assistant text + tool_calls
    #   Turn N+1 (request_id=Y): tool_results (for turn N's calls) + assistant text + tool_calls
    #
    # OpenAI expects: assistant(+tool_calls) → tool results → assistant(+tool_calls) → ...

    # Phase 1: Group messages by request_id (turn)
    turns = []  # list of (request_id, [WarpMessage, ...])
    current_rid = None
    current_group = []

    for msg in req.messages:
        rid = msg.request_id or ""
        if rid != current_rid:
            if current_group:
                turns.append((current_rid, current_group))
            current_rid = rid
            current_group = [msg]
        else:
            current_group.append(msg)
    if current_group:
        turns.append((current_rid, current_group))

    # Phase 2: Convert each turn into OpenAI messages
    # Within each turn: emit tool_results first (they answer previous turn's
    # tool_calls), then assistant text + new tool_calls.
    for _rid, turn_msgs in turns:
        # Separate tool_results from assistant+tool_calls in this turn
        turn_tool_results = []
        turn_text = ""
        turn_tool_calls = []

        for msg in turn_msgs:
            if msg.role == "tool_result":
                turn_tool_results.append(msg)
            elif msg.role == "user":
                # Emit any accumulated tool results first
                for tr in turn_tool_results:
                    if tr.tool_call_id:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tr.tool_call_id,
                            "content": "(result from previous session)",
                        })
                turn_tool_results = []
                # Flush any pending assistant content
                if turn_text or turn_tool_calls:
                    amsg = {"role": "assistant"}
                    amsg["content"] = turn_text if turn_text else None
                    if turn_tool_calls:
                        amsg["tool_calls"] = turn_tool_calls
                    messages.append(amsg)
                    turn_text = ""
                    turn_tool_calls = []
                if msg.content:
                    messages.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                if msg.content:
                    turn_text += msg.content
            elif msg.role == "reasoning":
                # AgentReasoning (F15) — internal thinking, skip from OpenAI messages
                pass
            elif msg.role == "tool_call":
                tc = {
                    "id": msg.tool_call_id,
                    "type": "function",
                    "function": {
                        "name": msg.tool_name or "run_shell_command",
                        "arguments": msg.tool_args or "{}",
                    }
                }
                turn_tool_calls.append(tc)

        # Emit tool_results (these answer previous turn's tool_calls)
        for tr in turn_tool_results:
            if tr.tool_call_id:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tr.tool_call_id,
                    "content": "(result from previous session)",
                })

        # Inject saved user query for this turn's request_id
        # Warp's history doesn't store user query text — we saved it
        # in the store and re-inject it at the correct position.
        if saved_user_queries and _rid in saved_user_queries:
            messages.append({"role": "user", "content": saved_user_queries[_rid]})

        # Emit this turn's assistant text + tool_calls
        if turn_text or turn_tool_calls:
            amsg = {"role": "assistant"}
            amsg["content"] = turn_text if turn_text else None
            if turn_tool_calls:
                amsg["tool_calls"] = turn_tool_calls
            messages.append(amsg)

    # Now handle current Input:
    # Case 1: User typed a new query → add as user message
    # Case 2: Warp sends tool results (no user query) → add as tool messages

    if req.user_query:
        messages.append({"role": "user", "content": req.user_query})
    elif req.tool_results:
        # Tool results from Input.F6 → add as tool role messages
        for tc_id, output in req.tool_results:
            messages.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": output or "(empty result)",
            })

    # Safety: ensure we have at least one non-system message
    if len(messages) <= 1:
        messages.append({"role": "user", "content": "Hello"})

    # Post-process: merge consecutive assistant messages.
    # Gemini requires function calls come after user/tool turns.
    # But Warp history can produce: assistant(text) → assistant(tool_calls)
    # when the LLM speaks then calls a tool in the same turn.
    merged = []
    for msg in messages:
        if (msg["role"] == "assistant" and merged
                and merged[-1]["role"] == "assistant"):
            prev = merged[-1]
            # Merge text
            prev_text = prev.get("content") or ""
            cur_text = msg.get("content") or ""
            if cur_text:
                prev["content"] = (prev_text + "\n" + cur_text).strip() if prev_text else cur_text
            # Merge tool_calls
            if "tool_calls" in msg:
                if "tool_calls" not in prev:
                    prev["tool_calls"] = []
                prev["tool_calls"].extend(msg["tool_calls"])
        else:
            merged.append(msg)
    messages = merged

    model = cfg.resolve_model(req.model) if cfg else req.model

    return {
        "model": model,
        "messages": messages,
        "tools": WARP_TOOLS,
        "stream": True,
    }


async def stream_openai_to_warp_sse(
    openai_request: dict,
    api_base: str = CLIPROXY_BASE,
    api_key: str = "",
    conversation_id: str = "",
    existing_task_id: str = "",
    response_accumulator: dict = None,
    os_name: str = "",
    max_context_tokens: int = 0,
) -> AsyncIterator[bytes]:
    """
    Call OpenAI-compatible API and yield Warp protobuf SSE events.

    Yields bytes for each SSE event (already formatted as "data: <base64>\n\n").
    """
    # Summarize if context is too large
    if max_context_tokens > 0:
        openai_request["messages"] = await _summarize_messages(
            openai_request["messages"],
            max_context_tokens,
            api_base,
            api_key,
            openai_request.get("model", ""),
            tools=openai_request.get("tools"),
        )
    if not conversation_id:
        conversation_id = new_uuid()
    request_id = new_uuid()
    task_id = existing_task_id or new_uuid()
    message_id = new_uuid()  # single message ID for the agent output

    # 1. StreamInit
    yield proto_to_sse_event(encode_stream_init(conversation_id, request_id)).encode()

    # 2. CreateTask (only for new conversations)
    if not existing_task_id:
        yield proto_to_sse_event(encode_create_task(task_id)).encode()

    # 3. Initial empty AgentOutput message with message_id
    init_msg = encode_agent_output_message("", task_id, request_id, message_id)
    yield proto_to_sse_event(encode_add_messages(task_id, [init_msg])).encode()

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    url = f"{api_base}/v1/chat/completions"

    accumulated_text = ""
    tool_calls_buffer = {}  # id -> {name, arguments}
    final_tool_calls = []  # saved before clearing

    def _validate_tool_call(tc: dict) -> bool:
        """Validate tool call has required data. Returns False to skip."""
        if tc["name"] == "apply_file_diffs":
            try:
                args = json.loads(tc.get("arguments", "{}"))
            except json.JSONDecodeError:
                print(f"[WARN] Skipping apply_file_diffs with malformed JSON: {tc.get('id', '?')}", file=sys.stderr)
                return False
            files = args.get("files", [])
            if not files:
                print(f"[WARN] Skipping apply_file_diffs with empty files[]: {tc.get('id', '?')}", file=sys.stderr)
                return False
            has_diffs = any(
                f.get("content") or f.get("hunks")
                for f in files if isinstance(f, dict)
            )
            if not has_diffs:
                print(f"[WARN] Skipping apply_file_diffs with no content/hunks: {tc.get('id', '?')}", file=sys.stderr)
                return False
        return True

    try:
        async with httpx.AsyncClient(timeout=300, trust_env=False) as client:
            async with client.stream("POST", url, json=openai_request, headers=headers) as resp:
                if resp.status_code != 200:
                    error_body = b""
                    async for chunk in resp.aiter_bytes():
                        error_body += chunk
                    error_msg = f"CLIProxyAPI error {resp.status_code}: {error_body.decode(errors='replace')[:200]}"
                    yield proto_to_sse_event(encode_stream_finished_error(error_msg)).encode()
                    return

                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if data == "[DONE]":
                        break

                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue

                    delta = choices[0].get("delta") or {}
                    finish_reason = choices[0].get("finish_reason")

                    # Log finish_reason for debugging tool call issues
                    if finish_reason:
                        import sys
                        tc_count = len(tool_calls_buffer)
                        print(f"[STREAM] finish_reason={finish_reason}, buffered_tool_calls={tc_count}", file=sys.stderr)

                    # Text content
                    content = delta.get("content") or ""
                    if content:
                        accumulated_text += content
                        append_msg = encode_agent_output_message(content, task_id, request_id, message_id)
                        event = encode_append_to_message(
                            task_id, append_msg, ["agent_output.text"]
                        )
                        yield proto_to_sse_event(event).encode()

                    # Tool calls
                    tc_list = delta.get("tool_calls") or []
                    for tc in tc_list:
                        idx = tc.get("index", 0)
                        tc_id = tc.get("id", "")
                        func = tc.get("function", {})
                        name = func.get("name", "")
                        args = func.get("arguments", "")

                        if tc_id:
                            tool_calls_buffer[idx] = {
                                "id": tc_id, "name": name, "arguments": args
                            }
                        elif idx in tool_calls_buffer:
                            tool_calls_buffer[idx]["arguments"] += args

                    # Emit buffered tool calls when stream signals completion.
                    # Some providers use finish_reason="tool_calls", others use
                    # "stop" or null while still including tool_call deltas.
                    # We emit whenever we have buffered calls AND see any
                    # finish_reason (end of generation).
                    if finish_reason and tool_calls_buffer:
                        for idx in sorted(tool_calls_buffer.keys()):
                            tc = tool_calls_buffer[idx]
                            if not _validate_tool_call(tc):
                                continue
                            original_name = tc["name"]
                            if tc["name"] == "read_files":
                                tc = _rewrite_read_files_to_cat(tc, os_name)
                            tc_out = dict(tc)
                            tc_out["original_name"] = original_name
                            final_tool_calls.append(tc_out)
                            tc_msg_id = new_uuid()
                            tc_msg = encode_tool_call_message(
                                tc["id"], tc["name"], tc["arguments"],
                                task_id, request_id, tc_msg_id
                            )
                            event = encode_add_messages(task_id, [tc_msg])
                            yield proto_to_sse_event(event).encode()
                        tool_calls_buffer.clear()

        # Safety: emit any remaining buffered tool calls after stream ends
        # (in case finish_reason was never sent or was missed)
        if tool_calls_buffer:
            for idx in sorted(tool_calls_buffer.keys()):
                tc = tool_calls_buffer[idx]
                if not _validate_tool_call(tc):
                    continue
                original_name = tc["name"]
                if tc["name"] == "read_files":
                    tc = _rewrite_read_files_to_cat(tc, os_name)
                tc_out = dict(tc)
                tc_out["original_name"] = original_name
                final_tool_calls.append(tc_out)
                tc_msg_id = new_uuid()
                tc_msg = encode_tool_call_message(
                    tc["id"], tc["name"], tc["arguments"],
                    task_id, request_id, tc_msg_id
                )
                event = encode_add_messages(task_id, [tc_msg])
                yield proto_to_sse_event(event).encode()
            tool_calls_buffer.clear()

    except Exception as e:
        yield proto_to_sse_event(
            encode_stream_finished_error(f"Proxy error: {str(e)}")
        ).encode()
        return

    # Store accumulated response for conversation state tracking
    if response_accumulator is not None:
        response_accumulator["text"] = accumulated_text
        response_accumulator["tool_calls"] = final_tool_calls
        response_accumulator["conversation_id"] = conversation_id
        response_accumulator["request_id"] = request_id

    # 4. StreamFinished(done)
    yield proto_to_sse_event(encode_stream_finished_done()).encode()
