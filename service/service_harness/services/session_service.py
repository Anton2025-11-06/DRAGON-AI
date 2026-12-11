# -*- coding: utf-8 -*-
"""深度探索会话/消息/轮次服务（tb_harness_session / tb_harness_message 的唯一读写口）。

口径（与 tb_model_chat_* 的会话范式一致，差异只在「按轮组织」）：
- 归属：会话行 user_id 是唯一信任边界——所有读写先过归属校验（ADMIN 不放行
  他人会话：对话内容可能含隐私，跨用户可见没有业务理由）；
- 一轮对话 = USER 行 + ASSISTANT 行同 turn_id：turn_id（uuid4）同时是 arq
  job_id 与事件频道后缀，幂等投递、发布订阅、SSE 回放共用这一个键；
- ASSISTANT 行是轮次状态权威（RUNNING → INTERRUPTING → COMPLETED/FAILED/
  INTERRUPTED），worker 终态经 finish_turn 回写；USER 行只作内容回显，状态恒 COMPLETED；
  INTERRUPTING 是「用户已下令停止、worker 还没收尾」的中间态，**不算终态**；
- 跨进程交接只有 MySQL 这两行：API 进程写下「本轮要什么」，arq worker 读它
  跑一轮再写回（与 workflow 执行行同一个模式）。

注意：离开 mysql session 前必须把要用的字段拷进局部变量/dict——session 关闭
后 ORM 属性不可读（workflow_execution_service 同款坑）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional
from uuid import uuid4

from sqlalchemy import case, delete, func, or_, select

from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client

from service.service_harness.models.harness_entity import (
    SESSION_ACTIVE, HarnessMessage, HarnessSession, HarnessTraceStep, KIND_TOOL,
    TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED, TURN_INTERRUPTING, TURN_RUNNING,
)
from service.service_harness.schemas.harness_schema import (
    MountsReq, SessionCreateReq,
)

# 消息对外的角色常量（与 tb_model_chat_message 的 role 口径一致）
ROLE_USER = "USER"
ROLE_ASSISTANT = "ASSISTANT"

# 还没收尾的轮次状态 → 允许的最长停留时间（秒）。create_turn 的同会话闸门只认
# 这几档：超过宽限期还没等到 worker 收尾，就当僵尸行放行——否则一轮被杀掉的
# 任务会把整个会话永久锁死（用户既发不出新的，也删不掉那轮的 RUNNING）。
# INTERRUPTING 给得更短：那一轮已经取消过了，收尾只是写库，秒级就该完成。
UNFINISHED_TURN_GRACE_S = {
    TURN_RUNNING: 30 * 60,
    TURN_INTERRUPTING: 2 * 60,
}

# 闸门拒绝时的文案（按状态区分：「执行中」和「正在停止」用户看到的该不一样）
_TURN_BUSY_HINT = {
    TURN_RUNNING: "上一轮还在执行中，请等它结束或先点停止",
    TURN_INTERRUPTING: "上一轮正在停止收尾，请稍候片刻再发",
}

# 轮次终态（finish_turn 只写未进这一组的行；与 harness_pubsub.TERMINAL_DB_STATUSES 同口径）
_TERMINAL_STATUSES = (TURN_COMPLETED, TURN_FAILED, TURN_INTERRUPTED)


def _turn_expired(status: str, created: Optional[datetime]) -> bool:
    """未收尾轮次是否已过宽限期（判口径见 UNFINISHED_TURN_GRACE_S）。"""
    if created is None:
        # 拿不到创建时间就当作已过期：宁可放一轮进去，也不把会话锁死
        return True
    return (datetime.now() - created).total_seconds() > UNFINISHED_TURN_GRACE_S.get(status, 0)


def _session_dto(row: HarnessSession) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "status": row.status,
        "createTime": row.create_time.strftime("%Y-%m-%d %H:%M:%S") if row.create_time else None,
        "updateTime": row.update_time.strftime("%Y-%m-%d %H:%M:%S") if row.update_time else None,
    }


def _message_dto(row: HarnessMessage) -> dict:
    return {
        "id": row.id,
        "sessionId": row.session_id,
        "turnId": row.turn_id,
        "role": row.role,
        "content": row.content,
        "thinking": row.thinking,
        "toolCalls": row.tool_calls or [],
        "status": row.status,
        "error": row.error,
        "modelName": row.model_name,
        # 本轮模型与挂载（前端切会话时按最后一轮回显）
        "modelId": row.model_id,
        "mounts": row.mounts or {},
        # 本轮附件引用（USER 行才有，其余行返回空数组）
        "attachments": row.attachments or [],
        # 本轮最终输出物引用（ASSISTANT 行才有，其余行返回空数组）
        "artifacts": row.artifacts or [],
        # 本轮执行链路汇总（span 明细另走 /chat/{turnId}/trace）：气泡上的统计条
        # 靠这一列一次读完，不用为每轮再发一次请求
        "traceSummary": row.trace_summary or {},
        "createTime": row.create_time.strftime("%Y-%m-%d %H:%M:%S") if row.create_time else None,
    }


class HarnessSessionService:
    """会话 CRUD + 轮次生命周期（路由与 worker 共用；worker 只用轮次那几个方法）。"""

    # ==================== 会话 ====================

    @staticmethod
    async def page(login_user: dict, current: int = 1, size: int = 10,
                   title: Optional[str] = None) -> dict:
        """我的会话分页（按 update_time 倒序：最近动过的排最前）。"""
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            stmt = select(HarnessSession).where(HarnessSession.user_id == user_id)
            if title:
                stmt = stmt.where(HarnessSession.title.like(f"%{title}%"))
            total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
            rows = (await session.execute(
                stmt.order_by(HarnessSession.update_time.desc())
                .offset((current - 1) * size).limit(size))).scalars().all()
            records = [_session_dto(r) for r in rows]
            return {"records": records, "total": total, "current": current, "size": size}

    @staticmethod
    async def create(login_user: dict, req: SessionCreateReq) -> dict:
        """新建会话（只落标题）：模型与挂载不绑会话，发消息时逐轮携带。"""
        user_id = int(login_user.get("user_id") or 0)
        row = HarnessSession(
            user_id=user_id, title=req.title, status=SESSION_ACTIVE)
        async with mysql_client.get_session() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return _session_dto(row)

    @staticmethod
    async def detail(login_user: dict, session_id: int) -> Optional[dict]:
        """会话详情"""
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            row = await session.get(HarnessSession, session_id)
            if row is None or row.user_id != user_id:
                return None
            return _session_dto(row)

    @staticmethod
    async def update(login_user: dict, session_id: int, changes: dict) -> bool:
        """编辑会话"""
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            row = await session.get(HarnessSession, session_id)
            if row is None or row.user_id != user_id:
                return False
            if "title" in changes:
                row.title = changes["title"]
            if "status" in changes:
                row.status = changes["status"]
            await session.commit()
            return True

    @staticmethod
    async def delete(login_user: dict, session_id: int) -> bool:
        """删除会话及其全部消息（AgentState 留在 Redis 由过期策略自然回收）。

        span 明细连带删：它是按 turn_id 挂的，不跟着会话走就会下孤儿行——
        聚合统计（trace_stats）会把已删会话的工具调用数算进去。
        """
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            row = await session.get(HarnessSession, session_id)
            if row is None or row.user_id != user_id:
                return False
            await session.execute(delete(HarnessTraceStep)
                                  .where(HarnessTraceStep.session_id == session_id))
            await session.execute(delete(HarnessMessage)
                                  .where(HarnessMessage.session_id == session_id))
            await session.delete(row)
            await session.commit()
            return True

    @staticmethod
    async def messages(login_user: dict, session_id: int) -> Optional[list[dict]]:
        """会话历史（按 id 平铺序：USER/ASSISTANT 交替，一轮两行）。"""
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            row = await session.get(HarnessSession, session_id)
            if row is None or row.user_id != user_id:
                return None
            rows = (await session.execute(
                select(HarnessMessage).where(HarnessMessage.session_id == session_id)
                .order_by(HarnessMessage.id))).scalars().all()
            return [_message_dto(r) for r in rows]

    # ==================== 执行链路溯源 ====================

    @staticmethod
    async def trace_detail(login_user: dict, turn_id: str) -> Optional[dict]:
        """一轮的执行链路（span 明细 + 轮级汇总）。

        归属沿用会话 user_id：ADMIN 也不放行他人会话（链路里带着工具入参与检索
        命中原文，比正文更敏感）。轮次不存在返回 None；span 表还没建（旧库未跑
        升级脚本）时 steps 为空、summary 读列也为空，前端退化成「暂无链路」而不是 500。
        """
        from service.service_harness.services.harness_trace import load_turn_steps

        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            row = (await session.execute(
                select(HarnessMessage.session_id, HarnessMessage.trace_summary)
                .where(HarnessMessage.turn_id == turn_id,
                       HarnessMessage.role == ROLE_ASSISTANT)
            )).one_or_none()
            if row is None:
                return None
            session_id, summary = int(row[0]), row[1] or {}
            sess = await session.get(HarnessSession, session_id)
            if sess is None or sess.user_id != user_id:
                return None
        # 明细自己开一个 session 读（harness_trace 的统一读口，老库缺表也不抛）
        return {"turnId": turn_id, "sessionId": session_id,
                "summary": summary, "steps": await load_turn_steps(turn_id)}

    @staticmethod
    async def trace_stats(days: int = 7) -> dict:
        """近 N 天的链路聚合：哪个工具最慢/最容易失败、哪个成员最贵。

        只读 step 表、不看会话归属：这是运维视角的聚合而不是某个人的对话，所以
        收口在路由的 @has_permission 上（ADMIN 天然放行）。能这样聚合正是当初
        把 span 拆成明细表而不是往消息行塞一棵 JSON 树的原因。

        span 表/列还没升上来（没跑 harness_trace_upgrade.sql）时整块降级成空结果：
        ORM 的全列 SELECT 缺列就是 Unknown column，聚合页看的是趋势，缺数据比 500 有用。
        """
        window = max(1, min(int(days or 7), 365))
        since = datetime.now() - timedelta(days=window)
        failed = or_(
            (HarnessTraceStep.result_state.isnot(None))
            & (HarnessTraceStep.result_state != "success"),
            HarnessTraceStep.error.isnot(None),
        )
        fail_sum = func.sum(case((failed, 1), else_=0))
        tokens_sum = func.sum(HarnessTraceStep.input_tokens
                              + HarnessTraceStep.output_tokens)
        try:
            async with mysql_client.get_session() as session:
                tool_rows = (await session.execute(
                    select(HarnessTraceStep.tool_name, func.count(), fail_sum,
                           func.avg(HarnessTraceStep.duration_ms),
                           func.max(HarnessTraceStep.duration_ms),
                           func.sum(HarnessTraceStep.duration_ms))
                    .where(HarnessTraceStep.create_time >= since,
                           HarnessTraceStep.kind == KIND_TOOL)
                    .group_by(HarnessTraceStep.tool_name)
                )).all()
                agent_rows = (await session.execute(
                    select(HarnessTraceStep.agent_name, func.count(), fail_sum,
                           func.avg(HarnessTraceStep.duration_ms),
                           func.max(HarnessTraceStep.duration_ms), tokens_sum,
                           # 同一内部名下的展示名只有一个（label 由名字派生），max 只为满
                           # 足 ONLY_FULL_GROUP_BY，顺便跳过 NULL
                           func.max(HarnessTraceStep.agent_label))
                    .where(HarnessTraceStep.create_time >= since)
                    .group_by(HarnessTraceStep.agent_name)
                )).all()
                totals = (await session.execute(
                    select(func.count(), func.count(func.distinct(HarnessTraceStep.turn_id)),
                           fail_sum, tokens_sum)
                    .where(HarnessTraceStep.create_time >= since)
                )).one()
        except Exception as e:  # noqa: BLE001
            # 老库缺表缺列、span 表还在建新库首批写入都可能撞上；其余读口同样是
            # catch 住记 warning 后空结果（见 harness_trace.load_turn_steps），这里保持同口径
            log.warning("harness trace stats unavailable: {}", e)
            tool_rows, agent_rows, totals = [], [], (0, 0, 0, 0)

        def _num(value) -> int:
            return int(value or 0)

        tools = sorted(({"tool": r[0] or "unknown", "calls": _num(r[1]),
                         "failures": _num(r[2]), "avgMs": _num(r[3]),
                         "maxMs": _num(r[4]), "totalMs": _num(r[5])}
                        for r in tool_rows),
                       key=lambda item: (-item["totalMs"], -item["calls"]))
        agents = sorted(({"agent": r[0] or "unknown", "label": r[6], "steps": _num(r[1]),
                          "failures": _num(r[2]), "avgMs": _num(r[3]),
                          "maxMs": _num(r[4]), "totalTokens": _num(r[5])}
                         for r in agent_rows),
                        key=lambda item: (-item["totalTokens"], -item["steps"]))
        return {
            "days": window,
            "since": since.strftime("%Y-%m-%d %H:%M:%S"),
            "totals": {"steps": _num(totals[0]), "turns": _num(totals[1]),
                       "failures": _num(totals[2]), "totalTokens": _num(totals[3])},
            "tools": tools,
            "agents": agents,
        }

    # ==================== 模型可选清单 ====================

    @staticmethod
    async def usable_models(login_user: dict) -> list[dict]:
        """本人已授权、且可用于深度探索的模型清单（启用 + 支持工具调用）。

        口径：只返回本人审批通过（apply status=1）的模型——可选即能用，前端把
        model_id 直接传给 chat，worker 按 model_id 命中 Redis 配置，不再逐轮回查授权。
        深度探索是 ReAct 智能体，模型必须支持 function call，否则工具循环根本
        转不起来——这里按 supports_function_call 过滤而不是让运行时报错。
        """
        from service.service_system.models.model import Model, ModelApply

        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            rows = (await session.execute(
                select(Model.id, Model.name, Model.provider, Model.model_name,
                       Model.category)
                .join(ModelApply, ModelApply.model_id == Model.id)
                .where(ModelApply.user_id == user_id,
                       ModelApply.status == 1,
                       Model.status == 1,
                       Model.supports_function_call == 1)
                .distinct()
                .order_by(Model.id)
            )).all()
        return [{
            "id": r.id, "name": r.name, "provider": r.provider,
            "modelName": r.model_name, "category": r.category,
        } for r in rows]

    # ==================== 轮次（turn） ====================

    @staticmethod
    async def create_turn(login_user: dict, session_id: int, message: str,
                          model_id: Optional[int],
                          mounts: Optional[MountsReq],
                          attachments: Optional[list[dict]] = None,
                          orch_mode: str = "single",
                          orch_config_id: int = 0) -> dict:
        """开一轮对话：USER 行 + ASSISTANT 行（RUNNING），返回投递要用的全部事实。

        本轮的模型与挂载都落在消息行上（同一会话里逐轮可切换），worker 从
        ASSISTANT 行取它们跑本轮。走编排配置时 model_id 可以为空（落 0，worker
        改用配置自带的模型）。模型的授权在可选清单接口已收口（这里不再回查），
        挂载的 ACL 校验在 worker 侧（ensure_action）做——这里是「本轮想用什么」
        的记录口，不是信任边界。附件引用（已上传沙箱的文件）落 USER 行，
        worker 经 turn_snapshot 取到后注入提示让模型自行读取。
        :raises ValueError: 会话不存在 / 不属于本人 / 已归档 / 上一轮还没收尾
        """
        user_id = int(login_user.get("user_id") or 0)
        turn_id = str(uuid4())
        effective = mounts.model_dump() if mounts is not None else {}
        mid = int(model_id or 0)
        files = attachments or []
        async with mysql_client.get_session() as session:
            row = await session.get(HarnessSession, session_id)
            if row is None or row.user_id != user_id:
                raise ValueError("会话不存在")
            if row.status != SESSION_ACTIVE:
                raise ValueError("会话已归档，请先恢复再发消息")
            # 同会话串行闸门：上一轮还没收尾就不再开一轮。AgentState（记忆窗口
            # 与 HITL 待答上下文）在 Redis 里是**按会话一份**，两轮同时在跑就是
            # 并发写同一份 state：轻则事件顺序错乱，重则把上一轮未闭合的工具
            # 调用冲掉。页面侧另有「未收到终态帧不发下一句」的软锁，这道硬闸门
            # 管住刷新、多标签页这些页面本地状态已经丢了的路径。
            unfinished = (await session.execute(
                select(HarnessMessage.turn_id, HarnessMessage.status,
                       HarnessMessage.create_time)
                .where(HarnessMessage.session_id == session_id,
                       HarnessMessage.role == ROLE_ASSISTANT,
                       HarnessMessage.status.in_(tuple(UNFINISHED_TURN_GRACE_S)))
                .order_by(HarnessMessage.id.desc())
            )).first()
            if unfinished is not None and not _turn_expired(unfinished[1], unfinished[2]):
                raise ValueError(_TURN_BUSY_HINT.get(
                    unfinished[1], "上一轮尚未结束，请稍后再试"))
            session.add_all([
                HarnessMessage(session_id=session_id, turn_id=turn_id, role=ROLE_USER,
                               content=message, status=TURN_COMPLETED,
                               model_id=mid, mounts=effective, attachments=files,
                               orch_mode=orch_mode, orch_config_id=orch_config_id),
                HarnessMessage(session_id=session_id, turn_id=turn_id, role=ROLE_ASSISTANT,
                               status=TURN_RUNNING,
                               model_id=mid, mounts=effective,
                               orch_mode=orch_mode, orch_config_id=orch_config_id),
            ])
            await session.commit()
            return {"turnId": turn_id, "sessionId": session_id,
                    "modelId": mid, "mounts": effective}

    @staticmethod
    async def turn_snapshot(turn_id: str) -> Optional[dict]:
        """轮次事实快照（worker 侧恢复运行时用：归属、挂载、模型授权）。"""
        async with mysql_client.get_session() as session:
            msg = (await session.execute(
                select(HarnessMessage).where(HarnessMessage.turn_id == turn_id,
                                             HarnessMessage.role == ROLE_ASSISTANT)
            )).scalar_one_or_none()
            if msg is None:
                return None
            sess = await session.get(HarnessSession, msg.session_id)
            if sess is None:
                return None
            user_row = (await session.execute(
                select(HarnessMessage.content, HarnessMessage.attachments)
                .where(HarnessMessage.turn_id == turn_id,
                       HarnessMessage.role == ROLE_USER)
            )).one_or_none()
            return {
                "turnId": turn_id, "sessionId": sess.id, "userId": sess.user_id,
                "modelId": msg.model_id, "modelName": msg.model_name,
                "mounts": msg.mounts or {}, "status": msg.status,
                "message": user_row[0] if user_row else None,
                "attachments": (user_row[1] if user_row else None) or [],
                "orchMode": msg.orch_mode or "single",
                "orchConfigId": int(msg.orch_config_id or 0),
            }

    @staticmethod
    async def turn_status(turn_id: str) -> Optional[str]:
        """轮次状态（worker 的停止监视器查这一列，只取单列不取整行）。"""
        async with mysql_client.get_session() as session:
            return await session.scalar(
                select(HarnessMessage.status)
                .where(HarnessMessage.turn_id == turn_id,
                       HarnessMessage.role == ROLE_ASSISTANT))

    @staticmethod
    async def delete_turn(turn_id: str) -> None:
        """按 turn_id 删两行（仅投递失败回滚用：创建成功但任务投不出去）。"""
        async with mysql_client.get_session() as session:
            await session.execute(delete(HarnessMessage)
                                  .where(HarnessMessage.turn_id == turn_id))
            await session.commit()

    @staticmethod
    async def interrupt_turn(login_user: dict, turn_id: str) -> bool:
        """下达停止命令：RUNNING → INTERRUPTING（**中间态，不是终态**）。

        只改状态、不写 error：本轮的收尾文案与已生成内容都由 worker 落——端点
        抢着写终态 INTERRUPTED 会让 finish_turn 跳过回写（它只写未终态的行），
        本轮刷新出来就是一轮空回答。真正的中断由 worker 的停止监视器完成
        （arq_tasks/tasks/harness.py 的 _run_with_stop_watch）。

        已经是 INTERRUPTING 时仍返回 True 且不写库——多标签页各点一次停止是
        正常操作，第二次不该看到「轮次已结束」那种错码。

        归属校验经所属会话（turn 行只有 session_id）：不是本人的轮次按
        「不存在」处理，不区分文案避免探测他人 turn_id。
        """
        user_id = int(login_user.get("user_id") or 0)
        async with mysql_client.get_session() as session:
            msg = (await session.execute(
                select(HarnessMessage).where(HarnessMessage.turn_id == turn_id,
                                             HarnessMessage.role == ROLE_ASSISTANT)
            )).scalar_one_or_none()
            if msg is None:
                return False
            sess = await session.get(HarnessSession, msg.session_id)
            if sess is None or sess.user_id != user_id:
                return False
            if msg.status in _TERMINAL_STATUSES:
                return False
            if msg.status == TURN_RUNNING:
                msg.status = TURN_INTERRUPTING
                await session.commit()
            return True

    @staticmethod
    async def finish_turn(turn_id: str, status: str, *,
                          content: Optional[str] = None,
                          thinking: Optional[str] = None,
                          tool_calls: Optional[list] = None,
                          artifacts: Optional[list] = None,
                          error: Optional[str] = None,
                          model_name: Optional[str] = None) -> None:
        """轮次终态回写（worker 专用：reply_stream 收尾后调用）。

        只写仍未终态的行：同一 turn 被重复消费（幂等投递残留/重试）时以先到
        的终态为准，后到的直接跳过，不会把 COMPLETED 改回 FAILED。
        INTERRUPTING 不在终态集里，所以能被这里改写成 INTERRUPTED ——用户点停
        之前已经生成的那半截回答就是靠这一次回写落库的。
        """
        async with mysql_client.get_session() as session:
            msg = (await session.execute(
                select(HarnessMessage).where(HarnessMessage.turn_id == turn_id,
                                             HarnessMessage.role == ROLE_ASSISTANT)
            )).scalar_one_or_none()
            if msg is None or msg.status in _TERMINAL_STATUSES:
                log.warning("harness finish_turn skipped: turn={} status={}",
                            turn_id, msg.status if msg else "missing")
                return
            msg.status = status
            if model_name is not None:
                msg.model_name = model_name
            if content is not None:
                msg.content = content
            if thinking is not None:
                msg.thinking = thinking
            if tool_calls is not None:
                msg.tool_calls = tool_calls
            if artifacts is not None:
                msg.artifacts = artifacts
            msg.error = error
            await session.commit()
