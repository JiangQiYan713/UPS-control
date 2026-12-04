#!/usr/bin/env bash
# 手动启动网页与 UPS 监控（后台运行）。默认不开机自启；需要时执行 sudo bash autostart.sh on（之后本脚本改为 systemctl start）。
# 用法：cd 到程序目录后执行 sudo bash start.sh [--host 地址] [--port 端口] [--tls|--no-tls] [--foreground]
# --foreground：前台运行（给 MCSManager 等进程管理面板用），进程存活即“运行中”，日志输出到控制台，
#   控制台输入 stop 或发送 Ctrl+C / SIGTERM 即停止。不加时放到后台运行，脚本立即返回。
# 不带参数时沿用数据目录 config/run.conf 中上一次成功启动的参数。
# 配置与数据都在数据目录（默认 ../UPS-Control-data），升级时只需解压覆盖程序目录。
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
umask 077
[[ "$EUID" -eq 0 ]] || { echo '需要 root 权限：请使用 sudo bash start.sh（用 MCSManager 管理时，其守护进程需以 root 运行）'; exit 1; }
source "$PACKAGE_DIR/common.sh"
# 建立数据目录、放入模板；如果程序包里还有 2.0 及以前的配置/数据，会自动移到数据目录。
app prepare
cd "$DATA_DIR"
export TMPDIR="$DATA_DIR/runtime"
echo "数据目录：$DATA_DIR"

HOST=127.0.0.1
PORT=8765
TLS=0
FOREGROUND=0
if [[ -f config/run.conf ]]; then
  while IFS='=' read -r KEY VALUE; do
    case "$KEY" in
      HOST) HOST="$VALUE";;
      PORT) PORT="$VALUE";;
      TLS) TLS="$VALUE";;
    esac
  done < config/run.conf
fi
ARGS=("$@")
while (($#)); do
  case "$1" in
    --host) HOST="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    --tls) TLS=1; shift;;
    --no-tls) TLS=0; shift;;
    --foreground) FOREGROUND=1; shift;;
    *) printf '未知参数：%s\n' "$1"; exit 1;;
  esac
done
if ((!FOREGROUND)) && systemd_managed; then
  systemd_start "${ARGS[@]}"
fi
[[ "$HOST" =~ ^[a-zA-Z0-9.:_-]+$ ]] || { echo '监听地址格式不正确'; exit 1; }
[[ "$PORT" =~ ^[0-9]+$ ]] && ((PORT>=1 && PORT<=65535)) || { echo '端口格式不正确'; exit 1; }
[[ "$TLS" == 0 || "$TLS" == 1 ]] || { echo 'TLS 设置不正确'; exit 1; }

WEB_ARGS=(--host "$HOST" --port "$PORT")
((TLS)) && WEB_ARGS+=(--tls)
WEB_OPTIONS="$(app web-options "${WEB_ARGS[@]}")"
mapfile -t WEB_OPTIONS <<< "$WEB_OPTIONS"
HOST="${WEB_OPTIONS[0]}" PORT="${WEB_OPTIONS[1]}" TLS="${WEB_OPTIONS[2]}"

if ! flock -n runtime/service.lock true; then
  echo "服务已在运行（PID $(cat runtime/app.pid 2>/dev/null || echo 未知)）。如需重启请先执行 sudo bash stop.sh"
  exit 1
fi
[[ -s config/settings.json ]] || app init

# Matrix 通知：botconfig/matrix.json 含密码，收紧权限；配置有误只提示，不阻止监控启动。
chmod 700 botconfig
if [[ -f botconfig/matrix.json ]]; then chmod 600 botconfig/matrix.json; fi
app matrix-check || echo '（Matrix 配置有误，监控照常启动，但不会发送 Matrix 通知）'

# 安全关机：设备列表与 SSH 密钥在 shutdown/。首次启动自动生成密钥，公钥需加到每台 Windows。
chmod 700 shutdown
if [[ -f shutdown/shutdown.json ]]; then chmod 600 shutdown/shutdown.json; fi
if [[ ! -s shutdown/id_ed25519 ]]; then
  if command -v ssh-keygen >/dev/null; then
    ssh-keygen -q -t ed25519 -N '' -C "ups-control@$(hostname)" -f shutdown/id_ed25519
    echo "已生成 SSH 密钥；公钥：$DATA_DIR/shutdown/id_ed25519.pub（加到每台 Windows，见 $DATA_DIR/shutdown/README.md）"
  else
    echo '提示：没有 ssh-keygen，请安装 openssh-client，否则无法远程关闭其他设备。'
  fi
fi
app plan-check || true

TLS_ARGS=()
if ((TLS)); then
  if [[ ! -s config/tls.key || ! -s config/tls.crt ]]; then
    command -v openssl >/dev/null || { echo '生成 HTTPS 证书需要 openssl'; exit 1; }
    CERT_HOST="$HOST"
    [[ "$HOST" == 0.0.0.0 ]] && CERT_HOST=localhost
    CERT_SAN="DNS:$CERT_HOST"
    if [[ "$CERT_HOST" =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then
      CERT_SAN="IP:$CERT_HOST"
    fi
    openssl req -x509 -newkey rsa:3072 -nodes -days 825 \
      -subj "/CN=$CERT_HOST" -addext "subjectAltName=$CERT_SAN" \
      -keyout config/tls.key -out config/tls.crt >/dev/null 2>&1 ||
      { echo '生成 HTTPS 证书失败，请检查监听地址与 OpenSSL 版本。'; exit 1; }
    chmod 600 config/tls.key
  fi
  TLS_ARGS=(--tls)
fi

if ((FOREGROUND)); then
  # exec：python 直接接替本脚本的进程号，面板看到的进程就是服务本身，停止信号也直接送达。
  echo "$$" > runtime/app.pid
  PROTO=http
  ((TLS)) && PROTO=https
  echo "前台运行：$PROTO://$HOST:$PORT（控制台输入 stop 停止）"
  exec /usr/bin/python3 -u "$PACKAGE_DIR/app.py" --data "$DATA_DIR" serve --host "$HOST" --port "$PORT" "${TLS_ARGS[@]}" --console --remember
fi

# setsid：脱离当前终端，关闭 SSH/终端窗口后监控继续运行，直到执行 stop.sh。
setsid /usr/bin/python3 "$PACKAGE_DIR/app.py" --data "$DATA_DIR" serve --host "$HOST" --port "$PORT" "${TLS_ARGS[@]}" --remember \
  </dev/null >/dev/null 2>>logs/service-stderr.log &
PID=$!
echo "$PID" > runtime/app.pid

# 最多等 10 秒，确认进程存活且端口已监听。
for _ in $(seq 20); do
  sleep 0.5
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f runtime/app.pid
    echo '启动失败，最近的错误日志：'
    tail -n 20 logs/service-stderr.log || true
    exit 1
  fi
  if ss -Hltn "sport = :$PORT" | grep -q .; then
    PROTO=http
    ((TLS)) && PROTO=https
    printf '已启动（PID %s）：%s://%s:%s\n' "$PID" "$PROTO" "$HOST" "$PORT"
    echo '网页与 UPS 监控在后台运行；停止请执行 sudo bash stop.sh'
    exit 0
  fi
done
echo "进程已运行（PID $PID），但 10 秒内未检测到端口 $PORT 监听，请查看 $DATA_DIR/logs/service-stderr.log 与 logs/app.log"
exit 1
