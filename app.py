"""
Pi File Server — multi-user, streaming file server for Raspberry Pi / Windows.

Features: login (hashed passwords), per-user storage roots, browse, upload
(streamed, no-overwrite), download (streamed, folders zipped to temp file),
rename, move, delete-to-trash with restore, new folder, search, previews
(image/video/audio/text/PDF), auto-sorted smart views (Photos, Downloads,
Backups, Media), disk usage, live system stats for the dashboard.

Run:  python app.py        (reads config.py)
"""
import base64
import fcntl
import json
import os
import platform
import pty
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

from flask import (Flask, Response, abort, after_this_request, jsonify,
                   render_template, request, send_file, send_from_directory, session)
from simple_websocket import ConnectionClosed, Server
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.serving import WSGIRequestHandler

import projects as proj

BASE_DIR = Path(__file__).parent.resolve()

# ---------- config ----------
try:
    import config
except ImportError:
    sys.exit("config.py not found. Copy config.example.py to config.py and edit it.")

def _detect_pi_user():
    """Linux desktop user for this install (Samba/Syncthing/remote desktop)."""
    try:
        import pwd
        name = pwd.getpwuid(BASE_DIR.stat().st_uid).pw_name
        if name not in ("root", "fileserver"):
            return name
    except Exception:
        pass
    return os.environ.get("SUDO_USER") or os.environ.get("PI_USER") or "pi"


PI_USER = getattr(config, "PI_USER", None) or _detect_pi_user()
PI_HOME = getattr(config, "PI_HOME", None) or f"/home/{PI_USER}"

STORAGE = Path(config.STORAGE_DIR)
if not STORAGE.is_absolute():
    STORAGE = (BASE_DIR / STORAGE)
STORAGE = STORAGE.resolve()
STORAGE.mkdir(parents=True, exist_ok=True)

TRASH = STORAGE / ".trash"
TRASH.mkdir(exist_ok=True)

USERS_FILE = BASE_DIR / "users.json"
USERS_LOCK = threading.Lock()

# Last successfully-parsed users dict. If a read ever hits a transient I/O
# hiccup (SD cards do that), auth keeps working from this snapshot instead of
# logging everyone out.
_LAST_GOOD_USERS = {}


def load_users():
    global _LAST_GOOD_USERS
    for attempt in range(3):
        if USERS_FILE.exists():
            try:
                data = json.loads(USERS_FILE.read_text(encoding="utf-8")).get("users", {})
                _LAST_GOOD_USERS = data
                return data
            except (json.JSONDecodeError, OSError):
                # A concurrent atomic write can briefly swap files under us;
                # retry once or twice before falling back to the snapshot.
                time.sleep(0.05 * (attempt + 1))
        else:
            return {}
    return dict(_LAST_GOOD_USERS)


def save_users(users):
    """Atomic write: a reader never sees a truncated or empty users.json.
    Ownership/mode are restored on the temp file before it replaces the real
    one, so users.json stays PI_USER:fileserver 660 like the rest of the repo."""
    tmp = USERS_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps({"users": users}, indent=2), encoding="utf-8")
        try:
            subprocess.run(["sudo", "-n", "chown", f"{PI_USER}:fileserver", str(tmp)],
                           capture_output=True, timeout=5)
            subprocess.run(["sudo", "-n", "chmod", "660", str(tmp)],
                           capture_output=True, timeout=5)
        except Exception:
            pass
        try:
            tmp.chmod(0o660)
        except OSError:
            pass
        os.replace(tmp, USERS_FILE)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["MAX_CONTENT_LENGTH"] = getattr(config, "MAX_UPLOAD_BYTES", 2 * 1024 * 1024 * 1024)
app.config["SECRET_KEY"] = config.SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# WebSocket terminal: ping idle clients so dead phone connections don't leave shells behind.
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}


@app.after_request
def _no_store_html(resp):
    # Always serve the latest UI so phones don't hold onto an old cached page.
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Pragma"] = "no-cache"
    return resp


# ---------- helpers ----------


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def current_user():
    name = session.get("user")
    if not name:
        return None
    u = load_users().get(name)
    if not u:
        session.clear()
        return None
    return {"name": name, **u}


def login_required(fn):
    from functools import wraps
    @wraps(fn)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return jsonify({"error": "login required"}), 401
        return fn(user, *a, **kw)
    return wrapper


def admin_required(fn):
    from functools import wraps
    @wraps(fn)
    def wrapper(*a, **kw):
        user = current_user()
        if not user:
            return jsonify({"error": "login required"}), 401
        if not user.get("admin"):
            return jsonify({"error": "admin only"}), 403
        return fn(user, *a, **kw)
    return wrapper


def user_root(user):
    """Absolute path of this user's storage root."""
    root = (STORAGE / user["root"]).resolve() if user["root"] != "." else STORAGE
    # final containment guarantee
    if not _contained(root, STORAGE):
        abort(403)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _contained(child, parent):
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def sanitize_name(name):
    """Strip anything dangerous from a client-supplied filename."""
    name = (name or "").strip()
    name = name.replace("\\", "/").split("/")[-1]          # no separators
    name = name.lstrip(".") or "unnamed"                    # no hidden/.. names
    bad = '<>:"|?*\0'
    name = "".join(c for c in name if c not in bad).strip()
    return name[:200] or "unnamed"


def safe_path(user, rel, must_exist=True):
    """Resolve rel inside the user's root. Blocks traversal and symlinks."""
    root = user_root(user)
    rel = (rel or "").strip("/").replace("\\", "/")
    p = (root / rel).resolve()
    if not _contained(p, root):
        raise PermissionError("Path traversal blocked")
    if p.is_symlink():
        raise PermissionError("Symlinks are not allowed")
    # ensure no ancestor is a symlink escaping the root
    cur = p
    while cur != root:
        if cur.is_symlink():
            raise PermissionError("Symlinks are not allowed")
        cur = cur.parent
    if must_exist and not p.exists():
        raise FileNotFoundError("Not found")
    return p


def stat_entry(p, rel_parent):
    st = p.stat()
    is_dir = p.is_dir()
    return {
        "name": p.name,
        "path": f"{rel_parent}/{p.name}".lstrip("/"),
        "is_dir": is_dir,
        "size": 0 if is_dir else st.st_size,
        "size_human": "—" if is_dir else human_size(st.st_size),
        "modified": int(st.st_mtime),
        "modified_human": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
    }


def list_dir(d, rel):
    entries = []
    for p in sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if p.name == ".trash":
            continue
        try:
            entries.append(stat_entry(p, rel))
        except OSError:
            pass
    return entries


# ---------- smart categories (auto-sorted views) ----------
#
# Each accessible regular file belongs to exactly one smart view, so the four
# views together always cover every file in the user's allowed storage.
# Nothing is moved or hidden: these are read-only virtual collections built on
# demand, and every item action still goes through safe_path()/user_root().

SMART_TITLES = {"photos": "Photos", "downloads": "Downloads",
                "backups": "Backups", "media": "Media"}

IMAGE_EXTS = {
    "jpg", "jpeg", "jpe", "jfif", "png", "apng", "gif", "webp", "bmp",
    "tif", "tiff", "heic", "heif", "avif", "svg", "ico", "psd", "xcf",
    "raw", "cr2", "cr3", "nef", "arw", "dng", "orf", "rw2", "raf",
}
MEDIA_EXTS = {
    # video
    "mp4", "m4v", "mkv", "mov", "avi", "wmv", "flv", "webm", "mpg", "mpeg",
    "mpe", "3gp", "3g2", "ts", "m2ts", "mts", "ogv", "vob",
    # audio
    "mp3", "wav", "flac", "aac", "m4a", "m4b", "ogg", "oga", "opus", "wma",
    "aiff", "aif", "alac", "amr", "mid", "midi",
}
BACKUP_EXTS = {
    "zip", "zipx", "rar", "7z", "tar", "gz", "tgz", "bz2", "tbz2", "xz",
    "txz", "zst", "lz", "lz4", "lzo", "cab", "arj", "iso", "img", "ima",
    "dmg", "vhd", "vhdx", "vmdk", "vdi", "qcow2", "gho", "tib", "wim",
    "bak", "backup", "old", "orig", "dump", "sql", "sqlite", "sqlite3",
    "swp", "swo",
}
BACKUP_DIR_RE = re.compile(r"(?:^|[ _.-])backups?(?:$|[ _.-])")


def iter_user_files(root):
    """Yield every regular file under root that the user may access.

    Skips the internal .trash folder, symlinks (they could escape the root)
    and anything unreadable. Hidden dotfiles are included: users should
    always see all of their files.
    """
    root = Path(root).resolve()
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                items = list(it)
        except OSError:
            continue
        for ent in items:
            if ent.name == ".trash":
                continue
            try:
                if ent.is_symlink():
                    continue
                if ent.is_dir(follow_symlinks=False):
                    stack.append(Path(ent.path))
                    continue
                if not ent.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            p = Path(ent.path)
            try:
                p.relative_to(root)
            except ValueError:
                continue
            yield p


def smart_category_for(p, root):
    ext = p.suffix.lower().lstrip(".")
    if ext in IMAGE_EXTS:
        return "photos"
    if ext in MEDIA_EXTS:
        return "media"
    if ext in BACKUP_EXTS:
        return "backups"
    rel_parts = p.relative_to(root).parts[:-1]
    folder_parts = (root.name,) + rel_parts
    for part in folder_parts:
        if BACKUP_DIR_RE.search(part.lower()):
            return "backups"
    # Everything else (documents, installers, code, unknown extensions) is
    # collected in Downloads so no file is ever left out of the smart views.
    return "downloads"


def smart_entry(p, root):
    rel = p.relative_to(root)
    folder = rel.parent.as_posix()
    if folder == ".":
        folder = ""
    e = stat_entry(p, folder)
    e["is_dir"] = False
    e["folder"] = folder
    return e


def unique_path(p):
    """Return a path that does not exist: appends ' (1)', ' (2)'… Never overwrites."""
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    for i in range(1, 10000):
        cand = p.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
    raise FileExistsError("Could not find a free name")


def trash_dir(user):
    d = TRASH / user["name"]
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- auth ----------


@app.post("/api/login")
def api_login():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    users = load_users()
    u = users.get(name)
    if not u or not check_password_hash(u["password_hash"], data.get("password") or ""):
        time.sleep(0.4)  # slow brute force
        return jsonify({"error": "wrong name or password"}), 401
    session.clear()
    session["user"] = name
    session.permanent = True
    return jsonify({"ok": True, "name": name, "root": u["root"], "admin": u.get("admin", False)})


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/me")
def api_me():
    u = current_user()
    if not u:
        return jsonify({"user": None})
    return jsonify({"user": {"name": u["name"], "root": u["root"], "admin": u.get("admin", False)}})


# ---------- user management (admin only) ----------


@app.get("/api/users")
@admin_required
def api_users(user):
    with USERS_LOCK:
        users = load_users()
    items = []
    for n, u in users.items():
        root = u.get("root", ".")
        # Show whether the folder still exists — a deleted folder is recreated
        # empty the next time the user logs in, so admins are never surprised.
        folder_exists = True
        if root and root != ".":
            try:
                folder_exists = (STORAGE / root).is_dir()
            except OSError:
                folder_exists = False
        items.append({"name": n, "root": root, "admin": bool(u.get("admin")),
                      "folder_exists": folder_exists})
    items.sort(key=lambda x: x["name"].lower())
    try:
        folders = sorted(p.name for p in STORAGE.iterdir()
                         if p.is_dir() and not p.name.startswith("."))
    except OSError:
        folders = []
    return jsonify({"users": items, "folders": folders})


@app.post("/api/users")
@admin_required
def api_users_create(user):
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    password = data.get("password") or ""
    folder = (data.get("folder") or name).strip()

    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", name):
        return jsonify({"error": "Username must be 1-32 chars: letters, numbers, _ or -"}), 400
    if not isinstance(password, str) or len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters"}), 400
    if len(password) > 200:
        return jsonify({"error": "Password is too long"}), 400
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}", folder):
        return jsonify({"error": "Folder must be 1-64 chars: letters, numbers, spaces, _ . -"}), 400

    with USERS_LOCK:
        users = load_users()
        if name in users:
            return jsonify({"error": f"User '{name}' already exists"}), 409
        for other, u in users.items():
            if (u.get("root") or "").lower() == folder.lower():
                return jsonify({"error": f"Folder '{folder}' is already assigned to '{other}'"}), 409
        target = (STORAGE / folder).resolve()
        if not _contained(target, STORAGE) or target == STORAGE:
            return jsonify({"error": "Invalid folder"}), 400
        target.mkdir(parents=True, exist_ok=True)
        users[name] = {
            "password_hash": generate_password_hash(password),
            "root": folder,
            "admin": False,
        }
        save_users(users)
    return jsonify({"ok": True, "name": name, "root": folder})


@app.post("/api/users/password")
@admin_required
def api_users_password(admin):
    """Admin resets an account's password. The user is logged back in with
    their session intact, but must use the new password next time."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    password = data.get("password") or ""
    if not isinstance(password, str) or len(password) < 4:
        return jsonify({"error": "Password must be at least 4 characters"}), 400
    if len(password) > 200:
        return jsonify({"error": "Password is too long"}), 400
    with USERS_LOCK:
        users = load_users()
        if name not in users:
            return jsonify({"error": f"User '{name}' does not exist"}), 404
        users[name]["password_hash"] = generate_password_hash(password)
        save_users(users)
    return jsonify({"ok": True, "name": name})


@app.post("/api/users/delete")
@admin_required
def api_users_delete(admin):
    """Delete an account. Optionally also delete the user's folder with all
    files inside it, plus their trash. Admin accounts can never be deleted
    here (that keeps at least one way into the server), and you cannot delete
    your own account while signed in with it."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    delete_files = bool(data.get("delete_files"))
    delete_trash = bool(data.get("delete_trash"))

    with USERS_LOCK:
        users = load_users()
        target = users.get(name)
        if not target:
            return jsonify({"error": f"User '{name}' does not exist"}), 404
        if target.get("admin"):
            return jsonify({"error": "Admin accounts cannot be deleted from the web UI"}), 400
        if name == admin["name"]:
            return jsonify({"error": "You cannot delete the account you are signed in with"}), 400
        root_name = target.get("root") or ""
        users.pop(name)
        save_users(users)

    removed = []
    if delete_files and root_name and root_name != ".":
        folder = (STORAGE / root_name).resolve()
        if _contained(folder, STORAGE) and folder != STORAGE and folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            removed.append(f"storage/{root_name}")
    if delete_trash:
        trash = TRASH / name
        if trash.is_dir():
            shutil.rmtree(trash, ignore_errors=True)
            removed.append("their trash")
    return jsonify({"ok": True, "name": name, "removed": removed})


# ---------- real interactive terminal over WebSocket (admin only) ----------


def _term_env():
    env = dict(os.environ)
    env.update({
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "LANG": env.get("LANG") or "C.UTF-8",
        "LC_ALL": env.get("LC_ALL") or "C.UTF-8",
    })
    return env


def _set_winsize(fd, rows, cols):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except (OSError, ValueError):
        pass


def _reap_term(pid, fd, reaped):
    """Terminate the shell (if still alive) and close the PTY master."""
    if not reaped:
        try:
            os.killpg(pid, signal.SIGHUP)
        except OSError:
            pass
        deadline = time.time() + 0.6
        while time.time() < deadline:
            try:
                got, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                break
            if got:
                break
            time.sleep(0.03)
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
    try:
        os.close(fd)
    except OSError:
        pass


def _run_terminal(ws):
    """Bridge a browser xterm.js terminal to a real bash PTY."""
    from urllib.parse import urlparse

    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        try:
            ws.close(1008, "bad origin")
        except Exception:
            pass
        return
    user = current_user()
    if not user or not user.get("admin"):
        try:
            ws.close(1008, "admin only")
        except Exception:
            pass
        return

    env = _term_env()
    try:
        pid, fd = pty.fork()
    except OSError:
        try:
            ws.send(json.dumps({"type": "error", "message": "Could not start a shell"}))
        except Exception:
            pass
        return

    term_cwd = STORAGE
    want_dir = (request.args.get("cwd") or "").strip()
    if want_dir.startswith("project:"):
        try:
            term_cwd = proj._project_dir(want_dir.split(":", 1)[1], must_exist=True)
        except Exception:
            term_cwd = STORAGE

    if pid == 0:  # child: replace with interactive bash on the PTY
        try:
            os.chdir(str(term_cwd))
            os.execve("/bin/bash", ["/bin/bash", "-i"], env)
        except Exception:
            pass
        os._exit(127)

    # parent: pump bytes between the PTY and the WebSocket
    _set_winsize(fd, 30, 100)
    os.set_blocking(fd, False)
    reaped = False
    pty_closed = False
    try:
        while True:
            try:
                readable, _, _ = select.select([fd], [], [], 0.02)
            except (OSError, ValueError):
                break
            if readable:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    chunk = None
                except OSError:
                    chunk = b""
                if chunk == b"":
                    pty_closed = True
                    break
                if chunk:
                    try:
                        ws.send(chunk)
                    except Exception:
                        break
            try:
                msg = ws.receive(timeout=0)
            except ConnectionClosed:
                break
            except Exception:
                break
            if msg is None:
                continue
            if isinstance(msg, bytes):
                try:
                    msg = msg.decode("utf-8", "replace")
                except Exception:
                    continue
            try:
                data = json.loads(msg)
            except Exception:
                continue
            kind = data.get("type")
            if kind == "input":
                text = data.get("data")
                if not isinstance(text, str) or not text:
                    continue
                raw = text.encode("utf-8", "replace")[:65536]
                try:
                    os.write(fd, raw)
                except (BlockingIOError, OSError):
                    pass
            elif kind == "resize":
                try:
                    cols = max(10, min(400, int(data.get("cols", 100))))
                    rows = max(4, min(200, int(data.get("rows", 30))))
                    _set_winsize(fd, rows, cols)
                except (TypeError, ValueError):
                    pass
    finally:
        if pty_closed:
            try:
                _, status = os.waitpid(pid, 0)
                reaped = True
                code = os.waitstatus_to_exitcode(status)
                try:
                    ws.send(json.dumps({"type": "exit", "code": code}))
                except Exception:
                    pass
            except ChildProcessError:
                reaped = True
        _reap_term(pid, fd, reaped)



class _EndWebSocket(Response):
    """Finish a WebSocket route without letting Werkzeug write an HTTP response.

    The WebSocket close frame has already gone out on the raw socket. If we
    returned a normal response, Werkzeug's dev server would append HTTP bytes
    to the WebSocket stream and browsers would reject the close handshake with
    "Invalid frame header". Raising ConnectionError makes Werkzeug treat the
    connection as dropped and silently close the socket instead.
    """

    def __init__(self):
        super().__init__(status=204)

    def __call__(self, environ, start_response):
        sock = environ.get("werkzeug.socket")
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        raise ConnectionError("websocket session complete")


@app.route("/ws/terminal", websocket=True)
def ws_terminal():
    ws = Server(request.environ, **app.config.get("SOCK_SERVER_OPTIONS", {}))
    try:
        _run_terminal(ws)
    except ConnectionClosed:
        pass
    except Exception:
        app.logger.exception("terminal session error")
    finally:
        try:
            ws.close(1000)
        except Exception:
            pass
    return _EndWebSocket()


# ---------- remote desktop (admin only): noVNC over the dashboard ----------
# A local-only wayvnc instance listens on 127.0.0.1:5901 (see remote-vnc.service).
# Browsers never reach that port directly: the admin-only WebSocket below
# bridges it through the normal dashboard port (8000), protected by the same
# session cookie and same-origin check as the terminal.

NOVNC_DIR = BASE_DIR / "novnc"
REMOTE_VNC_HOST = "127.0.0.1"
REMOTE_VNC_PORT = 5901


def _remote_vnc_available():
    try:
        with socket.create_connection((REMOTE_VNC_HOST, REMOTE_VNC_PORT), timeout=0.4):
            return True
    except OSError:
        return False


def _vnc_send_all(sock, data):
    """Write all bytes to the non-blocking VNC socket, waiting when needed."""
    view = memoryview(data)
    while len(view):
        try:
            sent = sock.send(view)
        except BlockingIOError:
            try:
                _, writable, _ = select.select([], [sock], [], 0.2)
            except (OSError, ValueError):
                return False
            if not writable:
                continue
            continue
        except OSError:
            return False
        if sent <= 0:
            return False
        view = view[sent:]
    return True


def _run_remote(ws):
    """Bridge an admin's browser WebSocket to the local-only VNC server."""
    from urllib.parse import urlparse

    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.host:
        try:
            ws.close(1008, "bad origin")
        except Exception:
            pass
        return
    user = current_user()
    if not user or not user.get("admin"):
        try:
            ws.close(1008, "admin only")
        except Exception:
            pass
        return

    try:
        vnc = socket.create_connection((REMOTE_VNC_HOST, REMOTE_VNC_PORT), timeout=5)
    except OSError:
        try:
            ws.close(1011, "remote desktop unavailable")
        except Exception:
            pass
        return

    vnc.setblocking(False)
    try:
        while True:
            try:
                readable, _, _ = select.select([vnc], [], [], 0.015)
            except (OSError, ValueError):
                break
            if readable:
                try:
                    chunk = vnc.recv(65536)
                except BlockingIOError:
                    chunk = None
                except OSError:
                    break
                if chunk == b"":
                    break
                if chunk:
                    try:
                        ws.send(chunk)
                    except Exception:
                        break
            try:
                msg = ws.receive(timeout=0)
            except ConnectionClosed:
                break
            except Exception:
                break
            if msg is None:
                continue
            if isinstance(msg, str):
                # noVNC sends binary frames for the RFB byte stream.
                continue
            if not _vnc_send_all(vnc, msg):
                break
    finally:
        try:
            vnc.close()
        except OSError:
            pass


@app.route("/ws/remote", websocket=True)
def ws_remote():
    ws = Server(request.environ, **app.config.get("SOCK_SERVER_OPTIONS", {}))
    try:
        _run_remote(ws)
    except ConnectionClosed:
        pass
    except Exception:
        app.logger.exception("remote desktop session error")
    finally:
        try:
            ws.close(1000)
        except Exception:
            pass
    return _EndWebSocket()


@app.get("/api/remote/status")
@admin_required
def api_remote_status(user):
    """Whether the local-only VNC server is currently accepting connections."""
    return jsonify({"available": _remote_vnc_available()})


@app.get("/remote")
@app.get("/remote/")
@admin_required
def remote_page(user):
    return send_from_directory(NOVNC_DIR, "vnc.html")


@app.get("/remote/<path:filename>")
@admin_required
def remote_asset(user, filename):
    return send_from_directory(NOVNC_DIR, filename)


# ---------- files ----------


@app.get("/api/list")
@login_required
def api_list(user):
    try:
        d = safe_path(user, request.args.get("path", ""))
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    if not d.is_dir():
        return jsonify({"error": "not a directory"}), 404
    return jsonify({"path": (request.args.get("path", "") or "").strip("/"),
                    "entries": list_dir(d, request.args.get("path", "").strip("/"))})


@app.get("/api/search")
@login_required
def api_search(user):
    q = (request.args.get("q") or "").lower().strip()
    if not q:
        return jsonify({"results": []})
    root = user_root(user)
    results = []
    for p in iter_user_files(root):
        if q not in p.name.lower():
            continue
        if len(results) >= 200:
            break
        try:
            results.append(stat_entry(p, p.parent.relative_to(root).as_posix()))
        except OSError:
            pass
    return jsonify({"results": results})


@app.get("/api/categories")
@login_required
def api_categories(user):
    """Counts for the dashboard smart-view tiles."""
    root = user_root(user)
    counts = {k: 0 for k in SMART_TITLES}
    total = 0
    for p in iter_user_files(root):
        counts[smart_category_for(p, root)] += 1
        total += 1
    return jsonify({"categories": counts, "total": total})


@app.get("/api/category/<name>")
@login_required
def api_category(user, name):
    """All files in the user's allowed storage that belong to one smart view."""
    if name not in SMART_TITLES:
        return jsonify({"error": "unknown category"}), 404
    root = user_root(user)
    entries = []
    for p in iter_user_files(root):
        if smart_category_for(p, root) != name:
            continue
        try:
            entries.append(smart_entry(p, root))
        except OSError:
            pass
    entries.sort(key=lambda e: e["name"].lower())
    return jsonify({"category": name, "title": SMART_TITLES[name],
                    "count": len(entries), "entries": entries})


@app.get("/api/disk")
@login_required
def api_disk(user):
    total, used, free = shutil.disk_usage(STORAGE)
    return jsonify({
        "total": total, "used": used, "free": free,
        "total_human": human_size(total), "used_human": human_size(used),
        "free_human": human_size(free),
        "percent": round(used / total * 100, 1) if total else 0,
    })


@app.post("/api/mkdir")
@login_required
def api_mkdir(user):
    rel = (request.json.get("path") or "").strip("/")
    try:
        p = safe_path(user, rel, must_exist=False)
        p.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        return jsonify({"error": "A file or folder with that name already exists"}), 409
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    return jsonify({"ok": True})


@app.post("/api/upload")
@login_required
def api_upload(user):
    rel = (request.form.get("path") or "").strip("/")
    try:
        d = safe_path(user, rel, must_exist=False)
        d.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403

    saved, skipped = [], []
    for f in request.files.getlist("files"):
        if not f.filename:
            continue
        app.logger.info("UPLOAD user=%s dir=%s filename=%r", user, rel, f.filename)
        dest = unique_path(d / sanitize_name(f.filename))
        if dest.name != sanitize_name(f.filename):
            skipped.append({"original": f.filename, "saved_as": dest.name})
        # werkzeug streams to a temp file on disk; copy in chunks (Pi-safe)
        with open(dest, "wb") as out:
            while True:
                chunk = f.stream.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        saved.append(dest.name)
    return jsonify({"saved": saved, "renamed": skipped})


@app.get("/api/download")
@login_required
def api_download(user):
    try:
        p = safe_path(user, request.args.get("path", ""))
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        abort(404)
    if p.is_dir():
        # zip to a temp file on disk (never in RAM — Pi-safe), then stream it
        tmp = Path(tempfile.gettempdir()) / f"fs-zip-{uuid.uuid4().hex}.zip"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            for f in sorted(iter_user_files(p)):
                z.write(f, f.relative_to(p))
        resp = send_file(tmp, as_attachment=True, download_name=p.name + ".zip")
        resp.call_on_close(lambda: tmp.unlink(missing_ok=True))
        return resp
    return send_from_directory(p.parent, p.name, as_attachment=True)


@app.get("/api/preview")
@login_required
def api_preview(user):
    """Inline preview with a strict, safe content-type allowlist."""
    try:
        p = safe_path(user, request.args.get("path", ""))
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        abort(404)
    if p.is_dir():
        abort(404)
    ext = p.suffix.lower()
    ctype = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
        ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
        ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4",
        ".pdf": "application/pdf",
        ".txt": "text/plain", ".md": "text/plain", ".log": "text/plain",
        ".json": "text/plain", ".csv": "text/plain", ".py": "text/plain",
        ".js": "text/plain", ".css": "text/plain", ".html": "text/plain",
        ".xml": "text/plain", ".yml": "text/plain", ".yaml": "text/plain",
        ".svg": "text/plain",  # SVG served as plain text — never as image/svg+xml (XSS)
    }.get(ext)
    if not ctype:
        return jsonify({"error": "no preview available"}), 415
    resp = send_from_directory(p.parent, p.name, mimetype=ctype, conditional=True)
    resp.headers["Content-Disposition"] = "inline"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "default-src 'none'"
    return resp


@app.post("/api/rename")
@login_required
def api_rename(user):
    data = request.json
    try:
        src = safe_path(user, data.get("path", ""))
        dst = safe_path(user, (src.parent.relative_to(user_root(user)).as_posix()
                               + "/" + sanitize_name(data.get("new_name", ""))).strip("/"),
                        must_exist=False)
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    if dst.exists():
        return jsonify({"error": "A file with that name already exists"}), 409
    src.rename(dst)
    return jsonify({"ok": True, "name": dst.name})


@app.post("/api/move")
@login_required
def api_move(user):
    data = request.json
    try:
        src = safe_path(user, data.get("path", ""))
        dst_dir = safe_path(user, data.get("dest", ""))
        dst = unique_path(dst_dir / src.name)
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    if dst_dir == src.parent or _contained(src, dst_dir):
        return jsonify({"error": "cannot move a folder into itself"}), 400
    shutil.move(str(src), str(dst))
    return jsonify({"ok": True, "name": dst.name})


@app.post("/api/delete")
@login_required
def api_delete(user):
    """Move to the user's trash — never a hard delete from the UI."""
    rel = (request.json.get("path") or "").strip("/")
    try:
        p = safe_path(user, rel)
    except PermissionError:
        return jsonify({"error": "forbidden"}), 403
    except FileNotFoundError:
        return jsonify({"error": "not found"}), 404
    root = user_root(user)
    if p == root:
        return jsonify({"error": "cannot delete your root folder"}), 400
    dest = unique_path(trash_dir(user) / p.name)
    shutil.move(str(p), str(dest))
    return jsonify({"ok": True})


# ---------- trash ----------


@app.get("/api/trash")
@login_required
def api_trash(user):
    d = trash_dir(user)
    entries = []
    for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            e = stat_entry(p, "")
            e["deleted_from"] = user["root"]
            entries.append(e)
        except OSError:
            pass
    return jsonify({"entries": entries})


@app.post("/api/restore")
@login_required
def api_restore(user):
    name = sanitize_name(request.json.get("name", ""))
    src = trash_dir(user) / name
    if not src.exists():
        return jsonify({"error": "not found"}), 404
    dest = unique_path(user_root(user) / name)
    shutil.move(str(src), str(dest))
    return jsonify({"ok": True, "name": dest.name})


@app.post("/api/trash/empty")
@login_required
def api_trash_empty(user):
    d = trash_dir(user)
    for p in d.iterdir():
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    return jsonify({"ok": True})


# ---------- system stats (dashboard widgets) ----------

try:
    import psutil
except ImportError:  # stats degrade gracefully instead of crashing
    psutil = None

START_TIME = time.time()


@app.get("/api/system")
@login_required
def api_system(user):
    """CPU / RAM / disk / uptime for the dashboard. Every field is optional:
    anything a platform can't provide comes back as null and the UI hides it."""
    out = {"cpu_percent": None, "ram_percent": None, "ram_used_human": None,
           "ram_total_human": None, "disk": None, "uptime_human": None, "load": None}
    if psutil:
        try:
            out["cpu_percent"] = psutil.cpu_percent(interval=None)
        except Exception:
            pass
        try:
            vm = psutil.virtual_memory()
            out["ram_percent"] = vm.percent
            out["ram_used_human"] = human_size(vm.used)
            out["ram_total_human"] = human_size(vm.total)
        except Exception:
            pass
        try:
            ld = os.getloadavg()
            out["load"] = [round(x, 2) for x in ld]
        except Exception:
            pass
    try:
        total, used, free = shutil.disk_usage(STORAGE)
        out["disk"] = {
            "percent": round(used / total * 100, 1) if total else 0,
            "used_human": human_size(used), "free_human": human_size(free),
            "total_human": human_size(total),
        }
    except Exception:
        pass
    secs = int(time.time() - START_TIME)
    out["uptime_human"] = f"{secs // 3600}h {secs % 3600 // 60}m" if secs >= 3600 else f"{secs // 60}m {secs % 60}s"
    return jsonify(out)


# ---------- detailed system monitor (admin only) ----------

_MON_LOCK = threading.Lock()
_MON_NET_PREV = {"t": None, "counters": None, "rates": {}}
_MON_DISK_PREV = {"t": None, "counters": None, "rates": (0.0, 0.0)}


def _human_duration(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _default_iface():
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    try:
        for name, st in (psutil.net_if_stats().items() if psutil else []):
            if name != "lo" and st.isup:
                return name
    except Exception:
        pass
    return None


def _iface_ip(iface):
    if not iface or not psutil:
        return None
    try:
        for addr in psutil.net_if_addrs().get(iface, []):
            if addr.family == socket.AF_INET:
                return addr.address
    except Exception:
        pass
    return None


def _wifi_info(iface):
    if not iface:
        return None
    try:
        with open("/proc/net/wireless", "r", encoding="utf-8") as f:
            lines = f.readlines()
        for line in lines[2:]:
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            if name.strip() != iface:
                continue
            parts = rest.split()
            if len(parts) >= 3:
                quality = float(parts[1].rstrip("."))
                level = float(parts[2].rstrip("."))
                pct = max(0, min(100, int(round(quality / 70.0 * 100))))
                label = ("Excellent" if pct >= 80 else "Good" if pct >= 60
                         else "Fair" if pct >= 35 else "Weak")
                return {"quality": quality, "percent": pct, "dbm": round(level),
                        "label": label}
    except (OSError, ValueError):
        pass
    return None


def _net_rates(iface):
    if not psutil or not iface:
        return 0.0, 0.0
    now = time.monotonic()
    try:
        counters = psutil.net_io_counters(pernic=True)
    except Exception:
        return 0.0, 0.0
    with _MON_LOCK:
        prev_t = _MON_NET_PREV["t"]
        prev = _MON_NET_PREV["counters"]
        rates = dict(_MON_NET_PREV["rates"])
        if prev is None or prev_t is None:
            _MON_NET_PREV.update(t=now, counters=counters)
            return 0.0, 0.0
        dt = now - prev_t
        if dt >= 0.25:
            if iface in counters and iface in prev:
                cur, old = counters[iface], prev[iface]
                rates[iface] = {
                    "rx": max(0.0, (cur.bytes_recv - old.bytes_recv) / dt),
                    "tx": max(0.0, (cur.bytes_sent - old.bytes_sent) / dt),
                }
            _MON_NET_PREV.update(t=now, counters=counters, rates=rates)
        r = rates.get(iface) or {}
        return float(r.get("rx", 0.0)), float(r.get("tx", 0.0))


def _disk_rates():
    if not psutil:
        return 0.0, 0.0
    try:
        now = time.monotonic()
        cur = psutil.disk_io_counters()
    except Exception:
        return 0.0, 0.0
    if cur is None:
        return 0.0, 0.0
    with _MON_LOCK:
        prev_t = _MON_DISK_PREV["t"]
        prev = _MON_DISK_PREV["counters"]
        rates = _MON_DISK_PREV["rates"]
        if prev is None or prev_t is None:
            _MON_DISK_PREV.update(t=now, counters=cur)
            return 0.0, 0.0
        dt = now - prev_t
        if dt >= 0.25:
            rates = (max(0.0, (cur.read_bytes - prev.read_bytes) / dt),
                     max(0.0, (cur.write_bytes - prev.write_bytes) / dt))
            _MON_DISK_PREV.update(t=now, counters=cur, rates=rates)
        return rates


def _cpu_temp():
    if psutil:
        try:
            temps = psutil.sensors_temperatures()
            for group in ("cpu_thermal", "cpu-thermal", "soc_thermal"):
                if temps.get(group):
                    return round(float(temps[group][0].current), 1)
            for entries in temps.values():
                for entry in entries:
                    if entry.current:
                        return round(float(entry.current), 1)
        except Exception:
            pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        return None


def _host_info():
    model = None
    for path in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            with open(path, "rb") as f:
                model = f.read().replace(b"\x00", b"").decode("utf-8", "replace").strip()
            if model:
                break
        except OSError:
            pass
    os_name = None
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    os_name = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    return socket.gethostname(), model, os_name


def _top_processes(limit=8):
    try:
        r = subprocess.run(
            ["ps", "-eo", "pid,user:16,pcpu,pmem,rss,comm", "--sort=-pcpu", "--no-headers"],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:
        return []
    procs = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid = int(parts[0])
            cpu = float(parts[2])
            mem = float(parts[3])
            rss = int(parts[4])
        except ValueError:
            continue
        procs.append({
            "pid": pid,
            "user": parts[1].strip(),
            "cpu": round(cpu, 1),
            "mem": round(mem, 1),
            "rss_human": human_size(rss * 1024),
            "name": parts[5].strip(),
        })
        if len(procs) >= limit:
            break
    return procs


@app.get("/api/monitor")
@admin_required
def api_monitor(user):
    hostname, model, os_name = _host_info()
    iface = _default_iface()
    ip = _iface_ip(iface)

    cpu = {
        "percent": None, "per_core": [], "count": os.cpu_count(),
        "freq_mhz": None, "load": None, "temp_c": None,
        "uptime_s": None, "uptime_human": None, "proc_count": None,
    }
    if psutil:
        try:
            per = psutil.cpu_percent(interval=0.12, percpu=True)
            cpu["per_core"] = [round(float(x), 1) for x in per]
            cpu["percent"] = round(sum(per) / len(per), 1) if per else None
        except Exception:
            pass
        try:
            freq = psutil.cpu_freq()
            if freq:
                cpu["freq_mhz"] = round(float(freq.current))
        except Exception:
            pass
        try:
            cpu["uptime_s"] = int(max(0, time.time() - psutil.boot_time()))
            cpu["uptime_human"] = _human_duration(cpu["uptime_s"])
        except Exception:
            pass
        try:
            cpu["proc_count"] = len(psutil.pids())
        except Exception:
            pass
    try:
        cpu["load"] = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        pass
    cpu["temp_c"] = _cpu_temp()

    memory = {
        "percent": None, "used_human": None, "total_human": None,
        "available_human": None, "swap_percent": None,
        "swap_used_human": None, "swap_total_human": None,
    }
    if psutil:
        try:
            vm = psutil.virtual_memory()
            memory.update(
                percent=round(vm.percent, 1), used_human=human_size(vm.used),
                total_human=human_size(vm.total), available_human=human_size(vm.available),
            )
        except Exception:
            pass
        try:
            sw = psutil.swap_memory()
            memory.update(
                swap_percent=round(sw.percent, 1),
                swap_used_human=human_size(sw.used),
                swap_total_human=human_size(sw.total),
            )
        except Exception:
            pass

    disk = {
        "percent": None, "used_human": None, "total_human": None,
        "free_human": None, "read_bps": 0.0, "write_bps": 0.0,
    }
    try:
        du = psutil.disk_usage("/") if psutil else None
        if du:
            disk.update(percent=round(du.percent, 1), used_human=human_size(du.used),
                        total_human=human_size(du.total), free_human=human_size(du.free))
        else:
            total, used, free = shutil.disk_usage("/")
            disk.update(percent=round(used / total * 100, 1) if total else 0,
                        used_human=human_size(used), total_human=human_size(total),
                        free_human=human_size(free))
    except Exception:
        pass
    rd, wr = _disk_rates()
    disk["read_bps"] = round(rd, 1)
    disk["write_bps"] = round(wr, 1)

    rx_bps, tx_bps = _net_rates(iface)
    net = {
        "iface": iface, "ip": ip,
        "rx_bps": round(rx_bps, 1), "tx_bps": round(tx_bps, 1),
        "rx_total_human": None, "tx_total_human": None,
        "wifi": _wifi_info(iface),
    }
    if psutil:
        try:
            c = psutil.net_io_counters(pernic=True).get(iface)
            if c:
                net["rx_total_human"] = human_size(c.bytes_recv)
                net["tx_total_human"] = human_size(c.bytes_sent)
        except Exception:
            pass

    status = "unknown"
    try:
        r = subprocess.run(["systemctl", "is-active", "fileserver"],
                           capture_output=True, text=True, timeout=2)
        out = (r.stdout or r.stderr or "").strip()
        if out:
            status = out.splitlines()[0]
    except Exception:
        pass
    app_uptime = int(time.time() - START_TIME)

    return jsonify({
        "ts": int(time.time()),
        "host": {"hostname": hostname, "model": model, "os": os_name,
                 "kernel": platform.release(), "iface": iface, "ip": ip},
        "cpu": cpu,
        "memory": memory,
        "disk": disk,
        "net": net,
        "service": {"name": "fileserver", "status": status,
                    "active": status == "active",
                    "app_uptime_s": app_uptime,
                    "app_uptime_human": _human_duration(app_uptime)},
        "processes": _top_processes(),
    })


# ---------- app store (admin only) ----------
#
# A small, curated catalogue of LAN-only services that can be installed on the
# Pi with one tap. Everything runs on the Pi itself and every firewall rule is
# scoped to the local subnet (192.168.1.0/24) so nothing is ever exposed to
# the internet. Installs stream their live output to the browser and run one
# at a time.

APP_UFW_SRC = "192.168.1.0/24"

_APPS_LOCK = threading.Lock()


def _dpkg_installed(pkg):
    try:
        r = subprocess.run(["dpkg-query", "-W", "-f=${Status}", "--", pkg],
                           capture_output=True, text=True, timeout=10)
        return "install ok installed" in (r.stdout or "")
    except Exception:
        return False


def _svc_active(unit):
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=10)
        return (r.stdout or "").strip() == "active"
    except Exception:
        return False


def _app_status_samba():
    if not _dpkg_installed("samba"):
        return "missing"
    return "running" if _svc_active("smbd.service") else "stopped"


def _app_status_syncthing():
    if not _dpkg_installed("syncthing"):
        return "missing"
    return "running" if _svc_active(f"syncthing@{PI_USER}.service") else "stopped"


def _app_status_qbittorrent():
    if not _dpkg_installed("qbittorrent-nox"):
        return "missing"
    return "running" if _svc_active("qbittorrent.service") else "stopped"


def _app_status_opencode():
    # OpenCode only ships 64-bit builds. uname -m can say aarch64 even when
    # userland is 32-bit (64-bit kernel + armhf rootfs), so check LONG_BIT.
    try:
        r = subprocess.run(["getconf", "LONG_BIT"], capture_output=True, text=True, timeout=5)
        bits = int((r.stdout or "0").strip() or 0)
    except Exception:
        bits = 0
    if bits != 64:
        return "incompatible"
    try:
        if os.path.exists("/usr/local/bin/opencode") and os.access("/opt/opencode/opencode", os.X_OK):
            return "running"
    except OSError:
        pass
    return "missing"


APP_STATUSES = {
    "samba": _app_status_samba,
    "syncthing": _app_status_syncthing,
    "qbittorrent": _app_status_qbittorrent,
    "opencode": _app_status_opencode,
}

APP_SCRIPTS = {
    ("samba", "install"): f"""set -e
export DEBIAN_FRONTEND=noninteractive
echo "Updating package lists…"
apt-get update -qq
echo "Installing Samba…"
apt-get install -y -qq samba
echo "Adding the storage share…"
grep -q "# --- appstore storage share ---" /etc/samba/smb.conf || cat >> /etc/samba/smb.conf <<'SMBEOF'

# --- appstore storage share ---
[storage]
   comment = Pi File Server storage
   path = {STORAGE}
   browseable = yes
   read only = no
   guest ok = no
   force user = fileserver
   force group = fileserver
   create mask = 0664
   directory mask = 0775
# --- end appstore storage share ---
SMBEOF
systemctl enable --now smbd nmbd
ufw allow from {APP_UFW_SRC} to any port 445 proto tcp
echo "Almost done — one manual step:"
echo "Open the Terminal tab and run:  sudo smbpasswd -a {PI_USER}"
echo "That sets the password Windows/Mac will use to connect."
echo __RESULT__ ok""",

    ("samba", "uninstall"): """set -e
systemctl disable --now smbd nmbd 2>/dev/null || true
if [ -f /etc/samba/smb.conf ]; then
  sed -i '/^# --- appstore storage share ---$/,/^# --- end appstore storage share ---$/d' /etc/samba/smb.conf
fi
apt-get purge -y -qq samba samba-common-bin 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 445 proto tcp 2>/dev/null || true
echo __RESULT__ ok""",

    ("syncthing", "install"): f"""set -e
export DEBIAN_FRONTEND=noninteractive
echo "Updating package lists…"
apt-get update -qq
echo "Installing Syncthing…"
apt-get install -y -qq syncthing
echo "Enabling Syncthing for user {PI_USER}…"
systemctl enable --now syncthing@{PI_USER}.service
echo "Waiting for first-run config…"
for i in $(seq 1 90); do
  [ -f {PI_HOME}/.config/syncthing/config.xml ] && break
  sleep 1
done
if grep -q "<address>127.0.0.1:8384</address>" {PI_HOME}/.config/syncthing/config.xml 2>/dev/null; then
  sed -i 's|<address>127.0.0.1:8384</address>|<address>0.0.0.0:8384</address>|' {PI_HOME}/.config/syncthing/config.xml
  systemctl restart syncthing@{PI_USER}.service
  echo "Web UI opened to the LAN."
fi
ufw allow from {APP_UFW_SRC} to any port 8384 proto tcp
ufw allow from {APP_UFW_SRC} to any port 22000 proto tcp
ufw allow from {APP_UFW_SRC} to any port 22000 proto udp
ufw allow from {APP_UFW_SRC} to any port 21027 proto udp
IP=$(hostname -I 2>/dev/null | awk "{{print \\$1}}")
echo "Open http://$IP:8384 to manage devices & folders."
echo __RESULT__ ok""",

    ("syncthing", "uninstall"): f"""set -e
systemctl disable --now syncthing@{PI_USER}.service 2>/dev/null || true
apt-get purge -y -qq syncthing 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 8384 proto tcp 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 22000 proto tcp 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 22000 proto udp 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 21027 proto udp 2>/dev/null || true
echo "Config kept in {PI_HOME}/.config/syncthing (reinstall to reuse it)."
echo __RESULT__ ok""",

    ("qbittorrent", "install"): f"""set -e
export DEBIAN_FRONTEND=noninteractive
echo "Updating package lists…"
apt-get update -qq
echo "Installing qBittorrent-nox…"
apt-get install -y -qq qbittorrent-nox
mkdir -p {STORAGE}/torrents
cat > /etc/systemd/system/qbittorrent.service <<'UNITEOF'
[Unit]
Description=qBittorrent-nox (downloads land in the file server storage)
After=network.target

[Service]
User=fileserver
Group=fileserver
ExecStart=/usr/bin/qbittorrent-nox --webui-port=8080
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNITEOF
mkdir -p /home/fileserver/.config/qBittorrent
cat > /home/fileserver/.config/qBittorrent/qBittorrent.conf <<'QBEOF'
[BitTorrent]
Session\\DefaultSavePath={STORAGE}/torrents
Session\\Port=6881

[Legal]
Accepted=true
QBEOF
chown -R fileserver:fileserver /home/fileserver/.config
systemctl daemon-reload
systemctl enable --now qbittorrent.service
ufw allow from {APP_UFW_SRC} to any port 8080 proto tcp
ufw allow from {APP_UFW_SRC} to any port 6881 proto tcp
ufw allow from {APP_UFW_SRC} to any port 6881 proto udp
echo "Web UI: http://<pi-ip>:8080 — save path is storage/torrents."
echo __RESULT__ ok""",

    ("qbittorrent", "uninstall"): """set -e
systemctl disable --now qbittorrent.service 2>/dev/null || true
rm -f /etc/systemd/system/qbittorrent.service
systemctl daemon-reload
apt-get purge -y -qq qbittorrent-nox 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 8080 proto tcp 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 6881 proto tcp 2>/dev/null || true
ufw delete allow from 192.168.1.0/24 to any port 6881 proto udp 2>/dev/null || true
echo __RESULT__ ok""",

    ("opencode", "install"): f"""set -e
export DEBIAN_FRONTEND=noninteractive
if [ "$(getconf LONG_BIT)" != "64" ]; then
  echo "OpenCode only ships 64-bit builds, and this Pi is running a 32-bit OS."
  echo "Upgrade to 64-bit Raspberry Pi OS first, then install from here."
  echo __RESULT__ failed
  exit 1
fi
echo "Downloading OpenCode 2.7.0 (~120 MB) — this can take a few minutes…"
curl -fsSL --retry 3 -o /tmp/opencode.tgz https://github.com/anomalyco/opencode/releases/download/v2.7.0/opencode-linux-arm64-musl.tar.gz
echo "Bundling a tiny 64-bit musl runtime (Alpine aarch64)…"
curl -fsSL --retry 3 -o /tmp/alpine.tar.gz https://dl-cdn.alpinelinux.org/alpine/v3.19/releases/aarch64/alpine-minirootfs-3.19.1-aarch64.tar.gz
mkdir -p /opt/opencode/alpine
rm -rf /opt/opencode/alpine/lib /opt/opencode/alpine/usr /opt/opencode/alpine/etc /opt/opencode/alpine/bin /opt/opencode/alpine/sbin /opt/opencode/alpine/var /opt/opencode/alpine/dev /opt/opencode/alpine/proc /opt/opencode/alpine/sys /opt/opencode/alpine/tmp /opt/opencode/alpine/home /opt/opencode/alpine/root /opt/opencode/alpine/media /opt/opencode/alpine/mnt /opt/opencode/alpine/run /opt/opencode/alpine/srv /opt/opencode/alpine/opt 2>/dev/null || true
tar -xzf /tmp/alpine.tar.gz -C /opt/opencode/alpine etc/ sbin/ bin/ usr/ lib/ var/ 2>/dev/null || tar -xzf /tmp/alpine.tar.gz -C /opt/opencode/alpine
for pkg in libgcc-13.2.1_git20231014-r0 libstdc++-13.2.1_git20231014-r0; do
  curl -fsSL --retry 3 -o /tmp/$pkg.apk https://dl-cdn.alpinelinux.org/alpine/v3.19/main/aarch64/$pkg.apk
  tar -xzf /tmp/$pkg.apk -C /opt/opencode/alpine
done
tar -xzf /tmp/opencode.tgz -C /opt/opencode
rm -f /tmp/opencode.tgz /tmp/alpine.tar.gz /tmp/libgcc-*.apk /tmp/libstdc++-*.apk
BIN=/opt/opencode/opencode
[ -f "$BIN" ] || BIN=$(find /opt/opencode -maxdepth 2 -type f -name opencode | head -1)
[ -n "$BIN" ] && [ -f "$BIN" ] || {{ echo "could not find the opencode binary in the archive"; exit 1; }}
chmod +x "$BIN"
# The binary is musl-linked: its ELF interpreter is /lib/ld-musl-aarch64.so.1.
# Point that at the bundled Alpine loader so it runs natively (and can re-exec
# itself as its own background server), with libs found via the search path.
ln -sf /opt/opencode/alpine/lib/ld-musl-aarch64.so.1 /usr/lib/ld-musl-aarch64.so.1
printf '/opt/opencode/alpine/usr/lib:/opt/opencode/alpine/lib\\n' > /etc/ld-musl-aarch64.path
ln -sf "$BIN" /usr/local/bin/opencode
echo "Installed. Open the AI page to chat with it, or run opencode in the Terminal tab."
echo __RESULT__ ok""",

    ("opencode", "uninstall"): """set -e
pkill -f '^/opt/opencode/opencode' 2>/dev/null || true
rm -f /usr/local/bin/opencode
rm -rf /opt/opencode
rm -f /usr/lib/ld-musl-aarch64.so.1 /etc/ld-musl-aarch64.path
apt-get purge -y -qq qemu-user-static 2>/dev/null || true
echo __RESULT__ ok""",
}


@app.get("/api/apps")
@admin_required
def api_apps(user):
    apps = []
    for app_id, check in APP_STATUSES.items():
        try:
            status = check()
        except Exception:
            status = "unknown"
        apps.append({"id": app_id, "status": status})
    return jsonify({"apps": apps, "busy": _APPS_LOCK.locked()})


@app.post("/api/apps/<app_id>/<action>")
@admin_required
def api_app_action(user, app_id, action):
    if action not in ("install", "uninstall"):
        return jsonify({"error": "unknown action"}), 404
    script = APP_SCRIPTS.get((app_id, action))
    if script is None:
        return jsonify({"error": "unknown app"}), 404
    if _APPS_LOCK.locked():
        return jsonify({"error": "another install is already running — try again in a minute"}), 409

    def generate():
        if not _APPS_LOCK.acquire(blocking=False):
            yield "__RESULT__ failed (another install is running)"
            return
        try:
            proc = subprocess.Popen(
                ["sudo", "-n", "/bin/bash", "-c", script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
            for line in proc.stdout:
                yield line.rstrip("\n") + "\n"
            code = proc.wait()
            yield (f"__RESULT__ ok" if code == 0
                   else f"__RESULT__ failed (exit {code})") + "\n"
        except Exception as exc:
            yield f"__RESULT__ failed ({exc})\n"
        finally:
            _APPS_LOCK.release()

    return Response(generate(), mimetype="text/plain; charset=utf-8",
                    headers={"Cache-Control": "no-store",
                             "X-Accel-Buffering": "no"})


# ---------- projects (admin only): GitHub + local dev workspace ----------
def _proj_err(exc):
    if isinstance(exc, proj.GitHubError):
        # Never return 401 here: the dashboard treats 401 as "log in again".
        if exc.status == 404:
            code = 404
        elif exc.status == 403:
            code = 403
        elif exc.status in (0, 400, 401):
            code = 400
        else:
            code = 502
        return jsonify({"error": str(exc), "reconnect": bool(exc.reconnect)}), code
    if isinstance(exc, FileNotFoundError):
        return jsonify({"error": str(exc) or "Not found."}), 404
    if isinstance(exc, PermissionError):
        return jsonify({"error": "forbidden"}), 403
    if isinstance(exc, ValueError):
        return jsonify({"error": str(exc)}), 400
    app.logger.exception("projects request failed")
    return jsonify({"error": "Projects request failed."}), 500


@app.get("/api/projects")
@admin_required
def api_projects(user):
    try:
        return jsonify({"github": proj.github_status(), "projects": proj.list_projects()})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/github/connect")
@admin_required
def api_projects_github_connect(user):
    data = request.get_json(silent=True) or {}
    try:
        st = proj.github_connect(data.get("token"))
        return jsonify({"ok": True, **st})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/github/disconnect")
@admin_required
def api_projects_github_disconnect(user):
    proj.clear_github()
    return jsonify({"ok": True, "connected": False})


@app.get("/api/projects/github/repos")
@admin_required
def api_projects_github_repos(user):
    try:
        return jsonify(proj.github_repos(request.args.get("page", 1), request.args.get("per_page", 30)))
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/create")
@admin_required
def api_projects_create(user):
    data = request.get_json(silent=True) or {}
    try:
        project = proj.create_project(
            data.get("name"), data.get("description", ""), data.get("template", "blank"),
            bool(data.get("init_git", True)),
        )
        return jsonify({"ok": True, "slug": project["slug"], "name": project["name"]})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/import")
@admin_required
def api_projects_import(user):
    data = request.get_json(silent=True) or {}
    try:
        project = proj.import_project(data.get("repo"), data.get("ref"))
        return jsonify({"ok": True, "slug": project["slug"], "name": project["name"]})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/refresh")
@admin_required
def api_projects_refresh(user):
    data = request.get_json(silent=True) or {}
    try:
        project = proj.refresh_project(str(data.get("name") or ""))
        return jsonify({"ok": True, "slug": project["slug"], "name": project["name"]})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/delete")
@admin_required
def api_projects_delete(user):
    data = request.get_json(silent=True) or {}
    try:
        proj.delete_project(str(data.get("name") or ""))
        return jsonify({"ok": True})
    except Exception as e:
        return _proj_err(e)


@app.get("/api/projects/detail")
@admin_required
def api_projects_detail(user):
    try:
        return jsonify(proj.project_detail(request.args.get("name", "")))
    except Exception as e:
        return _proj_err(e)


@app.get("/api/projects/files")
@admin_required
def api_projects_files(user):
    try:
        return jsonify(proj.list_files(request.args.get("name", ""), request.args.get("path", "")))
    except Exception as e:
        return _proj_err(e)


@app.get("/api/projects/read")
@admin_required
def api_projects_read(user):
    try:
        return jsonify(proj.read_project_file(request.args.get("name", ""), request.args.get("path", "")))
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/write")
@admin_required
def api_projects_write(user):
    data = request.get_json(silent=True) or {}
    try:
        res = proj.write_project_file(str(data.get("name") or ""), str(data.get("path") or ""),
                                      data.get("content", ""))
        return jsonify({"ok": True, **res})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/mkdir")
@admin_required
def api_projects_mkdir(user):
    data = request.get_json(silent=True) or {}
    try:
        res = proj.make_dir(str(data.get("name") or ""), str(data.get("path") or ""))
        return jsonify({"ok": True, **res})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/delete-entry")
@admin_required
def api_projects_delete_entry(user):
    data = request.get_json(silent=True) or {}
    try:
        res = proj.delete_entry(str(data.get("name") or ""), str(data.get("path") or ""))
        return jsonify({"ok": True, **res})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/upload")
@admin_required
def api_projects_upload(user):
    try:
        res = proj.save_uploads(request.form.get("name", ""), request.form.get("path", ""),
                                request.files.getlist("files"))
        return jsonify({"ok": True, **res})
    except Exception as e:
        return _proj_err(e)


@app.get("/api/projects/file")
@admin_required
def api_projects_file(user):
    try:
        p = proj.safe_file_path(request.args.get("name", ""), request.args.get("path", ""))
        return send_file(p, as_attachment=True, download_name=p.name)
    except Exception as e:
        return _proj_err(e)


@app.get("/api/projects/download")
@admin_required
def api_projects_download(user):
    tmp = None
    try:
        tmp, fname = proj.build_zip(request.args.get("name", ""))

        @after_this_request
        def _cleanup_zip(resp):
            try:
                if tmp and tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            return resp

        return send_file(tmp, as_attachment=True, download_name=fname, mimetype="application/zip")
    except Exception as e:
        try:
            if tmp and tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        return _proj_err(e)


@app.post("/api/projects/git/init")
@admin_required
def api_projects_git_init(user):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **proj.git_init(str(data.get("name") or ""))})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/git/commit")
@admin_required
def api_projects_git_commit(user):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **proj.git_commit(str(data.get("name") or ""), data.get("message"))})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/git/pull")
@admin_required
def api_projects_git_pull(user):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **proj.git_pull(str(data.get("name") or ""))})
    except Exception as e:
        return _proj_err(e)


@app.post("/api/projects/git/push")
@admin_required
def api_projects_git_push(user):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **proj.git_push(str(data.get("name") or ""))})
    except Exception as e:
        return _proj_err(e)


# ---------- AI page (admin only): OpenCode agent running on this Pi ----------

AI_MODEL_DEFAULT = "opencode/deepseek-v4.1-flash-free"
# Hard allowlist: free OpenCode-hosted models (work anonymously, no API key),
# plus exactly one paid OpenCode Go model (clearly marked PAID in the UI) that
# uses the connected account's Go subscription quota. Everything else -
# OpenRouter, other paid OpenCode Zen models, other OpenCode Go models - is
# rejected server-side so the AI page can't run up unexpected spend.
AI_FREE_MODELS = (
    "opencode/deepseek-v4.1-flash-free",
    "opencode/big-pickle",
    "opencode/crux-alpha-free",
    "opencode/flint-v1.1-free",
    "opencode/hy4-flash-free",
    "opencode/iceman-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/muse-ember-1.1-free",
    "opencode/nemotron-3.5-lightning-free",
    "opencode/nemotron-3.5-super-vl-free",
)
AI_PAID_MODELS = (
    "opencode-go/deepseek-v4.1-flash",
)
AI_ALLOWED_MODELS = AI_FREE_MODELS + AI_PAID_MODELS
AI_WORKDIR = str(BASE_DIR)
AI_HOME = "/home/fileserver"
AI_CMD_SCRIPT = str(BASE_DIR / "ai_cmd.py")
AI_LOCK = threading.Lock()
_AI_PROC_LOCK = threading.Lock()
_AI_PROC = {"proc": None}
_AI_STATUS_CACHE = {"ts": 0.0, "data": None}
_AI_STATUS_LOCK = threading.Lock()
_AI_MODEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{3,120}$")
_AI_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
_AI_CMD_NAME_RE = re.compile(r"^[a-z0-9_-]{1,60}$")


def _ai_installed():
    return (os.path.exists("/usr/local/bin/opencode")
            and os.path.exists("/opt/opencode/opencode"))


def _ai_env():
    env = os.environ.copy()
    env.update({
        "HOME": AI_HOME,
        "SHELL": "/bin/bash",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    })
    path = env.get("PATH", "/usr/bin:/bin")
    if "/usr/local/bin" not in path.split(":"):
        path = "/usr/local/bin:" + path
    env["PATH"] = path
    env.pop("LD_LIBRARY_PATH", None)
    return env


def _ai_service():
    """Return (url, password) for the local OpenCode background service."""
    try:
        path = os.path.join(AI_HOME, ".local", "state", "opencode", "service.json")
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
        url = str(st.get("url") or "").rstrip("/")
        pw = str(st.get("password") or "")
        if url.startswith("http://127.0.0.1:") and pw:
            return url, pw
    except Exception:
        pass
    return None


def _ai_api(method, path, body=None, timeout=10):
    """Call the local OpenCode service. Returns (data, status, error)."""
    svc = _ai_service()
    if not svc:
        return None, 0, "OpenCode service is not running"
    url, pw = svc
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method, headers={
        "Authorization": "Basic " + base64.b64encode(("opencode:" + pw).encode()).decode(),
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return (json.loads(raw) if raw.strip() else None), r.status, ""
            except Exception:
                return None, r.status, ""
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        return None, e.code, (raw or str(e.reason))[:300]
    except Exception as e:
        return None, 0, str(e)[:300]


def _ai_commands():
    """Slash commands OpenCode exposes for this project (init/review/custom...)."""
    loc = urllib.parse.quote(AI_WORKDIR, safe="")
    data, _, _ = _ai_api("GET", f"/api/command?location%5Bdirectory%5D={loc}", timeout=8)
    out = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        for c in data["data"]:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip().lower()
            if _AI_CMD_NAME_RE.match(name):
                out.append({"name": name,
                            "description": str(c.get("description") or "")[:200]})
    return out


def _ai_error_text(err, limit=2000):
    """Human-friendly error text for chat/command failures."""
    msg = ""
    etype = ""
    if isinstance(err, dict):
        etype = str(err.get("type") or "")
        msg = str(err.get("message") or "")
        if not msg:
            for k in ("error", "detail", "reason"):
                v = err.get(k)
                if isinstance(v, str) and v:
                    msg = v
                    break
    else:
        msg = str(err or "")
    blob = etype + " " + msg
    if "go-active" in etype or "FreeLimit" in blob or "Free usage limit" in blob:
        return ("The free usage limit is used up right now — it resets on its own, "
                "usually within the hour. You can switch to the paid DeepSeek Flash (Go) "
                "model above to keep going, or wait for the free reset.")
    return (msg or json.dumps(err)[:500])[:limit]


def _ai_models():
    try:
        r = subprocess.run(["opencode", "models"], cwd=AI_WORKDIR, env=_ai_env(),
                           capture_output=True, text=True, timeout=30)
        models = []
        for line in (r.stdout or "").splitlines():
            m = line.strip()
            if "/" in m and _AI_MODEL_RE.match(m):
                models.append(m)
        # opencode (free) models first, then everything else alphabetically
        return sorted(dict.fromkeys(models),
                      key=lambda m: (0 if m.startswith("opencode/") else 1, m))
    except Exception:
        return []


def _ai_status():
    now = time.time()
    with _AI_STATUS_LOCK:
        cached = _AI_STATUS_CACHE["data"]
        if cached and now - _AI_STATUS_CACHE["ts"] < 600:
            return dict(cached)
    installed = _ai_installed()
    models = []
    paid = []
    if installed:
        listed = set(_ai_models())
        models = [m for m in AI_FREE_MODELS if m in listed] or list(AI_FREE_MODELS)
        paid = [m for m in AI_PAID_MODELS if m in listed]
    models = models + paid
    default_model = AI_MODEL_DEFAULT
    if models and AI_MODEL_DEFAULT not in models:
        default_model = models[0]
    # Free models need no login/API key; the paid Go model reuses the connected
    # OpenCode account. The UI marks paid models clearly and shows Go usage.
    data = {"installed": installed, "authenticated": True, "free_models_only": False,
            "models": models, "paid_models": paid,
            "default_model": default_model}
    with _AI_STATUS_LOCK:
        _AI_STATUS_CACHE.update(ts=now, data=data)
    return dict(data)


@app.get("/api/ai/usage")
@admin_required
def api_ai_usage(user):
    """OpenCode Go plan usage (rolling / weekly / monthly meters + resets)."""
    empty = {"available": False, "go": None, "workspace": None, "budgets": []}
    if not _ai_installed() or not _ai_service():
        return jsonify(empty)
    loc = urllib.parse.quote(AI_WORKDIR, safe="")
    data, _, _ = _ai_api("GET", f"/api/experimental/usage/limits?location%5Bdirectory%5D={loc}", timeout=8)
    d = data.get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        return jsonify(empty)
    return jsonify({
        "available": True,
        "go": d.get("go") if isinstance(d.get("go"), dict) else None,
        "workspace": d.get("workspace") if isinstance(d.get("workspace"), dict) else None,
        "budgets": d.get("budgets") if isinstance(d.get("budgets"), list) else [],
    })


def _ai_warm():
    try:
        _ai_status()
    except Exception:
        pass


threading.Thread(target=_ai_warm, name="ai-warm", daemon=True).start()


@app.get("/api/ai/status")
@admin_required
def api_ai_status(user):
    st = _ai_status()
    st["busy"] = AI_LOCK.locked()
    return jsonify(st)


@app.post("/api/ai/stop")
@admin_required
def api_ai_stop(user):
    with _AI_PROC_LOCK:
        proc = _AI_PROC["proc"]
    if proc is None or proc.poll() is not None:
        return jsonify({"ok": True, "stopped": False})
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass
    # Give the chat generator a moment to unwind and release the lock.
    for _ in range(40):
        if not AI_LOCK.locked():
            break
        time.sleep(0.05)
    return jsonify({"ok": True, "stopped": True})


@app.post("/api/ai/chat")
@admin_required
def api_ai_chat(user):
    if not _ai_installed():
        return jsonify({"error": "OpenCode is not installed — install it from the Apps page first."}), 400
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "message is required"}), 400
    if len(message) > 20000:
        return jsonify({"error": "message is too long (max 20,000 characters)"}), 400
    session = str(data.get("session") or "").strip()
    if session and not _AI_SESSION_RE.match(session):
        return jsonify({"error": "bad session id"}), 400
    model = str(data.get("model") or "").strip() or AI_MODEL_DEFAULT
    if model not in AI_ALLOWED_MODELS:
        return jsonify({"error": "That model isn't allowed. Pick a free model or the paid OpenCode Go DeepSeek Flash model."}), 400
    if AI_LOCK.locked():
        return jsonify({"error": "OpenCode is already working on a request — wait for it to finish."}), 409

    cmd = ["opencode", "run", "--format", "json", "--auto", "--model", model]
    if session:
        cmd += ["--session", session]
    else:
        cmd += ["--title", "AI page"]
    cmd += [message]

    def generate():
        if not AI_LOCK.acquire(blocking=False):
            yield json.dumps({"t": "error", "error": "OpenCode is busy — try again in a moment."}) + "\n"
            return
        proc = None
        try:
            proc = subprocess.Popen(
                cmd, cwd=AI_WORKDIR, env=_ai_env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=True,
            )
            with _AI_PROC_LOCK:
                _AI_PROC["proc"] = proc
            known_sid = session or None
            usage = {"cost": 0.0, "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                             "cache": {"read": 0, "write": 0}}}
            for raw in proc.stdout:
                line = (raw or "").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    yield json.dumps({"t": "log", "text": line[:2000]}) + "\n"
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("type")
                sid = ev.get("sessionID")
                if sid and sid != known_sid:
                    known_sid = sid
                    yield json.dumps({"t": "session", "id": sid}) + "\n"
                part = ev.get("part") or {}
                if etype == "text":
                    txt = part.get("text") or ""
                    if txt:
                        yield json.dumps({"t": "text", "id": part.get("id"), "text": txt}) + "\n"
                elif etype == "tool_use":
                    st = part.get("state") or {}
                    inp = st.get("input") or {}
                    hint = ""
                    for k in ("command", "filePath", "path", "pattern", "url", "query"):
                        if inp.get(k):
                            hint = str(inp[k])
                            break
                    yield json.dumps({
                        "t": "tool",
                        "id": part.get("id"),
                        "tool": part.get("tool") or "tool",
                        "status": st.get("status") or "",
                        "title": st.get("title") or "",
                        "hint": hint[:400],
                        "output": str(st.get("output") or "")[-1500:],
                    }) + "\n"
                elif etype == "step_start":
                    yield json.dumps({"t": "step"}) + "\n"
                elif etype == "step_finish":
                    # Usage/tokens for this step (cumulative for the response so far).
                    try:
                        cost = part.get("cost")
                        if isinstance(cost, (int, float)) and cost > 0:
                            usage["cost"] += float(cost)
                        toks = part.get("tokens")
                        changed = False
                        if isinstance(toks, dict):
                            for k in ("input", "output", "reasoning"):
                                v = toks.get(k)
                                if isinstance(v, (int, float)):
                                    usage["tokens"][k] += int(v)
                                    changed = True
                            cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
                            for k in ("read", "write"):
                                v = cache.get(k)
                                if isinstance(v, (int, float)):
                                    usage["tokens"]["cache"][k] += int(v)
                                    changed = True
                        if changed:
                            yield json.dumps({"t": "usage", "cost": round(usage["cost"], 6),
                                              "tokens": usage["tokens"]}) + "\n"
                    except Exception:
                        pass
                elif etype == "error":
                    yield json.dumps({"t": "error", "error": _ai_error_text(ev.get("error") or part.get("error") or "error")}) + "\n"
            code = proc.wait()
            yield json.dumps({"t": "done", "ok": code == 0, "code": code, "session": known_sid,
                              "usage": {"cost": round(usage["cost"], 6), "tokens": usage["tokens"]}}) + "\n"
        except Exception as exc:
            yield json.dumps({"t": "error", "error": str(exc)[:500]}) + "\n"
            yield json.dumps({"t": "done", "ok": False, "code": -1, "session": session or None}) + "\n"
        finally:
            with _AI_PROC_LOCK:
                if _AI_PROC["proc"] is proc:
                    _AI_PROC["proc"] = None
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
            try:
                AI_LOCK.release()
            except RuntimeError:
                pass

    return Response(generate(), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-store",
                             "X-Accel-Buffering": "no"})


@app.get("/api/ai/commands")
@admin_required
def api_ai_commands(user):
    """Slash commands that can be run in the AI page (OpenCode command list)."""
    return jsonify({"commands": _ai_commands() if _ai_installed() else []})


@app.post("/api/ai/command")
@admin_required
def api_ai_command(user):
    """Run an OpenCode slash command (or /compact) and stream NDJSON events."""
    if not _ai_installed():
        return jsonify({"error": "OpenCode is not installed — install it from the Apps page first."}), 400
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip().lower()
    text = str(data.get("text") or "").strip()
    session_id = str(data.get("session") or "").strip()
    if session_id and not _AI_SESSION_RE.match(session_id):
        return jsonify({"error": "bad session id"}), 400
    if len(text) > 20000:
        return jsonify({"error": "command arguments are too long (max 20,000 characters)"}), 400
    model = str(data.get("model") or "").strip() or AI_MODEL_DEFAULT
    if model not in AI_ALLOWED_MODELS:
        return jsonify({"error": "That model isn't allowed. Pick a free model or the paid OpenCode Go DeepSeek Flash model."}), 400
    if name == "compact":
        if not session_id:
            return jsonify({"error": "Nothing to compact yet — start a chat first."}), 400
        action = "compact"
    else:
        if not _AI_CMD_NAME_RE.match(name or ""):
            return jsonify({"error": "unknown command"}), 400
        allowed = {c["name"] for c in _ai_commands()}
        if name not in allowed:
            return jsonify({"error": f"Unknown OpenCode command: /{name}"}), 400
        action = "command"
    if not _ai_service():
        return jsonify({"error": "OpenCode's background service isn't running — try again in a moment."}), 503
    if AI_LOCK.locked():
        return jsonify({"error": "OpenCode is already working on a request — wait for it to finish."}), 409

    cfg = json.dumps({"action": action, "name": name, "text": text,
                      "session": session_id or None, "model": model})

    def generate():
        if not AI_LOCK.acquire(blocking=False):
            yield json.dumps({"t": "error", "error": "OpenCode is busy — try again in a moment."}) + "\n"
            return
        proc = None
        try:
            proc = subprocess.Popen(
                [sys.executable, AI_CMD_SCRIPT], cwd=AI_WORKDIR, env=_ai_env(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=True,
            )
            with _AI_PROC_LOCK:
                _AI_PROC["proc"] = proc
            try:
                proc.stdin.write(cfg)
                proc.stdin.close()
            except Exception:
                pass
            saw_done = False
            for raw in proc.stdout:
                line = (raw or "").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    yield json.dumps({"t": "log", "text": line[:2000]}) + "\n"
                    continue
                if not isinstance(ev, dict):
                    continue
                if ev.get("t") == "done":
                    saw_done = True
                yield json.dumps(ev) + "\n"
            code = proc.wait()
            if not saw_done:
                yield json.dumps({"t": "done", "ok": code == 0, "code": code,
                                  "session": session_id or None}) + "\n"
        except Exception as exc:
            yield json.dumps({"t": "error", "error": str(exc)[:500]}) + "\n"
            yield json.dumps({"t": "done", "ok": False, "code": -1, "session": session_id or None}) + "\n"
        finally:
            with _AI_PROC_LOCK:
                if _AI_PROC["proc"] is proc:
                    _AI_PROC["proc"] = None
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
            try:
                AI_LOCK.release()
            except RuntimeError:
                pass

    return Response(generate(), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-store",
                             "X-Accel-Buffering": "no"})


# ---------- UI ----------


@app.get("/")
def index():
    return render_template("index.html", pi_user=PI_USER)


class _FileServerHandler(WSGIRequestHandler):
    """Dev-server handler that stops HTTP keep-alive after a WebSocket session.

    A WebSocket session takes over the connection's raw socket via wsproto.
    When it ends there is no further HTTP exchange on that socket, so the
    handler must not loop and try to parse the client's WebSocket close reply
    as a new HTTP request.
    """

    def run_wsgi(self):
        if (self.headers.get("Upgrade") or "").strip().lower() == "websocket":
            self.close_connection = True
        super().run_wsgi()


if __name__ == "__main__":
    users = load_users()
    if not users:
        print("No users yet! Create one with:  python add_user.py admin <password> --root . --admin")
    print(f"Serving {STORAGE}  ->  http://0.0.0.0:{config.PORT}")
    app.run(host="0.0.0.0", port=config.PORT, threaded=True,
            request_handler=_FileServerHandler)
