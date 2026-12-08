-- 应用层一直把账号、密码和角色当作必填值；数据库同步封闭 NULL 入口。
-- 若历史库仍存在 NULL，ALTER 会明确失败，由运维核实账号归属；
-- 不自动伪造用户名或密码。
ALTER TABLE `admin`
  MODIFY COLUMN `username` varchar(255) NOT NULL,
  MODIFY COLUMN `password` varchar(255) NOT NULL,
  MODIFY COLUMN `role` varchar(255) NOT NULL;

ALTER TABLE `user`
  MODIFY COLUMN `username` varchar(255) NOT NULL,
  MODIFY COLUMN `password` varchar(255) NOT NULL,
  MODIFY COLUMN `role` varchar(255) NOT NULL;
