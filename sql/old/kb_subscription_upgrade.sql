-- =====================================================================================
-- kb_subscription_upgrade.sql  知识订阅（tb_kb_subscription）本次提交的 SQL 增量
--
-- 用途：已经跑过旧版 v2_init.sql、库里已有知识库菜单但没有「知识订阅」页时用。
--       全新初始化直接跑最新的 sql/v2_init.sql，不必跑本文件。
-- 幂等：可反复执行。建表 CREATE TABLE IF NOT EXISTS；菜单靠 uk_parent_name
--       (parent_id, menu_name) + INSERT IGNORE 去重；ADMIN 授权靠 uk_role_menu 去重。
-- 必须整份在同一连接里执行（用 @会话变量记父菜单 id）。
--
-- 本次新增：把「某 owner 的知识库检索能力」对外暴露成 REST/MCP 的订阅配置。
--   ① 建表 tb_kb_subscription（token 不过期，只认 ACTIVE/REVOKED）
--      + 补列 kb_scope_mode（FIXED=定死开放范围 / DISCOVER=agent 自选范围）
--   ② 知识库目录下加「知识订阅」页面菜单（sort=5）
--   ③ 该页下加 4 个按钮权限点 ai:kb:sub:list/add/edit/delete
--   ④ ADMIN 补授权
--   ⑤ 执行后自查
-- =====================================================================================

-- ---------------------------------------------------------------------
-- ① 建表（结构与 v2_init.sql 2.6 节完全一致）
-- ---------------------------------------------------------------------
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

-- ---------------------------------------------------------------------
-- ①-b 补列 kb_scope_mode（MySQL 的 ADD COLUMN 不支持 IF NOT EXISTS，
--      用信息模式预检查 + prepared 语句幂等；表早已建好但缺这列时补上）
-- ---------------------------------------------------------------------
SET @col_exists = (SELECT COUNT(*) FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_kb_subscription'
      AND COLUMN_NAME = 'kb_scope_mode');
SET @ddl = IF(@col_exists = 0,
    'ALTER TABLE `tb_kb_subscription` ADD COLUMN `kb_scope_mode` VARCHAR(16) NOT NULL DEFAULT ''FIXED'' COMMENT ''FIXED=定死开放范围(限 kb_ids) / DISCOVER=agent 自选(owner 可见库)'' AFTER `kb_ids`',
    'SELECT 1');
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- ---------------------------------------------------------------------
-- ② 知识库目录 id（老库里应已存在「知识库」一级目录）
-- ---------------------------------------------------------------------
SET @d_kb = (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = 0 AND `menu_name` = '知识库');

-- ---------------------------------------------------------------------
-- ③ 页面菜单 + 4 个按钮权限点（父级 @d_kb 为空时整批跳过，不误挂到 NULL 父级）
-- ---------------------------------------------------------------------
INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `path`, `component`, `icon`, `sort`)
SELECT @d_kb, '知识订阅', 2, 'subscribe', 'views/wemirr/ai/rag/subscribe/index.vue', 'lucide:rss', 5
WHERE @d_kb IS NOT NULL;

SET @m_kb_subscribe = (SELECT `menu_id` FROM `tb_menu`
                       WHERE `parent_id` = @d_kb AND `menu_name` = '知识订阅');

INSERT IGNORE INTO `tb_menu` (`parent_id`, `menu_name`, `menu_type`, `perm`, `sort`) VALUES
(@m_kb_subscribe, '订阅查询', 3, 'ai:kb:sub:list',   1),
(@m_kb_subscribe, '订阅新增', 3, 'ai:kb:sub:add',    2),
(@m_kb_subscribe, '订阅编辑', 3, 'ai:kb:sub:edit',   3),
(@m_kb_subscribe, '订阅删除', 3, 'ai:kb:sub:delete', 4);

-- ---------------------------------------------------------------------
-- ④ ADMIN 补授权：新菜单/权限点授给超管（uk_role_menu 幂等）
-- ---------------------------------------------------------------------
INSERT IGNORE INTO `tb_role_menu` (`role_id`, `menu_id`)
SELECT r.`role_id`, m.`menu_id`
FROM `tb_role` r
JOIN `tb_menu` m ON m.`menu_id` = @m_kb_subscribe
        OR m.`parent_id` = @m_kb_subscribe
        OR m.`menu_id` = @d_kb
WHERE r.`role_code` = 'ADMIN';

-- ---------------------------------------------------------------------
-- ⑤ 执行后自查
--    期望：表存在 = 1；订阅页面菜单 = 1；按钮权限点 = 4；ADMIN 已授权这批 = >=5
-- ---------------------------------------------------------------------
SELECT 'tb_kb_subscription 是否存在（应为 1）' AS `自查项`,
       COUNT(*) AS `实际` FROM information_schema.TABLES
       WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_kb_subscription';
SELECT '知识订阅页面菜单（应为 1）' AS `自查项`, COUNT(*) AS `实际` FROM `tb_menu`
       WHERE `parent_id` = @d_kb AND `menu_name` = '知识订阅';
SELECT '知识订阅按钮权限（应为 4）' AS `自查项`, COUNT(*) AS `实际` FROM `tb_menu`
       WHERE `parent_id` = @m_kb_subscribe AND `menu_type` = 3;
SELECT 'ADMIN 对订阅批次的授权（应 >= 5）' AS `自查项`, COUNT(*) AS `实际`
FROM `tb_role_menu` rm JOIN `tb_role` r ON r.`role_id` = rm.`role_id`
WHERE r.`role_code` = 'ADMIN'
  AND (rm.`menu_id` = @m_kb_subscribe
       OR rm.`menu_id` IN (SELECT `menu_id` FROM `tb_menu` WHERE `parent_id` = @m_kb_subscribe));
