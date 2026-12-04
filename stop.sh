#!/usr/bin/env bash
# 停止网页与 UPS 监控（采集、事件检测、邮件、自动化线程一起停止）。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash stop.sh'; exit 1; }
source "$PACKAGE_DIR/common.sh"
mkdir -p "$DATA_DIR/runtime"
cd "$DATA_DIR"

if systemd_managed && systemctl is-active --quiet "$UNIT"; then
  # 由 systemd 管理：用 systemctl stop（同样发 SIGTERM、最多等 75 秒），systemd 不会再自动拉起。
  systemctl stop "$UNIT"
  rm -f runtime/app.pid
  echo "已停止（systemd：$UNIT）：网页与 UPS 监控均已关闭。开机仍会自启，取消请执行 sudo bash autostart.sh off"
  exit 0
fi
if flock -n runtime/service.lock true; then
  rm -f runtime/app.pid
  echo '服务未在运行。'
  exit 0
fi

is_ours() {
  [[ -r "/proc/$1/cmdline" ]] && tr '\0' ' ' < "/proc/$1/cmdline" | grep -qF "app.py --data $DATA_DIR serve"
}

PID="$(cat runtime/app.pid 2>/dev/null || true)"
if [[ ! "$PID" =~ ^[0-9]+$ ]] || ! is_ours "$PID"; then
  # PID 文件缺失或过期时，按数据目录查找（升级后程序目录换了位置也能找到）。
  PID="$(pgrep -f -- "app.py --data $DATA_DIR serve" | head -n 1 || true)"
fi
[[ -n "$PID" ]] && is_ours "$PID" || { echo "服务锁被占用，但找不到使用数据目录 $DATA_DIR 的服务进程，请人工检查。"; exit 1; }

kill -TERM "$PID"
# 与原 systemd 配置一致：最多等待 75 秒，让正在执行的任务和数据库正常收尾。
for _ in $(seq 150); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f runtime/app.pid
    echo "已停止（PID $PID）：网页与 UPS 监控均已关闭。"
    exit 0
  fi
  sleep 0.5
done
echo "75 秒内未正常退出，强制结束 PID $PID"
kill -KILL "$PID" 2>/dev/null || true
rm -f runtime/app.pid
