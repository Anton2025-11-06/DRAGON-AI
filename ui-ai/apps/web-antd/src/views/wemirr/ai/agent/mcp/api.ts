import { defHttp } from '#/api/request';

export interface McpServerConfigPageReq {
  current: number;
  size: number;
  column?: string;
  asc?: boolean;
  name?: string;
  status?: boolean;
}

export interface McpServerConfig {
  id: number;
  name: string;
  type: string; // STDIO/SSE/STREAMABLE_HTTP
  command?: string;
  args?: string; // JSON字符串
  url?: string; // SSE / Streamable HTTP 连接地址
  env?: string; // JSON字符串
  description?: string;
  /** 非创建人且非管理员时后端隐藏连接 url（url 为空且此标记为真） */
  urlHidden?: boolean;
  status: boolean;
  createdTime?: string;
  updatedTime?: string;
  /** 认证方式，缺省 NONE（后端不下发任何认证列时按 NONE 处理） */
  authType?: McpAuthType;
  /** 凭证归属：SHARED 全连接一份 / USER 每人一份 */
  authScope?: McpAuthScope;
  /** 认证声明（可下发的那份，clientSecret 已被剔成 hasClientSecret） */
  authConfig?: McpAuthConfig;
  /** 连接级共享凭证是否已填过值（值本身绝不下发） */
  authConfigured?: boolean;
}

/**
 * 认证方式：无 / 静态凭证 / 授权码跳转 / 设备码扫码 / CLI 托管
 * （CLI 托管的登录命令要跑在沙箱里，只能在深度探索页现场发起）
 */
export type McpAuthType = 'CLI' | 'DEVICE' | 'NONE' | 'OAUTH' | 'STATIC';
/** 凭证归属 */
export type McpAuthScope = 'SHARED' | 'USER';

/** 静态凭证声明的一个字段（auth_config.fields 的行，前端据此渲染表单） */
export interface McpAuthFieldDecl {
  /** 取值键，同时是注入映射引用的名字与 STDIO 下的环境变量名 */
  key: string;
  label?: string;
  placeholder?: string;
  /** 缺省即必填（与后端 missing_static_fields 同一口径） */
  required?: boolean;
  /** 密码框呈现；不给时前端按字段名含 secret/token/key 猜一个 */
  secret?: boolean;
}

/** 注入规则：{field,prefix} 取单字段，{template} 拼多个字段 */
export interface McpAuthInjectRule {
  field?: string;
  prefix?: string;
  template?: string;
}

/**
 * 认证声明（auth_config）：STATIC 用 fields/headers/query，
 * OAUTH/DEVICE 用端点覆盖（留空即按 .well-known 自动发现），
 * CLI 用一组沙箱内命令（loginCommand/statusCommand/…）。
 * 非标 IdP（钉钉一类）另有四个口子：pkce/tokenBody/paramAliases/authorizeParams。
 */
export interface McpAuthConfig {
  /** 往授权跳转追加厂商私有参数，如 {prompt:'consent'} */
  authorizeParams?: Record<string, string>;
  authorizeUrl?: string;
  /** CLI：授权链接优先匹配这个域名（CLI 输出里往往有好几条 url） */
  authUrlDomain?: string;
  /** CLI：判断「包是不是已经装过」的探针，写了才不会每次认证都重装一遍 */
  checkCommand?: string;
  clientId?: string;
  /** 只写不读：下发时被剔掉，换成 hasClientSecret */
  clientSecret?: string;
  deviceAuthorizationUrl?: string;
  fields?: McpAuthFieldDecl[];
  hasClientSecret?: boolean;
  headers?: Record<string, McpAuthInjectRule>;
  /** CLI：装 CLI 本身（沙箱里已装 node/npm，npm i -g xxx 即可） */
  installCommand?: string;
  issuer?: string;
  /**
   * CLI：授权链接上携带设备短码的参数名，缺省 user_code（钉钉/GitHub/MS 同名）。
   * 填别的名字适配厂商私有叫法，填空串表示「不要把码拼到链接上」。
   */
  loginCodeParam?: string;
  /** CLI：登录命令，阻塞到用户扫完码，故在沙箱里后台跑 */
  loginCommand?: string;
  /**
   * CLI：跑登录/状态命令前导出到沙箱 shell 的变量，如 {DWS_CONFIG_DIR:'~/.dws'}。
   * 与 auth_config 里的 env 无关：那个是注入给 MCP 子进程的环境变量（自动加 MCP_ 前缀）。
   * 键名含 SECRET/TOKEN/KEY 一类字的值下发时被脱敏成 ***，没改动就别重填。
   */
  loginEnv?: Record<string, string>;
  /** CLI：本次登录等待上限（秒），封顶 900 */
  loginTimeout?: number;
  /** CLI：npm -g 的 bin 目录不在沙箱默认 PATH 里时补一段 */
  pathExtra?: string;
  /** 非标 IdP 不接受 PKCE 时显式关掉（缺省即按发现结果自动带） */
  pkce?: boolean;
  /** 出站参数改名，如 {grant_type:'grantType',client_id:'clientId'} */
  paramAliases?: Record<string, string>;
  query?: Record<string, McpAuthInjectRule>;
  registrationUrl?: string;
  /** RFC8707 resource indicator，缺省用连接 url；厂商不认时给 false 关掉 */
  resource?: false | string;
  /** 扫码提示文案（OAUTH/DEVICE/CLI 弹窗里显示） */
  scanHint?: string;
  scopes?: string;
  /** CLI：查「现在登录了吗」 */
  statusCommand?: string;
  /** CLI：正则，命中即算已登录 */
  statusMatch?: string;
  /** CLI：键值判据，状态输出的 JSON 里每个键都对上才算已登录 */
  statusMatchJson?: Record<string, any>;
  /** 非标 IdP 要 JSON 请求体时给 "json"（缺省是 OAuth 的表单编码） */
  tokenBody?: string;
  /** CLI：把 token 打到标准输出的命令 */
  tokenCommand?: string;
  /** CLI：token 埋在该 JSON 的哪个私有键里 */
  tokenField?: string;
  /** CLI：或者直接从沙箱里这个文件读 token（支持 ~ 前缀） */
  tokenPath?: string;
  tokenUrl?: string;
}

/** 一台连接对「当前用户」的认证状态（GET /mcp-auth/{id}/status） */
export interface McpAuthStatus {
  authConfig?: McpAuthConfig;
  authScope?: McpAuthScope;
  authType?: McpAuthType;
  /** 有 refresh_token 且没过期 = 平台能自己续，用户不必重连 */
  canRefresh?: boolean;
  /** 已过期（区别「从没认证过」：过期要提示重连，未认证要提示首次认证） */
  expired?: boolean;
  /** token 到期时刻（unix 秒），null = 长期有效 */
  expiresAt?: null | number;
  issuer?: string;
  /** STATIC：还差哪几个必填字段没填 */
  missingFields?: string[];
  needsAuth?: boolean;
  scope?: string;
  authorized: boolean;
}

/** 发起现场认证的回执（POST /mcp-auth/{id}/connect），前端只认 mode 分支 */
export interface McpAuthConnectResult extends Partial<McpAuthStatus> {
  /** 从 CLI 输出里抓到的授权链接：只在上次登录还活着时直接给出（同 poll） */
  authUrl?: string;
  /** OAUTH 用：新窗口打开它 */
  authorizeUrl?: string;
  /** 本次授权会话还能活多久（秒）：设备码 TTL、OAuth 扫码超时都靠它画倒计时 */
  expiresIn?: number;
  interval?: number;
  /** CLI：接上上一次登录时顺手回一份日志尾部（只给进度看，不当判据） */
  logTail?: string;
  mode: 'CLI' | 'DEVICE' | 'NONE' | 'OAUTH' | 'STATIC';
  /** CLI：接上了沙箱里还没结束的那次登录（没有重起一轮） */
  resumed?: boolean;
  scanHint?: string;
  /** CLI：installing-还在装包 / waiting-已给出链接在等扫码 */
  stage?: string;
  state?: string;
  userCode?: string;
  verificationUri?: string;
  verificationUriComplete?: string;
}

/** 轮询回执（POST /mcp-auth/{id}/poll） */
export interface McpAuthPollResult {
  authorized: boolean;
  expiresAt?: null | number;
  interval?: number;
  message?: string;
  status:
    'authorized' | 'denied' | 'expired' | 'none' | 'pending' | 'slow_down';
  waitSeconds?: number;
}

/**
 * CLI 托管认证的轮询回执（POST /api/harness/mcp-auth/{id}/poll）。
 * 比设备码那份额外带回授权链接与日志尾部：链接是从沙箱里的登录输出上扫的，
 * 发起那一刻还没打印，只能等轮询逐步推进。
 */
export interface McpCliAuthPollResult {
  authorized: boolean;
  /**
   * 从 CLI 输出里抓到的授权链接（已尽量带上设备短码），未打印时为空。
   * 厂商常把「已填码的深链」与「要手输的裸链」两条都打出来，取的是前者。
   */
  authUrl?: string;
  expiresAt?: null | number;
  /** 登录日志尾部（只给人看进度，不当判据） */
  logTail?: string;
  message?: string;
  /** installing-还在装包 / waiting-已给出链接在等扫码 */
  stage?: string;
  status: 'authorized' | 'failed' | 'none' | 'pending';
  /** 从登录输出里抓到的设备短码：链接没带码时给用户手抄，带了也留着核对 */
  userCode?: string;
  waitSeconds?: number;
}

/**
 * CLI 托管认证的登出回执（POST /api/harness/mcp-auth/{id}/logout）。
 * 平台侧的凭证登记总是会被清掉（清库在前），这三项只回答「沙箱里那一份撤干净了没」：
 * 没声明登出命令与通道起不来是两件事，得分开说，否则用户以为厂商那边也退出了。
 */
export interface McpCliLogoutResult {
  authorized: false;
  /** 该连接的 auth_config 里有没有 logoutCommand */
  logoutDeclared?: boolean;
  /** 沙箱里的 logoutCommand 是否执行到位 */
  logoutOk?: boolean;
  /** 没执行到位的原因（给人原话） */
  logoutError?: string;
  mode: 'CLI';
}

/** 保存前探授权服务器的结果（POST /mcp-auth/discover） */
export interface McpAuthDiscoverResult {
  authorizationEndpoint?: string;
  deviceAuthorizationEndpoint?: string;
  issuer?: string;
  pkceS256?: boolean;
  registrationEndpoint?: string;
  scopesSupported?: string;
  tokenEndpoint?: string;
}

export interface McpServerConfigSaveReq {
  name: string;
  type: string;
  command?: string;
  args?: string;
  url?: string;
  env?: string;
  description?: string;
  status?: boolean;
  authType?: McpAuthType;
  authScope?: McpAuthScope;
  authConfig?: McpAuthConfig;
  /**
   * 表单里现填的凭证取值：保存时映射成 auth_secret（仅 SHARED 档会落库）、
   * 测连接时映射成 auth_values（只用于本次探测）。
   */
  authValues?: Record<string, any>;
}

export interface McpConnectionTestResult {
  success: boolean;
  errorMessage?: string;
  serverName?: string;
  toolCount?: number;
  responseTime?: number;
  /** 失败原因是「没认证/已过期」：用户自己能解，页面该弹现场认证而不是只报红字 */
  authRequired?: boolean;
  authCode?: string;
}

export interface McpToolInfo {
  name: string;
  description?: string;
  /** MCP 工具输入参数 JSON Schema（tools/list 返回，仅展示） */
  inputSchema?: Record<string, any>;
}

/** 工具调用结果（与后端 _tool_result_to_dict 一致） */
export interface McpToolCallResult {
  /** 文本/资源内容拼接结果 */
  content: string;
  /** 图片/音频等二进制转 data URI 或资源 URI */
  urls: string[];
  isError: boolean;
  /** 结构化输出（部分工具给 JSON） */
  structured?: null | Record<string, any>;
}

// 分页查询
export const PageList = (params: McpServerConfigPageReq) =>
  defHttp.post<{ records: McpServerConfig[]; total: number }>(
    '/api/workflow/mcp-server/page',
    params,
  );

/**
 * 表单里的 JSON 文本域 → 对象：留空算「本次不改」（undefined，不拼进请求体），
 * 写坏了抛人话——这一层不兼容就会得到一句后端回的「字段必须是 JSON 对象」，
 * 看不出是哪个框写错了。
 */
export function parseAuthJson(
  text: any,
  label: string,
): Record<string, any> | undefined {
  if (text === null || text === undefined) return undefined;
  if (typeof text === 'object') {
    return Array.isArray(text) ? undefined : (text as Record<string, any>);
  }
  const raw = String(text).trim();
  if (!raw) return undefined;
  let data: any;
  try {
    data = JSON.parse(raw);
  } catch {
    throw new Error(`${label}不是合法的 JSON 对象`);
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw new Error(`${label}必须是 JSON 对象`);
  }
  return data;
}

/** 对象 → JSON 文本域（缩排两格，否则人改不了） */
export function stringifyAuthJson(value: any): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  return JSON.stringify(value, null, 2);
}

/**
 * 表单里的认证那一块 → 后端列名：响应是 camelCase、请求体是 snake_case（后端
 * pydantic 模型就这么定的），而 form 直接透传的老写法一碰 auth_type 就会静默丢字段
 * （pydantic 默认忽略多余键），所以在 api 层显式映射一次。
 *
 * 取值那一栏在两个入口名字不同：保存叫 auth_secret（落库）、测试叫 auth_values
 * （不落库），不分成两个函数就会把“只是测一下”的值写进数据库。
 */
function authPart(form: Record<string, any>, valuesKey: string) {
  const { authType, authScope, authConfig, authValues, ...rest } = form || {};
  const body: Record<string, any> = { ...rest };
  if (authType) body.auth_type = authType;
  if (authScope) body.auth_scope = authScope;
  // 文本域里的 JSON 在这一步转正：表单与后端对象两套形状只允许在这一处转换
  const config = parseAuthJson(authConfig, '认证配置');
  if (config && Object.keys(config).length > 0) body.auth_config = config;
  // 空值一律不传：编辑时留空等于「不改密钥」，传个空反而会把已存的值清掉
  const values = parseAuthJson(authValues, '凭证取值');
  if (values && Object.keys(values).length > 0) body[valuesKey] = values;
  return body;
}

const toSaveBody = (form: Record<string, any>) => authPart(form, 'auth_secret');
const toTestBody = (form: Record<string, any>) => authPart(form, 'auth_values');

// 新增配置
export const AddObj = (data: McpServerConfigSaveReq) =>
  defHttp.post('/api/workflow/mcp-server/create', toSaveBody(data));

// 修改配置
export const UpdateObj = (id: number, data: McpServerConfigSaveReq) =>
  defHttp.put(`/api/workflow/mcp-server/${id}/modify`, toSaveBody(data));

// 删除配置
export const DelObj = (id: number) =>
  defHttp.delete(`/api/workflow/mcp-server/${id}`);

// 测试连接（按ID）
export const TestConnection = (id: number) =>
  defHttp.post<McpConnectionTestResult>(
    `/api/workflow/mcp-server/${id}/test-connection`,
  );

// 测试连接（按当前表单参数，添加/编辑弹窗内“测试”按钮使用）
export const TestParams = (data: Partial<McpServerConfigSaveReq>) =>
  defHttp.post<McpConnectionTestResult>(
    '/api/workflow/mcp-server/test-params',
    toTestBody(data as Record<string, any>),
  );

// 获取工具列表
export const GetTools = (id: number) =>
  defHttp.get<McpToolInfo[]>(`/api/workflow/mcp-server/${id}/tools`);

// 调用工具（查看工具页的「测试」按钮）
export const CallTool = (
  id: number,
  toolName: string,
  args: Record<string, any>,
) =>
  defHttp.post<McpToolCallResult>(`/api/workflow/mcp-server/${id}/call-tool`, {
    tool_name: toolName,
    arguments: args,
  });

// 切换启用状态
export const ToggleStatus = (id: number, status: boolean) =>
  defHttp.request(`/api/workflow/mcp-server/${id}/status`, {
    method: 'PATCH',
    params: { status },
  });

// ==================== 连接认证（/mcp-auth，与连接配置管理分开的两件事） ====================

/**
 * 授权回跳地址：必须浏览器能直接打到、且网关放行的那一个。
 * 按当前页面 origin 算（开发态 vite 代理、部署态 nginx 入口都各自指对），
 * 后端拿不到可信 host 时会自己按转发头兜底。
 */
export const oauthCallbackUri = () =>
  `${window.location.origin}/api/workflow/mcp-auth/oauth/callback`;

// 我对该连接的认证状态
export const AuthStatus = (id: number) =>
  defHttp.get<McpAuthStatus>(`/api/workflow/mcp-auth/${id}/status`);

// 发起一次现场认证（按连接的认证方式回 mode：填表 / 开新窗口 / 展示扫码码）
export const AuthConnect = (id: number, redirectUri = oauthCallbackUri()) =>
  defHttp.post<McpAuthConnectResult>(`/api/workflow/mcp-auth/${id}/connect`, {
    redirect_uri: redirectUri,
  });

// 轮询认证结果（设备码主用；OAuth 弹窗回不来时作兜底）
export const AuthPoll = (id: number) =>
  defHttp.post<McpAuthPollResult>(`/api/workflow/mcp-auth/${id}/poll`);

// 保存静态凭证取值（SHARED 写连接配置、USER 写本人凭证）
export const AuthSaveValues = (id: number, values: Record<string, string>) =>
  defHttp.post<McpAuthStatus>(`/api/workflow/mcp-auth/${id}/values`, {
    values,
  });

// 断开认证（清本人凭证）
export const AuthRevoke = (id: number) =>
  defHttp.delete(`/api/workflow/mcp-auth/${id}`);

// 保存前探一下授权服务器端点（编辑表单用，会真发外部请求）
export const AuthDiscover = (data: {
  authConfig?: McpAuthConfig;
  authType?: McpAuthType;
  url?: string;
}) =>
  defHttp.post<McpAuthDiscoverResult>('/api/workflow/mcp-auth/discover', {
    url: data.url,
    auth_type: data.authType || 'OAUTH',
    auth_config: data.authConfig || {},
  });

// ==================== CLI 托管认证（第 5 类，只走 harness 的沙箱口） ====================
// 为什么不挂在 /api/workflow/mcp-auth：登录命令必须在沙箱里跑，而沙箱只有 service_harness
// 那个进程管得到（workflow 侧的 MCP 列表页根本没有执行通道），所以它在管理页连不上。

/**
 * 发起 CLI 托管登录（写登录脚本 + nohup 后台拉起）。
 * session_id 只是 manager 的定位入参：沙箱按 PER_USER 归属，同一用户跨会话都是那一只。
 * 冷启动可能触发分钟级沙箱 bootstrap，这里给 120s；弹窗里靠 stage 文案说明在等什么。
 * force：沙箱里已有一次登录在等扫码时，默认是接上它而不是重扫一个码，
 * 要换账号重登才传 true。
 */
export const CliAuthConnect = (id: number, sessionId = '', force = false) =>
  defHttp.post<McpAuthConnectResult>(
    `/api/harness/mcp-auth/${id}/connect`,
    null,
    { params: { session_id: sessionId, force }, timeout: 120_000 },
  );

/** 轮询一次：探成则平台顺手把 token 收回凭证库（worker 建连只能用库里那份） */
export const CliAuthPoll = (id: number, sessionId = '') =>
  defHttp.post<McpCliAuthPollResult>(`/api/harness/mcp-auth/${id}/poll`, null, {
    params: { session_id: sessionId },
    timeout: 45_000,
  });

/**
 * CLI 托管连接的真·登出：除了清平台侧凭证（与 AuthRevoke 同源），还在沙箱里跑该连接的
 * logoutCommand 把厂商 CLI 自己那份登录态一起撤掉。不走它的话，沙箱里那个 CLI 到下一次
 * 发起认证前都还认得这个人。
 * session_id 同 CliAuthConnect（沙箱按 PER_USER 归属，与会话无关）。
 * 超时给 120s：沙箱冷启动可能分钟级，而登出要先清完库才碰沙箱，慢不会把已清的部分吐回来。
 */
export const CliAuthLogout = (id: number, sessionId = '') =>
  defHttp.post<McpCliLogoutResult>(`/api/harness/mcp-auth/${id}/logout`, null, {
    params: { session_id: sessionId },
    timeout: 120_000,
  });
