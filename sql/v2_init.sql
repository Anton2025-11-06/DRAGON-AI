-- =====================================================================================
-- DRAGON-AI 数据库初始化（全新部署的唯一入口）
-- 版本：v2 ｜ 覆盖 28 张业务表 + 角色/管理员/部门/菜单/权限种子
--
-- 怎么执行：
--   mysql -h <host> -P 3306 -u <user> -p --default-character-set=utf8mb4 < sql/v2_init.sql
--   1) 整个文件必须用同一个连接跑完：PART 9 用 @会话变量 记菜单 id，换连接会丢。
--   2) 换库名只改 PART 0 的两处（建库 + USE）。
--   3) login / gateway / system / rag / workflow / harness 六个服务共用这一个库，一份文件建全。
--   4) 重复执行安全：建表 IF NOT EXISTS，种子全部 INSERT IGNORE（行已存在就不动，
--      不会把现场改过的口令、角色名、菜单排序冲回去）。
--   5) MySQL 5.7+ / 8.x。JSON 与 TEXT 列一律不写 DEFAULT NULL（5.7 会报 1101，
--      而可空本身就是它们的默认值）。
--
-- sql/ 下其它文件与本文件的关系（内容已全部并入本文件，它们只为存量库升级而保留）：
--   new_init_.sql                          用户/RBAC/审计/RAG/模型/模型对话/智能体资源 18 张表 + 菜单种子
--   workflow_schema.sql                    工作流 6 张表
--   approval_memory_columns.sql            执行表 submit_mode / awaiting_node_id / graph_hash，下线 breakpoints
--   execution_pause_generation_column.sql  执行表 pause_generation
--   workflow_nested_execution_columns.sql  执行表 parent_exec_id / parent_node_id 及其索引
--   model_adv_columns.sql                  模型表能力位与常用参数（supports_stream 等 5 列）
--   model_function_call_column.sql         模型表 supports_function_call
--   tool_timeout_column.sql                工具表 timeout，parameters_schema 扩为 TEXT
--   mcp_description.sql                    MCP 表 description
--   skill_zip_storage.sql                  技能表 zip_file_name / zip_storage_name
--   menu_agent_move.sql                    智能体菜单提升与改名（本文件按最终形态直接种）
--   init_nacos.yaml                        不是 SQL：Nacos 配置中心的初始化内容
--   v2_1_legacy_upgrade.sql                存量库（只跑过 sql/old 那一代）升级到本文件口径的
--                                          增量脚本：RAG 三表重建 + ACL 三表 + 部门组织树列 +
--                                          知识库权限点种子（带「有数据就不 DROP」闸门）
--   → 已经跑过老版本的存量库别指望本文件补列：CREATE TABLE IF NOT EXISTS 遇到老表会整条跳过，
--     缺的列不会补上，请按上表逐个执行对应的增量脚本。全新环境只用本文件。
--
-- 本文件不写的数据（各有归属，不是表结构）：
--   tb_model               模型登记带着各厂商 api_key，属环境密钥，部署后在「模型广场-模型列表」录入
--   tb_workflow_template   5 个内置模板由 workflow 服务首次请求时自动写入
--                          （WorkflowService.seed_builtin_templates），这里不重复种
--   会话 / 在线用户 / 限流 / 队列：落在 Redis 与 Nacos；向量与实体关系：落在 Elasticsearch 与
--   Neo4j（分层见 PART 2 开头）；原件与图片媒体：落在公共存储。MySQL 里没有这些对应的表
--   按钮权限点按后端 @has_permission 实际校验的清单生成；代码已不校验的历史权限点不再种
-- =====================================================================================

-- =====================================================================================
-- PART 0  建库（库名只在这两行出现）
-- =====================================================================================
CREATE DATABASE IF NOT EXISTS `ai3` DEFAULT CHARACTER SET utf8mb4;
USE `ai3`;

-- =====================================================================================
-- PART 1  用户 / RBAC / 审计（login、gateway、system 共用）
-- =====================================================================================

-- 1.1 用户表
CREATE TABLE IF NOT EXISTS `tb_user` (
    `user_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键ID',
    `username` VARCHAR(128) NOT NULL COMMENT '用户名',
    `password` VARCHAR(1000) NOT NULL COMMENT '密码（b32hex 编码存储）',
    `email` VARCHAR(128) DEFAULT NULL COMMENT '邮箱',
    `phone` VARCHAR(32) DEFAULT NULL COMMENT '手机号',
    `real_name` VARCHAR(64) DEFAULT NULL COMMENT '真实姓名',
    `dept_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '所属部门ID（数据权限组织单元，0表示未分配）',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '状态：0-禁用，1-启用',
    `is_deleted` TINYINT NOT NULL DEFAULT 0 COMMENT '是否删除：0-未删除，1-已删除',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`user_id`),
    UNIQUE KEY `uk_username` (`username`),
    KEY `idx_dept` (`dept_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户表';

-- 1.2 角色表
CREATE TABLE IF NOT EXISTS `tb_role` (
    `role_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `role_code` VARCHAR(64) NOT NULL COMMENT '角色编码',
    `role_name` VARCHAR(64) NOT NULL COMMENT '角色名称',
    `description` VARCHAR(255) DEFAULT NULL COMMENT '描述',
    `data_scope` TINYINT NOT NULL DEFAULT 4 COMMENT '数据权限：2-本部门及以下 3-本部门 4-仅本人（1-全部 已废弃，全系统范围只由 ADMIN 角色决定）',
    `is_builtin` TINYINT NOT NULL DEFAULT 0 COMMENT '内置角色保护：1-不可删除',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-禁用 1-启用',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`role_id`),
    UNIQUE KEY `uk_role_code` (`role_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='角色表';

-- 1.3 菜单/权限表（menu_type=3 且 perm 非空即按钮权限点）
CREATE TABLE IF NOT EXISTS `tb_menu` (
    `menu_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `parent_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '父级ID，0为根',
    `menu_name` VARCHAR(64) NOT NULL COMMENT '名称',
    `menu_type` TINYINT NOT NULL DEFAULT 2 COMMENT '1-目录 2-菜单 3-按钮权限',
    `path` VARCHAR(255) DEFAULT NULL COMMENT '前端路由',
    `component` VARCHAR(255) DEFAULT NULL COMMENT '前端组件',
    `perm` VARCHAR(128) DEFAULT NULL COMMENT '权限标识 system:user:add',
    `icon` VARCHAR(64) DEFAULT NULL,
    `sort` INT NOT NULL DEFAULT 0,
    `visible` TINYINT NOT NULL DEFAULT 1 COMMENT '是否显示：0-隐藏 1-显示',
    `status` TINYINT NOT NULL DEFAULT 1,
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`menu_id`),
    KEY `idx_parent` (`parent_id`),
    UNIQUE KEY `uk_parent_name` (`parent_id`, `menu_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='菜单/权限表';

-- 1.4 用户-角色关联表
CREATE TABLE IF NOT EXISTS `tb_user_role` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `user_id` BIGINT UNSIGNED NOT NULL,
    `role_id` BIGINT UNSIGNED NOT NULL,
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_user_role` (`user_id`, `role_id`),
    KEY `idx_user` (`user_id`),
    KEY `idx_role` (`role_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户角色关联表';

-- 1.5 角色-菜单关联表
CREATE TABLE IF NOT EXISTS `tb_role_menu` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `role_id` BIGINT UNSIGNED NOT NULL,
    `menu_id` BIGINT UNSIGNED NOT NULL,
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_role_menu` (`role_id`, `menu_id`),
    KEY `idx_role` (`role_id`),
    KEY `idx_menu` (`menu_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='角色菜单关联表';

-- 1.6 部门表（数据权限的基础组织单元；一棵树承载集团/子公司/部门三层，不再另立组织表）
CREATE TABLE IF NOT EXISTS `tb_dept` (
    `dept_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `parent_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '父部门ID，0为根',
    `dept_name` VARCHAR(64) NOT NULL COMMENT '部门名称',
    `node_type` TINYINT NOT NULL DEFAULT 1 COMMENT '节点性质：1-普通部门 2-法人组织（集团总部/子公司/板块）',
    `org_root_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '所属组织根dept_id（自己或最近的 node_type=2 祖先），建改部门时就地重算整棵子孙',
    `sort` INT NOT NULL DEFAULT 0,
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-禁用 1-启用',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`dept_id`),
    KEY `idx_parent` (`parent_id`),
    KEY `idx_org_root` (`org_root_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='部门表';

-- 1.7 用户组表（ACL 授权主体之一：跨部门/跨临时协作分组，与部门树正交）
CREATE TABLE IF NOT EXISTS `tb_user_group` (
    `group_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `group_name` VARCHAR(64) NOT NULL COMMENT '用户组名称',
    `description` VARCHAR(255) DEFAULT NULL COMMENT '描述',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`group_id`),
    -- 组名只在同一个创建人名下唯一：不同人可以建同名组（与 tb_orch_* 那类「个人名下命名」同思路）。
    -- 代码侧判重口径必须跟这里一致（同样不看 is_deleted），见 usergroup_service._name_taken
    UNIQUE KEY `uk_group_name` (`created_by`, `group_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户组表（ACL 授权主体）';

-- 1.8 用户组成员表（一行一个成员，一人可属多个组）
CREATE TABLE IF NOT EXISTS `tb_user_group_member` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `group_id` BIGINT UNSIGNED NOT NULL,
    `user_id` BIGINT UNSIGNED NOT NULL,
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_group_user` (`group_id`, `user_id`),
    KEY `idx_user` (`user_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户组成员表';

-- 1.9 资源实例 ACL 表（一行 = 一个授权主体对一个资源实例的一个动作）
--   只登记显式授权事实：「我创建的」「部门内的」是隐式规则，由归属列现算，不落库，
--   否则部门一变动就要刷全量授权行。只做加法（无 deny 行），收紧靠「不授权」。
--   不穿透：工作流被授权不等于它引用的知识库被授权，各资源只到各自的页面授权。
--   唯一例外（产品口径）：knowledge_base 上「库内文件」那一组的六个码（preview/content/chunk/
--   reparse/graph/doc_delete）对该库当前与以后的所有文档生效，文档侧判定在自身 ACL 判不过时
--   回看父库那一行（resource_guard.KB_FILE_TO_DOC）；库上的 edit/upload/delete/share/use 一律不兜。
CREATE TABLE IF NOT EXISTS `tb_resource_acl` (
    `acl_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `resource_code` VARCHAR(32) NOT NULL COMMENT '资源类型编码 knowledge_base/document/workflow/workflow_template/tool/skill/mcp',
    `resource_id` BIGINT UNSIGNED NOT NULL COMMENT '资源实例主键',
    `grantee_type` TINYINT NOT NULL COMMENT '授权主体：1-用户 2-角色 3-部门 4-用户组 5-全员',
    `grantee_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '主体ID，全员时为0',
    `dept_include_sub` TINYINT NOT NULL DEFAULT 0 COMMENT '仅部门授权：0-仅本部门 1-含下级部门',
    `action` VARCHAR(16) NOT NULL COMMENT '动作码，合法取值按资源类型各列一份（以 common/common_permission/resource_guard.py 的 RESOURCE_SPECS 为准，长度不得超 16）：workflow=view/use/edit/chat/copy/apikey/template/history/share/delete，workflow_template=view/use/copy/export/edit/delete/share，tool=view/use/test/edit/delete/share，skill=view/use/edit/rename/replace/export/delete/share（启停与编辑同码，不再有 toggle），mcp=view/use/test/tools/edit/delete/share，knowledge_base=view/edit/upload/delete/share/preview/content/chunk/reparse/graph/doc_delete/use/eval（后六个里除 use 都是「库内文件」组：在库上勾一次，对库内所有文档生效；content=查看解析后内容、doc_delete=删除知识，与库自己的 view/delete 分码是为了不让「删库」和「删库里一篇文档」共用一个勾选项；eval=知识评测，独立一组且不进 scope，同部门不自动放开、必须显式授权才能在「知识库-知识评测」页看到这个库），document=view/edit/preview/chunk/reparse/graph/delete/share',
    `expire_time` DATETIME DEFAULT NULL COMMENT '过期时间，NULL=永久（过期不定时清理，判定即失效）',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `create_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '授权人（需持有该资源的 share）',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`acl_id`),
    UNIQUE KEY `uk_acl_row` (`resource_code`, `resource_id`, `grantee_type`, `grantee_id`, `action`, `dept_include_sub`),
    KEY `idx_acl_target` (`resource_code`, `resource_id`),
    KEY `idx_acl_grantee` (`grantee_type`, `grantee_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='资源实例ACL表';

-- 1.10 系统操作日志表（审计，trace_id 串起一次全链路请求）
CREATE TABLE IF NOT EXISTS `tb_operate_log` (
    `log_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `trace_id` VARCHAR(64) NOT NULL COMMENT '链路追踪ID（一次请求全链路唯一）',
    `user_id` BIGINT UNSIGNED DEFAULT NULL COMMENT '操作人用户ID，未登录为空',
    `username` VARCHAR(128) DEFAULT NULL COMMENT '操作人用户名',
    `module` VARCHAR(64) DEFAULT NULL COMMENT '业务模块',
    `operation` VARCHAR(128) DEFAULT NULL COMMENT '操作描述',
    `method` VARCHAR(16) NOT NULL COMMENT '请求方法',
    `path` VARCHAR(255) NOT NULL COMMENT '请求路径(含参数)',
    `params` TEXT COMMENT '请求参数 JSON（敏感字段已脱敏）',
    `ip` VARCHAR(64) DEFAULT NULL COMMENT '客户端IP',
    `user_agent` VARCHAR(255) DEFAULT NULL COMMENT '客户端UA',
    `status` INT NOT NULL DEFAULT 200 COMMENT '响应状态码',
    `cost_ms` INT NOT NULL DEFAULT 0 COMMENT '耗时(毫秒)',
    `error_msg` VARCHAR(1000) DEFAULT NULL COMMENT '错误信息',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`log_id`),
    KEY `idx_trace` (`trace_id`),
    KEY `idx_user` (`user_id`),
    KEY `idx_time` (`create_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='系统操作日志表';

-- =====================================================================================
-- PART 2  知识库 RAG（service_rag + arq ragflow worker）
--   四家存储各存什么（口径来自 test/RAG知识库模块开发SPEC.md §12）：
--     MySQL（本 PART）  资产与配置：知识库、文档原件元数据与状态机、切片的完整正文
--     公共存储(OSS)     所有原件、文档内嵌图片、音视频媒体文件
--     Elasticsearch     向量 + 检索用元数据 + 媒体 URL（单索引 rag_knowledge_chunk，靠 kb_id 隔离）
--     Neo4j             实体与关系（只服务 kb_type=doc 且库级开关打开的知识库）
--   这三层存储**一律不做权限校验**：可访问的 kb_id 白名单由上层 RBAC + ACL 算好后强制下推
--   （见 common/common_permission/resource_guard.py），底层只按 kb_id filter 裸查。
-- =====================================================================================

-- 2.1 知识库表（三种类型共用一张表；kb_type 与向量模型一经创建永久锁定）
CREATE TABLE IF NOT EXISTS `tb_knowledge_base` (
    `kb_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `kb_name` VARCHAR(128) NOT NULL COMMENT '知识库名称',
    `description` VARCHAR(500) DEFAULT NULL COMMENT '描述',
    `kb_type` VARCHAR(16) NOT NULL DEFAULT 'doc' COMMENT '类型：doc-文档问答 image-图片搜索 audio_video-音视频搜索。创建后不可改——存储链路与向量空间按类型分叉',
    `org_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '组织隔离标识，随切片写入 ES、随实体写入 Neo4j。建库时取创建人的归属部门 id（无配置兜底：没有部门直接拒绝建库），创建后不可改',
    `embedding_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '向量模型 id（tb_model.id）。选定后永久锁定：换模型等于换向量空间，历史切片全部作废',
    `embedding_dim` INT NOT NULL DEFAULT 1024 COMMENT '向量维度，建库时按模型能力写入并锁定（三类知识库统一 1024、同一空间）',
    `rerank_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '重排序模型 id，0=不启用（建库页已不再提供该配置项，列保留兼容存量库）',
    `chat_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '媒体理解与摘要模型 id（audio_video 型必需）；doc 型已拆到 extract_model_id / image_model_id，本列仅作存量库回退',
    `extract_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '知识图谱实体抽取模型 id（仅 doc 型且 graph_enabled=1 时必填），0=沿用 chat_model_id',
    `image_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '图片理解模型 id（仅 doc 型且 parse_config.image_understand=true 时必填）',
    `parser_engine` VARCHAR(16) NOT NULL DEFAULT 'native' COMMENT '解析引擎：native/docling/mineru（仅 doc 型生效，image/audio_video 型不解析文档）',
    `parse_config` JSON COMMENT '解析与预处理配置 {remove_toc,remove_header_footer,image_understand} + 引擎专有参数，默认值见 rag_constant.PARSE_OPTION_DEFAULTS',
    `chunk_config` JSON COMMENT '分块配置 {strategy,chunk_size,chunk_overlap,delimiter,regex_pattern,max_chars,keep_table_header,context_augment,title_path}，默认值见 rag_constant.CHUNK_CONFIG_DEFAULTS',
    `retrieve_config` JSON COMMENT '检索配置 {top_k,score_threshold,vector_similarity_weight,rerank,keyword_boost}，默认值见 rag_constant.RETRIEVE_DEFAULTS',
    `graph_config` JSON COMMENT '知识图谱自定义实体范围 {customEnabled,entityTypes:[{name,description}]}；NULL/未开启=按 rag_constant.KG_ENTITY_TYPES 系统默认抽取（仅 doc 型且 graph_enabled=1 时生效）',
    `graph_enabled` TINYINT NOT NULL DEFAULT 0 COMMENT '知识图谱库级开关：仅 doc 型可开；开了会在解析完成后自动投递图谱抽取任务，也可在文档列表勾选文档手动点「构建图谱」重跑',
    `doc_count` INT NOT NULL DEFAULT 0 COMMENT '文档数（列表页展示，增删后由 service 重算）',
    `chunk_count` INT NOT NULL DEFAULT 0 COMMENT '切片数',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '保留列（启用/停用功能已取消，代码不再读写，默认恒为 1）',
    `owner_dept_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '归属部门 id，仅展示与统计用；数据权限范围按 created_by 反查部门现算（resource_guard.build_visible_cond）',
    `version` INT NOT NULL DEFAULT 1 COMMENT '配置版本号，每次修改 +1。解析任务带着它跑，避免「改到一半的配置」被写进切片',
    `metadata` JSON COMMENT '扩展元数据（前端透传，不参与解析与检索逻辑）',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID（ACL 归属人判定列）',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`kb_id`),
    KEY `idx_type` (`kb_type`, `is_deleted`),
    KEY `idx_owner` (`created_by`),
    KEY `idx_dept` (`owner_dept_id`),
    KEY `idx_name` (`kb_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='知识库表（doc/image/audio_video 三种类型共用）';

-- 2.2 知识库文档表（原件在公共存储，本表存元数据 + 状态机；进度在 Redis，见 rag_constant 第八节）
CREATE TABLE IF NOT EXISTS `tb_document` (
    `doc_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `kb_id` BIGINT UNSIGNED NOT NULL COMMENT '所属知识库（ES/Neo4j 的隔离维度，检索一律先过 kb_id 白名单）',
    `doc_name` VARCHAR(255) NOT NULL COMMENT '文档标题，列表页可改（接口 DTO 里叫 title）',
    `file_name` VARCHAR(255) DEFAULT NULL COMMENT '上传时的原始文件名',
    `file_path` VARCHAR(500) NOT NULL COMMENT '原件在公共存储中的 key（rag/raw/{kb_id}/{doc_id}.{ext}）；source_mode=url 时存文件本身的可访问 URL',
    `source_mode` VARCHAR(8) NOT NULL DEFAULT 'file' COMMENT '原件来源模式：file=上传落公共存储（file_path 是对象名，解析按对象名下载）；url=外部地址（file_path 存 URL，解析时直接 GET）。取值见 rag_constant.DOC_MODE_*',
    `file_ext` VARCHAR(16) DEFAULT NULL COMMENT '扩展名（小写、不含点），决定解析链路与分块默认策略',
    `file_size` BIGINT NOT NULL DEFAULT 0 COMMENT '字节数',
    `content_type` VARCHAR(128) DEFAULT NULL COMMENT 'MIME 类型（页面 contentType）',
    `media_type` VARCHAR(16) DEFAULT NULL COMMENT 'text/image/audio_video，与库 kb_type 同族，列表按类型决定预览形态',
    `parser_engine` VARCHAR(16) DEFAULT NULL COMMENT '本次实际使用的解析引擎（自动选择也回填结果，便于排查「为什么这份 PDF 解析成这样」）',
    `parse_version` INT NOT NULL DEFAULT 0 COMMENT '产出这份解析结果时知识库的 version；与库当前 version 不一致即代表「配置已改，需要重解析」',
    `sidecar_path` VARCHAR(500) DEFAULT NULL COMMENT '解析产物 blocks.jsonl 的存储 key（重跑分块不必重新解析，也供全文预览与溯源）',
    `status` VARCHAR(16) NOT NULL DEFAULT 'PENDING' COMMENT 'PENDING/PARSING/ANALYZING/PROCESSING/PROCESSED/FAILED，合法流转见 rag_constant.DOC_STATUS_TRANSITIONS',
    `vectorized` TINYINT NOT NULL DEFAULT 0 COMMENT '向量已写入 ES：0-否 1-是。与 status 分开记，重切分或清向量可单独回退这一位',
    `graph_state` TINYINT NOT NULL DEFAULT 0 COMMENT '图谱构建态：0-未构建 1-构建中 2-已构建 3-失败（仅 doc 型且库开图谱；接口 DTO 的 graphed = 本列等于 2）',
    `chunk_count` INT NOT NULL DEFAULT 0 COMMENT '切片数',
    `page_count` INT NOT NULL DEFAULT 0 COMMENT '页数（PDF/PPT），非分页文档为 0',
    `media_duration` INT NOT NULL DEFAULT 0 COMMENT '音视频时长（秒），其他类型为 0',
    `media_summary` MEDIUMTEXT COMMENT '音视频理解摘要（audio_video 型：这段摘要就是被检索命中的正文，不做抽帧与 ASR）',
    `task_id` VARCHAR(64) DEFAULT NULL COMMENT '最近一次 ARQ 任务号（进度轮询与取消用）',
    `error_msg` VARCHAR(1000) DEFAULT NULL COMMENT '失败原因（status=FAILED 时给到页面）',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID（ACL 归属人判定列）',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`doc_id`),
    KEY `idx_kb_status` (`kb_id`, `status`),
    KEY `idx_owner` (`created_by`),
    KEY `idx_task` (`task_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='知识库文档表（原件在公共存储，本表存元数据与状态机）';

-- 2.3 文档切片表（分块正文的唯一存放在 ES 的 content；本表只留元数据：chunk_id 前端契约、
--   media_url 清理依据、vectorized 断点位，content/embed_text 两列退役为空串占位）
--   本表是「可再生产物」：构建向量按 doc_id 整批物理替换，不做软删——留着旧行既不参与检索
--   又会让 uk_doc_chunk 撞车。文档删除时随 doc_id 一起清，ES 侧另走 delete_by_query。
CREATE TABLE IF NOT EXISTS `tb_document_chunk` (
    `chunk_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `kb_id` BIGINT UNSIGNED NOT NULL COMMENT '冗余存储：按库统计/清理不必回连文档表',
    `doc_id` BIGINT UNSIGNED NOT NULL,
    `chunk_index` INT NOT NULL DEFAULT 0 COMMENT '切片序号。与 kb_id/doc_id 拼成 ES 文档 _id：{kb_id}_{doc_id}_{chunk_index}，重跑幂等覆盖',
    `chunk_type` VARCHAR(16) NOT NULL DEFAULT 'text' COMMENT 'text/image/audio_video（ES 侧同值，多模态检索按类型过滤）',
    `content` MEDIUMTEXT NOT NULL COMMENT '已退役：正文唯一存放在 ES 的 content，本列恒空串（NOT NULL 占位）',
    `embed_text` MEDIUMTEXT COMMENT '已退役：送向量模型的文本只在解析进程内存里，本列恒空串',
    `title_path` VARCHAR(500) DEFAULT NULL COMMENT '标题层级面包屑（strategy=title 时的归属路径）',
    `sheet_name` VARCHAR(128) DEFAULT NULL COMMENT 'Excel 工作表名',
    `page_num` INT NOT NULL DEFAULT 0 COMMENT '起始页码，0=非分页文档',
    `block_id` VARCHAR(64) DEFAULT NULL COMMENT '来源解析块 id，可对回 sidecar 里的版面信息',
    `media_url` TEXT COMMENT '本切片覆盖的全部媒体在公共存储中的句柄（多个用换行分隔，单片上限 20 条；ES 只存这个串，不存二进制）。一个切片可以有多张图（按页分块的一页三张），只存第一条会让其余对象在清理链路里成为没人删的孤儿',
    `media_type` VARCHAR(32) DEFAULT NULL COMMENT '媒体 MIME 类型',
    `token_count` INT NOT NULL DEFAULT 0 COMMENT 'token 数（软预算与统计）',
    `available` TINYINT NOT NULL DEFAULT 1 COMMENT '0-人工停用（不删数据，检索直接排除）1-可用',
    `vectorized` TINYINT NOT NULL DEFAULT 0 COMMENT '本切片向量已写入 ES：0-否 1-是（批量重向量化的断点续跑依据）',
    `extra` JSON COMMENT '扩展（表头与行区间、图片位置框等，页面按需展开）',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID（继承所属文档的归属人）',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`chunk_id`),
    UNIQUE KEY `uk_doc_chunk` (`doc_id`, `chunk_index`),
    KEY `idx_kb` (`kb_id`),
    KEY `idx_kb_type` (`kb_id`, `chunk_type`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='文档切片表（切片元数据，分块正文只在 ES）';

-- 2.4 知识评测运行表（RAGAS）：一次评测的配置快照 + 状态 + 平均耗时
--   生成/裁判/相似度三个模型全部评测页自选（不依赖库表 chat_model_id）；检索参数落快照，
--   即使后续库配置变更也不影响历史回看。运行历史是个人资产（仅归属人 + ADMIN 可见）。
CREATE TABLE IF NOT EXISTS `tb_rag_eval_run` (
    `run_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `kb_id` BIGINT UNSIGNED NOT NULL COMMENT '被评测的知识库',
    `kb_name` VARCHAR(128) DEFAULT NULL COMMENT '知识库名称冗余（列表展示不回连）',
    `name` VARCHAR(255) DEFAULT NULL COMMENT '本次运行名称',
    `generation_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '生成答案的对话模型 id（text_to_text）',
    `judge_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'RAGAS 裁判模型 id（text_to_text）',
    `embed_model_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'answer_relevancy 相似度向量模型 id',
    `top_k` INT NOT NULL DEFAULT 5 COMMENT '检索参数快照 top_k',
    `score_threshold` FLOAT NOT NULL DEFAULT 0.2 COMMENT '检索参数快照 得分阈值',
    `retrieval_mode` VARCHAR(16) DEFAULT NULL COMMENT 'VECTOR/KEYWORD/HYBRID，NULL=库默认',
    `with_graph` TINYINT NOT NULL DEFAULT 0 COMMENT '是否开启图谱增强召回',
    `graph_depth` INT NOT NULL DEFAULT 2 COMMENT '图谱增强邻域深度（快照，1-3；仅 with_graph 开启时生效）',
    `graph_scale` INT NOT NULL DEFAULT 10 COMMENT '图谱增强每一路召回规模（快照，1-50）',
    `graph_source_chunks` INT NOT NULL DEFAULT 0 COMMENT '图谱一路回捞的原文规模（0=默认）',
    `total_pairs` INT NOT NULL DEFAULT 0 COMMENT '问答对总数',
    `done_pairs` INT NOT NULL DEFAULT 0 COMMENT '已完成条项数（逐对回填递增）',
    `status` VARCHAR(16) NOT NULL DEFAULT 'PENDING' COMMENT 'PENDING/RUNNING/DONE/FAILED',
    `total_latency_ms` INT NOT NULL DEFAULT 0 COMMENT '总耗时（worker 取到任务到收口的墙钟差，含召回+生成+打分）',
    `error` VARCHAR(1000) DEFAULT NULL COMMENT '整体失败原因',
    `is_deleted` TINYINT NOT NULL DEFAULT 0,
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID（运行历史归属判定列）',
    `owner_dept_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '归属部门',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`run_id`),
    KEY `idx_kb` (`kb_id`),
    KEY `idx_owner_status` (`created_by`, `status`),
    KEY `idx_create_time` (`create_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='知识评测运行表（RAGAS）';

-- 2.5 逐问答对评测结果表（RAGAS）：每一对问答的召回/生成/五项得分与三段耗时
--   指标列均可 NULL：NULL = 该项失败（某几个 ragas 指标拿不到分时不影响其余）。
CREATE TABLE IF NOT EXISTS `tb_rag_eval_item` (
    `item_id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `run_id` BIGINT UNSIGNED NOT NULL COMMENT '所属运行（tb_rag_eval_run.run_id）',
    `question` MEDIUMTEXT NOT NULL COMMENT '用户问题',
    `reference` MEDIUMTEXT COMMENT '参考答案（标准答案）',
    `generated_answer` MEDIUMTEXT COMMENT '本次召回后生成的答案',
    `contexts` JSON COMMENT '召回片段 [{content,score,recall,...}]（送 ragas 打分的资料）',
    `faithfulness` FLOAT DEFAULT NULL COMMENT '忠实度',
    `answer_relevancy` FLOAT DEFAULT NULL COMMENT '答案相关性',
    `context_precision` FLOAT DEFAULT NULL COMMENT '上下文精确率',
    `context_recall` FLOAT DEFAULT NULL COMMENT '上下文召回率',
    `answer_correctness` FLOAT DEFAULT NULL COMMENT '答案正确性',
    `took_recall_ms` INT NOT NULL DEFAULT 0 COMMENT '召回耗时',
    `took_generate_ms` INT NOT NULL DEFAULT 0 COMMENT '生成耗时',
    `took_score_ms` INT NOT NULL DEFAULT 0 COMMENT '打分耗时',
    `status` VARCHAR(16) NOT NULL DEFAULT 'PENDING' COMMENT 'PENDING/DONE/FAILED',
    `error` VARCHAR(1000) DEFAULT NULL COMMENT '本项失败原因',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`item_id`),
    KEY `idx_run` (`run_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='逐问答对评测结果表（RAGAS）';

-- 2.6 知识订阅表：把「某 owner 的知识库检索能力」对外暴露成 REST/MCP 的配置
--   token 不过期（对齐需求），只靠 status(ACTIVE/REVOKED) 收放；仿 tb_workflow_api_key 的
--   Redis 同步鉴权口径（增删改写 kb_subscription_config，网关读取鉴权 + QPS 限流）。
--   kb_ids/strategy 是订阅快照：调用侧把 authorized_kb_ids 卡在 kb_ids 内、用 created_by
--   实时 load_login_user 跑 owner ACL（作者撤授权/删库订阅自动失效）。
CREATE TABLE IF NOT EXISTS `tb_kb_subscription` (
    `id`             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `name`           VARCHAR(128) NOT NULL COMMENT '订阅名称',
    `sub_token`      VARCHAR(64)  NOT NULL COMMENT '对外调用 token（kb_ 前缀，不过期）',
    `kb_ids`         JSON         COMMENT '开放的知识库 id 列表 [kb_id,...]',
    `kb_scope_mode`  VARCHAR(16)  NOT NULL DEFAULT 'FIXED' COMMENT 'FIXED=定死开放范围(限 kb_ids) / DISCOVER=agent 自选(owner 可见库)',
    `expose_types`   JSON         COMMENT '暴露方式 [REST,MCP]',
    `strategy_mode`  VARCHAR(16)  NOT NULL DEFAULT 'FIXED' COMMENT 'FIXED=固定策略 CUSTOM=允许调用方传参',
    `strategy`       JSON         COMMENT '检索策略参数快照 {retrievalMode,topK,scoreThreshold,withGraph,...}',
    `rate_limit`     INT          NOT NULL DEFAULT 0 COMMENT '每分钟调用上限 0=不限',
    `status`         VARCHAR(16)  NOT NULL DEFAULT 'ACTIVE' COMMENT 'ACTIVE/REVOKED',
    `description`    VARCHAR(500) DEFAULT NULL COMMENT '备注',
    `last_used_time` DATETIME     DEFAULT NULL COMMENT '最近使用时间',
    `total_calls`    INT          NOT NULL DEFAULT 0 COMMENT '累计调用次数',
    `is_deleted`     TINYINT      NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
    `created_by`     BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID（ACL 归属人 + 调用 owner）',
    `owner_dept_id`  BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '归属部门',
    `create_time`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by`      BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人',
    `update_time`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_kb_sub_token` (`sub_token`),
    KEY `idx_kb_sub_owner` (`created_by`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='知识订阅表（对外暴露检索能力）';



-- =====================================================================================
-- PART 3  模型广场（service_system）
-- =====================================================================================

-- 3.1 模型表（登记只需 base_url + provider + category，端点由 common_model 各类型子类自拼；
--     supports_* 是能力位，决定测试 UI 开关、广场展示以及工作流节点能不能给该模型挂工具）
CREATE TABLE IF NOT EXISTS `tb_model` (
    `id` BIGINT NOT NULL AUTO_INCREMENT,
    `name` VARCHAR(128) NOT NULL COMMENT '模型名称',
    `category` VARCHAR(32) NOT NULL COMMENT '能力类型 code，取值见 common/common_constants/model_constant.py 的 MT_*（text_to_text/text_embedding/...）',
    `provider` VARCHAR(32) NOT NULL COMMENT '提供商: openai/dashscope/zhipu',
    `model_name` VARCHAR(128) NOT NULL COMMENT '模型标识(API 调用时使用)',
    `base_url` VARCHAR(500) DEFAULT NULL COMMENT '模型接口基础地址(各厂商 OpenAI 兼容/原生基础 URL)',
    `gateway_url` VARCHAR(500) DEFAULT NULL COMMENT '模型网关地址(展示给调用方)',
    `api_key` VARCHAR(500) DEFAULT NULL COMMENT '管理端密钥',
    `rate_limit_qps` INT NOT NULL DEFAULT 0 COMMENT '每秒并发限制 0=不限',
    `model_params` JSON COMMENT '模型调用参数(JSON 字典: temperature/top_k/extra_body 等，由 common_params 派生)',
    `supports_stream` TINYINT NOT NULL DEFAULT 0 COMMENT '是否支持流消息 1支持 0不支持',
    `supports_thinking` TINYINT NOT NULL DEFAULT 0 COMMENT '是否支持思考模式 1支持 0不支持',
    `supports_function_call` TINYINT NOT NULL DEFAULT 0 COMMENT '是否支持工具调用 1支持 0不支持',
    `stream_param` VARCHAR(64) DEFAULT NULL COMMENT '开启流式的参数键名(默认 stream)',
    `thinking_param` VARCHAR(64) DEFAULT NULL COMMENT '开启思考的参数键名',
    `common_params` JSON COMMENT '常用参数列表 [{name,default,desc,type}]',
    `tutorial_md` MEDIUMTEXT COMMENT '使用教程 Markdown',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '启用状态 1启用 0停用',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted` TINYINT NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
    PRIMARY KEY (`id`),
    KEY `idx_category` (`category`),
    KEY `idx_provider` (`provider`),
    KEY `idx_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型广场-模型';

-- 3.2 模型申请审批表（通过后签发 mk_ 前缀 API Key，授权存 Redis 供网关鉴权）
CREATE TABLE IF NOT EXISTS `tb_model_apply` (
    `id` BIGINT NOT NULL AUTO_INCREMENT,
    `model_id` BIGINT NOT NULL COMMENT '模型 id',
    `user_id` BIGINT NOT NULL COMMENT '申请人 user_id',
    `username` VARCHAR(64) DEFAULT NULL COMMENT '申请人用户名',
    `dept_id` BIGINT NOT NULL DEFAULT 0 COMMENT '申请人部门 id',
    `reason` VARCHAR(500) DEFAULT NULL COMMENT '申请理由',
    `status` TINYINT NOT NULL DEFAULT 0 COMMENT '0待审批 1通过 2拒绝',
    `api_key` VARCHAR(500) DEFAULT NULL COMMENT '审批通过后生成的 API Key',
    `reject_reason` VARCHAR(500) DEFAULT NULL COMMENT '拒绝原因',
    `audit_by` VARCHAR(64) DEFAULT NULL COMMENT '审批人',
    `audit_time` DATETIME DEFAULT NULL COMMENT '审批时间',
    `apply_time` DATETIME DEFAULT NULL COMMENT '申请时间',
    PRIMARY KEY (`id`),
    KEY `idx_model` (`model_id`),
    KEY `idx_user` (`user_id`),
    KEY `idx_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型广场-申请审批';




-- =====================================================================================
-- PART 4  模型对话（service_workflow：模型广场「模型体验」与会话持久化）
-- =====================================================================================

-- 4.1 模型对话-会话表（reasoning/stream 是偏好快照，切会话时恢复）
CREATE TABLE IF NOT EXISTS `tb_model_chat_session` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `user_id` INT NOT NULL COMMENT '所属用户',
    `title` VARCHAR(128) NOT NULL DEFAULT '新会话' COMMENT '会话标题',
    `model_apply_id` INT NOT NULL DEFAULT 0 COMMENT '授权记录 apply_id',
    `model_name` VARCHAR(128) DEFAULT NULL COMMENT '模型标识',
    `reasoning` TINYINT NOT NULL DEFAULT 0 COMMENT '深度思考偏好 0关 1开',
    `stream` TINYINT NOT NULL DEFAULT 1 COMMENT '流式偏好 0关 1开',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `idx_user` (`user_id`, `update_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型对话-会话';

-- 4.2 模型对话-消息表（会话内按 id 递增即时间序，不另存序号）
CREATE TABLE IF NOT EXISTS `tb_model_chat_message` (
    `id` INT NOT NULL AUTO_INCREMENT,
    `session_id` INT NOT NULL COMMENT '会话 id',
    `role` VARCHAR(16) NOT NULL COMMENT '角色 USER/ASSISTANT',
    `content` MEDIUMTEXT COMMENT '消息内容',
    `reasoning_content` MEDIUMTEXT COMMENT '深度思考内容',
    `model_name` VARCHAR(128) DEFAULT NULL COMMENT '模型标识',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `idx_session` (`session_id`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='模型对话-消息';



-- =====================================================================================
-- PART 5  智能体资源：MCP 连接 / 工具 / 技能（service_workflow）
-- =====================================================================================

-- 5.1 MCP 服务器连接配置表
CREATE TABLE IF NOT EXISTS `tb_mcp_server` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
    `name` VARCHAR(128) NOT NULL COMMENT '服务名称',
    `type` VARCHAR(16) NOT NULL DEFAULT 'SSE' COMMENT '连接类型 SSE/STREAMABLE_HTTP/STDIO',
    `url` VARCHAR(500) DEFAULT NULL COMMENT 'SSE / Streamable HTTP 连接地址',
    `command` VARCHAR(255) DEFAULT NULL COMMENT 'STDIO 启动命令',
    `args` VARCHAR(1000) DEFAULT NULL COMMENT 'STDIO 启动参数 JSON 数组',
    `env` VARCHAR(1000) DEFAULT NULL COMMENT '环境变量 JSON 对象',
    `description` VARCHAR(500) DEFAULT NULL COMMENT 'MCP 描述（这个连接是做什么的）',
    -- 认证方式（对齐 workbuddy 连接器实测形态，详见 services/mcp_auth.py 头注释）：
    --   NONE   直连，不带凭证（旧数据默认，等价于改造前的行为）
    --   STATIC 静态凭证 → 请求头 / URL query 注入（API Key、AK+SK、多字段）
    --   OAUTH  标准 MCP OAuth 2.1：.well-known 发现 + RFC7591 动态注册 + PKCE + refresh
    --   DEVICE 设备码扫码：verification_uri + user_code + 轮询
    --   CLI    CLI 托管：厂商只给一条登录命令（npm 装的 CLI），登录命令跑在 harness
    --          沙箱里，平台只把收回来的 token 存进 tb_mcp_credential（发起/轮询走
    --          /api/harness/mcp-auth，MCP 列表页没有沙箱可跑命令因此不支持在这里认证）
    --          登录命令必须是不依赖本机回调的形态（设备码/轮询，如 dws --device）：
    --          沙箱里的 127.0.0.1 与用户浏览器的不是同一台，loopback 接 code 天生跑不通
    -- VARCHAR(16) 与 type 列同理：最长的 OAUTH/DEVICE/STATIC 只有 6，留足冗余但不浪费
    `auth_type` VARCHAR(16) NOT NULL DEFAULT 'NONE' COMMENT '认证方式 NONE/STATIC/OAUTH/DEVICE/CLI',
    `auth_config` TEXT DEFAULT NULL COMMENT '认证声明 JSON（表单字段、header/query 映射、OAuth 端点覆盖）',
    `auth_secret` TEXT DEFAULT NULL COMMENT '连接级共享凭证值 JSON（auth_scope=SHARED 时用，绝不下发前端）',
    `auth_scope` VARCHAR(8) NOT NULL DEFAULT 'SHARED' COMMENT '凭证归属 SHARED-连接级共用 / USER-每人一份',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted` TINYINT NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
    PRIMARY KEY (`id`),
    KEY `idx_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='MCP 服务器连接配置表';

-- 5.1.1 MCP 认证凭证表（OAuth / 设备码 / CLI 托管 / 用户级静态凭证的落库处）
--   为什么落库不落 Redis：Redis 一重启或一驱逐，用户就得重新扫一次码；深度探索一轮
--   对话动辄几分钟，中途掉凭证比多存一张表贵得多。Redis 只留「正在进行的授权」这类
--   十分钟就作废的中间态（state / device_code / cli 登录会话）。
--   user_id=0 是保留值 = 连接级共享凭证（auth_scope=SHARED 的静态凭证不走这里，
--   直接存 tb_mcp_server.auth_secret；这里只放需要过期/续期语义的凭证）。
--   CLI 托管那一份的 token 是平台从沙箱里读回来存这里的：MCP 建连发生在 arq worker
--   进程，它看不见沙箱内 CLI 自己那份登录态，不收回来的话永远只能 401。
CREATE TABLE IF NOT EXISTS `tb_mcp_credential` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
    `mcp_id` BIGINT UNSIGNED NOT NULL COMMENT 'tb_mcp_server.id',
    `user_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '凭证归属用户 0-连接级',
    `auth_type` VARCHAR(16) NOT NULL DEFAULT 'OAUTH' COMMENT '来源认证方式 OAUTH/DEVICE/STATIC/CLI',
    `access_token` TEXT DEFAULT NULL COMMENT '访问令牌（注入 Authorization 头或按映射注入）',
    `refresh_token` TEXT DEFAULT NULL COMMENT '刷新令牌（到期自动续期用，无则过期即需重连）',
    `token_type` VARCHAR(32) DEFAULT 'Bearer' COMMENT '令牌类型',
    `scope` VARCHAR(500) DEFAULT NULL COMMENT '实际授予的 scope',
    `expires_at` DATETIME DEFAULT NULL COMMENT 'access_token 到期时刻 NULL=永不过期',
    `refresh_expires_at` DATETIME DEFAULT NULL COMMENT 'refresh_token 到期时刻',
    `client_id` VARCHAR(255) DEFAULT NULL COMMENT '动态注册拿到的 client_id（同 issuer 复用，免重复注册）',
    `issuer` VARCHAR(255) DEFAULT NULL COMMENT '授权服务器 issuer（发现结果快照，变了就该重连）',
    `status` VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' COMMENT 'ACTIVE-可用 REVOKED-已断开 EXPIRED-续期失败待重连',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_mcp_user` (`mcp_id`, `user_id`),
    KEY `idx_credential_expires` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='MCP 认证凭证表（token 缓存与过期校验）';

-- 5.2 动态 Python 函数工具表（源码入库，执行走受限沙箱）
CREATE TABLE IF NOT EXISTS `tb_tool` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
    `name` VARCHAR(128) NOT NULL COMMENT '工具名称',
    `description` VARCHAR(500) DEFAULT NULL COMMENT '工具描述',
    `function_code` TEXT NOT NULL COMMENT 'Python 函数源码（import + def，入口 main 优先）',
    `parameters_schema` TEXT COMMENT '参数定义 JSON（{parameters:[{name,type,required,description,default}]}）',
    `timeout` INT NOT NULL DEFAULT 10000 COMMENT '执行超时（毫秒），工具节点未配置时取此值',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `is_deleted` TINYINT NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `idx_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='动态 Python 函数工具表';

-- 5.3 技能目录表（SKILL.zip 原件存入公共存储，code 唯一；预览/编辑按需从存储取回解压）
CREATE TABLE IF NOT EXISTS `tb_skill` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
    `name` VARCHAR(128) NOT NULL COMMENT '技能名称',
    `code` VARCHAR(128) NOT NULL COMMENT '技能标识（唯一）',
    `description` VARCHAR(500) DEFAULT NULL COMMENT '技能描述',
    `category` VARCHAR(64) DEFAULT NULL COMMENT '分类',
    `icon` VARCHAR(128) DEFAULT NULL COMMENT '图标',
    `tags` VARCHAR(500) DEFAULT NULL COMMENT '标签 JSON 数组',
    `status` TINYINT NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `skill_path` VARCHAR(500) DEFAULT NULL COMMENT '展示用逻辑目录路径（skills/{code}）',
    `resource_count` INT NOT NULL DEFAULT 0 COMMENT '资源文件数',
    `zip_file_name` VARCHAR(255) DEFAULT NULL COMMENT '上传的 zip 包原始文件名',
    `zip_storage_name` VARCHAR(255) DEFAULT NULL COMMENT 'zip 原件在公共存储中的文件名（下载/删除句柄）',
    `is_deleted` TINYINT NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
    `created_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_by` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '更新人用户ID',
    `update_time` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_code` (`code`),
    KEY `idx_name` (`name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='技能目录表（zip 原件存储）';

-- =====================================================================================
-- PART 6  工作流编排（service_workflow）
--   执行域对外只有一个 executionId 与一个 submit 动作，口径见
--   docs/workflow-execution-contract.md（表结构与 variables 两段形状见其 §3）
-- =====================================================================================

-- 6.1 工作流主表（草稿区：编辑态写 graph，发布时快照进 tb_workflow_version）
CREATE TABLE IF NOT EXISTS `tb_workflow` (
  `id`              BIGINT          NOT NULL AUTO_INCREMENT COMMENT '工作流ID',
  `name`            VARCHAR(128) NOT NULL COMMENT '工作流名称',
  `description`     VARCHAR(500)          DEFAULT NULL COMMENT '描述',
  `status`          VARCHAR(16)  NOT NULL DEFAULT 'DRAFT' COMMENT '状态 DRAFT 草稿 / PUBLISHED 已发布 / ARCHIVED 已归档',
  `graph`           JSON                  COMMENT '图定义（草稿）{nodes:[{id,type,label,position,data}],edges:[{id,source,sourceHandle,target,targetHandle}]}',
  `input_variables` JSON                  COMMENT '工作流级输入变量定义（表单渲染用，与 START 节点 fields 双写保持一致）',
  `output_variables` JSON                 COMMENT '输出变量定义',
  `current_version` INT          NOT NULL DEFAULT 0 COMMENT '当前已发布版本号',
  `created_by`      BIGINT          NOT NULL DEFAULT 0 COMMENT '创建人 user_id',
  `create_time`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_by`      BIGINT          NOT NULL DEFAULT 0 COMMENT '更新人 user_id',
  `update_time`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  `is_deleted`      TINYINT         NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
  PRIMARY KEY (`id`),
  KEY `idx_wf_status` (`status`),
  KEY `idx_wf_created_by` (`created_by`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流主表';

-- 6.2 工作流版本快照表（发布时快照，运行时只读它）
CREATE TABLE IF NOT EXISTS `tb_workflow_version` (
  `id`              BIGINT          NOT NULL AUTO_INCREMENT COMMENT '版本ID',
  `workflow_id`     BIGINT          NOT NULL COMMENT '工作流ID',
  `version`         INT          NOT NULL COMMENT '版本号（单调递增）',
  `graph_snapshot`  JSON         NOT NULL COMMENT '发布时刻的图快照',
  `input_variables`  JSON        COMMENT '输入变量定义快照',
  `output_variables` JSON        COMMENT '输出变量定义快照',
  `change_log`      VARCHAR(500)          DEFAULT NULL COMMENT '变更说明',
  `published`       TINYINT      NOT NULL DEFAULT 1 COMMENT '是否已发布 1是 0是历史草稿版本',
  `created_by`      BIGINT          NOT NULL DEFAULT 0 COMMENT '发布人',
  `create_time`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '发布时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_wf_ver` (`workflow_id`, `version`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流版本快照表';

-- 6.3 执行实例表（一次工作流运行 = 一条记录；id 即对外唯一的 executionId）
CREATE TABLE IF NOT EXISTS `tb_workflow_execution` (
  `id`               VARCHAR(64)  NOT NULL COMMENT '执行ID（UUID，对外即 executionId）',
  `workflow_id`      BIGINT          NOT NULL COMMENT '工作流ID',
  `workflow_version` INT          NOT NULL DEFAULT 0 COMMENT '执行时的工作流版本（0=草稿调试）',
  `status`           VARCHAR(16)  NOT NULL DEFAULT 'PENDING' COMMENT '执行状态 PENDING/RUNNING/COMPLETED/FAILED/PAUSED/CANCELLED',
  `trigger_type`     VARCHAR(16)  NOT NULL DEFAULT 'DEBUG' COMMENT '触发来源 DEBUG 画布调试 / API 外部调用 / AGENT 智能体触发',
  `inputs`           JSON                  COMMENT '输入参数',
  `outputs`          JSON                  COMMENT '输出结果',
  `variables`        JSON                  COMMENT '两段式跨轮状态：roundRequest + pauseState',
  `node_states`      JSON                  COMMENT '节点状态聚合（跨轮恢复权威源：input/output/branch/llmMessages/review*）',
  `error_message`    TEXT                  COMMENT '错误信息',
  `input_tokens`     INT          NOT NULL DEFAULT 0 COMMENT '输入Token数',
  `output_tokens`    INT          NOT NULL DEFAULT 0 COMMENT '输出Token数',
  `llm_call_count`   INT          NOT NULL DEFAULT 0 COMMENT 'LLM调用次数',
  `duration_ms`      INT          NOT NULL DEFAULT 0 COMMENT '总耗时(毫秒)',
  `started_at`       DATETIME              DEFAULT NULL COMMENT '开始时间',
  `completed_at`     DATETIME              DEFAULT NULL COMMENT '结束时间',
  `current_node_id`  VARCHAR(64)           DEFAULT NULL COMMENT '当前节点（暂停时）',
  `submit_mode`      VARCHAR(16)           DEFAULT NULL COMMENT '本轮提交模式 RETRY 全部重跑/CONTINUE 审批后恢复，空=首次执行',
  `awaiting_node_id` VARCHAR(64)           DEFAULT NULL COMMENT '停在审批等待的节点ID（多份待办时记第一个），欠谁审批以 variables 的 pauseState 为准',
  `pause_generation` INT          NOT NULL DEFAULT 1 COMMENT '挂起代次：第几次开跑（含唤醒），事件过期判定用',
  `graph_hash`       VARCHAR(16)           DEFAULT NULL COMMENT '图拓扑指纹（节点id+边集合），再提交前漂移校验',
  `parent_exec_id`   VARCHAR(64)           DEFAULT NULL COMMENT '父执行ID（【工作流】节点发起的子执行）',
  `parent_node_id`   VARCHAR(64)           DEFAULT NULL COMMENT '父执行中发起本子执行的节点ID',
  `user_id`          BIGINT          NOT NULL DEFAULT 0 COMMENT '执行人',
  `ip`           VARCHAR(64)            COMMENT '客户端IP',
  `create_time`      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  PRIMARY KEY (`id`),
  KEY `idx_exec_wf` (`workflow_id`, `create_time`),
  KEY `idx_exec_status` (`status`),
  KEY `idx_wf_exec_parent` (`parent_exec_id`, `parent_node_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流执行实例表';

-- 6.4 节点执行明细表（调试面板逐节点回放的数据源；跨轮恢复读的是执行表的 node_states，
--     审批改写的值也落在 node_states，明细行保留该节点当轮跑出来的历史）
CREATE TABLE IF NOT EXISTS `tb_workflow_node_execution` (
  `id`            BIGINT       NOT NULL AUTO_INCREMENT COMMENT '明细ID',
  `execution_id`  VARCHAR(64)  NOT NULL COMMENT '执行ID',
  `node_id`       VARCHAR(64)  NOT NULL COMMENT '节点ID',
  `node_type`     VARCHAR(32)  NOT NULL COMMENT '节点类型',
  `status`        VARCHAR(16)  NOT NULL DEFAULT 'RUNNING' COMMENT '节点状态 RUNNING/COMPLETED/FAILED/CANCELLED/TIMEOUT/AWAITING（AWAITING=等待人工审批，非终态）',
  `node_order`    INT          NOT NULL DEFAULT 0 COMMENT '执行顺序',
  `input`         JSON                  COMMENT '输入数据',
  `output`        JSON                  COMMENT '输出数据',
  `error`         TEXT                  COMMENT '错误信息',
  `duration_ms`   INT          NOT NULL DEFAULT 0 COMMENT '耗时(毫秒)',
  `started_at`    DATETIME              DEFAULT NULL COMMENT '开始时间',
  `completed_at`  DATETIME              DEFAULT NULL COMMENT '结束时间',
  PRIMARY KEY (`id`),
  KEY `idx_nexec_exec` (`execution_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流节点执行明细表';

-- 6.5 工作流模板表（内置模板由服务首启写入，也承载用户自建/导入的模板）
CREATE TABLE IF NOT EXISTS `tb_workflow_template` (
  `id`          BIGINT          NOT NULL AUTO_INCREMENT COMMENT '模板ID',
  `name`        VARCHAR(128) NOT NULL COMMENT '模板名称',
  `description` VARCHAR(500)          DEFAULT NULL COMMENT '模板描述',
  `category`    VARCHAR(32)  NOT NULL DEFAULT 'CUSTOM' COMMENT '模板分类 CONVERSATION/GENERATION/RAG/EXTRACTION/SUMMARY/CUSTOM',
  `icon`        VARCHAR(64)           DEFAULT NULL COMMENT '模板图标',
  `graph`       JSON         NOT NULL COMMENT '图定义',
  `input_variables`  JSON             COMMENT '输入变量定义',
  `output_variables` JSON             COMMENT '输出变量定义',
  `is_built_in` TINYINT      NOT NULL DEFAULT 0 COMMENT '是否内置模板（内置不可改删）',
  `created_by`  BIGINT          NOT NULL DEFAULT 0 COMMENT '创建人',
  `create_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_by`   BIGINT          NOT NULL DEFAULT 0 COMMENT '更新人',
  `update_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  `is_deleted`      TINYINT         NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
  PRIMARY KEY (`id`),
  KEY `idx_tpl_category` (`category`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流模板表';

-- 6.6 工作流 API Key 表（对外暴露工作流，wf_ 前缀，仿 tb_model_apply 的 mk_ 机制）
CREATE TABLE IF NOT EXISTS `tb_workflow_api_key` (
  `id`             BIGINT          NOT NULL AUTO_INCREMENT COMMENT '主键',
  `workflow_id`    BIGINT          NOT NULL COMMENT '工作流ID',
  `name`           VARCHAR(128) NOT NULL COMMENT 'Key 名称',
  `api_key`        VARCHAR(64)  NOT NULL COMMENT 'API Key',
  `rate_limit`     INT          NOT NULL DEFAULT 0 COMMENT '每分钟调用上限 0=不限',
  `status`         VARCHAR(16)  NOT NULL DEFAULT 'ACTIVE' COMMENT '状态 ACTIVE/REVOKED/EXPIRED',
  `expire_time`    DATETIME              DEFAULT NULL COMMENT '过期时间',
  `last_used_time` DATETIME              DEFAULT NULL COMMENT '最近使用时间',
  `total_calls`    INT          NOT NULL DEFAULT 0 COMMENT '累计调用次数',
  `created_by`  BIGINT          NOT NULL DEFAULT 0 COMMENT '创建人',
  `create_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_by`   BIGINT          NOT NULL DEFAULT 0 COMMENT '更新人',
  `update_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  `is_deleted`      TINYINT         NOT NULL DEFAULT 0 COMMENT '0-正常 1-删除',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_wf_api_key` (`api_key`),
  KEY `idx_wfak_wf` (`workflow_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='工作流API Key表';

-- =====================================================================================
-- PART 7  深度探索 Harness 智能体（service_harness + arq harness worker）
--   业务事实三张表：会话 / 消息（按轮）/ 执行链路 span 明细；运行态（AgentState 记忆窗口/
--   HITL 待答上下文/沙箱绑定）在 Redis（agentscope RedisStorage，user/agent/session 三级 key），
--   沙箱文件在 OpenSandbox（每用户一个 workspace_id），均不在 MySQL。
-- =====================================================================================

-- 7.1 深度探索-会话表（只存标题/状态：模型与挂载不绑会话，逐轮随消息落库；见 7.2）
CREATE TABLE IF NOT EXISTS `tb_harness_session` (
    `id`             BIGINT          NOT NULL AUTO_INCREMENT,
    `user_id`        BIGINT          NOT NULL COMMENT '所属用户（数据隔离边界：会话/沙箱/AgentState 三处都以它为界）',
    `title`          VARCHAR(128) NOT NULL DEFAULT '新会话' COMMENT '会话标题',
    `status`         VARCHAR(16)  NOT NULL DEFAULT 'ACTIVE' COMMENT '状态 ACTIVE/ARCHIVED（归档后不再出现在列表）',
    `create_time`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `update_time`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    KEY `idx_hs_user` (`user_id`, `update_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='深度探索-会话';

-- 7.2 深度探索-消息表（一轮对话 = USER 行 + ASSISTANT 行同 turn_id；turn_id 同时是
--     arq job_id 与 harness:evt:{turn_id} 频道后缀，幂等投递与发布订阅共用这一个键）
CREATE TABLE IF NOT EXISTS `tb_harness_message` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT,
    `session_id`  BIGINT          NOT NULL COMMENT '会话 id',
    `turn_id`     VARCHAR(64)  NOT NULL COMMENT '轮次 UUID（一轮两行共用；SSE 订阅回放按它聚合）',
    `role`        VARCHAR(16)  NOT NULL COMMENT '角色 USER/ASSISTANT',
    `content`     MEDIUMTEXT   COMMENT '消息正文（ASSISTANT 为最终回复全文）',
    `thinking`    MEDIUMTEXT   COMMENT '思考流全文（仅 ASSISTANT）',
    `tool_calls`  JSON         COMMENT '工具调用轨迹（仅入参）[{tool,toolCallId,arguments,purpose}]；返回值/耗时/token 在 tb_harness_trace_step 的 TOOL span（见 7.3）',
    `status`      VARCHAR(16)  NOT NULL DEFAULT 'RUNNING' COMMENT '轮次状态（ASSISTANT 行权威）RUNNING/INTERRUPTING/COMPLETED/FAILED/INTERRUPTED（INTERRUPTING=停止已下达、worker 未收尾，非终态；INTERRUPTED=HITL 挂起等用户答复）',
    `error`       TEXT         COMMENT '失败原因（status=FAILED 时）',
    `model_name`  VARCHAR(128) DEFAULT NULL COMMENT '本轮实际使用的模型标识（ASSISTANT 行，worker 构造模型后回写）',
    `model_id`    BIGINT    NOT NULL DEFAULT 0 COMMENT '本轮模型 id（模型/工具每轮可切换，随消息行落库；worker 按它命中 Redis model_rate_limit_config）',
    `mounts`      JSON         COMMENT '本轮挂载快照 {kbIds:[],mcpIds:[],toolIds:[],skillIds:[]}（执行侧另有 ACL 二次校验）',
    `attachments` JSON         COMMENT '本轮附件引用 [{name,path}]（落 USER 行；文件已存沙箱工作区，worker 注入路径提示让模型自行读取解析）',
    `artifacts`   JSON         COMMENT '本轮最终输出物引用 [{name,path,description}]（落 ASSISTANT 行；present_output 工具登记、worker 捕获，前端据此渲染文件卡片并自动预览）',
    `orch_mode`   VARCHAR(16)  NOT NULL DEFAULT 'single' COMMENT '编排模式 single/team/goal/sop（深度探索缺省 single，worker 按它分派流水线）',
    `orch_config_id` BIGINT    NOT NULL DEFAULT 0 COMMENT '编排配置 id（tb_orch_* 主键；深度探索为 0，与 orch_mode 一起派生 Redis AgentState 键）',
    `trace_summary` JSON        COMMENT '本轮执行链路汇总 {durationMs,modelMs,toolMs,modelCalls,toolCalls,toolFailures,inputTokens,outputTokens,tokensUnknown,stepsCapped,agents[],tools{},retrieval{},artifacts,status}（worker 收尾的 finally 里独立回写，不经 finish_turn：失败轮与被停的半截轮次也要有汇总；span 明细见 7.3）',
    `create_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_hm_turn` (`turn_id`, `role`),
    KEY `idx_hm_session` (`session_id`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='深度探索-消息（按轮 turn 组织）';

-- 7.3 深度探索-执行链路 span 明细表（对齐 service_harness/models/harness_entity.HarnessTraceStep）
--     一行一个 span，轮内按 seq 定序成树：AGENT（一次 reply 的根）← MODEL（每次 LLM 调用）
--     ← TOOL（挂最近一个已结束的 MODEL）。只由 arq worker 写（harness_trace.persist_turn_trace，
--     先按 turn_id 删旧行再批量插），读口在 API 进程；与会话同生命周期（删会话连带清理）。
--     为什么不是往消息行塞一棵 JSON 树：溯源的第二用途是按工具/成员聚合统计（哪个工具
--     最慢、失败率多高），那需要 SQL group by，JSON 列只能整读。
CREATE TABLE IF NOT EXISTS `tb_harness_trace_step` (
    `id`                 BIGINT       NOT NULL AUTO_INCREMENT,
    `turn_id`            VARCHAR(64)  NOT NULL COMMENT '轮次 UUID（= tb_harness_message.turn_id）',
    `session_id`         BIGINT       NOT NULL COMMENT '会话 id（冗余，按会话清理用）',
    `seq`                INT          NOT NULL DEFAULT 0 COMMENT '轮内到达序（回放与列表排序的唯一依据：同毫秒到达的事件靠它定序，不按时间戳排）',
    `span_id`            VARCHAR(64)  NOT NULL COMMENT 'span 标识：TOOL=tool_call_id，MODEL=m{所属AGENT.seq}_{iteration}，AGENT=a{reply_id 前 12 位}',
    `parent_span_id`     VARCHAR(64)  COMMENT '父 span（AGENT 为根 NULL；TOOL 挂该 reply 内最近一个已结束的 MODEL，没有则挂 AGENT）',
    `kind`               VARCHAR(16)  NOT NULL COMMENT 'AGENT/MODEL/TOOL',
    `agent_name`         VARCHAR(128) COMMENT '参与者归属（编排一轮多 Agent，取自 ReplyStartEvent.name：leader_x/member_x_i/executor_x…）',
    `agent_label`        VARCHAR(128) COMMENT '参与者展示名（编排配置里的自定义名/角色名，取自 tb_orch_agent.name 或成员快照 name；空=老行，前端回落 agent_name）',
    `reply_id`           VARCHAR(64)  COMMENT 'agentscope 回复 id（一次 reply 一段）',
    `iteration`          INT          NOT NULL DEFAULT 0 COMMENT '该回复内第几轮 ReAct（MODEL 自增计数；TOOL 继承所属 MODEL）',
    `tool_name`          VARCHAR(128) COMMENT '工具名（仅 TOOL；present_output 不落 span）',
    `tool_label`         VARCHAR(256) COMMENT '工具展示名（仅 TOOL）模型在入参 purpose 里写的那句用途说明（整句入库，列宽比 agent_label 大），空=没填，前端回落工具名',
    `model_name`         VARCHAR(128) COMMENT '模型名（仅 MODEL）',
    `arguments`          MEDIUMTEXT   COMMENT '工具入参全文（仅 TOOL，超 8000 字符截断）',
    `thinking`           MEDIUMTEXT   COMMENT '该次模型调用期间的思考增量（仅 MODEL；整段全文另在 message.thinking，这里为了还原「第 N 步想了什么 → 调了哪个工具」）',
    `result_text`        MEDIUMTEXT   COMMENT '工具结果文本（仅 TOOL，超 4000 字符截断并置 truncated）',
    `result_state`       VARCHAR(16)  COMMENT '工具结果状态（仅 TOOL）success/error/interrupted/denied',
    `sources`            JSON         COMMENT '检索命中来源（仅 kb_search）[{kb,kb_id,doc,doc_id,chunk_id,chunk_index,chunk_type,title_path,page_num,score,recall,graph_entity}]，故意不含 content（一轮几十条命中正文会把 JSON 列撑爆）',
    `truncated`          INT          NOT NULL DEFAULT 0 COMMENT 'result_text 是否被裁剪 0-否 1-是',
    `input_tokens`       INT          NOT NULL DEFAULT 0 COMMENT '仅 MODEL（provider 未上报时为 0，汇总里 tokensUnknown=true）',
    `output_tokens`      INT          NOT NULL DEFAULT 0,
    `cache_input_tokens` INT          NOT NULL DEFAULT 0,
    `duration_ms`        INT          NOT NULL DEFAULT 0 COMMENT '耗时（MODEL：Start→End；TOOL：ToolResultStart→End 的真执行段，入参流式那段算在 MODEL 里）',
    `started_at`         DATETIME(3)  COMMENT '开始时刻（worker 本机时钟，不用 EventBase.created_at：秒级且多 Agent 并发下不是共同基准）',
    `finished_at`        DATETIME(3)  COMMENT '结束时刻（报错/被停的半截轮次可能为 NULL）',
    `error`              TEXT         COMMENT '该步失败原因（MODEL finished_reason≠completed / TOOL state≠success）',
    `create_time`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_hts_span` (`turn_id`, `span_id`),
    KEY `idx_hts_tool` (`tool_name`, `create_time`),
    KEY `idx_hts_session` (`session_id`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='深度探索-执行链路 span 明细';

-- -------------------------------------------------------------------------------------
-- 7.10 智能体编排（四模式各一张表，对齐 service_harness/models/orch_agent.py）
--   统一审计四列：created_by / create_time / updated_by / update_time；is_deleted 软删。
--   行级可见/按钮由 ACL（resource_code=orch_agent/orch_team/orch_goal/orch_sop）驱动，
--   owner_col=created_by、id_col=id（见 resource_guard.RESOURCE_SPECS）。
-- -------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `tb_orch_agent` (
    `id`            BIGINT       NOT NULL AUTO_INCREMENT,
    `name`          VARCHAR(128) NOT NULL COMMENT '智能体名称',
    `purpose`       VARCHAR(500) COMMENT '用途',
    `system_prompt` MEDIUMTEXT   COMMENT '系统提示词（运行时经参数化 build_agent 覆盖默认段）',
    `mounts`        JSON         COMMENT '挂载快照 {skillIds:[],toolIds:[],mcpIds:[],kbIds:[],modelId:int}',
    `status`        INT          NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `created_by`    BIGINT       NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_by`    BIGINT       COMMENT '修改人用户ID',
    `update_time`   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted`    INT          NOT NULL DEFAULT 0 COMMENT '0-正常 1-已删除',
    PRIMARY KEY (`id`),
    KEY `idx_oa_owner` (`created_by`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='智能体编排-单智能体';

CREATE TABLE IF NOT EXISTS `tb_orch_team` (
    `id`              BIGINT       NOT NULL AUTO_INCREMENT,
    `name`            VARCHAR(128) NOT NULL COMMENT '团队名称',
    `purpose`         VARCHAR(500) COMMENT '用途',
    `leader_agent_id` BIGINT       COMMENT '主智能体（队长）指向 tb_orch_agent 克隆体 id',
    `members`         JSON         COMMENT '成员列表 [{agent_id,index,description}]（index 用于派生子 state 会话键）',
    `config_json`     JSON         COMMENT '团队完整配置快照（成员克隆体配置 + 主标识），不回写单智能体表',
    `status`          INT          NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `created_by`      BIGINT       NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_by`      BIGINT       COMMENT '修改人用户ID',
    `update_time`     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted`      INT          NOT NULL DEFAULT 0 COMMENT '0-正常 1-已删除',
    PRIMARY KEY (`id`),
    KEY `idx_ot_owner` (`created_by`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='智能体编排-团队模式';

CREATE TABLE IF NOT EXISTS `tb_orch_goal` (
    `id`                BIGINT       NOT NULL AUTO_INCREMENT,
    `name`              VARCHAR(128) NOT NULL COMMENT '目标名称',
    `purpose`           VARCHAR(500) COMMENT '用途',
    `executor_agent_id` BIGINT       COMMENT '执行者单智能体 id',
    `verifier_agent_id` BIGINT       COMMENT '验证者单智能体 id（最多两个智能体）',
    `config_json`       JSON         COMMENT '目标完整配置快照（执行者/验证者配置 + 标识），不回写单智能体表',
    `status`            INT          NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `created_by`        BIGINT       NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_by`        BIGINT       COMMENT '修改人用户ID',
    `update_time`       DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted`        INT          NOT NULL DEFAULT 0 COMMENT '0-正常 1-已删除',
    PRIMARY KEY (`id`),
    KEY `idx_og_owner` (`created_by`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='智能体编排-目标模式';

CREATE TABLE IF NOT EXISTS `tb_orch_sop` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT,
    `name`        VARCHAR(128) NOT NULL COMMENT 'SOP 名称',
    `purpose`     VARCHAR(500) COMMENT '用途描述',
    `steps`       JSON         COMMENT '流程节点数组 [{name,description,executor_agent_id,verifier_agent_id,max_attempts,executor_config,verifier_config}]',
    `flow_order`  JSON         COMMENT '流程顺序（与 steps 数组序一致的显式快照）',
    `config_json` JSON         COMMENT 'SOP 完整配置快照（各节点执行者/检查者配置 + 标识），不回写单智能体表',
    `status`      INT          NOT NULL DEFAULT 1 COMMENT '0-停用 1-启用',
    `created_by`  BIGINT       NOT NULL DEFAULT 0 COMMENT '创建人用户ID',
    `create_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_by`  BIGINT       COMMENT '修改人用户ID',
    `update_time` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    `is_deleted`  INT          NOT NULL DEFAULT 0 COMMENT '0-正常 1-已删除',
    PRIMARY KEY (`id`),
    KEY `idx_os_owner` (`created_by`, `is_deleted`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='智能体编排-SOP模式';

-- =====================================================================================
-- PART 8  种子：角色 / 管理员 / 根部门
-- =====================================================================================

-- 内置角色：靠 uk_role_code 幂等。已存在就什么都不改，因为 role_name/data_scope
-- 都可能在「角色管理」里被调过，初始化文件不该每次把它们拨回默认值
-- （不用 ON DUPLICATE KEY UPDATE + VALUES()：那个写法在 MySQL 8 已弃用，会报 warning）
-- ADMIN 的全系统范围来自角色本身（is_admin），不占 data_scope 档位，故给它 2 与其它角色同构
INSERT IGNORE INTO `tb_role` (`role_code`, `role_name`, `description`, `data_scope`, `is_builtin`) VALUES ('ADMIN', '超级管理员', '系统内置超管', 2, 1);
INSERT IGNORE INTO `tb_role` (`role_code`, `role_name`, `description`, `data_scope`, `is_builtin`) VALUES ('USER', '普通用户', '注册默认角色', 4, 1);

-- 管理员账号：admin / Admin@123（库里存 b32hexencode(明文)；登录后请改密）
-- 已存在时 INSERT IGNORE 直接跳过，改过的密码不会被重跑文件重置
INSERT IGNORE INTO `tb_user` (`username`, `password`, `email`, `real_name`, `dept_id`) VALUES ('admin', '85I6QQBE80OJ4CO=', 'admin@ai.local', '系统管理员', 1);
INSERT IGNORE INTO `tb_user_role` (`user_id`, `role_id`)
SELECT u.`user_id`, r.`role_id` FROM `tb_user` u, `tb_role` r
WHERE u.`username` = 'admin' AND r.`role_code` = 'ADMIN';

-- 根部门（数据权限的组织单元）：显式指定 dept_id=1，重复执行按主键跳过
-- 组织树顶层只有一个（唯一集团总部），其余节点都是它的子组织/部门
INSERT IGNORE INTO `tb_dept` (`dept_id`, `parent_id`, `dept_name`, `node_type`, `org_root_id`, `sort`) VALUES (1, 0, '总公司', 2, 1, 1);

-- =====================================================================================
-- PART 9  种子：菜单与按钮权限（前端 vben 路由规范：目录 component='BasicLayout'，
--   菜单 component='views/wemirr/xx/index.vue'，按钮 menu_type=3 且 perm 非空）
--   父级 id 用 @会话变量记，所以本文件必须整份在同一个连接里执行。
-- =====================================================================================

-- 9.1 一级目录
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(0, '首页',       1, '/home',        'BasicLayout', 'lucide:home',      0),
(0, '知识库',     1, '/kb',          'BasicLayout', 'lucide:book-open', 2),
(0, '智能体',     1, '/agent',       'BasicLayout', 'lucide:bot',       3),
(0, '模型广场',   1, '/model-plaza', 'BasicLayout', 'lucide:boxes',     4),
(0, '模型工厂',   1, '/model',       'BasicLayout', 'lucide:factory',   5),
(0, '数据集工厂', 1, '/dataset',     'BasicLayout', 'lucide:database',  6),
(0, '系统管理',   1, '/system',      'BasicLayout', 'lucide:settings',  99);
SET @d_home = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '首页');
SET @d_kb = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '知识库');
SET @d_agent = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '智能体');
SET @d_plaza = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '模型广场');
SET @d_model_factory = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '模型工厂');
SET @d_dataset = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '数据集工厂');
SET @d_system = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '系统管理');

-- 9.2 系统管理下的页面菜单
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_system, '用户管理',   2, 'user',       'views/wemirr/system/user/index.vue',          'lucide:users',       1),
(@d_system, '角色管理',   2, 'role',       'views/wemirr/system/auth/role/index.vue',     'lucide:shield',      2),
(@d_system, '菜单管理',   2, 'menu',       'views/wemirr/system/auth/menu/index.vue',     'lucide:menu',        3),
(@d_system, '部门管理',   2, 'org',        'views/wemirr/system/org/index.vue',           'lucide:building-2',  4),
(@d_system, '在线用户',   2, 'online',     'views/wemirr/system/online/index.vue',        'lucide:radio',       5),
(@d_system, '限流配置',   2, 'rate-limit', 'views/wemirr/system/rate-limit/index.vue',    'lucide:gauge',       6),
(@d_system, '操作日志',   2, 'opt-log',    'views/wemirr/system/log/opt-log.vue',         'lucide:file-text',   7),
(@d_system, '队列监控',   2, 'arq-monitor', 'views/wemirr/system/arq-monitor/index.vue',  'lucide:server',      8),
(@d_system, '用户组管理', 2, 'user-group',  'views/wemirr/system/user-group/index.vue',   'lucide:users-round',   9);
SET @m_user = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '用户管理');
SET @m_role = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '角色管理');
SET @m_menu = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '菜单管理');
SET @m_dept = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '部门管理');
SET @m_online = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '在线用户');
SET @m_rate = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '限流配置');
SET @m_log = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '操作日志');
SET @m_arq = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '队列监控');
SET @m_usergroup = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_system AND `menu_name` = '用户组管理');

-- 9.3 首页 / 知识库 / 模型工厂 / 数据集工厂 下的页面菜单
--     知识库下四页：知识维护（库列表 + 文档）、知识检索、图谱检索、知识评测（RAGAS）；
--     「知识库对话」页与旧「知识库检索」页已取消（检索/图谱从列表行内按钮提升为独立菜单）
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_home, '深度探索', 2, 'explorer', 'views/wemirr/home/index.vue', NULL, 1),
(@d_kb, '知识维护', 2, 'doc',      'views/wemirr/ai/rag/doc/index.vue',      'lucide:folder-open', 1),
(@d_kb, '知识检索', 2, 'retrieve', 'views/wemirr/ai/rag/retrieve/index.vue', 'lucide:scan-search', 2),
(@d_kb, '图谱检索', 2, 'graph',    'views/wemirr/ai/rag/graph/index.vue',    'lucide:network',     3),
(@d_kb, '知识评测', 2, 'eval',     'views/wemirr/ai/rag/eval/index.vue',     'lucide:clipboard-check', 4),
(@d_kb, '知识订阅', 2, 'subscribe', 'views/wemirr/ai/rag/subscribe/index.vue', 'lucide:rss', 5),
(@d_model_factory, '模型训练',     2, 'train',    'views/wemirr/model/train/index.vue',    NULL, 1),
(@d_model_factory, '模型部署',     2, 'deploy',   'views/wemirr/model/deploy/index.vue',   NULL, 2),
(@d_model_factory, '模型评测',     2, 'eval',     'views/wemirr/model/eval/index.vue',     NULL, 3),
(@d_model_factory, 'NoteBook开发', 2, 'notebook', 'views/wemirr/model/notebook/index.vue', NULL, 4),
(@d_model_factory, '模型归档',     2, 'archive',  'views/wemirr/model/archive/index.vue',  NULL, 5),
(@d_dataset, '数据集管理', 2, 'list', 'views/wemirr/dataset/index.vue', NULL, 1);
SET @m_kb_doc = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_kb AND `menu_name` = '知识维护');
SET @m_kb_retrieve = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_kb AND `menu_name` = '知识检索');
SET @m_kb_graph = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_kb AND `menu_name` = '图谱检索');
SET @m_kb_eval = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_kb AND `menu_name` = '知识评测');
SET @m_kb_subscribe = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_kb AND `menu_name` = '知识订阅');

-- 9.4 智能体下的四个页面菜单（技能/MCP/工具已与工作流编排同级，不再有「工具目录」中间层）
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_agent, '工作流编排', 2, 'workflow', 'views/wemirr/ai/workflow/list/index.vue', 'lucide:workflow', 1),
(@d_agent, '技能管理',   2, 'skill',    'views/wemirr/ai/agent/skill/index.vue',   'lucide:sparkles', 2),
(@d_agent, '连接器与MCP',    2, 'mcp',      'views/wemirr/ai/agent/mcp/index.vue',     'lucide:wrench',   3),
(@d_agent, '工具管理',   2, 'tool',     'views/wemirr/ai/agent/tool/index.vue',    'lucide:code',     4);
SET @m_workflow = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_agent AND `menu_name` = '工作流编排');
SET @m_skill = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_agent AND `menu_name` = '技能管理');
SET @m_mcp = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_agent AND `menu_name` = '连接器与MCP');
SET @m_tool = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_agent AND `menu_name` = '工具管理');

-- 9.5 模型广场下的页面菜单
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_plaza, '模型列表', 2, 'model',      'views/wemirr/ai/model-plaza/index.vue',                'lucide:box',             1),
(@d_plaza, '申请审批', 2, 'apply',      'views/wemirr/ai/model-plaza/apply.vue',                'lucide:clipboard-check', 2),
(@d_plaza, '模型体验', 2, 'experience', 'views/wemirr/ai/model-plaza/experience/index.vue',      'lucide:flask-conical',   3);
SET @m_model = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_plaza AND `menu_name` = '模型列表');
SET @m_model_apply = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_plaza AND `menu_name` = '申请审批');

-- 9.6 按钮权限点：系统管理（与 service_system 各路由的 @has_permission 一一对应）
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_user, '用户查询', 3, 'system:user:list',   1),
(@m_user, '用户新增', 3, 'system:user:add',    2),
(@m_user, '用户编辑', 3, 'system:user:edit',   3),
(@m_user, '用户删除', 3, 'system:user:delete', 4),
(@m_user, '分配角色', 3, 'system:user:assign', 5),
(@m_user, '重置密码', 3, 'system:user:reset',  6),
(@m_role, '角色查询', 3, 'system:role:list',   1),
(@m_role, '角色新增', 3, 'system:role:add',    2),
(@m_role, '角色编辑', 3, 'system:role:edit',   3),
(@m_role, '角色删除', 3, 'system:role:delete', 4),
(@m_role, '分配权限', 3, 'system:role:assign', 5),
(@m_menu, '菜单查询', 3, 'system:menu:list',   1),
(@m_menu, '菜单新增', 3, 'system:menu:add',    2),
(@m_menu, '菜单编辑', 3, 'system:menu:edit',   3),
(@m_menu, '菜单删除', 3, 'system:menu:delete', 4),
(@m_dept, '部门查询', 3, 'system:dept:list',   1),
(@m_dept, '部门新增', 3, 'system:dept:add',    2),
(@m_dept, '部门编辑', 3, 'system:dept:edit',   3),
(@m_dept, '部门删除', 3, 'system:dept:delete', 4),
(@m_online, '在线用户查询', 3, 'system:online:list', 1),
(@m_online, '在线用户踢出', 3, 'system:online:kick', 2),
(@m_rate, '限流配置查询', 3, 'system:rate-limit:list',    1),
(@m_rate, '限流策略配置', 3, 'system:rate-limit:edit',    2),
(@m_rate, '限流策略发布', 3, 'system:rate-limit:publish', 3),
(@m_log, '日志查询', 3, 'system:log:list', 1),
(@m_arq, '队列监控查询', 3, 'system:arq:list', 1),
-- 用户组：ACL 的一类授权主体，组本身走功能权限（组不属于任何资源实例）
(@m_usergroup, '用户组查询', 3, 'system:usergroup:list',   1),
(@m_usergroup, '用户组新增', 3, 'system:usergroup:add',    2),
(@m_usergroup, '用户组编辑', 3, 'system:usergroup:edit',   3),
(@m_usergroup, '用户组删除', 3, 'system:usergroup:delete', 4),
(@m_usergroup, '成员维护',   3, 'system:usergroup:member', 5);

-- 9.7 按钮权限点：模型广场与智能体（与 service_workflow 各路由的 @has_permission 一一对应；
--     模型列表查询 system:model:list 后端暂未挂装饰器，留作页面按钮显隐与后续启用）
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_model, '模型列表查询', 3, 'system:model:list',   1),
(@m_model, '模型新增',     3, 'system:model:add',    2),
(@m_model, '模型修改',     3, 'system:model:edit',   3),
(@m_model, '模型删除',     3, 'system:model:delete', 4),
(@m_model_apply, '模型申请审批', 3, 'system:model:audit', 1),
(@m_workflow, '工作流列表', 3, 'workflow:workflow:list',    1),
(@m_workflow, '工作流新增', 3, 'workflow:workflow:add',     2),
(@m_workflow, '工作流编辑', 3, 'workflow:workflow:edit',    3),
(@m_workflow, '工作流删除', 3, 'workflow:workflow:delete',  4),
(@m_workflow, '工作流发布', 3, 'workflow:workflow:publish', 5),
(@m_workflow, '执行记录查询', 3, 'workflow:execution:list', 6),
(@m_workflow, '执行提交',     3, 'workflow:execution:run',  7),
(@m_workflow, '执行取消', 3, 'workflow:execution:cancel', 8),
(@m_workflow, 'API Key 查询', 3, 'workflow:apikey:list',    9),
(@m_workflow, 'API Key 新增', 3, 'workflow:apikey:add',     10),
(@m_workflow, 'API Key 编辑', 3, 'workflow:apikey:edit',    11),
(@m_workflow, 'API Key 删除', 3, 'workflow:apikey:delete',  12),
(@m_workflow, '模板新增', 3, 'workflow:template:add',    13),
(@m_workflow, '模板编辑', 3, 'workflow:template:edit',   14),
(@m_workflow, '模板删除', 3, 'workflow:template:delete', 15),
(@m_skill, '技能列表',     3, 'workflow:skill:list',      1),
(@m_skill, '技能预览',     3, 'workflow:skill:view',      2),
(@m_skill, '技能上传',     3, 'workflow:skill:add',       3),
(@m_skill, '技能包替换',   3, 'workflow:skill:replace',   4),
(@m_skill, '技能重命名',   3, 'workflow:skill:rename',    5),
(@m_skill, '技能启停',     3, 'workflow:skill:edit',      6),
(@m_skill, '技能删除',     3, 'workflow:skill:delete',    7),
(@m_skill, '技能包下载',   3, 'workflow:skill:download',  8),
(@m_skill, '技能文件编辑', 3, 'workflow:skill:editSkill', 9),
(@m_mcp, 'MCP列表',         3, 'workflow:mcp:list',          1),
(@m_mcp, 'MCP新增',         3, 'workflow:mcp:add',           2),
(@m_mcp, 'MCP修改',         3, 'workflow:mcp:edit',          3),
(@m_mcp, 'MCP删除',         3, 'workflow:mcp:delete',        4),
(@m_mcp, '列表页测试连接',  3, 'workflow:mcp:test-external', 5),
(@m_mcp, '编辑页测试连接',  3, 'workflow:mcp:test-internal', 6),
(@m_mcp, 'MCP工具列表',     3, 'workflow:mcp:toolList',      7),
(@m_mcp, 'MCP工具调用',     3, 'workflow:mcp:call',          8),
(@m_tool, '工具列表',    3, 'workflow:tool:list',   1),
(@m_tool, '工具新增',    3, 'workflow:tool:add',    2),
(@m_tool, '工具修改',    3, 'workflow:tool:edit',   3),
(@m_tool, '工具删除',    3, 'workflow:tool:delete', 4),
(@m_tool, '工具测试运行', 3, 'workflow:tool:test',  5);

-- 9.8 按钮权限点：资源授权（ACL）入口。它只决定「能不能打开授权弹窗/调用授权接口」，
--     具体到某条资源能不能授，另由该资源上的 share 动作决定（两层 AND）
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_workflow, '工作流授权', 3, 'workflow:workflow:grant', 16),
(@m_workflow, '模板授权',   3, 'workflow:template:grant', 17),
(@m_skill,    '技能授权',   3, 'workflow:skill:grant',    10),
(@m_mcp,      'MCP授权',    3, 'workflow:mcp:grant',      9),
(@m_tool,     '工具授权',   3, 'workflow:tool:grant',     6),
(@m_kb_doc,   '知识库授权', 3, 'ai:kb:grant',             1),
(@m_kb_doc,   '文档授权',   3, 'ai:doc:grant',            2);

-- 9.9 功能权限点：知识库（SPEC §3.1：RBAC 只管菜单可见、页面准入、新建知识库这三类全局入口）
--     行级按钮不再挂功能权限：能不能改这个库、能不能删这份文档，全部由 ACL 的资源动作判定
--     （knowledge_base / document 两类，见 resource_guard.RESOURCE_SPECS），两层各管一段不打架
--     「知识库查询」/「新建知识库」两个按钮位就列在知识维护页下，由系统管理-菜单管理直接控制
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_kb_doc, '知识库查询', 3, 'ai:kb:list',   3),
(@m_kb_doc, '新建知识库', 3, 'ai:kb:add',    4),
(@m_kb_retrieve, '知识检索', 3, 'ai:kb:search', 1),
(@m_kb_graph, '图谱检索', 3, 'ai:kb:graph',     1),
(@m_kb_eval, '知识评测', 3, 'ai:kb:eval',     1),
-- 知识订阅：页面准入（list）+ 新建入口（add）；行级编辑/删除另由订阅归属人 ACL 判定
(@m_kb_subscribe, '订阅查询', 3, 'ai:kb:sub:list',   1),
(@m_kb_subscribe, '订阅新增', 3, 'ai:kb:sub:add',    2),
(@m_kb_subscribe, '订阅编辑', 3, 'ai:kb:sub:edit',   3),
(@m_kb_subscribe, '订阅删除', 3, 'ai:kb:sub:delete', 4);

-- 9.10 智能体编排：目录 + 四模式页面（单智能体/团队/目标/SOP）+ 每页按钮权限点。
--     RBAC 只管页面准入（list）+ 新建入口（add）+ 授权入口（grant）三类全局按钮；
--     行级查看/使用/编辑/删除/验证按钮全由 ACL 行内 actions 驱动（不落权限点）。
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_agent, '智能体编排', 1, 'orch', 'BasicLayout', 'lucide:network', 5);
SET @d_orch = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_agent AND `menu_name` = '智能体编排');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_orch, '单智能体', 2, 'single', 'views/wemirr/ai/agent/orch/single/index.vue', 'lucide:user-round', 1);
SET @m_orch_single = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_orch AND `menu_name` = '单智能体');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_orch_single, '单智能体列表', 3, 'agent:orch:single:list', 1),
(@m_orch_single, '单智能体新增', 3, 'agent:orch:single:add',  2),
(@m_orch_single, '单智能体授权', 3, 'agent:orch:single:grant', 3);

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_orch, '团队模式', 2, 'team', 'views/wemirr/ai/agent/orch/team/index.vue', 'lucide:users', 2);
SET @m_orch_team = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_orch AND `menu_name` = '团队模式');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_orch_team, '团队模式列表', 3, 'agent:orch:team:list', 1),
(@m_orch_team, '团队模式新增', 3, 'agent:orch:team:add',  2),
(@m_orch_team, '团队模式授权', 3, 'agent:orch:team:grant', 3);

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_orch, '目标模式', 2, 'goal', 'views/wemirr/ai/agent/orch/goal/index.vue', 'lucide:target', 3);
SET @m_orch_goal = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_orch AND `menu_name` = '目标模式');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_orch_goal, '目标模式列表', 3, 'agent:orch:goal:list', 1),
(@m_orch_goal, '目标模式新增', 3, 'agent:orch:goal:add',  2),
(@m_orch_goal, '目标模式授权', 3, 'agent:orch:goal:grant', 3);

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`) VALUES
(@d_orch, 'SOP模式', 2, 'sop', 'views/wemirr/ai/agent/orch/sop/index.vue', 'lucide:list-checks', 4);
SET @m_orch_sop = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_orch AND `menu_name` = 'SOP模式');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_orch_sop, 'SOP模式列表', 3, 'agent:orch:sop:list', 1),
(@m_orch_sop, 'SOP模式新增', 3, 'agent:orch:sop:add',  2),
(@m_orch_sop, 'SOP模式授权', 3, 'agent:orch:sop:grant', 3);

-- =====================================================================================
-- PART 10  种子：角色授权
-- =====================================================================================

-- ADMIN 授予全部菜单与权限点（新增菜单后重跑本文件即可补授权，uk_role_menu 保证幂等）
INSERT IGNORE INTO `tb_role_menu` (`role_id`, `menu_id`)
SELECT r.`role_id`, m.`menu_id` FROM `tb_role` r, `tb_menu` m WHERE r.`role_code` = 'ADMIN';

-- USER 默认只开放：首页（深度探索）+ 模型广场（模型列表/模型体验）。
-- 其余菜单按企业需要到「系统管理-角色管理」里勾，不在初始化里放大权限。
INSERT IGNORE INTO `tb_role_menu` (`role_id`, `menu_id`)
SELECT r.`role_id`, m.`menu_id` FROM `tb_role` r, `tb_menu` m
WHERE r.`role_code` = 'USER'
  AND m.`menu_id` IN (@d_home, @d_plaza,
                      (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_home AND `menu_name` = '深度探索'),
                      @m_model,
                      (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @d_plaza AND `menu_name` = '模型体验'));

-- =====================================================================================
-- PART 11  执行后自查（结果不符合就是中途有语句没跑完，检查客户端有没有吞掉报错）
-- =====================================================================================
-- 表 35 张（含知识订阅 tb_kb_subscription）；菜单 129 行 = 目录 8 + 页面 29 + 权限点 92；ADMIN 授权应覆盖这 129 行
SELECT '表数量（应为 35）' AS `自查项`, COUNT(*) AS `实际` FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE();
SELECT '菜单行数（应为 129）' AS `自查项`, COUNT(*) AS `实际` FROM `tb_menu`;
SELECT '菜单分层（应为 1:8 / 2:29 / 3:92）' AS `自查项`, `menu_type` AS `层级`, COUNT(*) AS `实际`
FROM `tb_menu` GROUP BY `menu_type` ORDER BY `menu_type`;
SELECT 'ADMIN 授权行数（应为 129）' AS `自查项`, COUNT(*) AS `实际`
FROM `tb_role_menu` rm JOIN `tb_role` r ON r.`role_id` = rm.`role_id` WHERE r.`role_code` = 'ADMIN';
