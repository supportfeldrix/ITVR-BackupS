#!/bin/bash
# Installs ITVR Backups as a systemd service. Run as root. Use --uninstall to remove (data is kept).
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo ./install.sh)"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/itvr-backups

if [ "${1:-}" = "--uninstall" ]; then
  systemctl disable --now itvr-backups 2>/dev/null || true
  rm -f /etc/systemd/system/itvr-backups.service /usr/local/bin/itvr-backups
  rm -rf "$DEST"
  systemctl daemon-reload
  echo "Removed. Data in /var/lib/itvr-backups was kept."
  exit 0
fi

id itvr-backups &>/dev/null || useradd --system --home-dir /var/lib/itvr-backups --shell /usr/sbin/nologin itvr-backups
install -d -m 755 "$DEST"
install -m 755 "$HERE/itvr-backups" "$DEST/itvr-backups"
install -d -m 700 -o itvr-backups -g itvr-backups /var/lib/itvr-backups
install -m 644 "$HERE/itvr-backups.service" /etc/systemd/system/itvr-backups.service
# CLI wrapper so `itvr-backups reset-password` uses the service's data folder
cat > /usr/local/bin/itvr-backups <<'WRAP'
#!/bin/sh
exec sudo -u itvr-backups env ITVR_DATA_DIR=/var/lib/itvr-backups /opt/itvr-backups/itvr-backups "$@"
WRAP
chmod 755 /usr/local/bin/itvr-backups
systemctl daemon-reload
systemctl enable --now itvr-backups
echo "Installed. Open http://localhost:5050 (logs: journalctl -u itvr-backups)"
