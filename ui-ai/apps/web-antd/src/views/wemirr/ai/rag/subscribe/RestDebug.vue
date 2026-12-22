<script lang="ts" setup name="KbSubRestDebug">
/**
 * REST 调试：放在订阅详情抽屉的「RESTful 接口」页签里。
 *
 * 交互按人正常的验证顺序排：填问题 → 点「测试检索」→ 看命中与回执。
 * 请求体编辑器默认收起（多数人只是想验通不通，不想先读一段 JSON）；
 * 一旦手动改过，就不再被输入框里的问题覆盖。
 */
import type { KbSubResp } from './api';
import type { RestCallResult } from './call-urls';

import { computed, ref, watch } from 'vue';

import {
  CodeOutlined,
  CopyOutlined,
  PlayCircleOutlined,
  SearchOutlined,
} from '@ant-design/icons-vue';
import { Alert, Button, Input, message, Space, Tag } from 'ant-design-vue';

import { copyToClipboard } from '#/utils/clipboard';

import { callRest, withBase } from './call-urls';

const props = defineProps<{
  /** 这条订阅对外的 base（地址栏那份或后端识别出的对外地址） */
  baseUrl: string;
  /** 该订阅实际开放的入参名，用来生成默认请求体 */
  callableParams: string[];
  detail: KbSubResp;
}>();

const query = ref('订阅连通性测试');
const bodyText = ref('');
const bodyOpen = ref(false);
const bodyDirty = ref(false);
const loading = ref('');
const lastKind = ref<'' | 'list' | 'retrieve'>('');
const result = ref<null | RestCallResult>(null);

function urlOf(kind: 'list' | 'retrieve'): string {
  const raw =
    kind === 'list'
      ? props.detail.restListUrl || props.detail.restUrl
      : props.detail.restUrl;
  return withBase(raw, props.baseUrl);
}

/** 默认请求体只带这条订阅真正认的入参，免得照抄一份被忽略的 body */
function buildBody(): string {
  const allowed = props.callableParams || [];
  const body: Record<string, any> = {
    query: query.value.trim() || '订阅连通性测试',
  };
  if (allowed.includes('top_k')) body.top_k = 5;
  // 三颗开关显式给 true 才启用，示例里给出来，免得以为不传也会走那一路
  if (allowed.includes('rerank')) body.rerank = true;
  if (allowed.includes('with_graph')) body.with_graph = true;
  if (allowed.includes('graph_source_chunks')) body.graph_source_chunks = true;
  return JSON.stringify(body, null, 2);
}

function resetBody() {
  bodyText.value = buildBody();
  bodyDirty.value = false;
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

/** 没手改过就跟着问题走；手改过以用户的为准（他要试越界值时才不会被悄悄重置） */
function onBodyInput() {
  bodyDirty.value = true;
}

const isRetrieve = computed(() => lastKind.value === 'retrieve');

const summary = computed(() => {
  const data = isRetrieve.value ? result.value?.json?.data : null;
  if (!data) return null;
  const eff = data.effectiveMode || {};
  const gates = eff.gates || {};
  return {
    total: Array.isArray(data.hits) ? data.hits.length : (data.total ?? 0),
    kbIds: Array.isArray(data.kbIds)
      ? data.kbIds.join(',')
      : String(data.kbIds ?? ''),
    strategyMode: eff.strategyMode || '—',
    rerank: gates.rerank,
    withGraph: gates.withGraph,
    graphSourceChunks: gates.graphSourceChunks,
    warnings: Array.isArray(data.warnings) ? data.warnings : [],
  };
});

const ok = computed(() => {
  const res = result.value;
  if (!res) return false;
  return (
    res.status >= 200 &&
    res.status < 300 &&
    (res.code === null || res.code === 200)
  );
});

const prettyResult = computed(() => {
  const res = result.value;
  if (!res) return '';
  if (res.json) return JSON.stringify(res.json, null, 2);
  return res.raw || '（空响应体）';
});

const curlLike = computed(() => {
  const res = result.value;
  if (!res) return '';
  const method = isRetrieve.value ? 'POST' : 'GET';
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

async function run(kind: 'list' | 'retrieve') {
  if (kind === 'retrieve' && bodyError.value) {
    bodyOpen.value = true;
    return message.warning(bodyError.value);
  }
  const url = urlOf(kind);
  if (!url) return message.warning('这条订阅没有开放 REST 通道');
  loading.value = kind;
  lastKind.value = kind;
  try {
    const res = await callRest({
      method: kind === 'list' ? 'GET' : 'POST',
      url,
      token: props.detail.subToken,
      body: kind === 'list' ? undefined : JSON.parse(bodyText.value),
    });
    result.value = res;
    const passed =
      res.status >= 200 &&
      res.status < 300 &&
      (res.code === null || res.code === 200);
    const label = kind === 'list' ? '知识库列表' : '检索';
    if (passed)
      message.success(
        `${label}通过（${res.ms}ms${
          kind === 'retrieve' ? `，命中 ${summary.value?.total ?? 0}` : ''
        }）`,
      );
    else
      message.warning(
        `${label}未通过：HTTP ${res.status} ${res.message || ''}`,
      );
  } catch (error: any) {
    result.value = null;
    message.error(error?.message || '调用失败');
  } finally {
    loading.value = '';
  }
}

async function copyText(text?: null | string) {
  if (!text) return;
  // http 部署下 navigator.clipboard 不存在，只能走 execCommand 兜底
  if (await copyToClipboard(text)) {
    message.success('已复制');
  } else {
    message.warning('复制失败，请手动选择文本');
  }
}

// 换订阅必须重建请求体并清空旧回执，否则拿旧订阅的 body 调新订阅只会得到一堆「参数被忽略」
watch(
  () => [props.detail.id, props.callableParams.join(',')],
  () => {
    resetBody();
    result.value = null;
    lastKind.value = '';
  },
  { immediate: true },
);
watch(query, () => {
  if (!bodyDirty.value) bodyText.value = buildBody();
});
</script>

<template>
  <div class="dbg">
    <div class="dbg-row">
      <Input
        v-model:value="query"
        placeholder="检索问题"
        style="max-width: 300px"
        allow-clear
        @press-enter="run('retrieve')"
      />
      <Button
        type="primary"
        :loading="loading === 'retrieve'"
        @click="run('retrieve')"
      >
        <template #icon><PlayCircleOutlined /></template>
        测试检索
      </Button>
      <Button
        :loading="loading === 'list'"
        :disabled="!detail.restListUrl"
        @click="run('list')"
      >
        <template #icon><SearchOutlined /></template>
        查知识库列表
      </Button>
      <Button type="text" size="small" @click="bodyOpen = !bodyOpen">
        <template #icon><CodeOutlined /></template>
        请求体
      </Button>
    </div>

    <div v-if="bodyOpen" class="body-box">
      <div class="body-head">
        <span class="hint">只带这条订阅认的入参</span>
        <Button size="small" type="link" @click="resetBody">重置</Button>
      </div>
      <textarea
        v-model="bodyText"
        class="body-area"
        rows="6"
        spellcheck="false"
        @input="onBodyInput"
      ></textarea>
      <span v-if="bodyError" class="body-error">{{ bodyError }}</span>
    </div>

    <div v-if="result" class="result">
      <div class="result-head">
        <Tag :color="ok ? 'green' : 'red'">
          {{ isRetrieve ? 'retrieve' : 'kb-list' }} · HTTP
          {{ result.status }}
          <template v-if="result.code !== null">
            · code {{ result.code }}
          </template>
        </Tag>
        <span class="hint">{{ result.ms }}ms</span>
        <Button size="small" type="link" @click="copyText(curlLike)">
          <template #icon><CopyOutlined /></template>
          复制 curl
        </Button>
      </div>
      <div v-if="summary" class="summary">
        <Space :size="4" wrap>
          <Tag color="blue">命中 {{ summary.total }}</Tag>
          <Tag>库 {{ summary.kbIds || '—' }}</Tag>
          <Tag
            :color="summary.strategyMode === 'FIXED' ? 'geekblue' : 'orange'"
          >
            {{ summary.strategyMode }}
          </Tag>
          <Tag :color="summary.rerank ? 'green' : undefined">
            rerank {{ summary.rerank }}
          </Tag>
          <Tag :color="summary.withGraph ? 'green' : undefined">
            with_graph {{ summary.withGraph }}
          </Tag>
          <Tag :color="summary.graphSourceChunks ? 'green' : undefined">
            反查原文 {{ summary.graphSourceChunks }}
          </Tag>
        </Space>
      </div>
      <Alert
        v-if="summary && summary.warnings.length > 0"
        type="warning"
        show-icon
        class="warn"
        :description="summary.warnings.join('；')"
      />
      <pre class="code-block">{{ prettyResult }}</pre>
    </div>

    <p v-else class="hint">
      点「测试检索」直接打真实入口，走的就是第三方那一条链路。
    </p>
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

.body-box {
  margin-top: 8px;
  padding: 8px 10px;
  border: 1px solid #ebedf0;
  border-radius: 8px;
  background: #fafbfc;
}

.body-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.body-area {
  width: 100%;
  margin-top: 4px;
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

.result {
  margin-top: 10px;
}

.result-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.summary {
  margin-bottom: 6px;
}

.warn {
  margin-bottom: 6px;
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
  margin: 6px 0;
}
</style>
