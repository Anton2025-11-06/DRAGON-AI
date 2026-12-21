# -*- coding: utf-8 -*-
"""知识库订阅 MCP server：把订阅的检索能力对外暴露成两颗 MCP 工具（list_knowledge_bases + kb_search）。

list_knowledge_bases 回「有权知识库列表（id/名称/用途边界）」，kb_search 接受调用方传的
kb_ids 自行指定本次检索范围：订阅为 DISCOVER 模式时范围不被用户配置定死。

对外经网关转发（``/api/rag/mcp*`` 剥服务名后落到本模块挂载的两颗子应用）：
- Streamable HTTP：``/api/rag/mcp/?token=``    →  下游 mount ``/mcp``（子路 ``/``，故带尾斜杠）
- SSE           ：``/api/rag/mcp-sse/sse?token=`` →  下游 mount ``/mcp-sse``（/sse、/messages/）

为何 Streamable 带尾斜杠：Starlette Mount("/mcp") 只匹配 ``/mcp/...``，裸 ``/mcp`` 会先 307
到 ``/mcp/``；子应用用 streamable_http_path="/" 把唯一端点放到根，拼出来即 ``/mcp/``。
build_call_urls 直接把带尾斜杠的地址交给客户端，避开这次重定向。

token 传递口径（调用侧不带登录态）：
- 优先 HTTP header ``X-Sub-Token`` / ``Authorization``；
- 回落 query ``?token=`` / ``?sub_token=``（streamable 单次请求够用；SSE 因 message POST
  由服务端生成地址、query 不随行，故 SSE 更依赖 header，客户端配置里带上即可）。
一个挂载级 ASGI 中间件把解析到的 token 写进 contextvar，tool 执行时读取，据此调
KbSubscriptionService.retrieve / discover（按 owner 实时 ACL 检索与库发现）。

SDK 兼容：mcp 1.x 是 ``mcp.server.fastmcp.FastMCP``，mcp 2.x 改名 ``mcp.server.mcpserver.MCPServer``；
两颗都有 tool()/sse_app()/streamable_http_app()，这里按可用性择一导入。

生命周期：session_manager 的 run() 必须在父应用 lifespan 内进入。create_app 的
on_ready/on_shutdown 在同一条 lifespan 任务里 yield 前后执行，故把 exit stack 挂在那里；
任一步失败只告警并跳过 MCP（REST 通道不受影响），不阻断整个 service_rag 启动。
"""
from __future__ import annotations

import contextvars
from contextlib import AsyncExitStack
from typing import Any, Optional
from urllib.parse import parse_qs

from common.common_log.log_init import log

# 调用级 token（每个请求由 ASGI 中间件写入，tool 内读取）
_SUB_TOKEN: contextvars.ContextVar[str] = contextvars.ContextVar("kb_sub_token", default="")

_SERVER = None                 # 单例 MCPServer/FastMCP
_STACK: Optional[AsyncExitStack] = None
_MOUNTED = False


def _import_server_cls():
    """mcp 1.x / 2.x 兼容导入。"""
    try:
        from mcp.server.fastmcp import FastMCP
        return FastMCP
    except Exception:  # noqa: BLE001  1.x 没有该模块 → 用 2.x
        from mcp.server.mcpserver import MCPServer
        return MCPServer


def get_server():
    """惰性构建 MCP server 与 kb_search 工具（进程内单例）。"""
    global _SERVER
    if _SERVER is not None:
        return _SERVER
    cls = _import_server_cls()
    server = cls(
        "kb-subscription",
        instructions="按订阅配置检索知识库：调用前需在 URL(query token=) 或请求头"
                     "(X-Sub-Token) 携带订阅 token。可先调 list_knowledge_bases 拿到有权"
                     "知识库列表（id/名称/用途边界），再调 kb_search 并传 kb_ids 自行指定"
                     "本次检索范围（订阅为 DISCOVER 模式时范围不被定死）。")

    @server.tool()
    async def list_knowledge_bases() -> str:
        """列出当前 token 有权检索的知识库（id、名称、用途边界、文档数）。

        agent 先调这颗拿到「有权知识库列表」与每个库的用途描述，再据此在 kb_search
        里传 kb_ids 指定本次要搜哪些库（而不是被订阅预先定死）。
        订阅为 DISCOVER 模式时这里回的是创建人当前可见的全部库；FIXED 模式回订阅开放库。
        """
        from service.service_rag.services.kb_subscription_service import KbSubscriptionService

        token = _SUB_TOKEN.get()
        if not token:
            return "错误：缺少订阅 token（请在 URL 的 token= 参数或 X-Sub-Token 请求头携带）"
        kbs = await KbSubscriptionService.discover(token)
        if not kbs:
            return "当前没有可检索的知识库（订阅可能未开放库，或创建人已失去所有库权限）"
        lines = [f"可检索知识库共 {len(kbs)} 个（kb_search 传 kb_ids 指定本次范围）："]
        for kb in kbs:
            desc = (kb.get("description") or "").strip() or "（未填写用途）"
            lines.append(
                f"- kb_id={kb.get('kbId')} | {kb.get('name')} | 类型={kb.get('kbType')} | "
                f"文档数={kb.get('docCount')} | 用途：{desc}")
        return "\n".join(lines)

    @server.tool()
    async def kb_search(query: str, kb_ids: Optional[list[int]] = None,
                        top_k: Optional[int] = None,
                        score_threshold: Optional[float] = None) -> str:
        """在知识库范围内做向量+关键词检索，返回命中片段。

        :param query: 检索问题/关键词
        :param kb_ids: 本次指定的知识库 id 列表（先用 list_knowledge_bases 获取）；
                       DISCOVER 模式不传则搜创建人全部可见库，FIXED 模式只在订阅开放库内取交集
        :param top_k: 召回条数（仅当订阅为「允许调用方传参」时生效）
        :param score_threshold: 相似度阈值（同上）
        """
        from service.service_rag.schemas.rag_schema import KbSubRetrieveReq
        from service.service_rag.services.kb_subscription_service import KbSubscriptionService

        token = _SUB_TOKEN.get()
        if not token:
            return "错误：缺少订阅 token（请在 URL 的 token= 参数或 X-Sub-Token 请求头携带）"
        req = KbSubRetrieveReq(query=query, kb_ids=kb_ids,
                               top_k=top_k, score_threshold=score_threshold)
        data = await KbSubscriptionService.retrieve(token, req)
        hits = data.get("hits") or []
        lines = [f"命中 {len(hits)} 条；知识库范围 {data.get('kbIds')}"]
        for w in (data.get("warnings") or []):
            lines.append(f"提示：{w}")
        for h in hits:
            lines.append(
                f"- [{h.get('kbName')}/{h.get('docName')}] "
                f"score={round(float(h.get('score') or 0), 4)}: "
                f"{(h.get('content') or '')[:500]}")
        return "\n".join(lines) if hits else "未检索到命中（可能阈值过高或库无匹配内容）"

    _SERVER = server
    return server


# ==================== token 解析 ASGI 中间件 ====================

def _resolve_token(scope: dict) -> str:
    """从 header / query 解析订阅 token（都不带则空串）。"""
    for key, value in scope.get("headers") or []:
        name = key.decode("latin1").lower()
        if name == "x-sub-token":
            return value.decode("latin1").strip()
        if name == "authorization":
            raw = value.decode("latin1").strip()
            return raw[7:].strip() if raw[:7].lower() == "bearer " else raw
    qs = parse_qs((scope.get("query_string") or b"").decode("latin1"))
    for k in ("token", "sub_token", "subToken"):
        if qs.get(k):
            return qs[k][0].strip()
    return ""


def _wrap_child(child_app: Any):
    """把 token 写进 contextvar 后转给子应用；纯 ASGI 包装，不改变子应用行为。"""
    async def asgi(scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            _SUB_TOKEN.set(_resolve_token(scope))
        await child_app(scope, receive, send)
    return asgi


# ==================== 挂载 + 生命周期 ====================

def _transport_security_kwargs() -> dict:
    """关掉 MCP SDK 的 DNS-rebinding 防护（否则经网关转发过来的公网 Host 会被判 421）。

    SDK 的 sse_app()/streamable_http_app() 在 host=127.0.0.1 默认会自动启用防护，
    allowed_hosts 只放行 localhost，经 nginx/网关后 Host 变成公网地址 → 直接 421
    Invalid Host header。本服务已在网关做了 sub_token 鉴权 + 下游 owner ACL，这层防护多余。
    旧版 SDK 无 transport_security 入参/类，拿不到时回退空 kwargs（不影响挂载）。
    """
    try:
        from mcp.server.transport_security import TransportSecuritySettings
        return {"transport_security": TransportSecuritySettings(
            enable_dns_rebinding_protection=False)}
    except Exception as e:  # noqa: BLE001
        log.warning("未能关闭 MCP DNS-rebinding 防护（旧版 SDK）：{}，公网访问可能被 421 拦截", e)
        return {}


def mount_mcp(app) -> None:
    """在 service_rag 的 FastAPI 上挂载 SSE + Streamable 两颗子应用（幂等）。

    路径契约（见模块头）：Streamable 走 /mcp，SSE 走 /mcp-sse（/mcp-sse/sse、/mcp-sse/messages/）。
    """
    global _MOUNTED
    if _MOUNTED:
        return
    # get_server 也可能失败（mcp 包未装/版本对不上）：整个挂载都在 try 内，
    # 保证 import 期调用本函数绝不会把 service_rag 拖崩。
    try:
        server = get_server()
        sec_kwargs = _transport_security_kwargs()
        # streamable 子路设为 "/"：挂在 /mcp 下即 /mcp/（带尾斜杠才能被 Mount 匹配）
        stream_app = server.streamable_http_app(streamable_http_path="/", **sec_kwargs)
        app.mount("/mcp", _wrap_child(stream_app))
        sse_app = server.sse_app(**sec_kwargs)
        app.mount("/mcp-sse", _wrap_child(sse_app))
        _MOUNTED = True
        log.info("知识库订阅 MCP 已挂载：/mcp/（streamable）、/mcp-sse/sse（sse）")
    except Exception as e:  # noqa: BLE001
        log.error("知识库订阅 MCP 挂载失败（REST 通道不受影响）：{}", e)


async def mcp_start() -> None:
    """进入 session_manager 生命周期（在 create_app 的 on_ready 里调用）。失败仅告警。"""
    global _STACK
    if _STACK is not None:
        return
    try:
        server = get_server()
        manager = getattr(server, "session_manager", None)
        runner = getattr(manager, "run", None)
        if runner is None:
            log.warning("MCP session_manager 不可用，跳过生命周期桥接（SSE/Streamable 可能无法建会话）")
            return
        stack = AsyncExitStack()
        await stack.enter_async_context(runner())
        _STACK = stack
        log.info("知识库订阅 MCP session_manager 已启动")
    except Exception as e:  # noqa: BLE001
        # on_ready 在 create_app 的 try 内，这里必须吞异常，否则 MCP 起不来会阻断整个服务启动。
        log.error("MCP session_manager 启动失败（REST 通道不受影响）：{}", e)
        _STACK = None


async def mcp_stop() -> None:
    """释放 session_manager（在 create_app 的 on_shutdown 里调用；吞异常不挡退出）。"""
    global _STACK
    if _STACK is None:
        return
    try:
        await _STACK.aclose()
    except Exception as e:  # noqa: BLE001
        log.warning("MCP session_manager 关闭失败：{}", e)
    finally:
        _STACK = None
