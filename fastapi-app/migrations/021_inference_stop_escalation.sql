-- 推理超时后必须确认远程进程退出才能释放 GPU 租约。
ALTER TABLE `inference_jobs`
  ADD COLUMN `stop_requested_at` DATETIME(6) DEFAULT NULL AFTER `failure_reason`,
  ADD COLUMN `force_kill_sent_at` DATETIME(6) DEFAULT NULL AFTER `stop_requested_at`,
  ADD KEY `idx_inference_jobs_stop_requested` (`status`, `stop_requested_at`);
