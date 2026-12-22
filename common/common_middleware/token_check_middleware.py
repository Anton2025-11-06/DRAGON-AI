from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from common.common_entity.response_schema import ApiResponse
from common.common_redis.redis import client
from common.common_constants.constant import PREFIX_LOGIN
from common.common_log.log_init import log
from common.common_utils.jwt_util import decode_token, get_token_jti


class TokenCheckMiddleware(BaseHTTPMiddleware):
    """
    Token 鉴权中间件：
    1. 白名单路径直接放行（登录/注册/接口文档）
    1.1 白名单只按「完整路径 / 前缀」匹配，不做宽松的后缀匹配（详见下方注释）
    2. 优先校验 JWT 格式 token：解析签名/有效期，并以 jti 关联 Redis 中的
       登录态（login_{jti}），支持退出登录后强制失效
    3. 兼容历史 b32hex 格式 token（直接以 token 原文关联 Redis login_{token}）
    4. 校验通过后将 token 与登录用户载荷写入 request.state，供业务/权限层复用
    """
    # 匿名入口按完整路径精确匹配，不能用 endswith 的后缀匹配：业务路径的最后一段完全
    # 可能撞上同名入口（已踩坑：DELETE /api/system/rate-limit/configs/login 以 /login 结尾
    # 被当成登录接口跳过鉴权，网关不注入 X-User-Token，下游取不到登录态返回 403「未登录」，
    # 前端被踢回登录页，且该删除请求实际并未执行）
    WHITE_LIST_EXACT = [
        # ---- 登录/注册：网关侧完整路径（下游登录服务对应 /login /register）----
        "/api/login/login",
        "/api/login/register",
        # ---- 接口文档（网关自身，非 /api/**）----
        "/docs",
        "/redoc",
        "/openapi.json",
    ]
    # 后缀匹配只留给「中间段是动态 id」的 SSE 订阅口：EventSource 难携带登录头，
    # executionId/turnId 为 UUID 熵足够
    WHITE_LIST_SUFFIX = [
        "/subscribe",
    ]
    # 前缀白名单：服务间内部接口（网关 /internal/...）与外部模型调用（/api/model，api-key 鉴权）不校验用户登录态
    WHITE_LIST_PREFIX = [
        "/internal/",
        "/api/model",
        # 存储后端的匿名下载入口：上传接口返回给大模型的 URL 指向这里（无登录态，
        # 文件名含 uuid 且受存储层有效期约束；上传/删除仍需登录态，不在此列）
        "/api/workflow/workflow-files/download",
        "/api/workflow/workflow-files/upload",
        # MCP 连接认证的 OAuth 回跳落点：第三方 IdP 在另一个窗口里把浏览器重定向
        # 过来，不可能带我们的登录头；身份靠一次性、短 TTL 的 state 认回（只完成
        # “换 token 入库”这一步），后面的状态查询/发起认证仍走正常鉴权
        "/api/workflow/mcp-auth/oauth/callback",
    ]

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        # 工作流 API Key 模式：第三方携带 X-Workflow-Token（无登录态），放行到网关路由
        # 统一鉴权（gateway_router 校验 Redis 配置 + QPS 限流，无效 key 返回 401/403）
        if path.startswith("/api/workflow/") and request.headers.get("X-Workflow-Token"):
            return await call_next(request)
        # 知识库订阅 REST 调用线（/subscription-retrieve 检索 + /subscription-kb-list 库发现）：
        # 第三方携带 X-Sub-Token（无登录态），同样放行到网关统一鉴权
        # （gateway_router 校验 Redis 订阅配置 + QPS 限流）
        if path.startswith("/api/rag/subscription-") and request.headers.get("X-Sub-Token"):
            return await call_next(request)
        # 知识库订阅 MCP：SSE/Streamable 调用不带登录态，token 走 header/query，
        # 一律放行到网关 kb_sub_proxy 鉴权（路径前缀 /api/rag/mcp 已覆盖 mcp 与 mcp-sse）
        if path.startswith("/api/rag/mcp"):
            return await call_next(request)
        # 匿名入口按完整路径精确匹配后放行
        if path in self.WHITE_LIST_EXACT:
            return await call_next(request)
        # 匹配任意白名单后缀（仅动态 id 的 SSE 订阅口）直接放行
        if any(path.endswith(suffix) for suffix in self.WHITE_LIST_SUFFIX):
            return await call_next(request)
        # 匹配任意白名单前缀（内部接口）直接放行
        if any(path.startswith(prefix) for prefix in self.WHITE_LIST_PREFIX):
            return await call_next(request)

        # 提取 Authorization: Bearer <token>
        auth_header = request.headers.get("Authorization", "") or request.headers.get("authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else None

        # 无 token 直接拒绝
        if not token:
            return JSONResponse(status_code=403,
                                content=ApiResponse.error(code=403, message="未登录，禁止操作！"))

        # ---- 1. JWT 优先：签名 + 有效期校验，再以 jti 关联 Redis 登录态 ----
        payload = decode_token(token)
        if payload:
            jti = payload.get("jti")
            redis_key = PREFIX_LOGIN + (jti or token)
            if await client.exists(redis_key):
                # scope 为整个请求链共享的引用：内层中间件/路由处理器可读；
                # state 仅绑定当前 Request 实例，保留双写以兼容旧代码
                request.scope["token"] = token
                request.scope["login_user"] = payload
                request.state.token = token
                request.state.login_user = payload
                return await call_next(request)
            return JSONResponse(status_code=403,
                                content=ApiResponse.error(code=403, message="登录已失效，请重新登录！"))

        # ---- 2. 兼容历史 b32hex 格式 token：载荷存于 Redis login_{token} ----
        legacy = await client.get(PREFIX_LOGIN + token, to_dict=True)
        if legacy:
            request.scope["token"] = token
            request.scope["login_user"] = legacy
            request.state.token = token
            request.state.login_user = legacy
            return await call_next(request)

        # ---- 3. JWT 解析失败且无历史登录态：无效凭证，所有分支必须显式返回响应 ----
        return JSONResponse(status_code=403,
                            content=ApiResponse.error(code=403, message="无效的登录凭证，请重新登录！"))

