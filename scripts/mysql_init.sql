-- ============================================================================
-- QuantPulse · MySQL 初始化脚本
--
-- 用途：给 DBA 或「程序账号没有 CREATE DATABASE 权限」的部署使用。
--       程序启动时会自己 CREATE DATABASE IF NOT EXISTS + 建表，
--       所以**正常情况下这个脚本不用手工跑**；它主要是给人审阅 DDL 用的。
--
-- ★ 本脚本与 app/core/db.py 里的 MYSQL_DDL **逐字段保持一致**。
--   改任意一边都必须同步改另一边，否则「手工建库」与「程序自动建库」
--   会得到两种不同的表结构，线上排查时极难发现。
--
-- 用法：
--   mysql -u root -p < scripts/mysql_init.sql
--   mysql -u root -p quantpulse < scripts/mysql_init.sql   # 库已存在时
--
-- 之后设置环境变量：
--   QP_DB_BACKEND=mysql
--   QP_MYSQL_HOST=127.0.0.1  QP_MYSQL_PORT=3306
--   QP_MYSQL_USER=quantpulse QP_MYSQL_PASSWORD=******
--   QP_MYSQL_DB=quantpulse
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `quantpulse`
  DEFAULT CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE `quantpulse`;

-- ---------------------------------------------------------------- 用户
CREATE TABLE IF NOT EXISTS users (
  id            VARCHAR(64)  NOT NULL,
  username      VARCHAR(64)  NOT NULL COMMENT '登录名，业务层已做 3-32 字符校验',
  email         VARCHAR(190) DEFAULT '',
  pass_hash     VARCHAR(255) NOT NULL COMMENT 'pbkdf2_sha256$轮数$盐b64$哈希b64',
  role          VARCHAR(16)  NOT NULL DEFAULT 'user',
  is_active     TINYINT      NOT NULL DEFAULT 1,
  created_at    VARCHAR(19)  NOT NULL,
  last_login_at VARCHAR(19)  DEFAULT '',
  PRIMARY KEY (id),
  UNIQUE KEY uk_users_username (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- 数据集
CREATE TABLE IF NOT EXISTS datasets (
  id         VARCHAR(64)  NOT NULL,
  user_id    VARCHAR(64)  NOT NULL,
  name       VARCHAR(190) NOT NULL,
  source     VARCHAR(64)  NOT NULL,
  root       VARCHAR(512) NOT NULL,
  n_codes    INT          DEFAULT 0,
  n_rows     BIGINT       DEFAULT 0,
  start_date VARCHAR(19),
  end_date   VARCHAR(19),
  meta       MEDIUMTEXT,
  created_at VARCHAR(19)  NOT NULL,
  updated_at VARCHAR(19)  NOT NULL,
  PRIMARY KEY (id),
  KEY idx_ds_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 标的名录（数据集内每只票的行数/区间）
-- ★ `rows` 是 MySQL 8.0+ 保留字（窗口函数），必须反引号转义
CREATE TABLE IF NOT EXISTS symbols (
  dataset_id VARCHAR(64) NOT NULL,
  code       VARCHAR(32) NOT NULL,
  name       VARCHAR(64) DEFAULT '',
  `rows`     INT         DEFAULT 0,
  first_date VARCHAR(19),
  last_date  VARCHAR(19),
  PRIMARY KEY (dataset_id, code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- 因子
CREATE TABLE IF NOT EXISTS factors (
  id          VARCHAR(64)  NOT NULL,
  user_id     VARCHAR(64)  NOT NULL,
  name        VARCHAR(190) NOT NULL,
  expression  TEXT         NOT NULL,
  description TEXT,
  category    VARCHAR(64)  DEFAULT 'custom',
  direction   INT          DEFAULT 1 COMMENT '1=越大越好 -1=越小越好',
  source      VARCHAR(32)  DEFAULT 'user',
  metrics     MEDIUMTEXT   COMMENT '最近一次评估的 IC/分层结果（JSON）',
  created_at  VARCHAR(19)  NOT NULL,
  updated_at  VARCHAR(19)  NOT NULL,
  PRIMARY KEY (id),
  KEY idx_fac_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- 回测
CREATE TABLE IF NOT EXISTS backtests (
  id         VARCHAR(64)  NOT NULL,
  user_id    VARCHAR(64)  NOT NULL,
  name       VARCHAR(190) NOT NULL,
  dataset_id VARCHAR(64),
  config     MEDIUMTEXT,
  result     LONGTEXT,
  created_at VARCHAR(19)  NOT NULL,
  PRIMARY KEY (id),
  KEY idx_bt_user (user_id),
  KEY idx_bt_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- AI 配置
CREATE TABLE IF NOT EXISTS ai_configs (
  id         VARCHAR(64)  NOT NULL,
  user_id    VARCHAR(64)  NOT NULL,
  name       VARCHAR(190) NOT NULL,
  base_url   VARCHAR(512) NOT NULL,
  model      VARCHAR(190) NOT NULL,
  key_cipher TEXT         COMMENT 'Fernet 密文，明文永不落盘',
  is_active  TINYINT      DEFAULT 0,
  created_at VARCHAR(19)  NOT NULL,
  PRIMARY KEY (id),
  KEY idx_ai_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- 异步任务
CREATE TABLE IF NOT EXISTS tasks (
  id         VARCHAR(64) NOT NULL,
  user_id    VARCHAR(64) NOT NULL,
  kind       VARCHAR(64) NOT NULL,
  status     VARCHAR(16) NOT NULL DEFAULT 'queued',
  progress   DOUBLE      DEFAULT 0,
  message    TEXT,
  payload    MEDIUMTEXT,
  result     LONGTEXT,
  created_at VARCHAR(19) NOT NULL,
  updated_at VARCHAR(19) NOT NULL,
  PRIMARY KEY (id),
  KEY idx_task_user (user_id),
  KEY idx_task_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ================================================================ 交易域（v1.2）
-- 委托/持仓是"钱"的表，每一张都带 user_id，查询一律 user_id 参与 WHERE。

CREATE TABLE IF NOT EXISTS broker_configs (
  id          VARCHAR(64) PRIMARY KEY,
  user_id     VARCHAR(64) NOT NULL,
  name        VARCHAR(128) NOT NULL,
  kind        VARCHAR(16) NOT NULL,
  config_enc  MEDIUMTEXT,
  is_default  INT NOT NULL DEFAULT 0,
  created_at  VARCHAR(19) NOT NULL,
  updated_at  VARCHAR(19) NOT NULL,
  KEY idx_broker_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS strategies (
  id          VARCHAR(64) PRIMARY KEY,
  user_id     VARCHAR(64) NOT NULL,
  name        VARCHAR(128) NOT NULL,
  dataset_id  VARCHAR(64) DEFAULT '',
  broker_id   VARCHAR(64) DEFAULT '',
  config      LONGTEXT,
  status      VARCHAR(16) NOT NULL DEFAULT 'draft',
  created_at  VARCHAR(19) NOT NULL,
  updated_at  VARCHAR(19) NOT NULL,
  KEY idx_strat_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS strategy_state (
  strategy_id   VARCHAR(64) PRIMARY KEY,
  user_id       VARCHAR(64) NOT NULL,
  last_run_bar  VARCHAR(10) DEFAULT '',
  last_run_at   VARCHAR(19) DEFAULT '',
  target_json   LONGTEXT,
  peak_nav      DOUBLE DEFAULT 0,
  halt_until    VARCHAR(19) DEFAULT '',
  run_count     INT NOT NULL DEFAULT 0,
  note          TEXT,
  KEY idx_state_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS orders (
  id          VARCHAR(64) PRIMARY KEY,
  user_id     VARCHAR(64) NOT NULL,
  strategy_id VARCHAR(64) DEFAULT '',
  broker_id   VARCHAR(64) DEFAULT '',
  code        VARCHAR(32) NOT NULL,
  side        VARCHAR(8) NOT NULL,
  qty         DOUBLE NOT NULL,
  price       DOUBLE DEFAULT 0,
  filled      DOUBLE NOT NULL DEFAULT 0,
  avg_price   DOUBLE DEFAULT 0,
  fee         DOUBLE DEFAULT 0,
  status      VARCHAR(16) NOT NULL DEFAULT 'new',
  broker_oid  VARCHAR(64) DEFAULT '',
  reason      TEXT,
  created_at  VARCHAR(19) NOT NULL,
  updated_at  VARCHAR(19) NOT NULL,
  KEY idx_order_user (user_id),
  KEY idx_order_strat (strategy_id),
  KEY idx_order_ts (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS positions (
  id           VARCHAR(64) PRIMARY KEY,
  user_id      VARCHAR(64) NOT NULL,
  broker_id    VARCHAR(64) NOT NULL,
  code         VARCHAR(32) NOT NULL,
  qty          DOUBLE NOT NULL,
  avail_qty    DOUBLE NOT NULL DEFAULT 0,
  cost         DOUBLE DEFAULT 0,
  last_price   DOUBLE DEFAULT 0,
  market_value DOUBLE DEFAULT 0,
  updated_at   VARCHAR(19) NOT NULL,
  KEY idx_pos_user (user_id),
  KEY idx_pos_broker (broker_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS equity_curve (
  id           VARCHAR(64) PRIMARY KEY,
  user_id      VARCHAR(64) NOT NULL,
  strategy_id  VARCHAR(64) NOT NULL,
  ts           VARCHAR(19) NOT NULL,
  nav          DOUBLE NOT NULL,
  cash         DOUBLE DEFAULT 0,
  market_value DOUBLE DEFAULT 0,
  KEY idx_eq_strat (strategy_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS journal (
  id          VARCHAR(64) PRIMARY KEY,
  user_id     VARCHAR(64) NOT NULL,
  strategy_id VARCHAR(64) DEFAULT '',
  ts          VARCHAR(19) NOT NULL,
  level       VARCHAR(16) NOT NULL DEFAULT 'info',
  event       VARCHAR(64) NOT NULL,
  detail      MEDIUMTEXT,
  KEY idx_journal_str (strategy_id),
  KEY idx_journal_ts (ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------- 可选：最小权限账号
-- 生产环境建议单独建一个只有本库权限的账号，不要用 root 跑应用。
-- CREATE USER 'quantpulse'@'%' IDENTIFIED BY '换成你自己的强密码';
-- GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, INDEX, ALTER
--   ON `quantpulse`.* TO 'quantpulse'@'%';
-- FLUSH PRIVILEGES;

SELECT 'QuantPulse schema ready' AS status;