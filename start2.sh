#!/usr/bin/env bash
# 局域网部署启动入口：服务器通过路由器 DHCP 静态分配固定为 192.168.31.60，
# 网页只监听这个局域网地址，同一局域网的电脑/手机用 http://192.168.31.60:8765 访问（无需登录，只读）。
# 用法：cd 到程序目录后执行 sudo bash start2.sh [--port 端口] [--tls] [--foreground]
# --foreground：前台运行，给 MCSManager 等面板用（见 README“用 MCSManager 管理”）。
# 停止仍用 sudo bash stop.sh。开机自启：sudo bash autostart.sh on（默认使用本脚本）。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$PACKAGE_DIR"
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash start2.sh'; exit 1; }

LAN_IP="${UPS_LAN_IP:-192.168.31.60}"
PORT=8765
TLS_ARG=--no-tls
FG_ARG=()
while (($#)); do
  case "$1" in
    --port) PORT="$2"; shift 2;;
    --no-tls) TLS_ARG=--no-tls; shift;;
    --tls) TLS_ARG=--tls; shift;;
    --foreground) FG_ARG=(--foreground); shift;;
    *) printf '未知参数：%s\n' "$1"; exit 1;;
  esac
done
[[ "$PORT" =~ ^[0-9]+$ ]] && ((PORT>=1 && PORT<=65535)) || { echo '端口格式不正确'; exit 1; }
source "$PACKAGE_DIR/common.sh"
if [[ -e "$DATA_DIR/config/web.json" || -L "$DATA_DIR/config/web.json" ]]; then
  exec bash "$PACKAGE_DIR/start.sh" "${FG_ARG[@]}"
fi
if ((! ${#FG_ARG[@]})) && systemd_managed; then
  exec bash "$PACKAGE_DIR/start.sh"
fi

# 确认本机已经拿到该地址。刚开机时 DHCP 可能还没完成，最多等 60 秒。
has_ip() { ip -4 -o addr show | awk '{print $4}' | cut -d/ -f1 | grep -qxF "$LAN_IP"; }
if ! has_ip; then
  echo "本机暂未获得 $LAN_IP，等待 DHCP（最多 60 秒）…"
  for _ in $(seq 60); do
    sleep 1
    has_ip && break
  done
fi
if ! has_ip; then
  echo "本机没有地址 $LAN_IP，未启动。当前 IPv4 地址："
  ip -4 -o addr show | awk '{print "  " $2 "  " $4}'
  echo '请检查网线/网卡，以及路由器里为本机 MAC 设置的 DHCP 静态分配是否为该地址。'
  exit 1
fi

# 只提示，不修改防火墙。
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q '^Status: active'; then
  if ! ufw status 2>/dev/null | grep -qE "^$PORT(/tcp)?[[:space:]]+ALLOW"; then
    echo "提示：ufw 防火墙已启用，但似乎未放行 $PORT/tcp，局域网设备可能无法访问。"
    echo "      如需放行（仅限局域网）：sudo ufw allow from 192.168.31.0/24 to any port $PORT proto tcp"
  fi
fi

if ((${#FG_ARG[@]})); then
  echo "同一局域网的设备请访问：$([[ "$TLS_ARG" == --tls ]] && echo https || echo http)://$LAN_IP:$PORT"
  exec bash "$PACKAGE_DIR/start.sh" --host "$LAN_IP" --port "$PORT" "$TLS_ARG" --foreground
fi
bash "$PACKAGE_DIR/start.sh" --host "$LAN_IP" --port "$PORT" "$TLS_ARG"
PROTO=https
[[ "$TLS_ARG" == --no-tls ]] && PROTO=http
echo "同一局域网的设备请访问：$PROTO://$LAN_IP:$PORT"
[[ "$PROTO" == https ]] && echo '请先在客户端配置信任此面板的证书，再输入管理员密码。'
exit 0
