#!/usr/bin/env bash
set -euo pipefail
printf '检测到电池供电；事件编号=%s\n' "$UPS_EVENT_ID"
# 可在这里添加减少非必要负载的操作。
