# Pi File Server

A fast, animated, multi-user file server for a Raspberry Pi (or any PC).
Runs entirely on your local network — no internet or CDN needed.

## Features

- 🏠 **CasaOS-style dashboard**: app tiles, collapsible sidebar, and **live system widgets** (CPU, RAM, storage, uptime — animated rings, polled every 3 s, real numbers via `psutil`, degrades gracefully where a stat isn't available)
- 🔐 **Login** with hashed passwords, one storage root per user
- 📂 Browse with breadcrumbs, sort, and **search**
- ⬆️ Upload (button or drag & drop) with **per-file live progress** — large files stream, never loaded into RAM
- ⬇️ Download files; folders are zipped to a temp file and streamed
- 👁 **Previews** for images, video, audio, text and PDF
- ✏️ Rename, 📦 move, 🗑 **delete to trash with restore**
- 🚫 Never silently overwrites: duplicates become `name (1).ext`
- 💾 Disk usage bar, 🌙/☀️ dark & light themes
- 🗂 File manager with **list/grid toggle**, breadcrumbs, drag-and-drop upload zone, **right-click / kebab context menus**, and a sidebar quick-access folder list
- 🎞 Smooth animations everywhere: staggered list entry, skeletons, toasts — respects `prefers-reduced-motion`
- 🛡 Path-traversal + symlink protection, upload size limit, safe filenames, SVG served as inert text

## Quick start — Windows

1. Install [Python 3](https://python.org) if you don't have it.
2. Double-click **`start.bat`** (or run it in a terminal). It creates a
   `.venv` inside the project folder, installs dependencies there, and
   starts the server.
3. First run: it creates `config.py` from the example. Edit `config.py`
   (set a `SECRET_KEY`), then create a user:

   ```
   .venv\Scripts\activate
   python add_user.py admin mypassword --root . --admin
   ```

4. Open **http://127.0.0.1:8000** and log in.

## Quick start — Raspberry Pi

1. Copy this project folder to the Pi, e.g. with scp from your PC:

   ```
   scp -r file-server pi@<pi-ip>:~
   ```

2. On the Pi:

   ```
   cd ~/file-server
   bash install.sh
   ```

   The script installs `python3-venv`/`python3-pip` via apt, creates a
   virtualenv inside the project, creates a non-root `fileserver` user,
   installs a **systemd service** (starts on boot, restarts on crash),
   and prints the LAN URL. Running it again is safe — it never deletes
   files or config.

3. Open `http://<pi-ip>:8000` from any device on your network.

Logs: `journalctl -u fileserver -f` · Restart: `sudo systemctl restart fileserver`

## Configuration (`config.py`)

Copy `config.example.py` → `config.py` and edit:

| Setting | Meaning |
|---|---|
| `PORT` | port to listen on (default 8000) |
| `STORAGE_DIR` | where files live (e.g. `/mnt/usb-drive/fileserver`) |
| `SECRET_KEY` | long random string, signs login cookies |
| `MAX_UPLOAD_BYTES` | upload size cap (default 2 GB) |
| `PI_USER` | optional Linux desktop user for Samba/Syncthing/remote desktop (defaults to the project folder owner) |

## Users

Each user sees only their own folder inside `STORAGE_DIR` — that's the
whole per-account model, so adding an account is one command:

```
python add_user.py alice s3cretpass          # sees storage/alice/
python add_user.py bob s3cretpass            # sees storage/bob/
python add_user.py admin pw --root . --admin # sees everything
```

Re-running the command for an existing name updates their password.

## Update / back up

- **Update the code:** copy the new project folder over the old one on
  the Pi, then `sudo systemctl restart fileserver`. Your `config.py`,
  `users.json` and `storage/` are untouched if you don't copy over them.
- **Back up files:** just copy the `storage/` folder somewhere safe
  (`tar czf backup.tar.gz storage/` on the Pi, or drag-copy on Windows).

## Security notes

- Intended for a **trusted local network** — do not expose to the internet.
- Passwords are stored hashed (werkzeug PBKDF2) in `users.json`.
- All paths are resolved and checked against the user's root; symlinks
  and `..` traversal are rejected.
- Uploaded filenames are sanitized; HTML/SVG are previewed as plain text
  and never served as active content.
