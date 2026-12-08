# -*- coding: utf-8 -*-
"""智能体中间件：把"不许提前收敛"从提示词里的口号变成运行时机制。

本模块有两个 on_reply 中间件：
- `AutonomyGuard`：清单未走完就用纯文本收尾时，压掉本轮 ReplyEndEvent 再推一轮；
- `ToolErrorRecovery`：工具批次抛异常（ExceptionGroup / 裸 Exception）时，补 ERROR
  结果并续跑让模型自行修复，而不是让整轮 FAILED——单智能体与编排流水线共用。

agentscope 的 ReAct 循环只看一件事——本轮推理有没有产出工具调用；模型给了一段
纯文本就判 `ReplyFinishedReason.COMPLETED` 并退出（见 `_next_action` Step 3）。
小模型最常见的失效正好落在这条路径上：清单里还挂着 pending，它就宣布完成。

`AutonomyGuard` 卡在 `on_reply` 这个切面上：`_reply_impl` 已经把退出事件交出来了，
只要它**没有**穿过中间件链到达外层（外层用 `_receive_reply_end` 记这个事实），
循环就会把 `final_msg` 清空再跑一轮。于是这里在放行前做一次判定：

- 只处理 `COMPLETED`（用户中断、超过 max_iters、报错三类收尾都照原样放行）；
- 只在这轮真的**有过工具调用**之后才拦（否则"照着用户要求只回答一个问题"
  这种纯文本轮次会被硬拖着去干活）；
- 只在建了清单且仍有未完成项时拦——清单是模型自己立下的承诺，拿它当终止权
  比拿它自己的感觉当终止权可靠；
- 有预算（默认 3 次）：提醒完还是坚持收尾就放行，把差距写进结论里，
  不做无界拉扯（外层也有一道"连续两次吞事件之间必须有过进展"的 RuntimeError 兜底）。

每次纠正都同时做两件事：往 state 塞一条 HintBlock（模型看得见的提醒），并往外
发一条 `HintBlockEvent`（worker 看得见的信号）。后者由 worker 转成 `turn.nudge`
SSE 帧给前端渲染，口径见 harness_pubsub.EVT_TURN_NUDGE；除了 source 是我们这个
来源的 hint，其余 hint（比如运行时状态注入）worker 一律不发帧。

实例跟着 Agent 每轮重建（见 harness_agent.build_agent：Toolkit 与 Agent 一起重建），
所以计数器天然按"一轮对话"归零，不能做成模块级单例——那样预算会被历轮耗光。
"""

from __future__ import annotations

from typing import Any, AsyncGenerator, Callable

from agentscope.event import HintBlockEvent, ReplyEndEvent, ReplyFinishedReason
from agentscope.message import HintBlock
from agentscope.middleware import MiddlewareBase

from common.common_log.log_init import log
from service.service_harness.agent.harness_prompts import CONTINUE_NUDGE_HINT

# 视为"还没做完"的任务状态（agentscope 的 Task.state 取值）
UNFINISHED_TASK_STATES = ("pending", "in_progress")
# 注入块的 source：前端/排查时辨认这条 hint 是谁塞进来的，
# worker 侧也按它过滤"哪些 hint 值得发帧"（同一字符串，两处不另立约定）
NUDGE_SOURCE = '{"label": "System", "sublabel": "Autonomy Guard"}'
# 工具批次异常自愈提醒的注入块 source（worker 侧同样按它认帧，与闸门 hint 同口）
TOOL_RECOVERY_SOURCE = '{"label": "System", "sublabel": "Tool Recovery"}'
# 一轮内工具批次抛异常时最多让模型自愈重试几次（实例按轮重建，天然归零）
TOOL_ERROR_RECOVERIES = 5
# 自愈提醒文案：写进 HintBlockEvent.hint，worker 转成 turn.nudge 帧给用户看
TOOL_RECOVERY_HINT = "部分工具调用异常，已让智能体自行修复并重试（第 {nudge}/{max_nudges} 次）。"


class AutonomyGuard(MiddlewareBase):
    """任务清单未走完就想用纯文本收尾时，压掉本轮 ReplyEndEvent 再推它一轮。"""

    def __init__(self, max_nudges: int = 3) -> None:
        self.max_nudges = max_nudges
        self._nudges = 0

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        # 本轮是否出现过工具调用：没有任何调用的收尾按"直接回答"处理，不拦
        saw_tool_call = False
        async for item in next_handler():
            if type(item).__name__.startswith("ToolCall"):
                saw_tool_call = True
            if (
                isinstance(item, ReplyEndEvent)
                and item.finished_reason == ReplyFinishedReason.COMPLETED
                and saw_tool_call
                and self._should_nudge(agent)
            ):
                self._nudges += 1
                unfinished = self._unfinished_count(agent)
                hint = CONTINUE_NUDGE_HINT.format(
                    unfinished=unfinished,
                    nudge=self._nudges,
                    max_nudges=self.max_nudges,
                )
                block = HintBlock(source=NUDGE_SOURCE, hint=hint)
                agent.state.append_context(agent.name, [block])
                # 腾出一格迭代额度：正好在最后一步迭代上压掉 COMPLETED，下一轮
                # 直接变成 EXCEED_MAX_ITERS，外层会判成"吞事件却没进展"报错
                try:
                    agent.state.cur_iter = min(
                        agent.state.cur_iter,
                        agent.react_config.max_iters - 1,
                    )
                except (AttributeError, TypeError):  # 拿不到额度就不动，不牵连本轮
                    pass
                log.info(
                    "harness autonomy guard: turn={} agent={} nudged={}/{} unfinished={}",
                    agent.state.reply_id, agent.name, self._nudges,
                    self.max_nudges, unfinished,
                )
                # 提醒本身给模型（上面那条），这条事件给 worker → turn.nudge 帧
                yield HintBlockEvent(
                    reply_id=item.reply_id,
                    block_id=block.id,
                    source=NUDGE_SOURCE,
                    hint=hint,
                    metadata={"nudge": self._nudges,
                              "max_nudges": self.max_nudges,
                              "unfinished": unfinished},
                )
                # 关键：这一条 ReplyEndEvent 不往外发，_reply_impl 恢复后继续循环
                continue
            yield item

    def _should_nudge(self, agent: Any) -> bool:
        return (
            self._nudges < self.max_nudges
            and self._unfinished_count(agent) > 0
        )

    @staticmethod
    def _unfinished_count(agent: Any) -> int:
        """清单里未完成项数（拿不到结构时按 0 处理，绝不因钩子把轮次带崩）。"""
        try:
            tasks = agent.state.tasks_context.tasks
        except AttributeError:
            return 0
        return sum(
            1 for t in tasks if getattr(t, "state", None) in UNFINISHED_TASK_STATES
        )


def _flatten_exception(e: BaseException, depth: int = 0) -> str:
    """把异常（含 ExceptionGroup）摊平成一串可读文本，保住被框架吞掉的子异常。

    ExceptionGroup 的 str() 只给「One or more tool calls raised an exception
    (2 sub-exceptions)」这种壳，真正的子异常看不到；这里递归进 .exceptions 把
    每一条连同类型名都摊出来，顺带追 __cause__（最多 3 层防爆栈）。单智能体与
    编排流水线共用这一份（worker 侧异常落库格式化也 import 它）。
    """
    if isinstance(e, BaseExceptionGroup):
        subs = " | ".join(_flatten_exception(x, depth + 1) for x in e.exceptions)
        return f"{type(e).__name__}: {e} [{subs}]"
    cause = ""
    if isinstance(e, Exception) and e.__cause__ is not None and depth < 3:
        cause = f" <- caused by {_flatten_exception(e.__cause__, depth + 1)}"
    text = str(e).strip() or repr(e)
    return f"{type(e).__name__}: {text}{cause}"


def _write_failed_tool_results(agent, detail: str) -> int:
    """给本轮未完成的工具调用各补一条 ERROR 结果写回上下文，返回闭合条数。

    工具批次抛异常时，失败调用的结果从没写进 state（异常在保存结果前就冒出），
    模型侧等于「调用发出去了但石沉大海」。这里对齐框架 _close_unfinished_
    tool_calls 的做法，但写成 ERROR 而非 INTERRUPTED，并把摊平后的真异常文本连同
    「不是你逻辑错、请换方式重试」的提示塞进 output——随后续跑，模型 reasoning
    时读到它就知道了失败原因并自行修复。只处理末条 assistant 消息里尚未配对
    结果的 ToolCallBlock（同批调用都在这一条里）。closed==0 说明异常不是工具批次
    抛的（模型调用/配置等致命错误），交回调用方判 FAILED。
    """
    from agentscope.message import (
        ToolCallBlock, ToolCallState, ToolResultBlock, ToolResultState,
    )

    ctx = getattr(agent.state, "context", None) or []
    if not ctx:
        return 0
    last = ctx[-1]
    if getattr(last, "role", None) != "assistant" \
            or getattr(last, "name", None) != agent.name:
        return 0
    content = getattr(last, "content", None) or []
    finished = {b.id for b in content if isinstance(b, ToolResultBlock)}
    pending = [b for b in content
               if isinstance(b, ToolCallBlock) and b.id not in finished]
    if not pending:
        return 0
    note = (
        "<system-reminder>上述工具调用因运行时内部错误未能完成（非你的逻辑问题）："
        f"{detail}。请不要中断任务，换一种方式或调整参数后重试该步骤。</system-reminder>"
    )
    for call in pending:
        call.state = ToolCallState.FINISHED
        content.append(ToolResultBlock(
            id=call.id, name=call.name, output=note,
            state=ToolResultState.ERROR,
        ))
    return len(pending)


class ToolErrorRecovery(MiddlewareBase):
    """工具批次异常自愈：接住抛出、补 ERROR 结果、续跑让模型自行修复。

    并发批（_execute_concurrent_tool_calls）汇聚成 ExceptionGroup、串行批
    （_execute_sequential_tool_calls）抛裸 Exception，两者都从 _reply_impl 里冒到这一层
    （框架只透传 CancelledError，_reply 这一层不设 catch）。旧口径让整轮 FAILED、
    长任务前功尽弃；这里卡在 on_reply 切面上捕获，给未完成调用补 ERROR 结果写回
    上下文，再用 next_handler(inputs=None) 重入内层链（等价 agent.reply_stream(None)，
    从当前 state 续跑），模型 reasoning 时读到 ERROR 便自行换路子重试。预算内自愈，
    超预算 / closed==0（非工具故障的致命错误）才 re-raise 交外层。

    为什么放在中间件而不是 worker 消费循环：编排流水线（team/goal/sop）的每个成员
    都经 build_agent 装配，中间件在每个成员的 _reply 边界生效——工具异常在该成员
    内部就被接住续跑，整条流水线看到的是连续事件流，无需为流水线另写一套自愈。

    用户停止是 CancelledError（BaseException 子类，不是 Exception），不被这里吞，
    照原样透传给停止监视器。实例跟 Agent 每轮重建，计数器天然按轮归零。
    """

    def __init__(self, max_recoveries: int = TOOL_ERROR_RECOVERIES) -> None:
        self.max_recoveries = max_recoveries
        self._recoveries = 0

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Callable[..., AsyncGenerator],
    ) -> AsyncGenerator:
        # resumed=False 用原始 inputs 首跑；自愈后 resumed=True，重入内层链时把
        # inputs 覆盖成 None（从当前 state 续跑，不再喂原始用户消息）。
        resumed = False
        while True:
            try:
                gen = next_handler(inputs=None) if resumed else next_handler()
                async for item in gen:
                    yield item
                return  # 内层链自然收尾：本轮交外层判终态
            except (BaseExceptionGroup, Exception) as e:  # noqa: BLE001
                # CancelledError 是 BaseException 不是 Exception，不在这里被吞，
                # 用户停止照原样透传给停止监视器。
                detail = _flatten_exception(e)
                if self._recoveries >= self.max_recoveries:
                    log.error(
                        "harness tool errors, recovery budget exhausted: agent={} {}",
                        agent.name, detail)
                    raise
                # closed>0 才说明异常来自工具执行本身（并发/串行批都有未完成的
                # 调用）；closed==0 是模型调用/配置等致命错误，不伪装自愈，交外层。
                closed = _write_failed_tool_results(agent, detail)
                if closed == 0:
                    log.error(
                        "harness reply error, not a recoverable tool-batch "
                        "failure: agent={} {}", agent.name, detail)
                    raise
                self._recoveries += 1
                log.warning(
                    "harness tool batch error, self-repair {}/{}: agent={} "
                    "closed={} {}", self._recoveries, self.max_recoveries,
                    agent.name, closed, detail)
                hint = TOOL_RECOVERY_HINT.format(
                    nudge=self._recoveries, max_nudges=self.max_recoveries)
                # 提醒只走事件给 worker（转 turn.nudge 帧）；模型侧的失败原因已经
                # 写进上面那条 ERROR 工具结果的 output，不再往上下文塞重复 hint。
                block = HintBlock(source=TOOL_RECOVERY_SOURCE, hint=hint)
                yield HintBlockEvent(
                    reply_id=agent.state.reply_id,
                    block_id=block.id,
                    source=TOOL_RECOVERY_SOURCE,
                    hint=hint,
                    metadata={"nudge": self._recoveries,
                              "max_nudges": self.max_recoveries,
                              "unfinished": closed},
                )
                resumed = True
                # continue → 用 inputs=None 重入内层链续跑
