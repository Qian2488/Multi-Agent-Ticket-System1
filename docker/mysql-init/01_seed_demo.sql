SET NAMES utf8mb4;

-- 最小演示数据：users / orders / logistics / payment / order_item / user_address
--
-- 目标（干净机器启动即可演示）：
--   * 查订单：订单号 744510075789487942（与 app.py 快捷问题、MCP 自检样例一致）
--   * 查物流：订单 744510075789487942 已签收；744510075789487943 派送中
--   * 申请退款：744510075789487942 已签收 2 天，状态 3，可退金额 288.00
--   * 改期：预约见 03_seed_appointments.sql
--
-- 全部 INSERT IGNORE：重复执行不会覆盖真实数据；生产接既有商城库时不要执行本文件。
-- 演示用户 id=1001，config/auth.yml 的 demo 账号 data_user: first 会取到它。

INSERT IGNORE INTO `user`
  (id, username, password_hash, nickname, gender, age, phone, status, created_at, updated_at)
VALUES
  (1001, 'demo', NULL, '演示用户', 2, 28, '13800001234', 1, NOW(), NOW());

INSERT IGNORE INTO sku
  (id, sku_no, product_name, price, stock, status, created_at, updated_at)
VALUES
  (9001, 'SKU-DEMO-001', '演示智能保温杯', 144.00, 200, 1, NOW(), NOW()),
  (9002, 'SKU-DEMO-002', '演示快充数据线', 99.00, 500, 1, NOW(), NOW());

INSERT IGNORE INTO user_address
  (id, user_id, receiver_name, receiver_phone, province, city, district, detail_address,
   is_default, created_at, updated_at)
VALUES
  (8001, 1001, '演示用户', '13800001234', '广东省', '深圳市', '南山区',
   '科技园演示路 1 号 101 室', 1, NOW(), NOW());

-- 订单 A：已签收，用于「查订单 / 查物流 / 申请退款」
INSERT IGNORE INTO orders
  (id, order_no, user_id, address_id, status, total_amount, discount_amount, freight,
   pay_amount, payment_method, created_at, updated_at)
VALUES
  (2001, '744510075789487942', 1001, 8001, 3, 288.00, 0.00, 0.00,
   288.00, 1, DATE_SUB(NOW(), INTERVAL 5 DAY), DATE_SUB(NOW(), INTERVAL 2 DAY));

-- 订单 B：已发货 / 派送中，用于「查物流」的在途态
INSERT IGNORE INTO orders
  (id, order_no, user_id, address_id, status, total_amount, discount_amount, freight,
   pay_amount, payment_method, created_at, updated_at)
VALUES
  (2002, '744510075789487943', 1001, 8001, 2, 99.00, 0.00, 0.00,
   99.00, 2, DATE_SUB(NOW(), INTERVAL 1 DAY), NOW());

INSERT IGNORE INTO order_item
  (id, order_id, sku_id, product_name, spec_json, price, quantity, total_amount,
   created_at, updated_at)
VALUES
  (3001, 2001, 9001, '演示智能保温杯', '{"color":"午夜黑","capacity":"500ml"}',
   144.00, 2, 288.00, DATE_SUB(NOW(), INTERVAL 5 DAY), DATE_SUB(NOW(), INTERVAL 5 DAY)),
  (3002, 2002, 9002, '演示快充数据线', '{"length":"1.5m","color":"白色"}',
   99.00, 1, 99.00, DATE_SUB(NOW(), INTERVAL 1 DAY), DATE_SUB(NOW(), INTERVAL 1 DAY));

INSERT IGNORE INTO payment
  (id, pay_no, order_id, amount, payment_method, status, paid_at, created_at, updated_at)
VALUES
  (4001, 'PAY20261203000001', 2001, 288.00, 1, 1,
   DATE_SUB(NOW(), INTERVAL 5 DAY), DATE_SUB(NOW(), INTERVAL 5 DAY), DATE_SUB(NOW(), INTERVAL 5 DAY)),
  (4002, 'PAY20261207000002', 2002, 99.00, 2, 1,
   DATE_SUB(NOW(), INTERVAL 1 DAY), DATE_SUB(NOW(), INTERVAL 1 DAY), DATE_SUB(NOW(), INTERVAL 1 DAY));

INSERT IGNORE INTO logistics
  (id, order_id, logistics_no, carrier, status, freight, shipped_at, delivered_at,
   created_at, updated_at)
VALUES
  -- 已签收 2 天：退款资格窗口内（refund_window_days 默认 7）
  (5001, 2001, 'SF1234567890', '顺丰速运', 3, 0.00,
   DATE_SUB(NOW(), INTERVAL 4 DAY), DATE_SUB(NOW(), INTERVAL 2 DAY),
   DATE_SUB(NOW(), INTERVAL 4 DAY), DATE_SUB(NOW(), INTERVAL 2 DAY)),
  -- 派送中：物流在途演示
  (5002, 2002, 'JD9876543210', '京东物流', 2, 0.00,
   DATE_SUB(NOW(), INTERVAL 1 DAY), NULL,
   DATE_SUB(NOW(), INTERVAL 1 DAY), NOW());
