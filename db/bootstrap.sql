-- 一次性初始化 MySQL：两个库、三个账号。以 root 执行：
--   mysql -uroot -p < db/bootstrap.sql
-- 执行前把下面三个 change_me_* 密码改掉，再把同样的密码填进 .env：
--   yingji_admin  -> SQL_MYSQL_ADMIN_PASSWORD
--   yingji_ro     -> SQL_MYSQL_PASSWORD
--   yingji_ops_rw -> OPS_MYSQL_PASSWORD
-- 可以重复执行（IF NOT EXISTS）；已存在的账号不会改密码，改密码用 ALTER USER。

-- 业务库：17 张业务表，scripts/import_business_tables.py 导入
CREATE DATABASE IF NOT EXISTS `yingji` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;

-- 导入账号：只给导入脚本用
CREATE USER IF NOT EXISTS 'yingji_admin'@'localhost' IDENTIFIED BY 'change_me_admin';
GRANT ALL PRIVILEGES ON `yingji`.* TO 'yingji_admin'@'localhost';

-- 运行账号：只读。SQL Skill 用这个账号连接
CREATE USER IF NOT EXISTS 'yingji_ro'@'localhost' IDENTIFIED BY 'change_me_ro';
GRANT SELECT ON `yingji`.* TO 'yingji_ro'@'localhost';

-- 运维库：API Key、运行轨迹、审计、反馈。表结构由 scripts/init_ops_db.py 按 db/ops_schema.sql 建
CREATE DATABASE IF NOT EXISTS `yingji_ops` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;

-- 运维库读写账号：只能访问 yingji_ops，碰不到业务库
CREATE USER IF NOT EXISTS 'yingji_ops_rw'@'localhost' IDENTIFIED BY 'change_me_ops';
GRANT ALL PRIVILEGES ON `yingji_ops`.* TO 'yingji_ops_rw'@'localhost';

FLUSH PRIVILEGES;
