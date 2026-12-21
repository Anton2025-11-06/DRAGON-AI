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

from fastapi import APIRouter, Request

from common.common_entity.response_schema import ApiResponse
from common.common_permission.permission import get_login_user, has_permission
from service.service_rag.schemas.rag_schema import (
    KbSubPageReq, KbSubRetrieveReq, KbSubSaveReq, KbSubStatusReq,
)
from service.service_rag.services.kb_service import KnowledgeBaseService
from service.service_rag.services.kb_subscription_service import (
    KbSubscriptionService,
)

# 管理线：订阅配置 CRUD
router = APIRouter(prefix="/kb-subscription", tags=["知识订阅"])
# 调用线：REST 检索（机器通道，独立前缀避免与 /kb-subscription 管理口的鉴权语义混淆）
invoke_router = APIRouter(tags=["知识订阅-REST调用"])


def _base_url(request: Request) -> str:
    """重建网关对外 base（供拼 REST/MCP 调用地址）：优先反向代理头，回落 Host/scheme。"""
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0]
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0]
    return f"{proto}://{host}" if host else ""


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


@router.post("/{sub_id}/status", summary="启停订阅（ACTIVE/REVOKED）")
@has_permission("ai:kb:sub:edit")
async def update_status(request: Request, sub_id: int, body: KbSubStatusReq):
    await KbSubscriptionService.update_status(
        await get_login_user(request), sub_id, body.status)
    return ApiResponse.success(message="状态已更新")


@router.delete("/{sub_id}", summary="删除订阅（token 立即失效）")
@has_permission("ai:kb:sub:delete")
async def delete(request: Request, sub_id: int):
    await KbSubscriptionService.delete(await get_login_user(request), sub_id)
    return ApiResponse.success(message="删除成功")


# ==================== 二、调用线（REST，机器通道） ====================

@invoke_router.post("/subscription-retrieve", summary="凭订阅 token 检索（REST，POST）")
async def subscription_retrieve(request: Request, body: KbSubRetrieveReq):
    """第三方拿 X-Sub-Token 调用：网关已鉴权限流，这里按 owner 实时 ACL 检索并回命中行。

    token 只从 header 取（REST 口径），不落到 KbSubRetrieveReq 里——避免调用方把 token
    塞进 body 绕过网关的 header 校验。
    """
    sub_token = (request.headers.get("X-Sub-Token") or "").strip()
    if sub_token.lower().startswith("bearer "):
        sub_token = sub_token[7:].strip()
    if not sub_token:
        raise ValueError("缺少订阅 token（请在请求头携带 X-Sub-Token）")
    data = await KbSubscriptionService.retrieve(sub_token, body)
    return ApiResponse.success(data=data)
