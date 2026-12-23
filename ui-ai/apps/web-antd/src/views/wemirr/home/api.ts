import { defHttp } from '#/api/request';

// ==================== 类型定义（沙箱 demo 旧口，M2 起逐步切 harness） ====================

/** 沙箱文件条目 */
export interface SandboxItem {
  name: string;
  type: 'dir' | 'file';
  size: number;
  mtime: string;
}

/** 沙箱目录列表响应 */
export interface SandboxFilesRep {
  workspace: string;
  current_path: string;
  parent_path: string;
  items: SandboxItem[];
}

/** 沙箱文本文件内容 */
export interface SandboxFileRep {
  path: string;
  name: string;
  size: number;
  truncated: boolean;
  content: string;
  /** harness 口：二进制文件标记（内容走下载口） */
  binary?: boolean;
}

// ==================== 类型定义（harness 深度探索） ====================

/** 四类能力挂载快照（会话级持久，每轮发送可覆盖） */
export interface HarnessMounts {
  kbIds: number[];
  mcpIds: number[];
  toolIds: number[];
  skillIds: number[];
}

/** 深度探索会话（只存标题/状态：模型与挂载不绑会话，逐轮随消息携带） */
export interface HarnessSession {
  id: number;
  title: string;
  status: string;
  createTime: string;
  updateTime: string;
}

/** 工具调用轨迹（assistant 消息的 toolCalls 元素，与 worker 落库结构一致） */
export interface ToolCallTrace {
  tool: string;
  toolCallId?: string;
  arguments?: string;
  /** 模型在这次调用入参里写的用途一句话（工具行标题的首选文案，可能缺失） */
  purpose?: string;
}

/**
 * 执行链路单个 span（tb_harness_trace_step 的一行，字段口径见后端 harness_trace._dto_from）
 *
 * kind 三类：AGENT（一次 reply 的根）← MODEL（一次 LLM 调用）← TOOL（一次工具执行）。
 * 字段按 kind 取舍：arguments/resultText/state/sources 只有 TOOL 有，thinking/tokens 只有
 * MODEL 有，所以除了排序与树结构用的几列，其余都当可空读。
 */
export interface TraceStep {
  /** 轮内到达序：排序与回放的唯一依据（同毫秒事件靠它定序） */
  seq: number;
  spanId: string;
  parentSpanId?: null | string;
  kind: 'AGENT' | 'MODEL' | 'TOOL';
  /** 参与者归属（编排一轮多 Agent：leader_x/member_x_i/executor_x…） */
  agent?: null | string;
  /** 参与者展示名（编排配置里的自定义名）；空=老行，标题回落 agent */
  agentLabel?: null | string;
  replyId?: null | string;
  /** 该回复内第几轮 ReAct */
  iteration?: number;
  tool?: null | string;
  /** 工具展示名（模型在入参 purpose 里写的那句用途）；空=没填，回落 tool */
  toolLabel?: null | string;
  modelName?: null | string;
  arguments?: null | string;
  thinking?: null | string;
  resultText?: null | string;
  /** 仅 TOOL：success/error/interrupted/denied */
  state?: null | string;
  sources?: TraceSource[];
  /** 结果超 4000 字符被裁（完整内容回沙箱/知识库看） */
  truncated?: boolean;
  inputTokens?: number;
  outputTokens?: number;
  cacheInputTokens?: number;
  durationMs?: number;
  startedAt?: null | string;
  finishedAt?: null | string;
  error?: null | string;
}

/** kb_search 命中来源（落库时故意丢掉正文，只留「引用了哪篇第几页、相似度多少」） */
export interface TraceSource {
  kb?: string;
  kb_id?: string;
  doc?: string;
  doc_id?: string;
  chunk_id?: string;
  chunk_index?: number;
  chunk_type?: string;
  title_path?: string;
  page_num?: number;
  score?: number;
  recall?: string;
  graph_entity?: string;
}

/** 轮级汇总（tb_harness_message.traceSummary / turn.usage 帧的 summary 同一形状） */
export interface TraceSummary {
  durationMs: number;
  modelCalls: number;
  toolCalls: number;
  toolFailures: number;
  /** 分段耗时：一轮慢在模型还是慢在工具，看这两个数就能分掉一半问题 */
  modelMs?: number;
  toolMs?: number;
  inputTokens: number;
  outputTokens: number;
  cacheInputTokens?: number;
  /** provider 没上报 token（不是真的 0）：统计条显示「未上报」避免被读成免费 */
  tokensUnknown?: boolean;
  /** 单轮 span 超上限（3000 行）只累汇总不落明细 */
  stepsCapped?: boolean;
  agents?: TraceAgentStat[];
  tools?: Record<string, TraceToolStat>;
  retrieval?: TraceRetrievalStat;
  artifacts?: number;
  status?: string;
}

export interface TraceAgentStat {
  name: string;
  /** 展示名（编排配置里的自定义名/角色名），没起名时为空 */
  label?: null | string;
  modelCalls: number;
  toolCalls: number;
  inputTokens: number;
  outputTokens: number;
  durationMs: number;
}

export interface TraceToolStat {
  calls: number;
  failures: number;
  avgMs: number;
  maxMs: number;
}

export interface TraceRetrievalStat {
  calls: number;
  hits: number;
  graphHits: number;
  kbs?: { id: string; name?: null | string }[];
}

/** 一轮的执行链路（接口 /api/harness/chat/{turnId}/trace 的 data） */
export interface HarnessTraceRep {
  turnId: string;
  sessionId: number;
  summary: TraceSummary;
  steps: TraceStep[];
}

/** 附件引用（文件已上传到沙箱工作区，发送时随消息带上，worker 注入路径提示给模型） */
export interface HarnessAttachment {
  /** 文件名 */
  name: string;
  /** 沙箱工作区绝对路径 */
  path: string;
}

/** 最终输出物引用（present_output 工具登记的交付文件，ASSISTANT 行 artifacts） */
export interface HarnessArtifact {
  /** 展示用文件名 */
  name: string;
  /** 沙箱工作区绝对路径 */
  path: string;
  /** 一句话说明这个文件是什么/给用户看什么 */
  description?: string;
}

/**
 * 待打开链接引用（present_link 工具登记，只走 turn.links 帧）
 *
 * 后端只放行 http/https，所以前端拿到的一定是能直接开的。与 artifacts 不同，
 * 它**不落库**：设备码/授权页这类链接刷新就失效，所以只在实时流里给卡片。
 */
export interface HarnessLink {
  /** 卡片标题（模型没写则用主机名） */
  name: string;
  /** 完整链接 */
  url: string;
  /** 打开之后要用户做什么（如「把页面上的码填进去」） */
  description?: string;
}

/** 深度探索消息（一轮两行：USER + ASSISTANT，按 turnId 关联） */
export interface HarnessMessage {
  id: number;
  sessionId: number;
  turnId: string;
  role: 'ASSISTANT' | 'USER';
  content: string;
  thinking: null | string;
  toolCalls: ToolCallTrace[];
  /** INTERRUPTING：停止已下达、worker 还在收尾，**不是终态**（等终态帧才解锁发送口） */
  status: 'COMPLETED' | 'FAILED' | 'INTERRUPTED' | 'INTERRUPTING' | 'RUNNING';
  error: null | string;
  modelName: null | string;
  /** 本轮模型 id（切换会话时按最后一轮回显 composer 选择） */
  modelId?: number;
  mounts?: Partial<HarnessMounts>;
  /** 本轮附件引用（USER 行才有；历史回显用） */
  attachments?: HarnessAttachment[];
  /** 本轮最终输出物引用（ASSISTANT 行才有；present_output 登记，文件卡片/自动预览用） */
  artifacts?: HarnessArtifact[];
  /** 本轮执行链路汇总（ASSISTANT 行才有；气泡上的统计条据此渲染，不必二次请求） */
  traceSummary?: TraceSummary;
  createTime: string;
}

/** 可选模型（后端只返回本人已授权且支持工具调用的模型；chat 直接传 id） */
export interface HarnessModelOption {
  id: number;
  name: string;
  provider: string;
  modelName: string;
  category: string;
}

/** AskUser 选项（worker 从挂起工具入参折出，供前端渲染可点选项） */
export interface AskUserOption {
  label: string;
  description?: string;
}

/** AskUser 结构化待答问题（turn.interrupted 帧的 pendingQuestions 元素） */
export interface PendingQuestion {
  question: string;
  options: AskUserOption[];
  multiSelect: boolean;
}

/**
 * mcp 口返回的「只差本人认证」连接（后端按看列表这个人算）
 *
 * authType 为 NONE / authorized 为 true 时不会出现在这里；expired 区分
 * 「从未扫过」与「扫过但登录态过期」（两种都能现场重认证）。
 * CLI 托管那一份的登录命令要在沙箱里跑，只有本页能发起（管理页无执行通道）。
 */
export interface HarnessMcpAuthPending {
  id: number;
  name: string;
  /** NONE/STATIC/OAUTH/DEVICE/CLI（NONE 不会进这份清单） */
  authType?: string;
  expired?: boolean;
  /** 后端原文（已说清卡在哪一步），直接当提醒文案用 */
  message?: string;
}

/** SSE 协议帧（data: {json}；type 与 worker 侧 publish 的口径一致） */
export interface HarnessFrame {
  type:
    | 'model.completed'
    | 'text.delta'
    | 'thinking.delta'
    | 'tool.completed'
    | 'tool.result.completed'
    | 'tool.started'
    | 'turn.artifacts'
    | 'turn.completed'
    | 'turn.failed'
    | 'turn.interrupted'
    | 'turn.links'
    | 'turn.mcp_auth'
    | 'turn.nudge'
    | 'turn.started'
    | 'turn.usage';
  turnId: string;
  ts?: number;
  /** text.delta / thinking.delta / turn.completed 的正文 */
  content?: string;
  /** tool.started / tool.completed 的工具名 */
  tool?: string;
  toolCallId?: string;
  /** tool.completed 的调用入参 */
  arguments?: string;
  /** tool.completed 的用途说明（模型写在入参里，前端当工具行标题） */
  purpose?: string;
  /** turn.failed 的错误信息 */
  error?: string;
  /** turn.interrupted 的中断原因 */
  reason?: string;
  /** HITL 挂起的问题文本（智能体在等答复；优先于 reason 显示） */
  question?: string;
  /** AskUser 结构化待答问题（有则前端渲染选项表单，无则退回文本回复） */
  pendingQuestions?: PendingQuestion[];
  /** turn.artifacts 的最终输出物清单（worker 发累积快照，前端整表替换） */
  artifacts?: HarnessArtifact[];
  /** turn.links 的待打开链接清单（同上累积快照；只活不落地，刷新后不回放） */
  links?: HarnessLink[];
  /** turn.nudge 塞给模型的完整提醒文本（已剔掉 <system-reminder> 外壳之前） */
  text?: string;
  /** turn.nudge 的计数：本轮第几次提醒 / 预算上限 / 清单里还剩几项未完成 */
  nudge?: number;
  maxNudges?: number;
  unfinished?: number;
  // ---------- 执行链路（span 溯源）三类帧 ----------
  /** model.completed / tool.result.completed 的 span 标识 */
  spanId?: string;
  replyId?: string;
  /** 该步归属的参与者名（编排一轮多 Agent 才看得出是谁干的） */
  agent?: string;
  /** 参与者展示名（自定义名）；model.completed / tool.result.completed 带 */
  agentLabel?: string;
  /** 工具展示名（tool.result.completed 带的 purpose） */
  toolLabel?: string;
  /** model.completed：该回复内第几轮 ReAct */
  iteration?: number;
  modelName?: string;
  /** model.completed 的单步 token 与耗时 */
  inputTokens?: number;
  outputTokens?: number;
  durationMs?: number;
  /** model.completed 带的累计快照（顶部统计条原地更新，不必等 turn.usage） */
  usage?: Pick<TraceSummary, 'inputTokens' | 'modelCalls' | 'outputTokens'>;
  /** tool.result.completed 的执行结果状态与摘要（结果只发整段摘要，不逐字推） */
  state?: string;
  resultPreview?: string;
  truncated?: boolean;
  sourceCount?: number;
  /** 命中 ≤20 条时内联来源（更多只给个数，明细走链路接口） */
  sources?: TraceSource[];
  /** turn.usage 的定稿汇总 */
  summary?: TraceSummary;
  /** turn.mcp_auth：本轮挂不上、只差认证的 MCP 连接（页面据此弹现场认证） */
  mcps?: HarnessMcpAuthPending[];
}

// ==================== API 接口（harness 深度探索） ====================

/** 我的会话分页（按 updateTime 倒序：最近动过的排最前） */
export function HarnessSessionPage(params: { current: number; size: number }) {
  return defHttp.get<{
    current: number;
    records: HarnessSession[];
    size: number;
    total: number;
  }>('/api/harness/session/page', { params });
}

/** 新建会话（只建标题：模型与挂载不绑会话，发消息时逐轮现选） */
export function HarnessSessionCreate(body: { title: string }) {
  return defHttp.post<HarnessSession>('/api/harness/session', body);
}

/** 会话消息历史（按 id 平铺序：USER/ASSISTANT 交替，一轮两行） */
export function HarnessSessionMessages(sessionId: number) {
  return defHttp.get<HarnessMessage[]>(
    `/api/harness/session/${sessionId}/messages`,
  );
}

/** 编辑会话（只传要改的键：标题/归档状态）——封装层无 patch 快捷方法，走通用 request */
export function HarnessSessionUpdate(
  sessionId: number,
  body: {
    status?: 'ACTIVE' | 'ARCHIVED';
    title?: string;
  },
) {
  return defHttp.request(`/api/harness/session/${sessionId}`, {
    data: body,
    method: 'PATCH',
  });
}

/** 删除会话（含全部消息） */
export function HarnessSessionDelete(sessionId: number) {
  return defHttp.delete(`/api/harness/session/${sessionId}`);
}

/** 可选模型清单（支持工具调用 + 本人授权标注） */
export function HarnessModels() {
  return defHttp.get<{ items: HarnessModelOption[]; total: number }>(
    '/api/harness/models',
  );
}

/** 发送一轮对话：本轮模型与挂载一并传后端 → 建 turn → 投 arq harness 流水线 → 返回 turnId */
export function HarnessChat(body: {
  attachments?: HarnessAttachment[];
  message: string;
  /** 本轮模型；选了智能体时可不传（用智能体自带的模型），传了则覆盖它 */
  modelId?: number;
  mounts?: Partial<HarnessMounts>;
  orchConfigId?: number;
  /** 选了智能体时传：worker 据此分派单/团队/目标/SOP 运行时（不传=纯深度探索） */
  orchMode?: HarnessOrchMode;
  sessionId: number;
}) {
  return defHttp.post<{ turnId: string }>('/api/harness/chat', body);
}

// ==================== 编排智能体候选（「+智能体」选择器） ====================

/** 四种编排模式（与后端 orch_runtime.MODE_ORDER 同一取值） */
export type HarnessOrchMode = 'goal' | 'single' | 'sop' | 'team';

/**
 * 可选智能体条目（/api/harness/orch-agents 平铺返回，前端按 mode 分组）
 *
 * 后端只给选择器必需的公开字段（use 口径：自己创建的 ∪ 有使用权限的）。
 */
export interface HarnessOrchAgent {
  mode: HarnessOrchMode;
  id: number;
  name: string;
  purpose?: null | string;
}

/** 四类智能体候选（一次拉齐，弹框内分组展示，只能选一个） */
export function HarnessOrchAgents() {
  return defHttp.get<{ items: HarnessOrchAgent[]; total: number }>(
    '/api/harness/orch-agents',
  );
}

/**
 * 一轮的执行链路明细（span 列表 + 轮级汇总）。
 * 归属沿用会话 owner：别人的 turnId 取不到（后端返回错误码），前端不用特判。
 * 老会话（本次改造之前跑完的轮次）没有 span 原料，steps 为空数组。
 */
export function HarnessTrace(turnId: string) {
  return defHttp.get<HarnessTraceRep>(`/api/harness/chat/${turnId}/trace`);
}

/** 请求中断本轮（worker 在事件间隙检查退出，终态帧由服务端下发） */
export function HarnessInterrupt(turnId: string) {
  return defHttp.post(`/api/harness/chat/${turnId}/interrupt`);
}

/** SSE 订阅地址：网关按 /subscribe 后缀放行（turnId 为 uuid4 熵，无需登录头） */
export function HarnessSubscribeUrl(turnId: string) {
  return `/api/harness/chat/${turnId}/subscribe`;
}

// ==================== 沙箱文件（harness 口：每用户 OpenSandbox 工作区代理） ====================

/** 沙箱工作区目录列表（path 默认工作区根 /workspace）*/
export function SandboxFiles(path = '/workspace') {
  return defHttp.get<SandboxFilesRep>('/api/harness/sandbox/files', {
    params: { path },
    // 列目录要现取沙箱句柄（跨轮可能已自然暂停、需 reattach+resume），冷启动慢于
    // 客户端默认 10s；超时即被 axios abort，面板只表现为「沙箱工作区加载失败」，放宽到 30s
    timeout: 30_000,
  });
}

/** 查看沙箱文件内容（binary=true 时 content 为占位说明） */
export function SandboxFile(path: string) {
  return defHttp.get<SandboxFileRep>('/api/harness/sandbox/file', {
    params: { path },
  });
}

/**
 * 删除沙箱工作区里的文件或文件夹（文件夹连带里面的内容一起没，不可恢复）。
 * 后端只作用在当前用户自己那只沙箱，工作区根目录会被拒。
 */
export function SandboxDelete(path: string) {
  return defHttp.delete<{ name: string; path: string }>(
    '/api/harness/sandbox/file',
    { params: { path } },
  );
}

/**
 * 上传单个文件到指定目录（path 通过 FormData 传递，单文件≤200MB）。
 * onProgress(percent 0-100) 回传浏览器→服务端的上传进度；返回落沙箱后的文件名/字节数/绝对路径。
 */
export function SandboxUpload(
  path: string,
  file: File,
  onProgress?: (percent: number) => void,
) {
  return defHttp.upload<{ name: string; path: string; size: number }>(
    '/api/harness/sandbox/upload',
    {
      path,
      file,
    },
    {
      onUploadProgress: (e) => {
        if (onProgress && e.total) {
          onProgress(Math.round((e.loaded / e.total) * 100));
        }
      },
      // 后端把文件同步写进沙箱走 base64-over-Bash 分块通道，大文件耗时远超客户端默认 10s
      // 超时（超时即被 axios abort，连接中断，故表现为“网络异常/请求日志皆无”），单文件上限 200MB 这里放宽到 10 分钟
      timeout: 600_000,
    },
  );
}

/** 沙箱下载地址（文件原样 / 目录 zip） */
export function SandboxDownloadUrl(path: string) {
  return `/api/harness/sandbox/download?path=${encodeURIComponent(path)}`;
}

/**
 * 读取沙箱文件的原始字节（Blob）。
 * 预览按扩展名转 typed Blob + object URL 渲染，文本类直接解码字节——绕开 read_text_file
 * 的 200KB 截断。token 从 accessStore.accessToken 取（那个字段类型上是 null | string），
 * 与下载口同一鉴权口径。
 */
export async function SandboxFileBlob(
  path: string,
  token: null | string,
  traceId?: string,
): Promise<Blob> {
  const resp = await fetch(SandboxDownloadUrl(path), {
    headers: {
      Authorization: `Bearer ${token}`,
      ...(traceId ? { 'X-Trace-Id': traceId } : {}),
    },
  });
  if (!resp.ok) {
    throw new Error(`文件读取失败：HTTP ${resp.status}`);
  }
  return resp.blob();
}

// ==================== 挂载候选（harness options 四口，use 口径） ====================

/**
 * 挂载候选条目（/api/harness/options/{kind} 平铺返回）
 * （skill 口另带 code、mcp 口另带 type；口径与 worker 侧挂载校验同源）
 */
export interface HarnessOptionItem {
  id: number;
  name: string;
  description?: null | string;
  /** 技能标识（skill 口返回） */
  code?: string;
  /** MCP 连接类型（mcp 口返回：SSE/STDIO） */
  type?: string;
  /** 认证方式（mcp 口返回：NONE/STATIC/OAUTH/DEVICE/CLI） */
  authType?: string;
  /** 本人是否已认证（mcp 口返回，未认证的不能直接挂载） */
  authorized?: boolean;
  /** token 已过期（与“从未认证”分开说，前者是重扫） */
  authExpired?: boolean;
  /** 本人 token 的到期时刻（秒级） */
  authExpiresAt?: null | number;
}

/** 四类能力挂载候选（use 口径：自建 ∪ ACL 授权；选得中即挂得上） */
export function HarnessOptions(kind: 'kb' | 'mcp' | 'skill' | 'tool') {
  return defHttp.get<{ items: HarnessOptionItem[]; total: number }>(
    `/api/harness/options/${kind}`,
  );
}
