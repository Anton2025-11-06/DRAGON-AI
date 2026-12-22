<script lang="ts" setup name="RagKbSubscribe">
/**
 * 知识订阅页：把「本人的知识库检索能力」对外暴露成 REST / MCP，并管理这些订阅配置。
 *
 * 页面职责（个人资产：仅本人 + ADMIN 可见，与后端 page/_require 口径一致）：
 * - 主区一张订阅列表（增删改查 + 启停）；
 * - 「新建/编辑」弹窗里配：开放哪些知识库（按 use ACL 过滤）、暴露方式（REST/MCP）、
 *   策略模式（固定策略 FIXED / 允许调用方传参 CUSTOM）与检索策略、每分钟限流；
 * - 「详情」抽屉分三个页签：基础信息（token / 限流 / 开放库与入参）、RESTful 接口、
 *   MCP 服务；后两个页签上半屏是可直接复制的调用地址（host:port 取后端识别的对外
 *   地址，认不出就用浏览器地址栏那一份——容器里的 172.18.0.x:9002 不能用），
 *   curl 与客户端配置默认收起，下半屏就是在线调试：REST 页签调两个接口，MCP 页签
 *   先选传输（SSE / Streamable HTTP）再连接取工具、逐个工具测试
 *   （见 RestDebug.vue / McpDebug.vue）。
 *
 * 真正对外暴露的调用线（POST /api/rag/subscription-retrieve 与 MCP /api/rag/mcp*）都
 * 统一经网关鉴权限流后转发到 service_rag，本页面只负责配置，不代替第三方发起调用。
 */
import type { KbOption } from '../doc/api';
import type { KbSubResp, KbSubSaveReq, KbSubStrategy } from './api';
import type { McpTransport } from './call-urls';

import { computed, onMounted, reactive, ref } from 'vue';

import { useAccess } from '@vben/access';

import {
  CopyOutlined,
  PlusOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons-vue';
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Drawer,
  Empty,
  Input,
  InputNumber,
  message,
  Modal,
  Popconfirm,
  Radio,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  TabPane,
  Tabs,
  Tag,
  Textarea,
  Tooltip,
} from 'ant-design-vue';

import { copyToClipboard } from '#/utils/clipboard';

import {
  CreateKbSub,
  DeleteKbSub,
  EXPOSE_MCP,
  EXPOSE_OPTIONS,
  EXPOSE_REST,
  fetchChatModels,
  fetchRerankModels,
  KB_SCOPE_DISCOVER,
  KB_SCOPE_FIXED,
  KB_SCOPE_OPTIONS,
  KbSubDetail,
  KbSubOptions,
  KbSubPage,
  RETRIEVE_MODE_OPTIONS,
  STRATEGY_CUSTOM,
  STRATEGY_FIXED,
  STRATEGY_MODE_OPTIONS,
  UpdateKbSub,
} from './api';
import { backendBaseUrl, resolveBase, withBase } from './call-urls';
import McpDebug from './McpDebug.vue';
import RestDebug from './RestDebug.vue';

const { hasPermission } = useAccess();
const canList = computed(() => hasPermission('ai:kb:sub:list'));
const canAdd = computed(() => hasPermission('ai:kb:sub:add'));
const canEdit = computed(() => hasPermission('ai:kb:sub:edit'));
const canDelete = computed(() => hasPermission('ai:kb:sub:delete'));

// ==================== 一、列表 ====================
const rows = ref<KbSubResp[]>([]);
const loading = ref(false);
const filter = reactive({ name: '' });
const pagination = reactive({ current: 1, pageSize: 10, total: 0 });

async function loadList() {
  if (!canList.value) return;
  loading.value = true;
  try {
    const res = await KbSubPage({
      current: pagination.current,
      size: pagination.pageSize,
      name: filter.name.trim() || undefined,
    });
    rows.value = res.records;
    pagination.total = res.total;
  } catch (error: any) {
    message.error(error?.message || '加载订阅列表失败');
    rows.value = [];
  } finally {
    loading.value = false;
  }
}

function onTableChange(pg: any) {
  pagination.current = pg.current;
  pagination.pageSize = pg.pageSize;
  loadList();
}

function resetFilter() {
  filter.name = '';
  pagination.current = 1;
  loadList();
}

const columns: any[] = [
  { title: '名称', dataIndex: 'name', key: 'name', width: 160, ellipsis: true },
  { title: '开放知识库', dataIndex: 'kbNames', key: 'kbNames', width: 200 },
  { title: '暴露方式', key: 'exposeTypes', width: 140 },
  { title: '策略模式', key: 'strategyMode', width: 120 },
  { title: '限流/次分', dataIndex: 'rateLimit', key: 'rateLimit', width: 90 },
  { title: '调用次数', dataIndex: 'totalCalls', key: 'totalCalls', width: 90 },
  {
    title: '最近调用',
    dataIndex: 'lastUsedTime',
    key: 'lastUsedTime',
    width: 160,
  },
  { title: '创建时间', dataIndex: 'createTime', key: 'createTime', width: 160 },
  { title: '操作', key: 'action', width: 220, fixed: 'right' },
];

// ==================== 二、新建 / 编辑 ====================
const editOpen = ref(false);
const editingId = ref<number | undefined>(undefined);
const submitting = ref(false);
const kbOptions = ref<KbOption[]>([]);
const chatModelOptions = ref<any[]>([]);
const rerankModelOptions = ref<any[]>([]);

function emptyStrategy(): KbSubStrategy &
  Required<Pick<KbSubStrategy, 'graph_depth' | 'graph_scale' | 'top_k'>> {
  return {
    retrieval_mode: 'HYBRID',
    top_k: 5,
    score_threshold: undefined,
    vector_weight: undefined,
    rerank: false,
    rerank_model_id: undefined,
    with_graph: false,
    graph_depth: 2,
    graph_scale: 10,
    graph_source_chunks: false,
    chat_model_id: undefined,
  };
}

const form = reactive<{
  description: string;
  exposeTypes: string[];
  kbIds: number[];
  kbScopeMode: string;
  name: string;
  rateLimit: number;
  strategy: KbSubStrategy;
  strategyMode: string;
}>({
  name: '',
  description: '',
  kbIds: [],
  kbScopeMode: KB_SCOPE_FIXED,
  exposeTypes: [EXPOSE_REST],
  strategyMode: STRATEGY_FIXED,
  strategy: emptyStrategy(),
  rateLimit: 0,
});

const kbSelectOptions = computed(() =>
  kbOptions.value.map((o) => ({
    label: `${o.name}（${o.kbTypeLabel ?? o.kbType}）`,
    value: o.id,
  })),
);

// 开放库里是否存在 doc 型（图谱增强只对 doc 型生效，非 doc 型把图谱那一路置灰）；
// DISCOVER 模式下库范围由 agent 运行时自选，无法预判 doc 型，因此不做置灰
const graphAvailable = computed(
  () =>
    form.kbScopeMode === KB_SCOPE_DISCOVER ||
    form.kbIds.some(
      (id) => kbOptions.value.find((o) => o.id === id)?.kbType === 'doc',
    ),
);

async function loadOptions() {
  try {
    kbOptions.value = await KbSubOptions();
  } catch {
    kbOptions.value = [];
  }
  try {
    chatModelOptions.value = await fetchChatModels();
  } catch {
    chatModelOptions.value = [];
  }
  try {
    rerankModelOptions.value = await fetchRerankModels();
  } catch {
    rerankModelOptions.value = [];
  }
}

function resetForm() {
  form.name = '';
  form.description = '';
  form.kbIds = [];
  form.kbScopeMode = KB_SCOPE_FIXED;
  form.exposeTypes = [EXPOSE_REST];
  form.strategyMode = STRATEGY_FIXED;
  form.strategy = emptyStrategy();
  form.rateLimit = 0;
  editingId.value = undefined;
}

function openCreate() {
  resetForm();
  editOpen.value = true;
}

function fillFromResp(row: KbSubResp) {
  form.name = row.name;
  form.description = row.description ?? '';
  form.kbIds = [...row.kbIds];
  form.kbScopeMode = row.kbScopeMode || KB_SCOPE_FIXED;
  form.exposeTypes = [...row.exposeTypes];
  form.strategyMode = row.strategyMode || STRATEGY_FIXED;
  // 后端策略键是 snake_case，回填时补齐缺省，避免编辑保存把没展示的字段清掉
  form.strategy = { ...emptyStrategy(), ...row.strategy };
  form.rateLimit = row.rateLimit ?? 0;
  editingId.value = row.id;
}

async function openEdit(row: KbSubResp) {
  try {
    const detail = await KbSubDetail(row.id);
    fillFromResp(detail);
    editOpen.value = true;
  } catch (error: any) {
    message.error(error?.message || '加载订阅详情失败');
  }
}

/**
 * 开关的三态语义（页面必须说清，不然用户会以为“开了就是对外默认开着”）：
 * 关掉 = 这项能力完全关（调用方无权现场打开）；固定策略下开了 = 强制启用；
 * 自定义传参下开了 = 只把开关开放出去，**默认不启用**，agent 显式传 true 才走这一路。
 */
function capNote(on: boolean | undefined, label: string, key: string) {
  if (!on) return `未开启：调用方也无法现场${label}`;
  if (form.strategyMode === STRATEGY_FIXED)
    return `固定策略：调用时强制${label}，调用方不能关`;
  return `自定义传参：已把 ${key} 开放给调用方，但默认不${label}，agent 显式传 ${key}=true 才${label}`;
}

const rerankCapNote = computed(() =>
  capNote(form.strategy.rerank, '重排', 'rerank'),
);
const graphCapNote = computed(() =>
  capNote(form.strategy.with_graph, '走图谱增强', 'with_graph'),
);
// 反查原文与两颗主开关同构，自己也是一道闸门：关了连入参都不暴露
const sourceChunksCapNote = computed(() =>
  capNote(form.strategy.graph_source_chunks, '反查原文', 'graph_source_chunks'),
);

function validateForm(): null | string {
  if (!form.name.trim()) return '请输入订阅名称';
  // DISCOVER 模式库范围由 agent 运行时自选，kb_ids 可留空；FIXED 必须至少选一个
  if (form.kbScopeMode !== KB_SCOPE_DISCOVER && form.kbIds.length === 0)
    return '请至少选择一个知识库';
  if (form.exposeTypes.length === 0)
    return '请至少选择一种暴露方式（REST / MCP）';
  const s = form.strategy;
  if (form.strategyMode === STRATEGY_FIXED && !s.top_k)
    return '固定策略必须配置召回条数（TopK）';
  // 能力开关的配套模型：不分策略模式，开了就必须选（后端 _check_strategy_caps 同口径）
  if (s.rerank && !s.rerank_model_id) return '开启重排后必须选择重排模型';
  if (s.with_graph && !s.chat_model_id) return '开启图谱增强后必须选择对话模型';
  return null;
}

async function onSubmit() {
  const err = validateForm();
  if (err) return message.warning(err);
  submitting.value = true;
  try {
    // CUSTOM 模式：策略作为「调用方没传时的默认」照发；FIXED 模式：这份就是生效参数
    const strategy: KbSubStrategy = { ...form.strategy };
    if (!strategy.with_graph) {
      delete strategy.graph_depth;
      delete strategy.graph_scale;
      delete strategy.graph_source_chunks;
    }
    if (!strategy.rerank) delete strategy.rerank_model_id;
    const payload: KbSubSaveReq = {
      name: form.name.trim(),
      description: form.description.trim() || undefined,
      kbIds: form.kbIds,
      kbScopeMode: form.kbScopeMode,
      exposeTypes: form.exposeTypes,
      strategyMode: form.strategyMode,
      strategy,
      rateLimit: form.rateLimit || 0,
    };
    if (editingId.value) {
      await UpdateKbSub(editingId.value, payload);
      message.success('保存成功');
    } else {
      const res = await CreateKbSub(payload);
      message.success('订阅已创建');
      // 新建后直接把 token 与调用地址丢进详情抽屉，省得再去列表点一次
      await loadList();
      editOpen.value = false;
      await openDetailById(res.id);
      return;
    }
    editOpen.value = false;
    await loadList();
  } catch (error: any) {
    message.error(error?.message || '保存失败');
  } finally {
    submitting.value = false;
  }
}

// ==================== 三、删除 ====================
async function onDelete(row: KbSubResp) {
  try {
    await DeleteKbSub(row.id);
    message.success('删除成功');
    await loadList();
  } catch (error: any) {
    message.error(error?.message || '删除失败');
  }
}

// ==================== 四、详情抽屉（三个页签：基础信息 / REST / MCP） ====================
const detailOpen = ref(false);
const detailLoading = ref(false);
const detail = ref<KbSubResp | null>(null);
const detailTab = ref('basic');
// curl 与客户端配置默认收起：先让人看到地址与调试入口，示例是要时才展开的次要信息
const curlOpen = ref(false);
const mcpConfigOpen = ref(false);
// MCP 传输选择放在本页而不是调试组件里：上半屏那份 mcpServers 客户端配置要跟着它变
const mcpTransport = ref<McpTransport>('streamable');
const exposesRest = computed(() =>
  Boolean(detail.value?.exposeTypes?.includes(EXPOSE_REST)),
);
const exposesMcp = computed(() =>
  Boolean(detail.value?.exposeTypes?.includes(EXPOSE_MCP)),
);

async function openDetailById(id: number) {
  detailOpen.value = true;
  detailLoading.value = true;
  detail.value = null;
  detailTab.value = 'basic';
  curlOpen.value = false;
  mcpConfigOpen.value = false;
  mcpTransport.value = 'streamable';
  try {
    detail.value = await KbSubDetail(id);
  } catch (error: any) {
    message.error(error?.message || '加载详情失败');
  } finally {
    detailLoading.value = false;
  }
}

function openDetail(row: KbSubResp) {
  openDetailById(row.id);
}

async function copyText(text?: null | string) {
  if (!text) return;
  // 必须走 #/utils/clipboard：http 部署下 navigator.clipboard 直接是 undefined，
  // 裸用它点了按钮只会永远弹「复制失败」。
  if (await copyToClipboard(text)) {
    message.success('已复制到剪贴板');
  } else {
    message.warning('复制失败，请手动选择文本复制');
  }
}

/**
 * 该订阅实际对外开放的调用入参（REST 与 MCP 同口径，后端见
 * kb_subscription_service.retrieve 的 resolve + mcp_server._allowed_params）。
 * 两个开关各管一段：kb_ids 只看知识库范围（Agent 自选才给），策略类入参只看
 * 检索策略（自定义传参才给），所以固定策略 + Agent 自选 时仍然可以传 kb_ids。
 */
const callableParams = computed(() => {
  const d = detail.value;
  if (!d) return [] as string[];
  const list = ['query'];
  if (d.kbScopeMode === KB_SCOPE_DISCOVER) list.push('kb_ids');
  if (d.strategyMode === STRATEGY_CUSTOM) {
    list.push('retrieval_mode', 'top_k', 'score_threshold', 'vector_weight');
    // 能力开关本身也开放：订阅里开了才给，agent 逐次决定要不要启用
    if (d.strategy?.rerank) list.push('rerank');
    if (d.strategy?.with_graph)
      list.push('with_graph', 'graph_depth', 'graph_scale');
    // 反查原文靠自己的开关开放（与 with_graph 同时开着才进 schema）
    if (d.strategy?.with_graph && d.strategy?.graph_source_chunks)
      list.push('graph_source_chunks');
  }
  return list;
});

/** 基础信息页的三行枚举文本（地址与调试靠后台，文字越少越好） */
const strategyModeLabel = computed(() =>
  detail.value?.strategyMode === STRATEGY_FIXED ? '固定策略' : '自定义传参',
);
const kbScopeLabel = computed(() =>
  detail.value?.kbScopeMode === KB_SCOPE_DISCOVER ? 'Agent 自选' : '指定知识库',
);
const rateLimitLabel = computed(() =>
  detail.value && detail.value.rateLimit > 0
    ? `${detail.value.rateLimit} 次/分钟`
    : '不限',
);

/**
 * 展示与调试用的 base：后端能认出对外地址就用它的，否则用浏览器地址栏那一份。
 * 容器里的 172.18.0.x:9002 既出不了宿主机也不是对外端口，不能直接给用户复制。
 */
const effectiveBase = computed(() => resolveBase(backendBaseUrl(detail.value)));

const displayRestUrl = computed(() =>
  withBase(detail.value?.restUrl, effectiveBase.value.base),
);
const displayRestListUrl = computed(() =>
  withBase(detail.value?.restListUrl, effectiveBase.value.base),
);
const displayMcpStreamUrl = computed(() =>
  withBase(detail.value?.mcpUrls?.streamable, effectiveBase.value.base),
);
const displayMcpSseUrl = computed(() =>
  withBase(detail.value?.mcpUrls?.sse, effectiveBase.value.base),
);

const restExample = computed(() => {
  const d = detail.value;
  const url = displayRestUrl.value;
  if (!d || !url) return '';
  const allowed = callableParams.value;
  const body: Record<string, any> = { query: '你的问题' };
  if (allowed.includes('kb_ids')) body.kb_ids = [1, 2];
  if (allowed.includes('top_k')) body.top_k = 5;
  // 开关默认不启用，示例里显式给出 true，免得调用方以为不传也会走
  if (allowed.includes('rerank')) body.rerank = true;
  if (allowed.includes('with_graph')) body.with_graph = true;
  if (allowed.includes('graph_source_chunks')) body.graph_source_chunks = true;
  return [
    `curl -X POST '${url}' \\`,
    `  -H 'Content-Type: application/json' \\`,
    `  -H 'X-Sub-Token: ${d.subToken}' \\`,
    `  -d '${JSON.stringify(body)}'`,
  ].join('\n');
});

const restListExample = computed(() => {
  const d = detail.value;
  const url = displayRestListUrl.value;
  if (!d || !url) return '';
  return [`curl -X GET '${url}' \\`, `  -H 'X-Sub-Token: ${d.subToken}'`].join(
    '\n',
  );
});

/**
 * 客户端配置跟随选中的传输：第三方粘进 mcp.json 的那一份必须和下面调试用的通道一致。
 * 写死 streamable 会让「只开放 SSE」的订阅拿到一份连不上的配置；选中的那条没开放时
 * 退回另一条（与 McpDebug.normalizeTransport 同一口径，两边显示不会打架）。
 */
const mcpConfigSse = computed(() => {
  const streamable = displayMcpStreamUrl.value;
  const sse = displayMcpSseUrl.value;
  return mcpTransport.value === 'sse'
    ? Boolean(sse)
    : !streamable && Boolean(sse);
});

const mcpConfig = computed(() => {
  const url = mcpConfigSse.value
    ? displayMcpSseUrl.value
    : displayMcpStreamUrl.value;
  if (!url) return '';
  const server: Record<string, any> = { url };
  // transport 只给认这个字段的客户端（Cursor / Claude Desktop 一类）用，SSE 才需要标
  if (mcpConfigSse.value) server.transport = 'sse';
  return JSON.stringify({ mcpServers: { 'kb-subscription': server } }, null, 2);
});

const mcpConfigLabel = computed(() =>
  mcpConfigSse.value
    ? '查看 mcpServers 配置（SSE）'
    : '查看 mcpServers 配置（Streamable HTTP）',
);

onMounted(() => {
  loadOptions();
  loadList();
});
</script>

<template>
  <div class="page-container">
    <Alert
      v-if="!canList"
      type="warning"
      show-icon
      class="mb-2"
      message="没有「知识订阅」的菜单权限（ai:kb:sub:list），本页不可用。"
    />

    <Card :bordered="false">
      <template #title>
        <Space :size="8" wrap>
          <Input
            v-model:value="filter.name"
            placeholder="按名称搜索"
            style="min-width: 180px"
            allow-clear
            @press-enter="resetFilter"
          />
          <Button :loading="loading" @click="loadList">
            <template #icon><SearchOutlined /></template>
            查询
          </Button>
          <Button @click="resetFilter">重置</Button>
          <Button :loading="loading" @click="loadList">
            <template #icon><ReloadOutlined /></template>
            刷新
          </Button>
        </Space>
      </template>
      <template #extra>
        <Button v-if="canAdd" type="primary" @click="openCreate">
          <template #icon><PlusOutlined /></template>
          新建订阅
        </Button>
      </template>

      <Table
        :columns="columns"
        :data-source="rows"
        :loading="loading"
        :pagination="pagination"
        row-key="id"
        size="small"
        :scroll="{ x: 1270, y: 460 }"
        @change="onTableChange"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'kbNames'">
            <Space :size="4" wrap>
              <Tag v-if="record.kbScopeMode === 'DISCOVER'" color="cyan">
                Agent 自选
              </Tag>
              <Tag
                v-for="(n, i) in (record.kbNames || []).slice(0, 3)"
                :key="i"
              >
                {{ n }}
              </Tag>
              <span v-if="(record.kbNames || []).length > 3" class="more-hint">
                +{{ record.kbNames.length - 3 }}
              </span>
              <span
                v-if="
                  (record.kbNames || []).length === 0 &&
                  record.kbScopeMode !== 'DISCOVER'
                "
              >
                —
              </span>
            </Space>
          </template>
          <template v-else-if="column.key === 'exposeTypes'">
            <Space :size="4">
              <Tag
                v-if="(record.exposeTypes || []).includes('REST')"
                color="blue"
              >
                REST
              </Tag>
              <Tag
                v-if="(record.exposeTypes || []).includes('MCP')"
                color="purple"
              >
                MCP
              </Tag>
            </Space>
          </template>
          <template v-else-if="column.key === 'strategyMode'">
            <Tag
              :color="record.strategyMode === 'FIXED' ? 'geekblue' : 'orange'"
            >
              {{ record.strategyMode === 'FIXED' ? '固定策略' : '自定义传参' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'rateLimit'">
            {{ record.rateLimit > 0 ? record.rateLimit : '不限' }}
          </template>
          <template v-else-if="column.key === 'lastUsedTime'">
            {{ record.lastUsedTime || '—' }}
          </template>
          <template v-else-if="column.key === 'action'">
            <Space :size="4">
              <Button
                size="small"
                type="link"
                @click="openDetail(record as KbSubResp)"
              >
                详情
              </Button>
              <Button
                v-if="canEdit"
                size="small"
                type="link"
                @click="openEdit(record as KbSubResp)"
              >
                编辑
              </Button>
              <Popconfirm
                v-if="canDelete"
                title="删除订阅？token 将立即失效且不可恢复"
                ok-text="删除"
                cancel-text="取消"
                @confirm="onDelete(record as KbSubResp)"
              >
                <Button size="small" type="link" danger>删除</Button>
              </Popconfirm>
            </Space>
          </template>
        </template>
      </Table>
    </Card>

    <!-- 新建 / 编辑弹窗 -->
    <Modal
      v-model:open="editOpen"
      :title="editingId ? '编辑订阅' : '新建订阅'"
      width="min(920px, 96vw)"
      :confirm-loading="submitting"
      :body-style="{ paddingTop: '8px' }"
      @ok="onSubmit"
    >
      <div class="sub-form">
        <!-- 基础信息 -->
        <section class="form-section">
          <div class="section-heading">
            <div>
              <div class="section-title">基础信息</div>
              <div class="section-description">
                订阅名称与对外调用的每分钟限流
              </div>
            </div>
          </div>
          <div class="form-grid">
            <div class="form-item item-half">
              <span class="form-label">订阅名称 <b class="req">*</b></span>
              <Input
                v-model:value="form.name"
                :maxlength="128"
                placeholder="唯一标识"
              />
            </div>
            <div class="form-item item-half">
              <span class="form-label">每分钟限流（0=不限）</span>
              <InputNumber
                v-model:value="form.rateLimit"
                :min="0"
                :max="100000"
                class="grow"
              />
            </div>
            <div class="form-item item-full">
              <span class="form-label">备注</span>
              <Textarea
                v-model:value="form.description"
                :rows="2"
                :maxlength="500"
                placeholder="这套订阅对外提供什么能力（选填）"
              />
            </div>
          </div>
        </section>

        <!-- 知识库范围与暴露 -->
        <section class="form-section">
          <div class="section-heading">
            <div>
              <div class="section-title">知识库范围与暴露</div>
              <div class="section-description">
                指定知识库=只开放勾选的库；Agent 自选=由 agent
                检索时自行限定范围
              </div>
            </div>
          </div>
          <div class="form-grid">
            <div class="form-item item-full">
              <span class="form-label">知识库范围</span>
              <Radio.Group
                v-model:value="form.kbScopeMode"
                :options="KB_SCOPE_OPTIONS"
              />
            </div>
            <div
              v-if="form.kbScopeMode === KB_SCOPE_FIXED"
              class="form-item item-full"
            >
              <span class="form-label">开放的知识库 <b class="req">*</b></span>
              <Select
                v-model:value="form.kbIds"
                mode="multiple"
                :options="kbSelectOptions"
                placeholder="仅可选你有使用权限的知识库"
                class="grow"
                show-search
                option-filter-prop="label"
              />
            </div>
            <div v-else class="form-item item-full">
              <div class="scope-hint">
                Agent 自选：外部 agent 先用 list_knowledge_bases
                拿到你有权限的知识库 （名称 + 用途边界），检索时自行传 kb_ids
                限定范围（始终不会超出你的可见库）。
              </div>
            </div>
            <div class="form-item item-full">
              <span class="form-label">暴露方式 <b class="req">*</b></span>
              <Checkbox.Group
                v-model:value="form.exposeTypes"
                :options="EXPOSE_OPTIONS"
              />
            </div>
          </div>
        </section>

        <!-- 检索策略 -->
        <section class="form-section">
          <div class="section-heading">
            <div>
              <div class="section-title">检索策略</div>
              <div class="section-description">
                召回形态参数与两颗能力开关（重排 / 图谱增强）
              </div>
            </div>
          </div>
          <div class="form-grid">
            <div class="form-item item-full">
              <span class="form-label">策略模式</span>
              <Radio.Group
                v-model:value="form.strategyMode"
                :options="STRATEGY_MODE_OPTIONS"
              />
            </div>
          </div>

          <div class="strategy-tip">
            <Alert
              v-if="form.strategyMode === STRATEGY_FIXED"
              type="info"
              show-icon
              message="固定策略：以下参数固化在订阅中，调用方无法覆盖；打开的重排/图谱增强会被强制启用。"
            />
            <Alert
              v-else
              type="warning"
              show-icon
              message="自定义传参：以下为调用方未传时的默认值，形态参数可被覆盖；重排/图谱增强
            开关打开后会把同名入参开放给调用方，但默认不启用——rerank / with_graph /
            graph_source_chunks 都必须由 agent 显式传 true 才走那一路。"
            />
          </div>

          <!-- 检索策略（内层键 snake_case，随订阅落库）：形态参数一行四列 -->
          <div class="form-grid strategy-grid">
            <div class="form-item item-quarter">
              <span class="form-label">检索模式</span>
              <Select
                v-model:value="form.strategy.retrieval_mode"
                :options="RETRIEVE_MODE_OPTIONS"
                placeholder="默认"
                allow-clear
                class="grow"
              />
            </div>
            <div class="form-item item-quarter">
              <span class="form-label">TopK</span>
              <InputNumber
                v-model:value="form.strategy.top_k"
                :min="1"
                :max="100"
                class="grow"
              />
            </div>
            <div class="form-item item-quarter">
              <span class="form-label">相似度阈值</span>
              <InputNumber
                v-model:value="form.strategy.score_threshold"
                :min="0"
                :max="1"
                :step="0.05"
                placeholder="默认"
                class="grow"
              />
            </div>
            <div class="form-item item-quarter">
              <span class="form-label">向量路权重</span>
              <InputNumber
                v-model:value="form.strategy.vector_weight"
                :min="0"
                :max="1"
                :step="0.1"
                placeholder="默认"
                class="grow"
              />
            </div>
          </div>

          <!-- 两颗能力开关各自独占一行：开关 + 语义说明 + 配套参数收在同一块里 -->
          <div class="cap-row">
            <div class="cap-head">
              <Tooltip title="向量+关键词召回之后再过一遍重排模型打分">
                <span class="cap-name">重排</span>
              </Tooltip>
              <Switch v-model:checked="form.strategy.rerank" />
              <span
                class="cap-note"
                :class="{ 'cap-note--off': !form.strategy.rerank }"
              >
                {{ rerankCapNote }}
              </span>
            </div>
            <div v-if="form.strategy.rerank" class="form-grid cap-body">
              <div class="form-item item-half">
                <span class="form-label">重排模型 <b class="req">*</b></span>
                <Select
                  v-model:value="form.strategy.rerank_model_id"
                  :options="rerankModelOptions"
                  placeholder="选择重排模型（必选）"
                  class="grow"
                  show-search
                  option-filter-prop="label"
                  allow-clear
                />
                <span class="cap-subnote">
                  {{
                    form.strategyMode === STRATEGY_CUSTOM
                      ? '模型固定取订阅里这个；调用方只能显式传 rerank=true 启用，不能换模型'
                      : '调用侧只读，不会出现在对外入参里'
                  }}
                </span>
              </div>
            </div>
          </div>

          <div class="cap-row">
            <div class="cap-head">
              <Tooltip
                title="叠加图谱检索那一路（仅文档型库生效、需已构建图谱）"
              >
                <span class="cap-name">图谱增强</span>
              </Tooltip>
              <Switch
                v-model:checked="form.strategy.with_graph"
                :disabled="form.kbIds.length > 0 && !graphAvailable"
              />
              <span
                class="cap-note"
                :class="{ 'cap-note--off': !form.strategy.with_graph }"
              >
                {{ graphCapNote }}
              </span>
            </div>
            <div v-if="form.strategy.with_graph" class="form-grid cap-body">
              <div class="form-item item-half">
                <span class="form-label">对话模型 <b class="req">*</b></span>
                <Select
                  v-model:value="form.strategy.chat_model_id"
                  :options="chatModelOptions"
                  placeholder="图谱抽词/问答模型（必选）"
                  class="grow"
                  show-search
                  option-filter-prop="label"
                  allow-clear
                />
                <span class="cap-subnote">
                  {{
                    form.strategyMode === STRATEGY_CUSTOM
                      ? '模型固定取订阅里这个；调用方只能显式传 with_graph=true 启用，不能换模型'
                      : '调用侧只读，不会出现在对外入参里'
                  }}
                </span>
              </div>
              <div class="form-item item-quarter">
                <span class="form-label">图谱深度</span>
                <InputNumber
                  v-model:value="form.strategy.graph_depth"
                  :min="1"
                  :max="4"
                  class="grow"
                />
              </div>
              <div class="form-item item-quarter">
                <span class="form-label">图谱规模</span>
                <InputNumber
                  v-model:value="form.strategy.graph_scale"
                  :min="1"
                  :max="100"
                  class="grow"
                />
              </div>
              <div class="form-item item-full cap-extra">
                <span class="form-label">反查原文</span>
                <Switch v-model:checked="form.strategy.graph_source_chunks" />
                <span class="cap-subnote">{{ sourceChunksCapNote }}</span>
              </div>
            </div>
          </div>
        </section>
      </div>
    </Modal>

    <!-- 详情抽屉：基础信息 / RESTful 接口 / MCP 服务 三个页签 -->
    <Drawer
      v-model:open="detailOpen"
      title="订阅详情"
      width="min(760px, 96vw)"
      placement="right"
    >
      <Spin v-if="detailLoading" class="detail-spin" />
      <Tabs
        v-else-if="detail"
        v-model:active-key="detailTab"
        class="detail-tabs"
        size="small"
      >
        <TabPane key="basic" tab="基础信息">
          <div class="detail-head">
            <h3>{{ detail.name }}</h3>
            <Tag v-if="exposesRest" color="blue">REST</Tag>
            <Tag v-if="exposesMcp" color="purple">MCP</Tag>
          </div>
          <p v-if="detail.description" class="detail-sub">
            {{ detail.description }}
          </p>
          <div class="copy-row">
            <span class="url-tag">Token</span>
            <Input :value="detail.subToken" readonly />
            <Button @click="copyText(detail.subToken)">复制</Button>
          </div>
          <div class="meta-grid">
            <div class="meta-item">
              <span class="meta-k">策略模式</span>
              <span class="meta-v">{{ strategyModeLabel }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-k">知识库范围</span>
              <span class="meta-v">{{ kbScopeLabel }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-k">限流/分钟</span>
              <span class="meta-v">{{ rateLimitLabel }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-k">累计调用</span>
              <span class="meta-v">{{ detail.totalCalls }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-k">最近调用</span>
              <span class="meta-v">{{ detail.lastUsedTime || '—' }}</span>
            </div>
            <div class="meta-item">
              <span class="meta-k">创建时间</span>
              <span class="meta-v">{{ detail.createTime || '—' }}</span>
            </div>
          </div>
          <div class="meta-list">
            <div class="meta-item">
              <span class="meta-k">开放知识库</span>
              <Space :size="4" wrap>
                <Tag v-for="(n, i) in detail.kbNames" :key="i">{{ n }}</Tag>
                <span
                  v-if="(detail.kbNames || []).length === 0"
                  class="more-hint"
                >
                  —
                </span>
              </Space>
            </div>
            <div class="meta-item">
              <span class="meta-k">开放入参</span>
              <Space :size="4" wrap>
                <Tag v-for="p in callableParams" :key="p" class="param-tag">
                  {{ p }}
                </Tag>
              </Space>
            </div>
          </div>
        </TabPane>

        <TabPane key="rest" tab="RESTful 接口" :disabled="!exposesRest">
          <div class="copy-row">
            <span class="url-tag">检索</span>
            <Input :value="displayRestUrl" readonly />
            <Button @click="copyText(displayRestUrl)">复制</Button>
          </div>
          <div v-if="displayRestListUrl" class="copy-row">
            <span class="url-tag">库列表</span>
            <Input :value="displayRestListUrl" readonly />
            <Button @click="copyText(displayRestListUrl)">复制</Button>
          </div>
          <div class="link-row">
            <Button size="small" type="link" @click="curlOpen = !curlOpen">
              {{ curlOpen ? '收起 curl 示例' : '查看 curl 示例' }}
            </Button>
            <span class="hint">token 走请求头 X-Sub-Token</span>
          </div>
          <template v-if="curlOpen">
            <pre v-if="restListExample" class="code-block">{{
              restListExample
            }}</pre>
            <pre v-if="restExample" class="code-block">{{ restExample }}</pre>
          </template>

          <div class="field-title">在线调试</div>
          <RestDebug
            :detail="detail"
            :callable-params="callableParams"
            :base-url="effectiveBase.base"
          />
        </TabPane>

        <TabPane key="mcp" tab="MCP 服务" :disabled="!exposesMcp">
          <div
            v-if="displayMcpStreamUrl"
            class="copy-row"
            :class="{ 'url-on': !mcpConfigSse }"
          >
            <span class="url-tag">Streamable</span>
            <Input :value="displayMcpStreamUrl" readonly />
            <Button @click="copyText(displayMcpStreamUrl)">复制</Button>
          </div>
          <div
            v-if="displayMcpSseUrl"
            class="copy-row"
            :class="{ 'url-on': mcpConfigSse }"
          >
            <span class="url-tag">SSE</span>
            <Input :value="displayMcpSseUrl" readonly />
            <Button @click="copyText(displayMcpSseUrl)">复制</Button>
          </div>
          <div class="link-row">
            <Button
              size="small"
              type="link"
              @click="mcpConfigOpen = !mcpConfigOpen"
            >
              {{ mcpConfigOpen ? '收起客户端配置' : mcpConfigLabel }}
            </Button>
            <span class="hint">配置按下方所选传输生成</span>
          </div>
          <template v-if="mcpConfigOpen && mcpConfig">
            <pre class="code-block">{{ mcpConfig }}</pre>
            <Button size="small" type="link" @click="copyText(mcpConfig)">
              <template #icon><CopyOutlined /></template>
              复制配置
            </Button>
          </template>

          <McpDebug
            v-model:transport="mcpTransport"
            :detail="detail"
            :base-url="effectiveBase.base"
          />
        </TabPane>
      </Tabs>
      <Empty v-else description="没有详情数据" />
    </Drawer>
  </div>
</template>

<style scoped>
.page-container {
  padding: 12px;
}

.mb-2 {
  margin-bottom: 8px;
}

.ml-2 {
  margin-left: 8px;
}

.more-hint {
  color: #999;
  font-size: 12px;
}

.scope-hint {
  color: #8c6d1f;
  background: #fffbe6;
  border: 1px solid #ffe58f;
  border-radius: 6px;
  padding: 6px 10px;
  font-size: 12px;
  line-height: 1.6;
  margin-top: 4px;
}

.sub-form .form-section {
  padding: 16px 18px 6px;
  background: var(--component-background, #fff);
  border: 1px solid var(--app-ui-section-border, #d9dce3);
  border-radius: 10px;
  box-shadow: var(--app-ui-section-shadow, 0 1px 2px rgb(15 23 42 / 6%));
}

.sub-form .form-section + .form-section {
  margin-top: 14px;
}

.section-heading {
  margin-bottom: 14px;
}

.section-title {
  font-size: 14px;
  font-weight: 600;
  line-height: 22px;
  color: var(--text-color, #1f2329);
}

.section-description {
  margin-top: 2px;
  font-size: 12px;
  line-height: 18px;
  color: var(--text-color-secondary, #8a8f99);
}

.sub-form .form-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 12px 16px;
}

.sub-form .form-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

/* flex-column 交叉轴默认 stretch，会把 Switch 拉成整列宽的长条；这里恢复其自身宽度 */
.sub-form :deep(.ant-switch) {
  align-self: flex-start;
}

.sub-form .item-half {
  grid-column: span 2;
}

.sub-form .item-full {
  grid-column: span 4;
}

.sub-form .item-quarter {
  grid-column: span 1;
}

.sub-form .item-three-quarter {
  grid-column: span 3;
}

.strategy-grid {
  margin-top: 8px;
}

.form-label {
  font-size: 13px;
  color: #555;
}

.req {
  color: #e5484d;
}

.grow {
  width: 100%;
}

.strategy-tip {
  margin: 12px 0;
}

/* 能力开关行：一颗开关独占一行，配套参数紧贴在下方同一卡片里 */
.cap-row {
  margin-top: 10px;
  padding: 10px 12px;
  border: 1px solid #ebedf0;
  border-radius: 8px;
  background: #fafbfc;
}

.cap-head {
  display: flex;
  align-items: center;
  gap: 10px;
}

.cap-name {
  min-width: 56px;
  font-size: 13px;
  font-weight: 600;
  color: #333;
  cursor: help;
}

.cap-note {
  font-size: 12px;
  line-height: 18px;
  color: #1677ff;
}

.cap-note--off {
  color: #999;
}

.cap-body {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed #e5e7eb;
}

.cap-subnote {
  font-size: 12px;
  line-height: 18px;
  color: #999;
}

.cap-extra {
  align-items: flex-start;
}

.detail-spin {
  display: flex;
  justify-content: center;
  padding: 48px 0;
}

.detail-tabs :deep(.ant-tabs-nav) {
  margin-bottom: 14px;
}

.detail-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.detail-head h3 {
  margin: 0;
}

.detail-sub {
  color: #888;
  font-size: 12px;
  margin: 2px 0 12px;
}

/* 基础信息做成「键左值右」的卡片网格，比整段文字快得多 */
.meta-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px 10px;
  margin-bottom: 10px;
}

.meta-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.meta-item {
  display: flex;
  align-items: center;
  gap: 6px;
  background: #fafafa;
  padding: 6px 10px;
  border-radius: 6px;
}

.meta-k {
  min-width: 62px;
  color: #888;
  font-size: 12px;
}

.meta-v {
  color: #1f2329;
  font-weight: 500;
}

.param-tag {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-size: 12px;
}

.field-title {
  font-weight: 600;
  margin: 16px 0 8px;
  padding-top: 12px;
  border-top: 1px dashed #e5e7eb;
}

.copy-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

/* curl / 客户端配置这种次要信息收在行内链接后，不挤占主视线 */
.link-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.link-row .hint {
  margin: 0;
}

.url-tag {
  min-width: 62px;
  font-size: 12px;
  color: #555;
}

/* 与上方 mcpServers 配置同步高亮，免得对着两条地址猜哪条是正在用的 */
.url-on .url-tag {
  color: #1677ff;
  font-weight: 600;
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
}

.hint {
  color: #888;
  font-size: 12px;
  margin: 6px 0;
}
</style>
