# -*- coding: utf-8 -*-
"""知识库（RAG）API Schema：请求入参与响应契约的唯一定义点。

命名口径（与前端 types.ts 对齐，SPEC §11）
------------------------------------------
- 代码内一律 snake_case：service 层直接 ``req.kb_type`` / ``row.doc_name`` 取值；
- HTTP 边界一律 camelCase：请求体靠 ``alias_generator`` 收 ``kbType``（同时
  ``populate_by_name`` 允许 ``kb_type`` 进来，便于脚本与内部服务互调）；
  响应统一走 ``dump()``，它把**字段名**转 camelCase。

``dump()`` 为什么不用 ``model_dump(by_alias=True)``
--------------------------------------------------
配置三件套（parse_config / chunk_config / retrieve_config）是**原样透传的 JSON**，
它们的键名与 rag_constant 里的默认值字典一一对齐（chunk_size、score_threshold…），
按 by_alias 递归会把这层契约改名，前端表单与后端常量就对不上了。
所以这里只转换模型字段名，普通 dict 的键保持不动——嵌套的 CamelModel 仍会递归转换。

字段可空性
----------
响应模型的可选字段一律给默认值，不强制必填：service 层从 ORM 行拼字典时
少传一个键应该只让页面少显示一项，而不是抛 ValidationError 把整个列表接口打挂。
"""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field

# ==================== 基类 ====================


def _to_camel(name: str) -> str:
    """snake_case → camelCase（首段小写，其余段首字母大写）。

    只按 ``_`` 拆分：``top_k`` → ``topK``、``created_by`` → ``createdBy``；
    已经是驼峰的键原样返回，避免出现 ``ChunkSize`` 这种首字母大写的怪名字。
    """
    parts = [p for p in str(name).split("_") if p]
    if not parts:
        return str(name)
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def _camelize_value(value: Any) -> Any:
    """递归转换嵌套模型；普通 dict 的键名保持原样（配置 JSON 的契约见模块头注释）。"""
    if isinstance(value, CamelModel):
        return value.dump()
    if isinstance(value, BaseModel):                      # 非 CamelModel 的嵌套模型兜底
        return {_to_camel(k): _camelize_value(v) for k, v in value.model_dump().items()}
    if isinstance(value, dict):
        return {k: _camelize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_camelize_value(v) for v in value]
    return value


class CamelModel(BaseModel):
    """出入参公共基类：入参收 camelCase，出参由 ``dump()`` 吐 camelCase。"""

    model_config = ConfigDict(
        alias_generator=_to_camel,        # 校验时接受前端字段名
        populate_by_name=True,            # 代码内仍可用 snake_case 关键字构造
        arbitrary_types_allowed=True,
        extra="ignore",                   # 前端多带的字段（表格选中态等）直接丢弃，不入库也不报错
    )

    def dump(self) -> dict[str, Any]:
        """→ 前端契约字典（字段名 camelCase，配置 JSON 的键原样保留）。"""
        return {_to_camel(key): _camelize_value(value) for key, value in self}


# ==================== 通用分页 ====================


class PageReq(CamelModel):
    """分页入参基类（与工作流模块同名同类，口径一致：current 从 1 开始）。"""

    current: int = Field(1, ge=1, description="当前页码")
    size: int = Field(10, ge=1, le=200, description="每页大小")


class IdsReq(CamelModel):
    """批量动作的通用入参（删除/重试都只给一组 id）。"""

    ids: list[int] = Field(default_factory=list, description="资源 id 列表")


# ==================== 知识库 ====================


class KbPageReq(PageReq):
    """知识库分页查询（POST /api/rag/knowledge-bases/page）。"""

    name: Optional[str] = Field(None, max_length=128, description="名称模糊匹配")
    description: Optional[str] = Field(None, max_length=500, description="描述模糊匹配")
    kb_type: Optional[str] = Field(None, description="doc/image/audio_video，空或 all=不做类型筛选")


class KbSaveReq(CamelModel):
    """新建/修改知识库的入参（同一个模型：修改时 kb_type 与向量模型必须与库里一致）。

    chunk_size / chunk_overlap / top_k / score_threshold 是**扁平快捷字段**：
    页面配置面板上它们是分块、检索分组里的项，后端把它们并进对应的 JSON 配置，
    扁平键与分组键同时给时以扁平键为准（用户刚改过的那一项）。
    """

    kb_type: str = Field("doc", description="知识库类型，创建后锁定")
    name: str = Field(..., min_length=1, max_length=128, description="知识库名称")
    # 描述必填：作为 harness agent 挂载知识库工具时的 description 依据，
    # 空描述会导致智能体不知道该库能回答什么问题，无法做工具选择。
    description: str = Field(..., min_length=1, max_length=500,
                             description="知识库描述（用于智能体工具选择，必填）")

    embed_model_id: int = Field(..., ge=1, description="向量模型 id（创建后锁定）")
    rerank_model_id: Optional[int] = Field(0, ge=0, description="重排模型 id，0=不启用（配置面板已撤，仅接口透传）")
    chat_model_id: Optional[int] = Field(0, ge=0,
                                         description="对话模型 id（存量字段：只做图谱抽取与图片理解的"
                                                     "兜底回退；媒体描述增强已改走 parse_config 里的模型位）")
    extract_model_id: Optional[int] = Field(
        0, ge=0, description="图谱实体抽取模型 id：doc 型且开图谱时必填，0=沿用 chat_model_id")
    image_model_id: Optional[int] = Field(
        0, ge=0, description="图片理解模型 id：doc 型且解析开关 image_understand 打开时必填")

    parser_engine: Optional[str] = Field(None, description="native/mineru/auto")
    parse_config: Optional[dict] = Field(None, description="预处理开关 + 引擎专有参数")
    chunk_config: Optional[dict] = Field(None, description="分块策略与参数")
    retrieve_config: Optional[dict] = Field(None, description="检索参数")

    chunk_size: Optional[int] = Field(None, ge=50, le=20000, description="单块目标长度")
    chunk_overlap: Optional[int] = Field(None, ge=0, le=20000, description="重叠长度")
    top_k: Optional[int] = Field(None, ge=1, le=100, description="召回条数")
    score_threshold: Optional[float] = Field(None, ge=0, le=1, description="相似度阈值")

    enable_graph: Optional[bool] = Field(None, description="知识图谱开关（仅 doc 型有意义，配置面板归到解析配置页）")
    # 知识图谱自定义实体范围（仅 doc 型且 enable_graph 时有意义）：
    #   {"customEnabled": true, "entityTypes": [{"name": 必填, "description": 选填}, ...]}。
    #   不传/customEnabled=false → 后端按系统默认 KG_ENTITY_TYPES 抽取；customEnabled=true 且给了
    #   合法类型名 → 抽取只按这些类型，越界实体直接丢弃（过滤兜底）。
    graph_config: Optional[dict] = Field(None, description="图谱自定义实体范围（实体类型名+描述）")
    metadata: Optional[dict] = Field(None, description="扩展元数据，前端透传")


class KnowledgeBaseResp(CamelModel):
    """知识库行（列表与详情共用；配置三份 JSON 均为归一后的完整形态）。

    tenant_id / collection_name 是历史契约字段：ES 单索引 + org_id 组织隔离的口径下
    它们恒定为 rag_constant.RAG_CHUNK_INDEX 与库的 org_id，保留是为了不打挂既有前端。
    """

    id: int
    name: str
    description: Optional[str] = None
    kb_type: str
    kb_type_label: Optional[str] = None
    tenant_id: int = 0
    collection_name: Optional[str] = None
    embed_model_id: int = 0
    embed_model_name: Optional[str] = None
    embedding_dim: int = 0
    rerank_model_id: int = 0
    chat_model_id: int = 0
    extract_model_id: int = 0
    image_model_id: int = 0
    top_k: int = 5
    score_threshold: float = 0.0
    chunk_size: int = 0
    chunk_overlap: int = 0
    chunk_strategy: Optional[str] = None
    enable_graph: bool = False
    # 图谱自定义实体范围（归一后的完整形态；未自定义时为 {custom_enabled:0,...} 或空）
    graph_config: dict = Field(default_factory=dict)
    parser_engine: Optional[str] = None
    parse_config: dict = Field(default_factory=dict)
    chunk_config: dict = Field(default_factory=dict)
    retrieve_config: dict = Field(default_factory=dict)
    version: int = 1
    doc_count: int = 0
    chunk_count: int = 0
    metadata: Optional[dict] = None
    created_by: int = 0
    # 归属部门 id：列表页竖向栏要在行上显示「创建人 + 归属部门」，
    # attach_creator / attach_dept 按这两个键回填 creatorName / deptName（dump 后是驼峰）
    owner_dept_id: int = 0
    create_time: Optional[str] = None
    update_time: Optional[str] = None


# ==================== 文档 ====================


class DocPageReq(PageReq):
    """文档列表分页（POST /api/rag/knowledge-bases/{kb_id}/documents/page）。"""

    name: Optional[str] = Field(None, max_length=255, description="文档标题/原始文件名模糊匹配")
    status: Optional[str] = Field(None, description="解析状态，见 rag_constant.DOC_STATUS_ALL")
    graph_state: Optional[int] = Field(None, ge=0, le=3, description="图谱构建态 0/1/2/3")


class DocTitleReq(CamelModel):
    """改文档标题（列表页可改；只动展示名，不动原件与切片）。"""

    title: str = Field(..., min_length=1, max_length=255, description="文档标题")


class DocActionReq(CamelModel):
    """文档级异步动作（重试/构建向量/构建图谱）的公共入参。

    doc_ids 给多个即为批量；reparse=True 时构建向量会连解析一起重跑
    （默认只吃已有解析产物，改分块配置最常见的操作不必重解析几百页 PDF）。
    """

    doc_ids: list[int] = Field(default_factory=list, description="文档 id 列表（页面必须勾选）")
    reparse: bool = Field(False, description="构建向量时是否连解析一起重跑")


class BuildVectorReq(DocActionReq):
    """构建向量（页面按钮，原名「重新分块」）：先清掉这些文档的旧向量再重新向量化。

    分块配置缺省沿用知识库当前配置；doc_ids 必填——这个动作会重写整篇文档的索引，
    不给「不传=整库」的兜底，误点一次的代价是整库重跑。
    """

    chunk_config: Optional[dict] = Field(None, description="临时覆盖的分块配置")
    chunk_size: Optional[int] = Field(None, ge=50, le=20000)
    chunk_overlap: Optional[int] = Field(None, ge=0, le=20000)


class DocUrlItem(CamelModel):
    """单条文件 URL（URL 导入接口的一行）。

    url 必填、必须 http(s) 且带扩展名（与文件上传同口径：没扩展名判不出解析链路）；
    title / file_name 选填，缺省都从 URL 路径末段推导。
    长度上限对齐 tb_document.file_path 的 VARCHAR(500)，落库前不会超宽。
    """

    url: str = Field(..., min_length=1, max_length=500, description="文件的可访问 URL（http/https）")
    title: Optional[str] = Field(None, max_length=255, description="文档标题，缺省取 URL 文件名")
    file_name: Optional[str] = Field(None, max_length=255, description="展示用原始文件名，缺省取 URL 文件名")


class DocUrlSaveReq(CamelModel):
    """知识库新增知识（URL 模式）：不接受文件流，只接受文件 URL 集合。

    与文件上传同一个回执形状（逐项、不整批回滚）；后端只「校验 URL + 建行（file_path=URL、
    source_mode=url，不落存储）+ 入队（mode=url）」，解析时 worker 直接 GET URL 取字节。
    """

    urls: list[DocUrlItem] = Field(default_factory=list, description="文件 URL 集合")


class DocumentResp(CamelModel):
    """文档行（三类知识库共用；预览形态由 media_type 决定，SPEC §11.1-4）。"""

    id: int
    kb_id: int
    title: Optional[str] = None
    file_name: Optional[str] = None
    file_ext: Optional[str] = None
    file_size: int = 0
    # 原件来源模式 file/url（rag_constant.DOC_MODE_*）：url 模式前端「查看原文件」直接开
    # 后端透出的原始 URL（不签名），不必知道对象名。
    source_mode: str = Field("file", description="原件来源 file=上传落存储 / url=外部地址直接引用")
    content_type: Optional[str] = None
    media_type: Optional[str] = None
    parser_engine: Optional[str] = None
    parse_version: int = 0
    status: Optional[str] = None
    status_label: Optional[str] = None
    vectorized: bool = False
    graph_state: int = 0
    graph_state_label: Optional[str] = None
    chunk_count: int = 0
    page_count: int = 0
    media_duration: int = 0
    media_summary: Optional[str] = None
    media_url: Optional[str] = None
    task_id: Optional[str] = None
    error_msg: Optional[str] = None
    created_by: int = 0
    create_time: Optional[str] = None
    update_time: Optional[str] = None


class DocProgressResp(CamelModel):
    """一条文档的两条分段进度（Redis 两个进度键原样透出，页面轮询一口取全）。

    向量化与图谱各自一个 Redis key（rag_constant.progress_key 的 scope 维度），
    互不覆盖：文档正在向量化时也能同时看到图谱跑到第几段。
    stages / graphStages 是**按阶段数量切分的分段数组**，元素 {code,label,done}，
    前端据此把进度条画成 N 格并按 done 上色（已完成绿、未完成蓝），段数即格数。
    """

    doc_id: int
    # ---- 向量化进度 ----
    stage: str = Field("", description="当前阶段码，取值见 rag_constant.RAG_STAGES")
    stage_label: Optional[str] = None
    percent: int = Field(0, ge=0, le=100)
    total: int = 0
    done: int = 0
    message: Optional[str] = None
    stages: list[dict] = Field(default_factory=list, description="向量化分段进度数组")
    update_time: Optional[str] = None
    status: Optional[str] = None
    status_label: Optional[str] = None
    # ---- 图谱进度 ----
    graph_stage: str = Field("", description="图谱当前阶段码，取值见 rag_constant.RAG_GRAPH_STAGES")
    graph_stage_label: Optional[str] = None
    graph_percent: int = Field(0, ge=0, le=100)
    graph_total: int = 0
    graph_done: int = 0
    graph_message: Optional[str] = None
    graph_stages: list[dict] = Field(default_factory=list, description="图谱分段进度数组")
    graph_state: int = 0
    graph_state_label: Optional[str] = None


class UploadItemResp(CamelModel):
    """单个文件的上传结果（批量上传逐条回执，不整批回滚：成 10 个失败 2 个是常态）。"""

    file_name: str
    doc_id: int = 0
    task_id: Optional[str] = None
    status: Optional[str] = None
    message: Optional[str] = None


class UploadResp(CamelModel):
    """批量上传回执（页面上传弹窗与开放 API 共用）。"""

    kb_id: int
    accepted: int = 0
    rejected: int = 0
    items: list[UploadItemResp] = Field(default_factory=list)


# ==================== 切片 ====================


class ChunkPageReq(PageReq):
    """切片列表分页（POST /api/rag/documents/{doc_id}/chunks/page）。"""

    kb_id: Optional[int] = Field(None, description="冗余过滤，跨文档核对权限时用")
    chunk_type: Optional[str] = Field(None, description="text/image/audio_video")
    keyword: Optional[str] = Field(None, max_length=200, description="正文包含匹配")
    available: Optional[int] = Field(None, ge=0, le=1, description="0-人工停用 1-可用")


class ChunkUpdateReq(CamelModel):
    """编辑切片：正文与可用性开关。

    改正文只影响展示与 BM25，向量仍是旧文本的向量——所以后端会顺带把该切片标记为
    「未向量化」并投一次单片向量化，避免页面显示的内容与检索命中的语义长期不一致。
    """

    content: Optional[str] = Field(None, min_length=1, description="切片正文")
    available: Optional[int] = Field(None, ge=0, le=1, description="0-停用（检索排除）1-可用")


class ChunkResp(CamelModel):
    """切片行（分块正文的唯一存放处在 ES 的 content，本结构从 ES 文档直读拼装）。"""

    id: int
    kb_id: int
    doc_id: int
    chunk_index: int = 0
    chunk_type: str = "text"
    chunk_type_label: Optional[str] = None
    content: str = ""
    embed_text: Optional[str] = None
    title_path: Optional[str] = None
    sheet_name: Optional[str] = None
    page_num: int = 0
    block_id: Optional[str] = None
    media_url: Optional[str] = Field(
        None, description="本切片覆盖的全部媒体地址（ES 里存匿名可访问 URL，多个按换行分隔，可直接渲染）")
    media_type: Optional[str] = None
    token_count: int = 0
    available: bool = True
    vectorized: bool = False
    extra: Optional[dict] = None
    create_time: Optional[str] = None


# ==================== 检索 ====================


class RetrieveReq(CamelModel):
    """多模态检索入参（SPEC §11.2-5：按知识库类型自动切换召回逻辑）。

    三类检索共用一个口：
    - 文本 query：``query``；
    - 图搜图：``image_url``（或 ``image_base64`` 由前端先传存储得到 url，保持接口只吃句柄），
      此时 ``query`` 可留空；
    - 跨库检索：``kb_ids`` 为空则覆盖当前用户全部可用库，非空则与白名单取交集。
    单库参数（top_k/阈值/模式）默认取各知识库 retrieve_config，显式传了才覆盖。
    """

    kb_ids: Optional[list[int]] = Field(None, description="限定检索的知识库，空=全部可用库")
    query: Optional[str] = Field(None, max_length=2000, description="文本查询")
    image_url: Optional[str] = Field(None, description="图搜图的查询图片地址")
    chunk_type: Optional[str] = Field(None, description="只召回某一模态：text/image/audio_video")
    mode: Optional[str] = Field(None, description="VECTOR/KEYWORD/HYBRID，空=按库配置")
    top_k: Optional[int] = Field(None, ge=1, le=100, description="每个库的召回条数")
    score_threshold: Optional[float] = Field(None, ge=0, le=1, description="相似度阈值")
    rerank: Optional[bool] = Field(None, description="是否重排（没选重排模型时此项无效）")
    rerank_model_id: Optional[int] = Field(
        None, description="本次检索用哪个重排模型（需求 8：选了就重排，没选就不重排；"
                        "空=沿知识库自己的配置）")
    vector_weight: Optional[float] = Field(None, ge=0, le=1, description="混合检索里向量路权重")
    with_graph: bool = Field(False, description="是否开启知识图谱增强那一路召回（仅 doc 型生效）")
    chat_model_id: Optional[int] = Field(
        None, description="图谱增强的问句抽词模型 / 流式问答的对话模型；开图谱增强时必填")
    thinking: bool = Field(
        False, description="流式问答是否让对话模型开启深度思考（各家 enable_thinking/thinking 协议，"
                           "按本次请求动态选择）；只影响模型内部推理，回答仍只回正文、不外泄思维链")
    graph_depth: Optional[int] = Field(
        None, ge=1, le=4, description="图谱邻域从命中实体向外扩几跳（空=默认 2，上限 4）")
    graph_scale: Optional[int] = Field(
        None, ge=1, le=100, description="图谱实体/关系各一路的向量召回条数（空=默认 10，上限 100）")
    graph_source_chunks: bool = Field(
        False, description="图谱那一路是否顺命中实体反查原文切片、把它们当 GRAPH 行叠进结果集。"
                           "默认关：图谱只贡献精炼的实体+关系（进向量召回与问答的「图谱关系」段），"
                           "原文交给关键词+向量那一路——反查 chunk 会把上下文撑大、容易让模型失焦。")


class RetrieveHit(CamelModel):
    """单条命中（文档给正文、媒体给可播/可看句柄，页面按 chunk_type 渲染卡片）。"""

    kb_id: int
    kb_name: Optional[str] = None
    doc_id: int = 0
    doc_name: Optional[str] = None
    chunk_id: int = 0
    chunk_index: int = 0
    chunk_type: str = "text"
    content: str = ""
    score: float = 0.0
    vector_score: float = 0.0
    keyword_score: float = 0.0
    title_path: Optional[str] = None
    page_num: int = 0
    sheet_name: Optional[str] = None
    media_url: Optional[str] = Field(None, description="第一个媒体地址（兼容旧前端与单媒体卡片）")
    media_urls: list[str] = Field(
        default_factory=list, description="本条命中的全部媒体地址（匿名可访问，按正文原位置顺序）："
                                         "一条切片可以覆盖多张图，只给第一张其余就放不出来")
    media_duration: int = 0
    block_id: Optional[str] = None
    metadata: dict = Field(
        default_factory=dict,
        description="切片级扩展元数据（解析期落在索引 source 里的字段：文件后缀、文件大小、"
                    "媒体类型、页码区间、图片描述、分块器自定义 meta 等），供下游引用与溯源")
    recall: str = Field("CHUNK", description="这一条从哪一路来：CHUNK=关键词+向量，"
                                           "GRAPH=图谱增强叠加")
    graph_entity: Optional[str] = Field(None, description="图谱那一路把它带出来的实体名")
    graph_summary: Optional[str] = Field(
        None, description="图谱命中实体的一句话摘要（建图时模型写的实体画像；仅 GRAPH 行有）")
    graph_triples: list[str] = Field(
        default_factory=list,
        description="与该实体相关的三元组「头 -[关系]-> 尾」（仅 GRAPH 行附带，供模型直接引用关系）")


class RetrieveResp(CamelModel):
    """检索回执（took_ms 与 warnings 是排查召回质量的必需项，不是装饰）。"""

    query: Optional[str] = None
    mode: str = Field("HYBRID", description="本次生效模式；多库模式不一致时为 MIXED")
    total: int = 0
    took_ms: int = 0
    kb_ids: list[int] = Field(default_factory=list, description="实际参与检索的库")
    hits: list[RetrieveHit] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    graph: dict = Field(default_factory=dict,
                        description="withGraph=true 时的图谱那一路过程信息："
                                    "{entities, triples, terms, truncated, applied}")


# ==================== 知识图谱 ====================


class GraphQueryReq(CamelModel):
    """图谱可视化查询（SPEC §10.3：底层裸查，kb_id 白名单由上层算好后强制带上）。

    keyword 与 entity_type 是**叠加**关系（AND）：两个都填时，起点必须是「名字/别名
    命中关键词且类型相符」的实体；其中一个条件把起点筛空就是空图，不会拿另一个
    条件的结果冒充命中。doc_ids 与 keyword 都只用来定**起点**（中心实体），起点之外的
    邻域仍按知识库展开全部——把图硬卡在几篇文档里会让关系链断开，看上去像图谱没数据。
    entity_type 同样只筛起点：限定中心实体类型，不限制展开出来的邻居。
    """

    kb_ids: Optional[list[int]] = Field(None, description="空=全部可用 doc 型库")
    doc_ids: Optional[list[int]] = Field(None, description="限定文档，可看单文档子图")
    keyword: Optional[str] = Field(None, max_length=100, description="实体名模糊匹配/定位起点")
    entity_type: Optional[str] = Field(None, description="实体类型过滤，取值见 rag_constant.KG_ENTITY_TYPES")
    depth: int = Field(1, ge=1, le=4, description="从起点外扩几跳（上限 4，与子图逐跳天花板一致）")
    limit: int = Field(0, ge=0, le=1000, description="返回节点上限，0=用配置默认值")


class GraphBuildReq(CamelModel):
    """构建图谱入参（页面按钮「构建图谱」）：按文档触发，先清掉这些文档上一轮的图数据。

    doc_ids 必填——「不传=整库」的兜底已经去掉：整库重抽等于按篇数烧一遍大模型调用，
    误点一次的代价比构建向量大得多。
    """

    doc_ids: list[int] = Field(default_factory=list, description="待构建文档（页面必须勾选）")
    force: bool = Field(True, description="已构建的文档是否重抽（先清旧子图再写，保证幂等）")
    resume: bool = Field(True, description="断点续抽：跳过上一轮已抽成功的批（关掉=从第一批重抽）")


class GraphNodeResp(CamelModel):
    """图谱节点（id 是 ``kb_id:类型:实体名`` 的稳定键，与 Neo4j 里的实体主键同一个拼法）。"""

    id: str = ""
    name: str = ""
    label: str = Field("Entity", description="节点标签：Entity/RagChunk/RagDocument（可视化只给实体）")
    entity_type: Optional[str] = None
    kb_id: int = 0
    summary: str = Field("", description="一句话实体画像（抽取时模型写的）")
    aliases: list[str] = Field(default_factory=list, description="别名（模型给出的同义写法）")
    weight: int = Field(0, description="出现频次，页面按它调节点大小")


class GraphEdgeResp(CamelModel):
    """图谱关系边。"""

    source: str = ""
    target: str = ""
    relation: str = Field("", description="边类型：RELATED_TO/MENTIONED_IN/EXTRACTED_FROM")
    name: Optional[str] = Field(None, description="RELATED_TO 上模型写出的具体关系描述")
    kb_id: int = 0
    doc_ids: list[int] = Field(default_factory=list, description="这条关系出自哪些文档（溯源用）")
    weight: int = 0


class GraphResp(CamelModel):
    """图谱子图回执。"""

    nodes: list[GraphNodeResp] = Field(default_factory=list)
    edges: list[GraphEdgeResp] = Field(default_factory=list)
    total_nodes: int = 0
    total_edges: int = 0
    truncated: bool = Field(False, description="命中数超过 limit，图被截断（页面提示用户缩小范围）")
    message: str = Field("", description="空图的原因（页面空态直接显示它）："
                                        "「筛子筛空」与「库里没图」是两件事，"
                                        "不给这句话用户只能猜哪个条件没生效")


# ==================== 知识评测（RAGAS） ====================


class EvalPairReq(CamelModel):
    """一个问答对（评测数据集的一行）：问题 + 参考答案（标准答案）。"""

    question: str = Field(..., min_length=1, max_length=2000, description="问题")
    reference: Optional[str] = Field(None, max_length=2000, description="参考答案（标准答案）")


class EvalRunCreateReq(CamelModel):
    """发起一次评测（POST /api/rag/eval/runs）。

    生成/裁判/相似度三个模型全部页自选（不依赖库自身 chat_model_id）：
    - generation_model_id：召回后拼 prompt 生成答案的对话模型（text_to_text）；
    - judge_model_id：RAGAS 裁判模型（text_to_text）；
    - embed_model_id：answer_relevancy 相似度向量模型。
    检索参数不传则取被评测库的 retrieve_config 默认。
    """

    kb_id: int = Field(..., ge=1, description="被评测的知识库")
    name: Optional[str] = Field(None, max_length=255, description="本次运行名称")
    generation_model_id: int = Field(..., ge=1, description="生成答案的对话模型 id")
    judge_model_id: int = Field(..., ge=1, description="RAGAS 裁判模型 id")
    embed_model_id: int = Field(..., ge=1, description="相似度向量模型 id")
    pairs: list[EvalPairReq] = Field(default_factory=list, description="问答对列表")
    top_k: Optional[int] = Field(None, ge=1, le=100, description="召回条数，空=库默认")
    score_threshold: Optional[float] = Field(None, ge=0, le=1, description="相似度阈值，空=库默认")
    retrieval_mode: Optional[str] = Field(None, description="VECTOR/KEYWORD/HYBRID，空=库默认")
    with_graph: Optional[bool] = Field(False, description="是否开启图谱增强召回（仅 doc 型）")
    graph_depth: Optional[int] = Field(
        None, ge=1, le=4, description="图谱增强邻域深度（空=默认 2，上限 4；仅 with_graph 开启时生效）")
    graph_scale: Optional[int] = Field(
        None, ge=1, le=100, description="图谱增强每一路的向量召回条数（空=默认 10，上限 100）")
    graph_source_chunks: Optional[bool] = Field(False, description="图谱一路是否回捞原文切片")


class EvalRunPageReq(PageReq):
    """评测运行历史分页（POST /api/rag/eval/page）：只看自己创建的（+ ADMIN 全见）。"""

    kb_id: Optional[int] = Field(None, ge=1, description="按知识库筛选")
    status: Optional[str] = Field(None, description="PENDING/RUNNING/DONE/FAILED")


class EvalItemResp(CamelModel):
    """逐问答对结果（指标为 None 表示该项失败）。"""

    item_id: int = 0
    run_id: int = 0
    question: str = ""
    reference: Optional[str] = None
    generated_answer: Optional[str] = None
    contexts: list = Field(default_factory=list, description="召回片段 [{content,score,recall,...}]")
    faithfulness: Optional[float] = None
    answer_relevancy: Optional[float] = None
    context_precision: Optional[float] = None
    context_recall: Optional[float] = None
    answer_correctness: Optional[float] = None
    took_recall_ms: int = 0
    took_generate_ms: int = 0
    took_score_ms: int = 0
    status: str = "PENDING"
    status_label: Optional[str] = None
    error: Optional[str] = None


class EvalRunResp(CamelModel):
    """评测运行回执（详情时带上 items 与逐指标均值，列表时 metric_avgs 可为空）。"""

    run_id: int = 0
    kb_id: int = 0
    kb_name: Optional[str] = None
    name: Optional[str] = None
    generation_model_id: int = 0
    judge_model_id: int = 0
    embed_model_id: int = 0
    top_k: int = 5
    score_threshold: float = 0.0
    retrieval_mode: Optional[str] = None
    with_graph: bool = False
    graph_depth: int = 2
    graph_scale: int = 10
    graph_source_chunks: bool = False
    total_pairs: int = 0
    done_pairs: int = 0
    status: str = "PENDING"
    status_label: Optional[str] = None
    total_latency_ms: int = 0
    error: Optional[str] = None
    created_by: int = 0
    create_time: Optional[str] = None
    update_time: Optional[str] = None
    # 五项指标均值（仅已完成的条项参与；无数据时为空 dict）
    metric_avgs: dict = Field(default_factory=dict)
    items: list[EvalItemResp] = Field(default_factory=list)


# ==================== 配置回显 ====================


class RuntimeConfigResp(CamelModel):
    """运行参数与能力探测（配置面板据此置灰不可选项，SPEC §11.1-3）。

    只回显非敏感的键：mineru 段只给 base_url 与是否已配置，api_key 绝不外泄。
    """

    engines: dict = Field(default_factory=dict, description="{engine: {available, reason}}")
    strategies: list[str] = Field(default_factory=list)
    parse_defaults: dict = Field(default_factory=dict)
    chunk_defaults: dict = Field(default_factory=dict)
    retrieve_defaults: dict = Field(default_factory=dict)
    vector_dim: int = 0
    max_chunk_chars: int = 0
    mineru_configured: bool = False
    es_index: Optional[str] = None
    embedding_batch_size: int = 0
    open_api_max_files: int = 0


# ==================== 知识订阅（对外暴露检索能力） ====================


class KbSubStrategyReq(CamelModel):
    """订阅的检索策略（固定策略时落库的参数集；与 RetrieveReq 同字段名）。

    只放「检索形态」相关参数，不含 kb_ids（开放范围单独存）也不含 query/image_url
    （那些是调用时才传的运行期参数）。
    """

    retrieval_mode: Optional[str] = Field(None, description="VECTOR/KEYWORD/HYBRID，空=库默认")
    top_k: Optional[int] = Field(None, ge=1, le=100, description="召回条数")
    score_threshold: Optional[float] = Field(None, ge=0, le=1, description="相似度阈值")
    vector_weight: Optional[float] = Field(None, ge=0, le=1, description="混合检索里向量路权重")
    rerank: Optional[bool] = Field(
        None, description="重排开关（开了必须同时选重排模型）。固定策略=强制启用；"
                          "自定义传参=只把 rerank 开放给调用方，默认不重排，agent 传 true 才启用")
    rerank_model_id: Optional[int] = Field(None, ge=0, description="重排模型 id，0=不启用")
    with_graph: Optional[bool] = Field(
        False, description="图谱增强开关（开了必须同时选对话模型，仅 doc 型生效）。"
                           "语义同 rerank：固定=强制启用，自定义=只开放给 agent、默认不走")
    graph_depth: Optional[int] = Field(None, ge=1, le=4, description="图谱邻域深度（默认 2，上限 4）")
    graph_scale: Optional[int] = Field(None, ge=1, le=100, description="图谱每路召回规模（默认 10，上限 100）")
    graph_source_chunks: Optional[bool] = Field(
        False, description="图谱一路是否回捞原文切片（语义同 with_graph：固定=按此值强制；"
                           "自定义传参=只开放给 agent、默认不反查，传 true 才回捞）")
    chat_model_id: Optional[int] = Field(None, ge=0, description="图谱抽词/问答的对话模型 id")


class KbSubSaveReq(CamelModel):
    """新建/修改知识订阅（同一个模型）。

    - kb_ids：开放的知识库范围（必须是订阅人 ACTION_USE 可见的库，创建/修改时校验）；
      kb_scope_mode=FIXED 时必填（这份就是调用侧可用的全部范围）；
      kb_scope_mode=DISCOVER 时可留空（调用时由 agent 在 owner 可见库内自选）；
    - kb_scope_mode：FIXED=指定知识库（调用侧只能在这批库里检）；DISCOVER=Agent 自选（不受 kb_ids 定死）；
    - expose_types：暴露方式子集，取值 REST / MCP（至少选一个）；
    - strategy_mode：FIXED=固定策略（策略全在订阅里）；CUSTOM=自定义传参（允许调用方覆盖）；
    - strategy：FIXED 时这份就是调用侧生效的参数；CUSTOM 时这些值只是「调用方没传时的默认」。
      其中 rerank / with_graph / graph_source_chunks 三颗能力开关完全同构，额外决定「这项能力
      开不开放给调用方」：只有一直开着才会对外暴露同名入参；但自定义传参下**默认不启用**，
      要 agent 显式传 true 才走那一路（没开的调用侧无权限现场打开，graph_source_chunks 也不例外，
      不再跟 with_graph 绑在一起）。
    """

    name: str = Field(..., min_length=1, max_length=128, description="订阅名称")
    description: Optional[str] = Field(None, max_length=500, description="备注")
    kb_ids: list[int] = Field(default_factory=list, description="开放的知识库 id 列表")
    kb_scope_mode: str = Field("FIXED", description="FIXED=指定知识库 / DISCOVER=Agent 自选范围")
    expose_types: list[str] = Field(default_factory=lambda: ["REST"],
                                   description="暴露方式 [REST,MCP]")
    strategy_mode: str = Field("FIXED", description="FIXED=固定策略 / CUSTOM=允许调用方传参")
    strategy: Optional[KbSubStrategyReq] = Field(None, description="检索策略")
    rate_limit: Optional[int] = Field(0, ge=0, le=100000, description="每分钟上限 0=不限")


class KbSubPageReq(PageReq):
    """订阅分页（只看自己创建的 + ADMIN 全见）。"""

    name: Optional[str] = Field(None, max_length=128, description="名称模糊匹配")
    status: Optional[str] = Field(None, description="ACTIVE/REVOKED")


class KbSubRetrieveReq(CamelModel):
    """REST/MCP 调用侧入参（机器通道，不走登录态）。

    - query / image_url：本次检索内容（至少给一个）；
    - strategy_mode=CUSTOM 时这些参数才允许覆盖订阅默认；FIXED 时忽略调用方传参。
      REST 的入参表不像 MCP 会按订阅画像裁 schema，始终是固定一套，所以调用方光看 body
      无从知道这条订阅锁没锁策略：回执里除 hits 外还带 effectiveMode（本轮生效的模式、
      三颗能力开关与真正用到的参数值），被忽略的入参逐条写进 warnings，不静默丢弃。
    sub_token 不走本模型：REST 从 header(X-Sub-Token) 取，MCP 从路径/查询内嵌 token 取。
    """

    query: Optional[str] = Field(None, max_length=2000,
                                 description="文本查询（与 imageUrl 至少给一个）")
    image_url: Optional[str] = Field(None, description="图搜图的查询图片地址（与 query 至少给一个）")
    top_k: Optional[int] = Field(
        None, ge=1, le=100,
        description="召回条数；仅「自定义传参」策略可用，「固定」策略下传了不生效")
    score_threshold: Optional[float] = Field(
        None, ge=0, le=1,
        description="相似度阈值 0-1；仅「自定义传参」策略可用，「固定」策略下传了不生效")
    retrieval_mode: Optional[str] = Field(
        None, description="检索模式 VECTOR/KEYWORD/HYBRID；仅「自定义传参」策略可用，"
                           "「固定」策略下传了不生效")
    vector_weight: Optional[float] = Field(
        None, ge=0, le=1,
        description="向量路权重 0-1（仅 HYBRID 下生效）；仅「自定义传参」策略可用，"
                    "「固定」策略下传了不生效")
    rerank: Optional[bool] = Field(
        None, description="本次要不要重排：必须显式传 true 才重排，不传/false 都不重排；"
                           "仅订阅配了重排模型且策略为「自定义传参」时可用，「固定」策略下传了不生效")
    kb_ids: Optional[list[int]] = Field(
        None, description="本次限定的库：FIXED 必须在订阅开放范围内；"
                          "DISCOVER 在 owner 可见库内自选（不传则搜全部授权域；越界部分会被剔除并进 warnings）")
    with_graph: Optional[bool] = Field(
        None, description="本次要不要走图谱增强：必须显式传 true 才走，不传/false 都不走；"
                           "仅订阅开了图谱增强且策略为「自定义传参」时可用，「固定」策略下传了不生效")
    graph_depth: Optional[int] = Field(
        None, ge=1, le=4, description="图谱邻域深度 1-4；仅订阅开了图谱增强且策略为「自定义传参」"
                                      "时可用，「固定」策略下传了不生效")
    graph_scale: Optional[int] = Field(
        None, ge=1, le=100, description="图谱每路召回规模 1-100；仅订阅开了图谱增强且策略为"
                                        "「自定义传参」时可用，「固定」策略下传了不生效")
    graph_source_chunks: Optional[bool] = Field(
        None, description="图谱命中是否回捞原文切片：必须显式传 true 才回捞，不传/false 都不回捞；"
                           "仅订阅同时开了图谱增强与反查原文且策略为「自定义传参」时可用，"
                           "「固定」策略下传了不生效（本次没走图谱时也无意义）")
    metadata_filters: Optional[list[dict]] = Field(
        None, description="元数据过滤；仅「自定义传参」策略可用，「固定」策略下传了不生效")


class KbSubResp(CamelModel):
    """订阅行（列表与详情共用；token 不脱敏，随时可查完整内容）。"""

    id: int = 0
    name: str = ""
    description: Optional[str] = None
    sub_token: str = ""
    kb_ids: list[int] = Field(default_factory=list)
    kb_scope_mode: str = "FIXED"
    expose_types: list[str] = Field(default_factory=list)
    strategy_mode: str = "FIXED"
    strategy: dict = Field(default_factory=dict)
    rate_limit: int = 0
    status: str = "ACTIVE"
    last_used_time: Optional[str] = None
    total_calls: int = 0
    created_by: int = 0
    create_time: Optional[str] = None
    update_time: Optional[str] = None
    # 开放库的名称冗余（列表展示不回连；调用时无需，仅供页面展示）
    kb_names: list[str] = Field(default_factory=list)
    # REST/MCP 调用地址示例（后端按当前请求 host 拼好，前端直接复制）
    rest_url: Optional[str] = None
    # REST 库发现端点（GET，拿有权知识库列表；与 MCP list_knowledge_bases 同款）
    rest_list_url: Optional[str] = None
    mcp_urls: dict = Field(default_factory=dict)


class KbSubCreateResp(CamelModel):
    """新建回执：把明文 token 与调用地址回给页面（仅创建时一次性展示入口）。"""

    id: int = 0
    sub_token: str = ""
    name: str = ""
    rest_url: Optional[str] = None
    mcp_urls: dict = Field(default_factory=dict)


class KbSubKbResp(CamelModel):
    """订阅发现接口回给调用方的单个知识库（名称 + 用途边界，供 agent 自行定检索范围）。

    这是 MCP tool / REST discovery 共用的形状：agent 先拿到「有权知识库列表」与每个库的
    用途描述，再在检索时自己传 kb_ids 指定本次范围，而不是被订阅配死。
    """

    kb_id: int = 0
    name: str = ""
    # 用途边界：知识库自己的 description（建库时必填，就是给 agent 选库用的语义锚点）
    description: Optional[str] = None
    kb_type: Optional[str] = None
    doc_count: int = 0
    graph_enabled: bool = False


__all__ = [
    "CamelModel", "PageReq", "IdsReq",
    "KbPageReq", "KbSaveReq", "KnowledgeBaseResp",
    "DocPageReq", "DocTitleReq", "DocActionReq", "BuildVectorReq",
    "DocumentResp", "DocProgressResp", "UploadItemResp", "UploadResp",
    "ChunkPageReq", "ChunkUpdateReq", "ChunkResp",
    "RetrieveReq", "RetrieveHit", "RetrieveResp",
    "GraphQueryReq", "GraphBuildReq", "GraphNodeResp", "GraphEdgeResp", "GraphResp",
    "EvalPairReq", "EvalRunCreateReq", "EvalRunPageReq", "EvalItemResp", "EvalRunResp",
    "RuntimeConfigResp",
    "KbSubStrategyReq", "KbSubSaveReq", "KbSubPageReq",
    "KbSubRetrieveReq", "KbSubResp", "KbSubCreateResp", "KbSubKbResp",
]
