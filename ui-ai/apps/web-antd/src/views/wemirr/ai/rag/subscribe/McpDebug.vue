<script lang="ts" setup name="KbSubMcpDebug">
/**
 * MCP 调试：放在订阅详情抽屉的「MCP 服务」页签里。
 *
 * 正常操作顺序是「先确认连得上，再看有哪些工具，最后真正搜一次」，所以默认给一个
 * 「连接并检索」把 initialize → tools/list → kb_search 三步跑完；只想看工具就点
 * 「获取工具」。每一步的 HTTP 状态与原文进底部可折叠的调用日志——失败时才展开，
 * 一眼能分清是网关挡的（401/403/429）还是 MCP 协议层挡的（406/400）。
 */
import type { KbSubResp } from './api';
import type { McpToolInfo } from './call-urls';

import { computed, ref, watch } from 'vue';

import {
  ClearOutlined,
  FileTextOutlined,
  PlayCircleOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons-vue';
import { Button, Input, message, Tag } from 'ant-design-vue';

import { mcpCallTool, mcpHandshake, mcpListTools, withBase } from './call-urls';

const props = defineProps<{
  /** 这条订阅对外的 base */
  baseUrl: string;
  detail: KbSubResp;
}>();

interface Step {
  method: string;
  ms: number;
  ok: boolean;
  text: string;
}

const query = ref('订阅连通性测试');
const steps = ref<Step[]>([]);
const session = ref('');
const serverName = ref('');
const tools = ref<McpToolInfo[]>([]);
const loading = ref('');
const searchText = ref('');
const logOpen = ref(false);

function endpoint(): string {
  const raw = props.detail.mcpUrls?.streamable;
  if (!raw) throw new Error('这条订阅没有开放 MCP（Streamable HTTP）通道');
  return withBase(raw, props.baseUrl);
}

function pushStep(method: string, started: number, ok: boolean, text: string) {
  steps.value = [
    ...steps.value,
    { method, ms: Date.now() - started, ok, text },
  ];
  if (!ok) logOpen.value = true;
}

async function runStep<T>(
  method: string,
  task: () => Promise<T>,
): Promise<null | T> {
  loading.value = method;
  const started = Date.now();
  try {
    const out = await task();
    pushStep(method, started, true, describe(method, out));
    return out;
  } catch (error: any) {
    pushStep(method, started, false, error?.message || String(error));
    message.error(`${method} 失败：${error?.message || error}`);
    return null;
  } finally {
    loading.value = '';
  }
}

function describe(method: string, out: any): string {
  if (method === 'initialize')
    return [
      `入口 ${endpoint()}`,
      `服务端 ${out?.serverName || '—'} ${out?.serverVersion || ''}`.trim(),
      `协议 ${out?.protocolVersion || '—'}`,
      `会话 ${out?.sessionId ? `${out.sessionId.slice(0, 8)}…` : '（无状态，未下发）'}`,
    ].join(' · ');
  if (method === 'tools/list')
    return out?.length
      ? out
          .map((t: McpToolInfo) => `${t.name}（${t.paramNames.join(' / ')}）`)
          .join('\n')
      : '连接正常，但这个订阅没有暴露任何工具';
  return typeof out === 'string' ? out : JSON.stringify(out ?? '');
}

function reset() {
  steps.value = [];
  session.value = '';
  serverName.value = '';
  tools.value = [];
  searchText.value = '';
  logOpen.value = false;
}

/** 握手；已连过就复用会话（MCP 是有状态会话，反复握手没意义） */
async function connect(): Promise<boolean> {
  if (session.value || serverName.value) return true;
  const info = await runStep('initialize', async () => {
    const res = await mcpHandshake(endpoint(), props.detail.subToken);
    session.value = res.sessionId;
    serverName.value = res.serverName || 'MCP Server';
    return res;
  });
  return Boolean(info);
}

async function loadTools(): Promise<boolean> {
  const list = await runStep('tools/list', async () => {
    const res = await mcpListTools(
      endpoint(),
      props.detail.subToken,
      session.value,
    );
    tools.value = res;
    return res;
  });
  return Boolean(list);
}

async function onConnectAndTools() {
  reset();
  if (!(await connect())) return;
  await loadTools();
}

async function onConnectAndSearch() {
  const q = query.value.trim();
  if (!q) return message.warning('先填检索问题');
  // 已经连过就直接复用会话，只有没连时才重置重来
  if (!session.value && !serverName.value) reset();
  if (!(await connect())) return;
  if (tools.value.length === 0 && !(await loadTools())) return;
  const text = await runStep('tools/call kb_search', async () => {
    const res = await mcpCallTool({
      url: endpoint(),
      token: props.detail.subToken,
      sessionId: session.value,
      name: 'kb_search',
      args: { query: q },
    });
    searchText.value = res;
    return res;
  });
  if (text) message.success('kb_search 已返回');
}

const connected = computed(() => Boolean(serverName.value));
const lastStep = computed(() => steps.value.at(-1) ?? null);
const sessionShort = computed(() =>
  session.value ? `${session.value.slice(0, 8)}…` : '',
);
const toolDetail = computed(() =>
  tools.value.map((t) => ({
    ...t,
    requiredTip:
      t.required.length > 0 ? `必填 ${t.required.join(' / ')}` : '无必填参数',
  })),
);

watch(
  () => props.detail.id,
  () => reset(),
);
</script>

<template>
  <div class="dbg">
    <div class="dbg-row">
      <Input
        v-model:value="query"
        placeholder="检索问题"
        style="max-width: 300px"
        allow-clear
        @press-enter="onConnectAndSearch"
      />
      <Button
        type="primary"
        :loading="loading !== ''"
        @click="onConnectAndSearch"
      >
        <template #icon><PlayCircleOutlined /></template>
        连接并检索
      </Button>
      <Button :loading="loading !== ''" @click="onConnectAndTools">
        <template #icon><ThunderboltOutlined /></template>
        获取工具
      </Button>
      <Button type="text" size="small" @click="reset">
        <template #icon><ClearOutlined /></template>
        重置
      </Button>
    </div>

    <div class="state">
      <span class="dot" :class="connected ? 'dot--on' : ''"></span>
      <span class="hint">
        {{
          connected
            ? `已连接 ${serverName}${sessionShort ? ` · 会话 ${sessionShort}` : ''}`
            : '未连接'
        }}
      </span>
      <span
        v-if="lastStep"
        class="last-step"
        :class="lastStep.ok ? 'ok' : 'fail'"
      >
        最后一步 {{ lastStep.method }} {{ lastStep.ok ? '成功' : '失败' }}
      </span>
    </div>

    <div v-if="toolDetail.length > 0" class="tools">
      <div v-for="t in toolDetail" :key="t.name" class="tool-item">
        <div class="tool-name">
          <code>{{ t.name }}</code>
          <span class="hint">{{ t.requiredTip }}</span>
        </div>
        <div class="tool-desc">{{ t.description }}</div>
        <div class="hint">
          入参 {{ t.paramNames.length > 0 ? t.paramNames.join(' / ') : '无' }}
        </div>
      </div>
    </div>

    <div v-if="searchText" class="result">
      <div class="result-head">
        <Tag color="green">kb_search 输出</Tag>
      </div>
      <pre class="code-block">{{ searchText }}</pre>
    </div>

    <div v-if="steps.length > 0" class="log">
      <Button size="small" type="link" @click="logOpen = !logOpen">
        <template #icon><FileTextOutlined /></template>
        调用日志（{{ steps.length }} 步）{{ logOpen ? '收起' : '展开' }}
      </Button>
      <ol v-if="logOpen" class="step-list">
        <li v-for="(s, i) in steps" :key="i" class="step-item">
          <Tag :color="s.ok ? 'green' : 'red'">{{ s.method }}</Tag>
          <span class="hint">{{ s.ms }}ms</span>
          <pre class="code-block step-body">{{ s.text }}</pre>
        </li>
      </ol>
    </div>

    <p v-else class="hint">点「连接并检索」一次跑完握手、取工具与检索。</p>
  </div>
</template>

<style scoped>
.dbg {
  margin-top: 4px;
}

.dbg-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.state {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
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

.last-step {
  font-size: 12px;
}

.last-step.ok {
  color: #52c41a;
}

.last-step.fail {
  color: #e5484d;
}

.tools {
  margin-top: 8px;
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

.result {
  margin-top: 10px;
}

.result-head {
  margin-bottom: 4px;
}

.log {
  margin-top: 8px;
}

.step-list {
  margin: 4px 0 0;
  padding-left: 18px;
}

.step-item {
  margin-bottom: 8px;
}

.step-body {
  margin-top: 4px;
  max-height: 180px;
}

.code-block {
  background: #1e1e1e;
  color: #d4d4d4;
  padding: 12px;
  border-radius: 8px;
  overflow: auto;
  max-height: 320px;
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
