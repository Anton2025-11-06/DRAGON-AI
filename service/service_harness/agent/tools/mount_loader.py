# -*- coding: utf-8 -*-
"""挂载组装统一入口：校验（use 口径）→ 三桥 → 技能种入 → MountBundle。

挂载校验与前端 picker 完全同源：可见集合 = options 四口（HarnessOptionsService
kb/skill 轻量查 + McpServerService/ToolService 的 options，全部 ACTION_USE）。
越权或已失效的挂载**静默跳过并记日志**——不炸整轮对话（快照本身不是信任
边界，真正拦住越权的是这道过滤：模型收不到工具就等于被拒）。

MountBundle 是 worker 组装期的中间产物：
- tools：三桥产出的 agentscope 工具实例（并入 Toolkit）；
- skill_paths：技能解压后的本地目录（workspace 构造参数，种入沙箱）；
- summary：挂载摘要（系统提示词追加段用，让模型知道本轮有哪些平台能力）。

本模块只被 arq worker import（同 harness_agent 的口径）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from common.common_log.log_init import log


@dataclass
class MountBundle:
    """一轮对话的平台能力挂载产物（worker 组装 Toolkit / workspace 的素材）。"""

    tools: list[Any] = field(default_factory=list)
    skill_paths: list[str] = field(default_factory=list)
    # 挂载摘要（挂载了什么给模型看）：kbNames / kbList / mcpNames / toolNames / skillNames
    # kbList 比 kbNames 多带 id 与真实描述，供系统提示如实列举、并给 kb_search 的 kb_ids 供参
    # mcpAuthPending：本轮没挂上、只差用户本人认证一遍的 MCP 连接（worker 据此发提醒帧）
    summary: dict[str, Any] = field(default_factory=dict)


async def _visible_ids(kind: str, login_user: dict) -> dict[int, str]:
    """use 口径的可见集合 {id: name}（与前端 picker 同一个数据源）。

    查询失败降级为空集合（等价于「本轮没有可挂能力」），不让一轮对话失败。
    """
    from service.service_harness.services.options_service import (
        HarnessOptionsService,
    )
    try:
        rows = await HarnessOptionsService.options(login_user, kind)
        return {int(r["id"]): str(r.get("name") or r["id"]) for r in rows}
    except Exception as e:  # noqa: BLE001
        log.warning("harness mount visible query failed: kind={} {}", kind, e)
        return {}


async def _visible_meta(kind: str, login_user: dict) -> dict[int, dict]:
    """use 口径的可见集合 {id: {name, description}}（工具描述组装用）。

    description 是 agent 选择工具的关键依据，缺失会导致模型不知道该工具能干什么。
    """
    from service.service_harness.services.options_service import (
        HarnessOptionsService,
    )
    try:
        rows = await HarnessOptionsService.options(login_user, kind)
        return {int(r["id"]): {
            "name": str(r.get("name") or r["id"]),
            "description": str(r.get("description") or "").strip(),
        } for r in rows}
    except Exception as e:  # noqa: BLE001
        log.warning("harness mount visible query failed: kind={} {}", kind, e)
        return {}


def _kept_ids(declared: list[int], visible: dict[int, Any],
              trusted: set[int]) -> list[int]:
    """挂载生效集：编排配置自带(trusted)直接放行；其余只留调用方 use 可见的。

    trusted 之外的 id（本轮页面另勾的、来自请求体）仍按可见集合过滤，防止
    伪造 id 绕过前端直推越权资源。越权/失效的记一条日志（静默跳过，不炸整轮）。
    """
    out: list[int] = []
    for raw in declared or []:
        i = int(raw)
        if i in out:
            continue
        if i in trusted or i in visible:
            out.append(i)
        else:
            log.warning("harness mount rejected: {} not in caller-visible set", i)
    return out


async def _kb_meta_unrestricted(kb_ids: list[int]) -> dict[int, dict]:
    """按 id 直取知识库 name/description（不经调用方 use 口径过滤）。

    编排配置自带、但调用方没有该库直接授权的库，仍需名字/描述把 kb_search
    工具描述拼出来——这份可见性由创建人在编排里配置，运行期不再二次校验。
    """
    ids = [int(i) for i in kb_ids or [] if i]
    if not ids:
        return {}
    from sqlalchemy import column, select, table as sql_table

    from common.common_mysql.mysql import mysql_client
    kb = sql_table("tb_knowledge_base", column("kb_id"), column("kb_name"),
                   column("description"), column("is_deleted"))
    try:
        async with mysql_client.get_session() as session:
            rows = (await session.execute(
                select(kb.c.kb_id, kb.c.kb_name, kb.c.description).where(
                    kb.c.kb_id.in_(ids), kb.c.is_deleted == 0))).mappings().all()
            return {int(r["kb_id"]): {
                "name": str(r["kb_name"] or r["kb_id"]),
                "description": str(r["description"] or "").strip(),
            } for r in rows}
    except Exception as e:  # noqa: BLE001  取不到只影响工具描述拼全，不阻断挂载
        log.warning("harness kb unrestricted meta query failed: {}", e)
        return {}


async def load_mounted(login_user: dict, mounts: dict, *,
                       trusted: Optional[dict] = None) -> MountBundle:
    """按挂载快照组装本轮平台能力（入口：run_harness_turn 组装期调用一次）。

    trusted = 编排配置自带的挂载（与 mounts 同形状）：其中的能力 id 由创建人配置，
    调用方只要过了编排准入（ensure_runnable 已卡 use/edit）即视为可用，**不再按调用方
    的 use 权限过滤**；知识库还额外登记为检索层 acl_exempt，免服务层二次可见性校验。
    mounts 里未被 trusted 覆盖的 id（本轮页面另勾的）仍走可见集合过滤。深度探索
    （非编排）不传 trusted，行为与原来一致（全部按调用方权限过滤）。
    """
    from service.service_harness.agent.tools import (
        mcp_tools, platform_tools, skill_seed,
    )
    from service.service_harness.agent.tools.kb_search_tool import (
        make_kb_search_tool,
    )

    bundle = MountBundle()
    mounts = mounts or {}
    trusted = trusted or {}
    if not any(mounts.get(key) for key in
               ("kbIds", "mcpIds", "toolIds", "skillIds")):
        return bundle

    # ---- 知识库 → kb_search 工具（一个工具覆盖全部挂载库）----
    kb_trusted = {int(i) for i in (trusted.get("kbIds") or [])}
    kb_ids = [int(i) for i in (mounts.get("kbIds") or [])]
    # 全是配置自带时省一次 ACL 可见集查询
    kb_visible = (await _visible_meta("kb", login_user)
                  if any(i not in kb_trusted for i in kb_ids) else {})
    kb_effective = _kept_ids(kb_ids, kb_visible, kb_trusted)
    if kb_effective:
        kb_meta = dict(kb_visible)
        missing = [i for i in kb_effective if i not in kb_meta]
        if missing:
            kb_meta.update(await _kb_meta_unrestricted(missing))
        # 把知识库的 description 拼进工具描述，让 agent 知道每个库是干什么的
        kb_names = {i: kb_meta[i]["name"] for i in kb_effective if i in kb_meta}
        kb_desc_parts = [f"{kb_meta[i]['name']}：{kb_meta[i]['description']}"
                         for i in kb_effective if kb_meta.get(i, {}).get("description")]
        bundle.tools.append(make_kb_search_tool(
            login_user, kb_effective, kb_names,
            kb_descriptions=kb_desc_parts,
            acl_exempt_ids=[i for i in kb_effective if i in kb_trusted]))
        bundle.summary["kbNames"] = [kb_meta[i]["name"] for i in kb_effective if i in kb_meta]
        # 带 id 与真实描述的清单：既让模型如实回答「有哪些库」（不给就会瞎编
        # kb_id/描述），也让它知道 kb_search 的 kb_ids 该填什么（多库想限定某个
        # 库才有依据，瞎猜必被白名单拒）
        bundle.summary["kbList"] = [
            {
                "id": i,
                "name": kb_meta[i]["name"],
                "description": kb_meta[i].get("description") or "",
            }
            for i in kb_effective if i in kb_meta
        ]

    # ---- MCP 连接 → 每个远端工具一个实例 ----
    mcp_trusted = {int(i) for i in (trusted.get("mcpIds") or [])}
    mcp_ids = [int(i) for i in (mounts.get("mcpIds") or [])]
    mcp_visible = (await _visible_ids("mcp", login_user)
                   if any(i not in mcp_trusted for i in mcp_ids) else {})
    mcp_effective = _kept_ids(mcp_ids, mcp_visible, mcp_trusted)
    if mcp_effective:
        # build_mcp_tools 按 id 自解析（连接名/连通性/停用），不依赖可见集；
        # 带 user_id 是因为 USER 档认证是每人一份的，挂错人的 token 就是越权
        user_id = int((login_user or {}).get("user_id") or 0)
        tools, names, pending = await mcp_tools.build_mcp_tools(mcp_effective, user_id)
        bundle.tools.extend(tools)
        if names:
            bundle.summary["mcpNames"] = names
        # 只差认证的连接单列一份：提示词要拿它告知模型「该请用户去认证」，
        # worker 还要据此发一帧让页面直接弹认证框（两者都不能把连接当成静默失效）
        if pending:
            bundle.summary["mcpAuthPending"] = pending

    # ---- 平台工具 → 每个工具一个实例 ----
    tool_trusted = {int(i) for i in (trusted.get("toolIds") or [])}
    tool_ids = [int(i) for i in (mounts.get("toolIds") or [])]
    tool_visible = (await _visible_ids("tool", login_user)
                    if any(i not in tool_trusted for i in tool_ids) else {})
    tool_effective = _kept_ids(tool_ids, tool_visible, tool_trusted)
    if tool_effective:
        tools, names = await platform_tools.build_platform_tools(tool_effective)
        bundle.tools.extend(tools)
        if names:
            bundle.summary["toolNames"] = names

    # ---- 技能 → zip 解压 → workspace skill_paths ----
    skill_trusted = {int(i) for i in (trusted.get("skillIds") or [])}
    skill_ids = [int(i) for i in (mounts.get("skillIds") or [])]
    skill_visible = (await _visible_ids("skill", login_user)
                     if any(i not in skill_trusted for i in skill_ids) else {})
    skill_effective = _kept_ids(skill_ids, skill_visible, skill_trusted)
    if skill_effective:
        paths, names = await skill_seed.seed_skills(login_user, skill_effective)
        bundle.skill_paths.extend(paths)
        if names:
            bundle.summary["skillNames"] = names

    log.info("harness mounts loaded: kb={} mcp={} tool={} skill={} tools={}",
             kb_effective, mcp_effective, tool_effective, skill_effective,
             len(bundle.tools))
    return bundle
