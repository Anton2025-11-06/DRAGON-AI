# -*- coding: utf-8 -*-
"""深度探索路由：会话管理 / 对话（ARQ 投递 + SSE 订阅）/ 模型可选清单 / 编排智能体候选。

权限口径（与首页沙箱 demo 路由 sandbox_router 一致）：任何登录用户可访问，
不绑定业务权限码，网关 JWT 中间件统一鉴权；资源归属在 service 里按
user_id 校验。菜单/权限点种子与 @has_permission 收口放 M3 加固一起做。

- POST /chat：建 turn（USER 行 + ASSISTANT 行 RUNNING）→ 投 arq harness
  流水线（job_id=turn_id 幂等）→ 返回 {turnId}；
- GET  /chat/{turn_id}/subscribe：SSE（EventSource 不能带自定义头，此端点
  不做权限装饰器，鉴权由网关完成——同 workflow 的 subscribe 口径）；
- POST /chat/{turn_id}/interrupt：DB 置 INTERRUPTED，worker 在事件间隙
  检查退出。

路由顺序注意：/page 为固定段，必须先于 /{session_id} 动态段声明。
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import Response, StreamingResponse

from common.common_arq.queue import (
    PIPELINE_HARNESS, enqueue_job, next_split_number,
)
from common.common_entity.response_schema import ApiResponse
from common.common_log.log_init import log
from common.common_permission.permission import get_login_user, has_permission

from service.service_harness.schemas.harness_schema import (
    ChatReq, SessionCreateReq, SessionUpdateReq,
)
from service.service_harness.services.harness_pubsub import stream_turn_frames
from service.service_harness.services.options_service import (
    OPTIONS_KINDS, HarnessOptionsService,
)
from service.service_harness.services import sandbox_file_service 
from service.service_harness.services.session_service import HarnessSessionService

# arq 任务函数（worker_settings_harness.functions 里注册同一个模块路径）
HARNESS_TASK = "arq_tasks.tasks.harness.run_harness_turn"
# 投递被 arq 拒绝时的重试次数（对齐 workflow submit 的 retry_times 口径）
ENQUEUE_RETRY_TIMES = 3

router = APIRouter(prefix="/session", tags=["深度探索-会话"])


# ==================== 会话 ====================

@router.post("", summary="新建会话")
async def create_session(request: Request, body: SessionCreateReq):
    login_user = await get_login_user(request)
    data = await HarnessSessionService.create(login_user, body)
    return ApiResponse.success(data=data, message="创建成功")


@router.get("/page", summary="我的会话分页")
async def page_sessions(request: Request, current: int = Query(1, ge=1),
                        size: int = Query(10, ge=1, le=100),
                        title: Optional[str] = Query(None, max_length=128)):
    login_user = await get_login_user(request)
    data = await HarnessSessionService.page(login_user, current, size, title)
    return ApiResponse.success(data=data)


@router.get("/{session_id}", summary="会话详情")
async def get_session(request: Request, session_id: int):
    login_user = await get_login_user(request)
    data = await HarnessSessionService.detail(login_user, session_id)
    if data is None:
        return ApiResponse.error(400, "会话不存在")
    return ApiResponse.success(data=data)


@router.get("/{session_id}/messages", summary="会话消息历史")
async def get_messages(request: Request, session_id: int):
    login_user = await get_login_user(request)
    data = await HarnessSessionService.messages(login_user, session_id)
    if data is None:
        return ApiResponse.error(400, "会话不存在")
    return ApiResponse.success(data=data)


@router.patch("/{session_id}", summary="编辑会话（标题/归档）")
async def update_session(request: Request, session_id: int, body: SessionUpdateReq):
    login_user = await get_login_user(request)
    # 只把请求体里真出现过的字段交下去，区分「没传」与「传 null」
    changes = {key: value for key, value in body.model_dump().items()
               if key in body.model_fields_set}
    ok = await HarnessSessionService.update(login_user, session_id, changes)
    if not ok:
        return ApiResponse.error(400, "会话不存在")
    return ApiResponse.success(message="已保存")


@router.delete("/{session_id}", summary="删除会话（含全部消息）")
async def delete_session(request: Request, session_id: int):
    login_user = await get_login_user(request)
    ok = await HarnessSessionService.delete(login_user, session_id)
    if not ok:
        return ApiResponse.error(400, "会话不存在")
    return ApiResponse.success(message="删除成功")


# ==================== 对话 ====================

chat_router = APIRouter(prefix="/chat", tags=["深度探索-对话"])


@chat_router.post("", summary="发送消息（一轮对话，投递后经 SSE 订阅事件流）")
async def send_chat(request: Request, body: ChatReq):
    """建 turn 行 → 投 arq → 返回 turnId；前端拿到后 EventSource 订阅事件流。

    login_user（JWT 载荷 dict：user_id/username/roles/permissions）作为任务
    参数随 ARQ 投递——无 token 明文等敏感字段，worker 侧凭它做挂载 ACL 与
    KB 检索的鉴权上下文。
    """
    login_user = await get_login_user(request)
    # 编排智能体：本轮要跑某个已保存的编排配置（orchConfigId>0）时，先卡一次
    # 「能跑起来才能用」= ensure_any(use, edit)（与纯深度探索不同的唯一一道门）。
    orch_mode = body.orchMode or "single"
    orch_config_id = int(body.orchConfigId or 0)
    # 模型缺省只在「本轮走编排配置」时成立（用配置里自带的模型）：纯深度探索没了
    # 模型什么也跑不了，这里挡住比到 worker 里 build_model(0) 报错早一轮。
    if not orch_config_id and not body.modelId:
        return ApiResponse.error(400, "请先选择一个已授权的模型")
    if orch_config_id:
        from service.service_harness.services.orch_runtime import (
            ensure_runnable as orch_ensure_runnable,
        )
        try:
            await orch_ensure_runnable(login_user, orch_mode, orch_config_id)
        except Exception as e:  # noqa: BLE001 无权/不存在统一 403，不泄露存在性
            return ApiResponse.error(403, str(e))
    try:
        turn = await HarnessSessionService.create_turn(
            login_user, body.sessionId, body.message, body.modelId, body.mounts,
            [a.model_dump() for a in body.attachments] if body.attachments else None,
            orch_mode=orch_mode, orch_config_id=orch_config_id)
    except ValueError as e:
        return ApiResponse.error(400, str(e))

    turn_id = turn["turnId"]
    try:
        for _ in range(max(1, ENQUEUE_RETRY_TIMES)):
            if await enqueue_job(
                    HARNESS_TASK, [turn_id, login_user],
                    job_id=turn_id,
                    split_number=await next_split_number(turn_id, PIPELINE_HARNESS),
                    pipeline=PIPELINE_HARNESS):
                return ApiResponse.success(data={"turnId": turn_id}, message="任务已提交")
            # job_id=turn_id 是新生成的 uuid4，重复只可能是极端竞态：稍等重投
            await asyncio.sleep(1)
    except Exception as e:  # noqa: BLE001
        log.error("harness chat enqueue failed turn={}: {}", turn_id, e)
        # 行已建但任务投不出去：回滚两行，避免页面留一条永远 RUNNING 的轮次
        await HarnessSessionService.delete_turn(turn_id)
        return ApiResponse.error(500, f"任务投递失败：{e}")
    await HarnessSessionService.delete_turn(turn_id)
    return ApiResponse.error(500, "任务投递失败（重复投递），请稍后重试")


@chat_router.get("/{turn_id}/subscribe", summary="SSE 订阅本轮事件流")
async def subscribe_chat(request: Request, turn_id: str):
    """终态回放 + 实时帧接到终态（流组织见 harness_pubsub.stream_turn_frames）。

    turn_id 是 uuid4 熵（同 workflow 的 executionId 口径）：EventSource 带不了
    自定义头，本端点不做权限装饰器，鉴权由网关完成。
    """
    return StreamingResponse(
        stream_turn_frames(turn_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 Nginx/网关代理缓冲，保证 token 实时推送
        })


@chat_router.post("/{turn_id}/interrupt", summary="停止本轮（worker 侧真取消）")
async def interrupt_chat(request: Request, turn_id: str):
    """下达停止命令：RUNNING → INTERRUPTING，终态那一步留给 worker。

    本端点只改一格状态就返回（不等 worker 收尾）：worker 侧的停止监视器看到
    状态离开 RUNNING 就取消正在 await 的那一次调用（模型流式响应 / 沙箱工具
    请求），把本轮已生成的内容落库后再发终态帧——这里抢着写终态会让那半截
    回答被 finish_turn 跳过、永远落不了库。
    """
    login_user = await get_login_user(request)
    ok = await HarnessSessionService.interrupt_turn(login_user, turn_id)
    if not ok:
        return ApiResponse.error(400, "轮次不存在、不属于你或已结束")
    return ApiResponse.success(message="已请求停止")


@chat_router.get("/{turn_id}/trace", summary="本轮执行链路（span 明细 + 轮级汇总）")
async def get_turn_trace(request: Request, turn_id: str):
    """链路面板的数据源（气泡上「查看链路」按钮）。

    归属校验在 service 里（沿会话 user_id，ADMIN 也不放行）：turn_id 虽然是 uuid4，
    但链路里含工具入参与检索命中，不能只靠它的随机性当访问控制。
    """
    login_user = await get_login_user(request)
    data = await HarnessSessionService.trace_detail(login_user, turn_id)
    if data is None:
        return ApiResponse.error(400, "轮次不存在或不属于你")
    return ApiResponse.success(data=data)


# ==================== 执行链路聚合（运维视角，本轮只有接口） ====================

trace_router = APIRouter(prefix="/trace", tags=["深度探索-执行链路"])


@trace_router.get("/stats", summary="近 N 天链路聚合（工具/成员维度耗时与失败率）")
@has_permission("ai:harness:trace")
async def trace_stats(request: Request, days: int = Query(7, ge=1, le=365)):
    """普通角色要用这个口时再补菜单/权限点种子：has_permission 对 ADMIN 直接放行。"""
    return ApiResponse.success(data=await HarnessSessionService.trace_stats(days))


# ==================== 模型可选清单 ====================

models_router = APIRouter(prefix="/models", tags=["深度探索-模型"])


@models_router.get("", summary="可选模型清单（支持工具调用 + 本人授权标注）")
async def list_models(request: Request):
    login_user = await get_login_user(request)
    data = await HarnessSessionService.usable_models(login_user)
    return ApiResponse.success(data={"items": data, "total": len(data)})


# ==================== 能力挂载候选 ====================

options_router = APIRouter(prefix="/options", tags=["深度探索-能力挂载"])


@options_router.get("/{kind}", summary="挂载候选清单（use 口径：自建 ∪ 授权）")
async def list_options(request: Request, kind: str):
    """kind ∈ kb|mcp|tool|skill：知识库/MCP连接/平台工具/技能。

    四口统一返回平铺列表（id/name/description，skill 另带 code、mcp 另带
    type），见 options_service 的口径说明；执行侧 ACL 由 worker 桥再卡一道。
    """
    login_user = await get_login_user(request)
    if kind not in OPTIONS_KINDS:
        return ApiResponse.error(400, f"未知能力类型: {kind}")
    try:
        data = await HarnessOptionsService.options(login_user, kind)
    except ValueError as e:
        return ApiResponse.error(400, str(e))
    return ApiResponse.success(data={"items": data, "total": len(data)})


# ==================== 编排智能体候选（「+智能体」选择器） ====================

orch_agents_router = APIRouter(prefix="/orch-agents", tags=["深度探索-智能体选择"])


@orch_agents_router.get("", summary="可选智能体清单（四模式，use 口径：自建 ∪ 授权）")
async def list_orch_agents(request: Request):
    """深度探索页「+智能体」弹框数据源：四类平铺返回，前端按 mode 分组。

    与 /options 同一口径——任何登录用户可访问，可见集由 ACL 下推（use 口径
    = 自己创建的 ∪ 有使用权限的），不回配置内容；真正跑之前 /chat 再卡一次 ensure_runnable。
    """
    from service.service_harness.services.orch_runtime import usable_agents
    login_user = await get_login_user(request)
    data = await usable_agents(login_user)
    return ApiResponse.success(data={"items": data, "total": len(data)})


# ==================== 沙箱文件（OpenSandbox 工作区代理，M3-4） ====================

sandbox_router = APIRouter(prefix="/sandbox", tags=["深度探索-沙箱文件"])


@sandbox_router.get("/files", summary="沙箱工作区目录列表")
async def harness_sandbox_files(request: Request, path: str = sandbox_file_service.WORKSPACE_ROOT,
                               session_id: str = ""):
    """每用户独立云沙箱（harness-{user_id}），文件跨会话保留。

    首次访问若沙箱从未建过会触发分钟级 bootstrap；正常路径是先对话后浏览
    （worker 已建沙箱，这里走 reattach+resume 快路径）。响应形状与旧
    /api/workflow/sandbox/files 一致，前端零改动切换。
    """
    login_user = await get_login_user(request)
    try:
        data = await sandbox_file_service.list_dir(login_user, path, session_id)
        return ApiResponse.success(data=data)
    except sandbox_file_service.HarnessSandboxError as e:
        return ApiResponse.error(400, str(e))


@sandbox_router.get("/file", summary="查看沙箱文件内容")
async def harness_sandbox_file(request: Request, path: str = sandbox_file_service.WORKSPACE_ROOT,
                              session_id: str = ""):
    """文本截断预览；二进制只回标记（内容走下载口）。"""
    login_user = await get_login_user(request)
    try:
        data = await sandbox_file_service.read_text_file(login_user, path, session_id)
        return ApiResponse.success(data=data)
    except sandbox_file_service.HarnessSandboxError as e:
        return ApiResponse.error(400, str(e))


@sandbox_router.delete("/file", summary="删除沙箱文件或目录（目录连带内容）")
async def harness_sandbox_file_delete(request: Request,
                                      path: str = sandbox_file_service.WORKSPACE_ROOT,
                                      session_id: str = ""):
    """只作用在当前用户自己那只沙箱的工作区，工作区根目录本身拒删。

    不可逆操作（文件浏览口没有回收站），所以前端只给带确认弹窗的行内按钮。
    """
    login_user = await get_login_user(request)
    try:
        data = await sandbox_file_service.delete_entry(login_user, path, session_id)
        return ApiResponse.success(data=data, message="已删除")
    except sandbox_file_service.HarnessSandboxError as e:
        return ApiResponse.error(400, str(e))


@sandbox_router.post("/upload", summary="上传文件到沙箱工作区")
async def harness_sandbox_upload(request: Request, path: str = Form(sandbox_file_service.WORKSPACE_ROOT),
                                 session_id: str = Form(""),
                                 file: UploadFile = File(...)):
    """base64 分块写入（跟 agentscope 快照同款通道，单文件≤200MB）。"""
    login_user = await get_login_user(request)
    content = await file.read()
    try:
        data = await sandbox_file_service.save_file(login_user, path, file.filename or "",
                                                   content, session_id)
        return ApiResponse.success(data=data, message="上传成功")
    except sandbox_file_service.HarnessSandboxError as e:
        return ApiResponse.error(400, str(e))


@sandbox_router.get("/download", summary="下载沙箱文件或目录(zip)")
async def harness_sandbox_download(request: Request, path: str = sandbox_file_service.WORKSPACE_ROOT,
                                  session_id: str = ""):
    import urllib.parse

    login_user = await get_login_user(request)
    try:
        data, name, is_dir = await sandbox_file_service.download(login_user, path, session_id)
    except sandbox_file_service.HarnessSandboxError as e:
        return ApiResponse.error(400, str(e))
    quoted = urllib.parse.quote(name)
    return Response(
        content=data,
        media_type="application/zip" if is_dir else "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"},
    )


# ==================== MCP CLI 托管认证（第 5 类：登录命令只能跑在沙箱里） ====================
# 这类连接器（workbuddy 的 dingtalk 同款）不给 MCP 配置、只给一条 npm 装的登录命令，
# 登录态存在执行那台机器的 CLI 目录里。只有本进程有可用的沙箱（enable_workspace_manager），
# 所以发起/轮询两个口挂在 /api/harness 下，并把沙箱执行器注给 service_workflow 的 mcp_auth；
# /api/workflow/mcp-auth/{id}/connect 会对这一类直接拒提（那边的进程里没沙箱可跑）。

mcp_cli_router = APIRouter(prefix="/mcp-auth", tags=["深度探索-MCP认证(CLI)"])


@mcp_cli_router.post("/{mcp_id}/connect", summary="发起 CLI 托管认证（沙箱内后台登录）")
async def harness_mcp_cli_connect(request: Request, mcp_id: int, session_id: str = "",
                                  force: bool = False):
    """在本人沙箱里后台拉起装包 + 登录，回 stage/scanHint。

    授权链接不在这一份回执里：那一刻 CLI 还没打印，只有 poll 从日志里抓得到（所以
    前端弹一个先转圈、链接到了再变可点的框，而不是一次性展示完整表单）。

    默认接上沙箱里还没结束的那次登录（重复点不会重扫一个码、也不作废上一个码）；
    要换账号重登时带 force=true 强制重起一轮。
    """
    from service.service_workflow.services.mcp_service import McpServerService

    login_user = await get_login_user(request)
    try:
        async with sandbox_file_service.command_channel(login_user, session_id or None) as run:
            data = await McpServerService.connect_cli(login_user, mcp_id, run, force)
        return ApiResponse.success(data=data)
    except (sandbox_file_service.HarnessSandboxError, ValueError) as e:
        return ApiResponse.error(400, str(e))


@mcp_cli_router.post("/{mcp_id}/poll", summary="轮询 CLI 托管认证结果（成了则收回 token）")
async def harness_mcp_cli_poll(request: Request, mcp_id: int, session_id: str = ""):
    """一次往返拿回三份料：状态命令输出、登录日志尾部、登录进程是否已退出。

    检测到登录成功时顺带把 token 读回平台（写 tb_mcp_credential）：worker 侧建连只能用
    库里那份，沙箱里的 CLI 私有文件对它是不可见的。
    """
    from service.service_workflow.services.mcp_service import McpServerService

    login_user = await get_login_user(request)
    try:
        async with sandbox_file_service.command_channel(login_user, session_id or None) as run:
            data = await McpServerService.poll_cli(login_user, mcp_id, run)
        return ApiResponse.success(data=data)
    except (sandbox_file_service.HarnessSandboxError, ValueError) as e:
        return ApiResponse.error(400, str(e))


@mcp_cli_router.post("/{mcp_id}/logout", summary="登出 CLI 托管认证（沙箱内跑 logoutCommand）")
async def harness_mcp_cli_logout(request: Request, mcp_id: int, session_id: str = ""):
    """把这条连接的登出做完：清平台侧登记 + 在沙箱里跑它的 logoutCommand。

    只走 workflow 侧的 DELETE /api/workflow/mcp-auth/{id} 时，沙箱里厂商 CLI 那份登录态是不
    动的（要等下一次发起认证时才被 start_cli 顺手撤掉），页面上看着「已登出」，CLI 其实
    还认得这个人—— 别人拿到同一份沙箱就能接着用他的身份。

    清库在前、开沙箱通道在后（理由见 McpServerService.revoke_cli）：通道起不来时不报 400，
    而是把原因放进 data.logoutOk/logoutError，由前端如实说明还剩哪一半没清。
    """
    from service.service_workflow.services.mcp_service import McpServerService

    login_user = await get_login_user(request)
    try:
        data = await McpServerService.revoke_cli(
            login_user, mcp_id,
            # 注的是「怎么开一条通道」而不是通道本身：服务层要先清完库才决定要不要碰沙箱
            lambda: sandbox_file_service.command_channel(login_user, session_id or None),
        )
        return ApiResponse.success(data=data)
    except ValueError as e:  # 沙箱那边的异常已在 revoke_cli 里收进 data，不会漏到这儿
        return ApiResponse.error(400, str(e))


