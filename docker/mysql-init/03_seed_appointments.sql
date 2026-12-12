SET NAMES utf8mb4;

-- 最小演示预约：改期（RESCHEDULE）演示
--
-- appointments 由 mysql/schema_agent_tables.sql 创建（MySQL 初始化时按 02 前缀先执行）。
-- 预约时间取启动后第 3 天：改期接口要求 new_time 晚于当前时间，且状态必须是 booked/pending。
-- 生产接真实预约库时不要执行本文件。

INSERT IGNORE INTO appointments
  (appointment_id, user_id, service_type, scheduled_at, status, store_id, remark,
   created_at, updated_at)
VALUES
  ('APT20261208001', '1001', 'store_service', DATE_ADD(NOW(), INTERVAL 3 DAY),
   'booked', 'ST001', '演示到店服务预约（可直接演示改期）', NOW(), NOW()),
  ('APT20261208002', '1001', 'store_service', DATE_ADD(NOW(), INTERVAL 7 DAY),
   'booked', 'ST002', '演示到店服务预约（第二条）', NOW(), NOW());
