import ast
import asyncio
import base64
import inspect
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from sqlalchemy import delete, func, select, update

from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_permission.permission import is_admin
from common.common_permission.resource_guard import (
    ACTION_DELETE, ACTION_EDIT, ACTION_TEST, ACTION_USE, build_visible_cond, decorate_actions,
    ensure_action, ensure_any,
)
from common.common_utils.creator_util import attach_creator
from service.service_workflow.models.agent_entity import McpServer
from service.service_workflow.services import mcp_auth
from service.service_workflow.services.mcp_auth import McpAuthError

# MCP 连接测试超时（秒）：SDK initialize + 工具清单握手必须在此时限内完成
_PROBE_TIMEOUT = 5.0

# 连接类型：两种 HTTP（SSE / Streamable HTTP）+ 本地子进程（STDIO）。
# STREAMABLE_HTTP 是 15 字符，tb_mcp_server.type 是 VARCHAR(16)，加长名字前先看涨不涨。
TYPE_SSE = "SSE"
TYPE_STREAMABLE_HTTP = "STREAMABLE_HTTP"
TYPE_STDIO = "STDIO"
TRANSPORT_TYPES = (TYPE_SSE, TYPE_STREAMABLE_HTTP, TYPE_STDIO)


def _norm_type(type_) -> str:
    """连接类型归一：存小写/中划线写法（照抄外部 JSON 的 streamable-http）也能认。"""
    return str(type_ or TYPE_SSE).strip().upper().replace("-", "_")


def _norm_auth_type(type_) -> str:
    """认证方式归一（转发给 mcp_auth，本模块只关心「要不要注入」）。"""
    return mcp_auth._norm_auth(type_)  # noqa: SLF001  内部工具，不另开一层公开名字


# ==================== 连接模型：现场建连，用完即关 ====================
# 不做进程内 ClientSession 缓存：缓存的会话底下是 async generator 流（SSE / Streamable HTTP）
# 或子进程（STDIO），服务端回收或事件循环切换后就会变成一条已断的连接（报错表现为
# "Connection closed"），且 API 进程与 arq worker 各持一份、多实例下根本无法共享。因此每次
# list/call 都按配置现建一条连接，靠 SDK 上下文管理器在退出时逐层关闭，不留任何跨请求存活的对象。
#
# 这个口径顺带解决了认证的时效问题：带 TTL 的 token 只在构造传输层那一刻取一次并注入，
# 不存在「长连接持着过期 token 不放」的状态（过期校验见 mcp_auth.get_access_token）。


class McpServerService:
    """MCP 服务器连接配置：CRUD + 连通性测试 + 工具探测（SSE/Streamable HTTP/STDIO 三种模式）"""

    # ==================== 查询 ====================
    @staticmethod
    async def page(login_user: dict, page: int = 1, page_size: int = 10,
                   name: str = None, status: int = None) -> dict:
        """分页查询 MCP 连接配置（非创建人且非管理员时隐藏 SSE url 值）"""
        viewer_id = int(login_user.get("user_id") or 0)
        viewer_admin = is_admin(login_user)
        async with mysql_client.get_session() as session:
            conds = []
            if name:
                conds.append(McpServer.name.like(f"%{name}%"))
            if status is not None:
                conds.append(McpServer.status == status)
            # 可见 = 我创建的 ∪ 数据权限命中 ∪ 持有 view 授权（ADMIN 不限），与单点判定同源
            visible = build_visible_cond(login_user, "mcp", McpServer.id, McpServer.created_by)
            if visible is not None:
                conds.append(visible)
            total = (await session.execute(
                select(func.count()).select_from(McpServer).where(*conds))).scalar()
            rows = (await session.execute(
                select(McpServer).where(*conds)
                .order_by(McpServer.id.desc())
                .limit(page_size).offset((page - 1) * page_size))).scalars().all()
            items = [McpServerService._to_dict(r, viewer_id, viewer_admin) for r in rows]
            await decorate_actions(login_user, "mcp", items, session=session)
            # 创建人名字：MCP 页要能看出该找谁要授权（一次批量查，不按行数打查询）
            await attach_creator(items, session=session)
        # 认证状态按「看列表这个人」算一次批量：列表里就得能看出哪条还没扫码，
        # 否则要点开弹窗才知道没认证；也不能把别人的状态当自己的显示
        states = await mcp_auth.auth_states(rows, viewer_id)
        for item in items:
            st = states.get(item["id"])
            if item["authType"] == mcp_auth.AUTH_NONE:
                item["authorized"] = True
            elif st:
                item["authorized"] = st["authorized"]
                item["authExpired"] = st["expired"]
                item["authExpiresAt"] = st["expiresAt"]
            else:
                item["authorized"] = False
        return {"total": total, "items": items}

    @staticmethod
    def _to_dict(row: McpServer, viewer_id: int = 0, viewer_admin: bool = False) -> dict:
        """ORM 行转字典：status 统一转 bool（前端 dict-switch 使用）。

        SSE url 属敏感连接地址：非创建人且非管理员时置空并标 urlHidden，
        前端据此隐藏值；后端 update 会忽略空的 url，避免非创建人回写时误清。
        认证侧同口径：auth_secret 一个字节都不下发，auth_config 里的 clientSecret
        由 public_config 剔成 hasClientSecret 布尔。
        """
        hidden = (not viewer_admin) and (row.created_by != viewer_id)
        return {
            "id": row.id, "name": row.name, "type": row.type,
            "url": "" if hidden else row.url,
            "urlHidden": hidden,
            "command": row.command, "args": row.args, "env": row.env,
            "status": bool(row.status), "created_by": row.created_by,
            "create_time": row.create_time, "update_time": row.update_time,
            "description": row.description,
            "authType": _norm_auth_type(row.auth_type),
            "authScope": row.auth_scope or mcp_auth.SCOPE_SHARED,
            "authConfig": mcp_auth.public_config(mcp_auth.soft_loads(row.auth_config)),
            # 只回「配了没有」：连接级共享凭证的值属机密，列表页只需知道要不要提醒去认证
            "authConfigured": bool(mcp_auth.soft_loads(row.auth_secret)),
        }

    @staticmethod
    async def options(login_user: dict) -> list:
        """启用中 MCP 连接的下拉清单，供工作流 MCP_TOOL 节点选连接。

        按 use 过滤，而不是直接复用管理页的 page：page 的口径是 view（能看见这条连接的
        配置），而「使用MCP」是一档单独的授权——只被授到 use 的人本来就不该在管理页看到
        它的地址/参数，但在节点里**必须**选得到，否则授权等于没授。

        只回 id/name/type/description：url、env 这些连接参数一个都不带，工具清单另走
        /mcp-server/{id}/tools（那里按 tools∪use 放行）。

        authType 与本人是否已认证一并带出：深度探索页选连接时要能当场看出哪条
        还需要扫码，不然要等到工具调用失败才发现（那时已经浪费了一轮对话）。
        """
        async with mysql_client.get_session() as session:
            stmt = select(McpServer).where(McpServer.status == 1)
            visible = build_visible_cond(login_user, "mcp", McpServer.id,
                                         McpServer.created_by, action=ACTION_USE)
            if visible is not None:
                stmt = stmt.where(visible)
            rows = (await session.execute(
                stmt.order_by(McpServer.id.desc()))).scalars().all()
        user_id = int(login_user.get("user_id") or 0)
        # 状态批量算（一次凭证查询）：下拉逐条查库会把 options 做成 N+1
        states = await mcp_auth.auth_states(rows, user_id)
        out: list = []
        for r in rows:
            item = {"id": r.id, "name": r.name, "type": r.type, "description": r.description,
                    "authType": _norm_auth_type(r.auth_type)}
            st = states.get(r.id)
            if st:
                item.update({"authorized": st["authorized"], "authExpired": st["expired"],
                             "authExpiresAt": st["expiresAt"]})
            elif item["authType"] != mcp_auth.AUTH_NONE:
                item["authorized"] = False
            out.append(item)
        return out

    @staticmethod
    async def get_by_id(id_: int) -> Optional[McpServer]:
        async with mysql_client.get_session() as session:
            return (await session.execute(
                select(McpServer).where(McpServer.id == id_))).scalar_one_or_none()

    @staticmethod
    def ensure_usable(row: Optional[McpServer]) -> None:
        """业务侧可用性检查：连接不存在**或已停用**都不许用。

        与 ToolService.load_for_node 的「工具已停用」同一口径：停用就是“暂时关掉”，
        挂在这里的连接不能被 MCP_TOOL 节点、LLM 的 MCP 工具拿去跑，否则页面以为
        已经摘干净了、实际工作流还在调。管理页的「测试连接」与「查看工具列表」
        不走这里（停用状态下也得让人能排查，否则只能先启用才能测）。
        """
        if row is None:
            raise ValueError("MCP 连接不存在（已被删除？）")
        if not row.status:
            raise ValueError(f"MCP 连接已停用: {row.name}")

    @staticmethod
    async def load_for_action(login_user: dict, id_: int, action: str) -> McpServer:
        """取连接 + 卡动作（管理页入口专用）：行已在手上，owner 不再查一次库。

        只卡调用类动作，不卡 view：测试连接/拉工具清单/调工具都会真的外连第三方系统，
        没被授到对应档的人只能看到这条连接叫什么名字。
        """
        row = await McpServerService.get_by_id(id_)
        if row is None:
            raise ValueError("MCP 连接不存在（已被删除？）")
        await ensure_action(login_user, "mcp", id_, action, owner_id=row.created_by)
        return row

    @staticmethod
    async def load_for_any(login_user: dict, id_: int, actions: list) -> McpServer:
        """取连接 + 卡「任一动作」：一件事被两档动作支撑时的入口（见 resource_guard.ensure_any）。

        工作流 MCP 节点拉工具清单走这里：只被授到「使用MCP」的人也要能拿到工具，
        否则他在节点里选得到连接却配不了参数。
        """
        row = await McpServerService.get_by_id(id_)
        if row is None:
            raise ValueError("MCP 连接不存在（已被删除？）")
        await ensure_any(login_user, "mcp", id_, actions, owner_id=row.created_by)
        return row

    # ==================== SDK 连接与会话管理 ====================

    @staticmethod
    def _http_url(row: McpServer, type_label: str) -> str:
        """两种 HTTP 传输共用的地址校验：非空 + http(s) 绝对地址。"""
        url = row.url
        if not url:
            raise ValueError(f"{type_label} 连接地址不能为空")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"{type_label} 地址需以 http:// 或 https:// 开头")
        return url

    @staticmethod
    def _with_query(url: str, query: dict) -> str:
        """凭证拼进 URL query（覆盖 workbuddy 的 urlTemplate="…?ak=${VAR}" 那类）。

        自己拼而不依赖 httpx 的 params 参数：Streamable HTTP 的 SDK 封装在不同版本里
        对 http_client 的用法不一样，把地址算成最终形态可以避开这层差异。同名 key
        以凭证值为准（地址里已带 ak=占位值的场景就是这么来的）。
        """
        if not query:
            return url
        parts = urlparse(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        keep = [(k, v) for k, v in pairs if k not in query]
        keep.extend((k, str(v)) for k, v in query.items())
        return urlunparse(parts._replace(query=urlencode(keep)))

    @staticmethod
    def _http_client(headers: dict):
        """带默认头的 httpx 客户端，供 SDK 支持 http_client 入参的版本用。

        timeout 给的是 read：SSE 那一路长连接读等待得比这宽，但 streamable 的请求级
        超时放这里合适；不读环境代理（trust_env=False）与本仓 common_httpx 同口径。
        """
        import httpx

        return httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(30.0, read=120.0),
                                 follow_redirects=True, trust_env=False)

    @classmethod
    @asynccontextmanager
    async def _streamable_http(cls, url: str, headers: dict = None):
        """Streamable HTTP 传输层，出口统一成 (read, write) 两路。

        mcp SDK 两个大版本在这里必须抹平，否则 _session 的解包当场炸：
        - 函数名：1.x 叫 streamablehttp_client，2.x 改名 streamable_http_client；
        - 元组长度：1.x yield (read, write, get_session_id)，2.x 只 yield (read, write)；
        - 鉴权头：2.x 的签名没有 headers 参数，得自己构造 http_client 传进去。
        只取前两路、丢掉 get_session_id：本模块每次现建连用完即关（见文件头口径），
        没有要复用的会话 id。

        要带凭证的连接不再需要退回 SSE：按签名探测选 http_client / headers 两条注入路子，
        两者都不支持时才明确报错（而不是静默发一条不带鉴权头的请求、把 401 丢给用户）。
        """
        try:
            from mcp.client.streamable_http import streamable_http_client as client
        except ImportError:
            try:
                from mcp.client.streamable_http import streamablehttp_client as client
            except ImportError as e:  # noqa: BLE001  模块在但名字没有 = SDK 太老
                raise ValueError(
                    'mcp SDK 版本过低，不支持 Streamable HTTP，请执行 pip install -U "mcp>=1.8"'
                ) from e
        kwargs: dict = {}
        if headers:
            names = set(inspect.signature(client).parameters)
            if "http_client" in names:
                kwargs["http_client"] = cls._http_client(headers)
            elif "headers" in names:
                kwargs["headers"] = headers
            else:
                raise ValueError(
                    "当前 mcp SDK 的 Streamable HTTP 客户端无法注入请求头，"
                    '请升级 pip install -U "mcp>=1.8"，或把该连接改走 SSE')
        async with client(url, **kwargs) as streams:
            yield streams[0], streams[1]

    @classmethod
    def _transports(cls, row: McpServer, user_id: int = 0):
        """按配置行返回传输层上下文管理器（此时尚未建连）。

        row 为 McpServer ORM 行（get_by_id 结果或 test_params 构造的临时对象），
        读取 type/url/command/args/env 与 _make_transports 预算好的注入属性。
        - SSE：mcp.client.sse.sse_client(url, headers)（凭证进请求头 + 可选 query）
        - STREAMABLE_HTTP：mcp.client.streamable_http（注入路子见 _streamable_http）
        - STDIO：mcp.client.stdio.stdio_client(StdioServerParameters(command, args, env))

        注：注入值不在这里算（取 token 要 await），只读 _make_transports 挂在 row
        临时属性上的结果；绕过 _session 直接调本函数的调用方拿到的是无凭证连接。
        """
        try:
            from mcp.client.sse import sse_client
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ImportError as e:  # noqa: BLE001
            raise ValueError("mcp SDK 未安装，请执行 pip install mcp") from e

        type_ = _norm_type(row.type)
        if type_ == TYPE_STDIO:
            command = row.command
            if not command:
                raise ValueError("STDIO 启动命令不能为空")
            cmd_args = McpServerService._parse_json(row.args, "args")
            if cmd_args and not isinstance(cmd_args, list):
                raise ValueError("STDIO 参数必须是 JSON 数组格式")
            env_dict = McpServerService._parse_json(row.env, "env") or None
            # 子进程拿不到 HTTP 头，凭证按「字段名即环境变量名」注入（与 workbuddy
            # 在 mcp.json 里写 env 的做法一致）
            stdio_env = getattr(row, "_stdio_env", None) or {}
            if stdio_env:
                env_dict = {**(env_dict or {}), **stdio_env}
            params = StdioServerParameters(
                command=command,
                args=[str(a) for a in (cmd_args or [])],
                env=env_dict,
            )
            return stdio_client(params)
        headers = getattr(row, "_auth_headers", None) or {}
        query = getattr(row, "_auth_query", None) or {}
        if type_ == TYPE_SSE:
            McpServerService._parse_json(row.env, "env")  # 仅校验 env 格式合法；沿用旧格式时静默
            url = cls._with_query(cls._http_url(row, "SSE"), query)
            return sse_client(url, headers={"Accept": "text/event-stream", **headers})
        if type_ in (TYPE_STREAMABLE_HTTP, "STREAMABLEHTTP"):
            url = cls._with_query(cls._http_url(row, "Streamable HTTP"), query)
            return cls._streamable_http(url, headers)
        raise ValueError(f"不支持的连接类型: {row.type}（可选 {'/'.join(TRANSPORT_TYPES)}）")

    @classmethod
    @asynccontextmanager
    async def _session(cls, row, user_id: int = 0):
        """现场建一条已完成 initialize 的会话，退出时由 SDK 上下文逐层收尾。

        两层 with 的嵌套不能合并：ClientSession 一进场就要拿到读写流，退出顺序必须是
        先会话、后传输层（STDIO 下才不会漏下子进程）。
        """
        from mcp import ClientSession  # 延迟 import：未装 mcp 时不影响本模块 CRUD 接口

        async with cls._make_transports(row, user_id) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session

    @classmethod
    @asynccontextmanager
    async def _make_transports(cls, row: McpServer, user_id: int):
        """先算完凭证注入（要查库），再把现成的 headers/query 交给 _transports。

        _transports 是同步函数（sse_client/stdio_client 本身就是上下文管理器），而
        取 token 要 await，所以注入分两段算：这里算 HTTP 头与 query、STDIO env，
        挂到行的临时属性上供 _transports 读；自己包成异步上下文管理器，退出时
        把传输层的关闭交给内层（_transports 的返回值）负责。

        认证没配好时在这里就抛 McpAuthError：比让 SDK 拿 401 后抛一个看不出原因的
        异常早一轮，报错文案能直接透到页面告诉用户「去认证」。
        """
        headers: dict = {}
        query: dict = {}
        stdio_env: dict = {}
        if _norm_auth_type(getattr(row, "auth_type", None)) != mcp_auth.AUTH_NONE:
            if _norm_type(row.type) == TYPE_STDIO:
                stdio_env = await mcp_auth.build_stdio_env(row, user_id)
            else:
                headers, query = await mcp_auth.build_injection(row, user_id)
        # 临时属性：row 可能是 test_params 现造的 ORM 对象，不落库、不跨请求存活
        row._auth_headers = headers  # noqa: SLF001  仅本次建连内使用
        row._auth_query = query  # noqa: SLF001
        row._stdio_env = stdio_env  # noqa: SLF001
        async with cls._transports(row, user_id) as streams:
            yield streams[0], streams[1]

    # ==================== 工具清单 / 工具调用 ====================

    @staticmethod
    async def list_tools(row, server_id: int = 0, user_id: int = 0) -> list:
        """按配置行取工具清单（tools/list），返回可序列化 dict 列表。

        现场建连、取完即关，所以失败一次就是“这条连接现在不通”，不会拖到下次。
        user_id 决定用哪一份凭证（USER 档认证是每人一份的）。
        """
        async with McpServerService._session(row, user_id) as session:
            listed = await session.list_tools()
        items: list = []
        for t in (listed.tools or []):
            # SDK 2.x Tool 模型字段为 input_schema；兜底兼容 inputSchema
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
            items.append({
                "server_id": server_id,
                "name": getattr(t, "name", ""),
                "description": getattr(t, "description", "") or "",
                "inputSchema": dict(schema) if schema else {},
            })
        return items

    @staticmethod
    async def batch_tools(server_ids: list, user_id: int = 0) -> list:
        """并发获取多个 MCP 服务器的真实工具清单（tools/list）。

        单个失败不影响其他服务器（该服务器记一条告警后降级为空）。
        “未认证”也算单点失败：这里吞异常，由上层（harness 工具桥）从报错里取出
        needs_auth 语义后再引导用户去认证。
        """
        if not server_ids:
            return []
        results: list = []

        async def _one(server_id: int) -> None:
            try:
                row = await McpServerService.get_by_id(server_id)
                McpServerService.ensure_usable(row)
                results.extend(await McpServerService.list_tools(row, server_id, user_id))
            except Exception as e:  # noqa: BLE001
                log.warning("mcp list_tools failed server={}: {}", server_id, e)

        await asyncio.gather(*(_one(sid) for sid in server_ids))
        return results

    @staticmethod
    async def call_tool(mcp_id: int, tool_name: str, arguments: dict = None,
                        user_id: int = 0) -> dict:
        """调用 MCP 工具（tools/call）：每次现场建连，用完即关。

        不再做“失败后重连重试一次”：那是为缓存的旧连接打的洞，现建模式下首次失败就是真失败。
        返回 {content, urls, isError, structured}：文本/资源内容提取为 content，
        图片/音频二进制转 data URI，便于上层节点与前端直接消费。
        """
        arguments = arguments or {}
        row = await McpServerService.get_by_id(mcp_id)
        # 停用的连接不得调用：这一道是兵家必争——【MCP工具】节点与 LLM 的 MCP 工具
        # 都走本方法，装配时启用、执行中途被停用的情况也能拦住
        McpServerService.ensure_usable(row)
        async with McpServerService._session(row, user_id) as session:
            result = await session.call_tool(tool_name, arguments)
        return McpServerService._tool_result_to_dict(result)

    @staticmethod
    def _tool_result_to_dict(result) -> dict:
        """CallToolResult → 可 JSON 序列化 dict（文本/资源提取 + 二进制转 data URI）。"""
        texts: list = []
        urls: list = []
        for block in getattr(result, "content", None) or []:
            btype = getattr(block, "type", None)
            text = getattr(block, "text", None)
            if text:
                texts.append(str(text))
            elif btype in ("image", "audio"):
                data = getattr(block, "data", None)
                mime = getattr(block, "mimeType", None) or ""
                if isinstance(data, bytes):
                    data = base64.b64encode(data).decode()
                if data:
                    urls.append(f"data:{mime};base64,{data}")
            elif btype == "resource":
                uri = getattr(block, "uri", None) or getattr(block, "blob", None)
                if uri and not isinstance(uri, bytes):
                    urls.append(str(uri))
        return {
            "content": "\n".join(texts),
            "urls": urls,
            "isError": bool(getattr(result, "isError", False)),
            "structured": getattr(result, "structuredContent", None),
        }

    # ==================== 新增 / 更新 / 删除 ====================
    @staticmethod
    async def create(name: str, type_: str, url: str = None, command: str = None,
                     args: str = None, env: str = None, status: bool = True,
                     created_by: int = 0, description: str = None,
                     auth_type: str = None, auth_config: dict = None,
                     auth_secret: dict = None, auth_scope: str = None) -> int:
        auth = McpServerService._validated_auth(
            type_, auth_type, auth_config, auth_secret, auth_scope, url, command)
        async with mysql_client.get_session() as session:
            server = McpServer(name=name, type=type_, url=url, command=command,
                               args=args, env=env, status=1 if status else 0,
                               created_by=created_by, description=description, **auth)
            session.add(server)
            await session.flush()
            new_id = server.id
            await session.commit()
            log.info(f"McpServer created: {name} ({type_}) auth={auth.get('auth_type')}")
            return new_id

    @staticmethod
    def _validated_auth(type_: str, auth_type, auth_config: dict, auth_secret: dict,
                        auth_scope: str, url: str = None, command: str = None,
                        old_cfg: dict = None) -> dict:
        """认证声明校验 + 转列值（新增/更新共用）。

        STDIO 只允许静态凭证与 CLI 托管：OAUTH/DEVICE 的回调靠浏览器跳转，子进程连不上
        回跳地址，配了也永远认证不完（不如在保存时就拒掉）。CLI 托管反而就是 STDIO
        那一档的常见形态——厂商给一条登录命令 + 一个 stdio server，token 走环境变量注入。

        old_cfg 是库里那份：auth_config 整份覆盖写，而 public_config 下发时恰恰把两处
        机密剔掉了——loginEnv 里撞名的值脱敏成 ***，clientSecret 干脆不出现（只回一个
        hasClientSecret 布尔）。不按库里旧值补回，用户改个连接名就会把 DWS_CLIENT_SECRET
        和 clientSecret 一起洗掉，而下一次换 token 才报一个看不懂的 401。
        """
        if auth_type is None:
            return {}
        # 能不能发现授权服务器只看「有没有 http 地址」：STDIO 只有 command 时无处发现
        checked = mcp_auth.validate_auth_config(auth_type, auth_config or {},
                                               auth_scope or mcp_auth.SCOPE_SHARED, bool(url))
        if _norm_type(type_) == TYPE_STDIO and checked["authType"] in (mcp_auth.AUTH_OAUTH,
                                                                      mcp_auth.AUTH_DEVICE):
            raise ValueError("STDIO 连接不支持 OAuth/设备码认证（无浏览器回跳地址），"
                             "请改用静态凭证")
        checked_cfg = checked["authConfig"]
        # hasClientSecret 是下发时才添的只读标记（见 public_config），表单原样带回来不该落库
        checked_cfg.pop("hasClientSecret", None)
        checked_env = checked_cfg.get("loginEnv")
        old_env = (old_cfg or {}).get("loginEnv")
        if isinstance(checked_env, dict) and isinstance(old_env, dict):
            for k, v in checked_env.items():
                if v == mcp_auth.ENV_MASK and old_env.get(k):
                    checked_env[k] = old_env[k]
        # clientSecret 同病，但表单里连 *** 都不会出现（下发时整个键被剔），所以这里的
        # 口径是「提交里没有这个键 = 本次不改」；显式写 "clientSecret": "" 才算清空
        #（想清掉的人能在文本域里直接这么写）。只有 OAuth/设备码会读它，其他档不掺和。
        if checked["authType"] in (mcp_auth.AUTH_OAUTH, mcp_auth.AUTH_DEVICE):
            old_secret = str((old_cfg or {}).get("clientSecret") or "")
            submitted = checked_cfg.get("clientSecret")
            if old_secret and (submitted is None
                               or str(submitted).strip() == mcp_auth.ENV_MASK):
                checked_cfg["clientSecret"] = old_secret
        # USER 档的值不进 auth_secret（它们进凭证表），此时 auth_secret 一律不写
        keep_secret = checked["authScope"] == mcp_auth.SCOPE_SHARED and bool(auth_secret)
        return {
            "auth_type": checked["authType"],
            "auth_config": mcp_auth.dump_json(checked["authConfig"]),
            "auth_scope": checked["authScope"],
            # 没传值 = 本次不改密钥（非创建人拿不到旧值、或表单里没这一块）
            "auth_secret": mcp_auth.dump_json(auth_secret) if keep_secret else None,
        }

    @staticmethod
    async def update(login_user: dict, id_: int, name: str = None, type_: str = None,
                     url: str = None, command: str = None, args: str = None, env: str = None,
                     status: bool = None, description: str = None,
                     auth_type: str = None, auth_config: dict = None,
                     auth_secret: dict = None, auth_scope: str = None) -> bool:
        row = await McpServerService.load_for_action(login_user, id_, ACTION_EDIT)
        async with mysql_client.get_session() as session:
            values: dict = {}
            if name is not None:
                values["name"] = name
            if type_ is not None:
                values["type"] = type_
            # url 仅在传入非空时更新：非创建人拿到的 url 已被脱敏为空，回写不应清空真实地址
            if url:
                values["url"] = url
            if command is not None:
                values["command"] = command
            if args is not None:
                values["args"] = args
            if env is not None:
                values["env"] = env
            if status is not None:
                values["status"] = 1 if status else 0
            if description is not None:
                values["description"] = description
            if auth_type is not None:
                # 地址/类型以本次提交为准、未提交时沿库里的旧值：校验发现能不能跑
                final_type = type_ or row.type
                final_url = url or row.url
                auth = McpServerService._validated_auth(
                    final_type, auth_type, auth_config, auth_secret, auth_scope, final_url,
                    command if command is not None else row.command,
                    old_cfg=mcp_auth.soft_loads(row.auth_config))
                # auth_secret 为 None = 本次没改密钥（非创建人回写、或表单里没这一块）
                if auth.get("auth_secret") is None:
                    auth.pop("auth_secret", None)
                values.update(auth)
                # 认证方式变了→旧 token 全作废（换了授权服务器/换了凭证档），
                # 不一起清掉会让下一次调用拿着不相干的旧 token 得 401，比「未认证」难查
                if _norm_auth_type(row.auth_type) != auth.get("auth_type"):
                    await mcp_auth.revoke_all(id_)
            if not values:
                return True
            await session.execute(
                update(McpServer).where(McpServer.id == id_).values(**values))
            await session.commit()
            log.info(f"McpServer updated: id={id_}")
            return True

    @staticmethod
    async def delete(login_user: dict, id_: int) -> bool:
        await McpServerService.load_for_action(login_user, id_, ACTION_DELETE)
        async with mysql_client.get_session() as session:
            result = await session.execute(
                delete(McpServer).where(McpServer.id == id_))
            await session.commit()
        # 连接没了就没人该再持有它的 token（不清会留下指向已删连接的僵尸凭证）
        await mcp_auth.revoke_all(id_)
        return result.rowcount > 0

    @staticmethod
    async def toggle_status(login_user: dict, id_: int, status: bool) -> bool:
        """切换启用/停用"""
        await McpServerService.load_for_action(login_user, id_, ACTION_EDIT)
        async with mysql_client.get_session() as session:
            result = await session.execute(
                update(McpServer).where(McpServer.id == id_)
                .values(status=1 if status else 0))
            await session.commit()
            return result.rowcount > 0

    # ==================== 连接认证（静态凭证 / OAuth 跳转 / 设备码 / CLI 托管） ====================
    @staticmethod
    async def auth_status(login_user: dict, id_: int) -> dict:
        """一台连接对「当前用户」的认证状态（不含任何 token 原文）。"""
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        return await mcp_auth.auth_status(row, int(login_user.get("user_id") or 0))

    @staticmethod
    async def connect(login_user: dict, id_: int, redirect_uri: str = "") -> dict:
        """起一次现场认证：按连接声明的认证方式分派，前端只认 mode 一个字段。

        STATIC 不产生跳转：它的「认证」就是把字段值填进来（走 save_static_values），
        这里回 missingFields/authConfig 让前端把表单搭起来，而不是让页面去猜。
        """
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        user_id = int(login_user.get("user_id") or 0)
        type_ = _norm_auth_type(row.auth_type)
        if type_ == mcp_auth.AUTH_NONE:
            return {"mode": "NONE", "authorized": True}
        if type_ == mcp_auth.AUTH_STATIC:
            status = await mcp_auth.auth_status(row, user_id)
            return {"mode": "STATIC", **status}
        if type_ == mcp_auth.AUTH_DEVICE:
            return {"mode": "DEVICE", "authorized": False, **await mcp_auth.start_device(row, user_id)}
        if type_ == mcp_auth.AUTH_CLI:
            # 这一类的登录命令要跑在沙箱里，而沙箱只在 service_harness 那边，
            # 所以它不在本入口的三种模式里；错误文案直接说清去哪一页（与前端弹窗同口径）
            raise ValueError("CLI 托管认证的登录命令要跑在沙箱里，只能在深度探索页现场发起，"
                             "管理页不支持（此处没有可执行命令的沙箱）")
        started = await mcp_auth.start_oauth(row, user_id, redirect_uri)
        return {"mode": "OAUTH", "authorized": False, **started}

    @staticmethod
    async def connect_cli(login_user: dict, id_: int, run, force: bool = False) -> dict:
        """发起一次 CLI 托管认证（只给 service_harness 的沙箱执行通道用）。

        run 是「在当前用户沙箱里执行一条命令」的回调：本模块不 import harness（依赖
        方向只能是 harness → workflow），执行能力由调用方注进来，这里只负责权限与分派。
        force=True 是用户明确要换个账号重登：默认会接上沙箱里还没结束的那次登录。
        """
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        if _norm_auth_type(row.auth_type) != mcp_auth.AUTH_CLI:
            raise ValueError("该连接的认证方式不是 CLI 托管，请走 /api/workflow/mcp-auth 的现场认证")
        return {"mode": "CLI", "authorized": False,
                **await mcp_auth.start_cli(row, int(login_user.get("user_id") or 0), run, force)}

    @staticmethod
    async def poll_cli(login_user: dict, id_: int, run) -> dict:
        """轮一次 CLI 托管认证的结果（登录后收回 token 的那一步在这里发生）。"""
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        if _norm_auth_type(row.auth_type) != mcp_auth.AUTH_CLI:
            raise ValueError("该连接的认证方式不是 CLI 托管，请走 /api/workflow/mcp-auth 的轮询")
        user_id = int(login_user.get("user_id") or 0)
        result = await mcp_auth.poll_cli(row, user_id, run)
        if result.get("authorized"):
            # 与设备码同口径：拿到令牌顺手回一份完整状态，免得前端再追一次 status
            result.update(await mcp_auth.auth_status(row, user_id))
        return result

    @staticmethod
    async def revoke_cli(login_user: dict, id_: int, open_channel) -> dict:
        """CLI 托管连接的真·登出：清平台侧登记 + 撤沙箱里厂商 CLI 那份登录态。

        与 revoke_auth 的分工：后者只管平台侧（删凭证行、作废在途会话），沙箱里那一份它
        管不着—— 跑 logoutCommand 需要一条能在沙箱里执行命令的通道，而沙箱只有
        service_harness 那个进程持有。所以这个口只给 harness 用，执行能力以「开一条通道」
        的工厂注进来（本模块不 import harness，依赖方向只能是 harness → workflow）。

        顺序是先清库再碰沙箱：清库不需要通道，而通道可能起不来（工作区没开/冷启动失败）。
        反过来写会让沙箱故障把登出彻底堵死—— 人已经不想用这条连接了，却连凭证都撤不掉。
        沙箱那一步的结果原样回给前端（logoutDeclared/logoutOk/logoutError），由它说清是
        「撤干净了」还是「平台这边清了、沙箱那边还剩一份」，而不是报一个假的完全成功。

        先清库不会留下更难查的状态：CLI 强制是 USER 档（见 validate_auth_config），
        revoke_auth 对它不会碰 ACTION_EDIT 那道权限卡，而真抛错的只剩「连接不存在」一类，
        那时沙箱根本还没被碰过。
        """
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        if _norm_auth_type(row.auth_type) != mcp_auth.AUTH_CLI:
            raise ValueError("该连接的认证方式不是 CLI 托管，请走 /api/workflow/mcp-auth 的断开认证")
        user_id = int(login_user.get("user_id") or 0)
        await McpServerService.revoke_auth(login_user, id_)
        # revoke_auth 只动凭证行与 auth_secret，auth_config 里的 logoutCommand 还在，
        # 而这条 row 的字段早已载入（会话已关），拿它拼命令不用再重查一遍
        try:
            async with open_channel() as run:
                logout = await mcp_auth.logout_cli(row, user_id, run)
        except Exception as e:  # noqa: BLE001  沙箱后端/传输异常的类型不归本模块定义
            # 通道都没开起来，说不清厂商 CLI 里还剩什么：只能按配置有没有声明如实回，
            # 至少「平台这边已清干净」这一半是确定的
            declared = bool(str(mcp_auth.soft_loads(row.auth_config)
                                .get("logoutCommand") or "").strip())
            log.warning("mcp cli logout channel failed id={} user={}: {}", id_, user_id, e)
            logout = {"logoutDeclared": declared, "logoutOk": False,
                      "logoutError": str(e)[:200]}
        return {"mode": "CLI", "authorized": False, **logout}

    @staticmethod
    async def poll_auth(login_user: dict, id_: int) -> dict:
        """轮一次认证结果（设备码靠它推状态；OAuth 弹窗回不来时作为兜底）。"""
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        user_id = int(login_user.get("user_id") or 0)
        if _norm_auth_type(row.auth_type) == mcp_auth.AUTH_CLI:
            # 不报 400：列表页的轮询本来就只是问「现在通没通」，如实回状态就行
            return await mcp_auth.auth_status(row, user_id)
        if _norm_auth_type(row.auth_type) != mcp_auth.AUTH_DEVICE:
            return await mcp_auth.auth_status(row, user_id)
        result = await mcp_auth.poll_device(row, user_id)
        if result.get("authorized"):
            # 拿到令牌了顺手回一份完整状态：前端少打一次请求，也不会出现
            # 「poll 说成了、status 还说着陆」的时间窗
            result.update(await mcp_auth.auth_status(row, user_id))
        return result

    @staticmethod
    async def save_static_values(login_user: dict, id_: int, values: dict) -> dict:
        """保存静态凭证的值（管理页填「连接级共享」，使用者填「我自己那份」）。

        SHARED 档的值属于连接配置 → 卡 edit、整份写 auth_secret；USER 档谁用谁填
        → 只卡 use、值进本人凭证行。必填项在存前校一遍：否则「存了一半」要等到
        真正调用时才报「凭证没填完」，那时用户已经离开表单了。
        """
        row = await McpServerService.get_by_id(id_)
        if row is None:
            raise ValueError("MCP 连接不存在（已被删除？）")
        if _norm_auth_type(row.auth_type) != mcp_auth.AUTH_STATIC:
            raise ValueError("该连接的认证方式不接受手工填写凭证值，请走连接认证")
        clean = {str(k).strip(): str(v) for k, v in (values or {}).items()
                 if str(k).strip() and v not in (None, "")}
        missing = mcp_auth.missing_static_fields(mcp_auth.soft_loads(row.auth_config), clean)
        if missing:
            raise ValueError(f"凭证字段未填写：{'、'.join(missing)}")
        user_id = int(login_user.get("user_id") or 0)
        if (row.auth_scope or mcp_auth.SCOPE_SHARED) == mcp_auth.SCOPE_USER:
            await ensure_action(login_user, "mcp", id_, ACTION_USE, owner_id=row.created_by)
            await mcp_auth.save_user_values(row, user_id, clean)
        else:
            await ensure_action(login_user, "mcp", id_, ACTION_EDIT, owner_id=row.created_by)
            async with mysql_client.get_session() as session:
                await session.execute(update(McpServer).where(McpServer.id == id_)
                                      .values(auth_secret=mcp_auth.dump_json(clean)))
                await session.commit()
        return {"authorized": True, "missingFields": [],
                "authScope": row.auth_scope or mcp_auth.SCOPE_SHARED}

    @staticmethod
    async def revoke_auth(login_user: dict, id_: int) -> bool:
        """断开认证：USER 档清本人凭证，SHARED 档连连接密钥一起清（那是 owner 的配置）。

        只清库不试调 IdP 的 revoke_endpoint：MCP 授权规范没要求它存在，大上去
        只会多一个看不出原因的失败，而本地凭证已经确定没了。
        """
        row = await McpServerService.load_for_action(login_user, id_, ACTION_USE)
        if _norm_auth_type(row.auth_type) == mcp_auth.AUTH_NONE:
            raise ValueError("该连接未配置认证，无需断开")
        await mcp_auth.revoke_all(id_, int(login_user.get("user_id") or 0))
        if (row.auth_scope or mcp_auth.SCOPE_SHARED) != mcp_auth.SCOPE_USER:
            await ensure_action(login_user, "mcp", id_, ACTION_EDIT, owner_id=row.created_by)
            async with mysql_client.get_session() as session:
                await session.execute(update(McpServer).where(McpServer.id == id_)
                                      .values(auth_secret=None))
                await session.commit()
        return True

    @staticmethod
    async def discover_auth(url: str, auth_type: str, auth_config: dict) -> dict:
        """探一次授权服务器端点（编辑表单里的「发现端点」，不建连也不动态注册 client）。

        动态注册会在 IdP 那边留下一条 client 记录，不该在用户只是填表时就发生。
        """
        if _norm_auth_type(auth_type) == mcp_auth.AUTH_CLI:
            raise ValueError("CLI 托管认证没有授权服务器可探（登录命令跑在沙箱里）")
        return await mcp_auth.discover(url or "", auth_config or {},
                                       need_device=_norm_auth_type(auth_type) == mcp_auth.AUTH_DEVICE)

    @staticmethod
    async def complete_oauth(state: str, code: str) -> dict:
        """授权回跳换 token（浏览器触发，无登录态）：归属人全从 state 里取。

        单独开一个入口是为了让回调路由不依赖 login_user：拿不到登录态的跳转发
        成「查权限」必定失败，而安全前提本来就是 state 一次性 + 短 TTL。
        """
        return await mcp_auth.complete_oauth(state, code)

    # ==================== 连通性测试 ====================
    @staticmethod
    async def test_by_id(login_user: dict, id_: int) -> dict:
        """按配置 ID 测试连接（会真外连，卡 test）；停用状态下也得让人能排查，所以不走 ensure_usable。

        直接拿库里那行（含认证列）建连，而不是把字段拆出来重拼一遍参数：拆拼会把
        「保存的形状」与「表单的形状」弄成两套口径，而能用的凭证只有库里那份是真的。
        """
        row = await McpServerService.load_for_action(login_user, id_, ACTION_TEST)
        return await McpServerService._probe(row, int(login_user.get("user_id") or 0))

    @staticmethod
    async def test_params(name: str = None, type_: str = 'SSE', url: str = None,
                          command: str = None, args: str = None, env: str = None,
                          auth_type: str = None, auth_config: dict = None,
                          auth_values: dict = None, auth_scope: str = None) -> dict:
        """
        按参数测试连接（添加/编辑表单"测试"按钮使用，无需保存即可验证）：
        官方 SDK 真实握手——SSE/Streamable HTTP/STDIO 都完成 initialize + tools/list，
        toolCount 返回真实工具数（_PROBE_TIMEOUT=5s 内未完成视为失败）。

        认证口径：静态凭证把表单里现填的值当作本次探测的连接级凭证注入（不落库）——
        USER 档在保存前无处存「本人那份」，不当场用就会报「值填了却测不通」的假故障。
        OAuth/设备码本轮拒测：它们的 token 只有保存后走完一次跳转才存在，没保存时
        无论怎么探测都只能回 401，不如直接说清「请先保存并完成认证」。
        """
        t = _norm_type(type_)
        if t not in TRANSPORT_TYPES:
            return {"success": False, "serverName": name or "MCP Server", "toolCount": 0,
                    "responseTime": 0, "errorMessage":
                    f"不支持的连接类型: {type_}（可选 {'/'.join(TRANSPORT_TYPES)}）"}
        auth = McpServerService._validated_auth(t, auth_type, auth_config or {},
                                               auth_values, auth_scope, url, command)
        real_type = auth.get("auth_type", mcp_auth.AUTH_NONE)
        if real_type in (mcp_auth.AUTH_OAUTH, mcp_auth.AUTH_DEVICE, mcp_auth.AUTH_CLI):
            return {"success": False, "serverName": name or "MCP Server", "toolCount": 0,
                    "responseTime": 0, "authRequired": True, "authCode": "MCP_AUTH_REQUIRED",
                    "errorMessage": f"{real_type} 认证需先保存连接并完成登录认证，再回来测试"
                                    "（令牌按用户存在凭证库里，表单未保存时无从取得）"}
        if real_type == mcp_auth.AUTH_STATIC and auth_values:
            auth["auth_secret"] = mcp_auth.dump_json(auth_values)
        # 临时对象：_transports 只读连接字段，不会落库
        row = McpServer(name=name or "MCP Server", type=t, url=url, command=command,
                       args=args, env=env, **auth)
        return await McpServerService._probe(row)

    @staticmethod
    async def _probe(row: McpServer, user_id: int = 0) -> dict:
        """真握手一次（initialize + tools/list）：测试连接的两个入口共用同一判定。

        user_id 决定用哪一份凭证，所以「测得通」与「他调用时测得通」是同一口径；
        McpAuthError 单独回一道：未认证/已过期是用户自己能解的（authRequired=True，
        前端据此弹现场认证），与「地址填错了」(要 owner 改配置) 必须区别呈现。
        """
        start = time.perf_counter()
        server_name = row.name or "MCP Server"

        def _cost() -> int:
            return int((time.perf_counter() - start) * 1000)

        try:
            async def _handshake() -> int:
                async with McpServerService._session(row, user_id) as session:
                    listed = await session.list_tools()
                    return len(listed.tools or [])

            tool_count = await asyncio.wait_for(_handshake(), timeout=_PROBE_TIMEOUT)
            return {"success": True, "serverName": server_name,
                    "toolCount": tool_count, "responseTime": _cost(),
                    "errorMessage": f"连接正常，发现 {tool_count} 个工具"}
        except asyncio.TimeoutError:
            log.warning("McpServer test timeout: type={} name={}", row.type, row.name)
            return {"success": False, "serverName": server_name, "toolCount": 0,
                    "responseTime": _cost(),
                    "errorMessage": f"连接超时（{_PROBE_TIMEOUT}s）：服务器未在时限内完成握手"}
        except McpAuthError as e:
            log.warning("McpServer test auth blocked: {}", str(e))
            return {"success": False, "serverName": server_name, "toolCount": 0,
                    "responseTime": _cost(), "errorMessage": str(e),
                    "authRequired": bool(e.needs_auth), "authCode": e.code}
        except Exception as e:  # noqa: BLE001
            log.warning("McpServer test failed: {}", str(e))
            return {"success": False, "serverName": server_name, "toolCount": 0,
                    "responseTime": _cost(), "errorMessage": str(e) or "连接失败"}

    @staticmethod
    def _parse_json(value: str, field: str):
        """解析可选 JSON 字段（args 数组 / env 对象），非法时给出明确错误"""
        if not value or not str(value).strip():
            return None
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            try:
                return ast.literal_eval(value)
            except (ValueError, SyntaxError):
                raise ValueError(f"{field} 字段不是合法 JSON: {value[:100]}")