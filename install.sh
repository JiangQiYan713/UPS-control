#!/usr/bin/env bash
# 初始化、迁移旧数据并首次启动。不注册 systemd、不开机自启；
# 之后的启停请在程序目录执行 sudo bash start.sh / sudo bash stop.sh。
# 配置与数据写在数据目录（默认 ../UPS-Control-data），升级时只需解压覆盖程序目录。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
umask 077
HOST=127.0.0.1
PORT=8765
TLS=0
while (($#)); do
  case "$1" in
    --host) HOST="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    --tls) TLS=1; shift;;
    *) printf '未知参数：%s\n' "$1"; exit 1;;
  esac
done
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash install.sh'; exit 1; }
[[ "$HOST" =~ ^[a-zA-Z0-9.:_-]+$ ]] || { echo '监听地址格式不正确'; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] && ((PORT>=1 && PORT<=65535)) || { echo '端口格式不正确'; exit 1; }
test -x /usr/bin/upsc || { echo '缺少 /usr/bin/upsc，请先安装 nut-client；不会修改现有 NUT 配置。'; exit 1; }
# 先停用 1.0 安装留下的 systemd 自启注册（仅限指向本程序目录的那一个），再迁移包内旧数据。
UNIT_LINK=/etc/systemd/system/ups-control-portable.service
if command -v systemctl >/dev/null && [[ -L "$UNIT_LINK" && "$(readlink -f "$UNIT_LINK")" == "$PACKAGE_DIR/config/ups-control-portable.service" ]]; then
  systemctl disable --now ups-control-portable.service || true
  rm -f "$UNIT_LINK"
  systemctl daemon-reload
fi
rm -f "$PACKAGE_DIR/config/ups-control-portable.service"
source "$PACKAGE_DIR/common.sh"
app prepare
cd "$DATA_DIR"
export TMPDIR="$DATA_DIR/runtime"
echo "数据目录：$DATA_DIR"
if ! flock -n runtime/service.lock true; then
  echo '新版服务正在运行，请先执行 sudo bash stop.sh，再执行升级或迁移。'
  exit 1
fi
app init
# First archive/import while old services continue to run. Backup API includes WAL.
/usr/bin/python3 "$PACKAGE_DIR/migrate.py" --data "$DATA_DIR"
# Only after a successful archive do we pause old custom monitors. Never touch NUT USB/server.
HAS_SYSTEMD=0
command -v systemctl >/dev/null && HAS_SYSTEMD=1
if ((HAS_SYSTEMD)); then
  for UNIT in ups-event-watch.service ups-executor.service; do
    if systemctl is-active --quiet "$UNIT"; then
      systemctl stop "$UNIT"
    fi
  done
fi
restore_legacy() { ((HAS_SYSTEMD)) && /usr/bin/python3 "$PACKAGE_DIR/restore_legacy.py" "$DATA_DIR" || true; }
# Capture the final state after the old watcher has stopped, closing the migration race.
if ! /usr/bin/python3 "$PACKAGE_DIR/migrate.py" --data "$DATA_DIR"; then
  restore_legacy
  exit 1
fi
START_ARGS=(--host "$HOST" --port "$PORT")
((TLS)) && START_ARGS+=(--tls) || START_ARGS+=(--no-tls)
if ! bash "$PACKAGE_DIR/start.sh" "${START_ARGS[@]}"; then
  echo '新版启动失败，恢复旧服务。'
  restore_legacy
  exit 1
fi
if ((HAS_SYSTEMD)); then
  for UNIT in ups-event-watch.service ups-executor.service; do
    systemctl disable "$UNIT" 2>/dev/null || true
  done
fi
bash "$PACKAGE_DIR/install-cli.sh" || echo "安装全局 nutdash 入口失败，请检查 /usr/local/bin/nutdash。"
echo '安装完成。实际监听地址请查看 sudo bash status.sh。'
echo '网页访问方式请查看 config/web.example.json。关机与通知配置见数据目录 shutdown/ 和 botconfig/。'
echo '默认不开机自启（需要时：sudo bash autostart.sh on）。之后在程序目录执行：sudo bash start.sh 启动 / sudo bash stop.sh 停止 / sudo bash status.sh 查看状态。'
echo '原 NUT 驱动和 upsd 保持运行；旧自定义服务已停用，原文件保留。'
echo '安全关机默认为演练（dry-run）；设备与 Windows 配置见 shutdown/README.md，通知见 botconfig/README.md。'
