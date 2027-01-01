#!/usr/bin/env bash
# ============================================================
#  Pi File Server — Raspberry Pi installer
#  Safe to run again: it never deletes files or config.
#
#  WHAT THIS CHANGES OUTSIDE THE PROJECT FOLDER:
#    - installs system packages via apt: python3-venv, python3-pip
#    - creates a system user "fileserver" (no login shell)
#    - creates /etc/systemd/system/fileserver.service
#    - runs: systemctl daemon-reload / enable --now fileserver
#  Nothing else is touched. Your files and config are never deleted.
# ============================================================
set -e
cd "$(dirname "$0")"

echo "==> Installing system packages (python3-venv, python3-pip)..."
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip

echo "==> Creating virtual environment inside the project..."
python3 -m venv .venv
./.venv/bin/pip install -q --upgrade pip
./.venv/bin/pip install -q -r requirements.txt

# config: create from example only if missing (never overwrite)
if [ ! -f config.py ]; then
    cp config.example.py config.py
    echo "==> Created config.py from the example — edit it (secret key!)."
fi

# users: create admin if users.json is missing
if [ ! -f users.json ]; then
    echo "==> No users.json found."
    read -r -p "Choose an admin username [admin]: " UNAME; UNAME=${UNAME:-admin}
    read -r -s -p "Choose a password for $UNAME: " UPASS; echo
    ./.venv/bin/python add_user.py "$UNAME" "$UPASS" --root . --admin
fi

# non-root service user (idempotent)
if ! id -u fileserver >/dev/null 2>&1; then
    echo "==> Creating system user 'fileserver'..."
    sudo useradd --system --no-create-home --shell /usr/sbin/nologin fileserver
fi

PROJECT="$(pwd)"
# let the service user read/write the storage folder
sudo chown -R fileserver:fileserver "$PROJECT/storage" 2>/dev/null || true

echo "==> Writing systemd service..."
cat <<EOF | sudo tee /etc/systemd/system/fileserver.service >/dev/null
[Unit]
Description=Pi File Server
After=network.target

[Service]
User=fileserver
Group=fileserver
WorkingDirectory=$PROJECT
ExecStart=$PROJECT/.venv/bin/python $PROJECT/app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now fileserver

IP=$(hostname -I | awk '{print $1}')
PORT=$(grep -oP '(?<=^PORT = )\d+' config.py || echo 8000)
echo
echo "============================================================"
echo "  Installed and running!"
echo "  LAN URL:  http://$IP:$PORT"
echo "  Logs:     journalctl -u fileserver -f"
echo "  Restart:  sudo systemctl restart fileserver"
echo "============================================================"
