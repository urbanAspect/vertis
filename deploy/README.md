# Deploying Vertis + Zora on an Always-On Linux Host (Ubuntu 24.04)

Because the Python runtime uses only Python 3's standard library (Ubuntu 24.04 ships Python 3.12+), zero pip installs are required.

## 1. Copy the folder to your Ubuntu host
```powershell
scp -r "vertis" user@your-server:~/vertis
```

## 2. Configure environment & optional private files
```bash
sudo mv ~/vertis /opt/vertis
sudo chown -R $USER:$USER /opt/vertis
cp /opt/vertis/.env.example /opt/vertis/.env
# Fill GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, and optionally data/calendars.json & data/places.json
```

## 3. Install systemd services
```bash
chmod +x /opt/vertis/deploy/install.sh
/opt/vertis/deploy/install.sh /opt/vertis
```

## 4. Keep a repurposed laptop running with the lid closed
Edit `/etc/systemd/logind.conf` and set:
```ini
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
```
Then reload: `sudo systemctl restart systemd-logind`.

## 5. Verify
- Local dashboard: `http://<host-ip>:7331`
- Logs: `journalctl -u zora-telegram -f`
