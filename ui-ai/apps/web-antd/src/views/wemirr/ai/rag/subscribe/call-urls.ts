/**
 * 订阅「对外调用地址」的口径修正 + 页面内直连调试（REST / MCP Streamable HTTP）。
 *
 * 为什么前端还要重新拼一遍地址（后端 build_call_urls 已经拼好一份）：
 * service_rag 跑在 docker bridge 网络里，它自己看到的 Host 是 172.18.0.x:9002 这种
 * 容器地址——复制到宿主机外连不上，端口也不是对外入口。调用方真能访问的入口是浏览器
 * 地址栏那一份（前端 nginx 监听的 UI_PORT，例如 http://<宿主机>:12345，/api 反代到网关）。
 * 于是分工是：
 * - 后端只在能确定对外地址时（PUBLIC_BASE_URL 或 X-Forwarded-Host）才回绝对地址，
 *   认不出就回相对路径（见 kb_subscription_router._base_url）；
 * - 前端按「后端对外地址 > 当前页面 origin」择优重建，端口自然跟着入口走。
 *
 * 调试与展示用同一份 base：页面本身就在 /api/** 下，同源 fetch 不会被浏览器的 CORS
 * 拦掉（网关与 MCP 子应用都不发 CORS 头），同源这一枪同时把
 * 「nginx → 网关鉴权限流 → service_rag」整条真实链路验一遍。
 */
import type { KbSubResp } from './api';

/**
 * 容器内部端口：与 common_constants.constant 里的 SERVICE_*_PORT 对应。
 * 带这些端口的地址只出得了 docker 网络，拿来当对外调用地址没有意义。
 */
const INTERNAL_PORTS = new Set([
  '9001',
  '9002',
  '9003',
  '9004',
  '9005',
  '9006',
  '18000',
]);

/** 当前页面入口（协议 + 宿主 + 端口），SSR/异常时回空串 */
export function pageOrigin(): string {
  if (typeof window === 'undefined') return '';
  return window.location?.origin || '';
}

/** 是否绝对 http(s) 地址（相对的 /api/... 要走页面 origin） */
function isAbsolute(url: string): boolean {
  return /^https?:\/\//i.test(url);
}

/** 取绝对地址的 origin；相对地址/解析失败回空串（不能拿 originOf 兜相对路径，那样会把页面 origin 当成后端地址） */
export function absoluteOrigin(url?: null | string): string {
  if (!url || !isAbsolute(url)) return '';
  try {
    return new URL(url).origin;
  } catch {
    return '';
  }
}

/**
 * 这个 origin 是不是容器/本机内部地址：回环、docker bridge 网段 172.16.0.0/12、
 * 或后端服务的内部端口。192.168/10.x 不算——那是能用的宿主机内网地址。
 */
export function isInternalOrigin(origin: string): boolean {
  if (!origin) return true;
  let host = '';
  let port = '';
  try {
    const u = new URL(origin);
    host = u.hostname.toLowerCase();
    port = u.port;
  } catch {
    return true;
  }
  if (INTERNAL_PORTS.has(port)) return true;
  if (
    host === 'localhost' ||
    host === '::1' ||
    host === '0.0.0.0' ||
    host.startsWith('127.')
  )
    return true;
  // docker 默认 bridge 网段：宿主机与容器互访的地址，出不了宿主机
  if (host.startsWith('172.')) {
    const second = Number(host.split('.')[1]);
    if (!Number.isNaN(second) && second >= 16 && second <= 31) return true;
  }
  return false;
}

export type BaseSource = 'backend' | 'page';

/**
 * 定出对外地址的 base：后端能认出对外地址就用它的，
 * 否则用浏览器地址栏那一份（能打开这个页面，说明这个 host:port 就是对外入口）。
 */
export function resolveBase(
  backendUrl: string,
  page = pageOrigin(),
): { base: string; source: BaseSource } {
  const fromBackend = absoluteOrigin(backendUrl);
  if (fromBackend && !isInternalOrigin(fromBackend))
    return { base: fromBackend, source: 'backend' };
  if (page) return { base: page, source: 'page' };
  // 连页面 origin 都拿不到（SSR 预览之类）：只能退回后端给的那份，哪怕是容器地址
  return { base: fromBackend, source: 'backend' };
}

/** 把后端给的地址换成指定 base：绝对地址只换 origin（路径与 query 都留着），相对地址直接前缀 */
export function withBase(url: null | string | undefined, base: string): string {
  if (!url) return '';
  if (!base) return url;
  if (!isAbsolute(url)) return `${base}${url.startsWith('/') ? '' : '/'}${url}`;
  try {
    const u = new URL(url);
    return `${base}${u.pathname}${u.search}${u.hash}`;
  } catch {
    return url;
  }
}

/** 详情里任意一条可代表后端对外地址的 URL（REST 优先，其次 MCP） */
export function backendBaseUrl(detail?: KbSubResp | null): string {
  if (!detail) return '';
  return (
    detail.restUrl ||
    detail.restListUrl ||
    detail.mcpUrls?.streamable ||
    detail.mcpUrls?.sse ||
    ''
  );
}

// ==================== 调试通道：REST ====================

export interface RestCallResult {
  /** HTTP 状态 */
  status: number;
  /** 往返耗时（毫秒） */
  ms: number;
  /** 业务码（ApiResponse.code），拿不到为 null */
  code: null | number;
  /** 业务 message */
  message: string;
  /** 解析后的响应体（非 JSON 时为 null） */
  json: any;
  /** 原始文本（JSON 解析失败时展示它，便于确认是不是被网关/ nginx 截了） */
  raw: string;
  /** 最终请求的地址 */
  url: string;
}

/**
 * 发一次订阅 REST 调用：token 走 X-Sub-Token（后端只认 header，不接受 body 里的 token）。
 * 不抛 HTTP 非 2xx —— 调试面板要看到网关回的 401/403/429 长什么样，只在网络层失败时抛。
 */
export async function callRest(opts: {
  body?: unknown;
  method: 'GET' | 'POST';
  token: string;
  url: string;
}): Promise<RestCallResult> {
  const started = Date.now();
  const headers: Record<string, string> = {
    Accept: 'application/json',
    'X-Sub-Token': opts.token,
  };
  if (opts.body !== undefined) headers['Content-Type'] = 'application/json';
  let resp: Response;
  try {
    resp = await fetch(opts.url, {
      method: opts.method,
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    });
  } catch (error: any) {
    throw new Error(
      `请求发不出去（网络不可达或地址错误）：${error?.message || error}`,
    );
  }
  const text = await resp.text();
  let json: any = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  return {
    status: resp.status,
    ms: Date.now() - started,
    code: typeof json?.code === 'number' ? json.code : null,
    message: String(json?.message ?? ''),
    json,
    raw: json ? '' : text.slice(0, 2000),
    url: opts.url,
  };
}

// ==================== 调试通道：MCP（Streamable HTTP / SSE） ====================

/**
 * 握手用的协议版本：写死 2025-03-26 而不是 SDK 的 LATEST_PROTOCOL_VERSION——
 * 服务端只接受 HANDSHAKE_PROTOCOL_VERSIONS 里的值，LATEST 每发一版就变，
 * 客户端不跟着升级就会在 initialize 上吃 400。协商结果以服务端回的为准。
 */
const PROTOCOL_VERSION = '2025-03-26';

/** 响应可能是 application/json，也可能是 text/event-stream（SDK 默认走后者） */
function parseRpcPayload(text: string): any {
  if (!text) return null;
  if (text.includes('data:')) {
    const frames = text
      .split(/\r?\n/)
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.slice(5).trim())
      .filter(Boolean);
    for (let i = frames.length - 1; i >= 0; i -= 1) {
      try {
        const parsed = JSON.parse(frames[i] as string);
        if (
          parsed &&
          (parsed.result !== undefined || parsed.error !== undefined)
        )
          return parsed;
      } catch {
        // 分片不完整就跳过，最后统一按整段文本兜底
      }
    }
  }
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function describeError(payload: any, status: number, text: string): string {
  const biz = payload?.error?.message || payload?.error || '';
  const detail = biz ? JSON.stringify(biz) : text.slice(0, 300);
  return `HTTP ${status}${detail ? ` — ${detail}` : ''}`;
}

let rpcSeq = 0;

/** 发一条 JSON-RPC：返回解析后的帧与新的会话 id（非 2xx 直接抛，带上服务端原文） */
async function postRpc(opts: {
  method: string;
  /** 通知类消息（无 id），服务端回 202 空 body */
  notify?: boolean;
  params?: Record<string, any>;
  sessionId: string;
  token: string;
  url: string;
}): Promise<{ payload: any; sessionId: string; status: number }> {
  rpcSeq += 1;
  const payload: Record<string, any> = { jsonrpc: '2.0', method: opts.method };
  if (!opts.notify) payload.id = rpcSeq;
  if (opts.params) payload.params = opts.params;
  const headers: Record<string, string> = {
    // 缺了这条 MCP 服务端直接 406：它要求同时接受 json 与 event-stream
    Accept: 'application/json, text/event-stream',
    'Content-Type': 'application/json',
    'MCP-Protocol-Version': PROTOCOL_VERSION,
  };
  if (opts.sessionId) headers['Mcp-Session-Id'] = opts.sessionId;
  // token 双入口：header 优先，URL 的 ?token= 由调用方拼在 url 里（SSE 客户端只认 header）
  if (opts.token) headers['X-Sub-Token'] = opts.token;

  let resp: Response;
  try {
    resp = await fetch(opts.url, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
    });
  } catch (error: any) {
    throw new Error(`连不上 MCP 入口：${error?.message || error}`);
  }
  const text = await resp.text();
  const parsed = parseRpcPayload(text);
  if (!resp.ok) throw new Error(describeError(parsed, resp.status, text));
  if (parsed?.error) throw new Error(describeError(parsed, resp.status, text));
  return {
    payload: parsed,
    sessionId: resp.headers.get('mcp-session-id') || opts.sessionId,
    status: resp.status,
  };
}

export type McpTransport = 'sse' | 'streamable';

export interface McpToolParam {
  description: string;
  /** schema 声明的类型（string/integer/number/boolean/array/object），认不出为空串 */
  type: string;
  name: string;
  required: boolean;
}

export interface McpToolInfo {
  description: string;
  name: string;
  /** inputSchema.properties 的键（已按订阅画像裁剪，看不传哪些参数有效） */
  params: McpToolParam[];
  title: string;
}

/**
 * 一条握手完成的 MCP 会话。两种传输的差别全封在这里，调用方只有 listTools/callTool：
 * streamable 靠 Mcp-Session-Id 头串会话，sse 靠一条常驻长连接 + 服务端给的 message 地址。
 */
export interface McpClient {
  callTool: (name: string, args: Record<string, any>) => Promise<string>;
  /** SSE 是长连接，用完必须关，否则一直挂在浏览器里 */
  close: () => void;
  listTools: () => Promise<McpToolInfo[]>;
  protocolVersion: string;
  serverName: string;
  serverVersion: string;
  /** streamable 是 Mcp-Session-Id，sse 是 message 地址里的 session_id */
  sessionLabel: string;
  transport: McpTransport;
}

function initParams(): Record<string, any> {
  return {
    capabilities: {},
    clientInfo: { name: 'kb-subscription-debug', version: '1.0' },
    protocolVersion: PROTOCOL_VERSION,
  };
}

/** schema 里的类型可能是 'string' 也可能是 ['string','null']，统一成一个可展示的类型名 */
function paramType(raw: any): string {
  const t = raw?.type;
  if (typeof t === 'string') return t;
  if (Array.isArray(t)) return String(t.find((x) => x !== 'null') || '');
  if (Array.isArray(raw?.enum)) return 'string';
  return '';
}

function normalizeTools(envelope: any): McpToolInfo[] {
  const tools = Array.isArray(envelope?.result?.tools)
    ? envelope.result.tools
    : [];
  return tools.map((tool: any) => {
    const schema = tool?.inputSchema || {};
    const required: string[] = Array.isArray(schema.required)
      ? schema.required.map(String)
      : [];
    return {
      description: String(tool?.description || ''),
      name: String(tool?.name || ''),
      params: Object.entries<any>(schema.properties || {}).map(
        ([key, raw]): McpToolParam => ({
          description: String(raw?.description || ''),
          name: key,
          required: required.includes(key),
          type: paramType(raw),
        }),
      ),
      title: String(tool?.title || ''),
    };
  });
}

/** kb_search 的回执是给人读的文本；isError 也照样回 200，所以原文必须留住 */
function toolText(result: any): string {
  const texts = Array.isArray(result?.content)
    ? result.content
        .filter((item: any) => item?.type === 'text')
        .map((item: any) => String(item.text ?? ''))
    : [];
  const body = texts.join('\n');
  if (result?.isError)
    return `工具执行失败：\n${body || JSON.stringify(result, null, 2)}`;
  return body || JSON.stringify(result ?? {}, null, 2);
}

/** Streamable HTTP：一问一答，会话 id 从 initialize 的响应头里拿 */
async function connectStreamable(
  token: string,
  url: string,
): Promise<McpClient> {
  const { payload, sessionId } = await postRpc({
    method: 'initialize',
    params: initParams(),
    sessionId: '',
    token,
    url,
  });
  const info = payload?.result || {};
  // initialized 通知发不出去不算握手失败（部分服务端会忽略），只吞不报
  if (sessionId) {
    try {
      await postRpc({
        method: 'notifications/initialized',
        notify: true,
        sessionId,
        token,
        url,
      });
    } catch {
      // 忽略
    }
  }
  const send = async (
    method: string,
    params?: Record<string, any>,
  ): Promise<any> => {
    const res = await postRpc({ method, params, sessionId, token, url });
    return res.payload;
  };
  return {
    async callTool(name, args) {
      const envelope = await send('tools/call', { arguments: args, name });
      return toolText(envelope?.result);
    },
    close() {
      // 没有常驻连接要收
    },
    async listTools() {
      return normalizeTools(await send('tools/list', {}));
    },
    protocolVersion: String(info.protocolVersion || ''),
    serverName: String(info.serverInfo?.name || ''),
    serverVersion: String(info.serverInfo?.version || ''),
    sessionLabel: sessionId,
    transport: 'streamable',
  };
}

// ---------- SSE：GET 建长连接，服务端先推 endpoint 事件；POST 只回 202，结果从流里回来 ----------

interface SseFrame {
  data: string;
  event: string;
}

interface SseChannel {
  close: () => void;
  notify: (method: string) => Promise<void>;
  request: (method: string, params?: Record<string, any>) => Promise<any>;
  sessionId: string;
}

function parseFrame(chunk: string): SseFrame {
  let event = 'message';
  const data: string[] = [];
  for (const line of chunk.split(/\r?\n/)) {
    if (line.startsWith('event:')) event = line.slice(6).trim();
    else if (line.startsWith('data:')) data.push(line.slice(5).trim());
  }
  return { data: data.join('\n'), event };
}

/** 按空行切帧；末尾凑不满一帧的留在 rest 里等下一个分片 */
function drainFrames(buffer: string): { frames: string[]; rest: string } {
  const parts = buffer.split(/\r?\n\r?\n/);
  const rest = parts.pop() ?? '';
  return { frames: parts.filter(Boolean), rest };
}

/** 报错时只给路径，不把 token 明文重复粘进错误文案 */
function urlPathName(url: string): string {
  try {
    return new URL(url, pageOrigin() || undefined).pathname;
  } catch {
    return url;
  }
}

/** 被 nginx / 前端路由接管的特征：回了 HTML 而不是 JSON / event-stream */
function isHtmlReply(headers: Headers): boolean {
  return (headers.get('content-type') || '').includes('text/html');
}

/**
 * endpoint 事件里的 message 地址有几种写法（取决于 SDK 版本与它是否尊重 root_path）：
 * 绝对地址、带子应用挂载点（/mcp-sse/messages/）、只给 /messages/。而浏览器真能访问的
 * 路径是 /api/rag/mcp-sse/messages/——前缀由 nginx + 网关的路由决定，丢了就 404。
 * 与其猜哪一种，不如把候选地址按可能性列出，POST 吃 404 时自动换下一个。
 */
function messageUrlCandidates(endpoint: string, sseUrl: string): string[] {
  let sse: URL;
  try {
    sse = new URL(sseUrl, pageOrigin() || undefined);
  } catch {
    return [];
  }
  const out: string[] = [];
  const push = (full: string) => {
    if (full && !out.includes(full)) out.push(full);
  };
  let path = endpoint;
  // 绝对地址：origin 是浏览器真能访问的才直接照用（容器内地址根本发不出去），
  // 但无论如何都把它的 path 按对外前缀重拼一份当后备
  if (/^https?:\/\//i.test(endpoint)) {
    let abs: URL;
    try {
      abs = new URL(endpoint);
    } catch {
      return [];
    }
    if (!isInternalOrigin(abs.origin)) push(abs.toString());
    path = `${abs.pathname}${abs.search}`;
  }
  if (!path.startsWith('/')) {
    push(new URL(path, sse).toString());
    return out;
  }
  const prefix = sse.pathname.replace(/\/[^/]*$/, '');
  // 地址里已经带了对外前缀（/api/rag/mcp-sse/...）就别再拼一遍
  if (prefix && path.startsWith(prefix)) push(`${sse.origin}${path}`);
  // 只带了子应用挂载点（/mcp-sse/...）：把这一段换成对外前缀
  const last = prefix.split('/').findLast(Boolean) || '';
  if (last && path.startsWith(`/${last}`))
    push(`${sse.origin}${prefix}${path.slice(last.length + 1)}`);
  push(`${sse.origin}${prefix}${path}`);
  push(`${sse.origin}${path}`);
  return out;
}

function withTimeout<T>(label: string, ms: number, op: Promise<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(
      () => reject(new Error(`${label}（超过 ${Math.round(ms / 1000)}s）`)),
      ms,
    );
    op.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}

async function openSseChannel(
  timeoutMs: number,
  token: string,
  url: string,
): Promise<SseChannel> {
  const ctrl = new AbortController();
  let resp: Response;
  try {
    resp = await fetch(url, {
      headers: { Accept: 'text/event-stream', 'X-Sub-Token': token },
      method: 'GET',
      signal: ctrl.signal,
    });
  } catch (error: any) {
    throw new Error(`连不上 MCP（SSE）：${error?.message || error}`);
  }
  if (!resp.ok) {
    const text = await resp.text().catch(() => '');
    ctrl.abort();
    const tail =
      resp.status === 404
        ? '（service_rag 没挂上 /mcp-sse：看启动日志有没有「知识库订阅 MCP 已挂载」）'
        : '';
    throw new Error(
      `SSE 入口不通：${urlPathName(url)} 回 HTTP ${resp.status}${
        text ? ` — ${text.slice(0, 200)}` : ''
      }${tail}`,
    );
  }
  const stream = resp.body;
  if (!stream) {
    ctrl.abort();
    throw new Error('浏览器没有拿到 SSE 流（响应体为空）');
  }
  const reader = stream.getReader();

  const pending = new Map<
    number,
    { reject: (error: any) => void; resolve: (value: any) => void }
  >();
  let candidates: string[] = [];
  let endpointAt = 0;
  let endpointUsed = '';
  let sessionId = '';
  let settled = false;
  let abortEndpoint: (error: any) => void = () => {};
  let readyEndpoint: () => void = () => {};
  const endpointReady = new Promise<void>((res, rej) => {
    readyEndpoint = res;
    abortEndpoint = rej;
  });
  let seq = 0;

  const failAll = (message: string) => {
    for (const hit of pending.values()) hit.reject(new Error(message));
    pending.clear();
  };

  const onFrame = (frame: SseFrame) => {
    if (frame.event === 'endpoint') {
      candidates = messageUrlCandidates(frame.data, url);
      endpointAt = 0;
      const hit = /[?&]session_id=([^&]+)/.exec(frame.data);
      sessionId = hit?.[1] ? decodeURIComponent(hit[1]) : '';
      if (candidates.length === 0)
        abortEndpoint(new Error('endpoint 事件里的地址无法解析'));
      else if (!settled) {
        settled = true;
        readyEndpoint();
      }
      return;
    }
    if (!frame.data || frame.event === 'ping') return;
    let payload: any;
    try {
      payload = JSON.parse(frame.data);
    } catch {
      return;
    }
    const id = Number(payload?.id);
    // 没有 id 的是通知/心跳；对不上号的说明早已超时或从 POST 响应里拿过了
    if (!Number.isFinite(id)) return;
    const hit = pending.get(id);
    if (!hit) return;
    pending.delete(id);
    if (payload.error) hit.reject(new Error(JSON.stringify(payload.error)));
    else hit.resolve(payload);
  };

  // 读流是后台任务：流一断，所有在途请求立刻判失败，不让 UI 干等
  void (async () => {
    const decoder = new TextDecoder();
    let buffer = '';
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value) buffer += decoder.decode(value, { stream: true });
        const drained = drainFrames(buffer);
        buffer = drained.rest;
        for (const chunk of drained.frames) onFrame(parseFrame(chunk));
      }
      failAll('SSE 连接已断开');
    } catch (error: any) {
      if (!settled) abortEndpoint(error);
      failAll(`SSE 连接中断：${error?.message || error}`);
    } finally {
      ctrl.abort();
    }
  })();

  try {
    await withTimeout('等不到 SSE 的 endpoint 事件', timeoutMs, endpointReady);
  } catch (error: any) {
    ctrl.abort();
    throw new Error(`SSE 握手失败：${error?.message || error}`);
  }

  const post = async (body: Record<string, any>): Promise<Response> => {
    // 第一个候选地址打空就换下一个（见 messageUrlCandidates）
    for (;;) {
      const target = candidates[endpointAt] || '';
      if (!target) throw new Error('endpoint 事件没给出可用的 message 地址');
      endpointUsed = target;
      let res: Response;
      try {
        res = await fetch(target, {
          body: JSON.stringify(body),
          headers: {
            Accept: 'application/json, text/event-stream',
            'Content-Type': 'application/json',
            'MCP-Protocol-Version': PROTOCOL_VERSION,
            'X-Sub-Token': token,
          },
          method: 'POST',
          signal: ctrl.signal,
        });
      } catch (error: any) {
        throw new Error(`发不出 ${body.method}：${error?.message || error}`);
      }
      // 前缀不对时不一定回 404，也常被 nginx / 前端路由兜底成一个 HTML 页面
      const miss = res.status === 404 || (res.ok && isHtmlReply(res.headers));
      if (miss && endpointAt < candidates.length - 1) {
        await res.text().catch(() => '');
        endpointAt += 1;
        continue;
      }
      if (!res.ok) {
        const text = await res.text().catch(() => '');
        throw new Error(
          `${body.method} 被拒：${urlPathName(target)} 回 HTTP ${res.status}${
            text ? ` — ${text.slice(0, 200)}` : ''
          }`,
        );
      }
      return res;
    }
  };

  const request = async (method: string, params?: Record<string, any>) => {
    seq += 1;
    const id = seq;
    const body: Record<string, any> = { id, jsonrpc: '2.0', method };
    if (params) body.params = params;
    // 先挂号再发请求：服务端可能在 POST 响应回来之前就把结果推下来了
    const waiter = new Promise<any>((res, rej) =>
      pending.set(id, { reject: rej, resolve: res }),
    );
    try {
      const resp2 = await post(body);
      const html = isHtmlReply(resp2.headers);
      const text = await resp2.text().catch(() => '');
      const inline = parseRpcPayload(text);
      if (inline?.result !== undefined || inline?.error !== undefined) {
        pending.delete(id);
        if (inline.error) throw new Error(JSON.stringify(inline.error));
        return inline;
      }
      // 候选地址全跑完还是不像 MCP 的回执：直接报错，别让人干等一轮超时
      if (html)
        throw new Error(
          `${method} 打到 ${urlPathName(endpointUsed)} 回的是 HTML，不是 JSON-RPC（message 路径没落到 MCP 子应用）`,
        );
      return await withTimeout(`${method} 等不到响应`, timeoutMs, waiter);
    } catch (error) {
      pending.delete(id);
      throw error;
    }
  };

  const notify = async (method: string) => {
    try {
      const res = await post({ jsonrpc: '2.0', method });
      await res.text().catch(() => '');
    } catch {
      // 通知丢了不影响后续调用（服务端本来就可能忽略），只吞
    }
  };

  return {
    close: () => {
      if (!settled) abortEndpoint(new Error('连接已关闭'));
      failAll('连接已关闭');
      ctrl.abort();
    },
    notify,
    request,
    sessionId,
  };
}

async function connectSse(
  timeoutMs: number,
  token: string,
  url: string,
): Promise<McpClient> {
  const channel = await openSseChannel(timeoutMs, token, url);
  try {
    const init = await channel.request('initialize', initParams());
    const info = init?.result || {};
    await channel.notify('notifications/initialized');
    return {
      async callTool(name, args) {
        const envelope = await channel.request('tools/call', {
          arguments: args,
          name,
        });
        return toolText(envelope?.result);
      },
      close: () => channel.close(),
      async listTools() {
        return normalizeTools(await channel.request('tools/list', {}));
      },
      protocolVersion: String(info.protocolVersion || ''),
      serverName: String(info.serverInfo?.name || ''),
      serverVersion: String(info.serverInfo?.version || ''),
      sessionLabel: channel.sessionId,
      transport: 'sse',
    };
  } catch (error) {
    channel.close();
    throw error;
  }
}

/**
 * 建一条 MCP 会话：两种传输都跑完 initialize → notifications/initialized，
 * 之后的取工具与调用复用同一条会话。token 无效时网关就在这一步回 401/403/429
 * （到不了 MCP 协议层），协议层不通则是 406/400。
 */
export async function mcpConnect(opts: {
  timeoutMs?: number;
  token: string;
  transport: McpTransport;
  url: string;
}): Promise<McpClient> {
  if (!opts.url) throw new Error('这条订阅没有开放对应的 MCP 端点');
  const timeoutMs = opts.timeoutMs ?? 20_000;
  return opts.transport === 'sse'
    ? connectSse(timeoutMs, opts.token, opts.url)
    : connectStreamable(opts.token, opts.url);
}
