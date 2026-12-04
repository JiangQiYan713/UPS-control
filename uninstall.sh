#!/usr/bin/env bash
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash uninstall.sh'; exit 1; }
bash "$PACKAGE_DIR/stop.sh"
source "$PACKAGE_DIR/common.sh"
# 2.4 开机自启：取消（只处理本程序创建的 ups-control.service）。
if [[ -f /etc/systemd/system/ups-control.service ]]; then
  bash "$PACKAGE_DIR/autostart.sh" off || true
fi
# 兼容旧版本：移除曾经注册过的 systemd 自启链接。
if [[ -L /etc/systemd/system/ups-control-portable.service && "$(readlink -f /etc/systemd/system/ups-control-portable.service)" == "$PACKAGE_DIR/config/ups-control-portable.service" ]]; then
  systemctl disable ups-control-portable.service || true
  rm /etc/systemd/system/ups-control-portable.service
  systemctl daemon-reload
fi
export PYTHONDONTWRITEBYTECODE=1
/usr/bin/python3 "$PACKAGE_DIR/restore_legacy.py" "$DATA_DIR"
echo "新版服务已停止；数据目录 $DATA_DIR、迁移备份和原始文件全部保留。"
