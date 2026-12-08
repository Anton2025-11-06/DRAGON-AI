# -*- coding: utf-8 -*-
"""知识评测执行体（RAGAS）：供 ARQ ragflow 任务调用，跑一次 run 的全部问答对。

三段流水（对每个问答对）
------------------------
1. **召回**：与检索页同一套门面（``_SearchRunner`` + ``qa_context``），只是登录态换成
   run 创建者 + ADMIN 系统态——worker 没有请求上下文，而 create_run 已经对该库卡过
   eval ACL，这里按 ``[kb_id]`` 白名单裸查即可（不走 use/view 档，避免非本人库被剔空）。
2. **生成**：召回拼成 ``build_rag_qa_prompt`` 后交「生成答案的对话模型」（页选的，不用库表
   chat_model_id），得到本次答案。
3. **打分**：汇总所有问答对的 ``SingleTurnSample`` 交给 ``ragas.evaluate``，五个指标一次算完
   （裁判模型 + 相似度模型都是页选的）。ragas 是同步接口且内部自起事件循环，放
   ``asyncio.to_thread`` 里跑；适配层带着主管线解析好的 config，打分线程不碰 MySQL。
   裁判调用在非流式路径**强制关思考**（由适配层显式传 thinking=False，是否真外发
   enable_thinking=False 取决于模型层对 supports_thinking 的闸门）；收口前打一条「分段
   耗时 + 裁判/向量调用次数」日志，便于定位五个指标里慢在哪条腿。

并发与容错
----------
- 外层 ``asyncio.Semaphore(EVAL_CONCURRENCY)`` 并发逐问答对做「召回+生成」（用户要求并发查询）；
  ragas 内部打分另有自己的并发，不在这一层控制。
- 召回+生成阶段每完成一条就单独落库该条的 partial（答案/召回片段/两段耗时）并把 run.done_pairs
  原子 +1、独立 commit：进度条与详情页因此能「一条条爬坡」，不必等整场跑完。已生成待打分的条
  置 GENERATED（展开即可看答案与召回），五项得分仍等末尾整批打分后才有（用户选定保留整批打分）。
- 单个问答对失败（没召回到资料、模型报错、没拿到分）只把该 item 置 FAILED + error，不整单失败。
- run 的终态与计数只看**拿到分的条数**：至少一条出分就 DONE（收口时 done_pairs 按实际 DONE 条数
  复核纠回，部分失败把条数与首条原因写进 run.error），一条都没出分就 FAILED。打分段整段不可用时，
  列表不能还顶着「已完成」，而「召回+生成成功」的条数不能当完成数用（那正是两边对不上的来源）。
  爬坡期 done_pairs 短暂为「召回+生成完成数」，以收口时的出分数为准。
- 计数回读库里的条项状态，不按本轮跑过的条累加：一个只补跑部分条项的 run 重跑时，
  之前已落结果的条项照样算数（与 _metric_avgs_map 只认 DONE 的口径一致）。
"""
from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Optional

from sqlalchemy import func, select, update

from common.common_constants import rag_constant as RC
from common.common_log.log_init import log
from common.common_mysql.mysql import mysql_client
from common.common_utils.unicode_util import fix_surrogates
from service.service_rag.models.kb_entity import RagEvalItem, RagEvalRun
from service.service_rag.schemas.rag_schema import RetrieveReq
from service.service_rag.services import rag_settings as settings
from service.service_rag.services.ragas_adapter import (
    ScoringStats, build_embeddings, build_judge_llm, build_relevancy_metric)
from service.service_rag.services.rag_model import RagModelService
from service.service_rag.services.retrieval_service import RagRetrievalService, qa_context

_METRIC_ATTRS = [
    RC.EVAL_METRIC_FAITHFULNESS, RC.EVAL_METRIC_ANSWER_RELEVANCY,
    RC.EVAL_METRIC_CONTEXT_PRECISION, RC.EVAL_METRIC_CONTEXT_RECALL,
    RC.EVAL_METRIC_ANSWER_CORRECTNESS,
]


def _sys_login_user(run: RagEvalRun) -> dict:
    """run 创建者的系统态登录载荷：user_id 用归属人（审计如实），roles 给 ADMIN 旁路检索白名单。"""
    return {
        "user_id": int(run.created_by or 0),
        "dept_id": int(run.owner_dept_id or 0),
        "roles": ["ADMIN"],
        "permissions": [],
    }


def _clean_score(value: Any) -> Optional[float]:
    """ragas 指标值归一：None / NaN → None，其余转 float（保留 4 位）。"""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f):
        return None
    return round(f, 4)


async def _recall_and_generate(run: RagEvalRun, item: RagEvalItem, login_user: dict,
                               gen_config) -> dict:
    """一个问答对的「召回 + 生成」：返回 contexts / answer / 两段耗时；失败抛异常由上层捕获。"""
    req = RetrieveReq(
        kb_ids=[run.kb_id], query=item.question, top_k=run.top_k,
        score_threshold=float(run.score_threshold or 0.0), mode=run.retrieval_mode,
        with_graph=bool(run.with_graph), chat_model_id=run.generation_model_id,
        graph_depth=int(run.graph_depth or 0) or None,
        graph_scale=int(run.graph_scale or 0) or None,
        graph_source_chunks=bool(run.graph_source_chunks))
    runner = RagRetrievalService._runner(login_user, req)
    rows = await runner.execute()
    took_recall_ms = int(runner.took_ms or 0)

    # content 与 answer 都要先清掉落单代理字符：contexts 是 JSON 列，MySQL 写前会校验
    # UTF-8，半截代理直接抛 (3140) Invalid JSON text 崩掉整行回填；同一份文本还会喂给
    # ragas 打分的裁判调用（SDK 按 UTF-8 编码请求体），脏字符会让这一条整段打分失败。
    contexts = [{"content": fix_surrogates(str(r.get("content") or "")),
                 "score": float(r.get("score") or 0.0),
                 "recall": str(r.get("recall") or "CHUNK"),
                 "kb_id": int(r.get("kb_id") or 0),
                 "doc_id": int(r.get("doc_id") or 0),
                 "chunk_id": int(r.get("chunk_id") or 0)}
                for r in rows if str(r.get("content") or "").strip()]
    context_text = qa_context(rows, runner.graph)
    if not context_text:
        raise ValueError("没有召回到可用资料，无法生成答案（确认该库已解析完成、阈值别太高）")

    prompt = settings.build_rag_qa_prompt(item.question, context_text)
    t0 = time.perf_counter()
    answer = fix_surrogates(await RagModelService.chat(gen_config, prompt))
    took_generate_ms = int((time.perf_counter() - t0) * 1000)
    return {"contexts": contexts, "answer": answer,
            "took_recall_ms": took_recall_ms, "took_generate_ms": took_generate_ms}


async def _score_samples(samples: list[dict], judge_config, embed_config,
                         stats: Optional[ScoringStats] = None) -> list[dict]:
    """把问答对交给 ragas 打分（走 ``aevaluate``，就跑在 worker 当前这个事件循环里）。

    不是「同步接口另起一个 loop」：正因为同循环，指标里的 ``await`` 才能直接复用本仓绑在
    主循环上的 httpx 连接池（见 ragas_adapter 里同步入口为何明确拒绝），也正因为同循环，
    指标里任何**同步**发起的模型调用都会走到 NotImplementedError 上。

    返回与 ``samples`` 同序的指标字典列表（已经 _clean_score 归一，缺项为 None）。
    ragas 导入/接口异常在这里原样抛出，由调用方兜成「指标全 NULL」而不是推翻整场评测。
    单个指标自己抛的异常 ragas 不会往上送（Executor 吞成 np.nan 只打一行不带指标名的
    Job[N] 日志），所以一项失败不连带其余四项，但也因而看不见——下面统一摊开说。

    必须显式传 RunConfig：ragas 不传就用 ``RunConfig()``，其 timeout=180 是**逐任务**
    （一行×一个指标）的硬顶，而 context_precision 内部对召回的每一片串行调一次裁判，
    top_k 片就是 top_k 次——拿默认值时稍大一点的 top_k 或稍慢一点的裁判模型都会整列超时。
    """
    from ragas import aevaluate
    from ragas.dataset_schema import EvaluationDataset, SingleTurnSample
    from ragas.metrics import (_AnswerCorrectness, _Faithfulness,
                               _LLMContextPrecisionWithReference, _LLMContextRecall)
    from ragas.run_config import RunConfig

    built = [SingleTurnSample(user_input=s["user_input"],
                              retrieved_contexts=s["retrieved_contexts"],
                              response=s["response"],
                              reference=s.get("reference") or "")
             for s in samples]
    dataset = EvaluationDataset(samples=built)
    # (指标对象, 本仓指标键) 成对声明：ragas 结果 DataFrame 的列键就是 metric.name
    # （evaluation.py：``s[m.name] = ...``），而它和本仓常量并不同名——0.4.3 里
    # _LLMContextPrecisionWithReference 的 name 是 llm_context_precision_with_reference，
    # 按 EVAL_METRIC_CONTEXT_PRECISION 去取列会让精确率永远拿到 None（页面永远是「—」，
    # 日志里一个错都不报）。键从对象上读，不写死名字，ragas 改名时至少不会静默错配。
    wanted = [(_Faithfulness(), RC.EVAL_METRIC_FAITHFULNESS),
              # 相关性用异步改写版：ragas 原指标同步调向量，在本仓的适配层上会被拒
              (build_relevancy_metric(), RC.EVAL_METRIC_ANSWER_RELEVANCY),
              (_LLMContextPrecisionWithReference(), RC.EVAL_METRIC_CONTEXT_PRECISION),
              (_LLMContextRecall(), RC.EVAL_METRIC_CONTEXT_RECALL),
              (_AnswerCorrectness(), RC.EVAL_METRIC_ANSWER_CORRECTNESS)]
    metrics = [m for m, _ in wanted]
    llm = build_judge_llm(0, label="裁判模型", config=judge_config, stats=stats)
    embeddings = build_embeddings(0, label="相似度向量模型", config=embed_config, stats=stats)
    result = await aevaluate(dataset, metrics=metrics, llm=llm, embeddings=embeddings,
                             run_config=RunConfig(
                                 timeout=max(1.0, float(RC.EVAL_SCORE_TIMEOUT))))
    # to_pandas 的行序与 dataset 一致；缺列（某指标整场没算出来）按 None 处理
    key_of = {m.name: attr for m, attr in wanted}
    records = result.to_pandas().to_dict("records")
    if records:
        missing = [k for k in key_of if k not in records[0]]
        if missing:
            # 拿不到列就不是取名对不上（ragas 改过两次名），日志里留一句实际列名，
            # 别再让页面只剩一个说不清为什么的「—」
            log.warning("RAGAS 结果缺少指标列 {}（实际列：{}）", missing,
                        list(records[0].keys()))
    out: list[dict] = []
    for rec in records:
        row = {attr: None for attr in _METRIC_ATTRS}
        for ragas_name, attr in key_of.items():
            if ragas_name in rec:
                row[attr] = _clean_score(rec[ragas_name])
        out.append(row)
    # 把「哪一项在几行上没算出来」摊开说：ragas 只留一行 Job[N]，既不说是哪个指标
    # 也不说为什么，页面上就只能看到一个无从查起的「—」
    lost = {RC.EVAL_METRIC_LABELS[attr]: sum(1 for r in out if r[attr] is None)
            for attr in _METRIC_ATTRS}
    if any(lost.values()):
        log.warning("RAGAS 打分缺项（共 {} 行）：{}；缺项多为单行打分超过 {}s 上限"
                    "（裁判模型太慢、top_k 太大，或该模型登记了 supports_thinking 却没真关住思考）",
                    len(out),
                    "、".join(f"{name} 缺 {cnt} 行" for name, cnt in lost.items() if cnt),
                    int(RC.EVAL_SCORE_TIMEOUT))
    return out


async def execute(run_id: int) -> None:
    """跑一次评测运行：召回+生成（并发）→ ragas 打分 → 逐 item 回填 → run 收口。

    总耗时口径：进本函数即 worker 已把任务从 Redis 取走，started 到收口的墙钟差
    落 run.total_latency_ms（含整段执行：并发召回+生成、ragas 打分、回填落库），
    成功与意外失败两条收口路径都落；worker 外的兜底失败（runner 没起来）不落，
    保持 0 与「根本没跑过」一致。
    """
    started = time.perf_counter()
    async with mysql_client.get_session() as session:
        run = (await session.execute(
            select(RagEvalRun).where(RagEvalRun.run_id == int(run_id)))).scalar_one_or_none()
        if run is None:
            log.warning("评测运行不存在，跳过: run_id={}", run_id)
            return
        if run.status not in (RC.EVAL_STATUS_PENDING, RC.EVAL_STATUS_RUNNING):
            log.info("评测运行已是终态，跳过: run_id={} status={}", run_id, run.status)
            return
        items = list((await session.execute(
            select(RagEvalItem).where(RagEvalItem.run_id == run.run_id,
                                      RagEvalItem.status == RC.EVAL_ITEM_PENDING)
            .order_by(RagEvalItem.item_id.asc()))).scalars().all())
        run_ref = run

    try:
        await _run(run=run_ref, items=items, started=started)
    except Exception as e:  # noqa: BLE001  整体兜底：把意外写成 run 级 FAILED，不让 worker 任务裸抛
        log.error("评测运行整体失败: run_id={}: {}", run_id, e)
        reason = str(e)[:1000]
        async with mysql_client.get_session() as session:
            await session.execute(update(RagEvalRun).where(
                RagEvalRun.run_id == int(run_id)).values(
                status=RC.EVAL_STATUS_FAILED, error=reason,
                total_latency_ms=int((time.perf_counter() - started) * 1000)))
            # 还没跑到的条项一并收口：详情里留着一行 PENDING 看着像还在排队，
            # 而这一场其实已经不会再有人去跑它了（爬坡期已写成 GENERATED 的条同样
            # 不会再被打分回填，一并扫成 FAILED，否则整场失败后详情里会残留死态的「待打分」）
            await session.execute(update(RagEvalItem).where(
                RagEvalItem.run_id == int(run_id),
                RagEvalItem.status.in_(
                    [RC.EVAL_ITEM_PENDING, RC.EVAL_ITEM_GENERATED])).values(
                status=RC.EVAL_ITEM_FAILED, error=reason))
            await session.commit()


async def _run(*, run: RagEvalRun, items: list[RagEvalItem], started: float) -> None:
    run_id = run.run_id
    login_user = _sys_login_user(run)
    gen_config = await RagModelService.require_config(run.generation_model_id, "生成答案的对话模型")

    async with mysql_client.get_session() as session:
        await session.execute(update(RagEvalRun).where(
            RagEvalRun.run_id == run_id).values(status=RC.EVAL_STATUS_RUNNING))
        await session.commit()

    sem = asyncio.Semaphore(max(1, RC.EVAL_CONCURRENCY))
    # 逐条落库共持一把锁串行：done_pairs 原子自增 + 单行 update，既让进度爬坡，
    # 又不让并发收尾的协程互相踩 run 行（同场最多 5 个协程几乎同时跑完）
    persist_lock = asyncio.Lock()
    work: list[dict] = []

    async def _persist_partial(entry: dict) -> None:
        """召回+生成一完成就单独落这一条的 partial（答案/上下文/两段耗时）并给进度 +1。

        与末尾的整批打分回填分开提交：这里只让人实时看到「这一对已跑完、能展开看答案
        与召回」，五项得分要等 ragas 整批算完才有（用户选定保留整批打分）。成功→
        GENERATED（待打分），失败→FAILED；done_pairs 两种都算「处理过 +1」，run 收口
        时再用实际出分（DONE）条数复核纠回。DB 写放在 sem 外，不占召回/生成的并发槽。
        """
        item = entry["item"]
        sample = entry["sample"]
        values = {
            "generated_answer": (entry.get("answer") if sample else None),
            "contexts": (entry.get("contexts") if sample else None),
            "took_recall_ms": int(entry.get("took_recall_ms") or 0),
            "took_generate_ms": int(entry.get("took_generate_ms") or 0),
        }
        if sample is not None:
            values["status"] = RC.EVAL_ITEM_GENERATED
            values["error"] = None
        else:
            values["status"] = RC.EVAL_ITEM_FAILED
            values["error"] = entry.get("error")
        async with persist_lock:
            async with mysql_client.get_session() as session:
                await session.execute(update(RagEvalItem).where(
                    RagEvalItem.item_id == item.item_id).values(**values))
                # 完成一条（无论成败）进度 +1：列表达式原子自增，避开读改写的并发竞态
                await session.execute(update(RagEvalRun).where(
                    RagEvalRun.run_id == run_id).values(
                    done_pairs=RagEvalRun.done_pairs + 1))
                await session.commit()

    async def _one(item: RagEvalItem) -> None:
        entry = {"item": item, "sample": None, "error": None,
                 "took_recall_ms": 0, "took_generate_ms": 0, "contexts": []}
        async with sem:
            try:
                res = await _recall_and_generate(run, item, login_user, gen_config)
                entry.update(res)
                entry["sample"] = {
                    "user_input": item.question,
                    "retrieved_contexts": [c["content"] for c in res["contexts"]],
                    "response": res["answer"],
                    "reference": item.reference or "",
                }
            except Exception as e:  # noqa: BLE001  单对失败只记在这一行
                # error 会写进 VARCHAR 列并可能拼进 run.error，模型报错原文里若带脏
                # 代理字符同样过不了 MySQL 的 UTF-8 校验，落库前先清一遍
                entry["error"] = fix_surrogates(str(e)[:1000])
        await _persist_partial(entry)
        work.append(entry)

    phase1_started = time.perf_counter()
    await asyncio.gather(*[_one(i) for i in items])
    phase1_wall_ms = int((time.perf_counter() - phase1_started) * 1000)
    # gather 完成顺序不定，按 item_id 复原与入参同序（打分结果逐行回填要对得上）
    order = {it.item_id: idx for idx, it in enumerate(items)}
    work.sort(key=lambda w: order.get(w["item"].item_id, 0))

    scored = [w for w in work if w["sample"] is not None]
    score_rows: list[dict] = []
    took_score_total_ms = 0
    stats = ScoringStats()
    if scored:
        judge_config = await RagModelService.require_config(run.judge_model_id, "裁判模型")
        embed_config = await RagModelService.require_config(run.embed_model_id, "相似度向量模型")
        t0 = time.perf_counter()
        try:
            score_rows = await _score_samples([w["sample"] for w in scored], judge_config,
                                              embed_config, stats=stats)
        except Exception as e:  # noqa: BLE001  打分段失败不推翻召回与生成
            log.error("RAGAS 打分失败: run_id={}: {}", run_id, e)
            for w in scored:
                w["error"] = fix_surrogates(f"打分失败：{str(e)[:400]}")
            score_rows = []
        took_score_total_ms = int((time.perf_counter() - t0) * 1000)
        # 分段耗时 + 裁判调用计数：把「慢在哪」摊开——召回段/生成段各自的累计时长、
        # 召回+生成墙钟、打分段墙钟；打分段再拆裁判/向量各自的调用数与累计时长
        # （并发下累计时长反映模型侧总开销而非墙钟），每条均值直接暴露
        # context_precision 这类逐召回片扇出的量级。
        per_row_llm = round(stats.llm_calls / len(scored), 1)
        avg_llm_ms = int(stats.llm_total_ms / stats.llm_calls) if stats.llm_calls else 0
        log.info("评测分段耗时: run_id={} 打分行={}/{} 并发={} 召回累计={}ms 生成累计={}ms "
                 "召回+生成墙钟={}ms 打分墙钟={}ms 裁判调用={}次(每条≈{}次,累计={}ms,均={}ms/次) "
                 "向量调用={}次(累计={}ms) 裁判关思考={}",
                 run_id, len(scored), len(items), max(1, RC.EVAL_CONCURRENCY),
                 sum(int(w.get("took_recall_ms") or 0) for w in work),
                 sum(int(w.get("took_generate_ms") or 0) for w in work),
                 phase1_wall_ms, took_score_total_ms,
                 stats.llm_calls, per_row_llm, stats.llm_total_ms, avg_llm_ms,
                 stats.embed_calls, stats.embed_total_ms,
                 bool(getattr(judge_config, "supports_thinking", False)))

    per_score_ms = int(took_score_total_ms / len(scored)) if scored else 0

    # 回填：逐 item 落五指标 + 三段耗时 + 状态，再按实底的条项状态收 run 的终态
    scored_idx = 0
    async with mysql_client.get_session() as session:
        for w in work:
            item = w["item"]
            sample = w["sample"]
            metrics: dict[str, Any] = {m: None for m in _METRIC_ATTRS}
            status = RC.EVAL_ITEM_FAILED
            error = w.get("error")
            took_score_ms = 0
            if sample is not None:
                if score_rows and scored_idx < len(score_rows):
                    row = score_rows[scored_idx]
                    scored_idx += 1
                    metrics = {m: _clean_score(row.get(m)) for m in _METRIC_ATTRS}
                    took_score_ms = per_score_ms
                    # 打分跑通就算这条完成：个别指标缺值用 NULL 表达，不再另设状态
                    status = RC.EVAL_ITEM_DONE
                    error = None
                elif not error:
                    # 召回与生成都成了、却没轮到打分结果（ragas 返回行数少于样本数）：
                    # 失败必须带原因，否则详情里只剩一个说不清为什么的「失败」
                    error = "打分段没有返回这一条的结果"
            w["status"] = status
            w["error"] = error
            values = {
                "generated_answer": (w.get("answer") if sample else None),
                "contexts": (w.get("contexts") if sample else None),
                "took_recall_ms": int(w.get("took_recall_ms") or 0),
                "took_generate_ms": int(w.get("took_generate_ms") or 0),
                "took_score_ms": took_score_ms,
                "status": status, "error": error,
                **metrics,
            }
            await session.execute(update(RagEvalItem).where(
                RagEvalItem.item_id == item.item_id).values(**values))
        # 计数以库里这一场实际的条项状态为准（含本次未重跑的历史结果），不拿本轮 work 累加
        counts = {str(st): int(cnt) for st, cnt in (await session.execute(
            select(RagEvalItem.status, func.count()).where(
                RagEvalItem.run_id == run_id).group_by(RagEvalItem.status))).all()}
        done_pairs = counts.get(RC.EVAL_ITEM_DONE, 0)
        failed_pairs = counts.get(RC.EVAL_ITEM_FAILED, 0)
        # 总数用 run 行上的快照（建 run 时就落定），拿不到才回落到实际条项数
        total = int(run.total_pairs or 0) or sum(counts.values())
        total_latency_ms = int((time.perf_counter() - started) * 1000)
        first_error = next((str(w["error"]) for w in work
                            if w.get("status") == RC.EVAL_ITEM_FAILED and w.get("error")), "")
        reason = f"：{first_error}"[:900] if first_error else "（条项没有留下原因）"
        # 一条分都没拿到 = 这场评测没产出任何结论，整单判 FAILED；只挂一部分仍算 DONE，
        # 但失败条数与原因留在 run.error 上（否则列表只能看到一个光头「已完成」）
        if done_pairs == 0:
            run_status = RC.EVAL_STATUS_FAILED
            run_error = f"{total} 个问答对没有一条拿到分{reason}"
        elif failed_pairs > 0:
            run_status = RC.EVAL_STATUS_DONE
            run_error = f"{failed_pairs}/{total} 个问答对失败{reason}"
        else:
            run_status = RC.EVAL_STATUS_DONE
            run_error = ""
        await session.execute(update(RagEvalRun).where(
            RagEvalRun.run_id == run_id).values(
            status=run_status, done_pairs=done_pairs,
            total_latency_ms=total_latency_ms, error=(run_error[:1000] or None)))
        await session.commit()
    log.info("评测运行收口: run_id={} 出分={}/{} 失败={} 终态={} 总耗时={}ms",
             run_id, done_pairs, total, failed_pairs, run_status, total_latency_ms)
