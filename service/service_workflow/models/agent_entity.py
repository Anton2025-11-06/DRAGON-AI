# -*- coding: utf-8 -*-
"""智能体资源 ORM 实体（对齐 sql/new_init_.sql 的 tb_mcp_server / tb_tool / tb_skill）。

设计要点：
- status 建表为 TINYINT，实体用 Integer 存取 0/1；对外 bool 转换在 service 层做
  （前端 dict-switch 需要 bool，落库需要 int，口径只在这一处收敛）。
- create_time / update_time 交给 DB 默认值 + onupdate，避免各处手写 NOW() 口径不一。
- id 用 Integer：与 workflow_entity 一致，BIGINT UNSIGNED 主键在 SQLite 变体下无法自增。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from common.common_entity.base_entity import Base


class McpServer(Base):
    """MCP 服务器连接配置表（SSE / Streamable HTTP / STDIO 三种模式）"""
    __tablename__ = "tb_mcp_server"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="服务名称")
    # SSE / STREAMABLE_HTTP / STDIO（VARCHAR(16)，最长的 STREAMABLE_HTTP 占 15）
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="SSE", comment="连接类型")
    url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="SSE / Streamable HTTP 连接地址")
    command: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="STDIO 启动命令")
    args: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True, comment="STDIO 启动参数 JSON 数组")
    env: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True, comment="环境变量 JSON 对象")
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="MCP 描述")
    # 认证方式 NONE/STATIC/OAUTH/DEVICE/CLI（取值语义见 services/mcp_auth.py 文件头）：
    # 旧库里这批列靠 sql/mcp_auth_upgrade.sql 补，默认 NONE = 与改造前完全一致
    # 新增 CLI 只多一个字符串取值，列本身是 VARCHAR(16) 自由串，不需要 DDL
    auth_type: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE",
                                           comment="认证方式 NONE/STATIC/OAUTH/DEVICE/CLI")
    # auth_config 是「声明」（表单字段 / header·query 映射 / OAuth 端点覆盖），可下发前端；
    # auth_secret 是「值」（连接级共享凭证），只在服务端注入请求，绝不进任何响应体
    auth_config: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="认证声明 JSON")
    auth_secret: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="连接级共享凭证值 JSON")
    auth_scope: Mapped[str] = mapped_column(String(8), nullable=False, default="SHARED",
                                            comment="凭证归属 SHARED/USER")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="0-停用 1-启用")
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="创建人用户ID")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())


class McpCredential(Base):
    """MCP 认证凭证表（OAuth / 设备码 / CLI 托管拿到的 token 缓存与过期校验落点）。

    一行 = 一个用户在一台连接上的当前凭证（(mcp_id, user_id) 唯一）。不复用
    tb_mcp_server.auth_secret：那份是连接自带的静态密钥，这份是带 TTL、要续期的
    会话令牌，生命周期与归属都不同，混在一列里会让「改了连接配置」顺手把所有人的
    token 清掉。

    CLI 托管这一类没有 refresh_token：登录态在沙箱里的 CLI 手上，要续就得重跑一次
    登录命令（那是深度探索页现场的事），所以到期直接标 EXPIRED 让人重连。
    """
    __tablename__ = "tb_mcp_credential"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mcp_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="tb_mcp_server.id")
    # 0 = 连接级（保留给未来跨用户共享的机器凭证）；正常授权永远是登录用户本人
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="凭证归属用户 0-连接级")
    auth_type: Mapped[str] = mapped_column(String(16), nullable=False, default="OAUTH",
                                           comment="来源认证方式 OAUTH/DEVICE/STATIC/CLI")
    access_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="访问令牌")
    refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="刷新令牌")
    token_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default="Bearer",
                                                      comment="令牌类型")
    scope: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="实际授予的 scope")
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True,
                                                           comment="access_token 到期时刻 NULL=不过期")
    refresh_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True,
                                                                  comment="refresh_token 到期时刻")
    client_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True,
                                                     comment="动态注册的 client_id（同 issuer 复用）")
    issuer: Mapped[Optional[str]] = mapped_column(String(255), nullable=True,
                                                  comment="授权服务器 issuer（发现结果快照）")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE",
                                        comment="ACTIVE/REVOKED/EXPIRED")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())


class Tool(Base):
    """动态 Python 函数工具表（源码入库，执行走受限沙箱）"""
    __tablename__ = "tb_tool"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="工具名称")
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="工具描述")
    function_code: Mapped[str] = mapped_column(Text, nullable=False, comment="Python 函数源码")
    parameters_schema: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="参数定义 JSON")
    timeout: Mapped[int] = mapped_column(Integer, nullable=False, default=10000, comment="执行超时（毫秒）")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="0-停用 1-启用")
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="创建人用户ID")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())


class Skill(Base):
    """技能目录表（zip 原件存公共存储，code 唯一；预览/编辑按需取回解压）"""
    __tablename__ = "tb_skill"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="技能名称")
    code: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, comment="技能标识（唯一）")
    description: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="技能描述")
    category: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="分类")
    icon: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="图标")
    tags: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="标签 JSON 数组")
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="0-停用 1-启用")
    skill_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True, comment="展示用逻辑目录路径")
    resource_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="资源文件数")
    zip_file_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, comment="zip 包原始文件名")
    zip_storage_name: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="zip 原件在公共存储中的句柄")
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="创建人用户ID")
    create_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    update_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now(),
                                                  onupdate=func.now())
