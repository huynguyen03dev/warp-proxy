# r2ghidra Analysis Notes — Warp Binary

## Environment

- **r2**: 6.0.5 (darwin-arm-64)
- **Plugin**: r2ghidra + r2ghidra-sleigh (installed via r2pm)
- **Binary**: `/Applications/Warp.app/Contents/MacOS/stable` (~267MB Mach-O arm64)
- **Decompiler command**: `pd:g` (alias for `pdg`)

## Quick Reference

```bash
# List symbols matching a pattern (fast, no analysis needed)
r2 -q -c 'is~tool_call_result' "/Applications/Warp.app/Contents/MacOS/stable"

# Extract strings matching a pattern
strings "/Applications/Warp.app/Contents/MacOS/stable" | grep -E 'pattern'

# Decompile a specific function by address (seek + analyze function + decompile)
r2 -q -c 's 0x100125d00; af; pd:g' "/Applications/Warp.app/Contents/MacOS/stable"

# Strip ANSI colors from output
... | sed 's/\x1b\[[0-9;]*m//g'

# Disassemble instead of decompile (sometimes more useful)
r2 -q -c 's 0x100125d00; af; pdf' "/Applications/Warp.app/Contents/MacOS/stable"
```

## Tips for This Binary

1. **DO NOT run `afl` (analyze all functions)** — binary is 267MB, takes forever and likely OOMs.
2. **Use `is~pattern`** to find symbols — Rust symbols are mangled but contain readable names like `tool_call_result`, `ReadFilesResult`, `summariz`.
3. **Use `af` only on the target function** — seek to address first with `s addr`, then `af` to analyze just that function.
4. **31-case switch table** in `convert_tool_call_result_to_input` (at `0x102d81248`) — r2ghidra can't recover the jump table. Each case handles a different tool result type. Better to decompile the individual `try_from` functions instead.
5. **Individual try_from functions** are much cleaner to decompile:

## Key Function Addresses

| Address | Symbol (demangled) | Description |
|---|---|---|
| `0x102d81248` | `convert_tool_call_result_to_input` | Main 31-case switch dispatcher |
| `0x102c82b94` | `convert_tool_call_result_to_inputs` (closure) | Plural variant |
| `0x100123db0` | `RequestCommandOutputResult::try_from` | RunShellCommand result |
| `0x100125d00` | `RequestFileEditsResult::try_from` | ApplyFileDiffs result |
| `0x1001266c0` | `WriteToLongRunningShellCommandResult::try_from` | Long-running command result |
| `0x100126a04` | `CallMCPToolResult::try_from` | MCP tool call result |
| `0x100126d04` | `ReadSkillResult::try_from` | Skill read result |
| `0x100126fdc` | `ReadShellCommandOutputResult::try_from` | Shell command output result |
| `0x1001273b4` | `RequestComputerUseResult::try_from` | Computer use result |
| `0x10012755c` | `UseComputerResult::try_from` | Computer use result (alt) |

## Key Protobuf Types (from strings)

### Package: `warp.multi_agent.v1`

**Top-level messages:**
- `Message` — conversation message wrapper
- `Request` — client→server request
- `Task` — task container with messages

**Message variants (oneof):**
- `AgentOutput` — LLM text output
- `AgentReasoning` — reasoning/thinking
- `ToolCallResult` — tool execution result (has `tool_call_id`, `context`, `result`)
- `ServerEvent` — server-side event
- `UserQuery` — user input
- `SystemQuery` — system message
- `Summarization` — summarization message
- `CodeReview` — code review data
- `WebSearch` — web search
- `InvokeSkill` — skill invocation
- `UpdateTodos` — todo list operations
- `DebugOutput` — debug info
- `ArtifactEvent` — artifact creation
- `PlainText` / `Error` / `CommandNotFound`
- `ExecutedShellCommand` / `RunningShellCommand`
- `DiffSet` / `DocumentContent`
- `LongRunningCommandSnapshot` / `CommandFinished`

**ToolCallResult.result variants:**
- `ServerResult` — has `serialized_result` field (protobuf-encoded)
- `SubagentResult` — from sub-agents

**Request.Input variants (tool calls):**
- `RunShellCommand` — `uses_pager`, `wait_until_complete_value`, `is_read_only`
- `SearchCodebase` — `codebase_path`, `path_filters`
- `ReadFiles` — file paths
- `ApplyFileDiffs` — `new_files`, `deleted_files`, `v4a_updates`
- `FileGlobV2` — `max_matches`, `max_depth`, `min_depth`, `search_dir`
- `SuggestPlan` / `SuggestCreatePlan`
- `ReadMcpResource` / `CallMcpTool`
- `WriteToLongRunningShellCommand`
- `SuggestNewConversation`
- `SuggestPrompt`
- `OpenCodeReview` / `InitProject`
- `ReadDocuments` / `EditDocuments` / `CreateDocuments`
- `ReadShellCommandOutput`
- `UseComputer` / `RequestComputerUse`
- `InsertReviewComments`
- `ReadSkill`
- `Cancel`
- `SummarizeConversation` — summarization trigger

**Tool Result types:**
- `RunShellCommandResult` — `result`
- `ReadFilesResult` — has 3 variants: `TextFilesSuccess` (files[]), `AnyFilesSuccess`, `Error`
- `GrepResult`
- `FileGlobResult`
- `SearchCodebaseResult`
- `ApplyFileDiffsResult` — success has `UpdatedFileContent` (files, deleted_files, v4a updates)
- `CallMcpToolResult`
- `ReadMcpResourceResult`
- `SuggestPromptResult`
- `WriteTo LongRunningShellCommandResult`
- `SuggestNewConversationResult`
- `ShellCommandFinished`
- `UseComputerResult` / `RequestComputerUseResult`
- `ReadDocumentsResult` / `EditDocumentsResult` / `CreateDocumentsResult`
- `ReadShellCommandOutputResult`
- `InsertReviewCommentsResult`
- `ReadSkillResult`

**ReadFilesResult detail:**
- `TextFilesSuccess` — `files[]` with `TextContent { content, mime_type }`
- `AnyFilesSuccess` — `Binary { data }` for non-text files
- `Error` — error message

### Summarization

**Message types:**
- `Message.Summarization` — wrapper with `summary_type`
- `Message.Summarization.ToolCallResultSummary` — summarized tool output
- `Message.Summarization.ConversationSummary` — `summary` text + `token_count`
- `Message.SummarizeConversation` — triggers summarization

**Request types:**
- `Request.Input.SummarizeConversation` — `prompt` field

**Feature flags:**
- `SummarizationViaMessageReplacement` — feature flag enabling new approach
- `supports_summarization_via_message_replacement` — client capability field
- `SummarizationCancellation Confirmation` — UI confirmation dialog

**Summarization flow:**
- `StartNewConversation` — `start_from_message_id`
- `MoveMessagesToNewTask` — `source_task_id`, `last_message_id`, `expected_message_count`, `replacement_messages`
- `summarize_after_fork` — config for post-fork summarization
- `summarization_prompt` — the prompt used for summarization
- `initial_prompt` — initial conversation prompt

**UI strings:**
- "Conversation summarized"
- "Summarizing conversation..."
- "Summarizing command output..."
- "Cancel summarization"
- "Continue summarization"
- "Cancel summarization? Summarization is already running. If you cancel now, the request may still incur cost, any progress so far will be lost, and restarting will take longer."

**Related config:**
- `summarize_after_fork` — bool
- `summarization_prompt` — string
- `initial_prompt` — string

### InputContext (sent with every request)
- `directory` — working directory
- `shell` — shell type
- `current_time`
- `codebases` — codebase info
- `project_rules` — .rules files
- `git` — git context
- `updated_skills_context`
- `executed_shell_commands` — recent commands
- `selected_text`
- `images` — attached images
- `files` — attached files

### ConversationUsageMetadata
- `context_window_usage` — how full the context is
- `credits_spent`
- `token_usage` — with `warp_tokens` and `byok_tokens` breakdown
- `tool_usage_metadata` — per-tool stats
- `summarized` — bool, whether conversation was summarized

### ToolUsageMetadata
- `run_command_stats`
- `read_files_stats`
- `search_codebase_stats`
- `grep_stats`
- `file_glob_stats`
- `apply_file_diff_stats`
- `write_to_long_running_shell_command_stats`
- `read_mcp_resource_stats`
- `call_mcp_tool_stats`
- `suggest_plan_stats`
- `suggest_create_plan_stats`
- `read_shell_command_output_stats`
- `use_computer_stats`

### Source file paths found in binary
- `app/src/ai/agent/api/convert_conversation.rs` — main conversion logic
- `app/src/ai/blocklist/summarization_cancel_dialog.rs` — summarization cancel UI

---

## Detailed Analysis

### 1. ToolCallResult / ReadFilesResult Handling

**`convert_tool_call_result_to_input`** (at `0x102d81248`):
- Main dispatcher — 31-case switch table mapping each tool result type to its handler
- r2ghidra can't fully recover the jump table due to complexity
- Source: `app/src/ai/agent/api/convert_conversation.rs`

**`RequestCommandOutputResult::try_from`** (at `0x100123db0`) — RunShellCommand:
- Handles 3 variants based on the first field value (discriminant):
  - **Case 0 (Success)**: Copies result string, exit code, output buffer. Sets a boolean flag (pager info). Copies 10+ fields from input to output struct.
  - **Case 1 (Error/Timeout?)**: Similar to case 0 but with additional buffer allocation for shell command output. Handles an extra field (field 0xb = pager/long output indicator).
  - **Case 2 (No result)**: Sets a default/empty value from a static constant.
  - **Default (Case 3+)**: Copies error message string + metadata.

**`RequestFileEditsResult::try_from`** (at `0x100125d00`) — ApplyFileDiffs:
- 3 variants:
  - **Case 0 (Success)**: Iterates over updated files list (stride 0x78 = 120 bytes per file), builds result with file paths, diff hunks, deleted files info. Sets result type tag = 8.
  - **Case 1 (No result/pending)**: Returns empty/default.
  - **Default (Error)**: Copies error message + metadata string.

**ReadFilesResult** — 3 sub-variants:
- `TextFilesSuccess` — files[] with `content` (string) + `mime_type`
- `AnyFilesSuccess` — `Binary { data }` for binary files
- `Error` — error message string
- **Key finding**: ReadFilesResult is received as a `ToolCallResult` with `ServerResult.serialized_result`. The proxy never sees this via F2.F6 because Warp processes it client-side via the server API, not through the local proxy path. This is why we rewrite `read_files` to `run_shell_command(cat ...)`.

### 2. Protobuf Schema (Reconstructed)

```protobuf
// Package: warp.multi_agent.v1

message Request {
  message Input {
    oneof input {
      RunShellCommand run_shell_command = ?;
      SearchCodebase search_codebase = ?;
      ReadFiles read_files = ?;
      ApplyFileDiffs apply_file_diffs = ?;
      FileGlobV2 file_glob_v2 = ?;
      SuggestPlan suggest_plan = ?;
      SuggestCreatePlan suggest_create_plan = ?;
      ReadMcpResource read_mcp_resource = ?;
      CallMcpTool call_mcp_tool = ?;
      WriteToLongRunningShellCommand write_to_long_running_shell_command = ?;
      SuggestNewConversation suggest_new_conversation = ?;
      SuggestPrompt suggest_prompt = ?;
      OpenCodeReview open_code_review = ?;
      InitProject init_project = ?;
      ReadDocuments read_documents = ?;
      EditDocuments edit_documents = ?;
      CreateDocuments create_documents = ?;
      ReadShellCommandOutput read_shell_command_output = ?;
      UseComputer use_computer = ?;
      RequestComputerUse request_computer_use = ?;
      InsertReviewComments insert_review_comments = ?;
      ReadSkill read_skill = ?;
      Cancel cancel = ?;
      SummarizeConversation summarize_conversation = ?;
      ToolCallResult tool_call_result = ?;  // client → server result
    }
  }
}

message RunShellCommand {
  string command = ?;
  bool uses_pager = ?;
  int32 wait_until_complete_value = ?;
  bool is_read_only = ?;
}

message ReadFiles {
  // file paths to read
}

message ApplyFileDiffs {
  repeated NewFile new_files = ?;
  repeated string deleted_files = ?;
  repeated V4aFileUpdate v4a_updates = ?;
}

message FileGlobV2 {
  int32 max_matches = ?;
  int32 max_depth = ?;
  int32 min_depth = ?;
  string search_dir = ?;
}

message SearchCodebase {
  string codebase_path = ?;
  repeated string path_filters = ?;
}

message SummarizeConversation {
  string prompt = ?;
}

// ----- Results -----

message RunShellCommandResult {
  string result = ?;
}

message ReadFilesResult {
  oneof result {
    TextFilesSuccess text_files_success = ?;
    AnyFilesSuccess any_files_success = ?;
    Error error = ?;
  }

  message TextFilesSuccess {
    repeated FileContent files = ?;
  }
  message AnyFilesSuccess {
    bytes data = ?;  // Binary content
  }
  message Error {
    string message = ?;
  }
}

message FileContent {
  string file_path = ?;
  string content = ?;
  string mime_type = ?;
  FileContentLineRange line_range = ?;
}

message FileContentLineRange {
  int32 start = ?;
  int32 end = ?;
}

message ApplyFileDiffsResult {
  oneof result {
    Success success = ?;
    Error error = ?;
  }
  message Success {
    repeated UpdatedFileContent updated_files = ?;
    repeated DeletedFile deleted_files = ?;
    repeated V4aFileUpdate v4a_updates = ?;
  }
  message UpdatedFileContent {
    string file_path = ?;
    bool was_edited_by_user = ?;
  }
}

message GrepResult {
  message Success {
    repeated GrepFileMatch matched_files = ?;
  }
}

message GrepFileMatch {
  string file_path = ?;
  repeated MatchedLine matched_lines = ?;
}

message FileGlobResult {
  message Success {
    repeated FileGlobMatch matched_files = ?;
  }
}

message FileGlobMatch {
  string file_path = ?;
}

// ----- Messages -----

message Message {
  string task_id = ?;
  string request_id = ?;
  int64 timestamp = ?;
  bytes server_message_data = ?;
  repeated Citation citations = ?;
  oneof message {
    AgentOutput agent_output = ?;
    AgentReasoning agent_reasoning = ?;
    ToolCallResult tool_call_result = ?;
    ServerEvent server_event = ?;
    UserQuery user_query = ?;
    SystemQuery system_query = ?;
    Summarization summarization = ?;
    CodeReview code_review = ?;
    WebSearch web_search = ?;
    InvokeSkill invoke_skill = ?;
    UpdateTodos update_todos = ?;
    DebugOutput debug_output = ?;
    ArtifactEvent artifact_event = ?;
    PlainText plain_text = ?;
    Error error = ?;
    CommandNotFound command_not_found = ?;
    ExecutedShellCommand executed_shell_command = ?;
    RunningShellCommand running_shell_command = ?;
    DiffSet diff_set = ?;
    DocumentContent document_content = ?;
    LongRunningCommandSnapshot long_running_command_snapshot = ?;
    CommandFinished command_finished = ?;
    SummarizeConversation summarize_conversation = ?;
  }
}

message ToolCallResult {
  string tool_call_id = ?;
  string context = ?;
  oneof result {
    ServerResult server_result = ?;
    SubagentResult subagent_result = ?;
  }
}

message ServerResult {
  bytes serialized_result = ?;  // protobuf-encoded tool result
}

message SubagentResult {
  string payload = ?;
  repeated Page pages = ?;
}

// ----- Summarization -----

message Summarization {
  oneof summary_type {
    ToolCallResultSummary tool_call_result_summary = ?;
    ConversationSummary conversation_summary = ?;
  }
}

message ToolCallResultSummary {
  // summarized version of a tool call result
}

message ConversationSummary {
  string summary = ?;
  int32 token_count = ?;
}

// ----- Task Management -----

message Task {
  repeated string dependencies = ?;
  repeated Message messages = ?;
  string summary = ?;
  bytes server_data = ?;
}

// ----- Conversation Operations -----

// Server → Client operations (via ServerEvent or direct):
message StartNewConversation {
  string start_from_message_id = ?;
}

message MoveMessagesToNewTask {
  string source_task_id = ?;
  string last_message_id = ?;
  int32 expected_message_count = ?;
  repeated Message replacement_messages = ?;  // summarized messages
}

message CreateTask { ... }
message AddMessagesToTask { repeated Message messages = ?; }
message UpdateTaskMessage { ... }
message AppendToMessageContent { ... }
message UpdateTaskSummary { ... }
message UpdateTaskDescription { ... }

// ----- Context / Metadata -----

message InputContext {
  string directory = ?;
  string shell = ?;
  string current_time = ?;
  repeated Codebase codebases = ?;
  repeated string project_rules = ?;
  GitContext git = ?;
  string updated_skills_context = ?;
  repeated ExecutedShellCommand executed_shell_commands = ?;
  string selected_text = ?;
  repeated Image images = ?;
  repeated FileContent files = ?;
}

message ConversationUsageMetadata {
  float context_window_usage = ?;
  float credits_spent = ?;
  bool summarized = ?;
  TokenUsage token_usage = ?;
  ToolUsageMetadata tool_usage_metadata = ?;
}

message TokenUsage {
  int32 warp_tokens = ?;
  int32 byok_tokens = ?;
  repeated TokenUsageByCategory warp_token_usage_by_category = ?;
  repeated TokenUsageByCategory byok_token_usage_by_category = ?;
}

// Client capability negotiation:
message ClientCapabilities {
  bool supports_summarization_via_message_replacement = ?;
}
```

### 3. Summarization Logic

**How it works:**

1. **Trigger**: When context window gets too full (`context_window_usage` approaches limit), Warp client sends `SummarizeConversation` request to the server with a `prompt` field.

2. **Feature flag**: `SummarizationViaMessageReplacement` — controls the summarization approach:
   - Client advertises support via `supports_summarization_via_message_replacement` field in the request
   - When enabled, server uses message replacement instead of starting a new conversation

3. **Server-side flow** (two approaches):
   - **Old approach** — `StartNewConversation`: Server tells client to start fresh from a specific `start_from_message_id`, losing prior context
   - **New approach** — `MoveMessagesToNewTask`: Server creates a new task with `replacement_messages` (summarized versions of the original messages). Fields:
     - `source_task_id` — original task
     - `last_message_id` — last message to summarize up to
     - `expected_message_count` — how many messages were summarized
     - `replacement_messages` — the condensed message list

4. **Summarization types** (in `Message.Summarization`):
   - `ToolCallResultSummary` — individual tool call results are summarized (e.g., a 50KB cat output becomes a short summary)
   - `ConversationSummary` — entire conversation thread is summarized with `summary` text + `token_count`

5. **Client-side config**:
   - `summarize_after_fork` — whether to summarize when forking a conversation
   - `summarization_prompt` — the prompt template used for summarization
   - `initial_prompt` — the initial conversation prompt

6. **UI flow**:
   - Shows "Summarizing conversation..." status
   - User can cancel via `SummarizationCancelDialog`
   - Cancel warning: "If you cancel now, the request may still incur cost, any progress so far will be lost"
   - After completion: "Conversation summarized" indicator + `context-window-summarized.svg` icon
   - `ConversationUsageMetadata.summarized = true` is set

7. **Key insight for proxy**: Summarization is handled entirely by the Warp server. The proxy doesn't need to implement it — it happens transparently. However, if BYOK model context windows are smaller, summarization may trigger earlier or not at all (since the server doesn't know the BYOK model's context limit). The `context_window_usage` metric is server-computed based on Warp's own model limits.
