# Warp AI Multi-Agent Protocol

Reverse-engineered protobuf protocol for Warp terminal's AI agent system.

## Endpoint

```
POST https://app.warp.dev/ai/multi-agent
Content-Type: application/x-protobuf
Response: text/event-stream (SSE with URL-safe base64-encoded protobuf)
```

> **Note**: SSE payloads use **URL-safe base64** (`-_` alphabet), not standard base64 (`+/`).

---

## Request: `warp.multi_agent.v1.Request`

```protobuf
message Request {
  TaskContext task_context = 1;  // Full conversation history
  Input input = 2;              // Current user input + environment
  Settings settings = 3;        // Model config, API keys, feature flags
  Metadata metadata = 4;        // Conversation ID, key-value pairs
}
```

### F1: TaskContext

Contains the full conversation history (assistant outputs, tool calls, tool results).
**User queries are NOT stored here** — they only arrive via `Input.F6`.

```protobuf
message TaskContext {
  Task task = 1;
}

message Task {
  string id = 1;                // Task UUID
  string description = 2;      // Task description
  repeated Message messages = 5; // Conversation history
}
```

### Message

Each message in the conversation is one of:

```protobuf
message Message {
  string id = 1;                    // Message UUID
  UserQuery user_query = 2;         // User text (rarely in history)
  AgentOutput agent_output = 3;     // Assistant text chunk
  ToolCall tool_call = 4;           // Tool invocation
  ToolCallResult tool_call_result = 5; // Tool execution result
  string task_id = 11;             // Parent task ID
  string request_id = 13;          // Request that generated this
  AgentReasoning reasoning = 15;    // Thinking/reasoning text
}
```

> **Important**: Warp stores each text chunk as a separate Message.
> A single assistant response may produce 5+ Message entries with `F3` (AgentOutput).
> These must be merged when converting to OpenAI format.

### F2: Input

```protobuf
message Input {
  WorkspaceContext workspace = 1;  // CWD, OS, shell, git, codebase
  UserInputs user_inputs = 6;     // Current query or tool results
}
```

#### WorkspaceContext (F2.F1)

```protobuf
message WorkspaceContext {
  Workspace workspace = 1;    // F1.F1 = cwd, F1.F2 = home_dir
  OS os = 2;                  // F2.F1 = os_name (e.g. "MacOS")
  Shell shell = 3;            // F3.F1 = shell_name, F3.F2 = version
  Timestamp timestamp = 4;    // F4.F1 = seconds, F4.F2 = nanos
  ProxyProject proxy_project = 8; // F8.F1 = name, F8.F2 = path
  CodebaseContext codebase = 10;   // F10 = project files (AGENTS.md, etc.)
  Git git = 11;               // F11.F1 = branch
}
```

#### CodebaseContext (F2.F1.F10)

Contains project files like AGENTS.md and project rules that Warp injects into the LLM context.

```protobuf
message CodebaseContext {
  string repo_root = 1;            // Repository root path
  repeated FileEntry files = 2;    // Project files
}

message FileEntry {
  string path = 1;                 // Absolute file path
  FileContent content = 2;         // File content (may be nested sub-message)
}
```

> **Important**: The content field (F2.F2) may be a nested sub-message rather than a
> direct string. Use `get_string` first, fall back to recursive string extraction.

#### UserInputs (F2.F6)

Contains either a user query OR tool call results (never both).

```protobuf
message UserInputs {
  repeated UserInput inputs = 1;
}

message UserInput {
  // oneof:
  UserQuery user_query = 1;          // New user message
  ToolCallResult tool_call_result = 2; // Result from tool execution
}

message UserQuery {
  string query = 1;    // User's text
  string context = 3;  // Additional context (often empty)
  int32 type = 4;      // Query type flag
}
```

#### ToolCallResult (F2.F6.F1.F2)

```protobuf
message ToolCallResult {
  string tool_call_id = 1;              // Matches ToolCall.tool_call_id
  RunShellCommandResult shell_result = 2;
  ReadFilesResult read_result = 3;
  // Other result types for grep, file_glob, etc.
}

message RunShellCommandResult {
  string output = 1;
  string command = 3;
  ShellCommandFinished finished = 5;  // F5.F1 = final output
}

message ReadFilesResult {
  ReadFilesSuccess success = 1;  // F1.F1 = repeated FileContent
}

message FileContent {
  string path = 1;
  string content = 2;
}
```

### F3: Settings

```protobuf
message Settings {
  ModelConfig model_config = 1;
  bool feature_2 = 2;
  bool feature_3 = 3;
  // ... various feature flags (F2-F17, F21-F23)
  ApiKeys api_keys = 18;
}

message ModelConfig {
  string model = 1;           // e.g. "gemini-3-pro", "auto-genius"
  string cli_agent = 4;       // e.g. "cli-agent-auto"
  string computer_use = 5;    // e.g. "computer-use-agent-auto"
}

message ApiKeys {
  string anthropic = 1;
  string openai = 2;
  string google = 3;
  string open_router = 4;
}
```

### F4: Metadata

```protobuf
message Metadata {
  string conversation_id = 1;       // UUID, persists across turns
  repeated KeyValue entries = 2;     // Key-value metadata
}

message KeyValue {
  string key = 1;
  Value value = 2;
}
```

Known metadata keys:
- `entrypoint`: `USER_INITIATED` (F2.F3)
- `is_auto_resume_after_error`: varint 0/1 (F2.F4)
- `is_autodetected_user_query`: varint 0/1 (F2.F4)

---

## Response: SSE Stream of `ResponseEvent`

Each `data:` line contains a URL-safe base64-encoded protobuf:

```protobuf
message ResponseEvent {
  StreamInit stream_init = 1;
  ClientActions client_actions = 2;
  StreamFinished stream_finished = 3;
}
```

### StreamInit (F1)

First event in every response.

```protobuf
message StreamInit {
  string conversation_id = 1;
  string request_id = 2;
}
```

### ClientActions (F2)

Contains one or more actions to apply:

```protobuf
message ClientActions {
  repeated ClientAction actions = 1;
}

message ClientAction {
  // oneof:
  CreateTask create_task = 1;
  AddMessagesToTask add_messages = 3;
  UpdateTaskMessage update_message = 4;
  AppendToMessageContent append_content = 5;
}
```

#### CreateTask (F2.F1.F1)

Only sent for new conversations (first request in a task).

```protobuf
message CreateTask {
  Task task = 1;  // Task.F1 = id
}
```

#### AddMessagesToTask (F2.F1.F3)

```protobuf
message AddMessagesToTask {
  string task_id = 1;
  repeated Message messages = 2;
}
```

#### AppendToMessageContent (F2.F1.F5)

Used for streaming text chunks:

```protobuf
message AppendToMessageContent {
  Message message = 1;     // Contains the delta
  FieldMask mask = 2;      // e.g. ["agent_output.text"]
  string task_id = 3;
}
```

### StreamFinished (F3)

Last event in every response.

```protobuf
message StreamFinished {
  // oneof:
  Done done = 2;                    // Normal completion
  InternalError internal_error = 7; // Error { F1 = error_message }
  TokenUsage token_usage = 8;
}
```

---

## Tool Calls

### ToolCall Message (F4)

```protobuf
message ToolCall {
  string tool_call_id = 1;           // Unique ID for matching results
  RunShellCommand run_shell = 2;
  SearchCodebase search = 3;
  ReadFiles read_files = 5;
  ApplyFileDiffs apply_diffs = 6;
  SuggestPlan suggest_plan = 7;
  Grep grep = 9;
  FileGlob file_glob = 10;
  ReadMcpResource mcp_resource = 11;
  CallMcpTool mcp_tool = 12;
}
```

#### Tool sub-messages

```protobuf
message RunShellCommand { string command = 1; }
message SearchCodebase { string query = 1; }
message ReadFiles { repeated File files = 1; }
message File { string name = 1; }
message Grep { repeated string queries = 1; string path = 2; }
message FileGlob { repeated string patterns = 1; string path = 2; }
message ApplyFileDiffs {
  string summary = 1;
  repeated FileDiff diffs = 2;    // F2: { F1=path, F2=search, F3=replace }
  repeated NewFile new_files = 3; // F3: { F1=path, F2=content }
}
```

---

## Conversation Flow

```
Turn 1 (new conversation):
  Request:  F1=(empty), F2.F6=[UserQuery], F4.F1=(new conv_id)
  Response: StreamInit → CreateTask → AddMessages(AgentOutput) → [ToolCall] → StreamFinished

Turn 2 (tool results):
  Request:  F1.F1.F5=[prev assistant+toolcall msgs], F2.F6=[ToolCallResult×N], F4.F1=(same conv_id)
  Response: StreamInit → AddMessages(AgentOutput) → [more ToolCalls] → StreamFinished

Turn 3 (user follow-up):
  Request:  F1.F1.F5=[all prev msgs], F2.F6=[UserQuery], F4.F1=(same conv_id)
  Response: StreamInit → AddMessages(AgentOutput) → StreamFinished
```

Key observations:
- **User queries are NOT in TaskContext history** — only in `Input.F6`
- **Warp stores each text chunk as separate Message** — must merge consecutive assistant messages *within the same turn* (same `request_id` F13), but NOT across turns
- **Messages are grouped by `request_id` (F13)** — each unique F13 value represents one turn (one LLM request/response cycle). Adjacent messages with different F13 values belong to different turns and must become separate assistant messages in OpenAI format
- **AgentOutput.F1 can be a sub-message** (thinking/internal/summarized) instead of a plain string — must recursively extract printable strings from nested fields
- **task_id and conversation_id must be reused** for follow-up requests (no CreateTask on follow-ups)
- **Base64 encoding is URL-safe** — byte 47 (`/`) is invalid, use `-_` alphabet
- **F2.F10 (Codebase context)** contains AGENTS.md and project rules — must be injected into LLM context as a system message

---

## Known Gaps & Edge Cases

### Resolved

| Issue | Root Cause | Fix |
|---|---|---|
| All assistant turns merged into one message | Grouped by role only, ignored F13 request_id | Group by F13 to split turns |
| Lost summarized/nested AgentOutput content | `get_string(ao,1)` returns empty when F1 is sub-message, skipped extraction | Try sub-message string extraction when get_string fails or returns short garbage |
| AGENTS.md never sent to LLM | F2.F10 parsed into local variable then discarded | Save to `req.files_context`, inject as system message |
| Empty assistant messages add noise | Nested sub-messages with only metadata (varints) decoded as empty content | Filter out empty assistant messages at decode time |
| `read_files` results missing | Warp processes ReadFilesResult client-side, never sends via F2.F6 | Rewrite `read_files` → `run_shell_command(cat ...)` |
| `apply_file_diffs` success not recognized | Raw strings without status indicator | `_decode_server_result()` formats output matching Warp native: `"File edits completed: <paths>"` |
| Conversation looping | Multiple causes: missing tool results, placeholder text | SQLite store for tool outputs + F5 ServerResult decoder |
| AgentReasoning (F15) mixed into assistant text | Thinking/scratchpad decoded as `role="assistant"` | Decode as `role="reasoning"`, filter from OpenAI messages |
| Summarization messages not decoded | `Message.Summarization` type returns None from decoder | Try multiple field numbers, extract ConversationSummary text as `[Summary]` |
| User queries lost across turns | Warp's TaskContext history stores empty `F3=str('')` at user turn positions but drops the actual query text | Persist user queries in SQLite keyed by `(conversation_id, request_id)`, re-inject at correct turn boundary |
| "Error: already made" causes LLM retry | Warp returns `"Error: The changes were already made"` for no-op edits, LLM sees "Error" and panics | Rewrite to `"✓ File edits applied successfully (no changes needed)"` at both proto decode and history levels |
| `apply_file_diffs` paths include code comments | JS comments (`// ...`) and CSS comments (`/* ... */`) pass path regex | Strict `_is_file_path()` validator rejects comments, HTML tags, URL-like strings |

### Remaining (low priority)

| Issue | Description | Workaround |
|---|---|---|
| `read_files` tool result has `[command: cat ...]` prefix | LLM sees command prefix instead of raw file content | Works in practice, LLM understands the format |
| MCP/ComputerUse/SubagentResult untested | Field numbers mapped from binary analysis, not verified with live data | Falls back to F5 ServerResult generic decoder |
| `apply_file_diffs` accepts wrong parameter names silently | LLM sometimes uses `field_1` instead of `files` — Warp still returns success/no-op | No validation possible at proxy level (Warp handles the actual tool execution) |
