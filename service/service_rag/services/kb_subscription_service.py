# -*- coding: utf-8 -*-
"""知识订阅服务：把「某 owner 的知识库检索能力」对外暴露成 REST/MCP。

复刻工作流 API Key 这套成熟模式（见 service_workflow/services/workflow_apikey_service）：
- token 不过期，格式 kb_ + urlsafe 随机串；生成后可随时查看完整内容（不脱敏）；
- 增删改同步写 Redis（hash kb_subscription_config），网关只读 Redis 做鉴权 + QPS 限流
  （网关没有 MySQL，鉴权数据源必须是这份缓存）；
- 调用侧（REST/MCP）在 service_rag 内用 created_by 实时 load_login_user 还原 owner 载荷跑
  **owner 的 ACTION_USE ACL**，再把开放范围 kb_ids 传下去——作者撤授权/删库订阅自动失效。

两条鉴权线，别混：
- **管理线**（CRUD）：走登录态 + RBAC（ai:kb:sub:*）+ 归属人判定（个人资产，仅本人 + ADMIN）；
- **调用线**（retrieve）：走 sub_token（无登录态），网关放行 + 鉴权限流，下游按 owner ACL 检索。
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import func, select, update

from common.common_constants.constant import PREFIX_KB_SUB_TOKEN
from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_permission.login_payload import load_login_user
from common.common_permission.permission import is_admin
from common.common_permission.resource_guard import ACTION_USE
from common.common_redis.redis import client
from service.service_rag.models.kb_entity import KnowledgeBase
from service.service_rag.models.kb_subscription import KbSubscription
from service.service_rag.schemas.rag_schema import (
    KbSubKbResp, KbSubPageReq, KbSubResp, KbSubRetrieveReq, KbSubSaveReq,
    KbSubStrategyReq,
)
from service.service_rag.services.kb_service import KnowledgeBaseService
from service.service_rag.services.retrieval_service import RagRetrievalService

# 允许的暴露方式（REST 走 POST；MCP 走 SSE + Streamable HTTP）
EXPOSE_REST = "REST"
EXPOSE_MCP = "MCP"
EXPOSE_TYPES_ALL = [EXPOSE_REST, EXPOSE_MCP]
# 策略模式
STRATEGY_FIXED = "FIXED"
STRATEGY_CUSTOM = "CUSTOM"
STRATEGY_MODES_ALL = [STRATEGY_FIXED, STRATEGY_CUSTOM]
# 知识库范围模式：FIXED=只在订阅配死的 kb_ids 内检索；DISCOVER=agent 在 owner 可见库内自选
KB_SCOPE_FIXED = "FIXED"
KB_SCOPE_DISCOVER = "DISCOVER"
KB_SCOPE_MODES_ALL = [KB_SCOPE_FIXED, KB_SCOPE_DISCOVER]
# 订阅行内 strategy 的合法键（白名单，越界键直接丢，避免脏 JSON 进检索链路）
_STRATEGY_KEYS = (
    "retrieval_mode", "top_k", "score_threshold", "vector_weight", "rerank",
    "rerank_model_id", "with_graph", "graph_depth", "graph_scale",
    "graph_source_chunks", "chat_model_id",
)
# 三颗能力开关（完整同构：订阅里的值=开不开放给调用方，调用方传 true=本次要不要用）
_GATE_KEYS = ("rerank", "with_graph", "graph_source_chunks")


# ==================== Redis 同步（网关鉴权/限流的读取源） ====================

async def _sync_redis_config(sub_token: str, config: dict) -> None:
    """订阅配置同步 Redis，失败仅告警不影响主链路（页面已改，重开服务或下次保存会再同步）。"""
    try:
        await client.hset(PREFIX_KB_SUB_TOKEN,
                          {sub_token: json.dumps(config, ensure_ascii=False)})
    except Exception as e:  # noqa: BLE001
        log.error("sync kb subscription redis failed: {}", e)


async def _drop_redis_config(sub_token: str) -> None:
    try:
        await client.hdel(PREFIX_KB_SUB_TOKEN, sub_token)
    except Exception as e:  # noqa: BLE001
        log.error("delete kb subscription redis failed: {}", e)


def _row_config(row: KbSubscription) -> dict:
    """行 → 网关读取的那份配置（create/update 共用同一口径）。

    网关只认 status==ACTIVE 与 rateLimit(QPS)；token 不过期，故不放 expireTime。
    ownerUserId 一并给出：REST/MCP 命中后 service_rag 侧按它 load_login_user 跑 owner ACL。
    """
    return {
        "subscriptionId": row.id,
        "ownerUserId": row.created_by,
        "rateLimit": row.rate_limit,
        "status": row.status,
    }


def _fmt_dt(value: Optional[datetime]) -> Optional[str]:
    return value.strftime("%Y-%m-%d %H:%M:%S") if isinstance(value, datetime) else None


def _norm_strategy(raw: Any) -> dict:
    """策略字典归一：只认白名单键，None 值剔除（调用侧按「没传=回落库/默认」理解）。"""
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in _STRATEGY_KEYS if k in raw and raw[k] is not None}


def _pick_kb_ids(raw: Any) -> list[int]:
    ids = []
    seen = set()
    for i in raw or []:
        try:
            v = int(i)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in seen:
            seen.add(v)
            ids.append(v)
    return ids


def _pick_expose(raw: Any) -> list[str]:
    out = []
    for t in raw or []:
        code = str(t or "").strip().upper()
        if code in EXPOSE_TYPES_ALL and code not in out:
            out.append(code)
    return out


def _check_scope_mode(raw: Any) -> str:
    """知识库范围模式校验（非法直接拒绝，空值兜底 FIXED，与旧行为向后兼容）。"""
    code = str(raw or KB_SCOPE_FIXED).strip().upper()
    if code not in KB_SCOPE_MODES_ALL:
        raise ValueError(
            f"非法知识库范围模式：{raw}（可用：{KB_SCOPE_FIXED}/{KB_SCOPE_DISCOVER}）")
    return code


def _check_strategy_caps(strategy: dict) -> None:
    """能力开关的配套校验（新建/修改共用，不分策略模式）。

    开关开了就必须把配套模型选好：重排没模型等于白开，图谱没对话模型则是要到检索时才报错，
    用户在页面上勾完根本感知不到，所以存的时候就拒绝。
    """
    if strategy.get("rerank") and not int(strategy.get("rerank_model_id") or 0):
        raise ValueError("开启重排后必须选择重排模型")
    if strategy.get("with_graph") and not int(strategy.get("chat_model_id") or 0):
        raise ValueError("开启图谱增强后必须选择对话模型（图谱抽词/问答要用）")


def _strategy_payload(req: KbSubStrategyReq) -> dict:
    """取请求里的策略字典（必须用 model_dump 而不是 dump）。

    CamelModel.dump() 是给 HTTP 出参用的，会把键名转成 camelCase；而 _STRATEGY_KEYS
    白名单是 snake_case。用 dump() 的话 with_graph/graph_depth/chat_model_id 这些
    多词键全部命中不了白名单，直接被“越界键丢弃”静默清掉 —— 表现为页面勾了开关、
    保存后回显又变回关闭，而且 _check_strategy_caps 也跟着形同虚设。
    """
    return _norm_strategy(req.model_dump())


def _norm_scope_mode(raw: Any) -> str:
    """读取时归一（老行可能是 NULL / 脏值，一律当 FIXED，不给越权面）。"""
    code = str(raw or KB_SCOPE_FIXED).strip().upper()
    return code if code in KB_SCOPE_MODES_ALL else KB_SCOPE_FIXED


class KbSubscriptionService:
    """知识订阅门面（全静态方法，与其它 rag service 调用口径一致）"""

    # ==================== 一、新建 ====================
    @staticmethod
    async def create(login_user: dict, req: KbSubSaveReq,
                     base_url: str = "") -> dict:
        """创建订阅：校验名称/暴露方式/策略模式 → 卡 kb_ids 全部 ACTION_USE 可见 → 生成 token 落库 → 同步 Redis。

        开放范围必须在订阅人自己的可见集合里（visible_ids ACTION_USE）：
        不然用户可以凭「被授过又没被授 use 的库」把自己看不见的库对外暴露，越权面直接开洞。
        """
        name = (req.name or "").strip()
        if not name:
            raise ValueError("订阅名称不能为空")
        kb_scope_mode = _check_scope_mode(req.kb_scope_mode)
        kb_ids = _pick_kb_ids(req.kb_ids)
        # FIXED 模式下 kb_ids 就是调用侧可用的全部范围，必须非空；
        # DISCOVER 模式不受 kb_ids 定死（可留空，调用时 agent 在 owner 可见库内自选）
        if kb_scope_mode == KB_SCOPE_FIXED and not kb_ids:
            raise ValueError("指定知识库模式下请至少选择一个知识库")
        expose_types = _pick_expose(req.expose_types)
        if not expose_types:
            raise ValueError("请至少选择一种暴露方式（REST / MCP）")
        strategy_mode = str(req.strategy_mode or STRATEGY_FIXED).strip().upper()
        if strategy_mode not in STRATEGY_MODES_ALL:
            raise ValueError(f"非法策略模式：{req.strategy_mode}（可用：FIXED/CUSTOM）")
        strategy = _strategy_payload(req.strategy) if req.strategy else _norm_strategy({})
        if strategy_mode == STRATEGY_FIXED and not strategy:
            raise ValueError("固定策略模式必须配置检索策略参数")
        _check_strategy_caps(strategy)

        user_id = int(login_user.get("user_id") or 0)
        dept_id = int(login_user.get("dept_id") or 0)
        async with mysql_client.get_session() as session:
            # 卡开放范围：不论哪种模式，显式勾选的库都必须在订阅人可见集合里（DISCOVER 下预置的
            # kb_ids 只是默认提示，越权库同样拒绝，避免把看不见的库写进配置）
            visible = set(await KnowledgeBaseService.visible_ids(
                login_user, session=session, action=ACTION_USE))
            outside = [i for i in kb_ids if i not in visible]
            if outside:
                raise ValueError(f"这些知识库你没有使用权限，无法开放：{outside}")
            if (await session.execute(select(KbSubscription.id).where(
                    KbSubscription.name == name,
                    KbSubscription.created_by == user_id,
                    KbSubscription.is_deleted == 0))).first():
                raise ValueError(f"已存在同名订阅：{name}")

            sub_token = "kb_" + secrets.token_urlsafe(24)
            row = KbSubscription(
                name=name, sub_token=sub_token, kb_ids=kb_ids,
                kb_scope_mode=kb_scope_mode,
                expose_types=expose_types, strategy_mode=strategy_mode,
                strategy=strategy, rate_limit=int(req.rate_limit or 0),
                status="ACTIVE", description=req.description,
                created_by=user_id, owner_dept_id=dept_id)
            session.add(row)
            await session.flush()
            sub_id = row.id
            await session.commit()
            await _sync_redis_config(sub_token, _row_config(row))

        log.info("知识订阅已创建: id={} name={} owner={} kb={} scope={} expose={}",
                 sub_id, name, user_id, kb_ids, kb_scope_mode, expose_types)
        resp = KbSubCreateRespBuild.build(row, base_url)
        return resp.dump()

    # ==================== 二、分页 ====================
    @staticmethod
    async def page(login_user: dict, req: KbSubPageReq, base_url: str = "") -> dict:
        """订阅分页（个人资产：仅归属人 + ADMIN 全见）。"""
        async with mysql_client.get_session() as session:
            conds = [KbSubscription.is_deleted == 0]
            if not is_admin(login_user):
                conds.append(KbSubscription.created_by == int(login_user.get("user_id") or 0))
            if req.name:
                conds.append(KbSubscription.name.like(f"%{req.name}%"))
            if req.status:
                conds.append(KbSubscription.status == req.status.upper())
            total = (await session.execute(
                select(func.count()).select_from(KbSubscription).where(*conds))).scalar() or 0
            rows = (await session.execute(
                select(KbSubscription).where(*conds)
                .order_by(KbSubscription.id.desc())
                .limit(req.size).offset((req.current - 1) * req.size))).scalars().all()
            kb_names = await KbSubscriptionService._kb_name_map(
                session, [i for r in rows for i in (r.kb_ids or [])])
            records = [KbSubscriptionService._to_resp(r, base_url, kb_names).dump() for r in rows]
            return {"records": records, "total": total,
                    "current": req.current, "size": req.size}

    # ==================== 三、详情 ====================
    @staticmethod
    async def detail(login_user: dict, sub_id: int, base_url: str = "") -> dict:
        async with mysql_client.get_session() as session:
            row = await KbSubscriptionService._require(
                session, login_user, int(sub_id), "查看")
            kb_names = await KbSubscriptionService._kb_name_map(session, row.kb_ids or [])
            return KbSubscriptionService._to_resp(row, base_url, kb_names).dump()

    # ==================== 四、修改 ====================
    @staticmethod
    async def update(login_user: dict, sub_id: int, req: KbSubSaveReq,
                     base_url: str = "") -> bool:
        """编辑订阅：名称/范围/暴露方式/策略/限流；token 不变（换 token 请删了重建）。

        同样卡开放范围的 use 可见性（改范围可能塞进自己没权的库）。改完必须同步 Redis，
        否则网关仍按旧的 rateLimit/status 放行。
        """
        async with mysql_client.get_session() as session:
            row = await KbSubscriptionService._require(
                session, login_user, int(sub_id), "修改")
            name = (req.name or "").strip() or row.name
            kb_scope_mode = _check_scope_mode(req.kb_scope_mode or row.kb_scope_mode)
            kb_ids = _pick_kb_ids(req.kb_ids)
            # FIXED：没传新范围就沿用旧的，但最终仍必须非空；DISCOVER：允许清空（agent 自选）
            if kb_scope_mode == KB_SCOPE_FIXED and not kb_ids:
                kb_ids = _pick_kb_ids(row.kb_ids)
            if kb_scope_mode == KB_SCOPE_FIXED and not kb_ids:
                raise ValueError("指定知识库模式下请至少选择一个知识库")
            expose_types = _pick_expose(req.expose_types) or (row.expose_types or [])
            if not expose_types:
                raise ValueError("请至少选择一种暴露方式（REST / MCP）")
            strategy_mode = str(req.strategy_mode or row.strategy_mode).strip().upper()
            if strategy_mode not in STRATEGY_MODES_ALL:
                raise ValueError(f"非法策略模式：{req.strategy_mode}（可用：FIXED/CUSTOM）")
            if req.strategy is not None:
                strategy = _strategy_payload(req.strategy)
            else:
                strategy = _norm_strategy(row.strategy)
            if strategy_mode == STRATEGY_FIXED and not strategy:
                raise ValueError("固定策略模式必须配置检索策略参数")
            _check_strategy_caps(strategy)
            if name != row.name and (await session.execute(select(KbSubscription.id).where(
                    KbSubscription.name == name,
                    KbSubscription.created_by == row.created_by,
                    KbSubscription.id != sub_id,
                    KbSubscription.is_deleted == 0))).first():
                raise ValueError(f"已存在同名订阅：{name}")

            visible = set(await KnowledgeBaseService.visible_ids(
                login_user, session=session, action=ACTION_USE))
            outside = [i for i in kb_ids if i not in visible]
            if outside:
                raise ValueError(f"这些知识库你没有使用权限，无法开放：{outside}")

            await session.execute(update(KbSubscription).where(
                KbSubscription.id == sub_id).values(
                name=name, kb_ids=kb_ids, kb_scope_mode=kb_scope_mode,
                expose_types=expose_types,
                strategy_mode=strategy_mode, strategy=strategy,
                rate_limit=int(req.rate_limit if req.rate_limit is not None else row.rate_limit),
                description=req.description if req.description is not None else row.description,
                update_by=int(login_user.get("user_id") or 0)))
            await session.commit()
            fresh = await session.get(KbSubscription, sub_id)
            await _sync_redis_config(fresh.sub_token, _row_config(fresh))
        log.info("知识订阅已修改: id={} kb={} scope={} expose={}",
                 sub_id, kb_ids, kb_scope_mode, expose_types)
        return True

    # ==================== 五、删除 ====================
    @staticmethod
    async def delete(login_user: dict, sub_id: int) -> bool:
        """软删订阅并清 Redis（token 立即对网关失效）。"""
        async with mysql_client.get_session() as session:
            row = await KbSubscriptionService._require(
                session, login_user, int(sub_id), "删除")
            await session.execute(update(KbSubscription).where(
                KbSubscription.id == sub_id).values(
                is_deleted=1, update_by=int(login_user.get("user_id") or 0)))
            await session.commit()
            await _drop_redis_config(row.sub_token)
        log.info("知识订阅已删除: id={} token={}...", sub_id, row.sub_token[:12])
        return True

    # ==================== 六、调用侧检索（REST/MCP 共用这一颗） ====================
    @staticmethod
    async def retrieve(sub_token: str, req: KbSubRetrieveReq) -> dict:
        """凭 sub_token 检索：MySQL 取订阅行 → load_login_user(owner) 跑 owner 实时 ACL → 按策略组装 search_detail。

        关键口径：
        - **owner 实时 ACL**：authorized_kb_ids 不传（留空），靠 load_login_user(owner) 的
          visible_ids 现算——作者把自己库撤了/删了，订阅自然查不到那条，无需维护；
        - **范围分模式**：FIXED 授权域=订阅配死的 kb_ids；DISCOVER 授权域=owner 实时可见库
          （不被订阅定死，由 agent 传 kb_ids 自选）；两者都绝不外溢到授权域之外；
        - **策略分模式**：FIXED 完全用订阅策略、忽略调用方覆盖；CUSTOM 调用方可覆盖形态参数。

        回执除命中行之外还带 effectiveMode（本轮到底按哪档模式、真正生效的参数与开关）以
        及被忽略入参的 warnings。REST 的入参表是固定一套（不像 MCP 会按订阅画像裁 schema），
        调用光看 body 无从知道这条订阅锁没锁策略，静默丢弃只会让它以为自己的传参生效了。
        """
        token = str(sub_token or "").strip()
        async with mysql_client.get_session() as session:
            row = (await session.execute(select(KbSubscription).where(
                KbSubscription.sub_token == token,
                KbSubscription.is_deleted == 0))).scalar_one_or_none()
        if not row:
            raise ValueError("订阅不存在或已删除")
        if row.status != "ACTIVE":
            raise ValueError("订阅已停用")

        # owner 实时身份（作者停用/删除会抛错 → 翻译成订阅不可用）；DISCOVER 算授权域也要用它
        try:
            owner = await load_login_user(row.created_by)
        except ValueError as e:
            raise ValueError(f"订阅创建人身份失效：{e}")

        # 授权域：FIXED=订阅配死的 kb_ids；DISCOVER=owner 实时可见库（不被订阅定死）
        mode = _norm_scope_mode(row.kb_scope_mode)
        if mode == KB_SCOPE_DISCOVER:
            authorized = await KnowledgeBaseService.visible_ids(owner)
        else:
            authorized = _pick_kb_ids(row.kb_ids)
            if not authorized:
                raise ValueError("订阅未开放任何知识库")

        # 本次限定库：调用方传了取交集（绝不外溢到授权域之外），没传用授权域全部
        authorized_set = set(authorized)
        requested = _pick_kb_ids(req.kb_ids)
        effective = [i for i in (requested or authorized) if i in authorized_set]
        dropped_kb = [i for i in requested if i not in authorized_set]

        strat = _norm_strategy(row.strategy)
        fixed = row.strategy_mode == STRATEGY_FIXED
        # 调用方传了、但本轮压根不生效的入参（固定策略下的覆盖、订阅没开的能力开关…）
        ignored: list[str] = []

        def resolve(key: str, caller: Any) -> Any:
            """形态类入参：固定策略一律按订阅（传了也不认）；自定义传参「没传才回落订阅」。"""
            if fixed:
                if caller is not None:
                    ignored.append(key)
                return strat.get(key)
            return caller if caller is not None else strat.get(key)

        def resolve_gate(key: str, caller: Any) -> bool:
            """能力开关（重排 / 图谱增强 / 反查原文）：订阅没开这项能力，调用方就无权现场打开。

            固定策略一律按订阅值（开了就是强制启用，关不掉）；自定义传参下这颗开关
            只表示“把这项能力开放给调用方”，**默认不启用** —— agent 必须显式传 true
            才走这一路（传 false 或不传都不走），免得调用方什么都不知道就被拖进重排/
            图谱/反查原文的耗时与成本里。三颗开关同构：订阅里的值 = 开不开放，调用方
            传不传 = 本次要不要用。配套模型 id 始终取订阅里的（_check_strategy_caps 已保证
            开关开了就有模型）。
            """
            if fixed:
                if caller is not None and bool(caller) != bool(strat.get(key)):
                    ignored.append(key)
                return bool(strat.get(key))
            if not strat.get(key):
                # 订阅没开 = 调用方无权打开；但传 false / 不传本来就等价于关，不算被忽略
                if caller:
                    ignored.append(key)
                return False
            return bool(caller)

        rerank = resolve_gate("rerank", req.rerank)
        with_graph = resolve_gate("with_graph", req.with_graph)
        # 反查原文与两颗主开关完整同口径：订阅里开了才开放，开了也只是“能让 agent 选”，
        # 自定义传参下不传依旧不反查
        graph_source_chunks = resolve_gate("graph_source_chunks", req.graph_source_chunks)
        if graph_source_chunks and not with_graph:
            # 本次压根不走图谱，反查原文没有落点（订阅开了开关也算），别让它挂着当生效值
            graph_source_chunks = False
            ignored.append("graph_source_chunks")

        top_k = int(resolve("top_k", req.top_k) or 0)
        score_threshold = resolve("score_threshold", req.score_threshold)
        retrieval_mode = resolve("retrieval_mode", req.retrieval_mode)
        vector_weight = resolve("vector_weight", req.vector_weight)
        graph_depth = resolve("graph_depth", req.graph_depth)
        graph_scale = resolve("graph_scale", req.graph_scale)
        # 配套模型 id 恒取订阅值（不在调用入参里，开关开了就一定有模型）
        rerank_model_id = int(strat.get("rerank_model_id") or 0)
        chat_model_id = int(strat.get("chat_model_id") or 0)
        meta_filters = None if fixed else (req.metadata_filters or None)
        if fixed and req.metadata_filters:
            ignored.append("metadata_filters")

        eff_mode = {
            "strategyMode": STRATEGY_FIXED if fixed else STRATEGY_CUSTOM,
            "kbScopeMode": mode,
            # 本轮实际生效的三颗能力开关；openGates 是订阅开出去的那几颗（只有它们允许被覆盖）
            "gates": {"rerank": rerank, "withGraph": with_graph,
                      "graphSourceChunks": graph_source_chunks},
            "openGates": [k for k in _GATE_KEYS if strat.get(k)],
            "applied": {"topK": top_k, "retrievalMode": retrieval_mode,
                        "scoreThreshold": score_threshold, "vectorWeight": vector_weight,
                        "graphDepth": graph_depth, "graphScale": graph_scale,
                        "rerankModelId": rerank_model_id, "chatModelId": chat_model_id,
                        "metadataFilters": bool(meta_filters)},
        }

        # 先把“你传的东西我哪些没吃”写清楚，再拼检索链路自己产生的 warnings
        notes: list[str] = []
        if dropped_kb:
            notes.append(f"这些知识库不在可检索范围内，已剔除：{dropped_kb}")
        keys = list(dict.fromkeys(ignored))
        if keys:
            if fixed:
                notes.append(f"检索策略=固定(FIXED)，这些入参不生效（一律按订阅预设执行）："
                             f"{'、'.join(keys)}")
            else:
                notes.append(f"这些入参本轮没有落点，已忽略：{'、'.join(keys)}"
                             f"（能力开关要订阅里开了才开放给调用方；没走图谱时 "
                             f"graph_source_chunks 也无意义）")
        if not effective:
            return {"query": req.query, "total": 0, "hits": [], "kbIds": [],
                    "warnings": notes + ["请求的知识库不在可检索范围内（FIXED 需订阅开放库，"
                                        "DISCOVER 需创建人可见库）"],
                    "effectiveMode": eff_mode}
        if with_graph and not chat_model_id:
            raise ValueError("订阅开启了图谱增强但未配置对话模型，请在订阅策略里选择对话模型")

        hits, warnings = await RagRetrievalService.search_detail(
            owner, kb_ids=effective, query=req.query or "", image_url=req.image_url or "",
            top_k=top_k,
            score_threshold=score_threshold,
            retrieval_mode=retrieval_mode,
            vector_weight=vector_weight,
            rerank=rerank,
            rerank_model_id=rerank_model_id,
            with_graph=with_graph,
            chat_model_id=chat_model_id,
            graph_depth=graph_depth,
            graph_scale=graph_scale,
            graph_source_chunks=graph_source_chunks,
            metadata_filters=meta_filters,
            authorized_kb_ids=None)

        await KbSubscriptionService._touch_usage(row.id)
        return {"query": req.query or None, "total": len(hits), "hits": hits,
                "kbIds": effective, "warnings": notes + list(warnings or []),
                "effectiveMode": eff_mode}

    # ==================== 六-b、调用侧知识库发现（MCP tool / REST discovery 共用） ====================
    @staticmethod
    async def discover(sub_token: str) -> list[dict]:
        """凭 sub_token 列出「本次可检索的知识库」：id + 名称 + 用途边界（description）。

        授权域与 retrieve 完全同口径：FIXED=订阅 kb_ids；DISCOVER=owner 实时可见库。
        agent 拿到这份列表后，检索时自己传 kb_ids 指定范围，而不是被订阅定死。
        """
        token = str(sub_token or "").strip()
        async with mysql_client.get_session() as session:
            row = (await session.execute(select(KbSubscription).where(
                KbSubscription.sub_token == token,
                KbSubscription.is_deleted == 0))).scalar_one_or_none()
        if not row:
            raise ValueError("订阅不存在或已删除")
        if row.status != "ACTIVE":
            raise ValueError("订阅已停用")
        try:
            owner = await load_login_user(row.created_by)
        except ValueError as e:
            raise ValueError(f"订阅创建人身份失效：{e}")
        mode = _norm_scope_mode(row.kb_scope_mode)
        if mode == KB_SCOPE_DISCOVER:
            ids = await KnowledgeBaseService.visible_ids(owner)
        else:
            ids = _pick_kb_ids(row.kb_ids)
        if not ids:
            return []
        async with mysql_client.get_session() as session:
            rows = (await session.execute(select(KnowledgeBase).where(
                KnowledgeBase.kb_id.in_(set(ids)),
                KnowledgeBase.is_deleted == 0)
                .order_by(KnowledgeBase.kb_id))).scalars().all()
        return [KbSubKbResp(
            kb_id=r.kb_id, name=r.kb_name, description=r.description,
            kb_type=r.kb_type, doc_count=int(r.doc_count or 0),
            graph_enabled=bool(r.graph_enabled)).dump() for r in rows]

    # ==================== 六-c、MCP 工具 schema 画像（按订阅配置动态决入参） ====================
    @staticmethod
    async def tool_profile(sub_token: str) -> Optional[dict]:
        """给 MCP list_tools 用：回当前 token 对应订阅的入参开关（拿不到回 None）。

        三颗开关（rerank / with_graph / graph_source_chunks）完整同构：订阅里的值决定
        “开不开放给调用方”，自定义传参下都是“只开放、默认不启用”，agent 显式传 true 才走那一路，
        所以画像得把三颗都回出去（mcp_server 据此决定 graph_source_chunks 进不进 schema）。
        """
        token = str(sub_token or "").strip()
        if not token:
            return None
        async with mysql_client.get_session() as session:
            row = (await session.execute(select(KbSubscription).where(
                KbSubscription.sub_token == token,
                KbSubscription.is_deleted == 0))).scalar_one_or_none()
        if not row:
            return None
        strat = _norm_strategy(row.strategy)
        return {
            "kb_scope_mode": _norm_scope_mode(row.kb_scope_mode),
            "strategy_mode": str(row.strategy_mode or STRATEGY_FIXED).strip().upper(),
            "with_graph": bool(strat.get("with_graph")),
            "rerank": bool(strat.get("rerank")),
            "graph_source_chunks": bool(strat.get("graph_source_chunks")),
        }

    @staticmethod
    async def _touch_usage(sub_id: int) -> None:
        """刷新调用统计（最近使用时间 + 累计次数）；单独一颗、失败不影响检索结果返回。"""
        try:
            async with mysql_client.get_session() as session:
                await session.execute(update(KbSubscription).where(
                    KbSubscription.id == sub_id).values(
                    last_used_time=datetime.now(),
                    total_calls=KbSubscription.total_calls + 1))
                await session.commit()
        except Exception as e:  # noqa: BLE001
            log.error("更新订阅调用统计失败: id={}: {}", sub_id, e)

    # ==================== 内部：归属校验与序列化 ====================
    @staticmethod
    async def _require(session, login_user: dict, sub_id: int, action: str) -> KbSubscription:
        """取行 + 归属判定（个人资产：仅创建人 + ADMIN）。"""
        row = (await session.execute(select(KbSubscription).where(
            KbSubscription.id == sub_id,
            KbSubscription.is_deleted == 0))).scalar_one_or_none()
        if not row:
            raise ValueError("订阅不存在")
        if not is_admin(login_user) and row.created_by != int(login_user.get("user_id") or 0):
            raise ValueError(f"无权{action}这条订阅")
        return row

    @staticmethod
    async def _kb_name_map(session, kb_ids: list[int]) -> dict[int, str]:
        if not kb_ids:
            return {}
        rows = (await session.execute(
            select(KnowledgeBase.kb_id, KnowledgeBase.kb_name).where(
                KnowledgeBase.kb_id.in_(set(kb_ids))))).all()
        return {int(k): n for k, n in rows}

    @staticmethod
    def _to_resp(row: KbSubscription, base_url: str,
                 kb_names: dict[int, str]) -> KbSubResp:
        urls = build_call_urls(row.sub_token, row.expose_types or [], base_url)
        return KbSubResp(
            id=row.id, name=row.name, description=row.description,
            sub_token=row.sub_token, kb_ids=_pick_kb_ids(row.kb_ids),
            kb_scope_mode=_norm_scope_mode(row.kb_scope_mode),
            expose_types=list(row.expose_types or []), strategy_mode=row.strategy_mode,
            strategy=_norm_strategy(row.strategy), rate_limit=row.rate_limit,
            status=row.status, last_used_time=_fmt_dt(row.last_used_time),
            total_calls=row.total_calls, created_by=row.created_by,
            create_time=_fmt_dt(row.create_time), update_time=_fmt_dt(row.update_time),
            kb_names=[kb_names.get(i) or f"#{i}" for i in _pick_kb_ids(row.kb_ids)],
            rest_url=urls.get("rest_url"), rest_list_url=urls.get("rest_list_url"),
            mcp_urls=urls.get("mcp_urls", {}))


class KbSubCreateRespBuild:
    """新建回执装配（复用 _to_resp 的 URL 逻辑，只回必要字段）。"""

    @staticmethod
    def build(row: KbSubscription, base_url: str) -> "object":
        from service.service_rag.schemas.rag_schema import KbSubCreateResp
        urls = build_call_urls(row.sub_token, row.expose_types or [], base_url)
        return KbSubCreateResp(
            id=row.id, sub_token=row.sub_token, name=row.name,
            rest_url=urls.get("rest_url"), mcp_urls=urls.get("mcp_urls", {}))


# ==================== 调用地址装配（REST + MCP，都经网关） ====================

def build_call_urls(sub_token: str, expose_types: list[str], base_url: str) -> dict:
    """按 base_url（网关对外地址）拼 REST / MCP 调用入口，前端直接复制。

    - REST：POST {base}/api/rag/subscription-retrieve，token 走 header X-Sub-Token；
      库发现：GET {base}/api/rag/subscription-kb-list（同与 MCP list_knowledge_bases 同款）；
    - MCP ：token 优先走 header X-Sub-Token，回落 URL query ``?token=``（streamable 单次
      请求 query 够用；SSE 的 message POST 地址由服务端生成、query 不随行，故 SSE 更依赖
      header，客户端配置里带上即可）。SSE 与 Streamable 两个端点分别给出（云端托管无法被
      远程 stdio，故不给 stdio）。路径契约与 service_rag 挂载一致（见 mcp_server.py）。
    base_url 为空时给相对路径（前端用当前 origin 填写）。
    """
    base = (base_url or "").rstrip("/")
    types = _pick_expose(expose_types)
    out: dict[str, Any] = {"rest_url": None, "rest_list_url": None, "mcp_urls": {}}
    if EXPOSE_REST in types:
        out["rest_url"] = f"{base}/api/rag/subscription-retrieve"
        out["rest_list_url"] = f"{base}/api/rag/subscription-kb-list"
    if EXPOSE_MCP in types:
        out["mcp_urls"] = {
            # 尾斜杠：Mount("/mcp") 只匹配 /mcp/...，不带斜杠会被网关 307 重定向
            "streamable": f"{base}/api/rag/mcp/?token={sub_token}",
            "sse": f"{base}/api/rag/mcp-sse/sse?token={sub_token}",
        }
    return out

