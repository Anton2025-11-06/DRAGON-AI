<script lang="ts" setup>
/**
 * 执行链路（span 溯源）弹窗。
 *
 * 数据来源只有一条：`GET /api/harness/chat/{turnId}/trace`（明细在 worker 收尾的 finally
 * 里才落库，所以本轮没跑完时这里拿到的是空表，不是错误）。之所以做成「点开再拉」而不是
 * 随消息一起下发：一轮动辄几百个 span、每个还带工具结果全文，塞进回放流会把正文的 token
 * 流挤掉，而 99% 的轮次根本没人看链路。
 *
 * 时间线不按时间戳排，按 `seq`（worker 侧到达序）排：同一毫秒内到达的事件用时间戳排不出
 * 稳定顺序，模型调用与它的工具行还可能被排反。层级（AGENT ← MODEL ← TOOL）由 parentSpanId
 * 还原，缩进只是显示层的糖，父子链断了也照 seq 平铺，不会因为一个孤行整片错位。
 *
 * 耗时横条按「本轮最长的一步」归一化：绝对毫秒数在 3ms 与 30s 之间没有可比宽度，
 * 归一化后一眼就能看出这一轮的时间都花在哪一步。
 */
import type { CSSProperties } from 'vue';

import { computed, ref, watch } from 'vue';

import {
  ApartmentOutlined,
  BulbOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseOutlined,
  DatabaseOutlined,
  ExclamationCircleOutlined,
  ReloadOutlined,
  RobotOutlined,
  ToolOutlined,
} from '@ant-design/icons-vue';
import { Modal } from 'ant-design-vue';

import * as api from './api';

const props = defineProps<{
  open: boolean;
  /** 要看的轮次（空串表示还没选定，弹窗不请求） */
  turnId: string;
}>();

const emit = defineEmits<{ (e: 'update:open', v: boolean): void }>();

const loading = ref(false);
const errMsg = ref('');
const steps = ref<api.TraceStep[]>([]);
const summary = ref<api.TraceSummary | null>(null);

// 明细分区固定不靠内容自撑：几百行 span 直接铺开会把弹窗顶穿，滚动交给 body
const bodyStyle: CSSProperties = {
  maxHeight: '72vh',
  overflowY: 'auto',
  padding: '12px 16px 16px',
};

/** AGENT/MODEL/TOOL 三类的中文名（行尾另给一个技术原名小标签，排障时能搜到 Bash） */
const KIND_LABELS: Record<string, string> = {
  AGENT: '参与者',
  MODEL: '模型调用',
  TOOL: '工具执行',
};

/** 工具结果状态 → 标签色（denied/interrupted 不算报错，别一律标红） */
const STATE_COLORS: Record<string, string> = {
  denied: 'orange',
  error: 'red',
  interrupted: 'gold',
  running: 'blue',
  success: 'green',
};

function close() {
  emit('update:open', false);
}

/** 毫秒读数：秒级以内给整数 ms，往上折算成秒（时间线上 3400ms 这种数要心算） */
function fmtMs(ms: number): string {
  if (!ms) return '0 ms';
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const min = Math.floor(ms / 60_000);
  return `${min} 分 ${Math.round((ms % 60_000) / 1000)} 秒`;
}

function fmtNum(value: number | undefined): string {
  const n = Number(value || 0);
  return n >= 10_000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

/** 失败步：结果状态非 success，或该步带了 error（模型调用报错没有 state） */
function isFailed(step: api.TraceStep): boolean {
  if (step.error) return true;
  const state = step.state || '';
  return step.kind === 'TOOL' && !!state && state !== 'success';
}

/** 参与者展示名：编排配置里的自定义名优先，老行回落内部名（leader_3 这种） */
function agentText(step: api.TraceStep): string {
  return step.agentLabel || step.agent || '';
}

/** 一行标题：AGENT 报参与者名，MODEL 报第几轮，TOOL 报模型写的用途 */
function stepTitle(step: api.TraceStep): string {
  if (step.kind === 'TOOL') return step.toolLabel || step.tool || '调用工具';
  if (step.kind === 'MODEL') {
    return `模型调用${step.iteration ? ` · 第 ${step.iteration} 轮` : ''}`;
  }
  return agentText(step) || '智能体回复';
}

/**
 * 展示名接管标题后，被替掉的那个技术原名放到行尾小标签——这仍是排障面板，
 * 「刚那条到底是 Bash 还是 Read」得一眼看得到，不能只藏在展开层里。
 */
function techName(step: api.TraceStep): string {
  if (step.kind === 'TOOL') return step.toolLabel ? step.tool || '' : '';
  return step.kind === 'AGENT' && step.agentLabel ? step.agent || '' : '';
}

/**
 * 缩进层级：顺着 parentSpanId 往上数。
 *
 * 父链断裂（超上限被裁掉的行、自愈吞掉的步）时按根处理——宁可少缩一级，也不能因为
 * 一个环把整个时间线卡死，所以 visited 兜一层。
 */
const rows = computed(() => {
  const list = steps.value.toSorted((a, b) => a.seq - b.seq);
  const byId = new Map<string, api.TraceStep>();
  for (const s of list) byId.set(s.spanId, s);
  const memo = new Map<string, number>();
  const depthOf = (step: api.TraceStep): number => {
    const hit = memo.get(step.spanId);
    if (hit !== undefined) return hit;
    const pid = step.parentSpanId;
    const parent = pid ? byId.get(pid) : undefined;
    // 先占位再递归：万一落库的父子链成了环，这里会拿到 undefined 而不是栈溢出
    memo.set(step.spanId, 0);
    const depth =
      parent && parent.spanId !== step.spanId ? depthOf(parent) + 1 : 0;
    memo.set(step.spanId, Math.min(depth, 3));
    return depth;
  };
  return list.map((step) => ({ depth: depthOf(step), step }));
});

/** 归一化基准：本轮最长的一步（全 0 时给 1，避免除零画不出条） */
const maxDuration = computed(() => {
  const top = Math.max(0, ...steps.value.map((s) => s.durationMs || 0));
  return top || 1;
});

function barPercent(step: api.TraceStep): number {
  const ms = step.durationMs || 0;
  // 保留 2% 起笔：真发生了但极短的步（如读文件 1ms）不能画成看不见
  return ms ? Math.max(2, Math.round((ms / maxDuration.value) * 100)) : 0;
}

const stats = computed(() => {
  const s = summary.value;
  const retrieval = s?.retrieval;
  return {
    duration: fmtMs(s?.durationMs || 0),
    modelMs: fmtMs(s?.modelMs || 0),
    toolMs: fmtMs(s?.toolMs || 0),
    modelCalls: s?.modelCalls ?? 0,
    toolCalls: s?.toolCalls ?? 0,
    toolFailures: s?.toolFailures ?? 0,
    tokensUnknown: !!s?.tokensUnknown,
    tokens: `${fmtNum(s?.inputTokens)}/${fmtNum(s?.outputTokens)}`,
    retrievalHits: retrieval?.hits ?? 0,
    retrievalCalls: retrieval?.calls ?? 0,
    graphHits: retrieval?.graphHits ?? 0,
    kbs: (retrieval?.kbs || [])
      .map((k) => k.name || k.id)
      .filter(Boolean)
      .join('、'),
    artifacts: s?.artifacts ?? 0,
    status: s?.status || '',
  };
});

/** 本轮里最慢/最容易失败的工具：不做后端聚合，前端按 tools 汇总排个序就够用 */
const toolStats = computed(() => {
  const map = summary.value?.tools || {};
  return Object.entries(map)
    .map(([tool, stat]) => ({ tool, ...stat }))
    .toSorted((a, b) => b.calls - a.calls)
    .slice(0, 8);
});

function sourceText(src: api.TraceSource): string {
  const parts = [
    src.kb ? `库 ${src.kb}` : '',
    src.doc ? `文档 ${src.doc}` : '',
    src.chunk_index === undefined || src.chunk_index === null
      ? ''
      : `切片 #${src.chunk_index}`,
    src.page_num ? `第 ${src.page_num} 页` : '',
    src.score === undefined ? '' : `相似度 ${src.score}`,
    src.recall || '',
    src.graph_entity ? `实体 ${src.graph_entity}` : '',
  ].filter(Boolean);
  return parts.join(' · ') || src.title_path || '（无来源信息）';
}

async function load() {
  if (!props.turnId) {
    steps.value = [];
    summary.value = null;
    return;
  }
  loading.value = true;
  errMsg.value = '';
  try {
    const rep = await api.HarnessTrace(props.turnId);
    steps.value = rep?.steps || [];
    summary.value = rep?.summary || null;
  } catch (error) {
    // 后端对「轮次不存在/不属于你」也返回业务错误，这里统一成一句人话
    errMsg.value =
      (error instanceof Error ? error.message : '') || '执行链路加载失败';
    steps.value = [];
    summary.value = null;
  } finally {
    loading.value = false;
  }
}

// 换轮次 / 重新打开都重取（明细只在轮次收尾时写一次，关掉再开也拿不到增量，无需轮询）
watch(
  () => [props.open, props.turnId],
  ([open]) => {
    if (open) void load();
  },
);
</script>

<template>
  <Modal
    :body-style="bodyStyle"
    :closable="false"
    :footer="null"
    :open="open"
    class="trc-modal"
    width="960px"
    destroy-on-close
    @update:open="emit('update:open', $event)"
  >
    <template #title>
      <div class="trc-title">
        <ApartmentOutlined class="trc-title-icon" />
        <span class="trc-title-name">执行链路</span>
        <a-tag
          v-if="stats.status"
          :color="stats.status === 'COMPLETED' ? 'green' : 'orange'"
        >
          {{ stats.status }}
        </a-tag>
        <span v-if="turnId" class="trc-title-turn" :title="turnId">
          {{ turnId.slice(0, 8) }}
        </span>
        <div class="trc-title-actions">
          <a-tooltip title="重新拉取明细">
            <a-button size="small" type="text" @click="load">
              <template #icon><ReloadOutlined /></template>
            </a-button>
          </a-tooltip>
          <a-tooltip title="关闭（Esc 或点遮罩也能关）">
            <a-button size="small" type="text" @click="close">
              <template #icon><CloseOutlined /></template>
            </a-button>
          </a-tooltip>
        </div>
      </div>
    </template>

    <a-spin :spinning="loading">
      <div v-if="errMsg" class="trc-tip trc-tip-err">{{ errMsg }}</div>

      <template v-else>
        <!-- 统计条：耗时/模型/工具/tokens/检索，一轮跑成什么样先看这五个数 -->
        <div class="trc-stats">
          <div class="trc-stat">
            <ClockCircleOutlined />
            <b>{{ stats.duration }}</b>
            <span>总耗时</span>
            <small>模型 {{ stats.modelMs }} · 工具 {{ stats.toolMs }}</small>
          </div>
          <div class="trc-stat">
            <BulbOutlined />
            <b>{{ stats.modelCalls }}</b>
            <span>模型调用</span>
          </div>
          <div class="trc-stat">
            <ToolOutlined />
            <b>{{ stats.toolCalls }}</b>
            <span>工具调用</span>
            <small v-if="stats.toolFailures > 0" class="trc-stat-bad">
              失败 {{ stats.toolFailures }}
            </small>
            <small v-else-if="stats.toolCalls">全部成功</small>
          </div>
          <div class="trc-stat">
            <RobotOutlined />
            <b>{{ stats.tokensUnknown ? '未上报' : stats.tokens }}</b>
            <span>tokens 入/出</span>
          </div>
          <div class="trc-stat">
            <DatabaseOutlined />
            <b>{{ stats.retrievalHits }}</b>
            <span>检索命中</span>
            <small v-if="stats.retrievalCalls">
              {{ stats.retrievalCalls }} 次检索{{
                stats.graphHits ? ` · 图谱 ${stats.graphHits}` : ''
              }}
            </small>
            <small v-if="stats.kbs" class="trc-stat-kbs" :title="stats.kbs">
              {{ stats.kbs }}
            </small>
          </div>
        </div>

        <div v-if="summary?.stepsCapped" class="trc-cap">
          本轮 span 超过单轮上限，明细已截断，上方计数仍是完整的
        </div>

        <!-- 工具热点：哪个工具最费时间，不用自己按行加 -->
        <div v-if="toolStats.length > 0" class="trc-tools">
          <span v-for="t in toolStats" :key="t.tool" class="trc-tool-chip">
            {{ t.tool }} ×{{ t.calls }}
            <em v-if="t.failures" class="trc-stat-bad">
              失败 {{ t.failures }}
            </em>
            <em>均 {{ fmtMs(t.avgMs) }}</em>
          </span>
        </div>

        <!-- 时间线：按 seq 平铺 + 缩进还原父子层级 -->
        <div v-if="rows.length > 0" class="trc-timeline">
          <div
            v-for="row in rows"
            :key="row.step.spanId"
            class="trc-row"
            :class="[
              `is-${row.step.kind.toLowerCase()}`,
              { 'is-bad': isFailed(row.step) },
            ]"
            :style="{ marginLeft: `${row.depth * 18}px` }"
          >
            <div class="trc-row-main">
              <BulbOutlined
                v-if="row.step.kind === 'MODEL'"
                class="trc-row-icon"
              />
              <ToolOutlined
                v-else-if="row.step.kind === 'TOOL'"
                class="trc-row-icon"
              />
              <RobotOutlined v-else class="trc-row-icon" />
              <span class="trc-row-title" :title="stepTitle(row.step)">
                {{ stepTitle(row.step) }}
              </span>
              <span class="trc-row-kind">
                {{ KIND_LABELS[row.step.kind] || row.step.kind }}
              </span>
              <a-tag
                v-if="row.step.state"
                :color="STATE_COLORS[row.step.state] || 'default'"
                class="trc-row-tag"
              >
                {{ row.step.state }}
              </a-tag>
              <span
                v-if="agentText(row.step) && row.step.kind !== 'AGENT'"
                class="trc-row-agent"
                :title="`参与者：${row.step.agent || '—'}`"
              >
                {{ agentText(row.step) }}
              </span>
              <span
                v-if="techName(row.step)"
                class="trc-row-tech"
                title="技术原名（发帧/落库用的标识，排障拿它检索）"
              >
                {{ techName(row.step) }}
              </span>
              <span
                v-if="(row.step.sources?.length ?? 0) > 0"
                class="trc-row-agent"
                title="本步的检索命中来源"
              >
                <DatabaseOutlined /> {{ row.step.sources?.length }}
              </span>
              <span
                v-if="row.step.error"
                class="trc-row-error"
                :title="row.step.error"
              >
                <ExclamationCircleOutlined />
                {{ row.step.error }}
              </span>
            </div>

            <!-- 右侧：耗时条 + 读数 + token -->
            <div class="trc-row-right">
              <span
                v-if="row.step.kind === 'MODEL'"
                class="trc-row-tokens"
                title="输入/输出 tokens"
              >
                {{ fmtNum(row.step.inputTokens) }}/{{
                  fmtNum(row.step.outputTokens)
                }}
              </span>
              <span class="trc-row-bar">
                <i :style="{ width: `${barPercent(row.step)}%` }"></i>
              </span>
              <span class="trc-row-ms">{{
                fmtMs(row.step.durationMs || 0)
              }}</span>
            </div>

            <!-- 展开层：MODEL 看它这一步想了什么，TOOL 看入参/结果/来源 -->
            <details v-if="row.step.thinking" class="trc-detail">
              <summary>本步思考</summary>
              <pre class="trc-pre">{{ row.step.thinking }}</pre>
            </details>
            <details
              v-if="
                row.step.kind === 'TOOL' &&
                (row.step.arguments || row.step.resultText)
              "
              class="trc-detail"
            >
              <summary>入参与结果</summary>
              <div class="trc-block">
                <div class="trc-block-title">入参</div>
                <pre class="trc-pre">{{
                  row.step.arguments || '（无入参）'
                }}</pre>
              </div>
              <div class="trc-block">
                <div class="trc-block-title">
                  结果
                  <span v-if="row.step.truncated" class="trc-truncated">
                    超长已截断
                  </span>
                </div>
                <pre class="trc-pre">{{
                  row.step.resultText || '（无文本结果）'
                }}</pre>
              </div>
            </details>
            <details
              v-if="(row.step.sources?.length ?? 0) > 0"
              class="trc-detail"
            >
              <summary>检索来源 {{ row.step.sources?.length }} 条</summary>
              <ul class="trc-sources">
                <li v-for="(src, i) in row.step.sources" :key="i">
                  {{ sourceText(src) }}
                  <span v-if="src.title_path" class="trc-src-path">
                    {{ src.title_path }}
                  </span>
                </li>
              </ul>
            </details>
          </div>
        </div>

        <div v-else-if="!loading" class="trc-tip">
          <CheckCircleOutlined />
          <span>本轮暂无链路明细</span>
          <small>
            明细在本轮结束时才写库：还在跑的轮次等它收尾，本次改造之前跑完的老轮次
            没有采这些原料（工具结果/模型调用事件当时没被消费），刷新也不会出现
          </small>
        </div>
      </template>
    </a-spin>
  </Modal>
</template>

<style lang="less" scoped>
.trc-title {
  display: flex;
  gap: 8px;
  align-items: center;

  .trc-title-icon {
    color: var(--primary-color, #1677ff);
  }

  .trc-title-name {
    font-size: 14px;
    font-weight: 600;
  }

  .trc-title-turn {
    font-family: monospace;
    font-size: 12px;
    color: var(--text-color-3, #8a9099);
  }

  .trc-title-actions {
    display: flex;
    flex-shrink: 0;
    gap: 4px;
    margin-left: auto;
  }
}

.trc-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 10px;

  .trc-stat {
    display: flex;
    flex: 1 1 150px;
    flex-direction: column;
    gap: 2px;
    min-width: 140px;
    padding: 8px 10px;
    border: 1px solid var(--border-color, #eef0f3);
    border-radius: 10px;
    background: var(--hover-bg-color, #f8fafc);

    b {
      font-size: 15px;
      color: var(--text-color-1, #1f2329);
    }

    span {
      font-size: 12px;
      color: var(--text-color-2, #4e5969);
    }

    small {
      font-size: 11px;
      color: var(--text-color-3, #8a9099);
    }

    .trc-stat-kbs {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
  }

  .trc-stat-bad {
    color: #d4380d;
  }
}

.trc-cap {
  margin-bottom: 8px;
  padding: 6px 10px;
  border-radius: 8px;
  background: rgb(250 173 20 / 12%);
  color: #ad6800;
  font-size: 12px;
}

.trc-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 12px;

  .trc-tool-chip {
    display: inline-flex;
    gap: 6px;
    align-items: center;
    padding: 2px 8px;
    border: 1px solid var(--border-color, #e5e7eb);
    border-radius: 999px;
    font-size: 12px;
    color: var(--text-color-2, #4e5969);

    em {
      font-style: normal;
      color: var(--text-color-3, #8a9099);
    }
  }
}

.trc-timeline {
  display: flex;
  flex-direction: column;
  gap: 4px;

  .trc-row {
    padding: 6px 8px;
    border: 1px solid transparent;
    border-radius: 8px;
    background: var(--hover-bg-color, #fafafa);

    &.is-agent {
      border-color: var(--border-color, #e5e7eb);
      background: color-mix(
        in srgb,
        var(--primary-color, #1677ff) 4%,
        transparent
      );
    }

    &.is-bad {
      background: rgb(255 77 79 / 6%);
    }

    .trc-row-main {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }

    .trc-row-icon {
      color: var(--text-color-3, #8a9099);
    }

    .trc-row-title {
      max-width: 320px;
      overflow: hidden;
      font-size: 13px;
      font-weight: 500;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: var(--text-color-1, #1f2329);
    }

    .trc-row-kind,
    .trc-row-agent,
    .trc-row-tech {
      font-size: 11px;
      color: var(--text-color-3, #8a9099);
    }

    // 技术原名给等宽小字：与左边的中文展示名一眼分得开，不会误认成同一个字段
    .trc-row-tech {
      font-family: monospace;
    }

    .trc-row-tag {
      margin-inline-end: 0;
      font-size: 11px;
      line-height: 18px;
    }

    .trc-row-error {
      display: inline-flex;
      gap: 4px;
      align-items: center;
      max-width: 40%;
      overflow: hidden;
      font-size: 11px;
      text-overflow: ellipsis;
      white-space: nowrap;
      color: #cf1322;
    }

    .trc-row-right {
      display: flex;
      gap: 8px;
      align-items: center;
      margin-top: 4px;
    }

    .trc-row-bar {
      flex: 1;
      height: 4px;
      overflow: hidden;
      border-radius: 2px;
      background: rgb(15 23 42 / 6%);

      i {
        display: block;
        height: 100%;
        background: linear-gradient(90deg, #4f46e5, #7c3aed);
      }
    }

    .trc-row-ms,
    .trc-row-tokens {
      font-family: monospace;
      font-size: 11px;
      color: var(--text-color-3, #8a9099);
    }

    .trc-detail {
      margin-top: 4px;

      summary {
        font-size: 12px;
        color: var(--text-color-3, #8a9099);
        cursor: pointer;
      }
    }

    .trc-block {
      margin-top: 6px;

      .trc-block-title {
        font-size: 12px;
        color: var(--text-color-2, #4e5969);
      }
    }

    .trc-truncated {
      margin-left: 6px;
      font-size: 11px;
      color: #ad6800;
    }

    .trc-pre {
      max-height: 220px;
      margin: 4px 0 0;
      padding: 6px 8px;
      overflow: auto;
      border-radius: 6px;
      background: rgb(15 23 42 / 4%);
      font-size: 12px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-all;
    }

    .trc-sources {
      margin: 4px 0 0;
      padding-left: 18px;
      font-size: 12px;
      color: var(--text-color-2, #4e5969);

      .trc-src-path {
        margin-left: 6px;
        color: var(--text-color-3, #8a9099);
      }
    }
  }
}

.trc-tip {
  display: flex;
  flex-direction: column;
  gap: 6px;
  align-items: center;
  justify-content: center;
  min-height: 160px;
  padding: 16px;
  font-size: 13px;
  color: var(--text-color-2, #4e5969);
  text-align: center;

  small {
    max-width: 560px;
    font-size: 12px;
    color: var(--text-color-3, #8a9099);
  }
}

.trc-tip-err {
  color: #cf1322;
}
</style>
