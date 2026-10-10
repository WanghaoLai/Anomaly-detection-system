-- 同一会话同一时刻只允许一条生成链路，并允许崩溃后超时接管。
ALTER TABLE `conversation`
  ADD COLUMN `generation_token` varchar(36) DEFAULT NULL,
  ADD COLUMN `generation_started_at` datetime(6) DEFAULT NULL,
  ADD KEY `idx_conversation_generation_token` (`generation_token`);

ALTER TABLE `admin_conversation`
  ADD COLUMN `generation_token` varchar(36) DEFAULT NULL,
  ADD COLUMN `generation_started_at` datetime(6) DEFAULT NULL,
  ADD KEY `idx_admin_conversation_generation_token` (`generation_token`);
