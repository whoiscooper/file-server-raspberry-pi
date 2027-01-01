# Pi File Server

A fast, animated, multi-user file server and home-server dashboard for a
Raspberry Pi (or other Linux machine). Everything runs on your local network —
no cloud service, account, or CDN is required.

## Features

### File manager
- **Per-user storage**: each account sees only its own folder inside `STORAGE_DIR`; admins can see everything
- **Browse, search, sort, and breadcrumbs**, with list/grid view and quick-access sidebar folders
- **Smart views** for Photos, Media, Backups, and Downloads — virtual collections that leave files where they are
- **Streaming uploads** with per-file progress and drag-and-drop; large files never load fully into RAM
- **Downloads**, including folders zipped to a temp file and streamed
- **Previews** for images, video, audio, text, and PDF
- **Rename, move, new folder, delete to trash, restore, empty trash**
- **No silent overwrites**: duplicate names become `name (1).ext`
- **Dark / light theme**, responsive layout, toast notifications, and reduced-motion support

### Dashboard & system monitor
- Live CPU, memory, disk, network, and uptime widgets on the dashboard
- Detailed **Monitor** page (admin): CPU cores/load/temperature, memory, disk I/O, network info and Wi-Fi, Pi host info, service status, and top processes
- Disk usage per user and a storage location indicator

### Accounts & administration
- Session login with **hashed passwords** stored in `users.json`
- **Users** page (admin): create accounts, assign storage folders, reset passwords, and delete accounts (optionally removing their files/trash)
- CLI helper (`add_user.py`) for creating or updating accounts over SSH

### Admin tools
- **Terminal**: real interactive shell over a WebSocket, using `xterm.js`
- **Remote Desktop**: noVNC client served through the dashboard, bridged over an admin-only WebSocket to a **localhost-only VNC server** (default `127.0.0.1:5901`, e.g. `wayvnc` on a Pi desktop session)
- **Apps**: one-click install/uninstall for common LAN services:
  - **Samba** file shares (port 445)
  - **Syncthing** continuous device sync (ports 8384, 22000, 21027)
  - **qBittorrent** headless client saving to `storage/torrents` (ports 8080, 6881)
  - **OpenCode** AI agent (64-bit OS required)
- **Projects**: admin-only development workspace under `projects/`
  - Create local projects from Blank, Python, Node, or Web templates
  - File browser, editor, upload, download, create folder/file, delete, and ZIP download
  - Import GitHub repositories, link a GitHub account, and run **git init / commit / pull / push**
- **AI**: admin-only chat with **OpenCode** running natively on the Pi
  - Defaults to free OpenCode-hosted models
  - One paid OpenCode Go model (`deepseek-v4.1-flash`) is allowlisted and clearly marked **PAID**, with Go quota meters in the UI
  - Streamed replies, slash commands, stop button, and session history
  - No API keys are stored by the web app; provider login is handled by OpenCode itself under the `fileserver` service account

## Project layout

| Path | Purpose |
|---|---|
| `app.py` | Flask application, routes, WebSockets, dashboard and admin features |
| `projects.py` | Projects workspace, GitHub helper, and git operations |
| `ai_cmd.py` | OpenCode slash-command/session bridge for the AI page |
| `templates/index.html` | Single-page dashboard UI |
| `static/` | Bundled xterm.js assets for the Terminal |
| `novnc/` | Bundled noVNC 1.6 static files for Remote Desktop |
| `config.example.py` | Template configuration file |
| `add_user.py` | CLI account manager |
| `install.sh` | Raspberry Pi installer/service setup script |
| `requirements.txt` | Python dependencies |
| `start.bat` | Legacy Windows launcher for the basic server (full feature set targets Linux/Pi) |

## Requirements

- Raspberry Pi OS (64-bit recommended; OpenCode requires a 64-bit userland) or another Linux system
- Python 3 with `venv`
- `git` (for the Projects page)
- `ufw` (for the firewall rules added by the Apps page)
- Optional for Remote Desktop: a desktop session plus a local-only VNC server on `127.0.0.1:5901` (e.g. `wayvnc`)

Python packages are installed from `requirements.txt`:
`Flask>=3.0`, `psutil>=5.9`, `simple-websocket==1.0.0`.

## Quick start — Raspberry Pi / Linux

1. Clone or copy this folder to the machine:

   ```bash
   git clone https://github.com/whoiscooper/file-server-raspberry-pi.git file-server
   cd file-server
   ```

2. Make sure the extra system tools are available (optional but needed for
   Projects/Apps):

   ```bash
   sudo apt-get update
   sudo apt-get install -y git ufw python3-venv python3-pip
   ```

3. Run the installer:

   ```bash
   bash install.sh
   ```

   `install.sh` is safe to re-run. It:
   - creates `.venv` and installs `requirements.txt`
   - creates `config.py` from `config.example.py` if missing (edit it!)
   - asks for an admin username/password if `users.json` is missing
   - creates the `fileserver` service user and a systemd unit
   - starts the server and prints the LAN URL

4. Open `http://<pi-ip>:8000` and log in.

Logs: `journalctl -u fileserver -f` · Restart: `sudo systemctl restart fileserver`

### Manual / development run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.py config.py    # edit SECRET_KEY and STORAGE_DIR
.venv/bin/python add_user.py admin yourpassword --root . --admin
.venv/bin/python app.py
```

### Passwordless sudo for admin tools (optional)

The Apps installer and sudo commands from the Terminal/AI page run as the
`fileserver` service user. To allow them without a password prompt:

```bash
echo 'fileserver ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/90-fileserver
sudo chmod 440 /etc/sudoers.d/90-fileserver
```

Only do this on a trusted private network and when you want the admin tools
to be able to install packages and change system services.

## Configuration (`config.py`)

Copy `config.example.py` → `config.py` and edit:

| Setting | Meaning |
|---|---|
| `PORT` | port to listen on (default `8000`) |
| `STORAGE_DIR` | where files live, relative to the project or absolute (default `storage`) |
| `SECRET_KEY` | long random string that signs login cookies — **change this** |
| `MAX_UPLOAD_BYTES` | maximum upload size per request (default 2 GB) |
| `PI_USER` | optional Linux desktop user for Samba/Syncthing/Remote Desktop; defaults to the owner of the project folder |

`config.py`, `users.json`, `storage/`, `projects/`, and test/runtime files are
listed in `.gitignore`. Keep your real configuration and user data out of git.

## Users

Each account has a storage root inside `STORAGE_DIR`. From the web UI, an admin
can create accounts, reset passwords, and delete accounts (optionally deleting
the user's folder and trash). From the command line:

```bash
python add_user.py alice s3cretpass          # sees storage/alice/
python add_user.py bob s3cretpass            # sees storage/bob/
python add_user.py admin pw --root . --admin # sees everything
```

Re-running the command for an existing name updates its password. Admin
accounts cannot be deleted from the web UI.

## Apps page notes

- Install actions run through `sudo` and add UFW firewall rules only for the
  local subnet configured in `app.py` as `APP_UFW_SRC` (default
  `192.168.1.0/24`). **Change it to match your own LAN** before installing apps
  if your network differs.
- Samba: after install, run `sudo smbpasswd -a <your Pi username>` in the
  Terminal to set the network share password.
- Syncthing runs as `PI_USER`; manage it at `http://<pi-ip>:8384`.
- qBittorrent's Web UI has no password by default and is LAN-only — enable
  authentication inside qBittorrent if you do not fully trust your LAN.
- OpenCode is installed natively under `/opt/opencode` (64-bit required) and
  is available in the AI page and Terminal.

## Projects page notes

- Projects live in `projects/` under the app folder (admin only, not tracked in
  this repository).
- Linking GitHub stores a personal access token in `projects/.github.json`
  with mode `600`; the token is never returned to the browser and is only used
  server-side for API calls and git operations.
- For pushing, the token needs **Contents: Read and write** access to the
  repository (for a fine-grained token), or `repo` scope for a classic token.
- Pull/push is available for projects imported from GitHub.

## Remote Desktop notes

- `novnc/` is bundled, but the local VNC server is not installed by
  `install.sh`. On a Pi desktop, run a VNC server bound to `127.0.0.1:5901`
  under your desktop user (for example `wayvnc 127.0.0.1 5901` from the
  desktop session) and keep port 5901 unexposed.
- The browser only talks to the dashboard's same-origin `/ws/remote`
  WebSocket; only admin accounts can connect.

## Update / back up

- **Update the code:** pull/copy the new project files over the old folder and
  restart the service:

  ```bash
  git pull
  .venv/bin/pip install -r requirements.txt
  sudo systemctl restart fileserver
  ```

  Because `config.py`, `users.json`, `storage/`, and `projects/` are ignored,
  updates leave your settings and data untouched.
- **Back up:** copy `storage/`, `projects/`, `config.py`, and `users.json`
  somewhere safe. Treat `projects/.github.json` as a secret if present.

## Security notes

- Intended for a **trusted local network** — do not expose the dashboard to
  the internet or port-forward it. Restrict ports 22 and 8000 to your LAN with
  UFW.
- Passwords are stored as salted hashes (Werkzeug) in `users.json`; files are
  checked against each user's root, and symlinks/`..` traversal are rejected.
- Uploaded filenames are sanitized, upload size is capped, and HTML/SVG previews
  are served as inert content.
- Admin features (Terminal, Remote Desktop, AI, Projects, Apps) are powerful:
  the AI/agent and Terminal can run commands as the `fileserver` service user,
  and with passwordless sudo can change the system. Keep admin accounts
  private.
- Never commit `config.py`, `users.json`, `projects/.github.json`, or your
  `storage/` files; `.gitignore` covers the standard locations.

## Third-party components

- **noVNC 1.6** static files are bundled under `novnc/` — see
  `novnc/COPYRIGHT` for its license and notices.
- **xterm.js** is bundled under `static/` for the Terminal UI.
