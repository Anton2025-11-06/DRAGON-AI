<script lang="ts" setup>
import type { KbSaveReq, KbType, KgEntityTypeItem, RuntimeConfig } from './api';

/**
 * 知识库创建 / 编辑弹窗。
 *
 * 为什么不用 fast-crud 表单：三类知识库的配置面板差异极大（文档型才有解析/分块/图谱，
 * 图片与音视频型只剩一枚「多模态描述增强」开关），条件分支配额远比 fast-crud 的列声明直观。
 * 所有可配项都来自后端 /runtime-config 的归一默认值（SPEC §13-2「不写死参数」），
 * 前端只按 kbType 决定显隐，不各自抄一份默认。
 *
 * 本轮（需求 4/5/6）的面板口径：
 * - 只剩两页。检索配置页整页撤掉：召回条数、阈值、权重、重排都是「这一次检索」的事，
 *   建库时填了也不生效（后端只在请求没给参数时拿库配置兜底），留在建库页只会误导用户；
 * - 音视频型不再有「媒体理解模型」这一位：整条媒体的描述改由视频理解 + 音频转文字两位
 *   分别产出（chatModelId 只剩存量透传，页面不给入口）；
 * - 解析配置页按需求 6 排成五行：①引擎与长度 ②分块策略及其动态项 ③预处理开关 ④模型
 *   ⑤增强开关。第五行的开关只在第四行配了对应模型时出现，开了也不给提示词输入框——
 *   提示词由后端内置（页面能改提示词等于把「同一篇文档两次解析结果不同」变成线上事故）。
 */
import { computed, reactive, ref, watch } from 'vue';

import {
  DeleteOutlined,
  HolderOutlined,
  PlusOutlined,
  QuestionCircleOutlined,
} from '@ant-design/icons-vue';
import draggable from 'vuedraggable';
import {
  Button,
  Col,
  Form,
  FormItem,
  Input,
  InputNumber,
  message,
  Modal,
  Radio,
  RadioGroup,
  Row,
  Select,
  Slider,
  Space,
  Switch,
  TabPane,
  Tabs,
  Tag,
  Textarea,
  Tooltip,
} from 'ant-design-vue';

import {
  CHUNK_SINGLE_STRATEGIES,
  CHUNK_STRATEGIES_ALL,
  CHUNK_STRATEGY_LABELS,
  CHUNK_STRATEGY_LEGACY,
  CreateKb,
  fetchAudioModels,
  fetchEmbedModels,
  fetchExtractModels,
  fetchImageModels,
  fetchOcrModels,
  fetchVideoModels,
  GetKbDetail,
  GetRuntimeConfig,
  KB_TYPE_AUDIO_VIDEO,
  KB_TYPE_DOC,
  KB_TYPE_IMAGE,
  KB_TYPE_LABELS,
  KB_TYPES_ALL,
  PARSE_ENGINE_LABELS,
  PARSE_ENGINES_ALL,
  RAG_VECTOR_DIM,
  UpdateKb,
} from './api';

const props = defineProps<{
  /** 新建时预选类型（编辑时以库实际类型为准并锁定） */
  defaultKbType?: KbType;
  /** 有值 = 编辑；无值 = 新建 */
  editId?: null | number;
  open: boolean;
}>();

const emit = defineEmits<{
  (e: 'update:open', v: boolean): void;
  (e: 'success'): void;
}>();

const isEdit = computed(() => !!props.editId);
const submitting = ref(false);

// ---------- 下拉数据源 ----------
const embedOptions = ref<Array<{ label: string; value: number }>>([]);
const extractOptions = ref<Array<{ label: string; value: number }>>([]);
const imageOptions = ref<Array<{ label: string; value: number }>>([]);
/** OCR 模型：与图片理解二选一（两个都配时后端优先用图片理解） */
const ocrOptions = ref<Array<{ label: string; value: number }>>([]);
/** 音频转文字 / 视频理解：值存 parse_config，不占库表列 */
const audioOptions = ref<Array<{ label: string; value: number }>>([]);
const videoOptions = ref<Array<{ label: string; value: number }>>([]);
const runtime = ref<null | RuntimeConfig>(null);

/**
 * 向量维度：只读展示，表单里没有它的输入框（提交体 KbSaveReq 也不带维度字段）。
 * 取值优先级：编辑态用这条库自己的 embeddingDim，新建态用 /runtime-config.vectorDim，
 * 两者都没回来才落到 RAG_VECTOR_DIM，保证这一行永远显示得出数字。
 */
const lockedDim = ref(0);
const vectorDim = computed(
  () => lockedDim.value || runtime.value?.vectorDim || RAG_VECTOR_DIM,
);

// ---------- 表单模型 ----------
const form = reactive<KbSaveReq>({
  kbType: KB_TYPE_DOC,
  name: '',
  description: '',
  // 建库页可见的三个模型选择初值用 undefined：Select 拿到 0 会把「0」当成已选中
  // 的字面量渲染进框里（0 匹配不到任何 option），只有 undefined 才显示 placeholder。
  embedModelId: undefined,
  // 重排、对话这两栏已从建库页撤掉：值只从详情原样带回来，避免保存一次就把存量模型清零
  rerankModelId: 0,
  chatModelId: 0,
  extractModelId: undefined,
  imageModelId: undefined,
  parserEngine: 'native',
  parseConfig: {},
  chunkConfig: {},
  enableGraph: false,
});
const activeTab = ref('basic');

// ---------- 图谱自定义实体范围 ----------
// 与后端 RC.KG_ENTITY_TYPES 末项同值：开自定义时先塞一行「其他」，用户可删可改可加。
const KG_ENTITY_OTHER = '其他';
const ENTITY_TYPE_MAX = 30;
const customEntityEnabled = ref(false);
const entityTypes = ref<KgEntityTypeItem[]>([]);

function addEntityTypeRow() {
  if (entityTypes.value.length >= ENTITY_TYPE_MAX) return;
  entityTypes.value.push({ name: '', description: '' });
}
function removeEntityTypeRow(idx: number) {
  entityTypes.value.splice(idx, 1);
}
// 打开开关时自动补一行「其他」（已有内容则不覆盖），与需求「自动增加一个其他类型」一致。
watch(customEntityEnabled, (on) => {
  if (on && entityTypes.value.length === 0) {
    entityTypes.value = [{ name: KG_ENTITY_OTHER, description: '' }];
  }
});

// 分块策略相关：把 chunkConfig 摊出来好绑定
const chunkStrategy = computed<string>({
  get: () => form.chunkConfig?.strategy || 'fixed',
  set: (v) => (ensureChunk().strategy = v),
});
function ensureChunk(): Record<string, any> {
  if (!form.chunkConfig) form.chunkConfig = {};
  return form.chunkConfig;
}
function ensureParse(): Record<string, any> {
  if (!form.parseConfig) form.parseConfig = {};
  return form.parseConfig;
}
/** 只读地取解析配置（computed 里不能调 ensureParse，它会写 form） */
const parseCfg = computed<Record<string, any>>(() => form.parseConfig || {});

const isDoc = computed(() => form.kbType === KB_TYPE_DOC);
const isImage = computed(() => form.kbType === KB_TYPE_IMAGE);
const isAv = computed(() => form.kbType === KB_TYPE_AUDIO_VIDEO);

/** 图片侧「有没有可用的描述模型」：图片理解与 OCR 二选一，配了任一就算有 */
const hasImageDesc = computed(
  () =>
    Number(form.imageModelId) > 0 || Number(parseCfg.value.ocr_model_id) > 0,
);
const hasAudioModel = computed(() => Number(parseCfg.value.audio_model_id) > 0);
const hasVideoModel = computed(() => Number(parseCfg.value.video_model_id) > 0);

/**
 * 图片理解与 OCR 的互斥（需求 3）：选了一个，另一个就置灰不让选。
 *
 * 后端本来就是「两个都配时只走图片理解」，OCR 那份配置等于白填：置灰就是这条隐藏
 * 规则摆到页面上，不让用户以为自己配了两层保险。存量库可能两个都存着值，这时两边
 * 都不置灰 —— 已选的值清不掉就会卡死在禁用态，改用下面的提示引导用户清掉一个。
 */
const imageChosen = computed(() => Number(form.imageModelId) > 0);
const ocrChosen = computed(() => Number(parseCfg.value.ocr_model_id) > 0);
const imageDisabled = computed(() => ocrChosen.value && !imageChosen.value);
const ocrDisabled = computed(() => imageChosen.value && !ocrChosen.value);

/** 引擎可选项（据 runtime.engines 的 available 置灰，mineru 未部署时不可选） */
const engineSelectOptions = computed(() =>
  PARSE_ENGINES_ALL.map((e) => {
    const info = runtime.value?.engines?.[e];
    const disabled =
      (e === 'mineru' && runtime.value && !runtime.value.mineruConfigured) ||
      (info && info.available === false);
    return {
      disabled: !!disabled,
      label: `${PARSE_ENGINE_LABELS[e]}${disabled ? '（不可用）' : ''}`,
      value: e,
    };
  }),
);

/**
 * 各引擎真读得动的文档格式。
 *
 * 清单来自后端 /runtime-config.engineFormats，数据源是引擎类自己的 formats 声明：
 * 前端自己列一份，改一次支持面就会有一处不说实话（doc/ppt 就是这么从声明里被剔掉的）。
 * auto 不单列：它是「按文档复杂度在引擎间路由」的调度器，能吃的就是并集。
 */
const engineCoverage = computed(() =>
  ['native', 'mineru']
    .map((e) => ({
      engine: e,
      formats: runtime.value?.engineFormats?.[e] || [],
      label: PARSE_ENGINE_LABELS[e] || e,
    }))
    .filter((x) => x.formats.length > 0),
);

/** 媒体后缀清单（同样来自后端）：hint 里要把「这一开关管哪几类文件」说具体而不是举个例 */
function mediaExtText(kind: string) {
  return (runtime.value?.mediaExts?.[kind] || []).join('/');
}

/**
 * 分块策略的说明与适用场景（需求 6 第二行：每个策略都要写清「是什么」和「什么时候用」）。
 *
 * 这段文字只服务面板，后端不读它：策略的真实行为在 common_file_parser/chunkers 里，
 * 这里说错了不改变解析结果，但会让用户按错的预期配库。
 */
const STRATEGY_META: Record<string, { desc: string; scene: string }> = {
  delimiter: {
    desc: '按分隔符优先级（空行 → 换行 → 句号…）找断开点，再按目标长度合并。',
    scene: '有自然段落与句界的文章、手册；比固定长度更少把整句斩成两段。',
  },
  excel: {
    desc: '每一块都强制带上原始表头行。',
    scene:
      '表格数据（xls/xlsx/csv 专属）：离开表头谁也看不出那一列数字是什么。',
  },
  fixed: {
    desc: '按字符数硬切，相邻块之间保留一段重叠。',
    scene: '没有明显结构的纯文本、长段落；也是其它策略不适用时的兜底档。',
  },
  page: {
    desc: '一页一块，块与块不交叉。',
    scene: '幻灯片、每页自成一体的报告（PDF/PPT 专属）。',
  },
  regex: {
    desc: '按你写的正则表达式切，命中处就是块边界。',
    scene:
      '法条、合同这种「第X条」固定开头的文档，切出来每一条就是一个完整条款。',
  },
  semantic: {
    desc: '算相邻句子的向量相似度，在语义突变处断开（要多付一次向量调用）。',
    scene: '话题频繁切换的访谈记录、会议纪要。',
  },
  title: {
    desc: '按 1~3 级标题切，一块基本就是一节，配合「标题面包屑前缀」效果最好。',
    scene: '制度、教材、技术文档等有清晰标题层级的内容。',
  },
  composite: {
    desc: '按文件名/文件类型配多条规则（越靠前优先级越高），每行还能单独指定该子策略的分隔符 / 标题层级等参数。',
    scene:
      '一个库里混着不同格式、需要分而治之：PDF 按页、Word 按标题、Excel 带表头，一条策略盖不住整库。',
  },
};
const strategyMeta = computed(
  () => STRATEGY_META[chunkStrategy.value] ?? { desc: '', scene: '' },
);

/**
 * 开关的 ? 说明（需求 6：每个开关都要有个问号说干啥用的）。
 *
 * 写的是「关掉会怎样」而不是「本开关用于…」：这几个开关的真实代价都藏在关掉那一侧
 * （关掉不是报错而是搜不到），只写名字用户看不出少了什么。
 */
const PARSE_TIPS: Record<string, string> = {
  audio_understand:
    '文档内嵌的音频：关掉只把音频地址回填到正文原位（不丢音频），开了再调一次音频转文字模型把里面的话转成文字写在地址下面，检索才搜得到音频内容。按段付模型调用。内嵌音频只有 native 引擎能从 docx/pptx 包里取出字节。',
  enable_graph:
    '文档解析完成后自动抽取实体与关系建图谱，检索页那一路「知识图谱增强」才有数据可走。抽取是按篇烧大模型调用的，库很大时建议先只对需要的文档在文档列表手动构建。',
  image_understand:
    '文档内嵌的图片：关掉只把图片地址回填到正文原位（不丢图），开了再调一次图片理解（或 OCR）模型在地址下面补一段描述，检索才搜得到图里的内容。按张付模型调用。',
  keep_page_break:
    '在每页正文前插一个「第 N 页」标记块，切片里就带着页边界。选了「按页分块」不需要它；用其它策略又要求命中能回跳到具体页时才有用。默认关闭：标记会占掉单块长度。',
  media_desc_enhance:
    '关掉 = 一条媒体只付一次向量调用，切片正文只有文件名，关键词那一路只能按文件名命中；开了 = 再调模型生成综合描述，正文变成「文件名 + 描述」，向量也落在这段合成文本上，按文件名和内容都能搜到。',
  remove_header_footer:
    '删掉每页重复的页眉页脚（公司名、页码、密级水印）。不删的话每一块里都藏着同一串噪声，既占单块长度，又抬高这些词的文档频率，把真实内容挤下去。',
  remove_toc:
    '丢弃文档开头的目录页与目录条目。目录里的行全是正文里出现过的标题，留着会让同一句话在索引里出现两遍，BM25 会把目录当高频内容反复召回。',
  table_as_text:
    '表格渲染成 Markdown 文本块（保留 | 与表头分隔行）。关掉不会丢数据：退化成「列名: 值」逐行文本，但行与列的对齐关系没了，模型和人都难还原表格。除非下游明确吃不进 Markdown，建议保持开启。',
  title_path:
    '把「一级标题 › 二级标题」这段面包屑同时拼到送去向量化的文本与切片的展示正文前面。有用：切片只有几百字，脱离章节就不知道它在哪一节，「报销标准是多少」这类问题就召不回藏在「第三章 财务制度」下面的那一块，正文带上章节出处也更好人工定位。建议保持开启。',
  video_understand:
    '文档内嵌的视频：关掉只把视频地址回填到正文原位，开了再调一次视频理解模型给画面提一段描述。内嵌视频只有 native 引擎能取出字节，走 minerU 时没有可增强的对象。',
};

// 策略可选项（runtime 未回前用全集）
const strategySelectOptions = computed(() => {
  const list = runtime.value?.strategies?.length
    ? runtime.value.strategies
    : [...CHUNK_STRATEGIES_ALL];
  return list.map((s) => ({
    label: CHUNK_STRATEGY_LABELS[s] || s,
    value: s,
  }));
});

/** 分隔符标签编辑 */
const separatorValue = ref<string[]>([]);
function syncSeparators() {
  separatorValue.value = [...(ensureChunk().separators || [])];
}
function onSeparatorsChange(v: any) {
  ensureChunk().separators = v as string[];
}

/**
 * 自定义组合分块：行内编辑多条规则，越靠前优先级越高，可拖拽排序。
 * uid 只作前端拖拽的稳定 key，写回 chunkConfig.composite_rules 时剥掉，不进库。
 */
const COMPOSITE_MATCH_OPTIONS = [
  { label: '文件名模糊匹配', value: 'filename' },
  { label: '文件类型精确匹配', value: 'ext' },
];
const compositeRuleRows = ref<Array<Record<string, any>>>([]);
let compositeUid = 0;
const singleStrategyOptions = CHUNK_SINGLE_STRATEGIES.map((s) => ({
  label: CHUNK_STRATEGY_LABELS[s] || s,
  value: s,
}));
// 文件类型候选直接取后端下发的 doc 型可上传后缀，前端不另抄一份（改支持面不会漂移）
const extOptions = computed(() =>
  (runtime.value?.allowedExts?.doc || []).map((e: string) => ({
    label: e,
    value: e,
  })),
);
function addCompositeRule() {
  compositeRuleRows.value.push({
    uid: ++compositeUid,
    match: 'filename',
    value: '',
    strategy: 'delimiter',
    params: {},
  });
}
function removeCompositeRule(idx: number) {
  compositeRuleRows.value.splice(idx, 1);
}
function onCompositeMatchChange(rule: Record<string, any>) {
  rule.value = rule.match === 'ext' ? [] : '';
}
// 换子策略就清掉上一策略遗留的参数，避免把 title_level 之类的脏值带进delimiter行
function onCompositeStrategyChange(rule: Record<string, any>) {
  rule.params = {};
}
// 行编辑实时写回 chunkConfig.composite_rules（剥掉 uid），提交即带这份规则
watch(
  compositeRuleRows,
  (rows) => {
    ensureChunk().composite_rules = rows.map(({ uid: _uid, ...rest }) => rest);
  },
  { deep: true },
);
// 回显：库里存的 composite_rules → 前端带 uid 的行
function loadCompositeRules(stored: any) {
  compositeRuleRows.value = (Array.isArray(stored) ? stored : []).map(
    (r: any) => ({
      uid: ++compositeUid,
      match: r?.match === 'ext' ? 'ext' : 'filename',
      value: r?.match === 'ext' ? [...(r?.value || [])] : r?.value || '',
      strategy: r?.strategy || 'delimiter',
      params: { ...(r?.params || {}) },
    }),
  );
}

/**
 * 媒体模型的下拉把「未选」回显成空而不是 0：后端归一后的默认值是 0，
 * 直接丢给 Select 会在框里显示一个选不存在的选项 0，也清不掉。
 */
function blankMediaModels() {
  const p = ensureParse();
  for (const key of ['audio_model_id', 'video_model_id', 'ocr_model_id']) {
    p[key] = Number(p[key]) > 0 ? Number(p[key]) : undefined;
  }
}

/**
 * 按类型加载模型下拉；换类型时清掉不再适用的选择。
 * 向量模型在编辑态锁定，不重新拉也不会影响回显。
 *
 * 建库页需要理解的模型只有四组：图谱抽取、图片理解、OCR、音频转文字、视频理解；
 * 重排与对话模型已退出建库页（需求 5/8），不再拉列表。
 */
async function loadModelOptions(type: KbType) {
  const tasks: Promise<any>[] = [
    fetchEmbedModels(type).then((v) => (embedOptions.value = v)),
  ];
  extractOptions.value = [];
  imageOptions.value = [];
  ocrOptions.value = [];
  audioOptions.value = [];
  videoOptions.value = [];
  if (type === KB_TYPE_DOC) {
    tasks.push(fetchExtractModels().then((v) => (extractOptions.value = v)));
  }
  if (type === KB_TYPE_DOC || type === KB_TYPE_IMAGE) {
    tasks.push(
      fetchImageModels().then((v) => (imageOptions.value = v)),
      fetchOcrModels().then((v) => (ocrOptions.value = v)),
    );
  }
  if (type === KB_TYPE_DOC || type === KB_TYPE_AUDIO_VIDEO) {
    tasks.push(
      fetchAudioModels().then((v) => (audioOptions.value = v)),
      fetchVideoModels().then((v) => (videoOptions.value = v)),
    );
  }
  await Promise.all(tasks);
}

/**
 * 补齐分块配置里「模板直接点进去」的两个嵌套结构。
 *
 * 新建态由 runtime 的 chunkDefaults 带全，但编辑态是从库里原样摊开：存量库（以及
 * 早于 context_augment 上线的库）的 chunkConfig 里没这个键时，第一行的开关绑定会
 * 直接读 undefined.enabled 报错在白屏上，所以两条路径都过一遍这个兜底。
 */
function withChunkFallbacks() {
  const c = ensureChunk();
  if (!c.separators) c.separators = [];
  if (!Array.isArray(c.composite_rules)) c.composite_rules = [];
  if (!c.context_augment) {
    c.context_augment = { enabled: false, before: 120, after: 120 };
  }
  return c;
}

/** 用 runtime-config 的归一默认值填充一份完整配置（新建时调用） */
function applyDefaults() {
  const r = runtime.value;
  form.parseConfig = { ...r?.parseDefaults };
  form.chunkConfig = { ...r?.chunkDefaults };
  blankMediaModels();
  withChunkFallbacks();
  syncSeparators();
  compositeRuleRows.value = [];
}

async function initOnce() {
  try {
    runtime.value = await GetRuntimeConfig();
  } catch {
    runtime.value = null;
  }
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return;
    activeTab.value = 'basic';
    if (!runtime.value) await initOnce();
    if (props.editId) {
      const detail = await GetKbDetail(props.editId);
      Object.assign(form, {
        kbType: detail.kbType,
        name: detail.name,
        description: detail.description || '',
        embedModelId: detail.embedModelId,
        rerankModelId: detail.rerankModelId || 0,
        chatModelId: detail.chatModelId || 0,
        // 图谱/图片理解未配置（存量值 0）时回显成空，否则 Select 会显示选不存在的 0
        extractModelId: detail.extractModelId || undefined,
        imageModelId: detail.imageModelId || undefined,
        parserEngine: detail.parserEngine || 'native',
        parseConfig: { ...detail.parseConfig },
        chunkConfig: { ...detail.chunkConfig },
        enableGraph: !!detail.enableGraph,
      });
      // 存量库可能还存着已下线的「LangChain 递归分块」：回显成合并后的策略，与后端归一保持一致
      const legacyStrategy =
        CHUNK_STRATEGY_LEGACY[String(form.chunkConfig?.strategy || '')];
      if (legacyStrategy) form.chunkConfig!.strategy = legacyStrategy;
      // 同理，存量库的 parser_engine 可能还写着已下线的 docling：后端按 native 跑，
      // 这里也回显成 native，免得上拉下回来一个选不存在的选项
      if (!PARSE_ENGINES_ALL.includes(form.parserEngine as any)) {
        form.parserEngine = 'native';
      }
      blankMediaModels();
      withChunkFallbacks();
      loadCompositeRules(form.chunkConfig?.composite_rules);
      lockedDim.value = detail.embeddingDim || 0;
      await loadModelOptions(detail.kbType);
      syncSeparators();
      // 自定义实体范围回填：开了图谱且库里存了合法类型才勾上并填列表，否则回到默认
      const gc = detail.graphConfig || {};
      customEntityEnabled.value = !!gc.customEnabled && !!detail.enableGraph;
      entityTypes.value = customEntityEnabled.value
        ? (gc.entityTypes || []).map((t) => ({
            name: t.name || '',
            description: t.description || '',
          }))
        : [];
    } else {
      Object.assign(form, {
        kbType: props.defaultKbType || KB_TYPE_DOC,
        name: '',
        description: '',
        // 同 reactive 初值：可见的三个模型 Select 未选留 undefined，不显示字面量 0
        embedModelId: undefined,
        rerankModelId: 0,
        chatModelId: 0,
        extractModelId: undefined,
        imageModelId: undefined,
        parserEngine: 'native',
        enableGraph: false,
      });
      customEntityEnabled.value = false;
      entityTypes.value = [];
      lockedDim.value = 0;
      applyDefaults();
      await loadModelOptions(form.kbType);
    }
  },
);

/** 切换类型：重载模型、清掉跨类型残留选择、非文档型关掉图谱 */
watch(
  () => form.kbType,
  async (t) => {
    if (isEdit.value) return; // 编辑态类型锁定，理论不会触发
    // 跨类型清选择：可见的模型 Select 置 undefined（不是 0），避免切换类型后框里残留字面量 0
    form.embedModelId = undefined;
    form.rerankModelId = 0;
    form.chatModelId = 0;
    form.extractModelId = undefined;
    form.imageModelId = undefined;
    if (t !== KB_TYPE_DOC) form.enableGraph = false;
    // 非文档型没有图谱，自定义实体范围跟着关掉（只藏 UI 不清值会留下脏配置）
    if (t !== KB_TYPE_DOC) {
      customEntityEnabled.value = false;
      entityTypes.value = [];
    }
    const p = ensureParse();
    // 页面上一藏就看不见的开关必须同时置 false：只删 UI 不清值，用户上一次勾的增强
    // 会跟着类型切换静静存进库里，下次换回来一看「开关自己开着」
    if (t !== KB_TYPE_DOC) {
      p.image_understand = false;
      p.audio_understand = false;
      p.video_understand = false;
    }
    if (t === KB_TYPE_DOC) p.media_desc_enhance = false;
    await loadModelOptions(t);
  },
);

/**
 * 提交前把与当前类型无关的配置位抹掉（需求 4/6）。
 *
 * 不做这一步，一个图片库会带着 audio_model_id / keep_table_header 这些它用不着的键，
 * 排查时看不出到底哪个生效；开关同理，不显示就不该有值。
 */
function sanitizeForType() {
  const p = ensureParse();
  if (isDoc.value) {
    p.media_desc_enhance = false;
  } else {
    p.image_understand = false;
    p.audio_understand = false;
    p.video_understand = false;
    // 媒体型库不走的模型位直接清零（Select 清空给的是 undefined，归一后是 0）
    if (isImage.value) {
      p.audio_model_id = 0;
      p.video_model_id = 0;
    } else {
      p.ocr_model_id = 0;
      form.imageModelId = 0;
    }
  }
  blankMediaModels();
}

async function handleSubmit() {
  if (!form.name?.trim()) {
    activeTab.value = 'basic';
    message.warning('请输入知识库名称');
    return;
  }
  if (!form.description?.trim()) {
    activeTab.value = 'basic';
    message.warning('请输入知识库描述（智能体据此选择该知识库工具）');
    return;
  }
  if (!form.embedModelId) {
    activeTab.value = 'basic';
    message.warning('请选择向量模型');
    return;
  }
  if (isDoc.value && form.enableGraph && !form.extractModelId) {
    activeTab.value = 'basic';
    message.warning('开启知识图谱需要选择图谱抽取模型');
    return;
  }
  // 开了自定义实体范围：每行实体名必填（描述选填），且至少一个——后台按这份清单严格抽取，
  // 空名/零行会让提示词没有可选类型，落库时 normalize 也会回退系统默认，等于白开。
  if (isDoc.value && form.enableGraph && customEntityEnabled.value) {
    const rows = entityTypes.value.map((t) => (t.name || '').trim());
    if (rows.length === 0) {
      activeTab.value = 'basic';
      message.warning('开启自定义实体范围至少需要配置一个实体类型');
      return;
    }
    if (rows.some((n) => !n)) {
      activeTab.value = 'basic';
      message.warning('自定义实体类型的名称不能为空（描述可不填）');
      return;
    }
  }
  // 媒体库的解析模型必填（需求 5）：这类文件的「正文」就是它转写出来的东西——音频/视频
  // 缺对应模型时后端直接解析失败，图片缺模型则只剩文件名可检索，等于建了个搜不到的库
  if (isImage.value && !hasImageDesc.value) {
    activeTab.value = 'parse';
    message.warning('图片知识库必须选择解析模型：图片理解或 OCR 二选一');
    return;
  }
  if (isAv.value && !hasAudioModel.value) {
    activeTab.value = 'parse';
    message.warning(
      '音视频知识库必须选择音频转文字模型（音频文件靠它转成正文，缺了上传即解析失败）',
    );
    return;
  }
  if (isAv.value && !hasVideoModel.value) {
    activeTab.value = 'parse';
    message.warning(
      '音视频知识库必须选择视频理解模型（视频文件靠它描述成正文，缺了上传即解析失败）',
    );
    return;
  }
  // 开了增强却没选模型，解析层只会塞一句降级警告（不失败）：用户看到的仍是「已完成」，
  // 但正文里一段描述也没有——这一类「什么都没报错什么都没发生」在提交前就拦住
  if (isDoc.value && parseCfg.value.image_understand && !hasImageDesc.value) {
    activeTab.value = 'parse';
    message.warning(
      '开启图片解析增强需要选择图片理解模型或 OCR 模型（二选一）',
    );
    return;
  }
  if (isDoc.value && parseCfg.value.audio_understand && !hasAudioModel.value) {
    activeTab.value = 'parse';
    message.warning('开启音频解析增强需要选择音频转文字模型');
    return;
  }
  if (isDoc.value && parseCfg.value.video_understand && !hasVideoModel.value) {
    activeTab.value = 'parse';
    message.warning('开启视频解析增强需要选择视频理解模型');
    return;
  }
  if (
    !isDoc.value &&
    parseCfg.value.media_desc_enhance &&
    !(isImage.value
      ? hasImageDesc.value
      : hasAudioModel.value || hasVideoModel.value)
  ) {
    activeTab.value = 'parse';
    message.warning(
      isImage.value
        ? '开启多模态描述增强需要选择图片理解模型或 OCR 模型（二选一）'
        : '开启多模态描述增强需要选择视频理解模型或音频转文字模型（按库里的媒体至少选一个）',
    );
    return;
  }

  // 组合分块至少要一条有效规则，否则整库没有可命中的策略（后端会退回建议策略，形同没配）
  if (isDoc.value && chunkStrategy.value === 'composite') {
    const hasValidRule = compositeRuleRows.value.some((r) => {
      if (!r.strategy) return false;
      return r.match === 'ext'
        ? Array.isArray(r.value) && r.value.length > 0
        : String(r.value || '').trim() !== '';
    });
    if (!hasValidRule) {
      activeTab.value = 'parse';
      message.warning('自定义组合分块至少需要一条有效规则（匹配内容不能为空）');
      return;
    }
  }

  sanitizeForType();
  const payload: KbSaveReq = {
    kbType: form.kbType,
    name: form.name.trim(),
    description: form.description?.trim() || undefined,
    embedModelId: form.embedModelId,
    // 这两栏已从建库页撤掉：值按详情原样透传，编辑一次不该顺手清零
    rerankModelId: form.rerankModelId || 0,
    chatModelId: form.chatModelId || 0,
    // 检索配置不再在建库页给（需求 5）：不送这个键，后端直接用归一默认值落库
    parseConfig: ensureParse(),
  };
  // 图片理解模型是公用配置（与开关无关）：就算没开图片增强，往库里传一张 jpg
  // 仍靠它转写成正文，跟着开关清零会顺手抹掉一个还在用的选择
  if (isDoc.value || isImage.value) {
    payload.imageModelId = form.imageModelId || 0;
  }
  if (isDoc.value) {
    payload.parserEngine = form.parserEngine;
    payload.chunkConfig = ensureChunk();
    payload.chunkSize = Number(ensureChunk().chunk_size) || undefined;
    payload.chunkOverlap = Number(ensureChunk().chunk_overlap) || 0;
    payload.enableGraph = !!form.enableGraph;
    // 开关关掉就不存模型选择，免得上一个图谱抽取模型的配置挂在库里说不清
    payload.extractModelId = form.enableGraph ? form.extractModelId || 0 : 0;
    // 自定义实体范围只在「doc 型 + 开图谱 + 开了自定义」三者都成立时落内容，
    // 其余一律 customEnabled:false（后端 normalize 会据此回退系统默认）。
    if (form.enableGraph && customEntityEnabled.value) {
      const seen = new Set<string>();
      payload.graphConfig = {
        customEnabled: true,
        entityTypes: entityTypes.value
          .map((t) => ({
            name: (t.name || '').trim(),
            description: (t.description || '').trim(),
          }))
          .filter((t) => {
            if (!t.name || seen.has(t.name)) return false;
            seen.add(t.name);
            return true;
          })
          .slice(0, ENTITY_TYPE_MAX),
      };
    } else {
      payload.graphConfig = { customEnabled: false };
    }
  }

  submitting.value = true;
  try {
    if (isEdit.value && props.editId) {
      await UpdateKb(props.editId, payload);
      message.success('保存成功');
    } else {
      await CreateKb(payload);
      message.success('创建成功');
    }
    emit('update:open', false);
    emit('success');
  } catch (error: any) {
    message.error(error?.message || '保存失败');
  } finally {
    submitting.value = false;
  }
}
</script>

<template>
  <Modal
    :open="open"
    :confirm-loading="submitting"
    :width="1080"
    :title="isEdit ? '编辑知识库' : '新建知识库'"
    class="kb-form-modal"
    @update:open="emit('update:open', $event)"
    @ok="handleSubmit"
  >
    <Form layout="vertical" class="kb-form">
      <Tabs v-model:active-key="activeTab" class="form-tabs">
        <!-- ==================== 基础信息 ==================== -->
        <TabPane key="basic" tab="基础信息">
          <div class="tab-scroll">
            <section class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">基础资料</div>
                  <div class="section-description">
                    明确知识库内容与向量空间，帮助智能体准确选择该知识库
                  </div>
                </div>
              </div>

              <div class="basic-grid">
                <FormItem label="知识库类型" required class="span-2">
                  <RadioGroup
                    v-model:value="form.kbType"
                    :disabled="isEdit"
                    button-style="solid"
                    class="type-radio"
                  >
                    <Radio
                      v-for="t in KB_TYPES_ALL"
                      :key="t"
                      :value="t"
                      :disabled="isEdit && t !== form.kbType"
                    >
                      {{ KB_TYPE_LABELS[t] }}
                    </Radio>
                  </RadioGroup>
                  <span v-if="isEdit" class="inline-hint">创建后不可修改</span>
                </FormItem>

                <FormItem label="知识库名称" required>
                  <Input
                    v-model:value="form.name"
                    :maxlength="128"
                    placeholder="请输入知识库名称"
                  />
                </FormItem>

                <FormItem label="向量模型" required>
                  <Select
                    v-model:value="form.embedModelId"
                    :options="embedOptions"
                    :disabled="isEdit"
                    placeholder="选择向量模型"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                  <div class="hint">
                    {{ isDoc ? '支持文本或多模态向量' : '需选择多模态向量模型'
                    }}{{ isEdit ? '，创建后锁定' : '' }}
                  </div>
                </FormItem>

                <FormItem label="知识库描述" required class="span-2">
                  <Textarea
                    v-model:value="form.description"
                    :rows="2"
                    :maxlength="500"
                    show-count
                    placeholder="说明知识内容、适用范围和典型问题"
                  />
                </FormItem>

                <FormItem class="dimension-item">
                  <template #label>
                    向量维度
                    <Tooltip
                      title="向量维度在建库时写入 ES 索引并锁定，必须与向量模型一致；更换维度需要新建知识库。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <div class="dimension-value">
                    <strong>{{ vectorDim }}</strong>
                    <span>维</span>
                    <Tag>建库后锁定</Tag>
                  </div>
                </FormItem>
              </div>
            </section>

            <section v-if="isDoc" class="form-section graph-section">
              <div class="section-heading compact">
                <div>
                  <div class="section-title">
                    知识图谱
                    <Tooltip :title="PARSE_TIPS.enable_graph">
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </div>
                  <div class="section-description">
                    从文档中抽取实体与关系，为图谱增强检索提供数据
                  </div>
                </div>
                <Switch v-model:checked="form.enableGraph" />
              </div>

              <div v-if="form.enableGraph" class="graph-config">
                <FormItem label="图谱抽取模型" required>
                  <Select
                    v-model:value="form.extractModelId"
                    :options="extractOptions"
                    placeholder="选择抽取实体与关系的模型"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                </FormItem>

                <div class="entity-setting-head">
                  <span>
                    自定义实体范围
                    <Tooltip
                      title="开启后仅按下方类型抽取；关闭则使用系统默认类型。修改范围后需重新构建已有文档的图谱。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </span>
                  <Switch v-model:checked="customEntityEnabled" />
                </div>

                <div v-if="customEntityEnabled" class="entity-type-editor">
                  <div
                    v-for="(row, idx) in entityTypes"
                    :key="idx"
                    class="entity-type-row"
                  >
                    <Input
                      v-model:value="row.name"
                      :maxlength="50"
                      placeholder="实体名称（必填）"
                      class="entity-name-input"
                    />
                    <Input
                      v-model:value="row.description"
                      :maxlength="500"
                      placeholder="实体描述（选填）"
                    />
                    <Button
                      type="text"
                      danger
                      @click="removeEntityTypeRow(idx)"
                    >
                      删除
                    </Button>
                  </div>
                  <div class="entity-editor-footer">
                    <Button
                      size="small"
                      :disabled="entityTypes.length >= ENTITY_TYPE_MAX"
                      @click="addEntityTypeRow"
                    >
                      + 添加实体类型
                    </Button>
                    <span class="hint">最多 {{ ENTITY_TYPE_MAX }} 个</span>
                  </div>
                </div>
              </div>
            </section>
          </div>
        </TabPane>

        <!-- ==================== 解析配置 ==================== -->
        <TabPane key="parse" tab="解析配置">
          <div class="tab-scroll">
            <!-- 模块一：分块与解析参数（引擎、长度、分块策略及其动态项、组合分块规则） -->
            <section v-if="isDoc" class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">分块与解析参数</div>
                  <div class="section-description">
                    解析引擎、单块长度与分块策略；组合分块可按文件名 / 类型分派不同策略
                  </div>
                </div>
              </div>
            <Row :gutter="16">
              <Col :span="5">
                <FormItem label="解析引擎">
                  <Select
                    v-model:value="form.parserEngine"
                    :options="engineSelectOptions"
                  />
                </FormItem>
              </Col>
              <Col :span="5">
                <FormItem label="单分块最大长度">
                  <InputNumber
                    v-model:value="ensureChunk().chunk_size"
                    :min="50"
                    :max="runtime?.maxChunkChars || 20000"
                    style="width: 100%"
                  />
                </FormItem>
              </Col>
              <Col :span="4">
                <FormItem>
                  <template #label>
                    重叠长度
                    <Tooltip
                      title="相邻两块重复的字符数：上一块末尾这一段在下一块里再出现一次，避开一句话被切成两块后谁都搜不全。只对「固定长度 / 自定义分隔符」两种策略生效，取 0 就是不重叠。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <InputNumber
                    v-model:value="ensureChunk().chunk_overlap"
                    :min="0"
                    :max="runtime?.maxChunkChars || 20000"
                    style="width: 100%"
                  />
                </FormItem>
              </Col>
              <Col :span="10">
                <FormItem>
                  <template #label>
                    图片表格上下文填充
                    <Tooltip
                      title="图片块与表格块本身几乎没有可读文字（一张图就是一行地址、一张表就是一堆分隔符），单独拿去向量化基本搜不到。打开后按这里设的字数把它在正文里的前一段 / 后一段拼进向量文本（展示的正文不变），图与表就能跟着四周的「如下图所示…」「下表是…」被召回。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Space :size="6" align="center">
                    <Switch
                      v-model:checked="ensureChunk().context_augment.enabled"
                    />
                    <template v-if="ensureChunk().context_augment?.enabled">
                      <span class="mini-label">前</span>
                      <InputNumber
                        v-model:value="ensureChunk().context_augment.before"
                        :min="0"
                        style="width: 72px"
                      />
                      <span class="mini-label">后</span>
                      <InputNumber
                        v-model:value="ensureChunk().context_augment.after"
                        :min="0"
                        style="width: 72px"
                      />
                    </template>
                  </Space>
                </FormItem>
              </Col>
            </Row>

            <!-- 分块策略 + 策略的动态展示 -->
              <Row :gutter="16">
                <Col :span="6">
                  <FormItem label="分块策略">
                    <Select
                      v-model:value="chunkStrategy"
                      :options="strategySelectOptions"
                    />
                  </FormItem>
                </Col>
                <Col v-if="chunkStrategy === 'title'" :span="4">
                  <FormItem label="标题层级（1~3）">
                    <InputNumber
                      v-model:value="ensureChunk().title_level"
                      :min="1"
                      :max="3"
                      style="width: 100%"
                    />
                  </FormItem>
                </Col>
                <Col v-if="chunkStrategy === 'semantic'" :span="6">
                  <FormItem
                    label="语义相似度断开阈值"
                    tooltip="相邻两句的向量相似度低于这个值就在此断开；调低块更大、调高切得更碎"
                  >
                    <Slider
                      v-model:value="ensureChunk().semantic_threshold"
                      :max="1"
                      :min="0"
                      :step="0.05"
                    />
                  </FormItem>
                </Col>
                <Col v-if="chunkStrategy === 'regex'" :span="8">
                  <FormItem label="正则表达式">
                    <Input
                      v-model:value="ensureChunk().regex_pattern"
                      placeholder="例如：第[一二三四五六七八九十]+章"
                    />
                  </FormItem>
                </Col>
                <Col v-if="chunkStrategy === 'delimiter'" :span="10">
                  <FormItem label="分隔符列表（按优先级）">
                    <Select
                      v-model:value="separatorValue"
                      mode="tags"
                      placeholder="输入后回车添加分隔符"
                      style="width: 100%"
                      @change="onSeparatorsChange"
                    />
                  </FormItem>
                </Col>
                <Col v-if="chunkStrategy === 'excel'" :span="5">
                  <FormItem label="每块强制附带表头">
                    <Switch v-model:checked="ensureChunk().keep_table_header" />
                  </FormItem>
                </Col>
              </Row>
              <div class="strategy-meta">
                <span>{{ strategyMeta.desc }}</span>
                <span class="meta-scene">适合：{{ strategyMeta.scene }}</span>
              </div>

              <!-- 组合分块规则编辑器：选了「自定义组合分块」才出现，越靠前优先级越高 -->
              <div v-if="chunkStrategy === 'composite'" class="composite-editor">
                <div class="composite-head">
                  <span class="composite-col-drag"></span>
                  <span class="composite-priority">序</span>
                  <span class="composite-col-mode">匹配模式</span>
                  <span class="composite-col-val">匹配内容</span>
                  <span class="composite-col-str">分块策略</span>
                  <span class="composite-col-param">策略参数</span>
                  <span class="composite-col-op"></span>
                </div>
                <draggable
                  v-model="compositeRuleRows"
                  item-key="uid"
                  handle=".composite-drag"
                >
                  <template #item="{ element: rule, index }">
                    <div class="composite-row">
                      <HolderOutlined
                        class="composite-drag composite-col-drag"
                      />
                      <span class="composite-priority">{{ index + 1 }}</span>
                      <Select
                        v-model:value="rule.match"
                        :options="COMPOSITE_MATCH_OPTIONS"
                        class="composite-col-mode"
                        @change="onCompositeMatchChange(rule)"
                      />
                      <Input
                        v-if="rule.match === 'filename'"
                        v-model:value="rule.value"
                        placeholder="文件名包含的关键字"
                        class="composite-col-val"
                      />
                      <Select
                        v-else
                        v-model:value="rule.value"
                        mode="tags"
                        :options="extOptions"
                        placeholder="选择或直接输入扩展名，可多选"
                        class="composite-col-val"
                      />
                      <Select
                        v-model:value="rule.strategy"
                        :options="singleStrategyOptions"
                        class="composite-col-str"
                        @change="onCompositeStrategyChange(rule)"
                      />
                      <!-- 第四列：随所选子策略切换的参数；留空即沿用上方全局分块配置 -->
                      <div class="composite-col-param">
                        <Select
                          v-if="rule.strategy === 'delimiter'"
                          v-model:value="rule.params.separators"
                          mode="tags"
                          placeholder="分隔符，回车添加"
                          style="width: 100%"
                        />
                        <InputNumber
                          v-else-if="rule.strategy === 'title'"
                          v-model:value="rule.params.title_level"
                          :max="3"
                          :min="1"
                          placeholder="层级 1~3"
                          style="width: 100%"
                        />
                        <Input
                          v-else-if="rule.strategy === 'regex'"
                          v-model:value="rule.params.regex_pattern"
                          placeholder="切分正则，如 第.+章"
                        />
                        <InputNumber
                          v-else-if="rule.strategy === 'semantic'"
                          v-model:value="rule.params.semantic_threshold"
                          :max="1"
                          :min="0"
                          :step="0.05"
                          placeholder="阈值 0~1"
                          style="width: 100%"
                        />
                        <Select
                          v-else-if="rule.strategy === 'excel'"
                          v-model:value="rule.params.keep_table_header"
                          :options="[
                            { label: '附带表头', value: true },
                            { label: '不附带', value: false },
                          ]"
                          allow-clear
                          placeholder="表头"
                          style="width: 100%"
                        />
                        <span v-else class="composite-no-param">无需额外参数</span>
                      </div>
                      <Button
                        type="text"
                        danger
                        size="small"
                        class="composite-col-op"
                        @click="removeCompositeRule(index)"
                      >
                        <DeleteOutlined />
                      </Button>
                    </div>
                  </template>
                </draggable>
                <div class="composite-footer">
                  <Button size="small" type="dashed" @click="addCompositeRule">
                    <PlusOutlined /> 添加规则
                  </Button>
                  <span class="hint">
                    越靠上优先级越高；第四列留空即沿用上方全局分块配置，未命中任何规则按该类型建议策略切分。
                  </span>
                </div>
              </div>
            </section>

            <!-- 模块二：预处理开关，每一个都带 ? 说明 -->
            <section v-if="isDoc" class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">预处理</div>
                  <div class="section-description">
                    切分前清洗正文：去目录、去页眉页脚、表格转写、面包屑前缀
                  </div>
                </div>
              </div>
              <Row :gutter="12">
                <Col :span="5">
                  <FormItem>
                    <template #label>
                      标题面包屑前缀
                      <Tooltip :title="PARSE_TIPS.title_path">
                        <QuestionCircleOutlined class="help-icon" />
                      </Tooltip>
                    </template>
                    <Switch v-model:checked="ensureChunk().title_path" />
                  </FormItem>
                </Col>
                <Col :span="4">
                  <FormItem>
                    <template #label>
                      移除目录
                      <Tooltip :title="PARSE_TIPS.remove_toc">
                        <QuestionCircleOutlined class="help-icon" />
                      </Tooltip>
                    </template>
                    <Switch v-model:checked="ensureParse().remove_toc" />
                  </FormItem>
                </Col>
                <Col :span="4">
                  <FormItem>
                    <template #label>
                      移除页眉页脚
                      <Tooltip :title="PARSE_TIPS.remove_header_footer">
                        <QuestionCircleOutlined class="help-icon" />
                      </Tooltip>
                    </template>
                    <Switch
                      v-model:checked="ensureParse().remove_header_footer"
                    />
                  </FormItem>
                </Col>
                <Col :span="6">
                  <FormItem>
                    <template #label>
                      表格转 Markdown
                      <Tooltip :title="PARSE_TIPS.table_as_text">
                        <QuestionCircleOutlined class="help-icon" />
                      </Tooltip>
                    </template>
                    <Switch v-model:checked="ensureParse().table_as_text" />
                  </FormItem>
                </Col>
                <Col :span="5">
                  <FormItem>
                    <template #label>
                      保留分页标记
                      <Tooltip :title="PARSE_TIPS.keep_page_break">
                        <QuestionCircleOutlined class="help-icon" />
                      </Tooltip>
                    </template>
                    <Switch v-model:checked="ensureParse().keep_page_break" />
                  </FormItem>
                </Col>
              </Row>
            </section>

            <!-- 模块三：模型位（图片理解与 OCR 二选一、音频转文字、视频理解） -->
            <section class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">解析模型</div>
                  <div class="section-description">
                    图片 / OCR / 音频 / 视频的理解与转写模型，决定媒体内容能否被检索
                  </div>
                </div>
              </div>
              <Row :gutter="16">
              <Col v-if="isDoc || isImage" :span="6">
                <FormItem :required="isImage">
                  <template #label>
                    图片理解模型
                    <Tooltip
                      title="与 OCR 二选一（选了这个，OCR 那栏自动置灰）。它同时服务三件事：给文档内嵌图片提描述、给上传的图片文件转写成正文、给图片库的「多模态描述增强」生成综合描述。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Select
                    v-model:value="form.imageModelId"
                    :disabled="imageDisabled"
                    :options="imageOptions"
                    allow-clear
                    placeholder="图片理解（image_understand）"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                </FormItem>
              </Col>
              <Col v-if="isDoc || isImage" :span="6">
                <FormItem :required="isImage">
                  <template #label>
                    OCR 模型
                    <Tooltip
                      title="与图片理解二选一（选了这个，图片理解那栏自动置灰）：只把图里的文字读出来当描述，读不出图在讲什么。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Select
                    v-model:value="ensureParse().ocr_model_id"
                    :disabled="ocrDisabled"
                    :options="ocrOptions"
                    allow-clear
                    placeholder="OCR（与图片理解二选一）"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                </FormItem>
              </Col>
              <Col v-if="isDoc || isAv" :span="6">
                <FormItem :required="isAv">
                  <template #label>
                    音频转文字模型
                    <Tooltip
                      title="上传音频文件时把整条转写成正文，也是音视频库「多模态描述增强」里音频那一路的依赖项。没有它，音频只能按文件名搜到。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Select
                    v-model:value="ensureParse().audio_model_id"
                    :options="audioOptions"
                    allow-clear
                    placeholder="音频转文字（audio_to_text）"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                </FormItem>
              </Col>
              <Col v-if="isDoc || isAv" :span="6">
                <FormItem :required="isAv">
                  <template #label>
                    视频理解模型
                    <Tooltip
                      title="上传视频文件时把画面描述成正文，也是音视频库「多模态描述增强」里视频那一路的依赖项。没有它，视频只能按文件名搜到。"
                    >
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Select
                    v-model:value="ensureParse().video_model_id"
                    :options="videoOptions"
                    allow-clear
                    placeholder="视频理解（video_understand）"
                    show-search
                    :filter-option="(i: string, o: any) => o.label.includes(i)"
                  />
                </FormItem>
              </Col>
            </Row>
            <!-- 互斥的两种现状给一句人话：置灰是静默的，不解释会有人以为是模型不可用 -->
            <div
              v-if="(isDoc || isImage) && imageChosen && ocrChosen"
              class="hint"
            >
              这个库里图片理解和 OCR 都存着选择：实际只走图片理解，OCR
              那份不生效， 建议清空其中一个再保存。
            </div>
            <div
              v-else-if="(isDoc || isImage) && (imageDisabled || ocrDisabled)"
              class="hint"
            >
              图片理解与 OCR 只能二选一，已选{{
                imageChosen ? '图片理解' : 'OCR'
              }}，另一栏已置灰；要换成另一个，先把当前这栏清空。
            </div>
            <!-- 媒体库的必填口径（需求 5）：图片是二者择一，音视频是两个都要 -->
            <div v-if="isImage" class="hint">
              图片知识库这一位必填（图片理解或 OCR
              二选一）：图片文件的正文全靠它转写，没配就只能按文件名命中。
            </div>
            <div v-else-if="isAv" class="hint">
              音视频知识库两个都必填：音频靠转文字、视频靠画面理解，缺一个对应那一类文件
              就是上传即解析失败（而不是退化成只能按文件名搜）。
            </div>

            </section>

            <!-- 模块四：增强开关（按上一节配了什么模型条件显示；打开不给提示词输入框） -->
            <section class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">解析增强</div>
                  <div class="section-description">
                    在配了模型的前提下，为文档内嵌 / 上传的媒体补描述，让它按内容也能命中
                  </div>
                </div>
              </div>
              <Row :gutter="16">
              <Col v-if="isDoc && hasImageDesc" :span="6">
                <FormItem>
                  <template #label>
                    图片解析增强
                    <Tooltip :title="PARSE_TIPS.image_understand">
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Switch v-model:checked="ensureParse().image_understand" />
                </FormItem>
              </Col>
              <Col v-if="isDoc && hasAudioModel" :span="6">
                <FormItem>
                  <template #label>
                    音频解析增强
                    <Tooltip :title="PARSE_TIPS.audio_understand">
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Switch v-model:checked="ensureParse().audio_understand" />
                </FormItem>
              </Col>
              <Col v-if="isDoc && hasVideoModel" :span="6">
                <FormItem>
                  <template #label>
                    视频解析增强
                    <Tooltip :title="PARSE_TIPS.video_understand">
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Switch v-model:checked="ensureParse().video_understand" />
                </FormItem>
              </Col>
              <Col v-if="!isDoc" :span="6">
                <FormItem>
                  <template #label>
                    多模态描述增强
                    <Tooltip :title="PARSE_TIPS.media_desc_enhance">
                      <QuestionCircleOutlined class="help-icon" />
                    </Tooltip>
                  </template>
                  <Switch v-model:checked="ensureParse().media_desc_enhance" />
                </FormItem>
              </Col>
            </Row>
            <div
              v-if="isDoc && !hasImageDesc && !hasAudioModel && !hasVideoModel"
              class="hint"
            >
              上面配了对应的模型，这里才会出现相应开关：没有可调用的模型时不给开关，
              免得一勾看起来生效了实际什么也没变。描述提示词由后端内置，不开放配置。
            </div>
            <div v-else-if="!isDoc" class="hint">
              不论开关开闭，关键词那一路都能按文件名命中（媒体切片的正文里永远带着文件名）；
              开了才会再调一次模型把综合描述拼在文件名后面，向量也落在这段合成文本上。
              描述提示词由后端内置，不开放配置。可上传的后缀：图片
              {{ mediaExtText('image') || '—' }}、音频
              {{ mediaExtText('audio') || '—' }}、视频
              {{ mediaExtText('video') || '—' }}。
            </div>

            </section>

            <!-- 模块五：引擎能力边界收敛成一段可扫描的摘要，详细格式保留在同一节内 -->
            <section v-if="isDoc" class="form-section">
              <div class="section-heading">
                <div>
                  <div class="section-title">格式与能力边界</div>
                  <div class="section-description">
                    各解析引擎实际可读的文档格式，以及内嵌媒体的支持范围
                  </div>
                </div>
              </div>
              <div class="format-coverage">
                <span v-for="one in engineCoverage" :key="one.engine">
                  <b>{{ one.label }}</b>
                  {{ one.formats.join(' / ') || '无' }}
                </span>
              </div>
              <div class="hint capability-hint">
                内嵌音频 / 视频仅 native 支持提取；旧版 .doc / .ppt 请先转换为
                .docx / .pptx。auto 会按文档复杂度自动选择引擎。
              </div>
            </section>
          </div>
        </TabPane>
      </Tabs>
    </Form>
  </Modal>
</template>

<style scoped>
.tab-scroll {
  max-height: calc(100vh - 260px);
  padding: 2px 6px 8px 0;
  overflow-y: auto;
  scrollbar-width: thin;
}

.form-tabs :deep(.ant-tabs-nav) {
  margin-bottom: 16px;
}

.kb-form :deep(.ant-form-item) {
  margin-bottom: 14px;
}

.kb-form :deep(.ant-form-item-label) {
  padding-bottom: 5px;
}

.kb-form :deep(.ant-form-item-label > label) {
  font-size: 13px;
  font-weight: 500;
}

.basic-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  column-gap: 20px;
}

.span-2 {
  grid-column: span 2;
}

.form-section {
  padding: 18px 20px 6px;
  background: var(--component-background, #fff);
  border: 1px solid var(--app-ui-section-border, #c8ccd4);
  border-radius: 10px;
  box-shadow: var(--app-ui-section-shadow, 0 1px 2px rgb(15 23 42 / 6%));
}

.form-section + .form-section {
  margin-top: 14px;
}

.section-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  margin-bottom: 18px;
}

.section-heading.compact {
  align-items: center;
  margin-bottom: 0;
}

.section-title {
  font-size: 15px;
  font-weight: 600;
  line-height: 22px;
  color: var(--text-color, #1f2329);
}

.section-description {
  margin-top: 3px;
  font-size: 12px;
  line-height: 18px;
  color: var(--text-color-secondary, #8a8f99);
}

.type-radio {
  padding: 3px;
  background: var(--component-background-light, #f5f6f8);
  border-radius: 7px;
}

.inline-hint {
  margin-left: 12px;
  font-size: 12px;
  color: var(--text-color-secondary, #999);
}

.dimension-value {
  display: flex;
  gap: 6px;
  align-items: center;
  height: 32px;
}

.dimension-value strong {
  font-size: 20px;
  font-weight: 600;
  line-height: 1;
  color: var(--text-color, #1f2329);
}

.dimension-value > span {
  margin-right: 4px;
  font-size: 12px;
  color: var(--text-color-secondary, #888);
}

.graph-section {
  padding-bottom: 16px;
}

.graph-config {
  padding-top: 16px;
  margin-top: 14px;
  border-top: 1px dashed var(--border-color, #e5e7eb);
}

.entity-setting-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  font-size: 13px;
  background: var(--component-background-light, #f7f8fa);
  border-radius: 7px;
}

.group-title {
  padding-left: 10px;
  margin: 18px 0 12px;
  font-size: 14px;
  font-weight: 600;
  line-height: 20px;
  color: var(--text-color, #30343b);
  border-left: 3px solid hsl(var(--primary));
}

.hint {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-color-secondary, #8c8c8c);
}

.help-icon {
  margin-left: 4px;
  color: var(--text-color-secondary, #9aa0a6);
  cursor: help;
}

.mini-label {
  font-size: 12px;
  color: var(--text-color-secondary, #888);
}

.strategy-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 12px;
  padding: 8px 10px;
  margin: -2px 0 4px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-color-secondary, #777);
  background: var(--component-background-light, #f7f8fa);
  border-radius: 6px;
}

.strategy-meta .meta-scene {
  color: var(--text-color-secondary, #999);
}

.entity-type-editor {
  padding: 12px;
  margin-top: 10px;
  background: var(--component-background-light, #fafbfc);
  border: 1px solid var(--border-color, #edf0f2);
  border-radius: 8px;
}

.entity-type-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 8px;
}

.entity-name-input {
  flex: 0 0 180px;
}

.entity-editor-footer {
  display: flex;
  gap: 12px;
  align-items: center;
}

.entity-editor-footer .hint {
  margin-top: 0;
}

.format-coverage {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 20px;
  padding: 10px 12px;
  font-size: 12px;
  line-height: 1.7;
  background: var(--component-background-light, #f7f8fa);
  border-radius: 6px;
}

.format-coverage b {
  margin-right: 6px;
  font-weight: 500;
}

.capability-hint {
  margin-bottom: 4px;
}

.composite-editor {
  padding: 12px;
  margin: 4px 0 12px;
  background: var(--component-background-light, #fafbfc);
  border: 1px solid var(--border-color, #edf0f2);
  border-radius: 8px;
}

.composite-head,
.composite-row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.composite-head {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--text-color-secondary, #8c8c8c);
}

.composite-row {
  margin-bottom: 8px;
}

.composite-col-drag {
  flex: 0 0 18px;
  width: 18px;
}

.composite-col-mode {
  flex: 0 0 130px;
}

.composite-col-val {
  flex: 1 1 120px;
  min-width: 110px;
}

.composite-col-str {
  flex: 0 0 130px;
}

.composite-col-param {
  flex: 1 1 150px;
  min-width: 130px;
}

.composite-no-param {
  font-size: 12px;
  color: var(--text-color-secondary, #b0b4bb);
}

.composite-col-op {
  flex: 0 0 32px;
}

.composite-drag {
  color: var(--text-color-secondary, #b0b4bb);
  cursor: grab;
}

.composite-priority {
  flex: 0 0 18px;
  width: 18px;
  font-size: 12px;
  text-align: center;
  color: var(--text-color-secondary, #8c8c8c);
}

.composite-footer {
  display: flex;
  gap: 12px;
  align-items: center;
}

.composite-footer .hint {
  margin-top: 0;
}

@media (max-width: 760px) {
  .basic-grid {
    grid-template-columns: minmax(0, 1fr);
  }

  .span-2 {
    grid-column: span 1;
  }

  .form-section {
    padding-right: 14px;
    padding-left: 14px;
  }

  .entity-type-row {
    flex-wrap: wrap;
  }

  .entity-name-input {
    flex: 1 1 160px;
  }
}
</style>
