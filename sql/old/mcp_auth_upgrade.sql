-- =====================================================================================
-- MCP 连接认证能力升级：tb_mcp_server 补认证列 + 新建 tb_mcp_credential
--
-- 用途：已经跑过 v2_init.sql（或 sql/old/ 里的历史升级脚本）的旧库用本文件补结构。
--       全新初始化直接跑 sql/v2_init.sql，不必跑本文件。
-- 幂等：可反复执行。改列不存在才加（MySQL 不支持 ADD COLUMN IF NOT EXISTS）。
--
-- 为什么需要这几列：改造前 MCP 只能靠 url/env 里写死的 token 认证，而 workbuddy 连接器
-- 实测有 5 类认证形态（静态 header 注入 / URL 模板 / 平台代持 / OAuth 2.1 授权码+PKCE /
-- 设备码扫码）。后三类带 TTL，必须能存 token、能判过期、能自动续期，所以另起一张凭证表。
-- 认证方式的语义与取值口径见 service/service_workflow/services/mcp_auth.py 文件头。
-- =====================================================================================

-- ---------------------------------------------------------------------
-- 表存在性判定：空库（还没建 tb_mcp_server）不该跑本文件，下面的语句全部跳过并提示。
-- ---------------------------------------------------------------------
SET @t_mcp = (SELECT COUNT(*) FROM information_schema.TABLES
              WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'tb_mcp_server');

SET @sql = IF(@t_mcp = 0,
    "SELECT '本库没有 tb_mcp_server：空库请改跑 sql/v2_init.sql 全量初始化' AS msg",
    "SELECT '开始补 tb_mcp_server 认证列' AS msg");
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- ---------------------------------------------------------------------
-- 锚点列：比本脚本更早的库可能连 description 都还没补（见 sql/old/mcp_description.sql），
-- 硬写 AFTER `description` 会让第一条 ALTER 直接失败，所以先探一下再拼。
-- ---------------------------------------------------------------------
SET @after_desc = IF(EXISTS(SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME = 'description'),
       'AFTER `description`', '');

-- ---------------------------------------------------------------------
-- ① tb_mcp_server 补 4 列（逐列判定，中途失败重跑不会重复加列）
--    后三列的锚点是本脚本刚加的那批，必定存在，不必再探
-- ---------------------------------------------------------------------
SET @sql = IF(@t_mcp = 0, "SELECT '跳过' AS msg",
    IF(EXISTS(SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME = 'auth_type'),
       "SELECT 'auth_type 已存在，跳过' AS msg",
       CONCAT("ALTER TABLE `tb_mcp_server` ADD COLUMN `auth_type` VARCHAR(16) NOT NULL DEFAULT 'NONE'
            COMMENT '认证方式 NONE/STATIC/OAUTH/DEVICE' ", @after_desc)));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql = IF(@t_mcp = 0, "SELECT '跳过' AS msg",
    IF(EXISTS(SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME = 'auth_config'),
       "SELECT 'auth_config 已存在，跳过' AS msg",
       "ALTER TABLE `tb_mcp_server` ADD COLUMN `auth_config` TEXT DEFAULT NULL
            COMMENT '认证声明 JSON（表单字段、header/query 映射、OAuth 端点覆盖）' AFTER `auth_type`"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql = IF(@t_mcp = 0, "SELECT '跳过' AS msg",
    IF(EXISTS(SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME = 'auth_secret'),
       "SELECT 'auth_secret 已存在，跳过' AS msg",
       "ALTER TABLE `tb_mcp_server` ADD COLUMN `auth_secret` TEXT DEFAULT NULL
            COMMENT '连接级共享凭证值 JSON（绝不下发前端）' AFTER `auth_config`"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql = IF(@t_mcp = 0, "SELECT '跳过' AS msg",
    IF(EXISTS(SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME = 'auth_scope'),
       "SELECT 'auth_scope 已存在，跳过' AS msg",
       "ALTER TABLE `tb_mcp_server` ADD COLUMN `auth_scope` VARCHAR(8) NOT NULL DEFAULT 'SHARED'
            COMMENT '凭证归属 SHARED-连接级共用 / USER-每人一份' AFTER `auth_secret`"));
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- ---------------------------------------------------------------------
-- ② 凭证表（CREATE TABLE IF NOT EXISTS 自身幂等，不依赖 tb_mcp_server 是否存在）
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `tb_mcp_credential` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '主键',
    `mcp_id` BIGINT UNSIGNED NOT NULL COMMENT 'tb_mcp_server.id',
    `user_id` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '凭证归属用户 0-连接级',
    `auth_type` VARCHAR(16) NOT NULL DEFAULT 'OAUTH' COMMENT '来源认证方式 OAUTH/DEVICE/STATIC',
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

-- ---------------------------------------------------------------------
-- ③ 执行后自查：列数与表存在性一次看全（预期 auth 列 4 个、凭证表 1 张）
-- ---------------------------------------------------------------------
SELECT (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'tb_mcp_server' AND COLUMN_NAME IN
            ('auth_type', 'auth_config', 'auth_secret', 'auth_scope')) AS auth_columns,
       (SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'tb_mcp_credential') AS credential_table;
