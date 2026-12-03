#!/bin/sh
set -eu
gzip -dc /snapshots/yingji.sql.gz | MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql --default-character-set=utf8mb4 -uroot yingji
