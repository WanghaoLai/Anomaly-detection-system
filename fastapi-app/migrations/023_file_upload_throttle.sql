-- 跨 worker 共享的通用文件上传限频状态。
CREATE TABLE IF NOT EXISTS `file_upload_throttle` (
  `key` varchar(64) NOT NULL,
  `attempts` int NOT NULL DEFAULT 0,
  `window_started` datetime(6) NOT NULL,
  `updated_at` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
    ON UPDATE CURRENT_TIMESTAMP(6),
  PRIMARY KEY (`key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
