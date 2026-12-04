# 由 start.sh / stop.sh / status.sh 等引用，不单独执行。
# 2.1 起程序包与数据分开：PACKAGE_DIR 只有程序（升级时整包覆盖），
# DATA_DIR 存放全部配置与数据，默认是程序包旁边的 UPS-Control-data；
# 可用 sudo UPS_DATA_DIR=/绝对路径 bash start.sh 指定（stop.sh 等也要带同样的变量）。
export PYTHONDONTWRITEBYTECODE=1
DATA_DIR="$(/usr/bin/python3 "$PACKAGE_DIR/app.py" data-dir)" || exit 1
app() { /usr/bin/python3 "$PACKAGE_DIR/app.py" --data "$DATA_DIR" "$@"; }
# 2.4：autostart.sh on 之后由 systemd 管理（ups-control.service）。手动执行的 start/stop 改为调用 systemctl，
# 避免出现 systemd 看不到的第二个服务。服务自身（UPS_SYSTEMD=1）和 UPS_NO_SYSTEMD=1 时不转交。
UNIT=ups-control.service
systemd_managed() {
  [[ -z "${UPS_SYSTEMD:-}" && -z "${UPS_NO_SYSTEMD:-}" && -d /run/systemd/system && -f "/etc/systemd/system/$UNIT" ]] &&
    grep -qF "# ups-control data=$DATA_DIR" "/etc/systemd/system/$UNIT"
}
systemd_start() {
  (($#)) && echo "已设置开机自启：按自启配置启动，忽略参数 $*（修改入口请重新执行 sudo bash autostart.sh on [--local]）"
  if systemctl is-active --quiet "$UNIT"; then
    echo "服务已在运行（systemd：$UNIT）。如需重启：sudo bash stop.sh && sudo bash start.sh"
    exit 1
  fi
  systemctl start "$UNIT"
  for _ in $(seq 20); do
    sleep 0.5
    systemctl is-active --quiet "$UNIT" || break
    ! flock -n "$DATA_DIR/runtime/service.lock" true 2>/dev/null && { bash "$PACKAGE_DIR/status.sh" || true; echo "（由 systemd 管理，日志：journalctl -u $UNIT -f）"; exit 0; }
  done
  systemctl is-active --quiet "$UNIT" && { echo "正在启动（systemd：$UNIT），稍后用 sudo bash status.sh 查看"; exit 0; }
  echo "启动失败，最近日志："
  journalctl -u "$UNIT" -n 20 --no-pager || true
  exit 1
}
