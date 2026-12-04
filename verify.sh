#!/usr/bin/env bash
set -euo pipefail
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$PACKAGE_DIR"
# 测试只使用临时目录，不读写数据目录。
export TMPDIR="$(mktemp -d)"
trap 'rm -rf "$TMPDIR"' EXIT
export PYTHONDONTWRITEBYTECODE=1
python3 -m unittest discover -s tests -v
bash -n autostart.sh install.sh start.sh start2.sh stop.sh status.sh uninstall.sh import-old.sh common.sh install-cli.sh templates/scripts/*.sh
echo '测试通过。测试使用临时数据、模拟 UPS 和模拟 SMTP，不向外发送邮件，不执行真实关机。'
