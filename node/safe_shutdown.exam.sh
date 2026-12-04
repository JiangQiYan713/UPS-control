#!/bin/sh
# 检查当前关机脚本与节点配置。
set -eu
node_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec /usr/bin/python3 "$node_dir/manage.py" exam
