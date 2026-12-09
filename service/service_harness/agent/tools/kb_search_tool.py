# -*- coding: utf-8 -*-
"""kb_search 桥：挂载的知识库 → agentscope 工具（检索走 RagRetrievalService）。

双层鉴权（防「挂载后授权被收回」和「模型越白名单乱传」）：
1. 工具层：模型传的 kb_ids 必须 ⊆ 挂载白名单（不传 = 白名单全部）；
2. 服务层：RagRetrievalService.search_rows 内建 visible_ids(ACTION_USE)——
   白名单里的库授权被收回时，这条链路照样拦得住。
例外：编排智能体自带的库走 acl_exempt_ids（服务层 authorized_kb_ids 放行），
其可见性由创建人在编排配置里管理，运行期不再按调用方的库权限二次过滤。

闭包捕获 login_user（ARQ 投递时带的 JWT 载荷 dict）与白名单——工具实例
每轮随 Toolkit 重建，快照即本轮口径。

rag 检索后端（ES/storage/rag_settings）在 worker bootstrap 里拉起；拉不起来
时 backend_ready 保持 False，工具调用返回一句「后端不可用」而不是让整轮
对话失败——未挂知识库的用户完全感知不到这段降级。

本模块只被 arq worker import（同 harness_agent 的口径）。
"""
from __future__ import annotations

from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import (
    PermissionBehavior, PermissionContext, PermissionDecision,
)
from agentscope.tool import ToolBase, ToolChunk
from pydantic import BaseModel, Field

from service.service_harness.agent.tools.purpose import PURPOSE_DESCRIPTION

# 检索后端可用标记：tasks/harness.py bootstrap 成功装载 rag 段后置 True
backend_ready = False

# 结果正文每条切片的截断长度：切片可能整篇几千字，kb_search 是「捞资料」
# 不是「读全文」，太长的正文堆进上下文会挤掉别的工具的输出预算
CONTENT_MAX_CHARS = 8000


class KbSearchParams(BaseModel):
    """kb_search 的入参。"""

    purpose: str = Field(default="", description=PURPOSE_DESCRIPTION)
    query: str = Field(
        min_length=1, max_length=512,
        description="检索关键词，中英文均可；具体一些更容易命中。",
    )
    kb_ids: list[int] = Field(
        default_factory=list,
        description="要限定检索范围时才填的知识库 id 数组（整数，取自工具描述里的"
                    "「挂载清单」）；不填 = 检索本轮全部挂载库。大多数情况留空即可，"
                    "不要臆造不在清单里的 id。",
    )
    top_k: int = Field(
        default=5, ge=1, le=20,
        description="最多返回几条切片，默认 5 条。",
    )
    with_graph: bool = Field(
        default=False,
        description="是否开启知识图谱增强（默认关）。开启后除了关键词+向量一路，还会按每"
                    "个知识库自己配置的图谱模型从问题里抽取实体和关系，再去知识图库按"
                    "邻域展开召回相关知识，与关键词+向量的结果叠加一起返回。仅对已建过图谱"
                    "的文档型知识库生效；需要关系类、跨实体问题才建议开启。",
    )
    graph_depth: int = Field(
        default=2, ge=1, le=4,
        description="图谱邻域从命中实体向外扩几跳，默认 2，最多 4（超过会按 4 取）。",
    )
    graph_scale: int = Field(
        default=20, ge=1, le=100,
        description="图谱实体/关系每一路的向量召回条数，默认 20，最多 100（超过会按 100 取）。",
    )


def _pick(row: dict, *keys: str) -> Any:
    """RetrieveHit.dump() 的字段名兼容取值（camelCase / snake_case 都认）。"""
    for key in keys:
        if row.get(key) is not None:
            return row[key]
    return None


def make_kb_search_tool(login_user: dict, kb_ids: list[int],
                        kb_names: dict[int, str],
                        kb_descriptions: list[str] | None = None,
                        acl_exempt_ids: list[int] | None = None) -> ToolBase:
    """按本轮挂载白名单构造 kb_search 工具实例（闭包捕获鉴权上下文）。

    :param kb_descriptions: 各库的描述列表，拼入工具 description 让 agent 知道每个库的内容范围。
    :param acl_exempt_ids: 编排配置自带的库 id（调用方可能无 use 权）：检索时这些库
        跳过服务层的调用方可见性过滤（由创建人在编排里做可见性授权）；页面另勾的库不在其中，
        仍按调用方权限检索。
    """
    allowed = [int(i) for i in kb_ids or []]
    names = {int(k): v for k, v in (kb_names or {}).items()}
    acl_exempt = [int(i) for i in acl_exempt_ids or []]

    # 工具描述：基础段 + 各库描述（让模型知道检索范围，不会放着工具不用或乱用）
    base_desc = (
        "检索当前会话挂载的知识库，返回相关切片的内容、所属文档与相似度。"
        "用于回答涉及私有资料/内部文档/已上传文件的问题——这些内容不在公开"
        "网页上，先检索再回答，不要凭记忆编造。检索不到时明确说没找到。"
        " query 必填（检索关键词）；kb_ids 可不填=检索全部挂载库，要限定到某库时"
        "只填下面「挂载清单」括号里的整数 id（数组，如 [3,7]），切勿臆造 id。"
    )
    # 挂载清单直接带上真实 kb_id：模型在工具描述里就能照抄，不必去系统提示词里
    # 找、也不必猜（只给库名不给 id 是 kb_ids 入参错误的主要来源）。
    listing = "、".join(f"{names.get(i, i)}(id={i})" for i in allowed)
    if listing:
        base_desc += f"\n挂载清单（kb_ids 只能取这些整数 id）：{listing}"
    if kb_descriptions:
        base_desc += "\n各库内容：" + "；".join(kb_descriptions)

    class KbSearch(ToolBase):
        """检索挂载的知识库（平台 RAG），返回切片正文与出处。"""

        name: str = "kb_search"

        description: str = base_desc

        input_schema: dict[str, Any] = KbSearchParams.model_json_schema()

        is_read_only: bool = True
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
                message="kb_search 按挂载白名单检索平台知识库，已鉴权。",
            )

        async def call(
                self,
                query: str = "",
                purpose: str = "",
                kb_ids: Any = None,
                top_k: Any = 5,
                with_graph: bool = False,
                graph_depth: int = 2,
                graph_scale: int = 20,
                **extra: Any,
        ):
            # purpose 是给用户读的工具行标题（schema 里声明供模型填），
            # 检索本身不用它，收下即止。
            _ = purpose
            # 别名纠偏：模型常把 query 写成 question/keyword、把 kb_ids 写成 kb_id，
            # 先认出来，省掉一次「入参错误」再重试的往返（长任务更顺）。
            if not str(query or "").strip():
                for alias in ("question", "keyword", "keywords", "text",
                              "search_query", "search_term"):
                    if extra.get(alias):
                        query = extra[alias]
                        break
            if kb_ids in (None, "", [], ()):
                for alias in ("kb_id", "kbId", "knowledge_base_ids", "kb"):
                    if extra.get(alias) not in (None, "", [], ()):
                        kb_ids = extra[alias]
                        break
            query = str(query or "").strip()
            if not query:
                # query 缺失不再让 call 抛 TypeError（那种报错模型看不懂该怎么改），
                # 换成一句可执行的纠正提示。
                return ToolChunk(
                    content=[TextBlock(
                        text='缺少 query：请以 {"query": "你的问题或关键词"} 调用 '
                             'kb_search；只有要把检索限定到某个库时才再带 kb_ids'
                             '（整数数组，取自工具描述的挂载清单）。')],
                    state=ToolResultState.ERROR,
                )
            if not backend_ready:
                return ToolChunk(
                    content=[TextBlock(
                        text="知识库检索后端不可用（rag 段未配置或初始化失败），"
                             "本轮无法使用 kb_search。")],
                    state=ToolResultState.ERROR,
                )
            if not allowed:
                return ToolChunk(
                    content=[TextBlock(text="当前会话没有挂载任何知识库。")],
                    state=ToolResultState.ERROR,
                )
            # kb_ids 容错归一：None/单个 int/字符串/数组都接，逐个转 int、非数字
            # 丢弃；再与白名单 allowed 取交集，无权自动卸载。不传 = 全部白名单；
            # 传了但全无权 = 一个都没得查，直接结束不往下走。
            if kb_ids in (None, "", [], ()):
                raw_ids: list = []
            elif isinstance(kb_ids, (list, tuple, set)):
                raw_ids = list(kb_ids)
            else:
                raw_ids = [kb_ids]
            wanted: list[int] = []
            for item in raw_ids:
                try:
                    wanted.append(int(str(item).strip()))
                except (ValueError, TypeError):
                    continue
            dropped = [i for i in wanted if i not in allowed]
            effective = [i for i in wanted if i in allowed]
            # top_k 夹进 [1,20]（schema 已卡，这里双保险，兜住字符串/越界）
            try:
                top_k = max(1, min(int(top_k), 20))
            except (ValueError, TypeError):
                top_k = 5
            if not effective:
                return ToolChunk(
                    content=[TextBlock(
                        text=f"你要检索的知识库 {wanted} 都不在本轮挂载范围内（可用: {allowed}），"
                             "本次未做检索；请只检索已挂载的知识库。")],
                    state=ToolResultState.ERROR,
                )
            # 深度/规模在工具侧再夹一次，防止超大值把子图展开打爆
            # （schema 已卡 le=4/le=100，这里是双保险）
            g_depth = max(1, min(int(graph_depth or 2), 4))
            g_scale = max(1, min(int(graph_scale or 20), 100))
            try:
                from service.service_rag.services.retrieval_service import (
                    RagRetrievalService,
                )
                # graph_per_kb=True：按本轮要检索的每个库反查它自己的图谱抽取模型+实体范围分别抽词；
                # 图谱那一路不依赖本轮 agent 用的 LLM，chat_model_id 不传（各库自己定）
                # graph_source_chunks=True：把图谱命中实体回捞成 GRAPH 行，行上带实体摘要与
                # 相关三元组（A -[关系]-> B），模型才能直接引用关系而不只是看到实体名
                rows = await RagRetrievalService.search_rows(
                    login_user, kb_ids=effective, query=query, top_k=top_k,
                    with_graph=bool(with_graph), graph_depth=g_depth,
                    graph_scale=g_scale, graph_source_chunks=True, graph_per_kb=True,
                    authorized_kb_ids=acl_exempt)
            except Exception as e:  # noqa: BLE001  检索失败回给模型换路走，不炸整轮
                return ToolChunk(
                    content=[TextBlock(
                        text=f"知识库检索失败：{type(e).__name__}: {e}")],
                    state=ToolResultState.ERROR,
                )
            if not rows:
                text = (f"“{query}”没有检索到可用切片；"
                        "可以换个问法，或确认知识库已完成解析。")
                if dropped:
                    text = f"（{dropped} 不在本轮挂载范围，已跳过）{text}"
                return ToolChunk(content=[TextBlock(text=text)])
            lines = [f"“{query}”检索到 {len(rows)} 条切片"
                     f"（图谱增强{'已开' if with_graph else '未开'}）："]
            if dropped:
                lines.append(f"（{dropped} 不在本轮挂载范围，已自动跳过；"
                             f"可用: {allowed}）")
            hits = []
            graph_hits = 0
            for index, row in enumerate(rows, start=1):
                kb_id = int(_pick(row, "kbId", "kb_id") or 0)
                kb_name = names.get(kb_id) or _pick(row, "kbName", "kb_name") or kb_id
                doc_id = int(_pick(row, "docId", "doc_id") or 0)
                doc_name = _pick(row, "docName", "doc_name") or "(未命名文档)"
                chunk_id = int(_pick(row, "chunkId", "chunk_id") or 0)
                chunk_index = int(_pick(row, "chunkIndex", "chunk_index") or 0)
                chunk_type = str(_pick(row, "chunkType", "chunk_type") or "text")
                title_path = _pick(row, "titlePath", "title_path") or ""
                page_num = int(_pick(row, "pageNum", "page_num") or 0)
                metadata = _pick(row, "metadata") or {}
                score = float(_pick(row, "score") or 0.0)
                recall = str(_pick(row, "recall") or "CHUNK").upper()
                graph_entity = _pick(row, "graphEntity", "graph_entity")
                graph_summary = _pick(row, "graphSummary", "graph_summary")
                graph_triples = _pick(row, "graphTriples", "graph_triples") or []
                content = str(_pick(row, "content") or "")
                if len(content) > CONTENT_MAX_CHARS:
                    content = f"{content[:CONTENT_MAX_CHARS]}…"
                is_graph = recall == "GRAPH"
                if is_graph:
                    graph_hits += 1
                tag = "（图谱命中" + (f"：{graph_entity}" if graph_entity else "") + "）" \
                    if is_graph else ""
                # 出处行带上文件名/切片号，模型回答时能引用到具体是哪篇的哪一块
                lines.append(f"{index}. [{kb_name} / {doc_name} / 切片#{chunk_index} "
                             f"/ 相似度 {score:.3f}]{tag}")
                # 定位信息（章节路径 / 页码）单独一行，只在有值时出现，不注水
                locate = " / ".join(x for x in (
                    f"章节：{title_path}" if title_path else "",
                    f"第{page_num}页" if page_num else "") if x)
                if locate:
                    lines.append(f"   出处：{locate}")
                lines.append(f"   {content}")
                if is_graph and graph_summary:
                    lines.append(f"   实体摘要（{graph_entity}）：{graph_summary}")
                rel_text = "；".join(str(t) for t in graph_triples if t)
                if is_graph and rel_text:
                    lines.append(f"   相关关系：{rel_text}")
                hits.append({"kb": str(kb_name), "kb_id": kb_id,
                             "doc": str(doc_name), "doc_id": doc_id,
                             "chunk_id": chunk_id, "chunk_index": chunk_index,
                             "chunk_type": chunk_type,
                             "title_path": title_path, "page_num": page_num,
                             "score": score, "content": content,
                             "metadata": metadata,
                             "recall": "GRAPH" if is_graph else "CHUNK",
                             "graph_entity": graph_entity,
                             "graph_summary": graph_summary,
                             "graph_triples": [str(t) for t in graph_triples if t]})
            if with_graph and not graph_hits:
                lines.append("（本轮图谱增强没有额外命中：这些库可能没建过图谱，"
                             "或问句里没出现图谱存过的实体名）")
            return ToolChunk(
                content=[TextBlock(text="\n".join(lines))],
                metadata={"results": hits},
            )

    return KbSearch()
