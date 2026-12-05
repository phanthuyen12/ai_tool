# AI Video Studio — MCP Server

Bộ **Model Context Protocol (MCP)** cho phép AI agent (Claude Desktop, Claude Code, Cursor, VS Code, ChatGPT MCP…) điều khiển AI Video Studio qua các tool có kiểu.

Đây là lớp mỏng gọi REST API `/api/v1` của backend, nên mọi tool chạy đúng nghiệp vụ hiện có (Flow2API, Continuity Engine, FFmpeg…).

## Danh sách tool (25)

| Nhóm | Tool |
|------|------|
| Hệ thống | `health`, `current_user` |
| Dự án | `list_projects`, `get_project`, `create_project`, `update_project`, `clone_project`, `delete_project` |
| Kịch bản & cảnh | `generate_script`, `list_scenes`, `update_scene`, `get_scene_prompts`, `set_scene_prompt` |
| Sinh media | `generate_scene_image`, `approve_scene`, `generate_scene_video`, `auto_produce_project` |
| Job | `list_jobs`, `get_job`, `cancel_job` |
| Ghép video | `render_project`, `list_renders` |
| Danh mục | `list_characters`, `list_backgrounds`, `list_models` |

## Cài đặt

```bash
cd mcp-server
npm install
npm run build
```

## Cấu hình (biến môi trường)

| Biến | Mô tả |
|------|-------|
| `AIVS_API_URL` | Base URL backend, mặc định `http://127.0.0.1:8010`. Trên VPS: `https://tool-veo3.aetrading.vn` |
| `AIVS_TOKEN` | JWT có sẵn (tùy chọn). Nếu có, bỏ qua đăng nhập |
| `AIVS_EMAIL` | Email tài khoản để tự đăng nhập |
| `AIVS_PASSWORD` | Mật khẩu để tự đăng nhập |

> Dùng `AIVS_EMAIL` + `AIVS_PASSWORD` là tiện nhất. Server tự lấy token và tự login lại khi hết hạn.

Lấy token thủ công nếu cần:

```bash
curl -s -X POST "$AIVS_API_URL/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"yourpass"}' | jq -r .access_token
```

## Thêm vào AI client

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "ai-video-studio": {
      "command": "node",
      "args": ["/root/ai_tool/mcp-server/dist/index.js"],
      "env": {
        "AIVS_API_URL": "http://127.0.0.1:8010",
        "AIVS_EMAIL": "you@example.com",
        "AIVS_PASSWORD": "your-password"
      }
    }
  }
}
```

### Claude Code

```bash
claude mcp add ai-video-studio -- node /root/ai_tool/mcp-server/dist/index.js \
  -e AIVS_API_URL=http://127.0.0.1:8010 \
  -e AIVS_EMAIL=you@example.com \
  -e AIVS_PASSWORD=your-password
```

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "ai-video-studio": {
      "command": "node",
      "args": ["/root/ai_tool/mcp-server/dist/index.js"],
      "env": { "AIVS_API_URL": "http://127.0.0.1:8010", "AIVS_EMAIL": "you@example.com", "AIVS_PASSWORD": "your-password" }
    }
  }
}
```

## Ví dụ AI dùng

- "Tạo dự án video 9:16 dài 24 giây về XAUUSD, model omni-1.2-flash-8s-portrait."
- "Sinh kịch bản, rồi chạy tự động sản xuất toàn bộ cảnh và ghép MP4 có phụ đề."
- "Clone dự án này thành bản sao tên 'Biến thể 2'."
- "Tình trạng job của dự án thế nào? Còn cảnh nào chưa có video?"

## Kiểm thử thủ công

```bash
# Liệt kê tool qua stdio
printf '%s\n' \
'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}' \
'{"jsonrpc":"2.0","method":"notifications/initialized"}' \
'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
| AIVS_EMAIL=you@example.com AIVS_PASSWORD=pass node dist/index.js
```

## Ghi chú

- Server chạy **stdio** (chuẩn MCP desktop/CLI). Nếu cần HTTP/SSE cho client web, thay `StdioServerTransport` bằng transport HTTP.
- Mọi tool trả JSON (pretty) trong `content[].text`; lỗi trả `isError: true` kèm thông điệp.
- Tool `create_project`/`update_project` có kiểm tra model video khớp tỷ lệ (backend trả 422 nếu sai).
