-- 停止请求必须有独立、不可被普通状态更新覆盖的时间基准，供监控器执行 TERM -> KILL 升级。
ALTER TABLE `training_jobs`
  ADD COLUMN `stop_requested_at` DATETIME(6) DEFAULT NULL AFTER `timeout_seconds`,
  ADD COLUMN `force_kill_sent_at` DATETIME(6) DEFAULT NULL AFTER `stop_requested_at`,
  ADD KEY `idx_training_jobs_stop_requested` (`status`, `stop_requested_at`);
