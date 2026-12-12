SET NAMES utf8mb4;

-- 商城侧最小表结构（干净机器演示用）
--
-- 背景：客服侧只会由 mysql.init_schema 建 tickets/refunds/appointments 等表；
-- 订单查询、物流查询、退款资格依赖的 orders / order_item / logistics / payment /
-- user_address / user / sku 来自既有商城库。干净机器没有这些表，演示会直接 NOT_FOUND。
--
-- 本文件只负责“能演示”所需的最小列，不替代真实商城库：
--   * 字段与 agent/tools/order_service.py 的 SQL、admin/repo.py 的用户查询保持一致；
--   * 金额/状态码语义见 order_service.py 的 ORDER_STATUS_TEXT / LOGISTICS_STATUS_TEXT；
--   * 全部 CREATE TABLE IF NOT EXISTS，可重复执行，不会覆盖真实库结构。
--
-- 生产接入既有商城库时：不要执行本文件，改为挂载/指向现有库，见 docs/DEPLOY.md。

CREATE TABLE IF NOT EXISTS `user` (
  id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  username      VARCHAR(64)     NOT NULL,
  password_hash VARCHAR(255)    DEFAULT NULL,
  nickname      VARCHAR(64)     DEFAULT NULL,
  gender        TINYINT         NOT NULL DEFAULT 0 COMMENT '0 未知 / 1 男 / 2 女',
  age           TINYINT UNSIGNED DEFAULT NULL,
  phone         VARCHAR(20)     DEFAULT NULL,
  status        TINYINT         NOT NULL DEFAULT 1 COMMENT '0 禁用 / 1 正常',
  created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_user_username (username),
  KEY idx_user_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用业务用户';

CREATE TABLE IF NOT EXISTS sku (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  sku_no       VARCHAR(64)     NOT NULL,
  product_name VARCHAR(255)    NOT NULL,
  price        DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  stock        INT             NOT NULL DEFAULT 0,
  status       TINYINT         NOT NULL DEFAULT 1 COMMENT '0 下架 / 1 在售',
  created_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_sku_no (sku_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用商品 SKU';

CREATE TABLE IF NOT EXISTS user_address (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  user_id        BIGINT UNSIGNED NOT NULL,
  receiver_name  VARCHAR(64)     NOT NULL,
  receiver_phone VARCHAR(20)     NOT NULL,
  province       VARCHAR(32)     NOT NULL DEFAULT '',
  city           VARCHAR(32)     NOT NULL DEFAULT '',
  district       VARCHAR(32)     NOT NULL DEFAULT '',
  detail_address VARCHAR(255)    NOT NULL DEFAULT '',
  is_default     TINYINT         NOT NULL DEFAULT 0,
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_address_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用收货地址';

CREATE TABLE IF NOT EXISTS orders (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  order_no        VARCHAR(32)     NOT NULL,
  user_id         BIGINT UNSIGNED NOT NULL,
  address_id      BIGINT UNSIGNED DEFAULT NULL,
  status          TINYINT         NOT NULL DEFAULT 0 COMMENT '0 待支付 / 1 已支付 / 2 已发货 / 3 已签收 / 4 已取消 / 5 退款中',
  total_amount    DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  discount_amount DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  freight         DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  pay_amount      DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  payment_method  TINYINT         DEFAULT NULL COMMENT '1 支付宝 / 2 微信 / 3 银行卡',
  created_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_orders_order_no (order_no),
  KEY idx_orders_user (user_id),
  KEY idx_orders_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用订单主表（refunds 外键依赖此表）';

CREATE TABLE IF NOT EXISTS order_item (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  order_id     BIGINT UNSIGNED NOT NULL,
  sku_id       BIGINT UNSIGNED DEFAULT NULL,
  product_name VARCHAR(255)    NOT NULL,
  spec_json    JSON            DEFAULT NULL,
  price        DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  quantity     INT             NOT NULL DEFAULT 1,
  total_amount DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  created_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_item_order (order_id),
  KEY idx_item_sku (sku_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用订单明细';

CREATE TABLE IF NOT EXISTS payment (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  pay_no         VARCHAR(64)     NOT NULL,
  order_id       BIGINT UNSIGNED NOT NULL,
  amount         DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  payment_method TINYINT         DEFAULT NULL,
  status         TINYINT         NOT NULL DEFAULT 1 COMMENT '0 待支付 / 1 已支付',
  paid_at        DATETIME        DEFAULT NULL,
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_payment_no (pay_no),
  KEY idx_payment_order (order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用支付流水';

CREATE TABLE IF NOT EXISTS logistics (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  order_id     BIGINT UNSIGNED NOT NULL,
  logistics_no VARCHAR(64)     NOT NULL,
  carrier      VARCHAR(32)     NOT NULL DEFAULT '',
  status       TINYINT         NOT NULL DEFAULT 0 COMMENT '0 待揽收 / 1 运输中 / 2 派送中 / 3 已签收 / 4 物流异常',
  freight      DECIMAL(10,2)   NOT NULL DEFAULT 0.00,
  shipped_at   DATETIME        DEFAULT NULL,
  delivered_at DATETIME        DEFAULT NULL,
  created_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_logistics_no (logistics_no),
  KEY idx_logistics_order (order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='演示用物流单';
