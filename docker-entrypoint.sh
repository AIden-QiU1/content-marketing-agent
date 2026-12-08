#!/bin/sh
# 数据目录必须可写：bind mount 的宿主目录属主不是 uid 10001 时，提前给出明确报错
set -e
if ! touch /data/.write-test 2>/dev/null; then
  echo "ERROR: /data 不可写（当前 uid $(id -u)）。宿主机执行：chown -R 10001:10001 <挂载目录>，或改用具名卷 -v brandvault-data:/data" >&2
  exit 1
fi
rm -f /data/.write-test
exec "$@"
