#!/usr/bin/env bash
# 把 2.0 及以前版本（配置和数据放在程序包里）的配置与历史数据复制到新的数据目录。
# 用法：sudo bash import-old.sh /旧版程序目录     例：sudo bash import-old.sh ../UPS-Control-Portable-v2.0.0
# 只复制、不修改旧目录；数据目录已有数据时拒绝执行，不会覆盖。旧版服务必须先停止。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
umask 077
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash import-old.sh 旧版程序目录'; exit 1; }
[[ $# -eq 1 && -d "$1" ]] || { echo '用法：sudo bash import-old.sh 旧版程序目录'; exit 1; }
source "$PACKAGE_DIR/common.sh"
app import-old "$(cd -- "$1" && pwd -P)"
echo "完成。之后执行 sudo bash start.sh 启动（数据目录：$DATA_DIR）"
