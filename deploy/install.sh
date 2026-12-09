#!/usr/bin/env bash
set -euo pipefail

# Install Vertis + Zora Telegram as always-on systemd services on Ubuntu 24.04
APP_DIR="${1:-/opt/vertis}"
RUN_USER="${SUDO_USER:-$USER}"

echo "Installing Vertis & Zora systemd units from $APP_DIR (user: $RUN_USER)..."

sudo tee /etc/systemd/system/vertis.service >/dev/null <<EOF
[Unit]
Description=Vertis Personal System Server (Verus Core)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $APP_DIR/vertis.py --root $APP_DIR serve --bind 0.0.0.0:7331
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/zora-telegram.service >/dev/null <<EOF
[Unit]
Description=Zora Accountability & AI Telegram Bot
After=network-online.target vertis.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_USER
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $APP_DIR/zora_telegram.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now vertis.service zora-telegram.service
sudo systemctl status --no-pager vertis.service zora-telegram.service
