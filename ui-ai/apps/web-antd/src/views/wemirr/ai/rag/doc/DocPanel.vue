<script lang="ts" setup>
import type { DocProgressResp, DocumentResp, KnowledgeBaseResp } from './api';

/**
 * 文档面板：三类知识库共用一张表格（SPEC §11.1-4）
 *
 * 图片墙与音视频播放器卡片已合回表格：列表页风格以文档库为基准统一，列与行操作按 kbType 算：
 * - doc    多出「切片」「图谱进度」两列与「查看解析后文档」「切片管理」「构建图谱」三个入口；
 * - 媒体型 多出「创建人」一列，行操作只留 预览原文件 / 重试 / 删除（图谱与切片概念不适用于它们，
 *   非 doc 型的图谱支持位恒为 False，放个按钮上去就是个点了必失败的坑）；
 * - 分页控件对三类都给（媒体型以前是裸 v-for，pageSize 传给了后端但页面上没有翻页位，
 *   第 N 条之后的资源永远看不到）；
 * - 多媒体不再自动加载：列表不再下发签名地址，点预览才当场签一个（也是为了让
 *   预览这一步真的过 preview 鉴权）。
 *
 * 进度靠 /documents/progress/batch：只在每次加载（含点刷新按钮）时整屏拉一次，
 * 不再起定时器轮询：任务跑到哪里了由用户自己点刷新取，页面上不做后台定时请求。
 * 媒体链路（download/preprocess/embedding/index）的分段进度后端一直在写，
 * 分段进度条即使没在跑也要画得出来，所以已成/已败的文档同样靠这一次拉取画出「绿了几段」。
 *
 * 三个口径变更：
 * - 行内操作一律图标化（只把名字放在悬停 tooltip 里）：doc 型定死四项，每一项对应
 *   一个自己的 ACL 动作码；工具栏只余批量删除位（批量重试与取消位都已撤）；
 * - 「重新分块」改名「构建向量」、「建图谱」改名「构建图谱」（需求 10）：两者都必须先勾选文档，
 *   且点击后先弹二次确认（会删旧数据，不可逆）；
 * - 「摄取」这个词已从全部文案里消失（需求 14），中文一律叫「解析」。
 *
 * 搜索栏（需求 2）：文件名 + 向量化进度 + 图谱进度三个条件都是服务端过滤（走
 * documents/page 的 name/status/graphState），不在前端筛当前页——当前页只有十几行，
 * 页内筛出来的「没有结果」其实是别的页上那几百条。图谱进度只对 doc 型给（媒体型的
 * graphState 恒为未构建，放个下拉上去就是让人筛一个永远只命中一个值的条件）。
 */
import { computed, ref, watch } from 'vue';

import {
  ApartmentOutlined,
  DeleteOutlined,
  EyeOutlined,
  FileSearchOutlined,
  ProfileOutlined,
  RedoOutlined,
  ReloadOutlined,
  ScissorOutlined,
  UploadOutlined,
} from '@ant-design/icons-vue';
import {
  Button,
  Card,
  Checkbox,
  Empty,
  Input,
  message,
  Modal,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
} from 'ant-design-vue';

import { canAction } from '#/api/acl';

import {
  BuildGraph,
  BuildVectors,
  DeleteDocuments,
  DOC_STATUS_ALL,
  DOC_STATUS_COLORS,
  DOC_STATUS_LABELS,
  DocPageList,
  GetDocOriginal,
  GetDocsProgressBatch,
  KB_TYPE_AUDIO_VIDEO,
  KB_TYPE_DOC,
  KB_TYPE_IMAGE,
  KG_STATE_COLORS,
  KG_STATE_LABELS,
  RenameDoc,
  RetryDocs,
} from './api';
import ChunkDrawer from './ChunkDrawer.vue';
import DocContentModal from './DocContentModal.vue';
import UploadModal from './UploadModal.vue';

const props = defineProps<{ kb: KnowledgeBaseResp | null }>();

const loading = ref(false);
const docs = ref<DocumentResp[]>([]);
const selectedIds = ref<number[]>([]);
const progressMap = ref<Record<number, DocProgressResp>>({});
// 默认一页 10 条：与 showSizeChanger 的候选档对齐（12 不在候选里，下拉会出现一个孤儿档位）
const pagination = ref({ current: 1, pageSize: 10, total: 0 });

// ---------- 搜索栏（需求 2）----------
// 三个条件都是 undefined 表示「不筛这一项」，不要拿空字符串当未选：后端把
// status='' 当非法状态码报一轮错
const searchName = ref('');
const searchStatus = ref<string | undefined>(undefined);
const searchGraphState = ref<number | undefined>(undefined);

const statusOptions = DOC_STATUS_ALL.map((s) => ({
  label: DOC_STATUS_LABELS[s] ?? s,
  value: s as string,
}));
const graphStateOptions = Object.keys(KG_STATE_LABELS).map((k) => ({
  label: KG_STATE_LABELS[Number(k)],
  value: Number(k),
}));

/** 改条件就回到第一页：停在第 7 页筛一个只有三条结果的条件，页面上是一片空白 */
function doSearch() {
  pagination.value.current = 1;
  load();
}

function resetSearch() {
  searchName.value = '';
  searchStatus.value = undefined;
  searchGraphState.value = undefined;
  doSearch();
}

/** allow-clear 点叉时立刻回查：不然清空了输入框，列表还停在上一轮筛出来的结果上 */
function onNameChange(e: Event) {
  if (!(e.target as HTMLInputElement | null)?.value) doSearch();
}

const uploadOpen = ref(false);
const contentOpen = ref(false);
const contentDocId = ref<null | number>(null);
const contentTitle = ref('');
const chunkOpen = ref(false);
const chunkDoc = ref<DocumentResp | null>(null);
const renameOpen = ref(false);
const renameValue = ref('');
const renameTarget = ref<DocumentResp | null>(null);
// 构建向量 / 构建图谱的二次确认弹框（需求 10）：点按钮只开弹框，点确定才真发请求
const vectorOpen = ref(false);
const vectorReparse = ref(false);
const graphOpen = ref(false);
// 断点续抽默认勾选：抽取是按批走大模型的，上一轮失败时前面那几批已经烧过一遍调用，
//   再点一次构建不该从头重烧（取消勾选 = 换了抽取模型/提示词后的全量重抽）
const graphResume = ref(true);

const isDoc = computed(() => props.kb?.kbType === KB_TYPE_DOC);
const isImage = computed(() => props.kb?.kbType === KB_TYPE_IMAGE);
const isAv = computed(() => props.kb?.kbType === KB_TYPE_AUDIO_VIDEO);
/** 图片型与音视频型共用媒体列集（没勾选知识库时两个都是 false，表格不渲染） */
const isMedia = computed(() => isImage.value || isAv.value);

/**
 * 按钮只认后端下发的 actions（文档列表接口已按 ACL 逐行求值），判定规则不在前端复制另一份。
 * 动作码与后端 doc_service 一一对应：预览 preview / 切片 chunk / 构建向量 reparse /
 * 构建图谱 graph / 改标题 edit / 删除 delete。
 */
const canRenameRow = (d: DocumentResp) => canAction(d, 'edit');
const canPreviewRow = (d: DocumentResp) => canAction(d, 'preview');
const canChunkRow = (d: DocumentResp) => canAction(d, 'chunk');
const canDeleteRow = (d: DocumentResp) => canAction(d, 'delete');
// 重跑解析链路的动作码，现在只有媒体行上的「重试」图标用它：doc 型的行操作定死为四项
// （需求 9），工具栏的批量重试位也一并撤了 —— doc 型要重跑走「构建向量」，它底层是同一个投递
const canRetryRow = (d: DocumentResp) => canAction(d, 'reparse');
/**
 * 查看解析后内容 = 知识库「库内文件」那一组的 content 权限（授权弹窗里这一项的标签就叫「查看解析后内容」）。
 * 不能用文档行的 view 判定：行上的 view 只表示「这行可见、能点开看归属人」，decorate_actions 在一条动作都没
 * 命中时也会兜底恒下发 view，同组织仅拿到数据范围档（scope）的 B，行上照样带 view —— 拿 view 当内容门禁
 * 等于对越权放行。content 既不在 document.scope 也不在 knowledge_base.scope（scope 只给 view/use），
 * 必须显式授权才拿得到，正是这一条按钮应有的门槛。整库语义走父库那一行：勾一次「库内文件」全库文档都放行。
 */
const canContentRow = () => canAction(props.kb, 'content');

const canUploadToKb = computed(() => canAction(props.kb, 'upload'));

/** 勾选中的文档行对象（工具栏批量位按这些行的后端 actions 判定，不看整库） */
const selectedDocs = computed(() =>
  docs.value.filter((d) => selectedIds.value.includes(d.id)),
);

/**
 * 工具栏三个批量位（构建向量/构建图谱/批量删除）同样只认后端下发的 actions，与行内按钮同口径。
 * 这三个是「勾选文档后整批发起」的入口，reparse/graph/delete 都不在数据范围档（scope 只给 view），
 * 同组织未获授权的人手里这些码恒为空 —— 早先这里只判断 isDoc/是否勾选，等于给越权开了个不经过
 * ACL 的旁路：同组织的 B 明明只能 view，却在工具栏看到构建与批量删除。现按「选中行全部持有该动作」
 * 出按钮：没勾或勾了没权限的行都不出，杜绝「按钮亮着点了必 403」与越权入口两种错。
 */
const canReparseSel = computed(
  () =>
    selectedDocs.value.length > 0 &&
    selectedDocs.value.every((d) => canAction(d, 'reparse')),
);
const canGraphSel = computed(
  () =>
    isDoc.value &&
    selectedDocs.value.length > 0 &&
    selectedDocs.value.every((d) => canAction(d, 'graph')),
);
const canDeleteSel = computed(
  () =>
    selectedDocs.value.length > 0 &&
    selectedDocs.value.every((d) => canAction(d, 'delete')),
);

function formatSize(bytes: number) {
  if (!bytes) return '0 B';
  const k = 1024;
  const sizes = ['B', 'KB', 'MB', 'GB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${Number.parseFloat((bytes / k ** i).toFixed(2))} ${sizes[i]}`;
}
function formatDuration(sec: number) {
  if (!sec) return '-';
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, '0')}`;
}

async function load(keepSelection = false) {
  if (!props.kb) {
    docs.value = [];
    return;
  }
  loading.value = true;
  try {
    const res = await DocPageList(props.kb.id, {
      current: pagination.value.current,
      size: pagination.value.pageSize,
      name: searchName.value.trim() || undefined,
      status: searchStatus.value || undefined,
      // 媒体型没有图谱概念，不把那个恒为 0 的条件递下去
      graphState: isDoc.value ? searchGraphState.value : undefined,
    });
    docs.value = res.records || [];
    pagination.value.total = res.total || 0;
    if (!keepSelection) selectedIds.value = [];
    // 分段进度条不只在「跑动中」才需要：已成/已败的文档也要把「哪几个阶段、绿了几段」画出来
    await refreshProgress();
  } catch (error: any) {
    message.error(error?.message || '加载文档失败');
  } finally {
    loading.value = false;
  }
}

/**
 * 整屏拉一次进度（不分在不在跑）：这是页面上唯一的进度请求点。
 *
 * 取消定时轮询是显式口径：进度只在加载与手动刷新时取，跑动中的数字停在屏幕上不动，
 * 右上那个刷新按钮就是取最新的手段。每次按当前屏的 doc_id 整份重建映射（不是往上叠），
 * 否则翻了页、换了库以后上一屏的进度会一直赖在内存里被读到。
 */
async function refreshProgress() {
  if (!props.kb || docs.value.length === 0) return;
  const ids = docs.value.map((d) => d.id);
  try {
    const list = await GetDocsProgressBatch(ids);
    const map: Record<number, DocProgressResp> = {};
    list.forEach((p) => {
      map[p.docId] = p;
    });
    progressMap.value = map;
  } catch {
    /* 进度拉不到只是这一屏少一段分段条，列表已经出来了，不把已加载的内容抹掉 */
  }
}

watch(
  () => props.kb?.id,
  () => {
    progressMap.value = {};
    pagination.value.current = 1;
    // 换一个库就把搜索条件清空：上一轮筛的「失败的 xxx.pdf」在别的库里必然零结果
    searchName.value = '';
    searchStatus.value = undefined;
    searchGraphState.value = undefined;
    load();
  },
  { immediate: true },
);

// ---------- 动作 ----------
function onTableChange(pag: any) {
  pagination.value.current = pag.current;
  pagination.value.pageSize = pag.pageSize;
  load();
}

function openUpload() {
  uploadOpen.value = true;
}

function openContent(d: DocumentResp) {
  contentDocId.value = d.id;
  contentTitle.value = d.title || d.fileName || '';
  contentOpen.value = true;
}
/** 预览原文件：拿后端签好的只读地址直接开新窗口（pdf/图/音视频都走这一条） */
async function openOriginal(d: DocumentResp) {
  try {
    const res = await GetDocOriginal(d.id);
    if (!res?.url) return message.warning('这个文档没有可访问的原件地址');
    window.open(res.url, '_blank', 'noopener');
  } catch (error: any) {
    message.error(error?.message || '获取原文件失败');
  }
}
function openChunks(d: DocumentResp) {
  chunkDoc.value = d;
  chunkOpen.value = true;
}

function openRename(d: DocumentResp) {
  renameTarget.value = d;
  renameValue.value = d.title || '';
  renameOpen.value = true;
}
async function doRename() {
  if (!renameTarget.value || !renameValue.value.trim()) return;
  await RenameDoc(renameTarget.value.id, renameValue.value.trim());
  message.success('已修改');
  renameOpen.value = false;
  load(true);
}

async function doRetry(d: DocumentResp) {
  await RetryDocs({ docIds: [d.id] });
  message.success('已重新投递');
  load(true);
}
async function doDeleteOne(d: DocumentResp) {
  if (!props.kb) return;
  Modal.confirm({
    content: `删除文档「${d.title || d.fileName}」？底层切片与实体将异步清理。`,
    title: '确认删除',
    async onOk() {
      await DeleteDocuments(props.kb!.id, [d.id]);
      message.success('已删除');
      load(true);
    },
  });
}
async function doBatchDelete() {
  if (!props.kb || selectedIds.value.length === 0) return;
  Modal.confirm({
    content: `删除选中的 ${selectedIds.value.length} 个文档？`,
    title: '批量删除',
    async onOk() {
      await DeleteDocuments(props.kb!.id, selectedIds.value);
      message.success('已提交删除');
      load();
    },
  });
}
async function doBuildVectors() {
  if (!props.kb) return;
  // 需求 10：这个按钮在上传右边，必须勾选文档。不给「没勾 = 整库重跑」的兜底，
  // 误点一次的代价是整库重做向量化，所以宁可弹一句提示
  if (selectedIds.value.length === 0) return message.warning('请选择目标文档');
  vectorReparse.value = false;
  vectorOpen.value = true;
}

/** 二次确认才真发请求：先删旧向量再重跑，删下去就拉不回来 */
async function confirmBuildVectors() {
  if (!props.kb) return;
  const res = await BuildVectors(props.kb!.id, {
    docIds: selectedIds.value,
    reparse: vectorReparse.value,
  });
  const purged = (res as any)?.purged ?? 0;
  message.success(
    `已投递 ${res.accepted} 个构建向量任务${
      purged ? `，清理旧向量 ${purged} 条` : ''
    }`,
  );
  vectorOpen.value = false;
  load(true);
}

async function doBuildGraph() {
  if (!props.kb) return;
  if (selectedIds.value.length === 0) return message.warning('请选择目标文档');
  graphResume.value = true;
  graphOpen.value = true;
}

/**
 * 构建图谱恒带 force：这个按钮的语义就是「先清掉这篇文档的旧图谱数据再重抽」；
 * resume 单独给一个勾选项：清旧图与重烧模型调用是两件事，旧图要清但已抽成功的批可以留。
 */
async function confirmBuildGraph() {
  if (!props.kb) return;
  const res = await BuildGraph(props.kb.id, {
    docIds: selectedIds.value,
    force: true,
    resume: graphResume.value,
  });
  message.success(
    `已投递 ${res.accepted} 个构建图谱任务${
      res.skipped ? `，跳过 ${res.skipped} 个` : ''
    }`,
  );
  graphOpen.value = false;
  load(true);
}

// ---------- 分段进度条（需求 11）----------
type StageFlag = { code: string; done: boolean; label: string };

/**
 * 阶段数组由后端下发（stage_flags）：每段 {code,label,done}，段数 = 阶段数。
 * 进度接口没回或回得早于阶段表时拿不到数组，那种情况只保留状态 Tag，
 * 不拿前端自己拼的假阶段去误导人「已经跑到第几步了」。
 */
function vectorStages(d: DocumentResp): StageFlag[] {
  return (progressMap.value[d.id]?.stages || []) as StageFlag[];
}
function graphStages(d: DocumentResp): StageFlag[] {
  return (progressMap.value[d.id]?.graphStages || []) as StageFlag[];
}

function vectorText(d: DocumentResp) {
  const p = progressMap.value[d.id];
  if (d.status === 'PROCESSED') return '已完成';
  if (d.status === 'FAILED')
    return d.errorMsg ? `失败：${String(d.errorMsg).slice(0, 30)}` : '失败';
  if (!p) return d.statusLabel || DOC_STATUS_LABELS[d.status || ''] || '';
  const label = p.stageLabel || p.stage || '';
  return `${label} ${p.done ?? 0}/${p.total ?? 0} (${p.percent ?? 0}%)`;
}

/**
 * 图谱这一路的最新回执原文（进度里的 message）。
 *
 * 失败原因只存在这里：tb_document 只有 graph_state 一个状态码，没带原因列，
 * 页面不取它就只剩一个「失败」。Redis 进度键 TTL 24h，过期后这里为空。
 */
function graphMessageOf(d: DocumentResp) {
  return String(progressMap.value[d.id]?.graphMessage || '').trim();
}

function graphText(d: DocumentResp) {
  const p = progressMap.value[d.id];
  const state = Number(d.graphState);
  if (state === 1 && p) {
    return `${p.graphStageLabel || p.graphStage || ''} ${p.graphDone ?? 0}/${p.graphTotal ?? 0} (${p.graphPercent ?? 0}%)`;
  }
  if (state === 3) {
    // 失败原因只有进度文案知道（模型调用打不通、没有可用切片、没配抽取模型这类），必须报到页面上；
    // 一个实体都没抽到不算失败（后端按已构建收口），所以这里不会出现那种文案；
    // 前缀「图谱构建失败：」与旁边的 Tag 重复，去掉它这一格才装得下真正的原因
    const msg = graphMessageOf(d).replace(/^图谱构建失败\s*[：:]\s*/, '');
    return msg ? `失败：${msg}` : '失败';
  }
  return d.graphStateLabel || KG_STATE_LABELS[state] || '未构建';
}

/** 列表显示与悬停全称同一个口径：title 优先，没改过标题就回落到原始文件名 */
function docName(d: DocumentResp) {
  return d.title || d.fileName || '';
}

/**
 * 名称列尾部的文件类型后缀：title 常被改成不带后缀的标题，光看名字分不出是什么文件。
 * 优先取后端下发的 fileExt，退回从原始文件名末段推导（无点、隐藏文件 .gitignore 都不算后缀）。
 */
function docExt(d: DocumentResp) {
  let raw = (d.fileExt || '').trim().replace(/^\./, '');
  if (!raw) {
    const name = d.fileName || '';
    const dot = name.lastIndexOf('.');
    if (dot <= 0) return '';
    raw = name.slice(dot + 1);
  }
  return raw.toLowerCase().slice(0, 8);
}

/**
 * 列按库类型算：媒体型不给切片列与图谱列（需求：图片/音视频列表页删掉图谱相关元素、切片字段不需要）。
 * 时长并入「大小」列而不是单开一列：只有音视频型有值，单开一列在文档库与图片库里是一片空列。
 */
const tableColumns = computed<any[]>(() => {
  const cols: any[] = [
    {
      dataIndex: 'title',
      key: 'title',
      title: isDoc.value ? '文档' : '资源名称',
      width: 220,
    },
    {
      dataIndex: 'fileSize',
      key: 'fileSize',
      title: '大小',
      width: isAv.value ? 150 : 96,
    },
    {
      dataIndex: 'status',
      key: 'status',
      title: isDoc.value ? '向量化进度' : '解析状态',
      width: 196,
    },
  ];
  if (isDoc.value) {
    cols.push(
      {
        dataIndex: 'chunkCount',
        key: 'chunkCount',
        title: '切片',
        width: 68,
      },
      {
        dataIndex: 'graphState',
        key: 'graphState',
        title: '图谱进度',
        width: 184,
      },
    );
  } else {
    cols.push({
      dataIndex: 'creatorName',
      key: 'creatorName',
      title: '创建人',
      width: 100,
    });
  }
  cols.push(
    {
      dataIndex: 'createTime',
      key: 'createTime',
      title: '创建时间',
      width: 150,
    },
    {
      dataIndex: 'action',
      key: 'action',
      title: '操作',
      width: isDoc.value ? 136 : 112,
      fixed: 'right',
    },
  );
  return cols;
});

/** 三类库统一给分页（媒体型以前没有这一位，第 11 条就再也翻不到了） */
const tablePagination = computed(() => ({
  current: pagination.value.current,
  pageSize: pagination.value.pageSize,
  total: pagination.value.total,
  showSizeChanger: true,
  pageSizeOptions: ['10', '20', '50', '100'],
  showTotal: (total: number) => `共 ${total} 条`,
}));

// 紧凑列宽让首屏优先展示名称、进度与操作；窄屏仍可横向滚动查看完整字段
const scrollX = computed(() => (isDoc.value ? 1090 : 940));

const rowSelection = computed<any>(() => ({
  selectedRowKeys: selectedIds.value,
  onChange: (keys: any[]) => (selectedIds.value = keys.map(Number)),
}));
</script>

<template>
  <Card class="doc-card" :bordered="false">
    <template #title>
      <div v-if="kb" class="flex items-center">
        <span class="font-medium">{{ kb.name }}</span>
        <Tag class="ml-2" color="blue">{{ kb.kbTypeLabel }}</Tag>
      </div>
      <div v-else>请选择知识库</div>
    </template>
    <template #extra>
      <Space v-if="kb">
        <Button
          v-if="canUploadToKb"
          type="primary"
          size="small"
          @click="openUpload"
        >
          <template #icon><UploadOutlined /></template>
          上传
        </Button>
        <!-- 批量位对三类库都给（媒体库一样能重跑向量）；只有图谱是 doc 型专属。
             三个位都只在「选中行全部持有该动作」时出，不再无条件显示（越权入口修复） -->
        <Tooltip
          v-if="canReparseSel"
          title="先删除这些文档已有的向量数据，再按当前分块配置重新分块并向量化（旧名「重新分块」）"
        >
          <Button size="small" @click="doBuildVectors">
            <template #icon><ScissorOutlined /></template>
            构建向量
          </Button>
        </Tooltip>
        <Tooltip
          v-if="canGraphSel"
          title="先删除这些文档已有的图谱数据，再重新抽取实体与关系（需库上开了图谱并配了抽取模型）"
        >
          <Button size="small" @click="doBuildGraph">
            <template #icon><ApartmentOutlined /></template>
            构建图谱
          </Button>
        </Tooltip>
        <Button v-if="canDeleteSel" size="small" danger @click="doBatchDelete">
          删除({{ selectedIds.length }})
        </Button>
        <Tooltip
          title="刷新（列表与进度都重拉一次；进度不自动轮询，跑动中的数字要点这里才动）"
        >
          <Button size="small" @click="load()">
            <template #icon><ReloadOutlined /></template>
          </Button>
        </Tooltip>
      </Space>
    </template>

    <Spin :spinning="loading">
      <!-- 搜索栏（需求 2）：三个条件都是服务端过滤，回车与下拉选择即时生效 -->
      <div v-if="kb" class="doc-search">
        <Space :size="8" wrap>
          <Input
            v-model:value="searchName"
            allow-clear
            placeholder="文件名"
            size="small"
            style="width: 220px"
            @change="onNameChange"
            @press-enter="doSearch"
          />
          <Select
            v-model:value="searchStatus"
            :options="statusOptions"
            allow-clear
            :placeholder="isDoc ? '向量化进度' : '解析状态'"
            size="small"
            style="width: 150px"
            @change="doSearch"
          />
          <Select
            v-if="isDoc"
            v-model:value="searchGraphState"
            :options="graphStateOptions"
            allow-clear
            placeholder="图谱进度"
            size="small"
            style="width: 140px"
            @change="doSearch"
          />
          <Button size="small" @click="doSearch">查询</Button>
          <Button size="small" @click="resetSearch">重置</Button>
        </Space>
      </div>
      <!-- 三类知识库统一一张表格：列与行操作按 kbType 算（tableColumns），媒体型不再单开形态 -->
      <Table
        v-if="isDoc || isMedia"
        :columns="tableColumns"
        :data-source="docs"
        :pagination="tablePagination"
        :row-selection="rowSelection"
        row-key="id"
        size="small"
        :scroll="{ x: scrollX }"
        @change="onTableChange"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'title'">
            <!-- 名称截断成一行，完整名称交给悬停 Tooltip；尾部固定显示文件类型后缀 -->
            <div class="doc-name-cell">
              <Tooltip :title="docName(record as DocumentResp)">
                <a
                  v-if="canRenameRow(record as DocumentResp)"
                  class="doc-name"
                  @click="openRename(record as DocumentResp)"
                >
                  {{ docName(record as DocumentResp) }}
                </a>
                <span v-else class="doc-name">{{
                  docName(record as DocumentResp)
                }}</span>
              </Tooltip>
              <Tag v-if="docExt(record as DocumentResp)" class="doc-ext">
                {{ docExt(record as DocumentResp) }}
              </Tag>
            </div>
          </template>
          <template v-else-if="column.key === 'fileSize'">
            {{ formatSize(record.fileSize) }}
            <span v-if="isAv" class="progress-text">
              · 时长 {{ formatDuration(record.mediaDuration) }}
            </span>
          </template>
          <template v-else-if="column.key === 'status'">
            <div class="progress-cell">
              <Tag :color="DOC_STATUS_COLORS[record.status] || 'default'">
                {{
                  record.statusLabel ||
                  DOC_STATUS_LABELS[record.status] ||
                  record.status
                }}
              </Tag>
              <span class="progress-text">{{
                vectorText(record as DocumentResp)
              }}</span>
            </div>
            <!-- 按阶段数分段：已完成的段绿、未完成的段蓝，一眼看出卡在第三步还是第五步 -->
            <div class="stage-bar">
              <Tooltip
                v-for="s in vectorStages(record as DocumentResp)"
                :key="s.code"
                :title="`${s.label}·${s.done ? '已完成' : '未完成'}`"
              >
                <div class="stage-seg" :class="{ done: s.done }"></div>
              </Tooltip>
            </div>
          </template>
          <template v-else-if="column.key === 'graphState'">
            <div class="progress-cell">
              <Tag :color="KG_STATE_COLORS[record.graphState] || 'default'">
                {{
                  record.graphStateLabel || KG_STATE_LABELS[record.graphState]
                }}
              </Tag>
              <!-- 格宽只有 220px：失败原因先就地截断展示，悬停看全文（没消息时 tooltip 不出） -->
              <Tooltip :title="graphMessageOf(record as DocumentResp)">
                <span class="progress-text">{{
                  graphText(record as DocumentResp)
                }}</span>
              </Tooltip>
            </div>
            <div class="stage-bar">
              <Tooltip
                v-for="s in graphStages(record as DocumentResp)"
                :key="s.code"
                :title="`${s.label}·${s.done ? '已完成' : '未完成'}`"
              >
                <div class="stage-seg" :class="{ done: s.done }"></div>
              </Tooltip>
            </div>
          </template>
          <template v-else-if="column.key === 'creatorName'">
            {{ record.creatorName || '-' }}
          </template>
          <template v-else-if="column.key === 'action'">
            <!-- 行操作全部图标化（文案太长把表格挤变形），名字只放在悬停 tooltip 里；
                 每个位仍只认后端下发的一个动作码，判定规则不在前端复制第二份 -->
            <Space :size="0">
              <Tooltip
                v-if="canPreviewRow(record as DocumentResp)"
                title="预览原文件"
              >
                <Button
                  type="text"
                  size="small"
                  @click="openOriginal(record as DocumentResp)"
                >
                  <template #icon><FileSearchOutlined /></template>
                </Button>
              </Tooltip>
              <!-- 媒体型没有「解析后内容」与「切片」这两个概念，两个位只对 doc 型出现；
                   内容位按整库的 content 权限显隐（见 canContentRow），不再用行 view 兜底 -->
              <Tooltip v-if="isDoc && canContentRow()" title="查看解析后内容">
                <Button
                  type="text"
                  size="small"
                  @click="openContent(record as DocumentResp)"
                >
                  <template #icon><EyeOutlined /></template>
                </Button>
              </Tooltip>
              <Tooltip
                v-if="isDoc && canChunkRow(record as DocumentResp)"
                title="切片管理"
              >
                <Button
                  type="text"
                  size="small"
                  @click="openChunks(record as DocumentResp)"
                >
                  <template #icon><ProfileOutlined /></template>
                </Button>
              </Tooltip>
              <!-- 媒体行的重试就地放：批量重试位撤掉后，这是页面上唯一直接重跑的地方，
                   单张图失败时不必先摸鼠标去勾它；doc 型保持需求 9 定死的四项，重跑走「构建向量」 -->
              <Tooltip
                v-if="
                  !isDoc &&
                  record.status === 'FAILED' &&
                  canRetryRow(record as DocumentResp)
                "
                title="重试"
              >
                <Button
                  type="text"
                  size="small"
                  @click="doRetry(record as DocumentResp)"
                >
                  <template #icon><RedoOutlined /></template>
                </Button>
              </Tooltip>
              <Tooltip v-if="canDeleteRow(record as DocumentResp)" title="删除">
                <Button
                  danger
                  type="text"
                  size="small"
                  @click="doDeleteOne(record as DocumentResp)"
                >
                  <template #icon><DeleteOutlined /></template>
                </Button>
              </Tooltip>
            </Space>
          </template>
        </template>
      </Table>

      <Empty v-else description="请从左侧选择知识库" />
    </Spin>

    <UploadModal
      v-model:open="uploadOpen"
      :kb-id="kb?.id ?? null"
      :kb-type="kb?.kbType || 'doc'"
      :kb-name="kb?.name"
      @uploaded="load()"
    />
    <DocContentModal
      v-model:open="contentOpen"
      :doc-id="contentDocId"
      :title="contentTitle"
    />
    <ChunkDrawer v-model:open="chunkOpen" :doc="chunkDoc" />

    <Modal v-model:open="renameOpen" title="修改文档标题" @ok="doRename">
      <Input v-model:value="renameValue" placeholder="请输入新标题" />
    </Modal>

    <!-- 需求 10：两个构建动作都是「先删旧的再重建」，不可逆，所以必须二次确认；
         点「取消」什么都不发生，已勾选的行保持勾选 -->
    <Modal
      v-model:open="vectorOpen"
      title="构建向量"
      ok-text="确定构建"
      cancel-text="取消"
      :ok-button-props="{ danger: true }"
      @ok="confirmBuildVectors"
    >
      <p>
        将对已勾选的 {{ selectedIds.length }} 个文档：
        <strong>先删除它们已有的向量数据</strong>
        ，再按当前分块配置重新分块与向量化。
      </p>
      <p class="modal-warn">
        旧向量删掉后不可恢复，重跑期间这些文档可能检索不到。
      </p>
      <Checkbox v-model:checked="vectorReparse">
        连文档解析一起重跑（默认复用上一次解析产物，只重做分块与向量）
      </Checkbox>
    </Modal>

    <Modal
      v-model:open="graphOpen"
      title="构建图谱"
      ok-text="确定构建"
      cancel-text="取消"
      :ok-button-props="{ danger: true }"
      @ok="confirmBuildGraph"
    >
      <p>
        将对已勾选的 {{ selectedIds.length }} 个文档：
        <strong>先删除它们已有的图谱数据（实体与关系）</strong>
        ，再重新抽取并写入图谱。
      </p>
      <p class="modal-warn">
        未开图谱、没配抽取模型或还没解析完成的文档会被后端跳过，回执里会报数量。
      </p>
      <Checkbox v-model:checked="graphResume">
        断点续抽（上一轮已抽成功的分块直接复用，只补失败那一批往后的）
      </Checkbox>
    </Modal>
  </Card>
</template>

<style lang="less" scoped>
.doc-card {
  display: flex;
  flex-direction: column;
  height: 100%;
  overflow: hidden;
  border: 1px solid var(--border-color, rgb(15 23 42 / 6%));
  border-radius: 18px;
  box-shadow: 0 10px 30px rgb(15 23 42 / 4%);

  /* 工具栏（标题 + 上传/构建那排按钮）不动，分页后的文档在这块里上下滚；
     min-height: 0 同左栏：没这一条 flex 项不收缩，整张表会把卡片顶高到看不全 */
  :deep(.ant-card-body) {
    flex: 1;
    padding: 12px;
    min-height: 0;
    overflow: auto;
  }
}

.modal-warn {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-color-secondary, #d46b08);
}

/* 搜索栏与表格之间的间距（表格自带无上边距，不留这里会贴成一坨） */
.doc-search {
  margin-bottom: 10px;
}

/* 名称格：名字弹性截断，尾部标签固定不被挤掉（min-width:0 让 flex 项允许收缩到
   小于内容宽度，不然省略号不会生效） */
.doc-name-cell {
  display: flex;
  gap: 4px;
  align-items: center;
  min-width: 0;
}

.doc-name {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 文件类型后缀标签：固定不被名称挤掉（flex 0 0 auto），置灰不抢主体名称的焦点 */
.doc-ext {
  flex: 0 0 auto;
  margin-inline-end: 0;
  font-size: 11px;
  line-height: 18px;
  text-transform: uppercase;
  color: var(--text-color-secondary, #8c8c8c);
  background: var(--component-background-light, #f5f6f8);
  border-color: var(--border-color, #e8ebf0);
}

/* 进度列保留阶段辨识度，但限制轨道宽度，避免挤压名称与操作列 */
.progress-cell {
  display: flex;
  gap: 5px;
  align-items: center;
  margin-bottom: 3px;
}

.progress-cell :deep(.ant-tag) {
  margin-inline-end: 0;
}

.progress-text {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  font-size: 12px;
  color: var(--text-color-secondary, #888);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stage-bar {
  display: flex;
  gap: 2px;
  align-items: center;
  width: 112px;
  max-width: 100%;
}

.stage-seg {
  flex: 1;
  height: 4px;
  background: #91caff;
  border-radius: 2px;
}

.stage-seg.done {
  background: #52c41a;
}
</style>
