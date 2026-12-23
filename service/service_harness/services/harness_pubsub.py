# -*- coding: utf-8 -*-
"""跨进程轮次事件通道：Redis Pub/Sub（频道 harness:evt:{turn_id}）。

与 service_workflow 的 event_pubsub 同一套模式（本模块是它的 harness 简化版）：
- 发布：arq worker 进程里智能体 reply_stream 的每个事件（text.delta /
  thinking.delta / tool.* / turn.*）实时 PUBLISH 到频道，无后台常驻任务；
- 订阅：API 进程的 SSE 订阅者 SUBSCRIBE 同一频道实时消费；
- Pub/Sub 无历史消息：晚订阅者靠 DB 兜底——轮次已终态时直接按
  tb_harness_message 的 ASSISTANT 行回放收尾帧；订阅中连续空读超时也查一次
  DB（worker 可能在订阅建立前就收完了尾）。

帧协议（SSE）：``data: {"type": ..., "turnId": ..., "ts": ..., ...payload}\\n\\n``，
终态集合 = {turn.completed, turn.failed, turn.interrupted}，前端收到即关流。
``tool.completed`` 的 payload 可能带 ``purpose``：模型在这次工具调用的入参里
写的用途一句话，前端把它当工具行标题（注入/取值口径见
service/service_harness/agent/tools/purpose.py）。

执行链路溯源帧（非终态，前端不认识时直接忽略，老页面照常工作）：
- ``model.completed``：一次 LLM 调用结束（token/耗时/第几轮 ReAct + 累计 usage）；
- ``tool.result.completed``：一次工具执行结束（结果摘要/状态/耗时/检索来源条数）；
- ``turn.usage``：本轮收尾、终态帧之前发一次的定稿汇总。
"""
from __future__ import annotations

import json
import time
from typing import AsyncIterator, Optional

from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_redis.redis import client as redis_client

from service.service_harness.models.harness_entity import (
    HarnessMessage, TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED, TURN_RUNNING,
)

# ==================== 常量 ====================
EVT_CHANNEL_PREFIX = "harness:evt:"  # 事件频道前缀（每轮对话一个频道）
# 阻塞读窗口（秒）：redis-py get_message(timeout=...) 的单位就是秒
SUBSCRIBE_IDLE_S = 5.0
IDLE_DB_CHECK = 4  # 连续空读达到该次数后查 DB 收尾

# ==================== 事件类型（worker 发布侧与前端消费侧的唯一约定） ====================
EVT_TURN_STARTED = "turn.started"
EVT_TEXT_DELTA = "text.delta"
EVT_THINKING_DELTA = "thinking.delta"
EVT_TOOL_STARTED = "tool.started"
EVT_TOOL_COMPLETED = "tool.completed"
# 工具结果只发整段摘要（tool.result.completed），**不逐字推**：结果动辄几 KB，
# 跟着 token 流一起推会抢走正文的带宽，而用户看工具结果本来就是折叠后按需展开
EVT_TOOL_RESULT_DELTA = "tool.result.delta"
EVT_TOOL_RESULT_COMPLETED = "tool.result.completed"
# 一次 LLM 调用结束帧（span 级溯源）：payload 见 harness_trace.model_frame——
# spanId/iteration/modelName/input&outputTokens/durationMs + 累计 usage 快照。
# usage 是累计值，前端顶部统计条据此原地更新，不需要额外的 token 帧
EVT_MODEL_COMPLETED = "model.completed"
# 本轮定稿汇总帧（收尾时、终态帧之前发一次）：payload {"summary": 轮级 trace_summary}
EVT_TURN_USAGE = "turn.usage"
# 本轮最终输出物清单帧（present_output 工具声明的交付文件，非终态帧）：
# payload {"artifacts": [{name,path,description}]}，实时流发累积快照、前端整表替换
EVT_TURN_ARTIFACTS = "turn.artifacts"
# 本轮要用户去外部页面打开的链接清单帧（present_link 工具声明，非终态帧）：
# payload {"links": [{name,url,description}]}，实时流发累积快照、前端整表替换。
# 与 artifacts 的区别是它**只活不落地**（同 turn.nudge）：这类链接多是时效性的
# 待办（设备码/授权页刷新就失效），而且链接本身已经在正文里，所以不写消息行、
# _replay_finished_turn 也不补发——刷新回来不该在历史里再造一张会自动开窗口的卡片
EVT_TURN_LINKS = "turn.links"
# 自主性闸门（AutonomyGuard）压掉收尾、推它继续干活那一脚的提醒帧（非终态帧）：
# payload {"text", "nudge", "maxNudges", "unfinished"}——text 是塞给模型的完整
# 提醒文本（含 <system-reminder> 外壳，前端自己剔），计数供一行标题直接用。
# 只活不落地：它描述的是“这一脚是怎么被推回去的”，不属于本轮产出，既不落
# tb_harness_message 也不进 _replay_finished_turn——刷新后看到的是被推之后真的
# 多干出来的那些工具行，而不是提醒本身。
EVT_TURN_NUDGE = "turn.nudge"
# 本轮挂载的 MCP 连接只差认证那一档（USER 档未扫码/已过期）：页面据此弹现场认证。
# payload {"mcps": [{id,name,authType,expired,message}]}。与 turn.nudge 同为只活不落地
# 的提醒帧：它说的是本轮的一个待办，不是本轮产出，刷新后不该再造出一条历史提醒
EVT_TURN_MCP_AUTH = "turn.mcp_auth"
EVT_TURN_COMPLETED = "turn.completed"
EVT_TURN_FAILED = "turn.failed"
EVT_TURN_INTERRUPTED = "turn.interrupted"

TERMINAL_EVENT_TYPES = {EVT_TURN_COMPLETED, EVT_TURN_FAILED, EVT_TURN_INTERRUPTED}
# INTERRUPTING（用户已请求停止）故意不列在这里：那一行还在等 worker 收尾把已生成
# 内容写进来，提前当终态回放会给出一轮空回答。发起停止的那个页面就是靠这条流等
# 终态帧解锁下一轮发送的（其它标签页/刷新回来的订阅者同样），worker 真收尾时一定
# 发得到；worker 赶不过来（进程被杀）则由页面自己的宽限期兜住，见前端 interruptTurn
TERMINAL_DB_STATUSES = {TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED}


def channel_for(turn_id: str) -> str:
    """事件频道名：harness:evt:{turn_id}（发布端与订阅端唯一约定）。"""
    return f"{EVT_CHANNEL_PREFIX}{turn_id}"


def _event_dict(event_type: str, turn_id: str, payload: dict) -> dict:
    """拼一帧事件的完整字典（发布与回放共用，保证两边帧形状一致）。"""
    return {"type": event_type, "turnId": turn_id, "ts": int(time.time() * 1000),
            **payload}


def sse_frame(event_type: str, turn_id: str, payload: dict) -> str:
    """拼一帧 SSE 文本（订阅端 yield 给 StreamingResponse 的最终形态）。"""
    data = _event_dict(event_type, turn_id, payload)
    return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


# ==================== 发布（arq worker 进程） ====================

async def publish_turn_event(turn_id: str, event_type: str,
                             payload: Optional[dict] = None) -> None:
    """把一个事件实时投到频道（worker 每收到一个 agentscope 事件调一次）。

    失败只记日志不抛：worker 的第一职责是把对话跑完并落库，订阅方有 DB 兜底
    （终态一定收得到），中途丢几帧只是页面少几段增量。
    """
    try:
        body = json.dumps(_event_dict(event_type, turn_id, payload or {}),
                          ensure_ascii=False, default=str)
        await redis_client.client.publish(channel_for(turn_id), body)
    except Exception as e:  # noqa: BLE001
        log.warning("harness event publish failed turn={}: {}", turn_id, e)


# ==================== DB 兜底读口 ====================

async def _db_turn_row(turn_id: str) -> Optional[HarnessMessage]:
    """查这一轮的 ASSISTANT 行（状态权威行；turn_id 全局唯一）。"""
    from sqlalchemy import select

    async with mysql_client.get_session() as session:
        return (await session.execute(
            select(HarnessMessage).where(HarnessMessage.turn_id == turn_id,
                                         HarnessMessage.role == "ASSISTANT")
        )).scalar_one_or_none()


def _row_snapshot(row: HarnessMessage) -> dict:
    """在 session 关闭前把兜底需要的字段拷出来（ORM 属性离开 session 不可读）。"""
    return {"status": row.status, "content": row.content, "thinking": row.thinking,
            "tool_calls": row.tool_calls, "error": row.error, "artifacts": row.artifacts,
            "trace_summary": row.trace_summary}


async def _final_frame_from_snapshot(turn_id: str, snap: dict) -> Optional[str]:
    """DB 已是终态但频道无消息时的兜底终态帧（行还在 RUNNING 则 None）。"""
    if snap["status"] not in TERMINAL_DB_STATUSES:
        return None
    if snap["status"] == TURN_COMPLETED:
        return sse_frame(EVT_TURN_COMPLETED, turn_id,
                         {"content": snap["content"] or ""})
    if snap["status"] == TURN_INTERRUPTED:
        return sse_frame(EVT_TURN_INTERRUPTED, turn_id,
                         {"reason": snap["error"] or "本轮已中断"})
    return sse_frame(EVT_TURN_FAILED, turn_id, {"error": snap["error"] or "failed"})


# ==================== 订阅（API 进程，SSE 用） ====================

async def subscribe_turn_events(turn_id: str) -> AsyncIterator[str]:
    """订阅事件频道（跨进程 SSE 用）：SUBSCRIBE 后实时消费事件帧。

    结束条件：① 收到终态事件；② 连续空读超时且 DB 已终态（频道无消息可收，
    worker 早已收尾）。finally 必须释放专用 pubsub 连接，防止 SSE 长连接泄漏。
    """
    channel = channel_for(turn_id)
    ps = redis_client.client.pubsub()
    try:
        await ps.subscribe(channel)
        idle = 0
        while True:
            msg = await ps.get_message(ignore_subscribe_messages=True,
                                       timeout=SUBSCRIBE_IDLE_S)
            if msg is None:
                idle += 1
                # 空读兜底：轮次可能已结束（频道无消息可收）→ 查 DB 收尾
                if idle >= IDLE_DB_CHECK:
                    row = await _db_turn_row(turn_id)
                    snap = _row_snapshot(row) if row is not None else {"status": None}
                    frame = await _final_frame_from_snapshot(turn_id, snap)
                    if frame:
                        yield frame
                    if row is None or snap["status"] in TERMINAL_DB_STATUSES:
                        return
                    idle = 0
                continue
            if msg.get("type") != "message":
                continue
            raw = msg["data"]
            body = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            # 发布端发的是纯 JSON，这里补成 SSE 帧形态（与回放帧同一形状）
            yield f"data: {body}\n\n"
            try:
                ev_type = json.loads(body).get("type", "")
            except (ValueError, TypeError):
                continue
            if ev_type in TERMINAL_EVENT_TYPES:
                return
    finally:
        # 订阅者退出必须释放专用连接（与 event_pubsub 同款收尾）
        try:
            await ps.unsubscribe(channel)
        finally:
            await ps.aclose()


async def _replay_finished_turn(turn_id: str, snap: dict) -> AsyncIterator[str]:
    """把已终态的一轮补成事件流（晚订阅者补看；帧形状与实时流一致）。

    有 span 明细（本次改造之后跑的轮次）就按 ``seq`` 复现真实时序：思考按步拆、
    工具带结果与耗时、每次模型调用一行 token；没明细（改造之前的老行）退回
    「思考 → 工具轨迹 → 正文」的老口径，历史会话刷新观感不变。

    工具行一律以 ``tool_calls`` 列为底：span 只存真正执行过的那几步（present_output
    不落 span），列里多出来、span 里没有的调用补发在末尾，保证回放的工具行数
    不会少于刷新前页面已经看到的。
    """
    # 函数内 import：读明细与拼帧形状都住在 harness_trace，模块顶层拉会把两个
    # 模块的导入顺序绑死（回放侧不装 agentscope 也要能跑，harness_trace 满足这点）
    from service.service_harness.services.harness_trace import (
        load_turn_steps, model_frame, tool_result_frame,
    )

    yield sse_frame(EVT_TURN_STARTED, turn_id, {})
    steps = await load_turn_steps(turn_id)
    calls = [c for c in (snap["tool_calls"] or []) if isinstance(c, dict)]
    emitted: set = set()
    span_thinking = False
    if steps:
        usage = {"inputTokens": 0, "outputTokens": 0, "modelCalls": 0}
        for st in steps:
            if st.get("thinking"):
                span_thinking = True
                yield sse_frame(EVT_THINKING_DELTA, turn_id,
                                {"content": st["thinking"]})
            kind = st.get("kind")
            if kind == "MODEL":
                usage["inputTokens"] += int(st.get("inputTokens") or 0)
                usage["outputTokens"] += int(st.get("outputTokens") or 0)
                usage["modelCalls"] += 1
                yield sse_frame(EVT_MODEL_COMPLETED, turn_id,
                                model_frame(st, dict(usage)))
            elif kind == "TOOL":
                tool = st.get("tool") or ""
                call_id = st.get("spanId")
                emitted.add(call_id)
                yield sse_frame(EVT_TOOL_STARTED, turn_id, {"tool": tool,
                                                            "toolCallId": call_id})
                yield sse_frame(EVT_TOOL_COMPLETED, turn_id,
                                _tool_completed_payload(st, calls))
                yield sse_frame(EVT_TOOL_RESULT_COMPLETED, turn_id,
                                tool_result_frame(st))
    if snap["thinking"] and (not steps or not span_thinking):
        # 无明细（老行）或 span 里根本没采到思考（事件序异常/步数超上限）：
        # 整段前置一帧，宁可得不到「第几步想的」也不能把思考丢了
        yield sse_frame(EVT_THINKING_DELTA, turn_id, {"content": snap["thinking"]})
    for call in calls:
        if call.get("toolCallId") in emitted:
            continue
        tool = str(call.get("tool") or "")
        yield sse_frame(EVT_TOOL_STARTED, turn_id, {"tool": tool,
                                                    "toolCallId": call.get("toolCallId")})
        # purpose 只在 completed 帧里带（实时流同口径：Start 时入参还没攒完），
        # 历史回放不带就会退化成工具名标题，与刚跑完的那轮看着不一样
        completed_payload = {"tool": tool, "toolCallId": call.get("toolCallId"),
                             "arguments": call.get("arguments")}
        if call.get("purpose"):
            completed_payload["purpose"] = call.get("purpose")
        yield sse_frame(EVT_TOOL_COMPLETED, turn_id, completed_payload)
    if snap["content"]:
        yield sse_frame(EVT_TEXT_DELTA, turn_id, {"content": snap["content"]})
    # 输出物帧：正文之后、汇总帧之前（实时流同口径），只在有登记时补发
    if snap.get("artifacts"):
        yield sse_frame(EVT_TURN_ARTIFACTS, turn_id, {"artifacts": snap["artifacts"]})
    # 定稿汇总：本轮刷新后看到的统计条与实时流里 turn.usage 那一帧同一个数
    if snap.get("trace_summary"):
        yield sse_frame(EVT_TURN_USAGE, turn_id, {"summary": snap["trace_summary"]})
    frame = await _final_frame_from_snapshot(turn_id, snap)
    if frame:
        yield frame


def _tool_completed_payload(step: dict, calls: list) -> dict:
    """由 TOOL span 回推 tool.completed 帧（与老口径同形状，purpose 只活在列里）。

    purpose 优先取消息行的 ``tool_calls`` 列（实时流当时发出去的那一份），列里没有
    才退回 span 自己存的展示名——两者同一口径，但老行可能只写了其中一边。
    """
    call_id = step.get("spanId")
    payload = {"tool": step.get("tool") or "", "toolCallId": call_id,
               "arguments": step.get("arguments")}
    for call in calls:
        if call.get("toolCallId") == call_id and call.get("purpose"):
            payload["purpose"] = call.get("purpose")
            break
    else:
        if step.get("toolLabel"):
            payload["purpose"] = step["toolLabel"]
    return payload


async def stream_turn_frames(turn_id: str) -> AsyncIterator[str]:
    """给出这一轮的完整事件流（StreamingResponse 直接消费）。

    分流只看 ASSISTANT 行一个事实：
    - 已终态 → 回放（worker 那一轮已经结束，挂频道只会死等到超时）；
    - RUNNING → 实时订阅（worker 正在跑或即将跑，终态由频道或 DB 兜底送达）。
    """
    row = await _db_turn_row(turn_id)
    if row is None:
        yield sse_frame(EVT_TURN_FAILED, turn_id, {"error": "对话轮次不存在"})
        return
    snap = _row_snapshot(row)
    if snap["status"] in TERMINAL_DB_STATUSES:
        async for frame in _replay_finished_turn(turn_id, snap):
            yield frame
        return
    async for frame in subscribe_turn_events(turn_id):
        yield frame


# 说明：agentscope 事件 → 协议帧的转换（type/payload）在 worker 侧完成
# （arq_tasks/tasks/harness.py）：它本来就要累积 text/thinking/tool_calls 落库，
# 转换与累积在同一处才不会两套口径。本模块保持纯通道，不 import agentscope
# ——API 进程不装 agentscope 也能起服务、SSE 订阅也能回放已终态的轮次。
