#!/usr/bin/env bash
set -euo pipefail
# 安全关机最后一步：列表内其他设备都已关机（或等待超时）后执行。
# 仅在 shutdown/shutdown.json 为 "mode": "live" 时真正运行；演练模式只记录。
/usr/bin/systemctl poweroff
