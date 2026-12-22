<script lang="ts" setup name="KbSubDebugPanel">
/**
 * 订阅详情的在线调试面板：把「对外到底能不能调通」这件事在页面里就能验掉。
 *
 * 覆盖三条链路（都用 X-Sub-Token 打真实入口，不是 mock）：
 * - REST 库发现：GET /api/rag/subscription-kb-list
 * - REST 检索：POST /api/rag/subscription-retrieve（回执含 effectiveMode / warnings）
 * - MCP：Streamable HTTP 握手 → tools/list → kb_search
 *
 * 请求发往 props.debugBase（抽屉里那条对外地址：手填 IP/端口 或自动判定），
 * 路径取自后端回显的地址，因此校验的是
 * 「nginx → 网关（token 鉴权 + QPS 限流）→ service_rag」这条真实链路。
 * 手填了与页面不同源的地址时跨源跑不过 CORS（网关不发 CORS 头），面板会显式提醒。
 * MCP 的会话 id 由握手响应头 mcp-session-id 带下来，后续请求必须回带，所以
 * tools/list、kb_search 都依赖先握手；面板把每一步的 HTTP 状态与原文逐条列出来，
 * 失败时能一眼看出是网关挡的（401/403/429）还是 MCP 协议层挡的（406/400）。
 */
import type { KbSubResp } from './api';
import type { McpToolInfo, RestCallResult } from './call-urls';

import { computed, ref, watch } from 'vue';

import {
  ApiOutlined,
  ClearOutlined,
  CopyOutlined,
  PlayCircleOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons-vue';
import {
  Alert,
  Button,
  Input,
  message,
  Space,
  Tag,
  Textarea,
  Tooltip,
} from 'ant-design-vue';

import {
  callRest,
  mcpCallTool,
  mcpHandshake,
  mcpListTools,
  pageOrigin,
  withBase,
} from './call-urls';

const props = defineProps<{
  /** 这条订阅实际对外开放的入参名，用来生成默认请求体 */
  callableParams: string[];
  /** 调试发请求的 base：就是抽屉里那条对外地址（手填 IP/端口 或自动判定） */
  debugBase: string;
  /** 详情行（token 与后端回显的地址都在这里） */
  detail: KbSubResp;
}>();

const query = ref('订阅连通性测试');
const bodyText = ref('');
const restLoading = ref('');
const restResult = ref<null | RestCallResult>(null);
const restTitle = ref('');
const retrieveResult = ref<null | RestCallResult>(null);

/** 默认请求体：只带这条订阅真正认的入参，免得用户照抄一份被忽略的 body */
function buildBody(): string {
  const allowed = props.callableParams || [];
  const body: Record<string, any> = {
    query: query.value.trim() || '订阅连通性测试',
  };
  if (allowed.includes('top_k')) body.top_k = 5;
  // 三颗开关都得显式传 true 才启用，示例里显式给出，免得以为不传也会走那一路
  if (allowed.includes('rerank')) body.rerank = true;
  if (allowed.includes('with_graph')) body.with_graph = true;
  if (allowed.includes('graph_source_chunks')) body.graph_source_chunks = true;
  return JSON.stringify(body, null, 2);
}

function resetBody() {
  bodyText.value = buildBody();
}

const bodyError = computed(() => {
  const text = bodyText.value.trim();
  if (!text) return '请求体不能为空';
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))
      return '请求体必须是一个 JSON 对象';
    return '';
  } catch (error: any) {
    return `JSON 解析失败：${error?.message || error}`;
  }
});

function restUrl(kind: 'list' | 'retrieve'): string {
  const raw =
    kind === 'list'
      ? props.detail.restListUrl || props.detail.restUrl
      : props.detail.restUrl;
  return withBase(raw, props.debugBase);
}

async function runRest(kind: 'list' | 'retrieve') {
  if (bodyError.value && kind === 'retrieve')
    return message.warning(bodyError.value);
  const url = restUrl(kind);
  if (!url) return message.warning('这条订阅没有开放 REST 通道');
  restLoading.value = kind;
  restTitle.value =
    kind === 'list' ? 'GET subscription-kb-list' : 'POST subscription-retrieve';
  try {
    const res = await callRest({
      method: kind === 'list' ? 'GET' : 'POST',
      url,
      token: props.detail.subToken,
      body: kind === 'list' ? undefined : JSON.parse(bodyText.value),
    });
    restResult.value = res;
    if (kind === 'retrieve') retrieveResult.value = res;
    const ok =
      res.status >= 200 &&
      res.status < 300 &&
      (res.code === null || res.code === 200);
    if (ok) message.success(`${restTitle.value} 通过（${res.ms}ms）`);
    else
      message.warning(
        `${restTitle.value} 未通过：HTTP ${res.status} ${res.message || ''}`,
      );
  } catch (error: any) {
    restResult.value = null;
    message.error(error?.message || '调用失败');
  } finally {
    restLoading.value = '';
  }
}

// ==================== 检索回执要点 ====================

const retrieveSummary = computed(() => {
  const res = retrieveResult.value;
  if (!res) return null;
  const data = res.json?.data;
  if (!data) return null;
  const eff = data.effectiveMode || {};
  const gates = eff.gates || {};
  return {
    total: Array.isArray(data.hits) ? data.hits.length : (data.total ?? 0),
    kbIds: Array.isArray(data.kbIds)
      ? data.kbIds.join(',')
      : String(data.kbIds ?? ''),
    strategyMode: eff.strategyMode || '—',
    kbScopeMode: eff.kbScopeMode || '—',
    rerank: gates.rerank,
    withGraph: gates.withGraph,
    graphSourceChunks: gates.graphSourceChunks,
    warnings: Array.isArray(data.warnings) ? data.warnings : [],
  };
});

const prettyResult = computed(() => {
  const res = restResult.value;
  if (!res) return '';
  if (res.json) return JSON.stringify(res.json, null, 2);
  return res.raw || '（空响应体）';
});

const resultOk = computed(() => {
  const res = restResult.value;
  if (!res) return false;
  return (
    res.status >= 200 &&
    res.status < 300 &&
    (res.code === null || res.code === 200)
  );
});

const curlLike = computed(() => {
  const res = restResult.value;
  if (!res) return '';
  const method = restTitle.value.startsWith('POST') ? 'POST' : 'GET';
  const lines = [
    `curl -X ${method} '${res.url}'`,
    `  -H 'X-Sub-Token: ${props.detail.subToken}'`,
  ];
  if (method === 'POST')
    lines.push(
      `  -H 'Content-Type: application/json' -d '${bodyText.value.replaceAll(/\s+/g, ' ')}'`,
    );
  return lines.join(' \\');
});

// ==================== MCP 调试 ====================

interface McpStep {
  method: string;
  ms: number;
  ok: boolean;
  text: string;
}

const mcpSteps = ref<McpStep[]>([]);
const mcpSession = ref('');
/** 会话 id 只展示前几位（完整值没有阅读价值，也不该抄到日志外） */
const shortSession = computed(() =>
  mcpSession.value ? `${mcpSession.value.slice(0, 8)}…` : '',
);
const mcpTools = ref<McpToolInfo[]>([]);
const mcpLoading = ref('');
const mcpSearchText = ref('');

function mcpUrl(): string {
  const raw = props.detail.mcpUrls?.streamable;
  if (!raw) throw new Error('这条订阅没有开放 MCP（Streamable HTTP）通道');
  return withBase(raw, props.debugBase);
}

function pushStep(step: McpStep) {
  mcpSteps.value = [...mcpSteps.value, step];
}

function clearMcp() {
  mcpSteps.value = [];
  mcpSession.value = '';
  mcpTools.value = [];
  mcpSearchText.value = '';
}

async function withMcpStep(method: string, run: () => Promise<string>) {
  mcpLoading.value = method;
  const started = Date.now();
  try {
    const text = await run();
    pushStep({ method, ms: Date.now() - started, ok: true, text });
    return true;
  } catch (error: any) {
    pushStep({
      method,
      ms: Date.now() - started,
      ok: false,
      text: error?.message || String(error),
    });
    message.error(`${method} 失败：${error?.message || error}`);
    return false;
  } finally {
    mcpLoading.value = '';
  }
}

async function onMcpConnect() {
  clearMcp();
  let url = '';
  await withMcpStep('initialize', async () => {
    url = mcpUrl();
    const info = await mcpHandshake(url, props.detail.subToken);
    mcpSession.value = info.sessionId;
    return [
      `入口 ${url}`,
      `服务端 ${info.serverName || '—'} ${info.serverVersion || ''}`.trim(),
      `协议版本 ${info.protocolVersion || '—'}`,
      `会话 id ${info.sessionId ? `${info.sessionId.slice(0, 8)}…` : '（无状态，未下发）'}`,
    ].join('\n');
  });
}

async function onMcpTools() {
  await withMcpStep('tools/list', async () => {
    const tools = await mcpListTools(
      mcpUrl(),
      props.detail.subToken,
      mcpSession.value,
    );
    mcpTools.value = tools;
    if (tools.length === 0)
      return '连接正常，但这个订阅没有暴露任何工具（暴露方式没勾 MCP？）';
    return tools
      .map(
        (t) =>
          `${t.name}（入参 ${t.paramNames.length > 0 ? t.paramNames.join(' / ') : '无'}）`,
      )
      .join('\n');
  });
}

async function onMcpSearch() {
  const q = query.value.trim();
  if (!q) return message.warning('先填检索问题');
  await withMcpStep('tools/call kb_search', async () => {
    const text = await mcpCallTool({
      url: mcpUrl(),
      token: props.detail.subToken,
      sessionId: mcpSession.value,
      name: 'kb_search',
      args: { query: q },
    });
    mcpSearchText.value = text;
    return text.length > 1200
      ? `${text.slice(0, 1200)}…（下方完整输出）`
      : text;
  });
}

const toolsDetail = computed(() =>
  mcpTools.value.map((t) => ({
    ...t,
    requiredTip:
      t.required.length > 0 ? `必填 ${t.required.join(' / ')}` : '无必填参数',
  })),
);

/** 改了 IP/端口后调试地址与页面不同源：跨源要先过浏览器的 CORS 检查 */
const crossBase = computed(
  () =>
    Boolean(props.debugBase) &&
    props.debugBase !== (pageOrigin() || props.debugBase),
);

async function copyText(text?: null | string) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    message.success('已复制到剪贴板');
  } catch {
    message.warning('复制失败，请手动选择文本复制');
  }
}

/**
 * 换订阅（或开放入参变了）就重建请求体并清空上一次结果：
 * 留着旧订阅的 body 去调新订阅，只会得到一堆「参数被忽略」的误导回执。
 * 写在所有 ref 之后 —— immediate 会当场执行，提前碰后面声明的 ref 是 TDZ。
 */
watch(
  () => [props.detail.id, props.callableParams.join(',')],
  () => {
    resetBody();
    restResult.value = null;
    retrieveResult.value = null;
    restTitle.value = '';
    clearMcp();
  },
  { immediate: true },
);
</script>

<template>
  <section class="debug-block">
    <div class="field-title"><ApiOutlined /> 在线调试</div>
    <p v-if="debugBase" class="hint">
      请求发往 <code>{{ debugBase }}</code>
    </p>
    <p v-else class="hint">
      取不到对外地址（上面 IP / 端口那一栏是空的），没法调试。
    </p>
    <p class="hint">
      走的就是第三方那一条链路：nginx → 网关（token 鉴权 + QPS 限流）→
      知识库服务，路径与上面复制的地址完全一致。
      <span v-if="crossBase">
        但这个地址与页面不同源，浏览器会先做跨源检查，而网关与 MCP 子应用都不发
        CORS
        头：报“网络异常、请求被拦截”不等于服务不通，把地址改回页面那一份（或直接把
        curl 拉到宿主机上跑）再试。
      </span>
    </p>

    <div v-if="detail.exposeTypes.includes('REST')" class="debug-group">
      <div class="debug-head">
        <span class="debug-name">REST</span>
        <Input
          v-model:value="query"
          placeholder="检索问题"
          style="max-width: 260px"
          allow-clear
        />
        <Button
          :loading="restLoading === 'list'"
          size="small"
          @click="runRest('list')"
        >
          ① 调 kb-list
        </Button>
        <Button
          :loading="restLoading === 'retrieve'"
          size="small"
          type="primary"
          @click="runRest('retrieve')"
        >
          <template #icon><PlayCircleOutlined /></template>
          ② 调 retrieve
        </Button>
      </div>
      <div class="debug-body">
        <div class="body-head">
          <span class="hint">POST 请求体（只带这条订阅认的入参）</span>
          <Button size="small" type="link" @click="resetBody">
            重置为默认
          </Button>
        </div>
        <Textarea v-model:value="bodyText" :rows="4" class="mono" />
        <span v-if="bodyError" class="body-error">{{ bodyError }}</span>
      </div>
      <div v-if="retrieveSummary" class="summary">
        <Space :size="4" wrap>
          <Tag color="blue">命中 {{ retrieveSummary.total }}</Tag>
          <Tag>库范围 {{ retrieveSummary.kbIds || '—' }}</Tag>
          <Tag
            :color="
              retrieveSummary.strategyMode === 'FIXED' ? 'geekblue' : 'orange'
            "
          >
            策略 {{ retrieveSummary.strategyMode }}
          </Tag>
          <Tag>知识库 {{ retrieveSummary.kbScopeMode }}</Tag>
          <Tag :color="retrieveSummary.rerank ? 'green' : undefined">
            rerank {{ retrieveSummary.rerank }}
          </Tag>
          <Tag :color="retrieveSummary.withGraph ? 'green' : undefined">
            with_graph {{ retrieveSummary.withGraph }}
          </Tag>
          <Tag :color="retrieveSummary.graphSourceChunks ? 'green' : undefined">
            graph_source_chunks {{ retrieveSummary.graphSourceChunks }}
          </Tag>
        </Space>
        <Alert
          v-if="retrieveSummary.warnings.length > 0"
          type="warning"
          show-icon
          class="mt-6"
          :message="`warnings（${retrieveSummary.warnings.length}）`"
          :description="retrieveSummary.warnings.join('；')"
        />
      </div>
      <div v-if="restResult" class="result">
        <div class="result-head">
          <Tag :color="resultOk ? 'green' : 'red'">
            {{ restTitle }} · HTTP {{ restResult.status }}
            <template v-if="restResult.code !== null">
              · code {{ restResult.code }}
            </template>
          </Tag>
          <span class="hint">{{ restResult.ms }}ms · {{ restResult.url }}</span>
          <Tooltip title="复制等价的 curl 命令">
            <Button size="small" type="link" @click="copyText(curlLike)">
              <template #icon><CopyOutlined /></template>
            </Button>
          </Tooltip>
        </div>
        <pre class="code-block">{{ prettyResult }}</pre>
      </div>
    </div>

    <div v-if="detail.exposeTypes.includes('MCP')" class="debug-group">
      <div class="debug-head">
        <span class="debug-name">MCP</span>
        <Button
          size="small"
          :loading="mcpLoading === 'initialize'"
          @click="onMcpConnect"
        >
          <template #icon><ThunderboltOutlined /></template>
          ① 测试连接
        </Button>
        <Button
          size="small"
          :loading="mcpLoading === 'tools/list'"
          :disabled="!mcpSession"
          @click="onMcpTools"
        >
          ② 获取工具
        </Button>
        <Button
          size="small"
          :loading="mcpLoading === 'tools/call kb_search'"
          :disabled="!mcpSession || mcpTools.length === 0"
          @click="onMcpSearch"
        >
          ③ kb_search
        </Button>
        <Tooltip title="清掉会话 id 与步骤日志（换订阅时用）">
          <Button size="small" type="text" @click="clearMcp">
            <template #icon><ClearOutlined /></template>
          </Button>
        </Tooltip>
        <span v-if="mcpSession" class="hint">会话 {{ shortSession }}</span>
        <span v-else class="hint">未握手</span>
      </div>
      <div v-if="mcpSteps.length === 0" class="hint">
        按 ①②③ 依次验：网关是否放行、工具入参是否按订阅画像裁剪、检索能否命中。
      </div>
      <ol v-else class="step-list">
        <li v-for="(step, i) in mcpSteps" :key="i" class="step-item">
          <div class="step-head">
            <Tag :color="step.ok ? 'green' : 'red'">{{ step.method }}</Tag>
            <span class="hint">{{ step.ms }}ms</span>
          </div>
          <pre class="code-block step-body">{{ step.text }}</pre>
        </li>
      </ol>
      <div v-if="toolsDetail.length > 0" class="tools">
        <div class="hint">工具明细（入参就是这条订阅实际开放的参数）</div>
        <div v-for="t in toolsDetail" :key="t.name" class="tool-item">
          <div class="tool-name">
            <code>{{ t.name }}</code>
            <span class="hint">{{ t.requiredTip }}</span>
          </div>
          <div class="tool-desc">{{ t.description }}</div>
          <div class="hint">
            入参：{{
              t.paramNames.length > 0 ? t.paramNames.join(' / ') : '无'
            }}
          </div>
        </div>
      </div>
      <div v-if="mcpSearchText" class="result">
        <div class="result-head">
          <span class="hint">kb_search 完整输出</span>
        </div>
        <pre class="code-block">{{ mcpSearchText }}</pre>
      </div>
    </div>
  </section>
</template>

<style scoped>
.debug-block {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px dashed #e5e7eb;
}

.field-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  margin-bottom: 8px;
}

.hint {
  color: #888;
  font-size: 12px;
  line-height: 1.6;
  margin: 4px 0;
}

.debug-group {
  margin-top: 12px;
  padding: 10px 12px;
  border: 1px solid #ebedf0;
  border-radius: 8px;
  background: #fafbfc;
}

.debug-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.debug-name {
  min-width: 42px;
  font-size: 13px;
  font-weight: 600;
  color: #333;
}

.debug-body {
  margin-top: 8px;
}

.body-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.mono :deep(textarea) {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-size: 12px;
}

.body-error {
  color: #e5484d;
  font-size: 12px;
}

.summary {
  margin-top: 10px;
}

.mt-6 {
  margin-top: 6px;
}

.result {
  margin-top: 10px;
}

.result-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}

.code-block {
  background: #1e1e1e;
  color: #d4d4d4;
  padding: 12px;
  border-radius: 8px;
  overflow-x: auto;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 320px;
}

.step-list {
  margin: 8px 0 0;
  padding-left: 18px;
}

.step-item {
  margin-bottom: 8px;
}

.step-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.step-body {
  max-height: 180px;
  margin-top: 4px;
}

.tools {
  margin-top: 10px;
}

.tool-item {
  padding: 6px 0;
  border-bottom: 1px dashed #ebedf0;
}

.tool-name {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
}

.tool-desc {
  font-size: 12px;
  color: #555;
  line-height: 1.6;
  margin: 2px 0;
}
</style>
