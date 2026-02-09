# Warp BYOK Proxy

Chuyển hướng (route) các yêu cầu AI của Warp terminal thông qua bất kỳ API nào tương thích với OpenAI. Giúp vượt qua các giới hạn BYOK phía máy chủ của Warp bằng cách chặn (intercept) lưu lượng protobuf qua mitmproxy và chuyển tiếp đến backend API của riêng bạn.

## Cách Hoạt Động (How It Works)

```
Warp App → mitmproxy (chặn /ai/multi-agent)
             ├── Giải mã request protobuf
             ├── Chuyển đổi sang định dạng OpenAI chat completion
             ├── Gọi API của bạn (OpenRouter, local LLM, v.v.)
             ├── Chuyển đổi phản hồi về định dạng Warp protobuf SSE
             └── Trả về Warp ← full tính năng agent working!
```

## Cài đặt nhanh (Local)

```bash
pip install mitmproxy httpx pyyaml
cp config.example.yml config.yml
# Chỉnh sửa config.yml với thông tin API key của bạn

# Chạy proxy
mitmdump -s src/warp_proxy/addon.py --mode regular --listen-port 8080
```

### Chạy Warp qua Proxy

**macOS:**
```bash
HTTPS_PROXY=http://127.0.0.1:8080 open /Applications/Warp.app
```

**Windows (PowerShell):**
```powershell
$env:HTTPS_PROXY = "http://127.0.0.1:8080"
& "$env:LOCALAPPDATA\Programs\Warp\Warp.exe"
```

**Windows (CMD):**
```cmd
set HTTPS_PROXY=http://127.0.0.1:8080
"%LOCALAPPDATA%\Programs\Warp\Warp.exe"
```

**Linux:**
```bash
HTTPS_PROXY=http://127.0.0.1:8080 warp-terminal
```

## Triển khai trên VPS (Docker)

```bash
cp config.example.yml config.yml
# Chỉnh sửa config.yml với thông tin API key

docker compose up -d --build

# Lấy chứng chỉ CA để cài vào máy client
scp ./data/mitmproxy/mitmproxy-ca-cert.pem you@client:~/Downloads/
```

### Tin cậy chứng chỉ CA (Trust CA Certificate)

mitmproxy cần giải mã HTTPS traffic. Trong lần chạy đầu tiên, nó sẽ tạo một chứng chỉ CA tại `data/mitmproxy/mitmproxy-ca-cert.pem`. Chứng chỉ này cần được "trust" (tin cậy) trên bất kỳ máy client nào kết nối qua proxy.

Chứng chỉ sẽ được lưu giữ qua các lần restart container nhờ `./data` bind mount.

**macOS:**
```bash
sudo security add-trusted-cert -d -r trustRoot \
  -k /Library/Keychains/System.keychain ~/Downloads/mitmproxy-ca-cert.pem
```

**Windows (Admin PowerShell):**
```powershell
certutil -addstore Root mitmproxy-ca-cert.pem
```

**Linux (Debian/Ubuntu):**
```bash
sudo cp mitmproxy-ca-cert.pem /usr/local/share/ca-certificates/mitmproxy.crt
sudo update-ca-certificates
```

### Kết nối Warp đến VPS Proxy

**macOS:**
```bash
HTTPS_PROXY=http://user:pass@VPS_IP:8080 open /Applications/Warp.app
```

**Windows (PowerShell):**
```powershell
$env:HTTPS_PROXY = "http://user:pass@VPS_IP:8080"
& "$env:LOCALAPPDATA\Programs\Warp\Warp.exe"
```

**Windows (CMD):**
```cmd
set HTTPS_PROXY=http://user:pass@VPS_IP:8080
"%LOCALAPPDATA%\Programs\Warp\Warp.exe"
```

**Linux:**
```bash
HTTPS_PROXY=http://user:pass@VPS_IP:8080 warp-terminal
```

> Thay thế `user:pass` bằng thông tin đăng nhập `proxy_auth` trong `config.yml`. Bỏ qua `user:pass@` nếu proxy không cấu hình xác thực.

## Cấu hình (config.yml)

Mọi cấu hình nằm trong `config.yml` (xem file mẫu `config.example.yml`). Cấu hình được **hot-reload** mỗi request — không cần khởi động lại proxy sau khi sửa.

```yaml
api:
  base_url: http://localhost:8317
  key: your-api-key

proxy_auth:
  user: ""
  pass: ""

model_override: ""

model_mappings:
  "auto*": gemini-2.5-pro
  "gpt*": gpt-5.3-codex
  "*sonnet*": claude-sonnet-4-20250514
  "*opus*": claude-opus-4

max_context_tokens: 120000
debug: false
passthrough: false
```

| Trường | Mô tả |
|---|---|
| `api.base_url` | OpenAI-compatible API base URL |
| `api.key` | API key để xác thực |
| `proxy_auth.user/pass` | Thông tin đăng nhập proxy (tùy chọn, khuyến nghị cho VPS) |
| `model_override` | Buộc TẤT CẢ request dùng model này (bỏ qua mapping) |
| `model_mappings` | Map tên model Warp → target model. Hỗ trợ wildcard (`*`, `?`). Khớp chính xác trước, sau đó wildcard theo thứ tự. |
| `max_context_tokens` | Giới hạn token ngữ cảnh. Khi vượt quá, tin nhắn cũ sẽ được tóm tắt. Mặc định: 120000. Đặt 0 để tắt. |
| `debug` | Bật debug logging vào `data/debug.log` |
| `passthrough` | Chế độ nghiên cứu: chỉ log/decode traffic, chuyển tiếp request gốc đến API thực của Warp (không qua CLIProxyAPI). |

## Tính năng

- **Full conversation context** — lưu tool outputs vào SQLite qua các turns, mô phỏng stateful server của Warp
- **Warp's official system prompt** — sử dụng prompt "Agent Mode" gốc để có hành vi chuẩn xác
- **Tool calls** — hỗ trợ shell commands, đọc/ghi file, grep, glob, search codebase
- **Multi-turn agentic workflows** — streaming responses với đầy đủ lịch sử
- **Wildcard model mapping** — ví dụ `gpt*` → `gpt-5.3-codex`, `*sonnet*` → `claude-sonnet-4`
- **Hot-reloadable config** — sửa `config.yml` không cần restart proxy
- **BYOK UI patch** — gỡ bỏ giới hạn server-side khi chọn model
- **Proxy authentication** — bảo mật cho triển khai trên VPS với user/pass auth

## Cấu trúc dự án

```
├── config.example.yml       # Cấu hình mẫu
├── config.yml               # Cấu hình của bạn (gitignored)
├── docker-compose.yml       # Docker deployment
├── src/warp_proxy/
│   ├── proto.py             # Protobuf encoder/decoder cho giao thức Warp
│   ├── bridge.py            # Converter giữa Warp protobuf ↔ OpenAI chat completion
│   ├── addon.py             # mitmproxy addon (entry point)
│   ├── config.py            # YAML config loader với hot reload
│   └── store.py             # SQLite store để persist tool output & user queries
├── deploy/
│   ├── Dockerfile           # mitmproxy container
│   ├── entrypoint.sh        # Container entrypoint
│   └── nginx-host.conf      # Nginx TCP passthrough (tùy chọn)
├── docs/
│   └── protocol.md          # Reverse-engineered protobuf schema
└── scripts/
    └── capture_response.py  # Debug: capture raw Warp responses
```

## Các vấn đề đã biết (Known Issues)

Dự án này đang trong giai đoạn nghiên cứu/phát triển tích cực. Mặc dù các tính năng cốt lõi đã hoạt động, bạn có thể gặp các trường hợp edge case do sự phức tạp của việc dịch ngược giao thức stateful của Warp sang một proxy stateless.

### 1. Mất Context trong các cuộc hội thoại dài (Context Loss)
Giao thức của Warp là stateful (server nhớ toàn bộ hội thoại), trong khi proxy này là stateless. Lịch sử hội thoại được tái tạo từ `TaskContext` protobuf trong mỗi request. Tuy nhiên, Warp **không gửi query của user** trong lịch sử (chỉ gửi phản hồi của assistant).
*   **Giải pháp:** User queries được lưu vào database SQLite nội bộ (`tool_store.db`) và chèn lại vào lịch sử tin nhắn trong quá trình tái tạo.
*   **Hạn chế:** Chỉ hoạt động với các cuộc hội thoại bắt đầu *sau khi* tính năng này được triển khai. Các cuộc hội thoại cũ sẽ thiếu user queries trong lịch sử, gây nhầm lẫn cho LLM.

### 2. Độ tin cậy của `apply_file_diffs`
Tool `apply_file_diffs` khá phức tạp.
*   **Path Extraction:** Output protobuf hỗn độn được xử lý bằng regex để trích xuất đường dẫn file. Hiện tại đã loại bỏ được các comment CSS (`/* ... */`) và JS (`// ...`), nhưng vẫn có thể còn edge cases.
*   **Tín hiệu Thành công/Thất bại:** Warp đôi khi trả về "Error: The changes were already made" khi nội dung file đã đúng. Proxy sẽ viết lại thông báo này thành success message để LLM không hoảng loạn và thử lại không cần thiết.
*   **LLM Hallucination:** LLM đôi khi có thể "ảo giác" (hallucinate) rằng tool bị lỗi hoặc dùng sai tham số, ngay cả khi nó đã thành công.

### 3. Thứ tự tin nhắn (Gemini/Vertex AI)
Một số API (như Gemini) yêu cầu thứ tự nghiêm ngặt `User -> Assistant -> Tool -> Tool Result`. Lịch sử của Warp đôi khi tạo ra các lượt `Assistant (text) -> Assistant (tool_call)` liên tiếp.
*   **Giải pháp:** Proxy gộp các tin nhắn liên tiếp này thành một lượt Assistant duy nhất.


