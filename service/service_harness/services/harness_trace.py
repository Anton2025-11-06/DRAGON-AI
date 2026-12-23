# -*- coding: utf-8 -*-
"""harness 执行链路 span 采集与落库（worker 采集 → 明细表 → API 读取）。

为什么单独一个模块
------------------
溯源的原料是 ``reply_stream`` 上的 agentscope 事件，只有 arq worker 收得到；读口
（SSE 回放、链路面板、聚合统计）在 API 进程。两边共用的只有「span 的行形状」，
所以这里只放与事件类型无关的纯逻辑：喂原始值 → 攒 span 树 → 落库 / 读回。

**本模块不 import agentscope**（与 harness_pubsub 尾部同一条约束）：API 进程没装
agentscope 也要能读 trace。事件类型判别留在 worker 的 ``_consume_events`` 里，
collector 只收已经拆好的原始值（字符串/整数/dict）。

三条口径先说清楚
----------------
- 时钟一律用 worker 进程内的 ``perf_counter`` 算耗时、``datetime.now`` 记时刻，
  **不用 EventBase.created_at**：它是秒级 ISO 串（算不出毫秒耗时），而且多 Agent
  并发下各成员的事件时间不是同一共同基准。轮内顺序只看 ``seq``（到达序）。
- 落库时机在 reply_stream 收尾的 ``finally``，不挂 finish_turn 的参数通道：失败轮
  与被点停止的半截轮次同样要有链路可看（FAILED 分支在 run_harness_turn 的 except
  里，那儿根本拿不到 collector）。
- 任何异常都只降级为 warning：溯源是旁路观测，绝不能把对话轮次本身带崩。

已知边界（不是 bug）
--------------------
- 工具批次异常自愈（ToolErrorRecovery 中间件）补写的那条失败结果**不产生事件**，
  所以对应 TOOL span 可能缺失：那一轮的整体轨迹仍可读，只是少了被自愈吞掉的一步。
- 部分 provider 的 token 计数不上报（ModelCallEndEvent 里是 0）：summary 置
  ``tokensUnknown``，前端显示「未上报」而不是 0，避免被误读成这次调用免费。
- 用户拒绝工具授权时 agentscope 直接发 ToolResultEnd（没有前置 ToolResultStart），
  所以 End 分支按需补建 span，不报错。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import delete, insert, select, update

from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_utils.unicode_util import fix_surrogates

from service.service_harness.models.harness_entity import (
    KIND_AGENT, KIND_MODEL, KIND_TOOL, HarnessMessage, HarnessTraceStep,
    TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED, TURN_RUNNING,
)

# ==================== 体积上限（明细表会涨，全靠这三道闸） ====================
RESULT_TEXT_MAX = 4000      # 工具结果入库上限（与 workflow ai_nodes.TOOL_RESULT_MAX_CHARS 同档）
RESULT_PREVIEW_MAX = 400    # 实时帧里给前端看的结果摘要长度
ARGUMENTS_MAX = 8000        # 工具入参入库上限（长脚本/Bash 命令会被裁）
THINKING_MAX = 8000         # 单个 MODEL span 期间的思考增量上限
ERROR_MAX = 2000            # 单步失败原因上限
MAX_STEPS_PER_TURN = 3000   # 单轮 span 行数上限：超出后只累 summary、置 stepsCapped
SOURCE_INLINE_MAX = 20      # tool.result.completed 帧里内联来源条数上限（落库不受限）
NAME_MAX = 128              # 参与者/工具名列宽（技术名与智能体展示名共用，超长直接裁）
# 工具展示名列宽：装的是模型写的 purpose 整句，要比着 purpose.PURPOSE_MAX_CHARS(200) 给。
# 两处不一致会让「同一句话实时帧里是长的、落库后是短的」，回放标题跟当时看到的对不上
TOOL_LABEL_MAX = 256

# 不进 TOOL span 的工具：present_output / present_link 都是收尾登记（产物走 artifacts、
# links 帧），当成工具行会重复占位；但它们照样要占一个 seq，否则轮内序号出现空洞
EXCLUDED_SPAN_TOOLS = frozenset({"present_output", "present_link"})
KB_SEARCH_TOOL = "kb_search"

# 检索来源精简字段（**丢掉 content**：一条命中正文几 KB，一轮几十条就把 JSON 列撑爆，
# 溯源要的是「引用了哪篇文档第几页、相似度多少」，正文回知识库看）
SOURCE_KEYS = ("kb", "kb_id", "doc", "doc_id", "chunk_id", "chunk_index", "chunk_type",
               "title_path", "page_num", "score", "recall", "graph_entity")

# 对外暴露的列（顺序即接口/回放看到的字段集，_dto_from 与 step_dto 共用一份）
# agent_label / tool_label 是「给用户看的名字」，技术名（agent_name/tool_name）继续留着
# 做归属键与排障检索——两者都在，前端才能既显示中文成员名又能在详情里看到 leader_3
STEP_COLUMNS = ("seq", "span_id", "parent_span_id", "kind", "agent_name", "agent_label",
                "reply_id", "iteration", "tool_name", "tool_label", "model_name",
                "arguments", "thinking", "result_text", "result_state", "sources",
                "truncated", "input_tokens", "output_tokens", "cache_input_tokens",
                "duration_ms", "started_at", "finished_at", "error")


def _dto_from(cols: dict) -> dict:
    """snake_case 列值 → 前端 TraceStep 的 camelCase 形状（内存态与读库行同一份口径）。"""
    fmt = "%Y-%m-%d %H:%M:%S"
    started, finished = cols.get("started_at"), cols.get("finished_at")
    return {
        "seq": cols.get("seq") or 0, "spanId": cols.get("span_id"),
        "parentSpanId": cols.get("parent_span_id"), "kind": cols.get("kind"),
        "agent": cols.get("agent_name"), "agentLabel": cols.get("agent_label"),
        "replyId": cols.get("reply_id"),
        "iteration": cols.get("iteration") or 0,
        "tool": cols.get("tool_name"), "toolLabel": cols.get("tool_label"),
        "modelName": cols.get("model_name"),
        "arguments": cols.get("arguments"), "thinking": cols.get("thinking"),
        "resultText": cols.get("result_text"), "state": cols.get("result_state"),
        "sources": cols.get("sources") or [], "truncated": bool(cols.get("truncated")),
        "inputTokens": cols.get("input_tokens") or 0,
        "outputTokens": cols.get("output_tokens") or 0,
        "cacheInputTokens": cols.get("cache_input_tokens") or 0,
        "durationMs": cols.get("duration_ms") or 0,
        "startedAt": started.strftime(fmt) if isinstance(started, datetime) else started,
        "finishedAt": finished.strftime(fmt) if isinstance(finished, datetime) else finished,
        "error": cols.get("error"),
    }


def _now() -> datetime:
    return datetime.now()


def _clip(text: Optional[str], limit: int) -> Optional[str]:
    """入库前统一过代理字符清洗 + 截断（半截代理字符会让 MySQL JSON 列直接报 3140）。"""
    if not text:
        return None
    safe = fix_surrogates(str(text))
    return safe[:limit] if len(safe) > limit else safe


@dataclass
class _Span:
    """进行中的一个 span（内存态）；``record=False`` 表示因超上限只计汇总不落行。"""
    seq: int
    span_id: str
    kind: str
    parent_span_id: Optional[str] = None
    reply_id: Optional[str] = None
    agent_name: Optional[str] = None
    agent_label: Optional[str] = None
    iteration: int = 0
    tool_name: Optional[str] = None
    tool_label: Optional[str] = None
    model_name: Optional[str] = None
    arguments: Optional[str] = None
    thinking_parts: list[str] = field(default_factory=list)
    thinking_chars: int = 0
    thinking: Optional[str] = None
    result_parts: list[str] = field(default_factory=list)
    result_chars: int = 0
    result_text: Optional[str] = None
    result_state: Optional[str] = None
    sources: Optional[list] = None
    truncated: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_input_tokens: int = 0
    t0: float = 0.0
    duration_ms: int = 0
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: Optional[str] = None
    record: bool = True

    def add_thinking(self, delta: str) -> None:
        if self.thinking_chars >= THINKING_MAX:
            return
        self.thinking_chars += len(delta)
        self.thinking_parts.append(delta)

    def add_result(self, delta: str) -> None:
        # 结果流可以很长：攒到两倍上限就停手并置 truncated，不再无界吃内存
        if self.result_chars >= RESULT_TEXT_MAX * 2:
            self.truncated = 1
            return
        self.result_chars += len(delta)
        self.result_parts.append(delta)

    def seal(self) -> None:
        """把碎片拼成整段文本（可重复调用，已封的跳过）。"""
        if self.thinking_parts:
            self.thinking = _clip("".join(self.thinking_parts), THINKING_MAX)
            self.thinking_parts = []
        if self.result_parts:
            joined = "".join(self.result_parts)
            if len(joined) > RESULT_TEXT_MAX:
                self.truncated = 1
            self.result_text = _clip(joined, RESULT_TEXT_MAX)
            self.result_parts = []

    def close(self, finished_at: Optional[datetime] = None) -> None:
        self.finished_at = finished_at or _now()
        if self.t0:
            self.duration_ms = max(0, int((time.perf_counter() - self.t0) * 1000))
        self.seal()

    def columns(self) -> dict:
        """snake_case 列值（落库行与对外 DTO 共用的中间形状）。"""
        self.seal()
        return {
            "seq": self.seq, "span_id": self.span_id, "parent_span_id": self.parent_span_id,
            "kind": self.kind, "agent_name": _clip(self.agent_name, NAME_MAX),
            "agent_label": _clip(self.agent_label, NAME_MAX),
            "reply_id": self.reply_id, "iteration": self.iteration,
            "tool_name": _clip(self.tool_name, NAME_MAX),
            "tool_label": _clip(self.tool_label, TOOL_LABEL_MAX),
            "model_name": _clip(self.model_name, NAME_MAX),
            "arguments": self.arguments, "thinking": self.thinking,
            "result_text": self.result_text, "result_state": self.result_state,
            "sources": self.sources, "truncated": self.truncated,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "cache_input_tokens": self.cache_input_tokens, "duration_ms": self.duration_ms,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "error": _clip(self.error, ERROR_MAX),
        }

    def to_row(self, turn_id: str, session_id: int) -> dict:
        """转成 tb_harness_trace_step 的一行（键即列名，供 bulk insert）。"""
        return {"turn_id": turn_id, "session_id": session_id, **self.columns()}

    def to_dto(self) -> dict:
        """对外（接口/回放）的形状，与读库的 :func:`step_dto` 同一套键。"""
        return _dto_from(self.columns())


class TraceCollector:
    """一轮对话的 span 采集器（每个轮次一个实例，只在 worker 事件循环里用）。

    挂载规则：``AGENT``（一次 reply 的根）← ``MODEL``（每次 LLM 调用）← ``TOOL``
    （挂到该 reply 内**最近一个已结束的 MODEL span**，没有则挂 AGENT）。

    展示名两个来源，都由调用方（worker）递进来，本模块不去 import 编排 service：
    - ``agent_labels``：编排内部名（leader_3 / member_5_2 / orch_agent_1）→ 配置里的角
      色名。团队同名成员靠内部名区分，所以映射只能按名字给、不能只留一个默认值；
    - ``tool_label``：模型在入参里写的 purpose（由 worker 的 extract_purpose 算好，
      那个模块顶层依赖 agentscope，采集器不能碰）。
    """

    def __init__(self, turn_id: str, session_id: int,
                 default_agent_name: Optional[str] = None,
                 default_agent_label: Optional[str] = None,
                 agent_labels: Optional[dict[str, str]] = None) -> None:
        self.turn_id = str(turn_id)
        self.session_id = int(session_id or 0)
        # 单智能体模式没有 ReplyStartEvent 也要能定归属，用调用方传的名字兜底
        self.default_agent_name = default_agent_name or None
        self.default_agent_label = default_agent_label or None
        # 内部名 → 展示名；只用于补 label，不参与任何归属判定
        self.agent_labels: dict[str, str] = dict(agent_labels or {})
        self.spans: list[_Span] = []
        self.steps_capped = False
        self.status = TURN_RUNNING
        self.artifact_count = 0
        self._seq = 0
        self._t0 = time.perf_counter()
        self._span_ids: set[str] = set()
        self._agent_by_reply: dict[str, _Span] = {}
        self._open_model: dict[str, _Span] = {}
        self._last_model: dict[str, _Span] = {}
        self._iters: dict[str, int] = {}
        # 落在两个 MODEL span 之间的思考片段：等下一个 MODEL span 收编，收不到就丢
        # （整段仍在 message.thinking，这里只是还原不了它属于第几步）
        self._loose_thinking: dict[str, list[str]] = {}
        self._pending_calls: dict[str, dict] = {}
        self._tool_spans: dict[str, _Span] = {}
        # reply_id → 参与者名：ReplyStartEvent 之外的分支也可能先来（异常事件序），
        # 所以映射与 span 分开存一份，兜住 _agent_by_reply 还没建的情况
        self._reply_agent: dict[str, str] = {}
        # 轮级计数器（与 steps 独立累加，超 MAX_STEPS_PER_TURN 后照样准确）
        self.model_calls = 0
        self.tool_calls = 0
        self.tool_failures = 0
        self.model_ms = 0
        self.tool_ms = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_input_tokens = 0
        self._agents: dict[str, dict] = {}
        self._tools: dict[str, dict] = {}
        self._retrieval = {"calls": 0, "hits": 0, "graphHits": 0, "kbs": {}}

    # ==================== 内部 ====================

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _unique_span_id(self, base: str) -> str:
        sid = (base or "s0")[:64]
        if sid in self._span_ids:
            sid = f"{sid[:56]}#{self._seq}"[:64]
        self._span_ids.add(sid)
        return sid

    def _new_span(self, kind: str, reply_id: Optional[str], parent: Optional[_Span],
                  span_id: str, agent_name: Optional[str], seq: Optional[int] = None,
                  **cols: Any) -> _Span:
        span = _Span(
            seq=seq if seq is not None else self._next_seq(),
            span_id=self._unique_span_id(span_id), kind=kind,
            parent_span_id=parent.span_id if parent else None,
            reply_id=reply_id, agent_name=agent_name, t0=time.perf_counter(),
            started_at=_now(), **cols,
        )
        if len(self.spans) < MAX_STEPS_PER_TURN:
            self.spans.append(span)
        else:
            # 超上限：对象照样建（父链/收编逻辑要用），只是不落行
            span.record = False
            self.steps_capped = True
        return span

    def _agent_label(self, name: Optional[str]) -> Optional[str]:
        """参与者内部名 → 展示名；查不到返回 None，由前端回落内部名。"""
        if not name:
            return self.default_agent_label or None
        label = self.agent_labels.get(name)
        if not label and name == self.default_agent_name:
            label = self.default_agent_label
        return label or None

    def _ensure_agent(self, reply_id: Optional[str],
                      name: Optional[str] = None) -> _Span:
        """取/建该 reply 的 AGENT 根 span（缺 ReplyStartEvent 时按兜底名补建）。"""
        key = reply_id or ""
        agent = self._agent_by_reply.get(key)
        if agent is not None:
            if name and not agent.agent_name:
                agent.agent_name = name
                agent.agent_label = agent.agent_label or self._agent_label(name)
                self._reply_agent[key] = name
            return agent
        display = name or self.default_agent_name
        agent = self._new_span(KIND_AGENT, reply_id or None, None,
                               f"a{(key or 'root')[:12]}", display,
                               agent_label=self._agent_label(display))
        self._agent_by_reply[key] = agent
        self._reply_agent[key] = agent.agent_name
        return agent

    def _agent_stat(self, name: Optional[str]) -> dict:
        key = name or self.default_agent_name or "unknown"
        stat = self._agents.get(key)
        if stat is None:
            stat = {"name": key, "label": self._agent_label(key),
                    "modelCalls": 0, "toolCalls": 0,
                    "inputTokens": 0, "outputTokens": 0, "durationMs": 0}
            self._agents[key] = stat
        return stat

    def _tool_stat(self, name: str) -> dict:
        stat = self._tools.get(name)
        if stat is None:
            stat = {"calls": 0, "failures": 0, "totalMs": 0, "maxMs": 0}
            self._tools[name] = stat
        return stat

    # ==================== 事件入口（worker 的 _consume_events 调这些） ====================

    def on_reply_start(self, reply_id: Optional[str], name: Optional[str]) -> None:
        """ReplyStartEvent：建 AGENT 根 span 并登记参与者归属。"""
        self._ensure_agent(reply_id, name)

    def on_reply_end(self, reply_id: Optional[str], finished_reason: Any = None,
                     error: Any = None) -> None:
        """ReplyEndEvent：收口 AGENT span（编排一轮里每个成员各自一段）。"""
        agent = self._agent_by_reply.get(reply_id or "")
        if agent is None:
            return
        agent.close()
        reason = str(getattr(finished_reason, "value", finished_reason) or "")
        if reason and reason not in ("completed",):
            agent.error = _clip(f"回复结束于 {reason}"
                                + (f"：{error}" if error else ""), ERROR_MAX)
        self._agent_stat(agent.agent_name)["durationMs"] += agent.duration_ms

    def on_model_start(self, reply_id: Optional[str],
                       model_name: Optional[str] = None) -> _Span:
        """ModelCallStartEvent：本轮 ReAct 计数 +1，开一个 MODEL span。"""
        agent = self._ensure_agent(reply_id)
        key = reply_id or ""
        self._iters[key] = self._iters.get(key, 0) + 1
        iteration = self._iters[key]
        span = self._new_span(KIND_MODEL, reply_id, agent, f"m{agent.seq}_{iteration}",
                              agent.agent_name, iteration=iteration, agent_label=agent.agent_label,
                              model_name=_clip(model_name, NAME_MAX))
        loose = self._loose_thinking.pop(key, None)
        if loose:
            for part in loose:
                span.add_thinking(part)
        self._open_model[key] = span
        self.model_calls += 1
        self._agent_stat(agent.agent_name)["modelCalls"] += 1
        return span

    def on_model_end(self, reply_id: Optional[str], input_tokens: int = 0,
                     output_tokens: int = 0, cache_input_tokens: int = 0,
                     finished_reason: Any = None) -> dict:
        """ModelCallEndEvent：收口 MODEL span（token 计数、耗时），返回步 DTO 供发帧。"""
        key = reply_id or ""
        span = self._open_model.pop(key, None)
        if span is None:
            # 缺 ModelCallStart（不该发生）：按需补一个，别把 token 计数丢了
            span = self.on_model_start(reply_id, None)
            # 补建即结束，不能留在 _open_model 里：否则 finish 会再收一次，把这一步
            # 的耗时拉到整轮末尾
            self._open_model.pop(key, None)
        span.input_tokens = int(input_tokens or 0)
        span.output_tokens = int(output_tokens or 0)
        span.cache_input_tokens = int(cache_input_tokens or 0)
        span.close()
        reason = str(getattr(finished_reason, "value", finished_reason) or "")
        if reason and reason not in ("completed",):
            span.error = _clip(f"模型调用结束于 {reason}", ERROR_MAX)
        self.input_tokens += span.input_tokens
        self.output_tokens += span.output_tokens
        self.cache_input_tokens += span.cache_input_tokens
        self.model_ms += span.duration_ms
        stat = self._agent_stat(span.agent_name)
        stat["inputTokens"] += span.input_tokens
        stat["outputTokens"] += span.output_tokens
        self._last_model[key] = span
        return span.to_dto()

    def on_thinking_delta(self, reply_id: Optional[str], delta: str) -> None:
        """ThinkingBlockDeltaEvent：写进该 reply 当前打开的 MODEL span。"""
        if not delta:
            return
        key = reply_id or ""
        span = self._open_model.get(key)
        if span is not None:
            span.add_thinking(delta)
        else:
            self._loose_thinking.setdefault(key, []).append(delta)

    def on_tool_call_start(self, reply_id: Optional[str], tool_call_id: str,
                           tool_name: str) -> None:
        """ToolCallStartEvent：登记 pending（此刻还没有入参，先占一个 seq 保连续）。"""
        agent = self._ensure_agent(reply_id)
        self._pending_calls[tool_call_id] = {
            "reply_id": reply_id, "tool": tool_name,
            "agent_name": agent.agent_name, "agent_label": agent.agent_label,
            "iteration": self._iters.get(reply_id or "", 0),
            "seq": self._next_seq(),
        }

    def on_tool_call_end(self, reply_id: Optional[str], tool_call_id: str,
                         arguments: str, purpose: Optional[str] = None) -> None:
        """ToolCallEndEvent：入参流式累积完毕，整段填进 pending（顺手带模型写的用途）。

        purpose 由 worker 调 :func:`extract_purpose` 算好传进来——那个模块顶层
        import 了 agentscope，本模块只能收拆好的字符串。
        """
        pending = self._pending_calls.get(tool_call_id)
        if pending is None:
            self.on_tool_call_start(reply_id, tool_call_id, "")
            pending = self._pending_calls[tool_call_id]
        pending["arguments"] = _clip(arguments, ARGUMENTS_MAX)
        if purpose and not pending.get("label"):
            pending["label"] = _clip(purpose, TOOL_LABEL_MAX)

    def on_tool_result_start(self, tool_call_id: str, reply_id: Optional[str] = None,
                             tool_name: Optional[str] = None) -> Optional[_Span]:
        """ToolResultStartEvent：TOOL span 从这一刻起算（入参流式段归 MODEL span）。"""
        pending = self._pending_calls.get(tool_call_id) or {}
        rid = reply_id or pending.get("reply_id")
        name = tool_name or pending.get("tool") or ""
        if name in EXCLUDED_SPAN_TOOLS:
            self._pending_calls.pop(tool_call_id, None)
            return None
        if tool_call_id in self._tool_spans:
            return self._tool_spans[tool_call_id]
        key = rid or ""
        parent = self._last_model.get(key) or self._open_model.get(key)
        agent = self._ensure_agent(rid)
        iteration = parent.iteration if parent else pending.get("iteration", 0)
        span = self._new_span(
            KIND_TOOL, rid, parent or agent, tool_call_id[:64],
            (parent.agent_name if parent else None) or agent.agent_name,
            seq=pending.get("seq"), tool_name=_clip(name, NAME_MAX),
            tool_label=pending.get("label"),
            agent_label=(parent.agent_label if parent else None) or agent.agent_label
            or pending.get("agent_label"),
            arguments=pending.get("arguments"), iteration=iteration or 0,
        )
        self._tool_spans[tool_call_id] = span
        self.tool_calls += 1
        self._tool_stat(name or "unknown")["calls"] += 1
        self._agent_stat(span.agent_name)["toolCalls"] += 1
        return span

    def on_tool_result_text_delta(self, tool_call_id: str, delta: str) -> None:
        """ToolResultTextDeltaEvent：攒结果全文（不发逐字帧，只发整段摘要）。"""
        if not delta:
            return
        span = self._tool_spans.get(tool_call_id)
        if span is not None:
            span.add_result(delta)

    def on_tool_result_end(self, tool_call_id: str, state: Any = None,
                           metadata: Optional[dict] = None,
                           reply_id: Optional[str] = None) -> Optional[dict]:
        """ToolResultEndEvent：收口 TOOL span，返回步 DTO 供发帧。

        拒授权/中断路径可能没有前置 ToolResultStart，这里按需补建，不算异常。
        """
        span = self._tool_spans.get(tool_call_id)
        if span is None:
            span = self.on_tool_result_start(tool_call_id, reply_id=reply_id)
            if span is None:
                self._pending_calls.pop(tool_call_id, None)
                return None
        self._tool_spans.pop(tool_call_id, None)
        self._pending_calls.pop(tool_call_id, None)
        # 结果全文可能在 End 之前一段 delta 都没发（空结果/只回 metadata）
        span.result_state = str(getattr(state, "value", state) or "") or None
        span.close()
        failed = bool(span.result_state) and span.result_state != "success"
        stat = self._tool_stat(span.tool_name or "unknown")
        stat["failures"] += 1 if failed else 0
        stat["totalMs"] += span.duration_ms
        stat["maxMs"] = max(stat["maxMs"], span.duration_ms)
        self.tool_ms += span.duration_ms
        if failed:
            self.tool_failures += 1
            if span.result_text and not span.error:
                span.error = _clip(span.result_text, ERROR_MAX)
        if span.tool_name == KB_SEARCH_TOOL:
            self._collect_sources(span, metadata)
        return span.to_dto()

    def _collect_sources(self, span: _Span, metadata: Optional[dict]) -> None:
        """kb_search 的结构化命中折成精简来源列表（ToolResultEndEvent.metadata 透传）。"""
        hits = (metadata or {}).get("results")
        if not isinstance(hits, Iterable) or isinstance(hits, (str, bytes)):
            return
        slim: list[dict] = []
        graph = 0
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            row = {}
            for key in SOURCE_KEYS:
                val = hit.get(key)
                if val is None or val == "":
                    continue
                if isinstance(val, float):
                    val = round(val, 4)
                elif isinstance(val, int):
                    pass
                elif isinstance(val, (dict, list)):
                    val = str(val)[:200]
                else:
                    val = _clip(str(val), 500)
                row[key] = val
            if row:
                slim.append(row)
            if str(hit.get("recall") or "").upper() == "GRAPH":
                graph += 1
            kb_id = str(hit.get("kb_id") or "").strip()
            if kb_id:
                self._retrieval["kbs"].setdefault(kb_id, _clip(str(hit.get("kb") or ""), 128))
        if not slim:
            return
        span.sources = slim
        self._retrieval["calls"] += 1
        self._retrieval["hits"] += len(slim)
        self._retrieval["graphHits"] += graph

    # ==================== 汇总与行 ====================

    def note_artifacts(self, count: int) -> None:
        self.artifact_count = int(count or 0)

    def usage(self) -> dict:
        """累计 token 快照（实时帧带着它，前端顶部统计条原地更新，不用额外请求）。"""
        return {"inputTokens": self.input_tokens, "outputTokens": self.output_tokens,
                "modelCalls": self.model_calls}

    def snapshot(self) -> dict:
        """当前累计 summary（未定稿，运行中的帧用）。"""
        return self._build_summary()

    def finish(self, status: Optional[str] = None) -> dict:
        """定稿：收掉还挂着的 span，返回轮级汇总。"""
        if status:
            self.status = status
        for span in list(self._open_model.values()):
            span.close()
        self._open_model.clear()
        for span in self._tool_spans.values():
            span.close()
        self._tool_spans.clear()
        for agent in self._agent_by_reply.values():
            if agent.finished_at is None:
                agent.close()
        return self._build_summary()

    def _build_summary(self) -> dict:
        tokens_known = bool(self.input_tokens or self.output_tokens
                            or self.cache_input_tokens)
        kbs = [{"id": k, "name": v} for k, v in self._retrieval["kbs"].items()]
        running = self.status == TURN_RUNNING
        return {
            "durationMs": (int((time.perf_counter() - self._t0) * 1000) if running
                           else self._wall_ms()),
            "modelCalls": self.model_calls,
            "toolCalls": self.tool_calls,
            "toolFailures": self.tool_failures,
            # 分段耗时（模型段/工具段）：一轮慢在哪里，看这两个数就能分掉一半问题
            "modelMs": self.model_ms,
            "toolMs": self.tool_ms,
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "cacheInputTokens": self.cache_input_tokens,
            "tokensUnknown": bool(self.model_calls) and not tokens_known,
            "stepsCapped": self.steps_capped,
            "agents": list(self._agents.values()),
            "tools": {name: {"calls": s["calls"], "failures": s["failures"],
                             "avgMs": int(s["totalMs"] / s["calls"]) if s["calls"] else 0,
                             "maxMs": s["maxMs"]}
                      for name, s in self._tools.items()},
            "retrieval": {"calls": self._retrieval["calls"], "hits": self._retrieval["hits"],
                          "graphHits": self._retrieval["graphHits"], "kbs": kbs},
            "artifacts": self.artifact_count,
            "status": self.status,
        }

    def _wall_ms(self) -> int:
        """定稿耗时：以最早/最晚 span 时间为界（perf_counter 的起点是建 collector 时）。"""
        starts = [s.started_at for s in self.spans if s.started_at]
        ends = [s.finished_at for s in self.spans if s.finished_at]
        if starts and ends:
            delta = (max(ends) - min(starts)).total_seconds()
            return max(0, int(delta * 1000))
        return int((time.perf_counter() - self._t0) * 1000)

    def rows(self) -> list[dict]:
        return [s.to_row(self.turn_id, self.session_id) for s in self.spans if s.record]


# ==================== 帧 payload（实时流与回放共用一份形状） ====================

def model_frame(span: dict, usage: Optional[dict] = None) -> dict:
    """EVT_MODEL_COMPLETED 的 payload。"""
    return {
        "spanId": span.get("spanId"), "replyId": span.get("replyId"),
        "agent": span.get("agent"), "agentLabel": span.get("agentLabel"),
        "iteration": span.get("iteration"),
        "modelName": span.get("modelName"),
        "inputTokens": span.get("inputTokens", 0), "outputTokens": span.get("outputTokens", 0),
        "durationMs": span.get("durationMs", 0), "error": span.get("error"),
        "usage": usage or {"inputTokens": span.get("inputTokens", 0),
                           "outputTokens": span.get("outputTokens", 0), "modelCalls": 1},
    }


def tool_result_frame(span: dict) -> dict:
    """EVT_TOOL_RESULT_COMPLETED 的 payload（结果只发整段摘要，不逐字推）。"""
    sources = span.get("sources") or []
    payload = {
        "toolCallId": span.get("spanId"), "tool": span.get("tool"),
        "toolLabel": span.get("toolLabel"),
        "state": span.get("state") or "success", "durationMs": span.get("durationMs", 0),
        "resultPreview": (span.get("resultText") or "")[:RESULT_PREVIEW_MAX],
        "truncated": bool(span.get("truncated")), "sourceCount": len(sources),
        "agent": span.get("agent"), "agentLabel": span.get("agentLabel"),
    }
    if sources and len(sources) <= SOURCE_INLINE_MAX:
        payload["sources"] = sources
    if span.get("error"):
        payload["error"] = span["error"]
    return payload


# ==================== 落库与读口 ====================

async def persist_turn_trace(turn_id: str, session_id: int,
                             collector: Optional[TraceCollector],
                             status: Optional[str] = None) -> Optional[dict]:
    """把一轮的 span 明细与轮级汇总写库（worker 收尾专用，失败只降级 warning）。

    **先按 turn_id 删旧行再批量插**：``worker_settings_harness.max_tries=3``，同一
    轮被重复消费时不做幂等清理就会让 span 翻倍（uk 也只到 turn_id+span_id）。
    """
    if collector is None:
        return None
    summary = None
    try:
        summary = collector.finish(status)
        rows = collector.rows()
        async with mysql_client.get_session() as session:
            await session.execute(delete(HarnessTraceStep)
                                  .where(HarnessTraceStep.turn_id == turn_id))
            if rows:
                await session.execute(insert(HarnessTraceStep), rows)
            await session.execute(
                update(HarnessMessage)
                .where(HarnessMessage.turn_id == turn_id,
                       HarnessMessage.role == "ASSISTANT")
                .values(trace_summary=summary))
            await session.commit()
        log.debug("harness trace persisted: turn={} steps={} summary={}", turn_id, len(rows), summary)
        return summary
    except Exception as e:  # noqa: BLE001
        # 溯源是旁路：写不进去也不能把这轮对话带崩（外层还要发终态帧）
        log.warning("harness trace persist failed turn={}: {}", turn_id, e)
        if summary is None:
            try:
                summary = collector.finish(status)
            except Exception:  # noqa: BLE001
                summary = None
        return summary


async def load_turn_steps(turn_id: str) -> list[dict]:
    """按 seq 取一轮的 span 明细（回放与链路面板共用；老库没升级返回空表）。"""
    try:
        async with mysql_client.get_session() as session:
            rows = (await session.execute(
                select(HarnessTraceStep).where(HarnessTraceStep.turn_id == turn_id)
                .order_by(HarnessTraceStep.seq)
            )).scalars().all()
            return [step_dto(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        # 表还没建（旧库未跑 harness_trace_upgrade.sql）不能把回放/SSE 一起带崩
        log.warning("harness trace load failed turn={}: {}", turn_id, e)
        return []


async def load_turn_summary(turn_id: str) -> dict:
    """读轮级汇总（气泡上的统计条单独要一次时用；列表接口走消息行的 traceSummary）。"""
    try:
        async with mysql_client.get_session() as session:
            return (await session.scalar(
                select(HarnessMessage.trace_summary)
                .where(HarnessMessage.turn_id == turn_id,
                       HarnessMessage.role == "ASSISTANT")) or {})
    except Exception as e:  # noqa: BLE001
        log.warning("harness trace summary load failed turn={}: {}", turn_id, e)
        return {}


def step_dto(row: HarnessTraceStep) -> dict:
    """ORM 行 → 对外形状（与 :meth:`_Span.to_dto` 共用 _dto_from，两边不会漂移）。"""
    return _dto_from({key: getattr(row, key, None) for key in STEP_COLUMNS})


def observed_status(interrupted: bool) -> str:
    """worker 收尾时推断本轮终态，只用于 trace_summary.status（不作权威状态）。

    在 finally 里调，异常正在穿透时 ``sys.exc_info()`` 拿得到类型：那时权威终态是
    run_harness_turn 的 except 分支才写的 FAILED，这里先按 FAILED 记一份，免得
    链路面板把一轮报错显示成「正常完成」。
    """
    import sys

    if sys.exc_info()[0] is not None:
        return TURN_FAILED
    return TURN_INTERRUPTED if interrupted else TURN_COMPLETED
