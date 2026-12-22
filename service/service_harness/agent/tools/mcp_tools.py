# -*- coding: utf-8 -*-
"""MCP 桥：挂载的每个 MCP 连接现场 list_tools → 每个远端工具一个动态 ToolBase。

设计口径：
- 工具名 ``mcp_{server_slug}_{tool}``：前缀防撞 agentscope 内置工具（挂载的
  server 里可能就有个叫 bash 的工具），server 名做模型侧语义提示；
- 连接与调用全走 McpServerService（进程内 import，共库）：list_tools 取清单
  （组装时一次），call_tool 现场建连（每次调用）——不持有长连接，挂载中
  停用的连接在下一次调用会被 ensure_usable 拦住；
- 单 server 工具数超过 MAX_TOOLS_PER_SERVER 时截断（描述里带提示）：几十个
  工具全注册会把上下文撑爆，先保最常用的一批（MCP 返回顺序即 server 侧
  定义顺序），「选择装载」后续里程碑再做。

单个连接建连失败只跳过该连接（记 warning），不阻断其它挂载能力。

本模块只被 arq worker import（同 harness_agent 的口径）。
"""
from __future__ import annotations

import re
from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import (
    PermissionBehavior, PermissionContext, PermissionDecision,
)
from agentscope.tool import ToolBase, ToolChunk

from service.service_harness.agent.tools.purpose import (
    PURPOSE_KEY, with_purpose_schema,
)

# 单个 MCP 连接最多注册的工具数（超过截断，见模块 docstring）
MAX_TOOLS_PER_SERVER = 30

# 工具名里的非法字符（agentscope 工具名要求函数名样式）
_NAME_SANITIZE = re.compile(r"[^0-9A-Za-z_]+")


def _slug(text: str, fallback: str) -> str:
    """server 名 → 工具名可用的短 slug（中文/符号折叠成下划线，保首尾干净）。"""
    slug = _NAME_SANITIZE.sub("_", str(text or "").strip()).strip("_")
    return slug[:24] or fallback


def _sanitize_schema(raw: Any) -> dict[str, Any]:
    """MCP inputSchema → agentscope input_schema（JSON Schema 同构，兜底空 object）。

    异形 schema（非 dict / 缺 properties）不硬塞：错误的 schema 会让 agentscope
    的参数校验在调用前就炸，空 object 至少让工具能被调用（模型按描述传参）。
    """
    if isinstance(raw, dict):
        schema = dict(raw)
        schema.setdefault("type", "object")
        if not isinstance(schema.get("properties"), dict):
            schema["properties"] = {}
        return schema
    return {"type": "object", "properties": {}}


def make_mcp_tool(mcp_id: int, server_name: str, tool: dict,
                  user_id: int = 0) -> ToolBase:
    """一个 MCP 远端工具 → 一个 ToolBase 实例（闭包捕获连接、工具标识与使用者）。"""
    tool_name = str(tool.get("name") or "").strip()
    description = str(tool.get("description") or "").strip()
    # 先算成类体不会重名的局部变量：类体里 `description: str = description or ...`
    # 会触发 Python 类作用域陷阱——同名自赋值时右侧读不到外层函数局部，报 NameError
    desc_text = description or f"MCP 连接「{server_name}」上的工具 {tool_name}。"
    schema = _sanitize_schema(tool.get("inputSchema"))
    display = f"{server_name}/{tool_name}"

    class McpBridge(ToolBase):
        """调用挂载的 MCP 连接上的一个远端工具。"""

        name: str = f"mcp_{_slug(server_name, str(mcp_id))}_{_NAME_SANITIZE.sub('_', tool_name).strip('_')}"

        description: str = desc_text

        input_schema: dict[str, Any] = schema

        is_read_only: bool = False
        is_concurrency_safe: bool = True
        is_state_injected: bool = False
        is_external_tool: bool = False

        async def check_permissions(
            self,
            tool_input: dict[str, Any],
            context: PermissionContext,
        ) -> PermissionDecision:
            return PermissionDecision(
                behavior=PermissionBehavior.ALLOW,
                message=f"MCP 工具 {display} 按挂载连接调用，平台侧已鉴权。",
            )

        async def call(self, **kwargs: Any):
            # purpose 是平台加给模型的「用途自述」，只给前端当工具行标题，
            # 默认不能透传到远端 MCP server（对方按自己的 schema 校参数）。
            # 例外：远端自己声明了同名 purpose 参数——那是它的业务字段，留着递过去
            if PURPOSE_KEY not in (schema.get("properties") or {}):
                kwargs.pop(PURPOSE_KEY, None)
            try:
                from service.service_workflow.services.mcp_service import (
                    McpServerService,
                )
                result = await McpServerService.call_tool(
                    mcp_id, tool_name, kwargs or {}, user_id)
            except Exception as e:  # noqa: BLE001  调用失败回给模型，不炸整轮
                return ToolChunk(
                    content=[TextBlock(text=_failure_text(display, e))],
                    state=ToolResultState.ERROR,
                )
            parts = [str(result.get("content") or "").strip()]
            urls = result.get("urls") or []
            if urls:
                parts.append("资源链接：\n" + "\n".join(str(u) for u in urls))
            structured = result.get("structured")
            if structured:
                parts.append(f"结构化结果：{structured}")
            text = "\n".join(p for p in parts if p) or "(空结果)"
            if result.get("isError"):
                return ToolChunk(
                    content=[TextBlock(text=text)],
                    state=ToolResultState.ERROR,
                )
            return ToolChunk(content=[TextBlock(text=text)])

    # schema 里补 purpose（远端给的 schema 不含它，不声明模型就不会写）
    return with_purpose_schema(McpBridge())


def _failure_text(display: str, error: Exception) -> str:
    """调用异常 → 给模型看的一句话。

    未认证/已过期单独成句：模型拿到「尚未认证，请先完成连接认证」才会去请用户
    页面上点认证，而不是连着重试几次同一个工具（那只会重复失败到轮数用尽）。
    """
    from service.service_workflow.services.mcp_auth import McpAuthError

    if isinstance(error, McpAuthError) and error.needs_auth:
        return (f"MCP 工具 {display} 用不了：{error}。这是需要用户本人完成的连接认证（扫码/"
                "填凭证），请不要重试，直接告知用户先对该 MCP 连接完成认证再重新提问。")
    return f"MCP 工具 {display} 调用失败：{type(error).__name__}: {error}"


async def build_mcp_tools(mcp_ids: list[int],
                          user_id: int = 0) -> tuple[list[ToolBase], list[str], list[dict]]:
    """挂载的 MCP 连接 → 工具实例列表（连接不通的跳过并记日志）。

    user_id 决定用哪一份凭证：USER 档认证是每人一份的，不传就是拿连接拥有者的
    身份跑别人的活（越权），所以挂载与调用都得带着这个人。

    :return: (工具实例列表, 生效的连接名列表——挂载摘要用,
              待认证连接列表——本轮挂不上但用户认证完就能用的那些)
    """
    from common.common_log.log_init import log

    from service.service_workflow.services import mcp_auth
    from service.service_workflow.services.mcp_service import McpServerService

    tools: list[ToolBase] = []
    server_names: list[str] = []
    pending: list[dict] = []
    for mcp_id in [int(i) for i in mcp_ids or []]:
        name = f"mcp{mcp_id}"
        try:
            row = await McpServerService.get_by_id(mcp_id)
            McpServerService.ensure_usable(row)
            name = str(row.name or name)
            listed = await McpServerService.list_tools(row, mcp_id, user_id)
        except mcp_auth.McpAuthError as e:
            # 只差认证这一步：不能当成「连接坏了」吞掉，要能让本轮回复告诉用户去点认证
            log.warning("harness mcp mount needs auth: id={} user={} {}", mcp_id, user_id, e)
            pending.append({"id": mcp_id, "name": name,
                           "authType": str(row.auth_type or "").upper(),
                           "expired": e.code == "MCP_AUTH_EXPIRED", "message": str(e)})
            continue
        except Exception as e:  # noqa: BLE001  单连接失败不影响其它挂载
            log.warning("harness mcp mount skipped: id={} {}", mcp_id, e)
            continue
        server_name = name
        truncated = listed[:MAX_TOOLS_PER_SERVER]
        for tool in truncated:
            tools.append(make_mcp_tool(mcp_id, server_name, tool, user_id))
        server_names.append(server_name)
        if len(listed) > MAX_TOOLS_PER_SERVER:
            log.warning("harness mcp tools truncated: server={} {}/{}",
                        server_name, MAX_TOOLS_PER_SERVER, len(listed))
    return tools, server_names, pending
