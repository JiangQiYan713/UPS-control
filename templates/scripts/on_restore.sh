#!/usr/bin/env bash
set -euo pipefail
printf '市电恢复；事件编号=%s\n' "$UPS_EVENT_ID"
# 可在这里恢复之前停止的业务。不会自动打开已经关机的主机。
