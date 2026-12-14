# -*- coding: utf-8 -*-
"""智能体编排流水线运行时（团队/目标/SOP 三模式，agentscope pipeline 真实执行）。

worker（arq_tasks.tasks.harness_pipeline.run_pipeline_turn）在一轮里这样用它：
1. plan()：把 runtime_config 的拓扑快照拆成「参与者清单」——每人带 Redis state
   键（agent_id/session）、唯一 Agent.name、system_prompt、mounts、流水线接线；
2. 逐参与者 load_mounted 收集全部 skill_paths → attach_workspace 一次（团队/目标/
   SOP 全部成员共享该用户单一沙箱工作区，天然共用，计划 §5）；
3. build_pipeline_stream()：按 plan 恢复各 state（共用 state 的模式同组只恢复一份）、
   逐参与者 build_model + 参数化 build_agent，组装 TeamPipeline / GoalPipeline /
   SOPEngine，返回 (stream, primary, persist_specs)；
4. worker 消费 stream（与深度探索同一套事件→帧转换）+ 收尾把各 state 写回 Redis。

长期记忆只给「面向用户、接触事实」那一路（participant 的 memory_owner 标记）：
团队 leader、目标 executor、SOP 各步 executor 装，子成员与检查者不装。三个原因：
- 成本：记忆段是 ~300 行提示词 + 每 Agent 两次沙箱 round-trip（建目录/读索引）
  + 每轮一次并发检索 LLM 调用，按参与人数放大；目标模式还有 max_iters 循环；
- 竞态：TeamPipeline 同组成员并发跑（_team_pipeline 里的 asyncio.gather），而全员
  共用同一只沙箱，多个写者同写一份 /workspace/Memory/MEMORY.md 会互相覆盖；
- 命中率：检索 query 取本轮 inputs，成员收到的是 leader 转派的任务描述、不是用户
  原话，拿它选记忆文件基本白烧（检查者职责是判定，用户偏好只会污染判定）。
代价：只装了记忆的成员才会写记忆，其他人干活的发现不会入库——要记住的东西
得经 leader/executor 那一手。

AgentState 键隔离与各模式语义（计划 §5，用户明确要求）：
- 团队：主 Agent 一份 state（orch_team_{cid}_leader / str(sid)），子 Agent 各按
  主session_id + ":" + index 独立一份（并发绝不能共用，一成员一份）；
- 目标：executor 与 verifier 共用一份 state（顺序执行语义下成立）；
- SOP：流程所有节点共用一份 state（同上）。
"""
from __future__ import annotations

from typing import Any, Optional

DEFAULT_MAX_ITERS = 200

# 保存编排时给空名角色填的英文占位（orch_team_service._ensure_named /
# orch_goal_service._build_snapshots）：它们不是用户起的名字，展示时不算自定义名
PLACEHOLDER_ROLES = ("leader", "member_", "executor", "verifier")


def _is_placeholder(name: str) -> bool:
    """快照 name 是不是保存时自动填的英文占位（leader / member_0 / executor_3…）。

    只认「完全等于」或「前缀后面紧跟数字/下划线」：直接 startswith 会把
    "leader 调度中枢" 这类用户真起的名字一起判成没起名。
    """
    for role in PLACEHOLDER_ROLES:
        if name == role:
            return True
        if name.startswith(role) and (name[len(role)] == "_" or name[len(role)].isdigit()):
            return True
    return False


def _role_label(snapshot: dict, fallback: str) -> str:
    """角色快照 → 给用户看的名字（没起名时用中文角色名兜底，不把占位符丢回界面）。"""
    name = str((snapshot or {}).get("name") or "").strip()
    if not name or _is_placeholder(name):
        return fallback
    return name[:64]


def plan(mode: str, cfg: dict, session_id: int) -> dict:
    """把 runtime_config 拓扑快照拆成参与者清单 + 流水线接线（纯计算，无 IO）。

    返回 {participants:[...], pipeline:{...}, primary_id:str}；participants 每项：
      id / agent_id_key / session_key / state_group(可空) / agent_name / label /
      system_prompt / mounts / description / subject / max_attempts / memory_owner。
    ``agent_name`` 是 agentscope 侧的参与者标识（带配置 id，保证唯一），``label``
    才是执行链路面板上显示的那个名字；``memory_owner`` 判该参与者装不装长期记忆
    （口径见模块头，缺省 False 即不装）。
    """
    cid = int(cfg.get("config_id") or 0)
    sid = str(session_id)
    if mode == "team":
        return _plan_team(cid, sid, cfg)
    if mode == "goal":
        return _plan_goal(cid, sid, cfg)
    if mode == "sop":
        return _plan_sop(cid, sid, cfg)
    raise ValueError(f"未知的编排流水线模式: {mode}")


def _participant(*, id_: str, agent_id_key: str, session_key: str, agent_name: str,
                 snapshot: dict, state_group: Optional[str] = None,
                 description: str = "", subject: str = "", max_attempts: int = 3,
                 label: str = "", memory_owner: bool = False) -> dict:
    snapshot = snapshot or {}
    return {
        "id": id_, "agent_id_key": agent_id_key, "session_key": session_key,
        "state_group": state_group, "agent_name": agent_name, "label": label,
        "system_prompt": snapshot.get("system_prompt"),
        "mounts": snapshot.get("mounts") or {},
        # 角色自带挂载（编排创建人配）：worker 侧免调用方权限过滤
        "trusted": snapshot.get("trusted") or {},
        "description": description or snapshot.get("description") or "",
        "subject": subject, "max_attempts": max_attempts,
        # 谁装长期记忆（只给面向用户/接触事实的角色，见模块头）
        "memory_owner": bool(memory_owner),
    }


def _plan_team(cid: int, sid: str, cfg: dict) -> dict:
    leader_snap = cfg.get("leader") or {}
    members = cfg.get("members") or []
    leader = _participant(id_="leader", agent_id_key=f"orch_team_{cid}_leader",
                          session_key=sid, agent_name=f"leader_{cid}",
                          snapshot=leader_snap, label=_role_label(leader_snap, "队长"),
                          # 只有队长直接接用户消息，记忆只给它（子成员并发同写会串）
                          memory_owner=True)
    participants = [leader]
    member_ids = []
    for m in members:
        index = int(m.get("index") if m.get("index") is not None else len(member_ids))
        mid = f"member:{index}"
        member_ids.append(mid)
        participants.append(_participant(
            id_=mid, agent_id_key=f"orch_team_{cid}_member",
            # 子 Agent 各按 主session_id:index 独立一份 state（并发不能共用）
            session_key=f"{sid}:{index}", agent_name=f"member_{cid}_{index}",
            snapshot=m, description=m.get("description") or "",
            label=_role_label(m, f"成员{index + 1}")))
    return {"participants": participants, "primary_id": "leader",
            "pipeline": {"kind": "team", "leader_id": "leader", "member_ids": member_ids,
                         "reset_members": bool(cfg.get("reset_members", True))}}


def _plan_goal(cid: int, sid: str, cfg: dict) -> dict:
    # executor 与 verifier 共用一份 state（同 agent_id_key/session_key/state_group）
    executor_snap = cfg.get("executor") or {}
    verifier_snap = cfg.get("verifier") or {}
    executor = _participant(id_="executor", agent_id_key=f"orch_goal_{cid}",
                            session_key=sid, agent_name=f"executor_{cid}",
                            snapshot=executor_snap, state_group="shared",
                            label=_role_label(executor_snap, "执行者"),
                            # 执行者才是干活、接触事实与用户目标那一方
                            memory_owner=True)
    verifier = _participant(id_="verifier", agent_id_key=f"orch_goal_{cid}",
                            session_key=sid, agent_name=f"verifier_{cid}",
                            snapshot=verifier_snap, state_group="shared",
                            label=_role_label(verifier_snap, "检查者"),
                            # 检查者只判达成，用户偏好注入对它无价值且污染判定
                            memory_owner=False)
    return {"participants": [executor, verifier], "primary_id": "executor",
            "pipeline": {"kind": "goal", "executor_id": "executor", "verifier_id": "verifier",
                         "max_iters": int(cfg.get("max_iters") or 10),
                         "max_retries": int(cfg.get("max_retries") or 3)}}


def _plan_sop(cid: int, sid: str, cfg: dict) -> dict:
    # 流程所有节点共用一份 state：同 agent_id_key/session_key/state_group="shared"
    participants = []
    steps = []
    for i, step in enumerate(cfg.get("steps") or []):
        exec_id, ver_id = f"step{i}:exec", f"step{i}:ver"
        exec_snap = step.get("executor") or {}
        participants.append(_participant(
            id_=exec_id, agent_id_key=f"orch_sop_{cid}", session_key=sid,
            agent_name=f"sop{cid}_step{i}_exec", snapshot=exec_snap,
            state_group="shared", subject=step.get("subject") or f"step{i}",
            description=step.get("description") or "",
            max_attempts=int(step.get("max_attempts") or 3),
            label=_role_label(exec_snap, f"节点{i + 1}执行者"),
            # 各步执行者都装：SOP 是顺序流（同刻只有一个节点在跑），多装
            # 不引入并发写竞态，而它们才是各自接触事实的那一方
            memory_owner=True))
        ver = None
        if step.get("verifier"):
            ver_snap = step["verifier"]
            participants.append(_participant(
                id_=ver_id, agent_id_key=f"orch_sop_{cid}", session_key=sid,
                agent_name=f"sop{cid}_step{i}_ver", snapshot=ver_snap,
                state_group="shared",
                label=_role_label(ver_snap, f"节点{i + 1}检查者"),
                # 检查者不装（与目标模式同一口径）
                memory_owner=False))
            ver = ver_id
        steps.append({"subject": step.get("subject") or f"step{i}",
                      "description": step.get("description") or "",
                      "max_attempts": int(step.get("max_attempts") or 3),
                      "executor_id": exec_id, "verifier_id": ver})
    if not steps:
        raise ValueError("SOP 至少需要一个流程节点")
    return {"participants": participants, "primary_id": steps[0]["executor_id"],
            "pipeline": {"kind": "sop", "name": cfg.get("name") or "sop", "steps": steps}}


async def build_pipeline_stream(plan_result: dict, *, storage: Any, user_key: str,
                                workspace: Any, login_user: dict,
                                mounted_map: dict, inputs: Any) -> dict:
    """按 plan 恢复 state → 建各 Agent → 组装流水线，返回 {stream, primary, persist}。

    mounted_map：participant.id → load_mounted 产出的 MountBundle（run_pipeline_turn 侧
    预先加载，避免二次种技能）；inputs：本轮喂给流水线的消息（UserMsg）。
    """
    from agentscope.app.storage import RedisStorage  # noqa: F401  仅确保依赖可用
    from agentscope.pipeline import GoalPipeline, TeamMember, TeamPipeline
    from agentscope.sop import SOP, SOPEngine, SOPStep
    from agentscope.state import AgentState

    from service.service_harness.agent.harness_agent import build_agent
    from service.service_harness.agent.model_factory import build_model

    participants = plan_result["participants"]
    primary_id = plan_result["primary_id"]

    # 1) 按 state_group 恢复 state：共用一组只恢复一份，其余成员复用同一对象
    states: dict[str, AgentState] = {}
    for p in participants:
        gk = p["state_group"] or p["id"]
        if gk not in states:
            record = await storage.get_session(user_id=user_key, agent_id=p["agent_id_key"],
                                               session_id=p["session_key"])
            states[gk] = record.state if record and record.state else AgentState()

    # 2) 逐参与者建 Agent（模型/挂载按各自快照，state 取所属组的那一份）
    agents: dict[str, Any] = {}
    for p in participants:
        bundle = mounted_map.get(p["id"])
        model, _ = await build_model(int((p["mounts"] or {}).get("modelId") or 0))
        agents[p["id"]] = await build_agent(
            states[p["state_group"] or p["id"]], workspace, model,
            mounted_tools=bundle.tools if bundle else None,
            mount_summary=bundle.summary if bundle else None,
            system_prompt=p["system_prompt"], agent_name=p["agent_name"],
            max_iters=DEFAULT_MAX_ITERS,
            # 长期记忆按角色装（plan 阶段定的 memory_owner，缺字段即不装）
            enable_memory=bool(p.get("memory_owner")))

    # 3) 组装流水线并生成事件流
    meta = plan_result["pipeline"]
    if meta["kind"] == "team":
        members = [TeamMember(agent=agents[mid],
                              description=_member_desc(participants, mid))
                   for mid in meta["member_ids"]]
        pipeline = TeamPipeline(leader=agents[meta["leader_id"]], members=members,
                                reset_members=meta["reset_members"])
    elif meta["kind"] == "goal":
        pipeline = GoalPipeline(executor=agents[meta["executor_id"]],
                                verifier=agents[meta["verifier_id"]],
                                max_iters=meta["max_iters"], max_retries=meta["max_retries"])
    else:  # sop
        steps = [SOPStep(subject=s["subject"], description=s["description"],
                         executor=agents[s["executor_id"]],
                         verifier=agents[s["verifier_id"]] if s["verifier_id"] else None,
                         max_attempts=s["max_attempts"]) for s in meta["steps"]]
        pipeline = SOPEngine(SOP(name=meta["name"], steps=steps))

    # 4) 收尾写回清单：按 state_group 去重（共用 state 只写一次）
    seen: set = set()
    persist: list[tuple] = []
    for p in participants:
        gk = p["state_group"] or p["id"]
        if gk in seen:
            continue
        seen.add(gk)
        persist.append((p["agent_id_key"], p["session_key"], states[gk]))
    return {"stream": pipeline.reply_stream(inputs), "primary": agents[primary_id],
            "agents": agents, "persist": persist, "pipeline": pipeline}


def _member_desc(participants: list, member_id: str) -> str:
    for p in participants:
        if p["id"] == member_id:
            return p.get("description") or p.get("agent_name") or member_id
    return member_id
