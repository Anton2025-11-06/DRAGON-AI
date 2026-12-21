# -*- coding: utf-8 -*-
"""知识订阅 ORM 实体（对齐 sql/v2_init.sql PART 2 的 tb_kb_subscription）。

口径与约束：
- **建表以 v2_init.sql 为权威**，本文件只做查询与写入映射，不跑 create_all；
  改列必须同时改 DDL，否则线上库和实体分叉。
- 订阅是「把某个 owner 的知识库检索能力对外暴露成 REST/MCP」的配置：
  token 不过期（对齐需求），只靠 status(ACTIVE/REVOKED) 收放；
  kb_ids / strategy 两份 JSON 是订阅快照，调用侧据此组装检索参数并强制把
  authorized_kb_ids 卡在这份 kb_ids 内（见 kb_subscription_service.retrieve）。
- created_by 既是 ACL 归属人判定列，也是调用时的 owner：token 进来后
  用 load_login_user(created_by) 还原登录载荷跑 owner 的实时 ACL，
  所以「作者把自己库撤了授权 / 删了库」订阅自动失效，无需另行维护。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (JSON, DateTime, Integer, String, func)
from sqlalchemy.orm import Mapped, mapped_column

from common.common_entity.base_entity import Base


class KbSubscription(Base):
    """知识订阅表：一条订阅 = 一个对外 token + 开放的知识库范围 + 检索策略。"""
    __tablename__ = "tb_kb_subscription"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="订阅名称")
    # kb_ 前缀 + urlsafe 随机串；不做脱敏，生成后可随时查看完整内容（对齐 workflow api key 口径）
    sub_token: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, comment="对外调用 token（kb_ 前缀，不过期）")
    # 开放的知识库范围（订阅作者的可见库子集）：[kb_id, ...]
    kb_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True,
                                                   comment="开放的知识库 id 列表")
    # 知识库范围模式：FIXED=用订阅里配死的 kb_ids；DISCOVER=agent 自选（授权域=owner 实时可见库，
    # kb_ids 可留空；调用时由 agent 传 kb_ids 指定本次范围，仍受 owner ACL 兼底）
    kb_scope_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="FIXED",
        comment="FIXED=定死开放范围 / DISCOVER=agent 自选范围")
    # 暴露方式：REST / MCP（可多选，存 ["REST","MCP"]；REST 走 POST，MCP 走 SSE/Streamable）
    expose_types: Mapped[Optional[list]] = mapped_column(JSON, nullable=True,
                                                         comment="暴露方式 [REST,MCP]")
    # 策略模式：FIXED=订阅里配死一套检索参数；CUSTOM=调用方可传参覆盖
    strategy_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="FIXED",
        comment="FIXED=固定策略 / CUSTOM=允许调用方传参")
    # 检索策略快照（与 RetrieveReq 同字段名 snake_case）：
    #   {retrieval_mode,top_k,score_threshold,with_graph,graph_depth,graph_scale,
    #    graph_source_chunks,rerank,rerank_model_id,vector_weight,chat_model_id}
    strategy: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True,
                                                     comment="检索策略参数快照")
    rate_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           comment="每分钟调用上限 0=不限")
    # ACTIVE/REVOKED（token 不过期，无 EXPIRED 中间态）
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE",
                                        comment="ACTIVE/REVOKED")
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    last_used_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    total_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           comment="创建人用户ID（ACL 归属人 + 调用时 owner）")
    owner_dept_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                              comment="归属部门")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())
