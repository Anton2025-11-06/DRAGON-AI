# -*- coding: utf-8 -*-
"""arq harness 编排流水线轮次（团队/目标/SOP）：run_pipeline_turn。

深度探索与单智能体走 harness.py 的 _stream_reply（单 Agent）；team/goal/sop 是多
Agent 流水线，state 恢复/持久化与事件消费都在这里，与 _stream_reply 用同一套
「事件→帧」转换口径（harness_pubsub 常量 + publish + 停止监视器），验证台前端无感。

一轮流程（run_harness_turn 判定 orch_mode∈{team,goal,sop} 后调进来）：
1. plan：orch_pipelines.plan 把 runtime_config 拓扑拆成参与者清单；
2. 逐参与者 load_mounted → 收集全部 skill_paths → attach_workspace 一次（沙箱共用）；
3. RedisStorage 里 build_pipeline_stream 恢复各 state、建各 Agent、组装流水线；
4. 消费 pipeline.reply_stream（_run_with_stop_watch 包取消）+ 收尾把各 state 写回；
5. 返回与 _stream_reply 同形状的结果 dict，交 run_harness_turn 统一 finish_turn + 终态帧。

已知边界（计划 §风险）：流水线跨轮 HITL 续答（AskUser/授权挂起后下一轮恢复）依赖
流水线实例态持久化，本实现按「每轮全新构建 + AgentState 记忆窗口连续」跑通单轮；
挂起检测覆盖全部参与者，中断收尾尽力闭合。团队模式子 Agent 各独立 state（并发）、
目标/SOP 共用 state（顺序）——语义见 orch_pipelines 模块头。
"""
from __future__ import annotations

from common.common_log.log_init import log

from service.service_harness.models.harness_entity import (
    TURN_COMPLETED, TURN_INTERRUPTED,
)
from service.service_harness.services.harness_pubsub import (
    EVT_MODEL_COMPLETED, EVT_TEXT_DELTA, EVT_THINKING_DELTA, EVT_TOOL_COMPLETED,
    EVT_TOOL_RESULT_COMPLETED, EVT_TOOL_STARTED, EVT_TURN_ARTIFACTS, EVT_TURN_USAGE,
)
from service.service_harness.services.harness_trace import (
    TraceCollector, model_frame, observed_status, persist_turn_trace,
    tool_result_frame,
)


async def run_pipeline_turn(turn_id: str, login_user: dict, snapshot: dict,
                            mode: str, cfg: dict) -> dict:
    """跑一轮多 Agent 流水线编排（team/goal/sop），返回终态结果 dict。"""
    from agentscope.app.storage import RedisStorage, SessionConfig
    from agentscope.event import (
        HintBlockEvent, ModelCallEndEvent, ModelCallStartEvent, ReplyEndEvent,
        ReplyStartEvent, TextBlockDeltaEvent, ThinkingBlockDeltaEvent,
        ToolCallDeltaEvent, ToolCallEndEvent, ToolCallStartEvent,
        ToolResultEndEvent, ToolResultStartEvent, ToolResultTextDeltaEvent,
    )
    from agentscope.message import UserMsg
    from agentscope.state import AgentState

    from arq_tasks.tasks.harness import (
        _compose_user_message, _parse_present_output_args, _publish,
        _publish_mcp_auth_frame, _publish_nudge_frame, _run_with_stop_watch,
    )
    from service.service_harness.agent import orch_pipelines
    from service.service_harness.agent.tools.mount_loader import load_mounted
    from service.service_harness.agent.tools.purpose import extract_purpose
    from service.service_harness.agent.workspace_factory import (
        attach_workspace, workspace_id_of,
    )
    from service.service_harness.services.harness_settings import storage_options

    user_id = int(snapshot["userId"])
    session_id = int(snapshot["sessionId"])
    user_key = str(user_id)

    plan_result = orch_pipelines.plan(mode, cfg, session_id)
    participants = plan_result["participants"]

    # 1) 逐参与者装配挂载（三桥 + 技能种入），收集全部 skill_paths 供 workspace 一次种入
    mounted_map: dict[str, object] = {}
    skill_paths: list = []
    for p in participants:
        bundle = await load_mounted(login_user, p["mounts"] or {},
                                    trusted=p.get("trusted"))
        mounted_map[p["id"]] = bundle
        skill_paths.extend(bundle.skill_paths or [])

    # 2) 沙箱工作区共用：一次 attach 带全部成员技能
    workspace = await attach_workspace(login_user, session_id, skill_paths=skill_paths)
    ws_id = str(getattr(workspace, "workspace_id", "") or "") or workspace_id_of(user_id)

    storage_opts = storage_options()
    if not storage_opts["password"]:
        storage_opts["password"] = None

    # 累积器（与 _stream_reply 同口径的落库素材）
    text_chunks: list[str] = []
    thinking_chunks: list[str] = []
    tool_calls_trace: list[dict] = []
    calls: dict[str, tuple[str, list[str]]] = {}
    artifacts: list[dict] = []
    interrupted = False
    # 执行链路采集：编排一轮里多个成员共用一个 collector，归属靠 ReplyStartEvent.name
    # 分拆（leader_x / member_x_i / executor_x…），兜底名只在真没收到过该事件时用
    # agent_labels：那些内部名 → 配置里的角色名，面板才显示“产品经理”而不是 member_5_2
    collector = TraceCollector(turn_id, session_id, f"{mode}_pipeline",
                              agent_labels={p["agent_name"]: p["label"]
                                            for p in participants
                                            if p.get("agent_name") and p.get("label")})
    trace_summary: dict | None = None

    built: dict = {}
    async with RedisStorage(**storage_opts) as storage:
        inputs = UserMsg(name="user", content=_compose_user_message(
            snapshot["message"], snapshot.get("attachments")))
        built = await orch_pipelines.build_pipeline_stream(
            plan_result, storage=storage, user_key=user_key, workspace=workspace,
            login_user=login_user, mounted_map=mounted_map, inputs=inputs)
        primary = built["primary"]
        stream = built["stream"]
        try:
            await _publish(turn_id, "turn.started", {})
            # 各成员挂不上、只差认证的同一个连接只提醒一次（合并口径见 helper）
            await _publish_mcp_auth_frame(turn_id, mounted_map.values())

            async def _consume_events() -> None:
                async for evt in stream:
                    if isinstance(evt, TextBlockDeltaEvent):
                        text_chunks.append(evt.delta)
                        await _publish(turn_id, EVT_TEXT_DELTA, {"content": evt.delta})
                    elif isinstance(evt, ThinkingBlockDeltaEvent):
                        thinking_chunks.append(evt.delta)
                        await _publish(turn_id, EVT_THINKING_DELTA,
                                       {"content": evt.delta})
                        collector.on_thinking_delta(evt.reply_id, evt.delta)
                    elif isinstance(evt, ToolCallStartEvent):
                        calls[evt.tool_call_id] = (evt.tool_call_name, [])
                        collector.on_tool_call_start(evt.reply_id, evt.tool_call_id,
                                                     evt.tool_call_name)
                        if evt.tool_call_name != "present_output":
                            await _publish(turn_id, EVT_TOOL_STARTED,
                                           {"tool": evt.tool_call_name,
                                            "toolCallId": evt.tool_call_id})
                    elif isinstance(evt, ToolCallDeltaEvent):
                        calls.setdefault(evt.tool_call_id, ("", []))[1].append(evt.delta)
                    elif isinstance(evt, ToolCallEndEvent):
                        name, arg_chunks = calls.pop(evt.tool_call_id, ("", []))
                        arguments = "".join(arg_chunks)
                        # purpose 先算：实时帧与 span 行里的工具展示名共用一个口径
                        purpose = extract_purpose(name, arguments)
                        collector.on_tool_call_end(evt.reply_id, evt.tool_call_id,
                                                   arguments, purpose=purpose)
                        if name == "present_output":
                            known = {a["path"] for a in artifacts}
                            for item in _parse_present_output_args(arguments):
                                if item["path"] not in known:
                                    artifacts.append(item)
                                    known.add(item["path"])
                            if artifacts:
                                await _publish(turn_id, EVT_TURN_ARTIFACTS,
                                               {"artifacts": artifacts})
                            continue
                        trace = {"tool": name, "toolCallId": evt.tool_call_id,
                                 "arguments": arguments}
                        if purpose:
                            trace["purpose"] = purpose
                        tool_calls_trace.append(trace)
                        payload = {"tool": name, "toolCallId": evt.tool_call_id,
                                   "arguments": arguments}
                        if purpose:
                            payload["purpose"] = purpose
                        await _publish(turn_id, EVT_TOOL_COMPLETED, payload)
                    elif isinstance(evt, HintBlockEvent):
                        # 闸门纠正提醒 → turn.nudge（与 _stream_reply 同一处口径，
                        # 其余来源的 hint 不发帧）
                        await _publish_nudge_frame(turn_id, evt)
                    elif isinstance(evt, ReplyStartEvent):
                        # 团队并发下各成员的 reply_id 不同，name 就是归属（不串的关键）
                        collector.on_reply_start(evt.reply_id, evt.name)
                    elif isinstance(evt, ReplyEndEvent):
                        collector.on_reply_end(evt.reply_id,
                                               getattr(evt, "finished_reason", None),
                                               getattr(evt, "error", None))
                    elif isinstance(evt, ModelCallStartEvent):
                        collector.on_model_start(evt.reply_id, evt.model_name)
                    elif isinstance(evt, ModelCallEndEvent):
                        step = collector.on_model_end(evt.reply_id, evt.input_tokens,
                                                      evt.output_tokens,
                                                      evt.cache_input_tokens,
                                                      evt.finished_reason)
                        await _publish(turn_id, EVT_MODEL_COMPLETED,
                                       model_frame(step, collector.usage()))
                    elif isinstance(evt, ToolResultStartEvent):
                        collector.on_tool_result_start(evt.tool_call_id, evt.reply_id,
                                                       evt.tool_call_name)
                    elif isinstance(evt, ToolResultTextDeltaEvent):
                        collector.on_tool_result_text_delta(evt.tool_call_id, evt.delta)
                    elif isinstance(evt, ToolResultEndEvent):
                        step = collector.on_tool_result_end(
                            evt.tool_call_id, getattr(evt, "state", None),
                            getattr(evt, "metadata", None), reply_id=evt.reply_id)
                        if step:
                            await _publish(turn_id, EVT_TOOL_RESULT_COMPLETED,
                                           tool_result_frame(step))
            interrupted = await _run_with_stop_watch(turn_id, _consume_events)
            if interrupted:
                # 用户点停止：以流水线为口发 UserInterruptEvent 闭合挂起工具调用（尽力）
                try:
                    from agentscope.event import UserInterruptEvent
                    async for _ in built["pipeline"].reply_stream(
                            UserInterruptEvent(reply_id=primary.state.reply_id)):
                        pass
                except Exception as e:  # noqa: BLE001
                    log.warning("orch pipeline interrupt close failed: turn={} {}",
                                turn_id, e)
        finally:
            if stream is not None and hasattr(stream, "aclose"):
                try:
                    await stream.aclose()
                except Exception as e:  # noqa: BLE001
                    log.warning("orch pipeline reply_stream aclose failed: turn={} {}",
                                turn_id, e)
            # 各参与者 state 一律写回（共用组已在 persist 去重）
            for agent_id_key, session_key, state in built["persist"]:
                await storage.upsert_session(
                    user_id=user_key, agent_id=agent_id_key,
                    config=SessionConfig(workspace_id=ws_id),
                    session_id=session_key, state=state)
            # 执行链路落库 + 定稿汇总帧（与 _stream_reply 同一处口径：报错/被停的
            # 半截轮次也要有链路，persist 内部已降级为 warning）
            collector.note_artifacts(len(artifacts))
            trace_summary = await persist_turn_trace(
                turn_id, session_id, collector, observed_status(interrupted))
            if trace_summary:
                await _publish(turn_id, EVT_TURN_USAGE, {"summary": trace_summary})

    if trace_summary:
        log.info("orch pipeline timing turn={} mode={} total={}ms model={}ms/{}次 "
                 "tool={}ms/{}次(失败 {}) token {}/{} agents={}",
                 turn_id, mode, trace_summary.get("durationMs"),
                 trace_summary.get("modelMs"), trace_summary.get("modelCalls"),
                 trace_summary.get("toolMs"), trace_summary.get("toolCalls"),
                 trace_summary.get("toolFailures"), trace_summary.get("inputTokens"),
                 trace_summary.get("outputTokens"),
                 [a.get("name") for a in (trace_summary.get("agents") or [])])

    # 终态判定：用户中断 > HITL 挂起（任一参与者有待答）> 完成
    if interrupted:
        return {"status": TURN_INTERRUPTED,
                "content": "".join(text_chunks) or None,
                "thinking": "".join(thinking_chunks) or None,
                "tool_calls": tool_calls_trace or None,
                "artifacts": artifacts or None,
                "trace": trace_summary,
                "error": "用户中断了本轮回复"}
    awaiting, awaiting_agent = _find_awaiting(built["agents"])
    if awaiting:
        from arq_tasks.tasks.harness import _awaiting_question, _pending_questions
        question = _awaiting_question(awaiting)
        error = f"{awaiting_agent.name} 正在等待你的答复"
        if question:
            error = f"{error}：{question}"
        return {"status": TURN_INTERRUPTED,
                "content": "".join(text_chunks) or None,
                "thinking": "".join(thinking_chunks) or None,
                "tool_calls": tool_calls_trace or None,
                "artifacts": artifacts or None,
                "trace": trace_summary,
                "error": error, "question": question,
                "pending": _pending_questions(awaiting)}
    return {"status": TURN_COMPLETED,
            "content": "".join(text_chunks) or None,
            "thinking": "".join(thinking_chunks) or None,
            "tool_calls": tool_calls_trace or None,
            "artifacts": artifacts or None,
            "trace": trace_summary,
            "error": None}


def _find_awaiting(agents: dict):
    """遍历全部参与者，取第一个有挂起待答的（team 队长停在派活、成员停在 AskUser）。"""
    for agent in agents.values():
        try:
            awaiting = agent.state.get_awaiting_tool_calls(agent.name)
        except Exception:  # noqa: BLE001
            awaiting = None
        if awaiting:
            return awaiting, agent
    return None, None
