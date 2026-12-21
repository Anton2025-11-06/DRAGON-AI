/**
 * 知识订阅 API 客户端（对齐 service/service_rag/routers/kb_subscription_router.py）。
 *
 * 口径：
 * - 端点走网关前缀 /api/rag/kb-subscription/**（defHttp 的 baseURL 已剥掉 /api）；
 * - 出入参一律 camelCase（后端 rag_schema.dump() 只转字段名）；唯一例外是 strategy ——
 *   它是普通 dict，dump 不动它的键，故策略内层保持 snake_case（与后端 _STRATEGY_KEYS、
 *   库 retrieveConfig 的键同一口径，retrieve() 组装时也按 snake 取）。
 * - 订阅是个人资产：分页/详情/改删只作用在本人创建的行（ADMIN 全见），与后端 page/_require 一致。
 *
 * 知识库下拉、对话/重排模型下拉复用 ../doc/api（RAG 模块契约唯一来源）。
 */
import type { KbOption } from '../doc/api';

import { defHttp } from '#/api/request';

const BASE = '/api/rag';
const SUB_BASE = `${BASE}/kb-subscription`;

// ==================== 枚举（与 kb_subscription_service.py 常量对账） ====================

/** 订阅启停态：token 不过期，只靠 status 收放 */
export type KbSubStatus = 'ACTIVE' | 'REVOKED';
export const KBSUB_STATUS_ALL: KbSubStatus[] = ['ACTIVE', 'REVOKED'];
export const KBSUB_STATUS_LABELS: Record<string, string> = {
  ACTIVE: '启用中',
  REVOKED: '已停用',
};
export const KBSUB_STATUS_COLORS: Record<string, string> = {
  ACTIVE: 'success',
  REVOKED: 'default',
};

/** 暴露方式：REST 走 POST 接口；MCP 走 SSE + Streamable HTTP 两种远程传输 */
export const EXPOSE_REST = 'REST';
export const EXPOSE_MCP = 'MCP';
export const EXPOSE_OPTIONS = [
  { label: 'RESTful 接口', value: EXPOSE_REST },
  { label: 'MCP 服务', value: EXPOSE_MCP },
];

/** 策略模式：FIXED=订阅里配死、调用方不可改；CUSTOM=调用方可传参覆盖（订阅值为默认） */
export const STRATEGY_FIXED = 'FIXED';
export const STRATEGY_CUSTOM = 'CUSTOM';
export const STRATEGY_MODE_OPTIONS = [
  { label: '固定策略（调用方不可改）', value: STRATEGY_FIXED },
  { label: '自定义传参（调用方可覆盖）', value: STRATEGY_CUSTOM },
];

/**
 * 知识库范围模式（与 kb_subscription_service.py KB_SCOPE_* 对账）：
 * - FIXED：定死开放范围，agent 只能在订阅勾选的 kb_ids 内检索（可收窄）；
 * - DISCOVER：agent 自选范围，不受 kb_ids 定死——先用 MCP list_knowledge_bases 拿有权
 *   知识库列表（名称+用途边界），检索时自己传 kb_ids 指定范围（仍受 owner 实时 ACL 兼底）。
 */
export const KB_SCOPE_FIXED = 'FIXED';
export const KB_SCOPE_DISCOVER = 'DISCOVER';
export const KB_SCOPE_OPTIONS = [
  { label: '定死开放范围（只能搜勾选的库）', value: KB_SCOPE_FIXED },
  { label: 'Agent 自选范围（列库后自己传 kb_ids）', value: KB_SCOPE_DISCOVER },
];

/** 检索模式下拉（与 doc/api RETRIEVE_MODES_ALL 同清单） */
export const RETRIEVE_MODE_OPTIONS = [
  { label: '混合', value: 'HYBRID' },
  { label: '向量', value: 'VECTOR' },
  { label: '关键词', value: 'KEYWORD' },
];

// ==================== 类型 ====================

/**
 * 订阅检索策略（内层键 = snake_case，见文件头说明）。
 * FIXED 模式这就是调用侧实际用的参数；CUSTOM 模式作为「调用方没传时的默认」。
 */
export interface KbSubStrategy {
  retrieval_mode?: string;
  top_k?: number;
  score_threshold?: number;
  vector_weight?: number;
  rerank?: boolean;
  rerank_model_id?: number;
  with_graph?: boolean;
  graph_depth?: number;
  graph_scale?: number;
  graph_source_chunks?: boolean;
  chat_model_id?: number;
}

export interface KbSubSaveReq {
  name: string;
  description?: string;
  kbIds: number[];
  kbScopeMode?: string;
  exposeTypes: string[];
  strategyMode: string;
  strategy?: KbSubStrategy;
  rateLimit?: number;
}

export interface KbSubPageReq {
  current: number;
  size: number;
  name?: string;
  status?: string;
}

export interface KbSubResp {
  id: number;
  name: string;
  description?: null | string;
  subToken: string;
  kbIds: number[];
  kbScopeMode: string;
  exposeTypes: string[];
  strategyMode: string;
  strategy: KbSubStrategy;
  rateLimit: number;
  status: string;
  lastUsedTime?: null | string;
  totalCalls: number;
  createdBy: number;
  createTime?: string;
  updateTime?: string;
  kbNames: string[];
  restUrl?: null | string;
  restListUrl?: null | string;
  mcpUrls: { sse?: string; streamable?: string };
}

export interface KbSubCreateResp {
  id: number;
  subToken: string;
  name: string;
  restUrl?: null | string;
  mcpUrls: { sse?: string; streamable?: string };
}

export interface PageResp<T> {
  records: T[];
  total: number;
  current: number;
  size: number;
}

// ==================== 管理线接口（登录态 + RBAC） ====================

/** 可开放的知识库下拉（按 use ACL 过滤，选不到就是没权） */
export const KbSubOptions = () =>
  defHttp.get<KbOption[]>(`${SUB_BASE}/kb-options`);

/** 订阅分页（个人资产：归属人 + ADMIN 可见） */
export const KbSubPage = (data: KbSubPageReq) =>
  defHttp.post<PageResp<KbSubResp>>(`${SUB_BASE}/page`, data);

/** 订阅详情 */
export const KbSubDetail = (subId: number) =>
  defHttp.get<KbSubResp>(`${SUB_BASE}/${subId}`);

/** 新建订阅（生成随机 token，不过期） */
export const CreateKbSub = (data: KbSubSaveReq) =>
  defHttp.post<KbSubCreateResp>(`${SUB_BASE}`, data);

/** 修改订阅（token 不变） */
export const UpdateKbSub = (subId: number, data: KbSubSaveReq) =>
  defHttp.put<boolean>(`${SUB_BASE}/${subId}`, data);

/** 启停订阅（ACTIVE/REVOKED） */
export const SetKbSubStatus = (subId: number, status: KbSubStatus) =>
  defHttp.post<boolean>(`${SUB_BASE}/${subId}/status`, { status });

/** 删除订阅（token 立即失效） */
export const DeleteKbSub = (subId: number) =>
  defHttp.delete<boolean>(`${SUB_BASE}/${subId}`);

// 模型下拉直接复用 doc/api：对话模型（图谱增强那一路要用）、重排模型（策略里可选）
export { fetchChatModels, fetchRerankModels } from '../doc/api';
export type { ModelOption } from '../doc/api';
