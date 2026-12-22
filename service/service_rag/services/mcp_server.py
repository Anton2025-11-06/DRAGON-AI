# -*- coding: utf-8 -*-
"""知识库订阅 MCP server：把订阅的检索能力对外暴露成两颗 MCP 工具（list_knowledge_bases + kb_search）。

list_knowledge_bases 回「有权知识库列表（id/名称/用途边界）」，kb_search 在订阅允许时
接受调用方传 kb_ids 自行指定本次检索范围。

kb_search 的入参不是固定一套，而是每次 tools/list 按当前 token 的订阅配置动态裁剪，
两个开关各管一段、互不干涉：
- 知识库范围：Agent 自选(DISCOVER) → 给 kb_ids；指定知识库(FIXED) → 不给；
- 检索策略：固定(FIXED) → 策略类入参一个都不给（固定策略 + 指定知识库 时只剩 query）；
  自定义传参(CUSTOM) → 给 retrieval_mode/top_k/score_threshold/vector_weight；再按订阅里
  三颗能力开关追加：配了重排 → 给 rerank，开了图谱增强 → 给 with_graph/graph_depth/
  graph_scale，再开了反查原文 → 给 graph_source_chunks。三颗完全同构：订阅里的值只表示
  “开放给 agent”，自定义传参下**默认不启用**，agent 必须显式传 true 才走那一路，
  不传与传 false 等价于关掉。
回执（REST 与 MCP 同一份）带 effectiveMode：本轮实际生效的模式/开关/参数值，调用方据此
确认自己的传参有没有被吃；被丢弃的入参同时进 warnings，不静默失效。
越界值在工具里统一夹到硬边界兜底；服务端 retrieve 还会按 strategy_mode 再判一次，所以
就算调用方硬传被隐藏的参数也不会生效（裁剪只是不让它出现在 schema 里误导 agent）。
每个入参的 description 都自带「仅『自定义传参』策略可用」这类准入条件，不靠“同上”省字；
当前订阅生效的是固定还是自定义、两种模式分别意味着什么，拼在 query 的 description 末尾
（query 是唯一每档画像都保留的入参，挂这儿不会被裁掉）。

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
import copy
import time
from contextlib import AsyncExitStack
from typing import Annotated, Any, Optional
from urllib.parse import parse_qs

from common.common_log.log_init import log
from pydantic import Field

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
                     "(X-Sub-Token) 携带订阅 token。kb_search 的可传参数会按这条订阅的配置"
                     "动态裁剪（固定策略只接受 query；允许自定义传参时才开放检索模式/条数/"
                     "阈值/权重，开了图谱增强才追加图谱参数）。订阅为「Agent 自选」范围时，"
                     "可先调 list_knowledge_bases 拿到有权知识库列表（id/名称/用途边界），"
                     "再在 kb_search 传 kb_ids 指定本次检索范围。")

    @server.tool()
    async def list_knowledge_bases() -> str:
        """列出当前 token 有权检索的知识库（id、名称、用途边界、文档数）。

        agent 先调这颗拿到「有权知识库列表」与每个库的用途描述，再据此判断本次该搜哪些库。
        只有订阅的知识库范围为「Agent 自选」时 kb_search 才接受 kb_ids；为「指定知识库」时
        检索范围已由订阅固定，不传 kb_ids（传了也会被服务端收敛到开放范围内）。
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
    async def kb_search(query: Annotated[str, Field(description="检索问题/关键词（必填）")],
                        kb_ids: Annotated[Optional[list[int]], Field(description=(
                            "本次限定的知识库 id 列表（先用 list_knowledge_bases 获取）"))] = None,
                        top_k: Annotated[Optional[int], Field(description=(
                            "召回条数，允许 1-100，越界会被夹到边界；"
                            "仅「自定义传参」策略可用，「固定」策略下传了不生效"))] = None,
                        score_threshold: Annotated[Optional[float], Field(description=(
                            "相似度阈值，允许 0-1，越界会被夹到边界；"
                            "仅「自定义传参」策略可用，「固定」策略下传了不生效"))] = None,
                        retrieval_mode: Annotated[Optional[str], Field(description=(
                            "检索模式，允许 VECTOR/KEYWORD/HYBRID（非法值会被忽略）；"
                            "仅「自定义传参」策略可用，「固定」策略下传了不生效"))] = None,
                        vector_weight: Annotated[Optional[float], Field(description=(
                            "向量路权重，允许 0-1（仅 retrieval_mode=HYBRID 时生效）；"
                            "仅「自定义传参」策略可用，「固定」策略下传了不生效"))] = None,
                        rerank: Annotated[Optional[bool], Field(description=(
                            "本次要不要重排：必须显式传 true 才重排，不传/false 都不重排；"
                            "仅订阅配了重排模型且检索策略为「自定义传参」时可用，"
                            "「固定」策略下传了不生效"))] = None,
                        with_graph: Annotated[Optional[bool], Field(description=(
                            "本次要不要走图谱增强：必须显式传 true 才走，不传/false 都不走"
                            "（走图谱会多一层抽词与问答耗时）；仅订阅开了图谱增强且检索策略为"
                            "「自定义传参」时可用，「固定」策略下传了不生效"))] = None,
                        graph_depth: Annotated[Optional[int], Field(description=(
                            "图谱邻域深度，允许 1-4，越界会被夹到边界；仅订阅开了图谱增强且"
                            "检索策略为「自定义传参」时可用，「固定」策略下传了不生效"))] = None,
                        graph_scale: Annotated[Optional[int], Field(description=(
                            "图谱每路召回规模，允许 1-100，越界会被夹到边界；仅订阅开了图谱增强"
                            "且检索策略为「自定义传参」时可用，「固定」策略下传了不生效"))] = None,
                        graph_source_chunks: Annotated[Optional[bool], Field(description=(
                            "图谱命中是否回捞原文切片：必须显式传 true 才回捞，不传/false 都不回捞；"
                            "仅订阅同时开了图谱增强与反查原文且检索策略为「自定义传参」时可用，"
                            "「固定」策略下传了不生效"))] = None) -> str:
        """在知识库范围内做向量+关键词检索，返回命中片段。

        除 query 外的每个入参都写明了自己那一段的准入条件，由订阅的两个开关各管一段：
        kb_ids 只看知识库范围（仅「Agent 自选」接受），retrieval_mode/top_k/score_threshold/
        vector_weight 只看检索策略（仅「自定义传参」接受）。重排、图谱增强、反查原文是三颗
        同构的能力开关：订阅里开了且策略为自定义传参，才会把同名入参（rerank / with_graph /
        graph_source_chunks，外加 graph_depth/graph_scale）开放出来；但这三颗在自定义传参下
        默认不启用，要本次走那一路必须显式传 true（不传等于关掉）。
        固定策略 + 指定知识库的订阅只需传 query，越界值会被夹到边界。
        当前订阅到底生效的是哪种模式写在 query 的描述末尾（agent 光看参数名判断不出来）；
        回执第二行会回报本轮实际生效的模式与三颗开关，被服务端忽略的传参写在提示里。
        """
        from service.service_rag.schemas.rag_schema import KbSubRetrieveReq
        from service.service_rag.services.kb_subscription_service import KbSubscriptionService

        token = _SUB_TOKEN.get()
        if not token:
            return "错误：缺少订阅 token（请在 URL 的 token= 参数或 X-Sub-Token 请求头携带）"

        # 兜底：越界不报错，先夹到硬边界，再交给服务端按订阅策略决定这次到底认不认
        notes: list[str] = []

        def tuned(key: str, given: Any) -> Any:
            value, clamped = _clamp(key, given)
            if clamped:
                lo, hi = _LIMITS[key]
                notes.append(f"{key}={given} 超出边界，已夹为 {value}（允许 {lo}~{hi}）")
            return value

        mode = str(retrieval_mode or "").strip().upper() or None
        if mode and mode not in _RETRIEVAL_MODES:
            notes.append(f"retrieval_mode={retrieval_mode} 非法（只支持 "
                         f"{'/'.join(_RETRIEVAL_MODES)}），已忽略")
            mode = None

        req = KbSubRetrieveReq(
            query=query, kb_ids=kb_ids or None,
            top_k=tuned("top_k", top_k),
            score_threshold=tuned("score_threshold", score_threshold),
            retrieval_mode=mode, vector_weight=tuned("vector_weight", vector_weight),
            rerank=rerank, with_graph=with_graph,
            graph_depth=tuned("graph_depth", graph_depth),
            graph_scale=tuned("graph_scale", graph_scale),
            graph_source_chunks=graph_source_chunks)
        data = await KbSubscriptionService.retrieve(token, req)
        hits = data.get("hits") or []
        eff = data.get("effectiveMode") or {}
        gates = eff.get("gates") or {}
        lines = [
            f"命中 {len(hits)} 条；知识库范围 {data.get('kbIds')}",
            "生效模式：检索策略={} 知识库范围={} rerank={} with_graph={} "
            "graph_source_chunks={}；订阅开放的能力开关：{}".format(
                eff.get("strategyMode"), eff.get("kbScopeMode"),
                gates.get("rerank"), gates.get("withGraph"),
                gates.get("graphSourceChunks"), eff.get("openGates") or "无")]
        for w in (data.get("warnings") or []) + notes:
            lines.append(f"提示：{w}")
        for h in hits:
            lines.append(
                f"- [{h.get('kbName')}/{h.get('docName')}] "
                f"score={round(float(h.get('score') or 0), 4)}: "
                f"{(h.get('content') or '')[:500]}")
        return "\n".join(lines) if hits else "未检索到命中（可能阈值过高或库无匹配内容）"

    # tools/list 每轮都按「当前 token 的订阅画像」裁剪 kb_search 入参：固定策略只回 query，
    # 自定义传参才逐步放开策略/图谱参数。list_tools 是实例方法，且 tools/list 与 tools/call
    # 一样是独立 HTTP 请求 —— 挂载级 ASGI 包装此刻已经把 token 写进 _SUB_TOKEN。
    base_list_tools = server.list_tools

    async def _list_tools():
        profile = await _profile_for(_SUB_TOKEN.get())
        allowed, note = _allowed_params(profile)
        mode_text = _mode_hint(profile)
        out = []
        for t in await base_list_tools():
            if getattr(t, "name", "") == "kb_search":
                out.append(_shape_kb_search(t, allowed, note, mode_text))
            elif note:  # list_knowledge_bases 也带上同一段画像说明，避开“能传 kb_ids”的误判
                out.append(t.model_copy(update={"description": (
                    f"{(t.description or '').strip()}\n{note}")}))
            else:
                out.append(t)
        return out

    server.list_tools = _list_tools

    _SERVER = server
    return server


# ==================== 按订阅画像动态裁剪 kb_search 入参 ====================

# 与 kb_subscription_service 里的 KB_SCOPE_DISCOVER / STRATEGY_CUSTOM 同值：这里只做字符串
# 比较，不在模块顶层 import 该 service，避免挂载期拉起一整条检索依赖链。
_SCOPE_DISCOVER = "DISCOVER"
_STRATEGY_CUSTOM = "CUSTOM"

# 检索策略类入参：订阅 strategy_mode=CUSTOM 才暴露
_STRATEGY_PARAMS = ("retrieval_mode", "top_k", "score_threshold", "vector_weight")
# 能力开关及其配套参数：strategy_mode=CUSTOM 且订阅里开了这项能力才一起暴露；
# 没开就既不暴露开关本身，服务端 retrieve 也不允许调用方现场打开
_RERANK_PARAMS = ("rerank",)
_GRAPH_PARAMS = ("with_graph", "graph_depth", "graph_scale")
# 反查原文自己也是一颗能力开关：订阅里开了才开放（没开时 agent 无权现场要求回捞原文）
_SOURCE_PARAMS = ("graph_source_chunks",)
# 画像拿不到时的兜底形状（全参；能不能生效仍由服务端 retrieve 判定）
_ALL_PARAMS = (("query", "kb_ids") + _STRATEGY_PARAMS
               + _RERANK_PARAMS + _GRAPH_PARAMS + _SOURCE_PARAMS)

# 硬边界（graph_depth/graph_scale 对齐知识库图谱的枚举上限）
_LIMITS = {
    "top_k": (1, 100),
    "score_threshold": (0.0, 1.0),
    "vector_weight": (0.0, 1.0),
    "graph_depth": (1, 4),
    "graph_scale": (1, 100),
}
_RETRIEVAL_MODES = ("VECTOR", "KEYWORD", "HYBRID")

_PROFILE_TTL = 30.0
_PROFILE_CACHE: dict[str, tuple[float, Any]] = {}


def _clamp(key: str, value: Any) -> tuple[Any, bool]:
    """把调用方传的数值夹进硬边界，回 (值, 是否发生夹取)；None/非数字回 (None, False)。"""
    if value is None:
        return None, False
    lo, hi = _LIMITS[key]
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None, False
    num = min(max(raw, float(lo)), float(hi))
    out = int(round(num)) if isinstance(lo, int) else num
    return out, float(out) != raw


async def _profile_for(token: str) -> Any:
    """取当前 token 的订阅画像（带短 TTL 缓存，别让 tools/list 每次打库）。"""
    if not token:
        return None
    now = time.monotonic()
    hit = _PROFILE_CACHE.get(token)
    if hit and hit[0] > now:
        return hit[1]
    try:
        from service.service_rag.services.kb_subscription_service import KbSubscriptionService
        profile = await KbSubscriptionService.tool_profile(token)
    except Exception as e:  # noqa: BLE001  裁剪失败绝不能拖垮 tools/list
        log.warning("读取订阅画像失败（本次 kb_search 回全参形状）：{}", e)
        return None
    _PROFILE_CACHE[token] = (now + _PROFILE_TTL, profile)
    return profile


_MODE_RANGE = (
    "检索策略共两档：固定(FIXED)=策略完全按订阅预设，retrieval_mode/top_k/"
    "score_threshold/vector_weight 与 rerank/with_graph/graph_source_chunks 这些入参传了不生效；"
    "自定义传参(CUSTOM)=允许覆盖上述策略类入参（能力开关还要订阅里开了才开放）。"
    "知识库范围共两档：指定知识库(FIXED)=范围由订阅定死，不要传 kb_ids；"
    "Agent 自选(DISCOVER)=可以传 kb_ids 限定本次检索的库。")


def _mode_hint(profile: Any) -> str:
    """「此刻生效的是哪种模式 + 模式一共有哪些」，拼到 query 描述尾部。

    schema 被裁剪过之后，固定策略订阅的 agent 只会看到一个光秃秃的 query，压根不知道是
    因为订阅锁死了还是工具本来就这么多参数；两种模式的 agent 也无从对照自己落在哪一档。
    query 是唯一任何画像下都留在 schema 里的入参，说明挂在这儿不会被裁掉。
    """
    if not profile:
        return ("\n【当前生效模式】未能读取该订阅的配置，两种模式都可能，下列参数不一定会生效。"
                f"\n{_MODE_RANGE}")
    strategy = str(profile.get("strategy_mode") or "").upper()
    scope = str(profile.get("kb_scope_mode") or "").upper()
    strategy_text = ("自定义传参(CUSTOM)，策略类入参可以覆盖" if strategy == _STRATEGY_CUSTOM
                     else "固定(FIXED)，策略类与能力开关入参都不开放（传了不生效）")
    scope_text = ("Agent 自选(DISCOVER)，可传 kb_ids 限定本次库" if scope == _SCOPE_DISCOVER
                  else "指定知识库(FIXED)，范围已由订阅定死，不要传 kb_ids")
    return (f"\n【当前生效模式】检索策略={strategy_text}；知识库范围={scope_text}。\n{_MODE_RANGE}")


def _allowed_params(profile: Any) -> tuple[list[str], str]:
    """按画像算出 kb_search 该暴露哪些入参，外加一段给 agent 看的说明。

    两个开关各管一段，互不干涉：
    - kb_ids 只看「知识库范围」：Agent 自选(DISCOVER) 才给，指定知识库(FIXED) 不给；
    - 策略类入参只看「检索策略」：固定(FIXED) 一个都不给；自定义传参(CUSTOM) 才给
      retrieval_mode/top_k/score_threshold/vector_weight；
    - 三颗能力开关看订阅自配：开了重排才给 rerank，开了图谱增强才给 with_graph 加深度/规模，
      开了反查原文才给 graph_source_chunks（三颗同构：自定义传参下都默认不启用，
      agent 显式传 true 才走那一路）。
    所以「固定策略 + Agent 自选」回 query + kb_ids（范围由 agent 挑、参数全按订阅来），
    「固定策略 + 指定知识库」就只剩 query。
    """
    if not profile:
        return list(_ALL_PARAMS), "注：未能读取该订阅的配置，下列参数是否生效由服务端策略决定。"
    allowed = ["query"]
    notes: list[str] = []
    if str(profile.get("kb_scope_mode") or "").upper() == _SCOPE_DISCOVER:
        allowed.append("kb_ids")
        notes.append("知识库范围=Agent 自选，可传 kb_ids 指定本次检索的库。")
    else:
        notes.append("知识库范围=指定知识库，范围已由订阅定死，不要传 kb_ids。")
    if str(profile.get("strategy_mode") or "").upper() == _STRATEGY_CUSTOM:
        allowed += list(_STRATEGY_PARAMS)
        notes.append("检索策略=自定义传参，可覆盖 retrieval_mode/top_k/"
                     "score_threshold/vector_weight（越界会被夹到边界）。")
        if profile.get("rerank"):
            allowed += list(_RERANK_PARAMS)
            notes.append("订阅配了重排，可传 rerank=true 让本次走重排（不传/false=不重排）。")
        if profile.get("with_graph"):
            allowed += list(_GRAPH_PARAMS)
            notes.append("订阅开了图谱增强，可传 with_graph=true 让本次走图谱（不传/false=不走），"
                         "并传 graph_depth(1-4)、graph_scale(1-100)。")
            if profile.get("graph_source_chunks"):
                allowed += list(_SOURCE_PARAMS)
                notes.append("订阅还开了反查原文，可传 graph_source_chunks=true 让图谱一路"
                             "回捞原文切片（不传/false=不回捞）。")
    else:
        notes.append("检索策略=固定，重排与图谱都按订阅强制启用或关闭，"
                     "不要传策略类与能力开关入参。")
    return allowed, " ".join(notes)


def _shape_kb_search(tool: Any, allowed: list[str], note: str, mode_text: str = "") -> Any:
    """按 allowed 过滤 inputSchema.properties，模式说明拼进 query，画像说明拼到 description 末尾。"""
    schema = copy.deepcopy(dict(tool.input_schema or {}))
    props = {k: v for k, v in (schema.get("properties") or {}).items() if k in allowed}
    query = props.get("query")
    if isinstance(query, dict) and mode_text:
        query["description"] = f"{(query.get('description') or '').strip()}{mode_text}"
    schema["properties"] = props
    schema["required"] = [k for k in (schema.get("required") or []) if k in props] or ["query"]
    desc = (tool.description or "").strip()
    return tool.model_copy(update={
        "input_schema": schema,
        "description": f"{desc}\n{note}" if note else desc})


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
