# -*- coding: utf-8 -*-
"""arq harness 流水线：深度探索智能体一轮对话（run_harness_turn）+ worker 生命周期钩子。

一轮任务的完整链路（与 workflow 的 execute_workflow 同一个「跨进程交接只有
MySQL 那一行」模式）：
1. 状态守卫：turn 快照不存在或非 RUNNING 直接退出（幂等投递残留 / 用户已中断）；
2. 恢复 AgentState（agentscope RedisStorage：user=user_id、agent=harness_agent、
   session=会话 id——跨轮记忆窗口与 HITL 待答上下文都在这份 state 里）；
3. 组装：model_factory（模型广场授权）→ workspace_factory（attach/建沙箱）→
   harness_agent（权限策略 + Toolkit + Agent）；
4. 事件循环：reply_stream 的每个事件 publish 到 harness:evt:{turn_id}，同时
   累积 text/thinking/tool_calls（终态落库用）；消费段装在
   _run_with_stop_watch 里——用户点停止（interrupt 端点把行置 INTERRUPTING）
   即取消此刻正在 await 的那一次调用，不等下一个事件；
5. 收尾：finish_turn 终态回写 + 终态事件 + upsert state（沙箱由进程级 manager
   单例的 TTL 缓存跨轮复用，轮末不关闭；worker 退出时 stop_manager 统一 close_all）
   （OpenSandboxWorkspace 没有 pause()：沙箱靠服务端 timeout_seconds 自然暂停，
   文件系统保留，下轮 initialize 按 workspace_id reattach+resume）。

M3 HITL 恢复已落地：每轮输入前先查 state 的挂起待答（_hitl_resume_inputs
把本轮用户消息转成 ExternalExecutionResultEvent / UserConfirmResultEvent
续跑），一轮答一个挂起，多个挂起逐轮收敛；挂起收尾时把问题文本随
turn.interrupted 帧下发（question 字段）。用户中断由停止监视器取消消费段检出，
取消后用 UserInterruptEvent 闭合未完成的工具调用再收尾（demo 同款语义）。
"""
import asyncio
import logging
import os
import sys
from urllib.parse import quote_plus

from common.common_arq.queue import (
    CustomRedisSettings, PIPELINE_HARNESS, worker_health_key,
)
from common.common_constants.constant import (
    ARQ_HARNESS, ARQ_RAGFLOW, ARQ_WORKFLOW, SERVICE_HARNESS,
)
from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_nacos.config import Config
from common.common_nacos.nacos_client import nacos_client
from common.common_redis import redis

from service.service_harness.models.harness_entity import (
    TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED, TURN_INTERRUPTING, TURN_RUNNING,
)
from service.service_harness.services.harness_pubsub import (
    EVT_MODEL_COMPLETED, EVT_TEXT_DELTA, EVT_THINKING_DELTA,
    EVT_TOOL_COMPLETED, EVT_TOOL_RESULT_COMPLETED, EVT_TOOL_STARTED,
    EVT_TURN_ARTIFACTS, EVT_TURN_COMPLETED, EVT_TURN_FAILED, EVT_TURN_INTERRUPTED,
    EVT_TURN_LINKS, EVT_TURN_MCP_AUTH, EVT_TURN_NUDGE, EVT_TURN_USAGE,
    publish_turn_event,
)
from service.service_harness.services.harness_trace import (
    TraceCollector, model_frame, observed_status, persist_turn_trace,
    tool_result_frame,
)
# 帧协议说明：终态帧（turn.completed / turn.interrupted / turn.failed）在本文件
# 里只有一个出口——run_harness_turn 收尾处。reply_stream 循环内不发终态帧
# （ReplyEndEvent 的 finished_reason 可能是挂起，提前发 completed 会让前端
# 在挂起轮错误关流）
from service.service_harness.services.session_service import HarnessSessionService


async def prepare_config():
    """worker_settings_harness 模块 import 期读一次 arq 的 Redis 配置。

    优先 arq_harness 段（写 yml_harness）；data_id 未配置（get_config_content
    抛 RuntimeError）时回落 arq_workflow 段（写 yml）——与 API 侧 bootstrap.py
    的 enable_arq_harness_redis 同一套回落：两侧都不建 arq_harness data_id 也
    指向同一 Redis，不会出现「任务投了没人消费」。

    读完即 close：单例被打回未初始化，bootstrap 里再 init 一次拿服务配置
    （幂等守卫会跳过已初始化的情况，不先关就再也读不到配置）。
    """
    await nacos_client.init(
        user_name=os.environ.get("nacos_name", Config.nacos_name),
        password=os.environ.get("nacos_password", Config.nacos_password),
        server_address=os.environ.get("nacos_server_address", Config.nacos_server_address),
        service_name=SERVICE_HARNESS,
        namespace_id=os.environ.get("nacos_namespace_id", Config.nacos_namespace_id),
        log_level=logging.NOTSET,
    )
    CustomRedisSettings.yml_harness = await nacos_client.get_config_content(ARQ_HARNESS)
    await nacos_client.close()


# bootstrap 幂等标记（同一进程内只初始化一次，防止异常重启路径重复初始化）
_BOOTSTRAPPED = False


async def bootstrap(ctx: dict) -> None:
    """harness worker 进程启动钩子（每 worker 进程执行一次）。

    业务后端全部从 Nacos 的 service_harness 段读（与 API 进程同源同段）：
    MySQL（会话/消息行）、业务 Redis（事件频道 publish）；opensandbox /
    agentscope 两段经 harness_settings 装载。arq 队列自己的 Redis 已在 import
    期由 prepare_config 填好（arq_harness 段，回落逻辑见其 docstring）。
    """
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return

    # 0. 清理本 worker（hostname:pid）残留的旧健康 key（pid 复用场景兜底）
    from arq_tasks.worker_settings_harness import WorkerSettingsHarness
    try:
        await ctx["redis"].delete(worker_health_key(WorkerSettingsHarness.queue_name,
                                                    PIPELINE_HARNESS))
    except Exception as e:  # noqa: BLE001
        log.warning("clean stale harness worker health key failed: {}", e)

    # Windows 下使用 Selector 事件循环（与 uvicorn 多 worker 相同的策略）
    if sys.platform.startswith("win"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    # 1. 加载 service_harness 段（内含 mysql/redis/opensandbox/agentscope 各段）。
    # data_id 必须存在——mysql/redis 连接参数都在里面，读不到 worker 起不来
    #（部署前置：init_nacos.yaml 建 service_harness data_id，见 M3 部署配套）。
    await nacos_client.init(
        user_name=os.environ.get("nacos_name", Config.nacos_name),
        password=os.environ.get("nacos_password", Config.nacos_password),
        server_address=os.environ.get("nacos_server_address", Config.nacos_server_address),
        service_name=SERVICE_HARNESS,
        namespace_id=os.environ.get("nacos_namespace_id", Config.nacos_namespace_id),
        log_level=logging.NOTSET,
    )
    yml_config = await nacos_client.get_config_content(SERVICE_HARNESS)

    # 2. MySQL / 业务 Redis 连接池（与 service_harness API 进程同一套配置；
    #    事件频道的 publish 走业务 Redis，与 arq 队列连接是两回事）
    mysql_cfg = yml_config.get("mysql", {})
    await mysql_client.init(
        host=mysql_cfg.get("host"),
        port=int(mysql_cfg.get("port")),
        user=mysql_cfg.get("user"),
        password=quote_plus(mysql_cfg.get("password")),
        database=mysql_cfg.get("database"),
        pool_size=int(mysql_cfg.get("pool_size")),
        max_overflow=int(mysql_cfg.get("max_overflow")),
        echo=mysql_cfg.get("echo"),
    )
    redis_cfg = yml_config.get("redis", {})
    await redis.client.init(
        host=redis_cfg.get("host"),
        port=int(redis_cfg.get("port")),
        password=redis_cfg.get("password", ""),
        max_connections=redis_cfg.get("max_connections") or 200,
        db=int(redis_cfg.get("db") or 0),
    )

    # 3. opensandbox / agentscope 段装载（沙箱参数与 AgentState 存储两侧同源）
    from service.service_harness.services import harness_settings

    await harness_settings.bootstrap(yml_config)

    # 3.1 进程级 workspace manager 单例：opensandbox 段装载后建一份并进入生命周期
    # （__aenter__ 起 sweeper）。整 worker 进程只此一份，run_harness_turn 每轮经
    # workspace_factory.attach_workspace 复用其 TTL 缓存，沙箱跨轮不关闭。
    from service.service_harness.agent import workspace_factory

    await workspace_factory.start_manager()

    # 4. rag 检索后端（kb_search 桥的依赖）：ES / storage / Neo4j / rag_settings
    #    从 Nacos 的 arq_ragflow 段装载（ragflow worker 同款初始化；与 service_rag
    #    进程同源同段）。整段 try 降级：段缺失或连不上时 kb_search 工具报「后端
    #    不可用」（kb_search_tool.backend_ready 保持 False），worker 照常起——
    #    未挂知识库的轮次完全不受影响。mysql_client 幂等守卫会跳过已初始化的
    #    情况，rag 段的 mysql 配置不会覆盖 harness 段。
    try:
        from common.common_es import init_es
        from common.common_neo4j import init_neo4j
        from common.common_storage import init_storage

        harness_yml = await nacos_client.get_config_content(ARQ_HARNESS) or {}
        await init_storage(harness_yml.get("storage", {}))

        rag_yml = await nacos_client.get_config_content(ARQ_RAGFLOW) or {}
        await init_es(rag_yml.get("es"))
        await init_neo4j(rag_yml.get("neo4j"))
        from service.service_rag.services import rag_settings

        await rag_settings.bootstrap(rag_yml)
        from service.service_harness.agent.tools import kb_search_tool

        kb_search_tool.backend_ready = True
        log.info("harness kb_search backend ready (rag section loaded)")
    except Exception as e:  # noqa: BLE001
        log.warning("rag retrieval backend unavailable, kb_search degraded: {}", e)

    log.info("arq harness worker bootstrap done, queue={}",
             WorkerSettingsHarness.queue_name)
    _BOOTSTRAPPED = True


async def shutdown(ctx: dict) -> None:
    """harness worker 退出钩子：释放连接池（对未初始化单例是空操作）。"""
    try:
        from service.service_harness.agent import workspace_factory

        await workspace_factory.stop_manager()
    except Exception as e:  # noqa: BLE001
        log.warning("workspace manager stop failed: {}", e)
    try:
        from common.common_es import close_es

        await close_es()
    except Exception as e:  # noqa: BLE001
        log.warning("elasticsearch close failed: {}", e)
    try:
        from common.common_neo4j import close_neo4j

        await close_neo4j()
    except Exception as e:  # noqa: BLE001
        log.warning("neo4j close failed: {}", e)
    try:
        from common.common_storage import close_storage

        await close_storage()
    except Exception as e:  # noqa: BLE001
        log.warning("storage backend close failed: {}", e)
    await mysql_client.close()
    await redis.client.close()
    await nacos_client.close()
    log.info("arq harness worker shutdown done")


# ==================== 事件循环（累积 + 发布 + 停止取消） ====================

# 停止监视器的轮询窗（秒）：从用户点停止（interrupt 端点把行写成 INTERRUPTING）
# 到 worker 取消生效的最大延迟。代价是每轮一秒一次单列 SELECT，比旧那套
# 「事件间隙 + 节流窗」便宜得多也可靠得多：一次长工具（沙箱里跑命令、装依赖）
# 期间可以几分钟不发一个事件，事件间隙的口径在那种工具上根本不生效。
INTERRUPT_POLL_S = 1.0


async def _publish(turn_id: str, event_type: str, payload: dict) -> None:
    """publish 的薄封装（worker 内统一出口，便于以后挂埋点）。"""
    await publish_turn_event(turn_id, event_type, payload)


async def _publish_nudge_frame(turn_id: str, evt) -> bool:
    """自主性闸门 / 工具自愈的提醒事件 → turn.nudge 帧；其余 hint 事件返回 False。

    hint 事件不只闸门在发（运行时状态注入也发）：靠 source 认这条是谁塞的，
    不是这两类的是内部校准信息，不进对话流。两条流水线（单智能体 / 编排）
    共用这一处口径，免得实时帧在两处各自长出一套判定。

    本帧不落库、不进回放（理由见 harness_pubsub 的 EVT_TURN_NUDGE 注释）。
    """
    # 局部 import：harness_middlewares 带 agentscope，不能在模块顶层拉
    #（本文件 import 期只靠 common_* 与纯通道模块）
    from service.service_harness.agent.harness_middlewares import (
        NUDGE_SOURCE, TOOL_RECOVERY_SOURCE,
    )

    if getattr(evt, "source", None) not in (NUDGE_SOURCE, TOOL_RECOVERY_SOURCE):
        return False
    meta = getattr(evt, "metadata", None) or {}
    await _publish(turn_id, EVT_TURN_NUDGE, {
        "text": evt.hint if isinstance(evt.hint, str) else "",
        "nudge": meta.get("nudge"),
        "maxNudges": meta.get("max_nudges"),
        "unfinished": meta.get("unfinished"),
    })
    return True


async def _publish_mcp_auth_frame(turn_id: str, bundles) -> None:
    """本轮只差认证的 MCP 连接 → turn.mcp_auth 帧（两条流水线共用这一处判定）。

    按 mcp id 去重合并：编排里多个成员挂同一个未认证连接时，页面只需弹一个认证框。
    本帧与 turn.nudge 同为只活不落地（刷新后靠 picker 上的未认证徽章自己重画）。
    """
    merged: dict[int, dict] = {}
    for bundle in bundles or []:
        summary = getattr(bundle, "summary", None) or {}
        for item in summary.get("mcpAuthPending") or []:
            if isinstance(item, dict):
                merged[int(item.get("id") or 0)] = item
    if merged:
        await _publish(turn_id, EVT_TURN_MCP_AUTH, {"mcps": list(merged.values())})


async def _run_with_stop_watch(turn_id: str, consume, poll_s: float = INTERRUPT_POLL_S) -> bool:
    """跑消费段 consume（协程函数），同时静默盯 DB：用户下令停止就真取消它。

    返回是否按「用户中断」收尾：True=监视器下过令，False=自然跑完。

    为什么不是「消费到下一个事件时再查一次状态」：reply_stream 只在有事件时才
    回到循环体，一次工具调用（沙箱里跑命令、装依赖）期间可以几分钟不发一个
    事件，那种口径下点停止只能等它自己结束。这里把消费段装进一个可取消的子
    任务：target.cancel() 的 CancelledError 直接落进它**当时正在 await 的那一次
    调用**（读模型流式响应 / 等沙箱工具回包），当场撒手，不等下一个事件。

    一个必须说清的边界：内置工具是经沙箱内的 MCP 网关执行的，网关没有对外的
    取消口——容器里那条命令会自己跑完，我们能取消的是「我们这一侧不再等它」，
    本轮不接它的结果（state 在 finally 照常写回，未闭合的工具调用由下一轮续答）。
    """
    stop_status = None
    target = asyncio.ensure_future(consume())

    async def watch() -> None:
        nonlocal stop_status
        while not target.done():
            try:
                status = await HarnessSessionService.turn_status(turn_id)
            except Exception as e:  # noqa: BLE001  查不动就继续盯，别把本轮带崩
                log.warning("harness stop watch query failed turn={}: {}", turn_id, e)
                status = None
            # 判定口径：状态一离开 RUNNING 就是有人下了停止令（INTERRUPTING）。
            # None（行不存在/瞬时读空）不算命中，防止误停正常轮
            if status is not None and status != TURN_RUNNING:
                stop_status = status
                target.cancel()
                return
            await asyncio.sleep(poll_s)

    watcher = asyncio.ensure_future(watch())
    try:
        await target
    except asyncio.CancelledError:
        if not stop_status:
            raise
        # 监视器下过令：这次取消就是用户要的停止，吞掉它按中断收尾——外层
        # run_harness_turn 不能因为用户点了停止就把整轮判 FAILED
        log.info("harness turn cancelled by user stop: turn={} status={}",
                 turn_id, stop_status)
    finally:
        # 监视器无论如何都要收掉：自然跑完时它还睡在 poll 窗口上，留着就是
        # 每轮泄漏一个任务
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    # 消费段把取消吞掉后正常返回（agentscope 生成器吞 GeneratorExit 那种）也
    # 算已停：令是下过了，不能因为它不配合就把这一轮当自然跑完落 COMPLETED
    return bool(stop_status)


def _parse_present_output_args(arguments: str) -> list[dict]:
    """present_output 的工具入参 JSON → 干净输出物列表。

    校验复用工具侧同一个 normalize_artifacts（路径口径单一来源，实时帧与回放
    不会因两套校验对不上）。入参非法/非 JSON 时返回空列表（不炸本轮）。
    """
    import json

    from service.service_harness.agent.tools.present_output import normalize_artifacts
    try:
        data = json.loads(arguments) if arguments else {}
    except (ValueError, TypeError):
        return []
    files = data.get("files") if isinstance(data, dict) else None
    return normalize_artifacts(files)


def _parse_present_link_args(arguments: str) -> list[dict]:
    """present_link 的工具入参 JSON → 干净的待打开链接列表。

    与上面同一纪律：协议白名单只住在 normalize_links 里一份，工具回执与发帧不会
    两套口径。入参非法/非 JSON 时返回空列表（不炸本轮）。
    """
    import json

    from service.service_harness.agent.tools.present_output import normalize_links
    try:
        data = json.loads(arguments) if arguments else {}
    except (ValueError, TypeError):
        return []
    links = data.get("links") if isinstance(data, dict) else None
    return normalize_links(links)


# 收尾登记类工具：它们不作为用户可见的工具行进对话（产物各走自己的帧），
# 也不写 tool_calls_trace；单智能体与编排流水线共用这一份名单，别再写两处字串
PRESENT_TOOLS = frozenset({"present_output", "present_link"})


async def _handle_present_call(turn_id: str, name: str, arguments: str,
                               artifacts: list, links: list) -> bool:
    """present_* 登记工具的统一处理：并入累积清单 + 发累积快照帧。

    返回 True 表示这次调用是登记类工具，调用方据此跳过 tool.completed 帧与
    tool_calls_trace。两个 worker（单智能体 / 编排流水线）共用一份，不然帧形状、
    去重口径很容易一边改了另一边没改。artifacts / links 原地改（两个累积列表由
    调用方持有）。

    两份清单的发帧口径不一样是有意的：artifacts 随 ASSISTANT 行落库、刷新后靠回放
    补回，links 只活不落地（见 EVT_TURN_LINKS 注释）。
    """
    if name == "present_output":
        known = {a["path"] for a in artifacts}
        for item in _parse_present_output_args(arguments):
            if item["path"] not in known:
                artifacts.append(item)
                known.add(item["path"])
        if artifacts:
            await _publish(turn_id, EVT_TURN_ARTIFACTS, {"artifacts": artifacts})
        return True
    if name == "present_link":
        known = {a["url"] for a in links}
        for item in _parse_present_link_args(arguments):
            if item["url"] not in known:
                links.append(item)
                known.add(item["url"])
        if links:
            await _publish(turn_id, EVT_TURN_LINKS, {"links": links})
        return True
    return False


# ==================== HITL 挂起恢复（demo drain_hitl 的跨轮版） ====================

# 授权确认挂起的「允许」判定词：英文按整词、中文按子串（BYPASS 权限模式下
# 不会出现授权挂起，这里为将来切 DEFAULT 模式留完整链路）
_CONFIRM_TOKENS = {"y", "yes", "ok", "allow", "confirm", "agree", "go", "continue"}
_CONFIRM_WORDS = ("是", "好", "对", "行", "允许", "同意", "确认", "可以", "继续", "执行")


def _is_confirm_reply(message: str) -> bool:
    """判断用户答复是否视为「允许执行」（授权确认挂起的意图解析）。"""
    lowered = (message or "").strip().lower()
    if not lowered:
        return False
    if set(lowered.split()) & _CONFIRM_TOKENS:
        return True
    return any(word in lowered for word in _CONFIRM_WORDS)


def _build_ask_user_metadata(tool_call, message: str) -> dict:
    """AskUser 回灌结果按 AskUserMetadata schema 组装 metadata。

    tool.check_external_result 会用 jsonschema 校验 metadata：顶层 required
    ["answers"]，每条 answer required ["question"]，可带 selected（标签数组）
    与 other（自由文本）。原来写死 metadata={} 会直接被挡下报
    "'answers' is a required property"。非 AskUser 的外部执行工具没有这条
    schema 约束，沿用空 metadata（维持原行为）。

    答案来源二选一：
    1. message 是 {"answers": [...]} 的 JSON（前端结构化答题口），直接采用；
    2. 否则把整条消息作为每个待答问题的 other 兜底，兼容纯文本回复。
    """
    import json

    from agentscope.tool import AskUser

    if tool_call.name != AskUser.name:
        return {}

    questions: list = []
    try:
        questions = json.loads(tool_call.input or "{}").get("questions") or []
    except (ValueError, TypeError, AttributeError):
        questions = []

    structured = None
    try:
        parsed = json.loads(message) if message else None
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("answers"), list):
        structured = parsed["answers"]

    answers: list = []
    if structured is not None:
        for item in structured:
            if not isinstance(item, dict):
                continue
            selected = item.get("selected")
            if not isinstance(selected, list):
                selected = [str(selected)] if selected not in (None, "") else []
            other = item.get("other")
            answers.append({
                "question": str(item.get("question") or ""),
                "selected": [str(s) for s in selected],
                "other": other if isinstance(other, str) and other else None,
            })
    else:
        for q in questions:
            q_text = str((q or {}).get("question") or "")
            if not q_text:
                continue
            answers.append({
                "question": q_text, "selected": [], "other": message or None,
            })

    if not answers:
        # 一个问题都没解析出来：给一条兜底，既满足 required 又不丢用户文本
        answers = [{"question": _awaiting_question([tool_call]),
                    "selected": [], "other": message or None}]
    return {"answers": answers}


def _render_answers(answers):
    """把 AskUser 的结构化答案渲染成模型可读文本（每题一行：问题：选项 / 补充）。

    output 是 ToolResultBlock 里给模型读的那一半，不能把 answers 的 JSON 原文
    直接喂给模型；非结构化（纯文本）回复时这里返回空串，调用方回落到原消息。
    """
    lines = []
    for a in answers or []:
        picked = "、".join(a.get("selected") or [])
        other = str(a.get("other") or "")
        val = " / ".join(x for x in (picked, other) if x)
        lines.append(f"{a.get('question', '')}：{val or '（未作答）'}")
    return "\n".join(lines)


def _hitl_resume_inputs(agent, message: str):
    """上轮挂起的 HITL 待答 → 本轮用户消息转成的恢复事件（无挂起返回 None）。

    demo 的 drain_hitl 在同一进程里 input() 逐个交互；worker 场景用户的答
    复由下一轮 POST /chat 带来——一条消息处理第一个挂起：SUBMITTED 态
    （AskUser / 外部执行）把消息整体回灌为执行结果，待授权态按消息意图
    给确认结果。答完由 reply_stream 继续驱动；若又挂起（还有多个待答）
    则本轮再次挂起，下轮继续收敛。
    """
    from agentscope.event import (
        ConfirmResult, ExternalExecutionResultEvent, UserConfirmResultEvent,
    )
    from agentscope.message import ToolCallState, ToolResultBlock, ToolResultState

    awaiting = agent.state.get_awaiting_tool_calls(agent.name)
    if not awaiting:
        return None
    tool_call = awaiting[0]
    if getattr(tool_call, "state", None) == ToolCallState.SUBMITTED:
        # AskUser / 外部工具在等执行结果：用户本轮消息整体即答案。
        # metadata 走 AskUserMetadata schema，output 是给模型读的人类文本：
        # 结构化答题时渲染成「问题：选项 / 补充」，别把 answers JSON 原文喂模型。
        metadata = _build_ask_user_metadata(tool_call, message)
        readable = _render_answers(metadata.get("answers"))
        return ExternalExecutionResultEvent(
            reply_id=agent.state.reply_id,
            execution_results=[ToolResultBlock(
                id=tool_call.id,
                name=tool_call.name,
                output=readable or message or "（用户未作答）",
                state=ToolResultState.SUCCESS,
                metadata=metadata,
            )],
        )
    return UserConfirmResultEvent(
        reply_id=agent.state.reply_id,
        confirm_results=[ConfirmResult(
            confirmed=_is_confirm_reply(message),
            tool_call=tool_call,
            rules=None,
        )],
    )


def _awaiting_question(awaiting: list) -> str:
    """把挂起的待答调用还原成问题文本（挂起提示与前端 question 字段共用）。

    AskUser 的入参是 {questions: [{question, options, ...}]} JSON 字符串；
    非 AskUser 挂起或入参不合法时回退到「工具名 + 入参截断」占位。
    """
    import json

    from agentscope.tool import AskUser

    tool_call = awaiting[0]
    raw = getattr(tool_call, "input", None) or "{}"
    if tool_call.name == AskUser.name:
        try:
            questions = json.loads(raw).get("questions") or []
            lines = [str(q.get("question") or "") for q in questions]
            lines = [line for line in lines if line]
            if lines:
                return "\n".join(lines)
        except (ValueError, TypeError, AttributeError):
            pass
    snippet = raw.strip()[:200]
    return f"{tool_call.name}({snippet})" if snippet else tool_call.name


def _pending_questions(awaiting: list) -> list[dict]:
    """AskUser 挂起 → 结构化待答问题（供前端渲染可填写选项列表）。

    AskUser 入参是 {questions:[{question, options:[{label,description}],
    multiSelect}]} JSON；每项折成 {question, options:[{label,description}],
    multiSelect} 带出。非 AskUser 挂起（授权确认）或入参不合法时返回
    []（前端退回纯文本回复）。
    """
    import json

    from agentscope.tool import AskUser

    tool_call = awaiting[0]
    if tool_call.name != AskUser.name:
        return []
    raw = getattr(tool_call, "input", None) or "{}"
    try:
        questions = json.loads(raw).get("questions") or []
    except (ValueError, TypeError, AttributeError):
        return []
    out: list[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        q_text = str(q.get("question") or "")
        if not q_text:
            continue
        opts: list[dict] = []
        for o in (q.get("options") or []):
            if not isinstance(o, dict):
                continue
            label = str(o.get("label") or "")
            if not label:
                continue
            opts.append({"label": label,
                         "description": str(o.get("description") or "")})
        # multiSelect 兼容大小写两种写法（模型传 multiSelect、AskUserParams 存 multiselect）
        multi = q.get("multiSelect")
        if multi is None:
            multi = q.get("multiselect")
        out.append({"question": q_text, "options": opts,
                    "multiSelect": bool(multi)})
    return out


def _compose_user_message(message: str, attachments: list) -> str:
    """把附件引用拼进给模型的正文：告知工作区路径，让模型用自带工具自行读取解析。

    后端不做预解析（模型会自己想办法读 pdf/docx/xlsx 等各种格式）：这里只
    在用户正文后面追一段“工作区里有这些文件 + 绝对路径 + 用什么工具读”的提示。
    无附件时原样返回正文（不添噪声）。
    """
    text = message or ""
    files = [a for a in (attachments or [])
             if isinstance(a, dict) and str(a.get("path") or "").strip()]
    if not files:
        return text
    lines = []
    for a in files:
        name = str(a.get("name") or a["path"]).strip()
        lines.append(f"- {name}（路径：{str(a['path']).strip()}）")
    block = "\n".join(lines)
    header = ("[用户上传了以下附件文件，已存放在沙箱工作区，"
              "请用 Read/Glob/Grep/Bash 等工具自行读取并解析其内容]")
    return f"{text}\n\n{header}\n{block}" if text else f"{header}\n{block}"


# 工具批次异常的自愈续跑已下沉到 on_reply 中间件 ToolErrorRecovery（见
# service_harness/agent/harness_middlewares.py）：单智能体与编排流水线成员都经
# build_agent 装配，异常在每个成员的 _reply 边界被接住并续跑，worker 消费循环
# 看到的是一条连续事件流——不再在这里各自写一套 catch/补结果/reply_stream(None)。
# 异常落库格式化用的 _flatten_exception 也从中间件 import（见 run_harness_turn）。


async def _stream_reply(turn_id: str, login_user: dict, snapshot: dict,
                        model, workspace, mounted, *,
                        agent_id: str = None, system_prompt: str = None,
                        agent_name: str = None, agent_label: str = None,
                        max_iters: int = 500) -> dict:
    """恢复 state → 组装 Agent → 跑一轮 reply_stream，返回累积结果。

    返回 dict：{status, content, thinking, tool_calls, error}——终态判定在
    _status_of；state 持久化在 finally（无论成败都要把记忆窗口写回 Redis，
    否则失败一轮就把之前的对话记忆丢了）。

    编排参数（缺省即深度探索原口径，行为不变）：
    - agent_id：RedisStorage 的 agent 级键。缺省 harness_agent；编排单智能体传
      f"orch_single_{config_id}"（不同配置在同一会话里 state 键隔离、不串味）；
    - system_prompt / agent_name / max_iters：透传参数化 build_agent；
    - agent_label：只给链路面板看的展示名（智能体自定义名）。``agent_name`` 是
      agentscope 的参与者标识与 Redis 键，不能拿展示名替，两者各存一列。
    """
    # 事件转换与累积都在 worker 完成（harness_pubsub 保持纯通道，不 import
    # agentscope——API 进程不装 agentscope 也能起服务）
    from agentscope.event import (
        HintBlockEvent, ModelCallEndEvent, ModelCallStartEvent, ReplyEndEvent,
        ReplyStartEvent, TextBlockDeltaEvent, ThinkingBlockDeltaEvent,
        ToolCallDeltaEvent, ToolCallEndEvent, ToolCallStartEvent,
        ToolResultEndEvent, ToolResultStartEvent, ToolResultTextDeltaEvent,
    )
    from agentscope.message import UserMsg
    from agentscope.state import AgentState
    from agentscope.app.storage import RedisStorage, SessionConfig

    from service.service_harness.agent.harness_agent import (
        AGENT_ID, AGENT_LABEL, AGENT_NAME, build_agent,
    )
    from service.service_harness.agent.tools.purpose import extract_purpose
    from service.service_harness.agent.workspace_factory import workspace_id_of
    from service.service_harness.services.harness_settings import storage_options

    agent_id = agent_id or AGENT_ID
    agent_name = agent_name or AGENT_NAME
    # 深度探索没有编排配置可取名（single 由调用方传 agent_label），用模块级中文名兜底
    agent_label = agent_label or (AGENT_LABEL if agent_name == AGENT_NAME else None)

    user_id = int(snapshot["userId"])
    session_id = int(snapshot["sessionId"])
    # RedisStorage 三级键（user/agent/session）一律字符串化：平台 id 是 int，
    # agentscope 的键拼接按 str 处理，两轮之间类型不一致会拆成两个会话
    user_key, session_key = str(user_id), str(session_id)
    # 会话绑定的 workspace_id 用 manager 分配的那个（attach_workspace 内 assign_workspace_id
    # 产出、get_workspace 回填到 workspace 对象），不再是旧的 harness-{user_id} 手工约定；
    # 取不到才回落到 workspace_id_of 兜底（不应发生，仅避免写空 workspace_id）。
    ws_id = str(getattr(workspace, "workspace_id", "") or "") or workspace_id_of(user_id)

    storage_opts = storage_options()
    if not storage_opts["password"]:
        # redis-py 对空串会发 AUTH（无密码的 Redis 会报错），None 才是不鉴权
        storage_opts["password"] = None

    # 累积器（终态落库的素材）
    text_chunks: list[str] = []
    thinking_chunks: list[str] = []
    tool_calls_trace: list[dict] = []
    # tool_call_id -> (工具名, 入参片段)；End 事件只有 id，入参全靠 Delta 累积
    calls: dict[str, tuple[str, list[str]]] = {}
    # present_output 登记的最终输出物累积 [{name,path,description}]（按 path 去重）
    artifacts: list[dict] = []
    # present_link 登记的待打开链接累积 [{name,url,description}]（按 url 去重）：
    # 只发帧不落库，所以不进下面那个 finish_turn 的结果 dict
    links: list[dict] = []
    interrupted = False
    # 执行链路采集（span 明细 + 轮级汇总）：与事件消费同一处喂，不管本轮是完成、
    # 报错还是被点停止，finally 里都能把已经走过的那半截链路落库
    collector = TraceCollector(turn_id, session_id, agent_name,
                               default_agent_label=agent_label)
    trace_summary: dict | None = None

    async with RedisStorage(**storage_opts) as storage:
        record = await storage.get_session(user_id=user_key, agent_id=agent_id,
                                           session_id=session_key)
        state = record.state if record else AgentState()
        agent = await build_agent(state, workspace, model,
                                  mounted_tools=mounted.tools,
                                  mount_summary=mounted.summary,
                                  system_prompt=system_prompt,
                                  agent_name=agent_name,
                                  max_iters=max_iters)
        stream = None  # reply_stream 生成器引用：收尾显式 aclose，见 finally
        try:
            await _publish(turn_id, "turn.started", {})
            # 挂载阶段就只差认证的连接立刻推一帧：模型跑完整轮才发现（或者根本不发现）
            # 对用户太晚，页面得当场给一个「去认证」的入口
            await _publish_mcp_auth_frame(turn_id, [mounted])
            # M3 HITL 恢复：上轮挂起的待答（AskUser / 授权确认）由本轮用户
            # 消息续答（demo drain_hitl 的跨轮版，一轮答一个挂起）；无挂起才
            # 走正常 UserMsg。注意：续答分支必须用原始消息（可能是 answers 的
            # JSON，被附件提示拼进去会破坏 _build_ask_user_metadata 的 JSON 解析）。
            inputs = _hitl_resume_inputs(agent, snapshot["message"])
            if inputs is None:
                # 正常轮：把已上传沙箱工作区的附件路径注入正文，让模型自行读取解析
                user_text = _compose_user_message(
                    snapshot["message"], snapshot.get("attachments"))
                inputs = UserMsg(name="user", content=user_text)
            stream = agent.reply_stream(inputs)

            async def _consume_events() -> None:
                """消费本轮 reply_stream：转帧发布 + 累积落库素材。

                工具批次异常的自愈续跑已下沉到 on_reply 中间件 ToolErrorRecovery
                （见 harness_middlewares）：异常在智能体内部被接住并续跑，这里看到的
                是一条连续事件流；只有真正致命/超预算的错误才会冒到外层判 FAILED。
                停止不在这里查——外层 _run_with_stop_watch 会直接取消本协程此刻正在
                await 的那一次调用，长工具期间一个事件都不发也停得下来。
                """
                async for evt in stream:
                    if isinstance(evt, TextBlockDeltaEvent):
                        text_chunks.append(evt.delta)
                        await _publish(turn_id, EVT_TEXT_DELTA, {"content": evt.delta})
                    elif isinstance(evt, ThinkingBlockDeltaEvent):
                        thinking_chunks.append(evt.delta)
                        await _publish(turn_id, EVT_THINKING_DELTA,
                                       {"content": evt.delta})
                        # 按步拆一份思考：整段在 message.thinking，这里还原的是
                        # 「第 N 次模型调用期间想了什么」
                        collector.on_thinking_delta(evt.reply_id, evt.delta)
                    elif isinstance(evt, ToolCallStartEvent):
                        calls[evt.tool_call_id] = (evt.tool_call_name, [])
                        # present_output 也喂给采集器（占一个 seq 保轮内序号连续），
                        # 落库时才把它排除（见 harness_trace.EXCLUDED_SPAN_TOOLS）
                        collector.on_tool_call_start(evt.reply_id, evt.tool_call_id,
                                                     evt.tool_call_name)
                        # present_* 是收尾登记工具，不作为用户可见的工具行进对话
                        #（它们的产物走下面的 turn.artifacts / turn.links 帧），故不发
                        # tool.started；仍需登记进 calls 以便 End 取到工具名与累积入参
                        if evt.tool_call_name not in PRESENT_TOOLS:
                            await _publish(turn_id, EVT_TOOL_STARTED,
                                           {"tool": evt.tool_call_name,
                                            "toolCallId": evt.tool_call_id})
                    elif isinstance(evt, ToolCallDeltaEvent):
                        calls.setdefault(evt.tool_call_id, ("", []))[1].append(evt.delta)
                    elif isinstance(evt, ToolCallEndEvent):
                        name, arg_chunks = calls.pop(evt.tool_call_id, ("", []))
                        arguments = "".join(arg_chunks)
                        # 工具入参里的 purpose（模型每轮被提示词要求填写）就是这次
                        # 调用给用户看的一句话说明；发帧与落库同一个口径，回放才不
                        # 会跟实时流对不上。取不到时前端按入参派生标签兜住。
                        purpose = extract_purpose(name, arguments)
                        collector.on_tool_call_end(evt.reply_id, evt.tool_call_id,
                                                   arguments, purpose=purpose)
                        if await _handle_present_call(turn_id, name, arguments,
                                                      artifacts, links):
                            # 登记类工具：不进 tool_calls_trace、不发 tool.completed，
                            # 改按 path/url 去重并入各自清单，发累积快照帧（前端整表替换）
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
                        # 自主性闸门推它继续干活 → turn.nudge（前端可见的一行提醒）；
                        # 其余来源的 hint（运行时状态注入）在这一步直接落空
                        await _publish_nudge_frame(turn_id, evt)
                    elif isinstance(evt, ReplyStartEvent):
                        # 编排一轮里多个成员，ReplyStartEvent.name 就是这一步的归属
                        collector.on_reply_start(evt.reply_id, evt.name)
                    elif isinstance(evt, ReplyEndEvent):
                        # 只收链路、不发终态帧（终态帧唯一出口见模块头说明）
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
                        # 工具真正开跑的那一刻（入参流式那一段算在 MODEL span 里）
                        collector.on_tool_result_start(evt.tool_call_id, evt.reply_id,
                                                       evt.tool_call_name)
                    elif isinstance(evt, ToolResultTextDeltaEvent):
                        # 结果只攒不发帧（不逐字推，见 EVT_TOOL_RESULT_DELTA 注释）
                        collector.on_tool_result_text_delta(evt.tool_call_id, evt.delta)
                    elif isinstance(evt, ToolResultEndEvent):
                        # metadata 里带 kb_search 的结构化命中，检索引用就来自这里
                        step = collector.on_tool_result_end(
                            evt.tool_call_id, getattr(evt, "state", None),
                            getattr(evt, "metadata", None), reply_id=evt.reply_id)
                        if step:
                            await _publish(turn_id, EVT_TOOL_RESULT_COMPLETED,
                                           tool_result_frame(step))
            # 未识别的事件（DataBlock* / ExceedMaxIters 等）在这里自然落空：帧协议
            # 只发前端认得的那几类，老页面遇到新增帧也走 default 忽略

            # 真取消：用户点了停止即打断正在跑的那次模型/工具调用，不等下一个
            # 事件间隙。被取消时 state 里可能留着未闭合的工具调用——下面闭合它
            interrupted = await _run_with_stop_watch(turn_id, _consume_events)
            if interrupted:
                # 用户已明确要停：用 UserInterruptEvent 闭合 state 里未完成的
                # 工具调用（demo 的 InterruptReply 分支同款），闭合过程不再发
                # 帧；state 在 finally 照常写回。闭合失败只降级为未闭合，下轮
                # _hitl_resume_inputs 会遇到挂起、由用户消息续答兜底。
                try:
                    from agentscope.event import UserInterruptEvent
                    async for _ in agent.reply_stream(
                            UserInterruptEvent(reply_id=agent.state.reply_id)):
                        pass
                except Exception as e:  # noqa: BLE001
                    log.warning("harness interrupt close failed: turn={} {}",
                                turn_id, e)
        finally:
            # 显式关闭 reply_stream 生成器：break/return 退出 async for 时它仍
            # 挂起，交给 GC 收尾会派生一个 athrow(GeneratorExit) 的孤儿 task，
            # 其 ReadError/GeneratorExit 无人回收（日志里的 "Task exception was
            # never retrieved / async generator ignored GeneratorExit"）。这里
            # 自己收：取消语义透传，其余（含沙箱断流 ReadError、agentscope
            # 生成器吞掉 GeneratorExit 的 RuntimeError）降级记 warning。
            if stream is not None and hasattr(stream, "aclose"):
                try:
                    await stream.aclose()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.warning("harness reply_stream aclose failed: turn={} {}",
                                turn_id, e)
            # state 永远写回：记忆窗口 / HITL 待答上下文 / 任务清单都在里面，
            # 失败一轮不能把之前的对话记忆丢掉（与 demo 主循环同款 finally）
            await storage.upsert_session(
                user_id=user_key, agent_id=agent_id,
                config=SessionConfig(workspace_id=ws_id),
                session_id=session_key, state=agent.state)
            # 执行链路落库 + 定稿汇总帧：与 upsert_session 同层、不挂 finish_turn 的
            # 参数通道——本轮无论是完成、报错还是被点停止，都要有已走过的那段链路可看
            #（persist 内部已 try/except 降级为 warning，不会把对话带崩）
            collector.note_artifacts(len(artifacts))
            trace_summary = await persist_turn_trace(
                turn_id, session_id, collector, observed_status(interrupted))
            if trace_summary:
                await _publish(turn_id, EVT_TURN_USAGE, {"summary": trace_summary})

    if trace_summary:
        # 分段耗时：一轮慢在模型还是慢在工具，看这一行就能分掉一半问题
        log.info("harness turn timing turn={} total={}ms model={}ms/{}次 tool={}ms/{}次"
                 "(失败 {}) token {}/{} retrieval={} status={}",
                 turn_id, trace_summary.get("durationMs"), trace_summary.get("modelMs"),
                 trace_summary.get("modelCalls"), trace_summary.get("toolMs"),
                 trace_summary.get("toolCalls"), trace_summary.get("toolFailures"),
                 trace_summary.get("inputTokens"), trace_summary.get("outputTokens"),
                 (trace_summary.get("retrieval") or {}).get("hits"),
                 trace_summary.get("status"))

    # 终态判定顺序：用户中断 > HITL 挂起 > 完成
    if interrupted:
        return {"status": TURN_INTERRUPTED,
                "content": "".join(text_chunks) or None,
                "thinking": "".join(thinking_chunks) or None,
                "tool_calls": tool_calls_trace or None,
                "artifacts": artifacts or None,
                "trace": trace_summary,
                "error": "用户中断了本轮回复"}
    awaiting = agent.state.get_awaiting_tool_calls(agent.name)
    if awaiting:
        # AskUser / 授权确认在等答复：state 已带待答上下文进 Redis，下一轮
        # 用户消息经 _hitl_resume_inputs 续答；问题文本随帧与落库行带出，
        # 前端挂起提示优先显示 question（计划帧协议 turn.interrupted 的口径）
        question = _awaiting_question(awaiting)
        pending = _pending_questions(awaiting)
        error = "智能体正在等待你的答复"
        if question:
            error = f"{error}：{question}"
        return {"status": TURN_INTERRUPTED,
                "content": "".join(text_chunks) or None,
                "thinking": "".join(thinking_chunks) or None,
                "tool_calls": tool_calls_trace or None,
                "artifacts": artifacts or None,
                "trace": trace_summary,
                "error": error,
                "question": question,
                "pending": pending}
    return {"status": TURN_COMPLETED,
            "content": "".join(text_chunks) or None,
            "thinking": "".join(thinking_chunks) or None,
            "tool_calls": tool_calls_trace or None,
            "artifacts": artifacts or None,
            "trace": trace_summary,
            "error": None}


async def run_harness_turn(ctx: dict, turn_id: str, login_user: dict) -> None:
    """执行一轮深度探索对话（POST /chat 投递的唯一任务入口）。

    turn 行已在 API 进程创建（ASSISTANT 行 RUNNING），这里恢复运行时、组装
    本轮挂载的平台能力、驱动 reply_stream、终态回写；login_user 是投递时
    带的 JWT 载荷 dict（无 token 明文），worker 侧凭它做挂载
    ACL（mount_loader 按 use 口径与 picker 同源校验）；模型已按 model_id 在可选
    清单接口收口授权，本轮不再回查。

    沙箱 workspace 用进程级 manager 单例（worker bootstrap 起、shutdown 释放）：
    每轮经 attach_workspace 复用同一份 manager 的 TTL 缓存，轮末不关闭沙箱，
    跨轮命中同一只 workspace，到期由 sweeper 自动逐出。
    """
    snapshot = await HarnessSessionService.turn_snapshot(turn_id)
    if snapshot is None or snapshot["status"] != TURN_RUNNING:
        if snapshot is not None and snapshot["status"] == TURN_INTERRUPTING:
            # 停止赶在本任务被消费之前到达：行停在 INTERRUPTING，而发起停止的那个
            # 页面正是靠在等这一轮的终态帧才解锁发送口（其他标签页的订阅者靠
            # DB 兜底）。没人收尾它就会永远卡在 INTERRUPTING：这里一行内容都没
            # 生成，就地收尾成 INTERRUPTED 并补发终态帧。
            reason = "用户中断了本轮回复"
            log.info("harness turn interrupted before consume: turn={}", turn_id)
            await HarnessSessionService.finish_turn(turn_id, TURN_INTERRUPTED,
                                                    error=reason)
            await _publish(turn_id, EVT_TURN_INTERRUPTED, {"reason": reason})
            return
        # 幂等投递残留 / 已终态：行上不是 RUNNING 就不跑
        log.warning("harness turn skipped: turn={} status={}",
                    turn_id, snapshot["status"] if snapshot else "missing")
        return

    try:
        from service.service_harness.agent.model_factory import build_model
        from service.service_harness.agent.tools.mount_loader import load_mounted
        from service.service_harness.agent.workspace_factory import attach_workspace

        orch_mode = snapshot.get("orchMode") or "single"
        config_id = int(snapshot.get("orchConfigId") or 0)
        # 编排分派：深度探索（config_id=0）与 single 编排走单 Agent 路径（_stream_reply）；
        # team/goal/sop 是多 Agent 流水线，交 run_pipeline_turn（orch_pipelines 构建器）。
        if config_id and orch_mode in ("team", "goal", "sop"):
            from service.service_harness.services.orch_runtime import (
                apply_model_override, merge_extra_mounts, runtime_config,
                stamp_config_trusted,
            )
            from arq_tasks.tasks.harness_pipeline import run_pipeline_turn
            cfg = await runtime_config(orch_mode, config_id)
            if cfg is None:
                raise ValueError("编排配置不存在或已删除")
            # 先标出各角色自带挂载（免调用方权限过滤），再并页面本轮勾选的四类能力：
            # 页面另勾的只进 mounts 不进 trusted，仍按调用方权限过滤
            stamp_config_trusted(cfg, orch_mode)
            # 页面本轮额外勾选的四类能力：并给该模式里「真正执行的那几个角色」
            # （团队=队长、目标=执行者+检查者、SOP=第一个节点的执行者+检查者）
            merge_extra_mounts(cfg, orch_mode, snapshot.get("mounts"))
            # 页面本轮又手动选了模型：同样只覆盖那几个角色的自带模型
            apply_model_override(cfg, orch_mode, int(snapshot.get("modelId") or 0))
            result = await run_pipeline_turn(turn_id, login_user, snapshot,
                                             orch_mode, cfg)
            _model_name = None
        else:
            run_kwargs = {}
            mounts = snapshot.get("mounts") or {}
            # 编排配置自带的挂载：调用方过了准入即免检（深度探索无自带，空集）
            trusted_mounts: dict = {}
            model_id = int(snapshot["modelId"] or 0)
            if config_id and orch_mode == "single":
                from service.service_harness.services.orch_agent_service import (
                    OrchAgentService,
                )
                from service.service_harness.services.orch_runtime import merge_mounts
                cfg = await OrchAgentService.runtime_config(config_id)
                if cfg is None:
                    raise ValueError("编排智能体配置不存在或已删除")
                own_mounts = cfg.get("mounts") or {}
                # 页面本轮勾选的四类能力并给这个单智能体
                mounts = merge_mounts(own_mounts, snapshot.get("mounts"))
                # 智能体自带的挂载免调用方权限过滤，页面另勾的仍过滤
                trusted_mounts = own_mounts
                # 模型：页面手动选了就用它（覆盖），没选就用智能体自带的
                model_id = model_id or int(own_mounts.get("modelId") or 0)
                if not model_id:
                    raise ValueError(
                        "该单智能体未配置模型：请在本页选择模型，或到单智能体页面配好模型")
                run_kwargs = {
                    "agent_id": f"orch_single_{config_id}",
                    "system_prompt": cfg.get("system_prompt"),
                    "agent_name": cfg.get("agent_name"),
                    # 链路面板显示智能体自定义名，不显示 orch_agent_1
                    "agent_label": cfg.get("agent_label"),
                }

            model, _model_name = await build_model(model_id)
            # 挂载组装（三桥 + 技能种入）在 workspace 之前：技能解压目录要作为
            # skill_paths 传给 workspace（种入沙箱在 initialize 期完成）
            mounted = await load_mounted(login_user, mounts, trusted=trusted_mounts)
            workspace = await attach_workspace(login_user, snapshot["sessionId"],
                                               skill_paths=mounted.skill_paths)
            result = await _stream_reply(turn_id, login_user, snapshot, model,
                                         workspace, mounted, **run_kwargs)
        await HarnessSessionService.finish_turn(
            turn_id, result["status"], content=result["content"],
            thinking=result["thinking"], tool_calls=result["tool_calls"],
            artifacts=result.get("artifacts"),
            error=result["error"], model_name=_model_name)
        # 终态帧（订阅方可能错过了中途的实时帧，这一帧保证关流信号必达）
        if result["status"] == TURN_COMPLETED:
            await _publish(turn_id, EVT_TURN_COMPLETED,
                           {"content": result["content"] or ""})
        elif result["status"] == TURN_INTERRUPTED:
            payload = {"reason": result["error"] or "本轮已中断"}
            if result.get("question"):
                # HITL 挂起：问题文本单列一域，前端提示优先显示它
                payload["question"] = result["question"]
            if result.get("pending"):
                # AskUser 结构化待答问题：前端据此渲染可填写选项表单
                payload["pendingQuestions"] = result["pending"]
            await _publish(turn_id, EVT_TURN_INTERRUPTED, payload)
    except BaseException as e:  # noqa: BLE001  兼 CancelledError：取消也算没跑完
        # _flatten_exception 住在 on_reply 中间件那侧（带 agentscope，不模块顶层拉）；
        # 它把 ExceptionGroup 的子异常摊平，保住被框架 str() 吞掉的真因。
        from service.service_harness.agent.harness_middlewares import _flatten_exception
        reason = _flatten_exception(e)[:1000]
        log.error("harness turn failed: turn={} {}", turn_id, reason)
        await HarnessSessionService.finish_turn(turn_id, TURN_FAILED, error=reason)
        try:
            await _publish(turn_id, EVT_TURN_FAILED, {"error": reason})
        except Exception:  # noqa: BLE001  回写失败不能再掩盖原始异常
            pass
        raise
