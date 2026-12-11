# -*- coding: utf-8 -*-
"""深度探索 harness 智能体 ORM 实体（对齐 sql/v2_init.sql PART 7）。

设计要点（与 tb_model_chat_* 同款范式）：
- 会话行只持标题/状态（用户与归档），不绑模型与挂载：同一会话里用户可随时
  切换模型与工具，配置随每一轮消息落库（见 HarnessMessage），执行侧（arq worker）
  另有 ACL 二次校验，消息上的快照不是信任边界。
- 消息按轮（turn）组织：一轮对话 = USER 行 + ASSISTANT 行同 turn_id；turn_id
  同时是 arq job_id 与事件频道后缀，幂等投递、发布订阅、SSE 回放共用这一个键。
- 运行态（AgentState 记忆窗口/HITL 待答上下文）在 Redis（agentscope
  RedisStorage），沙箱文件在 OpenSandbox，都不在 MySQL——这里只有业务事实。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from common.common_entity.base_entity import Base

# 轮次状态（ASSISTANT 行权威；USER 行只作内容回显，状态恒 COMPLETED）
TURN_RUNNING = "RUNNING"
TURN_COMPLETED = "COMPLETED"
TURN_FAILED = "FAILED"
# HITL 挂起等用户答复（AskUser / 工具授权确认）：下一轮用户输入即恢复
TURN_INTERRUPTED = "INTERRUPTED"
# 用户已请求停止、worker 还没收尾（**不是终态**）：只有 interrupt 端点写它，真正的
# 终态与本轮已生成内容由 worker 收尾改写成 INTERRUPTED。端点不能抢着直接写
# INTERRUPTED——finish_turn 只写未终态的行，状态先变终态会让它跳过回写，本轮回答
# 刷新出来就是空的（前端点完停止必然立刻断流，这个洞更容易被看见）
TURN_INTERRUPTING = "INTERRUPTING"

# 会话状态
SESSION_ACTIVE = "ACTIVE"
SESSION_ARCHIVED = "ARCHIVED"


class HarnessSession(Base):
    """深度探索-会话表"""
    __tablename__ = "tb_harness_session"
    __table_args__ = (Index("idx_hs_user", "user_id", "update_time"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属用户")
    title: Mapped[str] = mapped_column(String(128), nullable=False, default="新会话", comment="会话标题")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=SESSION_ACTIVE,
                                        comment="状态 ACTIVE/ARCHIVED")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())


class HarnessMessage(Base):
    """深度探索-消息表（按轮 turn 组织；一轮两行 USER/ASSISTANT）"""
    __tablename__ = "tb_harness_message"
    __table_args__ = (Index("idx_hm_session", "session_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话 id")
    # 轮次 UUID：= arq job_id = harness:evt:{turn_id} 频道后缀（一轮两行共用）
    turn_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="轮次 UUID")
    role: Mapped[str] = mapped_column(String(16), nullable=False, comment="角色 USER/ASSISTANT")
    content: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="消息正文")
    thinking: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="思考流全文")
    # 工具调用轨迹 [{tool, toolCallId, arguments, purpose}]（purpose 是模型在入参
    # 里写给用户看的用途一句话，前端当工具行标题）。**只有入参，没有结果**：本次
    # 调用到底返回了什么、跑了多久、是哪个编排成员干的，全在 tb_harness_trace_step
    # 的 TOOL span 行上（本列自 M1 起就是这个口径，早先注释里写的 result 从未落过库）
    tool_calls: Mapped[Optional[list]] = mapped_column(JSON, nullable=True, comment="工具调用轨迹")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=TURN_RUNNING,
                                        comment="轮次状态 RUNNING/INTERRUPTING/COMPLETED/FAILED/INTERRUPTED")
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="失败原因")
    model_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="本轮模型标识")
    # 本轮模型与挂载快照（模型/工具每轮可切换，随消息行落库；worker 据此按 model_id 取配置、组 toolkit）
    model_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="本轮模型 id")
    mounts: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, comment="本轮挂载快照")
    # 本轮附件引用 [{name,path}]（落 USER 行）：文件已存沙箱工作区，worker 把路径注入
    # 提示让模型用自带工具自行读取解析（后端不做预解析）。
    attachments: Mapped[Optional[list]] = mapped_column(JSON, nullable=True, comment="本轮附件引用")
    # 本轮最终输出物引用 [{name,path,description}]（落 ASSISTANT 行）：present_output
    # 工具登记、worker 捕获后随终态落库；前端据此渲染文件卡片并自动预览。
    artifacts: Mapped[Optional[list]] = mapped_column(JSON, nullable=True, comment="最终输出物引用")
    # 智能体编排分派：本轮跑哪种流水线（single/team/goal/sop），缺省 single。
    # 深度探索原轮次这两列留缺省值，worker 按 mode 缺省走原 harness_agent 路径（行为不变）。
    orch_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="single",
                                           comment="编排模式 single/team/goal/sop（深度探索缺省 single）")
    # 编排配置 id（tb_orch_* 主键）；深度探索为 0。与 orch_mode 一起派生 Redis
    # AgentState 键 agent_id=f"orch_{mode}_{config_id}"，避免不同配置同会话串味。
    orch_config_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                comment="编排配置 id（深度探索为 0）")
    # 本轮链路汇总（span 明细在 tb_harness_trace_step，这里只放轮级聚合：耗时/调用
    # 次数/token/工具与成员维度）。worker 在 reply_stream 收尾的 finally 里独立回写，
    # 不经 finish_turn——失败与被中断的半截轮次也要有汇总可看。
    trace_summary: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True,
                                                          comment="本轮执行链路汇总")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())


# span 类型（tb_harness_trace_step.kind）：一次回复的根 / 一次 LLM 调用 / 一次工具执行
KIND_AGENT = "AGENT"
KIND_MODEL = "MODEL"
KIND_TOOL = "TOOL"


class HarnessTraceStep(Base):
    """深度探索-执行链路 span 明细表（一行一个 span，轮内按 seq 排序成树）。

    为什么要明细表而不是往消息行塞一棵 JSON 树：溯源的第二用途是聚合统计——哪个
    工具最慢、失败率多高、哪类轮次 token 成本最大，这些都要 SQL _group by_；JSON
    列只能整读，撑不起事后归因。范式对齐 tb_workflow_node_execution。

    写入方只有 arq worker（harness_trace.persist_turn_trace），读口只有 API 进程；
    与 tb_harness_message 同源同生命周期（删会话连带删 span）。
    """
    __tablename__ = "tb_harness_trace_step"
    __table_args__ = (
        Index("uk_hts_span", "turn_id", "span_id", unique=True),
        Index("idx_hts_tool", "tool_name", "create_time"),
        Index("idx_hts_session", "session_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    turn_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="轮次 UUID")
    session_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话 id（清理用冗余）")
    # 轮内到达序：回放时序与列表排序的唯一依据（同毫秒的事件靠它定序，不能按时间戳排）
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="轮内到达序")
    # span 标识：TOOL 用 agentscope 的 tool_call_id，MODEL 用 m{seq}，AGENT 用 a{reply_id 前缀}
    span_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="span 标识")
    parent_span_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True,
                                                          comment="父 span（AGENT 为根，NULL）")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="AGENT/MODEL/TOOL")
    # 参与者归属：编排流水线（团队/目标/SOP）一轮里多个 Agent，靠 ReplyStartEvent 的
    # name 把 reply_id 映射到成员，否则轨迹全糊成一团、分不清哪步是谁干的
    agent_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="参与者名")
    # 展示名：编排配置里给这个成员/智能体起的自定义名（tb_orch_agent.name / 角色快照 name）。
    # 不覆盖 agent_name——内部名是 Redis 状态键与聚合口径的依据，同名成员还得靠它区分开
    agent_label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True,
                                                       comment="参与者展示名")
    reply_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="回复 id")
    iteration: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           comment="该回复内第几轮 ReAct（TOOL 继承所属 MODEL）")
    tool_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="工具名（TOOL）")
    # 工具展示名：模型在入参里写的 purpose（给用户读的那句话），缺了回落技术名。
    # 比 agent_label 宽：装的是整句用途（purpose 侧上限 200），跟它对齐才不会截掉后半句
    tool_label: Mapped[Optional[str]] = mapped_column(String(256), nullable=True,
                                                      comment="工具展示名（模型写的 purpose）")
    model_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="模型名（MODEL）")
    arguments: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="工具入参全文")
    # 仅 MODEL：这次调用期间的思考增量。整段全文另在 message.thinking，这里按步拆一份，
    # 为的是能把「第 N 步想了什么 → 调了哪个工具」对上（整段是还原不出这个的）
    thinking: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="该步思考增量")
    result_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="工具结果（裁剪后）")
    result_state: Mapped[Optional[str]] = mapped_column(String(16), nullable=True,
                                                        comment="success/error/interrupted/denied")
    # 仅 kb_search：精简命中列表（不含 content，防 JSON 列膨胀）。检索溯源指的就是这份
    # 「这段回答引用了哪个库哪篇文档哪条切片、相似度多少」
    sources: Mapped[Optional[list]] = mapped_column(JSON, nullable=True, comment="检索命中来源")
    truncated: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                          comment="结果文本是否被裁剪 0-否 1-是")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                            comment="耗时（MODEL 全程，TOOL 只算执行段）")
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="该步失败原因")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
