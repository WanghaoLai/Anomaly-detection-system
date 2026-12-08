-- NULL 在 MySQL 唯一索引中彼此不相等；先归一业务主键，再建立真正的唯一约束。
ALTER TABLE `training_metrics`
  ADD COLUMN `metric_key` CHAR(64) NULL AFTER `step`;

-- 历史重复行保留最后写入的一条，与当前“后写覆盖”语义一致。
DELETE older
FROM `training_metrics` AS older
JOIN `training_metrics` AS newer
  ON newer.`job_id` = older.`job_id`
 AND newer.`metric_name` = older.`metric_name`
 AND newer.`epoch` <=> older.`epoch`
 AND newer.`step` <=> older.`step`
 AND newer.`id` > older.`id`;

UPDATE `training_metrics`
SET `metric_key` = LOWER(SHA2(CONCAT(
  CHAR_LENGTH(`metric_name`), ':', `metric_name`, ':',
  COALESCE(CAST(`epoch` AS CHAR), 'null'), ':',
  COALESCE(CAST(`step` AS CHAR), 'null')
), 256));

ALTER TABLE `training_metrics`
  MODIFY COLUMN `metric_key` CHAR(64) NOT NULL,
  ADD UNIQUE KEY `uq_training_metrics_identity` (`job_id`, `metric_key`);
