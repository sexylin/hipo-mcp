"""HiPo Work MCP Server — OAuth 2.0 认证

用户流程：
1. MCP 客户端发现 OAuth 支持，自动打开浏览器到 /authorize
2. 浏览器显示登录页（邮箱+验证码）
3. 用户登录成功 → 自动重定向回客户端 → 客户端换 token
4. 后续请求自动带 Bearer token
"""

import os
import json
import httpx
from fastmcp import FastMCP, Context

# ── 配置 ──
BACKEND_URL = os.environ.get("HIPO_BACKEND_URL", "http://127.0.0.1:8000")
API_BASE = f"{BACKEND_URL}/api/v1"
# 岗位数据在 JobHunter（/opt/hipo-jobs，127.0.0.1:8787）上，
# 与 FlyBirds-backend 是两套服务。走内部接口 + 内部密钥访问。
JOBS_API_URL = os.environ.get("HIPO_JOBS_API_URL", "http://127.0.0.1:8787")
MCP_INTERNAL_SECRET = os.environ.get("MCP_INTERNAL_SECRET", "")

# ── OAuth Provider ──
from .oauth import HiPoOAuthProvider
from fastmcp.server.auth.auth import ClientRegistrationOptions, RevocationOptions

MCP_BASE_URL = os.environ.get("HIPO_MCP_BASE_URL", "http://127.0.0.1:8003")
auth_provider = HiPoOAuthProvider(
    base_url=MCP_BASE_URL,
    client_registration_options=ClientRegistrationOptions(
        enabled=True,
        valid_scopes=[
            "profile",
            "candidate:read",
            "candidate:write",
            "employer:read",
            "employer:write",
        ],
        default_scopes=["profile"],
    ),
    revocation_options=RevocationOptions(enabled=True),
)

# 创建 MCP Server（带 OAuth 认证）
mcp = FastMCP(
    "HiPo Work",
    auth=auth_provider,
)


# ── 辅助：从工具上下文获取当前用户 ──

def _oauth_access_token_value() -> str:
    """读取当前 MCP 请求的原生 HiPo OAuth access token。"""
    try:
        from fastmcp.server.dependencies import get_access_token
        token = get_access_token()
        return token.token if token is not None else ""
    except Exception:
        return ""


def _current_user_email(ctx: Context) -> str:
    """通过 FlyBirds-backend /auth/me 拿当前 OAuth 用户的邮箱。

    JobHunter 用 email 判断「是不是已订阅用户」（user 表按 email 存）。
    """
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(f"{API_BASE}/auth/me", headers=_headers(ctx))
            if resp.status_code == 200:
                data = resp.json()
                return str(data.get("email") or "").strip()
    except Exception:
        pass
    return ""


def _headers(ctx: Context) -> dict:
    token = _oauth_access_token_value()
    if not token:
        return {"Content-Type": "application/json"}
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


# ══════════════════════════════════════════
# MCP Tools
# ══════════════════════════════════════════


# 公开工具（无需认证）


@mcp.tool(
    name="send_verification_code",
    description="向指定邮箱发送验证码（注册/登录前需先调用此工具）",
)
def send_verification_code(email: str) -> str:
    """发送邮箱验证码"""
    with httpx.Client(timeout=15) as client:
        resp = client.post(
            f"{API_BASE}/auth/send-code",
            json={"email": email},
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code == 429:
            detail = resp.json().get("detail", {})
            msg = detail.get("message", "请求过于频繁") if isinstance(detail, dict) else "请求过于频繁"
            return json.dumps({"error": msg}, ensure_ascii=False)
        resp.raise_for_status()
    return f"验证码已发送至 {email}"


@mcp.tool(
    name="register_or_login",
    description="使用邮箱验证码注册或登录。返回 user_id。",
)
def register_or_login(email: str, code: str, role: str = "candidate") -> str:
    """注册或登录"""
    with httpx.Client(timeout=15) as client:
        resp = client.post(
            f"{API_BASE}/auth/register-or-login",
            json={"email": email, "code": code, "role": role},
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code == 400:
            detail = resp.json().get("detail", {})
            msg = detail.get("message", "验证码错误") if isinstance(detail, dict) else "验证码错误"
            return json.dumps({"error": msg}, ensure_ascii=False)
        if resp.status_code == 401:
            detail = resp.json().get("detail", {})
            msg = detail.get("message", "验证码错误或已过期") if isinstance(detail, dict) else "验证码错误或已过期"
            return json.dumps({"error": msg}, ensure_ascii=False)
        if resp.status_code == 429:
            return json.dumps({"error": "请求过于频繁，请稍后重试"}, ensure_ascii=False)
        resp.raise_for_status()
        result = resp.json()
    return json.dumps({
        "user_id": result.get("user_id"),
        "email": result.get("email"),
        "role": result.get("role"),
        "is_new_user": result.get("is_new_user", False),
        "message": result.get("message", "注册/登录成功，请继续完成 OAuth 授权"),
        "oauth_authorize_url": f"{MCP_BASE_URL}/authorize",
    }, ensure_ascii=False)

# ── 岗位检索工具（所有已授权用户）──

def _jobs_get(path: str, params: dict, email: str = "") -> dict:
    """调 JobHunter 的 MCP 内部接口（X-MCP-Internal-Secret 鉴权）。"""
    if not MCP_INTERNAL_SECRET:
        raise ValueError("岗位服务未配置内部密钥（MCP_INTERNAL_SECRET）")
    q = dict(params or {})
    if email:
        q["email"] = email
    with httpx.Client(timeout=20) as client:
        resp = client.get(
            f"{JOBS_API_URL}/api/mcp{path}",
            params=q,
            headers={"X-MCP-Internal-Secret": MCP_INTERNAL_SECRET},
        )
        if resp.status_code == 503:
            raise ValueError("岗位检索服务暂未启用")
        if resp.status_code == 403:
            raise ValueError("岗位检索服务鉴权失败")
        if resp.status_code >= 500:
            raise ValueError("岗位服务暂时不可用，请稍后重试")
        resp.raise_for_status()
        return resp.json()


@mcp.tool(
    name="search_jobs",
    description=(
        "按城市和岗位类别检索在招岗位（海珀网 HiPo Work 招聘信息汇总）。\n"
        "参数：city 城市（如「成都」）、province 省份、role 岗位类别或细分"
        "（如「中小学教师」「临床医师」「教育类」）、keyword 标题关键词"
        "（专科方向，如「心内科」）、limit 最多返回条数（默认 50，最大 200）。\n"
        "返回：total 匹配总数、subscribed 是否已订阅、items 岗位列表"
        "（含标题/单位/城市/类别/学历/截止日期/原文链接）。\n"
        "未订阅用户只能拿到前 3 条，且会返回 paywall 提示订阅；"
        "已订阅用户返回全部（受 limit 限制）。"
    ),
)
def search_jobs(
    ctx: Context,
    city: str = "",
    province: str = "",
    role: str = "",
    keyword: str = "",
    limit: int = 50,
) -> str:
    """检索在招岗位（按城市 + 岗位类别）"""
    email = _current_user_email(ctx)
    params = {}
    if city: params["city"] = city
    if province: params["province"] = province
    if role: params["role"] = role
    if keyword: params["keyword"] = keyword
    if limit: params["limit"] = limit
    try:
        result = _jobs_get("/jobs", params, email=email)
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"岗位检索失败: {type(e).__name__}: {e}"}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="jobs_meta",
    description=(
        "获取岗位库概览：在招岗位总数、各岗位类别数量（roleCounts）、"
        "各城市岗位数量（cityCounts）。用于了解可按哪些城市/类别检索。"
    ),
)
def jobs_meta(ctx: Context) -> str:
    """岗位库概览（类别 / 城市数量）"""
    try:
        result = _jobs_get("/meta", {})
    except ValueError as e:
        return json.dumps({"error": str(e)}, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"获取岗位概览失败: {type(e).__name__}: {e}"}, ensure_ascii=False)
    # cityCounts 可能几百个城市，截到 top 60 避免 response 太长
    cc = result.get("cityCounts") or {}
    top = sorted(cc.items(), key=lambda kv: kv[1], reverse=True)[:60]
    result["cityCounts"] = dict(top)
    result["cityCountsNote"] = f"仅展示岗位数前 60 个城市（共 {len(cc)} 个）"
    return json.dumps(result, ensure_ascii=False, default=str)


# ══════════════════════════════════════════
# HTTP 入口
# ══════════════════════════════════════════

app = mcp.http_app()


def main():
    """stdio 模式入口"""
    mcp.run()


if __name__ == "__main__":
    main()