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
 * - 前端按「手动填写 > 后端对外地址 > 当前页面 origin」择优重建，端口自然跟着入口走；
 * - 手动填写口留给 nginx 前面还有一层 LB、或要替别人的机器复制地址的场景。
 * - 手填口拆成「IP/域名 + 端口」两格（composeBase/splitOrigin）：运维只会填
 *   `8.146.233.56` + `12345`，不应该要求他们拼出合法 URL。
 *
 * 调试一律走当前页面 origin（同源）：订阅入口本身就在 /api/** 下，跨源 fetch 会被
 * 浏览器的 CORS 拦掉（网关与 MCP 子应用都不发 CORS 头），同源既跑得通，又正好把
 * 「nginx → 网关鉴权限流 → service_rag」这条真实链路整条验一遍。
 */
import type { KbSubResp } from './api';

/** 手填地址的持久化键（清掉即回到自动判定） */
export const BASE_OVERRIDE_KEY = 'ai-rag-kb-sub-base-override';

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

function parseOrigin(origin: string): null | URL {
  try {
    return new URL(origin);
  } catch {
    return null;
  }
}

/** 当前页面用的协议（https 部署时手填地址不要退回 http） */
export function pageProtocol(): string {
  return (parseOrigin(pageOrigin())?.protocol || 'http:').replace(':', '');
}

/** 当前页面端口（nginx 的 UI_PORT，例如 12345；默认端口 80/443 时回空串） */
export function pagePort(): string {
  const u = parseOrigin(pageOrigin());
  if (!u) return '';
  return u.port || String(u.protocol === 'https:' ? 443 : 80);
}

/** 把一个 origin 拆回「IP/域名 + 端口」两格，供面板回填（默认端口 80/443 也显式给出来） */
export function splitOrigin(origin: string): { host: string; port: string } {
  const u = parseOrigin(origin || '');
  if (!u) return { host: '', port: '' };
  return {
    host: u.hostname,
    port: u.port || String(u.protocol === 'https:' ? 443 : 80),
  };
}

/**
 * 把「IP/域名 + 端口」两格拼成一个 base：用户要的是 http://<网关>:12345 这种形态，
 * 而不是一个需要自己记得补 http:// 与冒号的自由文本框。
 * 端口留空时用当前页面的端口（能打开这个页面，说明这个端口就是对外入口）；
 * IP 留空回空串 = 不覆盖，交给自动判定。
 */
export function composeBase(
  host?: string,
  port?: null | number | string,
): string {
  const raw = String(host || '').trim();
  if (!raw) return '';
  const scheme = /^[a-z][a-z\d+.-]*:\/\//i.test(raw)
    ? ''
    : `${pageProtocol() || 'http'}://`;
  // 已在 IP 里写了 :port 就不再用端口格覆盖它
  const hasPort = /:\d+$/.test(raw.replace(/\/$/, '')) || raw.includes(']');
  const tail = String(port ?? '').trim();
  const hostPort = hasPort || !tail ? raw : `${raw.replace(/\/$/, '')}:${tail}`;
  return normalizeOrigin(`${scheme}${hostPort}`);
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

/**
 * 归一用户手填的地址：允许 `8.146.233.56:12345`、`http://x:12345/`、`https://ai.x.com/path`
 * 这几种写法，统一成 `protocol://host[:port]`；填得不像地址就回空串（当作没填）。
 */
export function normalizeOrigin(input?: null | string): string {
  const raw = String(input || '').trim();
  if (!raw) return '';
  const candidate = /^[a-z][a-z\d+.-]*:\/\//i.test(raw) ? raw : `http://${raw}`;
  try {
    const u = new URL(candidate);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
    if (!u.hostname) return '';
    return u.origin;
  } catch {
    return '';
  }
}

export type BaseSource = 'backend' | 'manual' | 'page';

/**
 * 择优定出对外地址的 base，并给出它是怎么来的（页面要如实标注，
 * 否则用户不知道眼前这条地址到底是谁定的）。
 */
export function resolveBase(
  backendUrl: string,
  override: string,
  page = pageOrigin(),
): { base: string; source: BaseSource } {
  const manual = normalizeOrigin(override);
  if (manual) return { base: manual, source: 'manual' };
  const fromBackend = absoluteOrigin(backendUrl);
  if (fromBackend && !isInternalOrigin(fromBackend))
    return { base: fromBackend, source: 'backend' };
  if (page) return { base: page, source: 'page' };
  // 连页面 origin 都拿不到（SSR 预览之类）：只能退回后端给的那份，哪怕是容器地址
  return { base: absoluteOrigin(backendUrl), source: 'backend' };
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

/** 手填地址读写（localStorage，读失败当作没填） */
export function loadBaseOverride(): string {
  try {
    return localStorage.getItem(BASE_OVERRIDE_KEY) || '';
  } catch {
    return '';
  }
}

export function saveBaseOverride(value: string): void {
  try {
    const normalized = normalizeOrigin(value);
    if (normalized) localStorage.setItem(BASE_OVERRIDE_KEY, normalized);
    else localStorage.removeItem(BASE_OVERRIDE_KEY);
  } catch {
    // 隐私模式/配额满都不该影响主流程
  }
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

// ==================== 调试通道：MCP（Streamable HTTP） ====================

/**
 * 握手用的协议版本：写死 2025-03-26 而不是 SDK 的 LATEST_PROTOCOL_VERSION——
 * 服务端只接受 HANDSHAKE_PROTOCOL_VERSIONS 里的值，LATEST 每发一版就变，
 * 客户端不跟着升级就会在 initialize 上吃 400。协商结果以服务端回的为准。
 */
const PROTOCOL_VERSION = '2025-03-26';

export interface McpToolInfo {
  name: string;
  title: string;
  description: string;
  /** schema.properties 的键名（已按订阅画像裁剪，看不传哪些参数有效） */
  paramNames: string[];
  /** schema.required 的键名 */
  required: string[];
}

export interface McpHandshake {
  sessionId: string;
  protocolVersion: string;
  serverName: string;
  serverVersion: string;
  /** 服务端是否回发了会话 id：没有说明它是无状态模式，后续请求不能带这个头 */
  hasSession: boolean;
}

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

/**
 * MCP 握手：initialize + notifications/initialized，回会话 id 与服务端信息。
 * 订阅 token 无效时网关就在这一步回 401/403/429（不会走到 MCP 协议层）。
 */
export async function mcpHandshake(
  url: string,
  token: string,
): Promise<McpHandshake> {
  const { payload, sessionId } = await postRpc({
    method: 'initialize',
    url,
    token,
    sessionId: '',
    params: {
      protocolVersion: PROTOCOL_VERSION,
      clientInfo: { name: 'kb-subscription-debug', version: '1.0' },
      capabilities: {},
    },
  });
  const result = payload?.result || {};
  // initialized 通知发不出去不算握手失败（部分服务端会忽略），只吞不报
  if (sessionId) {
    try {
      await postRpc({
        method: 'notifications/initialized',
        url,
        token,
        sessionId,
        notify: true,
      });
    } catch {
      // 忽略
    }
  }
  return {
    sessionId,
    hasSession: Boolean(sessionId),
    protocolVersion: String(result.protocolVersion || ''),
    serverName: String(result.serverInfo?.name || ''),
    serverVersion: String(result.serverInfo?.version || ''),
  };
}

/** tools/list：回每个工具的名称/描述/入参名（订阅画像会裁 schema，这里看到的就是真开放的） */
export async function mcpListTools(
  url: string,
  token: string,
  sessionId: string,
): Promise<McpToolInfo[]> {
  const { payload } = await postRpc({
    method: 'tools/list',
    url,
    token,
    sessionId,
    params: {},
  });
  const tools = Array.isArray(payload?.result?.tools)
    ? payload.result.tools
    : [];
  return tools.map((tool: any) => {
    const schema = tool?.inputSchema || {};
    return {
      name: String(tool?.name || ''),
      title: String(tool?.title || ''),
      description: String(tool?.description || ''),
      paramNames: Object.keys(schema.properties || {}),
      required: Array.isArray(schema.required)
        ? schema.required.map(String)
        : [],
    };
  });
}

/** tools/call：回 content[].text 拼起来的原文（kb_search 的输出是给人读的文本） */
export async function mcpCallTool(opts: {
  args: Record<string, any>;
  name: string;
  sessionId: string;
  token: string;
  url: string;
}): Promise<string> {
  const { payload } = await postRpc({
    method: 'tools/call',
    url: opts.url,
    token: opts.token,
    sessionId: opts.sessionId,
    params: { name: opts.name, arguments: opts.args },
  });
  const result = payload?.result || {};
  const texts = Array.isArray(result.content)
    ? result.content
        .filter((item: any) => item?.type === 'text')
        .map((item: any) => String(item.text ?? ''))
    : [];
  const body = texts.join('\n');
  if (result.isError)
    return `工具执行失败：\n${body || JSON.stringify(result, null, 2)}`;
  return body || JSON.stringify(result, null, 2);
}
