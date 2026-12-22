<script lang="ts" setup name="KbSubMcpDebug">
/**
 * MCP 调试：放在订阅详情抽屉的「MCP 服务」页签里。
 *
 * 顺序按人真实的验证路径排：选传输（SSE / Streamable HTTP）→ 连接 → 获取工具，
 * 然后每个工具自己一行独立调试——描述收进名称后面的 ?，有入参的才给请求体编辑器，
 * 点「测试」按请求体调一次，结果只在本行折叠/展开，不影响其他工具的展示。
 */
import type { KbSubResp } from './api';
import type {
  McpClient,
  McpToolInfo,
  McpToolParam,
  McpTransport,
} from './call-urls';

import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue';

import { QuestionCircleOutlined } from '@ant-design/icons-vue';
import { Alert, Button, message, Radio, Tag, Tooltip } from 'ant-design-vue';

import { mcpConnect, withBase } from './call-urls';

const props = defineProps<{
  /** 这条订阅对外的 base */
  baseUrl: string;
  detail: KbSubResp;
}>();

/** 一个工具一份调试状态：请求体、结果、展开状态各管各的 */
interface ToolRow {
  bodyError: string;
  bodyOpen: boolean;
  bodyText: string;
  description: string;
  done: boolean;
  info: McpToolInfo;
  loading: boolean;
  name: string;
  paramTip: string;
  result: string;
  resultMs: number;
  resultOk: boolean;
  resultOpen: boolean;
}

const hasStreamable = computed(() => Boolean(props.detail.mcpUrls?.streamable));
const hasSse = computed(() => Boolean(props.detail.mcpUrls?.sse));
/** 订阅只开放其中一种时，另一个选项就不出来（后端按暴露方式给端点） */
const transportOptions = computed(() => {
  const list: Array<{ label: string; value: McpTransport }> = [];
  if (hasSse.value) list.push({ label: 'SSE', value: 'sse' });
  if (hasStreamable.value)
    list.push({ label: 'Streamable HTTP', value: 'streamable' });
  return list;
});

// 传输选择交给父页（v-model:transport）：上半屏的 mcpServers 客户端配置要跟着它变
const transport = defineModel<McpTransport>('transport', {
  default: 'streamable',
});
// 会话对象里全是闭包方法，别让它被 reactive 包一层
const client = shallowRef<McpClient | null>(null);
const rows = ref<ToolRow[]>([]);
const connecting = ref(false);
const listing = ref(false);
const errorText = ref('');

const sessionShort = computed(() => {
  const id = client.value?.sessionLabel || '';
  return id ? `${id.slice(0, 8)}…` : '无状态';
});
const stateText = computed(() =>
  client.value
    ? `已连接 ${client.value.serverName || 'MCP'} · 会话 ${sessionShort.value}`
    : '未连接',
);
const transportTag = computed(() =>
  client.value?.transport === 'sse' ? 'SSE' : 'Streamable HTTP',
);
const idleTip = computed(() =>
  client.value
    ? '点「获取工具」看看这条订阅开放了哪些工具。'
    : '选传输 → 连接 → 获取工具，之后逐个工具测试。',
);

function endpointUrl(): string {
  const raw =
    transport.value === 'sse'
      ? props.detail.mcpUrls?.sse
      : props.detail.mcpUrls?.streamable;
  return withBase(raw, props.baseUrl);
}

/** 订阅没开放选中的那条传输时，自动切到有的一条（客户端配置也跟着变） */
function normalizeTransport() {
  const wanted = transport.value === 'sse' ? hasSse.value : hasStreamable.value;
  if (wanted) return;
  if (hasStreamable.value || hasSse.value)
    transport.value = hasStreamable.value ? 'streamable' : 'sse';
}

normalizeTransport();

/** SSE 是一条常驻长连接，重连/换传输/切订阅都得先关掉旧的 */
function disconnect() {
  client.value?.close();
  client.value = null;
  rows.value = [];
}

/** 按 schema 类型给个能直接跑的值（query 是唯一每档画像都保留的入参） */
function sampleValue(param: McpToolParam): unknown {
  if (param.name === 'query') return '订阅连通性测试';
  if (param.type === 'boolean') return true;
  if (param.type === 'integer') return 5;
  if (param.type === 'number') return 0.5;
  if (param.type === 'array') return [];
  if (param.type === 'object') return {};
  return '';
}

/** 默认只带必填项（一个必填都没有就把开放入参都列出来，让人知道能传什么） */
function buildBody(info: McpToolInfo): string {
  const required = info.params.filter((p) => p.required);
  const list = required.length > 0 ? required : info.params;
  const body: Record<string, any> = {};
  for (const p of list) body[p.name] = sampleValue(p);
  return JSON.stringify(body, null, 2);
}

function paramTip(info: McpToolInfo): string {
  if (info.params.length === 0) return '无需入参';
  const names = info.params
    .map((p) => (p.required ? `${p.name}*` : p.name))
    .join(' / ');
  return `入参 ${names}`;
}

function toRow(info: McpToolInfo): ToolRow {
  return {
    bodyError: '',
    bodyOpen: false,
    bodyText: buildBody(info),
    description: info.description,
    done: false,
    info,
    loading: false,
    name: info.name,
    paramTip: paramTip(info),
    result: '',
    resultMs: 0,
    resultOk: false,
    resultOpen: false,
  };
}

/** 校验请求体；不合法时顺手把编辑器展开，别让人对着收起的框找错 */
function parseBody(row: ToolRow): null | Record<string, any> {
  const text = row.bodyText.trim();
  if (!text) {
    row.bodyError = '请求体不能为空，无入参的工具传 {}';
    row.bodyOpen = true;
    return null;
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      row.bodyError = '请求体必须是一个 JSON 对象';
      row.bodyOpen = true;
      return null;
    }
    row.bodyError = '';
    return parsed;
  } catch (error: any) {
    row.bodyError = `JSON 解析失败：${error?.message || error}`;
    row.bodyOpen = true;
    return null;
  }
}

function onBodyInput(row: ToolRow) {
  row.bodyError = '';
}

async function onConnect() {
  const url = endpointUrl();
  if (!url) return message.warning('这条订阅没有开放该传输的端点');
  errorText.value = '';
  disconnect();
  connecting.value = true;
  try {
    client.value = await mcpConnect({
      token: props.detail.subToken,
      transport: transport.value,
      url,
    });
    message.success(`已连接（${transportTag.value}）`);
  } catch (error: any) {
    errorText.value = error?.message || String(error);
    message.error(errorText.value);
  } finally {
    connecting.value = false;
  }
}

/** 没连上就顺手连一次——很少有人会严格按「先连接再点工具」的步子走 */
async function ensureClient(): Promise<McpClient | null> {
  if (client.value) return client.value;
  await onConnect();
  return client.value;
}

async function onListTools() {
  const current = await ensureClient();
  if (!current) return;
  listing.value = true;
  errorText.value = '';
  try {
    const tools = await current.listTools();
    rows.value = tools.map((tool) => toRow(tool));
    message.success(
      tools.length > 0
        ? `拿到 ${tools.length} 个工具`
        : '连接正常，但这个订阅没有暴露工具',
    );
  } catch (error: any) {
    errorText.value = `tools/list 失败：${error?.message || error}`;
    message.error(errorText.value);
  } finally {
    listing.value = false;
  }
}

async function onTest(row: ToolRow) {
  const current = await ensureClient();
  if (!current) return;
  const body = parseBody(row);
  if (!body) return;
  row.loading = true;
  const started = Date.now();
  try {
    row.result = await current.callTool(row.name, body);
    row.resultOk = true;
  } catch (error: any) {
    row.result = String(error?.message || error);
    row.resultOk = false;
  } finally {
    row.resultMs = Date.now() - started;
    row.done = true;
    row.resultOpen = true;
    row.loading = false;
  }
}

// 会话属于某一条传输，换传输等于换端点，旧会话不能留
watch(transport, () => disconnect());
watch(
  () => props.detail.id,
  () => {
    disconnect();
    errorText.value = '';
    normalizeTransport();
  },
);
onBeforeUnmount(() => client.value?.close());
</script>

<template>
  <div class="dbg">
    <div class="dbg-head">
      <span class="dbg-title">在线调试</span>
      <Radio.Group v-model:value="transport" size="small" button-style="solid">
        <Radio.Button
          v-for="t in transportOptions"
          :key="t.value"
          :value="t.value"
        >
          {{ t.label }}
        </Radio.Button>
      </Radio.Group>
      <Button
        size="small"
        type="primary"
        :loading="connecting"
        :disabled="transportOptions.length === 0"
        @click="onConnect"
      >
        连接
      </Button>
      <Button
        size="small"
        :loading="listing"
        :disabled="transportOptions.length === 0"
        @click="onListTools"
      >
        获取工具
      </Button>
      <Button v-if="client" size="small" type="link" @click="disconnect">
        断开
      </Button>
    </div>

    <div class="state">
      <span class="dot" :class="client ? 'dot--on' : ''"></span>
      <span class="hint">{{ stateText }}</span>
      <Tag v-if="client" color="purple">{{ transportTag }}</Tag>
    </div>

    <Alert
      v-if="errorText"
      class="err"
      type="error"
      show-icon
      closable
      :message="errorText"
      @close="errorText = ''"
    />

    <div v-if="rows.length > 0" class="tools">
      <div v-for="row in rows" :key="row.name" class="tool-item">
        <div class="tool-row">
          <code class="tool-name">{{ row.name }}</code>
          <Tooltip v-if="row.description" placement="topLeft">
            <template #title>
              <span class="tip-text">{{ row.description }}</span>
            </template>
            <QuestionCircleOutlined class="tip-icon" />
          </Tooltip>
          <span class="hint">{{ row.paramTip }}</span>
          <span class="grow"></span>
          <Button
            v-if="row.info.params.length > 0"
            size="small"
            type="text"
            @click="row.bodyOpen = !row.bodyOpen"
          >
            请求体
          </Button>
          <Button
            size="small"
            type="primary"
            :loading="row.loading"
            @click="onTest(row)"
          >
            测试
          </Button>
        </div>

        <div v-if="row.bodyOpen" class="body-box">
          <textarea
            v-model="row.bodyText"
            class="body-area"
            rows="5"
            spellcheck="false"
            @input="onBodyInput(row)"
          ></textarea>
          <span v-if="row.bodyError" class="body-error">
            {{ row.bodyError }}
          </span>
        </div>

        <div v-if="row.done" class="result-box">
          <div class="result-head">
            <Tag :color="row.resultOk ? 'green' : 'red'">
              {{ row.resultOk ? '已返回' : '调用失败' }}
            </Tag>
            <span class="hint">{{ row.resultMs }}ms</span>
            <Button
              size="small"
              type="link"
              @click="row.resultOpen = !row.resultOpen"
            >
              {{ row.resultOpen ? '收起结果' : '展开结果' }}
            </Button>
          </div>
          <pre v-show="row.resultOpen" class="code-block">{{ row.result }}</pre>
        </div>
      </div>
    </div>

    <p v-else class="hint">{{ idleTip }}</p>
  </div>
</template>

<style scoped>
.dbg-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin: 14px 0 8px;
  padding-top: 12px;
  border-top: 1px dashed #e5e7eb;
}

.dbg-title {
  font-weight: 600;
  margin-right: 4px;
}

.state {
  display: flex;
  align-items: center;
  gap: 6px;
}

.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #d9d9d9;
}

.dot--on {
  background: #52c41a;
}

.err {
  margin-top: 8px;
}

.tools {
  margin-top: 6px;
}

.tool-item {
  padding: 8px 0;
  border-bottom: 1px dashed #ebedf0;
}

.tool-item:last-child {
  border-bottom: none;
}

.tool-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.tool-name {
  font-weight: 600;
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
}

.tip-icon {
  color: #bbb;
  cursor: help;
}

.grow {
  flex: 1 1 auto;
}

.tip-text {
  display: block;
  max-height: 260px;
  overflow: auto;
  white-space: pre-wrap;
  line-height: 1.6;
}

.body-box {
  margin-top: 6px;
}

.body-area {
  width: 100%;
  padding: 8px;
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  background: #fff;
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-size: 12px;
  line-height: 1.6;
  resize: vertical;
}

.body-error {
  display: block;
  margin-top: 4px;
  color: #e5484d;
  font-size: 12px;
}

.result-box {
  margin-top: 6px;
}

.result-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}

.code-block {
  background: #1e1e1e;
  color: #d4d4d4;
  padding: 12px;
  border-radius: 8px;
  overflow: auto;
  max-height: 240px;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
}

.hint {
  color: #888;
  font-size: 12px;
  line-height: 1.6;
  margin: 4px 0;
}
</style>
