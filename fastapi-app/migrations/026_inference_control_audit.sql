CREATE TABLE IF NOT EXISTS `inference_audits` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `job_id` bigint NOT NULL,
  `actor_id` int DEFAULT NULL,
  `actor_role` varchar(20) NOT NULL DEFAULT '系统',
  `action` varchar(40) NOT NULL,
  `message` varchar(1000) DEFAULT NULL,
  `created_at` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (`id`),
  KEY `idx_inference_audits_job_created` (`job_id`, `created_at`),
  KEY `idx_inference_audits_actor_id` (`actor_id`),
  KEY `idx_inference_audits_actor_role` (`actor_role`),
  KEY `idx_inference_audits_action` (`action`),
  KEY `idx_inference_audits_created` (`created_at`),
  CONSTRAINT `fk_inference_audits_job` FOREIGN KEY (`job_id`)
    REFERENCES `inference_jobs` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
