#!/usr/bin/env bash
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DEST=/usr/local/bin/nutdash
[[ "$EUID" -eq 0 ]] || { echo '请使用 sudo bash install-cli.sh'; exit 1; }
if [[ -L "$DEST" && "$(readlink "$DEST")" == "$PACKAGE_DIR/nutdash.py" ]]; then
  exit 0
fi
if [[ -e "$DEST" || -L "$DEST" ]]; then
  echo "$DEST 已存在，未覆盖。"
  exit 1
fi
chmod 755 "$PACKAGE_DIR/nutdash.py"
ln -s -- "$PACKAGE_DIR/nutdash.py" "$DEST"
echo "已安装 $DEST，可在任意目录执行 nutdash。"
