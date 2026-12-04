#!/bin/bash
# Builds dist/itvr-backups-linux-x86_64.tar.gz (binary + install.sh + systemd unit). Run on Linux.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv build/venv
build/venv/bin/pip install -q -r requirements.txt pyinstaller
build/venv/bin/pyinstaller --noconfirm --distpath dist --workpath build/pyi itvr-backups.spec
VER=$(grep -oP 'APP_VERSION\s*=\s*"\K[^"]+' app.py || echo dev)
PKG=build/itvr-backups-$VER
rm -rf "$PKG" && mkdir -p "$PKG"
cp dist/itvr-backups installer/linux/install.sh installer/linux/itvr-backups.service "$PKG/"
tar -czf "dist/itvr-backups-$VER-linux-$(uname -m).tar.gz" -C build "itvr-backups-$VER"
echo "Built dist/itvr-backups-$VER-linux-$(uname -m).tar.gz"
