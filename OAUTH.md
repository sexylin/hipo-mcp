# HiPo Work OAuth 接入说明

HiPo Work 自身作为 OAuth Authorization Server。邮箱验证码只用于确认 HiPo Work 用户身份；MCP 客户端通过 Authorization Code + PKCE 获得 HiPo Work OAuth access/refresh token。

## 当前已实现

- `POST /api/v1/auth/register-or-login`：邮箱验证码注册/登录，只返回用户身份摘要。
- `POST /api/v1/auth/oauth/exchange`：受信任的 MCP 服务将已验证用户身份换成 HiPo OAuth token。
- `POST /api/v1/auth/oauth/refresh`：受信任的 MCP 服务刷新 OAuth token。
- 后端业务认证：识别带 `aud=hipo-work`、`auth_source=oauth`、`type=oauth_access` 的 Bearer Token。
- MCP OAuth 授权码兑换：向 Backend 获取原生 HiPo OAuth token。
- MCP 工具调用：使用 `Authorization: Bearer <HiPo OAuth access token>` 调用 Backend。
- MCP OAuth scope：`profile`、`candidate:read`、`candidate:write`、`employer:read`、`employer:write`。
- OAuth access token：默认 15 分钟。
- OAuth refresh token：默认 90 天。
- PKCE、redirect_uri 精确匹配、授权码一次性消费和 refresh token 轮换逻辑保留在 MCP OAuth 层。

## MCP 客户端流程

```text
MCP Client → /mcp
             ← 401 + Protected Resource Metadata
MCP Client → DCR /register
MCP Client → /authorize?code_challenge=...
用户       → HiPo Work 邮箱验证码登录
用户       → 确认客户端和角色权限
HiPo Work  → 回调客户端 redirect_uri?code=...&state=...
MCP Client → /token + code_verifier
MCP        → Backend /auth/oauth/exchange
Backend    → HiPo OAuth access_token + refresh_token
MCP Client → MCP initialize/tools/call，自动携带 Bearer Token
```

网页 Cookie 与 Agent Token 不共享；Agent 使用自己的 OAuth 授权结果。

## 协议要点

- Authorization Code + PKCE（S256），不支持隐式流。
- `redirect_uri` 必须与注册值精确匹配，授权码一次性消费。
- Refresh token 采用轮换（rotation）+ 重放检测。
- Access token 与 refresh token 均由后端签发，MCP 侧只负责持有映射。

## 验证命令

客户端侧可用 OAuth 2.0 标准调试工具检查：

```bash
# 1) 受保护资源元数据
curl -s https://mcp.hipowork.com/.well-known/oauth-protected-resource/mcp

# 2) 授权服务器元数据（应列出 authorization/token/registration 端点与 S256）
curl -s https://mcp.hipowork.com/.well-known/oauth-authorization-server

# 3) 无 token 调 /mcp 应返回 401 + WWW-Authenticate
curl -si -X POST https://mcp.hipowork.com/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | head -5
```

