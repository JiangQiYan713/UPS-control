#!/usr/bin/env bash
# 开机自启（2.4 起，可选）：注册 systemd 服务 ups-control.service，开机后自动运行网页与 UPS 监控。
# 用法（在程序目录的上级目录或任意位置）：
#   sudo bash UPS-Control/autostart.sh on            开机自启，并立即启动（局域网入口 start2.sh，监听 192.168.31.60）
#   sudo bash UPS-Control/autostart.sh on --local    开机自启，使用 start.sh（沿用 config/run.conf 的地址/端口）
#   sudo bash UPS-Control/autostart.sh off           取消开机自启并停止服务
#   sudo bash UPS-Control/autostart.sh status        查看自启与运行状态
# on 之后，start.sh / start2.sh / stop.sh 会自动改为通过 systemctl 启停，不会出现两个服务。
# 服务文件写在 /etc/systemd/system，只引用程序目录的路径：升级时照常 stop -> 解压覆盖 -> start 即可，无需重新 on。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash autostart.sh on|off|status'; exit 1; }
command -v systemctl >/dev/null && [[ -d /run/systemd/system ]] || { echo '本机没有运行 systemd，无法设置开机自启。'; exit 1; }
source "$PACKAGE_DIR/common.sh"
UNIT=ups-control.service
UNIT_FILE=/etc/systemd/system/$UNIT

ACTION="${1:-status}"
shift || true
ENTRY=start2.sh
while (($#)); do
  case "$1" in
    --local) ENTRY=start.sh; shift;;
    --lan) ENTRY=start2.sh; shift;;
    *) printf '未知参数：%s\n' "$1"; exit 1;;
  esac
done

case "$ACTION" in
  on)
    if [[ -f "$UNIT_FILE" ]] && ! grep -qF "# ups-control data=$DATA_DIR" "$UNIT_FILE"; then
      echo "$UNIT_FILE 已存在且不是本程序（数据目录 $DATA_DIR）创建的，未覆盖。"
      exit 1
    fi
    app prepare >/dev/null   # 首次使用时先建好数据目录
    # 已有手动启动（后台或 MCSManager）的服务：先停掉，改由 systemd 管理。
    if ! flock -n "$DATA_DIR/runtime/service.lock" true 2>/dev/null && ! systemctl is-active --quiet "$UNIT"; then
      echo '发现手动启动的服务，先停止，改由 systemd 接管…'
      UPS_NO_SYSTEMD=1 bash "$PACKAGE_DIR/stop.sh"
    fi
    TMP="$(mktemp "$UNIT_FILE.XXXXXX")"
    cat > "$TMP" <<EOF
# ups-control data=$DATA_DIR
# 由 $PACKAGE_DIR/autostart.sh 生成；取消请执行 sudo bash $PACKAGE_DIR/autostart.sh off
[Unit]
Description=UPS Control（网页与 UPS 监控、安全关机）
Wants=network-online.target
# 网络或 DHCP 迟迟未就绪时一直重试，不因次数过多而放弃。
StartLimitIntervalSec=0
After=network-online.target nut-server.service nut-driver.target nut-monitor.service

[Service]
Type=simple
Environment=UPS_DATA_DIR=$DATA_DIR UPS_SYSTEMD=1
ExecStart=/bin/bash $PACKAGE_DIR/$ENTRY --foreground
StandardInput=null
# 只给主进程发 SIGTERM，让它正常收尾（结束任务、写回数据库）；与 stop.sh 一样最多等 75 秒。
KillMode=mixed
TimeoutStopSec=80
# 异常退出（如开机时网络未就绪、端口被占用）10 秒后重试；安全关机完成后的正常退出不会重启。
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
    chmod 644 "$TMP"
    mv -f "$TMP" "$UNIT_FILE"
    systemctl daemon-reload
    systemctl enable "$UNIT" >/dev/null
    systemctl restart "$UNIT"
    sleep 3
    if systemctl is-active --quiet "$UNIT"; then
      echo "已设置开机自启并启动（$ENTRY）。"
    else
      echo "已设置开机自启，但启动失败，请查看：journalctl -u $UNIT -n 50"
    fi
    echo "查看日志：journalctl -u $UNIT -f    启停：sudo bash start.sh / stop.sh（或 systemctl start/stop $UNIT）"
    ;;
  off)
    if [[ ! -f "$UNIT_FILE" ]]; then
      echo '未设置开机自启。'
      exit 0
    fi
    grep -qF "# ups-control data=$DATA_DIR" "$UNIT_FILE" || { echo "$UNIT_FILE 不是本程序创建的，未修改。"; exit 1; }
    systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
    rm -f "$UNIT_FILE"
    systemctl daemon-reload
    echo '已取消开机自启，服务已停止。之后可用 sudo bash start.sh 手动启动。'
    ;;
  status)
    if [[ -f "$UNIT_FILE" ]]; then
      echo "开机自启：$(systemctl is-enabled "$UNIT" 2>/dev/null || echo 未知)（$(grep -o 'ExecStart=.*' "$UNIT_FILE" | sed 's/ExecStart=//')）"
      echo "systemd 状态：$(systemctl is-active "$UNIT" 2>/dev/null || true)"
    else
      echo '开机自启：未设置（开启：sudo bash autostart.sh on）'
    fi
    bash "$PACKAGE_DIR/status.sh" || true
    ;;
  *)
    echo '用法：sudo bash autostart.sh on [--local] | off | status'
    exit 1
    ;;
esac
