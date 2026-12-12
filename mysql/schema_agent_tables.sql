SET NAMES utf8mb4;

-- 客服 Agent 业务表（agent_cs_shop 原库只有商城表，这里补建客服侧 6 张表）
-- 全部 CREATE TABLE IF NOT EXISTS，可重复执行
-- 注意：orders.id 是 BIGINT UNSIGNED，外键必须严格同类型，否则报 errno 3780

-- 工单主表
CREATE TABLE IF NOT EXISTS tickets (
  ticket_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  ticket_no        VARCHAR(32)     NOT NULL,
  user_id          VARCHAR(64)     NOT NULL,
  session_id       VARCHAR(64)     NOT NULL DEFAULT '',
  intent           VARCHAR(32)     NOT NULL,
  summary          VARCHAR(2000)   NOT NULL,
  priority         ENUM('low','normal','high','urgent') NOT NULL DEFAULT 'normal',
  status           ENUM('new','processing','resolved','closed') NOT NULL DEFAULT 'new',
  related_order_id VARCHAR(32)     DEFAULT NULL,
  assignee         VARCHAR(64)     DEFAULT NULL,
  created_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  closed_at        DATETIME        DEFAULT NULL,
  PRIMARY KEY (ticket_id),
  UNIQUE KEY uk_ticket_no (ticket_no),
  KEY idx_ticket_user (user_id),
  KEY idx_ticket_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 工单流转事件（坐席可见完整 trace）
CREATE TABLE IF NOT EXISTS ticket_events (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  ticket_id   BIGINT UNSIGNED NOT NULL,
  event_type  VARCHAR(32)     NOT NULL,
  from_status VARCHAR(16)     DEFAULT NULL,
  to_status   VARCHAR(16)     DEFAULT NULL,
  operator    VARCHAR(64)     DEFAULT NULL,
  detail      TEXT,
  created_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_event_ticket (ticket_id),
  CONSTRAINT fk_event_ticket FOREIGN KEY (ticket_id)
    REFERENCES tickets (ticket_id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 退款申请
CREATE TABLE IF NOT EXISTS refunds (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  refund_no   VARCHAR(32)     NOT NULL,
  order_id    BIGINT UNSIGNED NOT NULL,
  order_no    VARCHAR(32)     NOT NULL,
  user_id     BIGINT UNSIGNED DEFAULT NULL,
  amount      DECIMAL(10,2)   NOT NULL,
  refund_type ENUM('refund_only','return_refund') NOT NULL DEFAULT 'refund_only',
  reason      VARCHAR(500)    NOT NULL,
  status      ENUM('pending','approved','rejected','refunded') NOT NULL DEFAULT 'pending',
  idempotency_key VARCHAR(64) DEFAULT NULL COMMENT '幂等键：同单同键只落一笔',
  open_flag   TINYINT GENERATED ALWAYS AS
              (CASE WHEN status IN ('pending','approved') THEN 1 ELSE NULL END) STORED
              COMMENT '未结退款标记（仅 pending/approved 为 1）',
  created_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_refund_no (refund_no),
  UNIQUE KEY uk_refund_open (order_no, open_flag),
  UNIQUE KEY uk_refund_idem (order_no, idempotency_key),
  KEY idx_refund_order (order_id),
  KEY idx_refund_order_no (order_no),
  CONSTRAINT fk_refund_order FOREIGN KEY (order_id)
    REFERENCES orders (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 转人工记录
CREATE TABLE IF NOT EXISTS handoff_records (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  handoff_id   VARCHAR(32)     NOT NULL,
  session_id   VARCHAR(64)     NOT NULL,
  user_id      VARCHAR(64)     NOT NULL,
  reason       VARCHAR(500)    NOT NULL,
  confidence   DECIMAL(4,3)    NOT NULL DEFAULT 0.000,
  context_json JSON,
  queue        VARCHAR(32)     NOT NULL DEFAULT 'human_cs',
  status       ENUM('queued','taken','closed') NOT NULL DEFAULT 'queued',
  assigned_agent VARCHAR(64)   DEFAULT NULL COMMENT '接管该会话的坐席工号',
  created_at   DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_handoff_id (handoff_id),
  KEY idx_handoff_session (session_id),
  KEY idx_handoff_assigned (assigned_agent),
  KEY idx_handoff_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS user_sessions (
  session_token CHAR(32)      NOT NULL COMMENT '128bit 随机短码（服务端签发）',
  user_id       VARCHAR(64)   NOT NULL COMMENT '业务用户标识',
  account       VARCHAR(64)   NOT NULL,
  role          VARCHAR(16)   NOT NULL,
  created_at    DATETIME      NOT NULL,
  last_seen_at  DATETIME      NOT NULL,
  expires_at    DATETIME      NOT NULL,
  business_session_id VARCHAR(64) NULL COMMENT '最近一次业务会话号（刷新恢复）',
  ui_state_json MEDIUMTEXT    NULL COMMENT 'UI 页面/筛选状态（JSON，刷新恢复）',
  PRIMARY KEY (session_token),
  KEY idx_user_sessions_user (user_id),
  KEY idx_user_sessions_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户端登录会话（身份唯一来源）';

-- 预约（对应 reschedule_appointment 工具，原库无此业务表）
CREATE TABLE IF NOT EXISTS appointments (
  appointment_id VARCHAR(32)  NOT NULL,
  user_id        VARCHAR(64)  NOT NULL,
  service_type   VARCHAR(32)  NOT NULL,
  scheduled_at   DATETIME     NOT NULL,
  status         ENUM('pending','booked','cancelled','done') NOT NULL DEFAULT 'booked',
  store_id       VARCHAR(32)  DEFAULT NULL,
  remark         VARCHAR(500) DEFAULT NULL,
  created_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (appointment_id),
  KEY idx_appt_user (user_id),
  KEY idx_appt_time (scheduled_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 会话消息（用户 / AI / 人工坐席共用，支持用户端轮询人工回复）
CREATE TABLE IF NOT EXISTS session_messages (
  id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  session_id    VARCHAR(64)     NOT NULL,
  user_id       VARCHAR(64)     NOT NULL,
  sender_type   ENUM('user','agent','human') NOT NULL,
  sender_id     VARCHAR(64)     DEFAULT NULL,
  content       TEXT            NOT NULL,
  client_msg_id VARCHAR(64)     NOT NULL,
  created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_session_client_msg (session_id, client_msg_id),
  KEY idx_session_msg_time (session_id, id),
  KEY idx_msg_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 一次性确认令牌（与 utils/token_store.py 保持一致；Redis 可用时优先走 Redis）
CREATE TABLE IF NOT EXISTS confirm_tokens (
  token       VARCHAR(64)  NOT NULL,
  action      VARCHAR(64)  NOT NULL,
  payload     TEXT         NOT NULL,
  user_id     VARCHAR(64)  NOT NULL,
  session_id  VARCHAR(64)  NOT NULL,
  expire_at   DATETIME(3)  NOT NULL,
  created_at  DATETIME(3)  NOT NULL,
  PRIMARY KEY (token),
  KEY idx_confirm_expire (expire_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 预约变更事件
CREATE TABLE IF NOT EXISTS appointment_events (
  id             BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  appointment_id VARCHAR(32)     NOT NULL,
  event_type     VARCHAR(32)     NOT NULL,
  before_value   VARCHAR(255)    DEFAULT NULL,
  after_value    VARCHAR(255)    DEFAULT NULL,
  remark         VARCHAR(500)    DEFAULT NULL,
  created_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_appt_event (appointment_id),
  CONSTRAINT fk_appt_event FOREIGN KEY (appointment_id)
    REFERENCES appointments (appointment_id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 业务会话登记（FastAPI 对话入口）：归属 / TTL / 关闭语义
-- 与 user_sessions 分离：登录态 12h 鉴权凭证，业务会话 24h 可续期容器
CREATE TABLE IF NOT EXISTS conversation_sessions (
  session_id     VARCHAR(64) NOT NULL COMMENT '业务会话号（S + 32 hex）',
  user_id        VARCHAR(64) NOT NULL COMMENT '归属业务用户',
  status         VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active|closed|expired',
  created_at     DATETIME    NOT NULL,
  last_active_at DATETIME    NOT NULL,
  expires_at     DATETIME    NOT NULL,
  closed_at      DATETIME    DEFAULT NULL,
  PRIMARY KEY (session_id),
  KEY idx_conv_user (user_id, last_active_at),
  KEY idx_conv_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='业务会话登记（FastAPI 对话入口）';