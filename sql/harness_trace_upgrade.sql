-- =====================================================================================
-- harness_trace_upgrade.sql  深度探索执行链路（span 溯源）老库升级脚本
--
-- 用途：库里已有 tb_harness_message（跑过 v2_init.sql 或 orch_upgrade.sql），只想补
--       「执行链路溯源」这一增量时用。全新初始化直接跑 v2_init.sql（PART 7.2/7.3 已含
--       本次全部结构），不必跑本文件。
--
-- 幂等：可反复执行。列存在与否用 information_schema 兜（MySQL 不支持 ADD COLUMN IF NOT
--       EXISTS），建表用 CREATE TABLE IF NOT EXISTS。第二遍跑应当全是「已存在，跳过」。
-- 必须整份在同一个连接里执行：@sql / @c_exist 都是会话变量，换连接就取不到值
--       （PREPARE 会拿 NULL 语句报错）。
--
-- 与 v2_init.sql 对齐：tb_harness_message.trace_summary + PART 7.3 tb_harness_trace_step
--   （含 agent_label / tool_label 两个展示名列：链路面板显示智能体自定义名与模型写的工具用途）。
--
-- 共三段：
--   ① tb_harness_message 加 trace_summary 一列（轮级汇总，列表/气泡一次读）
--   ② 新建 tb_harness_trace_step（span 明细，一行一个 span，worker 收尾时写）
--   ③ 执行后自查
--
-- 存量数据不迁移：改造之前跑完的轮次本来就没有 span 原料（ToolResult*/ModelCall* 事件
-- 当时没被消费），刷新会话时按老口径回放（整段思考 + 入参轨迹），不影响正常查看。
--
-- 发布顺序：**本文件先跑、再发代码**。ORM（HarnessTraceStep）已把 agent_label /
--   tool_label 写进 SELECT 与 bulk INSERT，库里缺列会让整轮 span 静默丢失（写入侧
--   catch 住只记 warning）、链路面板「暂无明细」——先加列对旧代码无害，反过来不行。
-- =====================================================================================

-- ---------------------------------------------------------------------
-- ① tb_harness_message 增加 trace_summary 列
--    表本身不存在（空库）则只打印提示、不执行 ALTER，避免 1146 中断整份脚本。
--    列位 AFTER `orch_config_id` 只在orch_config_id 存在时才拼上：更老的库可能
--    还没跑过 sql/orch_upgrade.sql，硬写 AFTER 会报 1054。
-- ---------------------------------------------------------------------
SET @t_hm = (SELECT COUNT(*) FROM information_schema.TABLES
             WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_message');
SET @c_orch = (SELECT COUNT(*) FROM information_schema.COLUMNS
               WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_message' AND COLUMN_NAME = 'orch_config_id');
SET @c_exist = (SELECT COUNT(*) FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_message' AND COLUMN_NAME = 'trace_summary');

SET @sql = IF(@t_hm = 0,
    "SELECT '本库没有 tb_harness_message：空库请改跑 sql/v2_init.sql 全量初始化' AS msg",
    IF(@c_exist = 0,
       CONCAT("ALTER TABLE `tb_harness_message` ADD COLUMN `trace_summary` JSON COMMENT '本轮执行链路汇总（span 明细见 tb_harness_trace_step；worker 收尾的 finally 里独立回写，不经 finish_turn）'",
              IF(@c_orch = 1, " AFTER `orch_config_id`", "")),
       "SELECT 'trace_summary 已存在，跳过' AS msg"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- ---------------------------------------------------------------------
-- ② 执行链路 span 明细表（对齐 service_harness/models/harness_entity.HarnessTraceStep）
--    写入方只有 arq worker（harness_trace.persist_turn_trace：先按 turn_id 删旧行再批量插，
--    所以 uk 到 turn_id+span_id 即可，不做外键——一轮上万行时外键检查是白付的成本，
--    级联清理由 delete_session 与 session_id 索引负责）。
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `tb_harness_trace_step` (
    `id`                 BIGINT       NOT NULL AUTO_INCREMENT,
    `turn_id`            VARCHAR(64)  NOT NULL COMMENT '轮次 UUID（= tb_harness_message.turn_id）',
    `session_id`         BIGINT       NOT NULL COMMENT '会话 id（冗余，按会话清理用）',
    `seq`                INT          NOT NULL DEFAULT 0 COMMENT '轮内到达序（回放与列表排序的唯一依据：同毫秒到达的事件靠它定序，不按时间戳排）',
    `span_id`            VARCHAR(64)  NOT NULL COMMENT 'span 标识：TOOL=tool_call_id，MODEL=m{所属AGENT.seq}_{iteration}，AGENT=a{reply_id 前 12 位}',
    `parent_span_id`     VARCHAR(64)  COMMENT '父 span（AGENT 为根 NULL；TOOL 挂该 reply 内最近一个已结束的 MODEL，没有则挂 AGENT）',
    `kind`               VARCHAR(16)  NOT NULL COMMENT 'AGENT/MODEL/TOOL',
    `agent_name`         VARCHAR(128) COMMENT '参与者归属（编排一轮多 Agent，取自 ReplyStartEvent.name：leader_x/member_x_i/executor_x…）',
    `agent_label`        VARCHAR(128) COMMENT '参与者展示名（编排配置里的自定义名/角色名；空=老行，前端回落 agent_name）',
    `reply_id`           VARCHAR(64)  COMMENT 'agentscope 回复 id（一次 reply 一段）',
    `iteration`          INT          NOT NULL DEFAULT 0 COMMENT '该回复内第几轮 ReAct（MODEL 自增计数；TOOL 继承所属 MODEL）',
    `tool_name`          VARCHAR(128) COMMENT '工具名（仅 TOOL；present_output 不落 span）',
    `tool_label`         VARCHAR(256) COMMENT '工具展示名（仅 TOOL）模型在入参 purpose 里写的那句用途说明（整句入库，列宽比 agent_label 大），空=没填',
    `model_name`         VARCHAR(128) COMMENT '模型名（仅 MODEL）',
    `arguments`          MEDIUMTEXT   COMMENT '工具入参全文（仅 TOOL，超 8000 字符截断）',
    `thinking`           MEDIUMTEXT   COMMENT '该次模型调用期间的思考增量（仅 MODEL；整段全文另在 message.thinking）',
    `result_text`        MEDIUMTEXT   COMMENT '工具结果文本（仅 TOOL，超 4000 字符截断并置 truncated）',
    `result_state`       VARCHAR(16)  COMMENT '工具结果状态（仅 TOOL）success/error/interrupted/denied',
    `sources`            JSON         COMMENT '检索命中来源（仅 kb_search）[{kb,kb_id,doc,doc_id,chunk_id,chunk_index,chunk_type,title_path,page_num,score,recall,graph_entity}]，故意不含 content',
    `truncated`          INT          NOT NULL DEFAULT 0 COMMENT 'result_text 是否被裁剪 0-否 1-是',
    `input_tokens`       INT          NOT NULL DEFAULT 0 COMMENT '仅 MODEL（provider 未上报时为 0，汇总里 tokensUnknown=true）',
    `output_tokens`      INT          NOT NULL DEFAULT 0,
    `cache_input_tokens` INT          NOT NULL DEFAULT 0,
    `duration_ms`        INT          NOT NULL DEFAULT 0 COMMENT '耗时（MODEL：Start→End；TOOL：ToolResultStart→End 的真执行段）',
    `started_at`         DATETIME(3)  COMMENT '开始时刻（worker 本机时钟）',
    `finished_at`        DATETIME(3)  COMMENT '结束时刻（报错/被停的半截轮次可能为 NULL）',
    `error`              TEXT         COMMENT '该步失败原因（MODEL finished_reason≠completed / TOOL state≠success）',
    `create_time`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_hts_span` (`turn_id`, `span_id`),
    KEY `idx_hts_tool` (`tool_name`, `create_time`),
    KEY `idx_hts_session` (`session_id`, `id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='深度探索-执行链路 span 明细';

-- ---------------------------------------------------------------------
-- ②b 自愈：早期版本本文件建的 step 表若少列/少索引，逐条补齐
--     （CREATE TABLE IF NOT EXISTS 不会改动已存在的表，而 ORM 少一列就是 Unknown column）
-- ---------------------------------------------------------------------
SET @t_hts = (SELECT COUNT(*) FROM information_schema.TABLES
              WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step');

SET @c_exist = (SELECT COUNT(*) FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND INDEX_NAME = 'idx_hts_tool');
SET @sql = IF(@t_hts = 0,
    "SELECT 'tb_harness_trace_step 未建成（空库请改跑 v2_init.sql），跳过自愈' AS msg",
    IF(@c_exist = 0,
       "ALTER TABLE `tb_harness_trace_step` ADD INDEX `idx_hts_tool` (`tool_name`, `create_time`)",
       "SELECT 'idx_hts_tool 已存在，跳过' AS msg"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @c_exist = (SELECT COUNT(*) FROM information_schema.STATISTICS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND INDEX_NAME = 'idx_hts_session');
SET @sql = IF(@t_hts = 1 AND @c_exist = 0,
    "ALTER TABLE `tb_harness_trace_step` ADD INDEX `idx_hts_session` (`session_id`, `id`)",
    "SELECT 'idx_hts_session 已存在或表未建，跳过' AS msg");
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- 参与者展示名列（本文件早期版本建的表没有）：补列不动存量行，老行保持 NULL 由前端回落技术名
SET @c_exist = (SELECT COUNT(*) FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND COLUMN_NAME = 'agent_label');
SET @sql = IF(@t_hts = 0,
    "SELECT 'tb_harness_trace_step 未建，跳过 agent_label 自愈' AS msg",
    IF(@c_exist = 0,
       "ALTER TABLE `tb_harness_trace_step` ADD COLUMN `agent_label` VARCHAR(128) COMMENT '参与者展示名（编排配置里的自定义名/角色名；空=老行，前端回落 agent_name）' AFTER `agent_name`",
       "SELECT 'agent_label 已存在，跳过' AS msg"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- tool_label 宽度对齐 purpose 侧上限（200）：已存在但只有 128 的库一并放宽，否则整句被截
SET @c_exist = (SELECT COUNT(*) FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND COLUMN_NAME = 'tool_label');
SET @c_len = (SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS
              WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND COLUMN_NAME = 'tool_label');
SET @sql = IF(@t_hts = 0,
    "SELECT 'tb_harness_trace_step 未建，跳过 tool_label 自愈' AS msg",
    IF(@c_exist = 0,
       "ALTER TABLE `tb_harness_trace_step` ADD COLUMN `tool_label` VARCHAR(256) COMMENT '工具展示名（仅 TOOL）模型在入参 purpose 里写的那句用途说明（整句入库，列宽比 agent_label 大），空=没填' AFTER `tool_name`",
       IF(@c_len < 256,
          "ALTER TABLE `tb_harness_trace_step` MODIFY COLUMN `tool_label` VARCHAR(256) NULL COMMENT '工具展示名（仅 TOOL）模型在入参 purpose 里写的那句用途说明（整句入库，列宽比 agent_label 大），空=没填'",
          "SELECT 'tool_label 已存在且宽度足够，跳过' AS msg")));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- ---------------------------------------------------------------------
-- ③ 执行后自查
-- ---------------------------------------------------------------------
SELECT 'trace_summary 列（应为 1）' AS `自查项`, COUNT(*) AS `实际` FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_message' AND COLUMN_NAME = 'trace_summary';
SELECT 'tb_harness_trace_step 表（应为 1）' AS `自查项`, COUNT(*) AS `实际` FROM information_schema.TABLES
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step';
SELECT 'span 表列数（应为 28）' AS `自查项`, COUNT(*) AS `实际` FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step';
SELECT 'span 表索引数（应为 4：PRIMARY+uk+2 个 KEY）' AS `自查项`, COUNT(DISTINCT INDEX_NAME) AS `实际`
  FROM information_schema.STATISTICS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step';
SELECT 'tool_label 列宽（应为 256）' AS `自查项`, IFNULL(MAX(CHARACTER_MAXIMUM_LENGTH), 0) AS `实际`
  FROM information_schema.COLUMNS
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_harness_trace_step' AND COLUMN_NAME = 'tool_label';
