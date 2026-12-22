# -*- coding: utf-8 -*-
"""知识订阅路由：管理 CRUD（登录态 + RBAC）与 REST 检索调用（机器通道）。

对外口径 ``/api/rag/**``（网关剥服务名后落到下游）：
- 管理线  ``/api/rag/kb-subscription/**``   —— 登录态 + ai:kb:sub:* 功能权限 + 归属人判定；
- 调用线  ``/api/rag/subscription-retrieve`` —— 无登录态，凭 X-Sub-Token（网关已鉴权限流），
  走 POST；MCP 通道不在此文件（见 routers 挂载的 MCP 子应用，路径 /api/rag/mcp/**）。

两条线鉴权完全不同，故拆成两颗 router：管理线挂 @has_permission，调用线一律不挂、
也不取 get_login_user（service_rag 未开 TokenCheckMiddleware，直接读 X-Sub-Token）。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Request

from common.common_constants.constant import (SERVICE_AGENT_PORT, SERVICE_GATEWAY_PORT,
                                              SERVICE_LOGIN_PORT, SERVICE_RAG_PORT,
                                              SERVICE_SKILL_PORT, SERVICE_SYSTEM_PORT,
                                              SERVICE_WORKFLOW_PORT)
from common.common_entity.response_schema import ApiResponse
from common.common_permission.permission import get_login_user, has_permission
from service.service_rag.schemas.rag_schema import (
    KbSubPageReq, KbSubRetrieveReq, KbSubSaveReq,
)
from service.service_rag.services.kb_service import KnowledgeBaseService
from service.service_rag.services.kb_subscription_service import (
    KbSubscriptionService,
)

# 管理线：订阅配置 CRUD
router = APIRouter(prefix="/kb-subscription", tags=["知识订阅"])
# 调用线：REST 检索（机器通道，独立前缀避免与 /kb-subscription 管理口的鉴权语义混淆）
invoke_router = APIRouter(tags=["知识订阅-REST调用"])

# 部署时写死的对外入口（形如 http://10.0.0.9:12345）：nginx 前还有一层 LB、或运维希望
# 固定用域名对外时，靠请求头推出来的 host 不是调用方能用的地址，这个环境变量优先级最高
_PUBLIC_BASE = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")

# 后端服务与网关的内部端口：地址带这些端口 = 容器内部地址，不能当对外调用地址用
_INTERNAL_PORTS = {str(p) for p in (
    SERVICE_SYSTEM_PORT, SERVICE_RAG_PORT, SERVICE_WORKFLOW_PORT, SERVICE_LOGIN_PORT,
    SERVICE_AGENT_PORT, SERVICE_SKILL_PORT, SERVICE_GATEWAY_PORT)}


def _looks_internal(host: str) -> bool:
    """host[:port] 是不是容器内部地址（回环、docker bridge 网段 172.16.0.0/12、内部服务端口）。

    192.168.x / 10.x 不算：那是宿主机可用的内网 IP，正是没有公网 IP 时该给出的地址。
    判定口径与前端 ``call-urls.ts`` 的 ``isInternalOrigin`` 保持一致，别两处各说各话。
    """
    name, _, port = host.partition(":")
    name = name.strip().strip("[]").lower()
    if not name or port in _INTERNAL_PORTS:
        return True
    if name in ("localhost", "::1", "0.0.0.0") or name.startswith("127."):
        return True
    if name.startswith("172."):
        parts = name.split(".")
        try:
            return 16 <= int(parts[1]) <= 31
        except (IndexError, ValueError):
            return False
    return False


def _base_url(request: Request) -> str:
    """重建对外 base（供拼 REST/MCP 调用地址）。

    取值顺序：``PUBLIC_BASE_URL``（部署时写死，最准）> ``X-Forwarded-Host`` > ``Host``；
    后两个认出来是容器内部地址时一律弃用，返回空串 → ``build_call_urls`` 给相对路径，
    由前端按当前页面 origin 补齐（见 ui-ai .../subscribe/call-urls.ts）。

    为什么必须丢掉容器地址：service_rag 跑在 docker bridge 网络里，网关转发时 Host 会被
    httpx 重写成 ``172.18.0.x:9002``——那是出不了宿主机的地址，端口也不是对外入口
    （前端 nginx 的 UI_PORT，默认 12345），复制给第三方必然连不上。
    """
    if _PUBLIC_BASE:
        return _PUBLIC_BASE
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http")\
        .split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "")\
        .split(",")[0].strip()
    if not host:
        return ""
    # 只给了域名没带端口时，回退到 x-forwarded-port（部分 LB 会拆开写）
    if ":" not in host:
        port = (request.headers.get("x-forwarded-port") or "").split(",")[0].strip()
        if port and port not in ("80", "443"):
            host = f"{host}:{port}"
    if _looks_internal(host):
        return ""
    return f"{proto}://{host}"


# ==================== 一、管理线 ====================

@router.get("/kb-options", summary="可开放的知识库下拉（按 use ACL 过滤）")
@has_permission("ai:kb:sub:list")
async def kb_options(request: Request):
    """订阅页选库用：与检索页同口径的 ACTION_USE 可见集合，选不到就是没权。"""
    return ApiResponse.success(data=await KnowledgeBaseService.options(
        await get_login_user(request)))


@router.post("/page", summary="订阅分页（个人资产：归属人 + ADMIN 可见）")
@has_permission("ai:kb:sub:list")
async def page(request: Request, body: KbSubPageReq):
    return ApiResponse.success(data=await KbSubscriptionService.page(
        await get_login_user(request), body, _base_url(request)))


@router.get("/{sub_id}", summary="订阅详情")
@has_permission("ai:kb:sub:list")
async def detail(request: Request, sub_id: int):
    return ApiResponse.success(data=await KbSubscriptionService.detail(
        await get_login_user(request), sub_id, _base_url(request)))


@router.post("", summary="新建订阅（生成随机 token，不过期）")
@has_permission("ai:kb:sub:add")
async def create(request: Request, body: KbSubSaveReq):
    data = await KbSubscriptionService.create(
        await get_login_user(request), body, _base_url(request))
    return ApiResponse.success(data=data, message="订阅已创建")


@router.put("/{sub_id}", summary="修改订阅（token 不变）")
@has_permission("ai:kb:sub:edit")
async def update(request: Request, sub_id: int, body: KbSubSaveReq):
    await KbSubscriptionService.update(
        await get_login_user(request), sub_id, body, _base_url(request))
    return ApiResponse.success(message="保存成功")


@router.delete("/{sub_id}", summary="删除订阅（token 立即失效）")
@has_permission("ai:kb:sub:delete")
async def delete(request: Request, sub_id: int):
    await KbSubscriptionService.delete(await get_login_user(request), sub_id)
    return ApiResponse.success(message="删除成功")


def _read_sub_token(request: Request) -> str:
    """从请求头取订阅 token（REST 调用线共用）：X-Sub-Token 优先，兼容 Bearer 前缀。

    token 只从 header 取，不接受 body/query 里塞 token——保证网关那侧的 header 鉴权不可绕过。
    """
    sub_token = (request.headers.get("X-Sub-Token") or "").strip()
    if sub_token.lower().startswith("bearer "):
        sub_token = sub_token[7:].strip()
    if not sub_token:
        raise ValueError("缺少订阅 token（请在请求头携带 X-Sub-Token）")
    return sub_token


# ==================== 二、调用线（REST，机器通道） ====================

@invoke_router.get("/subscription-kb-list", summary="凭订阅 token 列出有权知识库（REST，GET）")
async def subscription_kb_list(request: Request):
    """第三方拿 X-Sub-Token 调用：回「有权知识库列表（id/名称/用途边界）」。

    与 MCP 工具 list_knowledge_bases 同款发现能力：授权域与检索同口径（FIXED=订阅开放库，
    DISCOVER=owner 实时可见库）。调用方据此拿到 kb_id 后，再 POST /subscription-retrieve 传
    kb_ids 自行指定本次检索范围（DISCOVER 模式范围不被订阅定死）。
    """
    sub_token = _read_sub_token(request)
    return ApiResponse.success(data=await KbSubscriptionService.discover(sub_token))


@invoke_router.post("/subscription-retrieve", summary="凭订阅 token 检索（REST，POST）")
async def subscription_retrieve(request: Request, body: KbSubRetrieveReq):
    """第三方拿 X-Sub-Token 调用：网关已鉴权限流，这里按 owner 实时 ACL 检索并回命中行。

    token 只从 header 取（REST 口径），不落到 KbSubRetrieveReq 里——避免调用方把 token
    塞进 body 绕过网关的 header 校验。

    回执 data：``hits`` / ``total`` / ``kbIds``（本轮实际参与检索的库）/ ``warnings``，外加
    ``effectiveMode``：{strategyMode, kbScopeMode, gates{rerank,withGraph,graphSourceChunks},
    openGates, applied{topK,retrievalMode,scoreThreshold,vectorWeight,graphDepth,graphScale,
    rerankModelId,chatModelId,metadataFilters}}。调用方入参表是固定一套，到底哪些被认了要看
    这里：没被认的入参（固定策略下的覆盖、订阅没开的能力开关、越权的 kb_ids）会逐条进
    warnings，不静默丢弃。
    """
    sub_token = _read_sub_token(request)
    data = await KbSubscriptionService.retrieve(sub_token, body)
    return ApiResponse.success(data=data)
