#!/usr/bin/env bash
set -euo pipefail
printf '关机前业务收尾；请在此添加本机容器/虚拟机/服务的停止步骤。\n'
# 示例（请按实际部署编辑）：
# /usr/bin/systemctl stop YOUR-SERVICE.service
# /usr/bin/docker stop -t 30 YOUR-CONTAINER
# 安全关机一旦开始不会中止：本脚本失败也会继续执行 shutdown.sh。
