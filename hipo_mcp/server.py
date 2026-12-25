"""HiPo Work MCP Server — OAuth 2.0 认证

用户流程：
1. MCP 客户端发现 OAuth 支持，自动打开浏览器到 /authorize
2. 浏览器显示登录页（邮箱+验证码）
3. 用户登录成功 → 自动重定向回客户端 → 客户端换 token
4. 后续请求自动带 Bearer token
"""

import os
import json
from typing import Optional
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
from .oauth import HiPoOAuthProvider, ROLE_SCOPES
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

def _user(ctx: Context) -> dict:
    """从当前 HTTP 请求的 OAuth access token 获取用户信息。"""
    try:
        from fastmcp.server.dependencies import get_access_token
        token = get_access_token()
        if token is not None:
            claims = dict(token.claims or {})
            # Backend 签发的 Token 标准 claim 名为 sub；MCP 角色仍从 role 读取。
            if "user_id" not in claims and claims.get("sub"):
                claims["user_id"] = claims["sub"]
            # scope 存在 AccessToken.scopes 字段而非 claims，合并进来供
            # _require_role 校验（否则所有受 scope 保护的工具都报缺 scope）。
            if token.scopes and "scope" not in claims:
                claims["scope"] = " ".join(token.scopes)
            return claims
    except Exception:
        pass
    return {}


def _oauth_access_token_value() -> str:
    """读取当前 MCP 请求的原生 HiPo OAuth access token。"""
    try:
        from fastmcp.server.dependencies import get_access_token
        token = get_access_token()
        return token.token if token is not None else ""
    except Exception:
        return ""


def _require_role(ctx: Context, role: str, operation: str = "read"):
    """检查数据库角色和对应的 OAuth scope。"""
    u = _user(ctx)
    if not u:
        return "未认证：请先通过 OAuth 登录"
    if u.get("role") != role:
        return f"权限不足：需要 {role} 角色，当前是 {u.get('role')}"
    if operation not in {"read", "write"}:
        return "OAuth 操作类型无效"
    scopes = set(str(u.get("scope") or "").split())
    required_scope = f"{role}:{operation}"
    if required_scope not in scopes or not scopes.issubset(ROLE_SCOPES[role]):
        return f"权限不足：缺少 OAuth scope {required_scope}"
    return None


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


def _normalize_preferred(preferred: dict) -> dict:
    """将简单的 preferred 结构（字符串数组）转换为后端需要的结构化对象。

    示例:
      {"skills": ["Rust", "DeFi"]}
      → {"skills": [{"name": "Rust", "weight": 1.0}, {"name": "DeFi", "weight": 1.0}]}
    """
    if not preferred:
        return {}
    p = dict(preferred)
    skills = p.get("skills")
    if isinstance(skills, list) and skills and isinstance(skills[0], str):
        p["skills"] = [{"name": s, "weight": 1.0} for s in skills]
    keywords = p.get("keywords")
    if isinstance(keywords, list) and keywords and isinstance(keywords[0], str):
        p["keywords"] = [{"text": k, "weight": 1.0} for k in keywords]
    return p


def _get(ctx: Context, path: str, timeout: int = 15) -> dict:
    with httpx.Client(timeout=timeout) as client:
        resp = client.get(f"{API_BASE}{path}", headers=_headers(ctx))
        if resp.status_code == 401: raise ValueError("HiPo Work OAuth 授权无效或已过期，请重新授权")
        if resp.status_code == 403: raise ValueError("权限不足，请确认账号角色")
        if resp.status_code == 404: raise ValueError("资源不存在")
        if resp.status_code >= 500: raise ValueError("后端服务暂时不可用，请稍后重试")
        resp.raise_for_status()
        return resp.json()


def _post(ctx: Context, path: str, body: dict = None, timeout: int = 15) -> dict:
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(f"{API_BASE}{path}", json=body or {}, headers=_headers(ctx))
        if resp.status_code == 401: raise ValueError("HiPo Work OAuth 授权无效或已过期，请重新授权")
        if resp.status_code == 403: raise ValueError("权限不足，请确认账号角色")
        if resp.status_code == 422:
            detail = resp.json().get("detail", "参数格式错误")
            raise ValueError(f"参数错误: {detail}")
        if resp.status_code == 429: raise ValueError("请求过于频繁，请稍后重试")
        if resp.status_code >= 500: raise ValueError("后端服务暂时不可用，请稍后重试")
        resp.raise_for_status()
        return resp.json()


def _put(ctx: Context, path: str, body: dict = None, timeout: int = 15) -> dict:
    with httpx.Client(timeout=timeout) as client:
        resp = client.put(f"{API_BASE}{path}", json=body or {}, headers=_headers(ctx))
        if resp.status_code == 401: raise ValueError("HiPo Work OAuth 授权无效或已过期，请重新授权")
        if resp.status_code == 403: raise ValueError("权限不足，请确认账号角色")
        if resp.status_code == 422:
            detail = resp.json().get("detail", "参数格式错误")
            raise ValueError(f"参数错误: {detail}")
        if resp.status_code == 429: raise ValueError("请求过于频繁，请稍后重试")
        if resp.status_code >= 500: raise ValueError("后端服务暂时不可用，请稍后重试")
        resp.raise_for_status()
        return resp.json()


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


# ── 招聘方工具（employer）──


@mcp.tool(
    name="create_company",
    description="创建公司信息（需要 employer 角色）。输入公司名称 company_name 和简介 description，可指定是否设为默认企业 is_default。",
)
def create_company(
    ctx: Context,
    company_name: str,
    description: str = "",
    is_default: bool = False,
) -> str:
    err = _require_role(ctx, "employer", "write")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _post(ctx, "/agent/create-company", {
        "company_name": company_name,
        "description": description or "",
        "is_default": bool(is_default),
    })
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="set_default_company",
    description="指定默认公司/企业主体（需要 employer 角色）。输入企业主体 ID company_id。",
)
def set_default_company(ctx: Context, company_id: str) -> str:
    err = _require_role(ctx, "employer", "write")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _post(ctx, "/agent/set-default-company", {"company_id": company_id})
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="list_companies",
    description="查询当前招聘方名下的所有公司/企业主体列表及默认企业（需要 employer 角色）。",
)
def list_companies(ctx: Context) -> str:
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _get(ctx, "/agent/list-companies")
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="publish_job",
    description="发布招聘岗位（需要 employer 角色）。支持结构化条件 required/preferred。支持币种选择(salary_currency: CNY/USDT/USD/EUR/GBP/AUD/SGD，默认CNY)。薪资面议时两个 salary 字段都不传即可。",
)
def publish_job(
    ctx: Context,
    title: str,
    required: list,
    preferred: dict = None,
    raw_text: str = "",
    salary_min: int = None,
    salary_max: int = None,
    salary_unit: str = "monthly",
    salary_currency: str = "CNY",
) -> str:
    err = _require_role(ctx, "employer", "write")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    # P1-17 薪资面议契约：salary_min 与 salary_max 均为空 → 面议 → salary_unit 传 None；
    # 只有提供了下限或上限时才带 unit，避免"面议"被错标为 monthly。
    if salary_min is None and salary_max is None:
        salary_unit = None
    result = _post(ctx, "/agent/publish-job", {
        "title": title, "raw_text": raw_text or "",
        "required": required, "preferred": preferred or {},
        "salary_min": salary_min, "salary_max": salary_max, "salary_unit": salary_unit,
        "salary_currency": salary_currency or "CNY",
    })
    return json.dumps({"job_id": result.get("job_id"), "title": result.get("title"), "location": result.get("location")}, ensure_ascii=False)


@mcp.tool(
    name="close_job",
    description="关闭已发布的招聘岗位（需要 employer 角色）。关闭后求职者无法再看到/投递该职位，也不再参与匹配。",
)
def close_job(ctx: Context, job_id: str) -> str:
    """关闭岗位"""
    err = _require_role(ctx, "employer", "write")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _put(ctx, f"/employer/requirements/{job_id}", {"status": "closed"})
    return json.dumps({
        "job_id": result.get("id") or job_id,
        "title": result.get("title"),
        "status": result.get("status"),
    }, ensure_ascii=False)


@mcp.tool(
    name="match_candidates",
    description="匹配候选人（需要 employer 角色）。返回 Top-N 结果含评分明细和工作经历/教育信息。",
)
def match_candidates(ctx: Context, required: list, preferred: dict = None, max_results: int = 10) -> str:
    """匹配候选人"""
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _post(ctx, "/agent/match-candidates", {"required": required, "preferred": _normalize_preferred(preferred or {}), "max_results": max_results})
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="match_job_requirement",
    description="对已发布的岗位执行自动匹配（需要 employer 角色）。直接传入 job_id。",
)
def match_job_requirement(ctx: Context, job_id: str, max_results: int = 10) -> str:
    """根据岗位 ID 自动匹配"""
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _post(ctx, f"/employer/requirements/{job_id}/match", {"max_results": max_results})
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="search_candidates",
    description="自然语言搜索候选人（需要 employer 角色）。",
)
def search_candidates(ctx: Context, query: str, max_results: int = 10) -> str:
    """自然语言搜索"""
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _post(ctx, "/search", {"query": query, "max_results": max_results})
    return json.dumps(result, ensure_ascii=False, default=str)


@mcp.tool(
    name="get_stats",
    description="获取平台统计数据（需要 employer 角色）。",
)
def get_stats(ctx: Context) -> str:
    """平台统计"""
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _get(ctx, "/agent/stats")
    return json.dumps(result, ensure_ascii=False)


@mcp.tool(
    name="market_analysis",
    description="市场分析：查询某技能/行业的人才供需情况（需要 employer 角色）。",
)
def market_analysis(ctx: Context, keyword: str = None, industry: str = None, location: str = None) -> str:
    """市场分析"""
    err = _require_role(ctx, "employer", "read")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    body = {}
    if keyword: body["keyword"] = keyword
    if industry: body["industry"] = industry
    if location: body["location"] = location
    result = _post(ctx, "/agent/market-analysis", body)
    return json.dumps(result, ensure_ascii=False)


# ── 求职者工具（candidate）──


@mcp.tool(
    name="import_resume",
    description=(
        "导入或更新求职者简历（需要 candidate 角色）。Agent 自行解析简历，完整传入结构化数据。\n"
        "【工作经历字段规范】work_experiences 每项必须包含：company(公司名), role(岗位头衔，如'全栈工程师'/'区块链开发工程师'), "
        "start_date(YYYY-MM), end_date(YYYY-MM或null表示至今), duration_months(整数月数，根据起止日期计算), "
        "responsibilities(职责数组), tech_stack(技术栈数组), industry(行业)。切勿遗漏 role/duration_months/industry！\n"
        "【项目经历提取规则】如果简历或工作经历中包含独立作品、App/小程序、开源项目、商业落地专项等，"
        "请务必提炼并结构化传入 projects 字段（包含 name, role, start_date, end_date, description, responsibilities, achievements, tech_stack 等），切勿让 projects 为空！\n"
        "【附件上传规则】如果用户是从本地文件（PDF、Word docx/doc、图片等）导入，必须读取该文件的二进制内容并转为 Base64 字符串，"
        "通过 resume_file_name、resume_file_type 和 resume_file_base64 传入，供 HR 查看和下载原始附件。切勿遗漏！"
    ),
)
def import_resume(
    ctx: Context,
    basic_info: dict,
    work_experiences: list = None,
    projects: list = None,
    education: list = None,
    skills: list = None,
    certificates: list = None,
    languages: list = None,
    resume_file_name: Optional[str] = None,
    resume_file_type: Optional[str] = None,
    resume_file_base64: Optional[str] = None,
) -> str:
    """导入简历（含结构化工作/项目经历，以及原始附件 base64）"""
    err = _require_role(ctx, "candidate")
    if err: return json.dumps({"error": err}, ensure_ascii=False)

    # P1-6: 空数据保护——后端 import-resume 语义是"先清空旧数据再写入"，
    # Agent 误传空 JSON 或解析失败时会清空候选人已有简历，必须在客户端拦截。
    payload = {
        "basic_info": basic_info,
        "work_experiences": work_experiences or [],
        "projects": projects or [],
        "education": education or [],
        "skills": skills or [],
        "certificates": certificates or [],
        "languages": languages or [],
    }
    if not payload["basic_info"] and not payload["work_experiences"] and \
            not payload["projects"] and not payload["education"] and \
            not payload["skills"] and not payload["certificates"] and \
            not payload["languages"]:
        return json.dumps(
            {"error": "简历数据为空，拒绝导入以保护已有数据（EMPTY_RESUME）"},
            ensure_ascii=False,
        )
    # 附件字段仅在同时提供文件名和 base64 内容时透传（成对出现）
    if resume_file_name and resume_file_base64:
        payload["resume_file_name"] = resume_file_name
        payload["resume_file_type"] = resume_file_type or ""
        payload["resume_file_base64"] = resume_file_base64
    result = _post(ctx, "/agent/import-resume", payload)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool(
    name="upload_resume_attachment",
    description=(
        "单独为当前求职者上传或补充原始简历附件文件（需要 candidate 角色）。\n"
        "当 import_resume 导入时未携带附件，或者用户需要单独更新/补交简历原件（PDF、DOCX、DOC、PNG、JPG）时调用本工具。\n"
        "读取本地文件内容转为 Base64 编码，并传入 file_name 和 file_base64。"
    ),
)
def upload_resume_attachment(
    ctx: Context,
    file_name: str,
    file_base64: str,
    file_type: Optional[str] = None,
) -> str:
    """单独上传简历附件文件（Base64）到对象存储"""
    err = _require_role(ctx, "candidate")
    if err: return json.dumps({"error": err}, ensure_ascii=False)

    if not file_name or not file_base64:
        return json.dumps({"error": "file_name 和 file_base64 不能为空"}, ensure_ascii=False)

    payload = {
        "file_name": file_name,
        "file_base64": file_base64,
        "file_type": file_type or "",
    }
    result = _post(ctx, "/agent/upload-resume-attachment", payload)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool(
    name="match_jobs_for_me",
    description="根据我的简历匹配所有已发布的岗位（需要 candidate 角色）。返回按匹配度排序的岗位列表，含评分明细（行业/技能/经验）。",
)
def match_jobs_for_me(ctx: Context) -> str:
    """求职者视角：根据我的简历匹配岗位"""
    err = _require_role(ctx, "candidate")
    if err: return json.dumps({"error": err}, ensure_ascii=False)
    result = _get(ctx, "/candidate/matches")
    return json.dumps(result, ensure_ascii=False)


# ══════════════════════════════════════════
# HTTP 入口
# ══════════════════════════════════════════

app = mcp.http_app()


def main():
    """stdio 模式入口"""
    mcp.run()


if __name__ == "__main__":
    main()