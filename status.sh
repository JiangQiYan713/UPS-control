#!/usr/bin/env bash
# 查看网页与 UPS 监控是否在运行。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash status.sh'; exit 1; }
source "$PACKAGE_DIR/common.sh"
mkdir -p "$DATA_DIR/runtime"
cd "$DATA_DIR"
echo "数据目录：$DATA_DIR"
if flock -n runtime/service.lock true; then
  echo '未运行。启动请执行 sudo bash start.sh'
  exit 3
fi
HOST=? PORT=? TLS=0
if [[ -f config/run.conf ]]; then
  while IFS='=' read -r KEY VALUE; do
    case "$KEY" in HOST) HOST="$VALUE";; PORT) PORT="$VALUE";; TLS) TLS="$VALUE";; esac
  done < config/run.conf
fi
PROTO=http
[[ "$TLS" == 1 ]] && PROTO=https
printf '运行中（PID %s）：%s://%s:%s\n' "$(cat runtime/app.pid 2>/dev/null || echo 未知)" "$PROTO" "$HOST" "$PORT"
if systemd_managed; then
  echo "开机自启：已设置（systemd：$UNIT，$(systemctl is-active "$UNIT" 2>/dev/null || true)）"
fi
