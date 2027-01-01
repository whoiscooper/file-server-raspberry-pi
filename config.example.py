# ============================================================
#  Pi File Server — configuration
#  Copy this file to config.py and edit it. The server reads
#  config.py at startup; config.example.py is only a template.
# ============================================================

# Port the web server listens on.
PORT = 8000

# Folder where files are stored. Relative paths are resolved
# against the project folder. Each user gets their own
# sub-folder inside this directory (see users.json).
# Examples:
#   Windows : r"C:\Users\you\FileServerStorage"
#   Pi      : "/mnt/usb-drive/fileserver"
STORAGE_DIR = "storage"

# Secret key used to sign login session cookies.
# CHANGE THIS to any long random string. Generate one with:
#   python -c "import secrets; print(secrets.token_hex(32))"
SECRET_KEY = "CHANGE-ME-to-a-long-random-string"

# Maximum upload size per request, in bytes. Default 2 GB.
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024

# Optional: Linux desktop user for Samba, Syncthing and the remote desktop.
# Defaults to the owner of this project folder.
# PI_USER = "pi"

# ------------------------------------------------------------
# Users are stored in users.json (hashed passwords), managed
# with the add_user.py script:
#
#   python add_user.py alice s3cretpass          # own folder
#   python add_user.py admin s3cretpass --root . --admin
#
# Each user only sees the folder named by their "root"
# (a sub-directory of STORAGE_DIR). root "." means the whole
# storage. This makes per-account file views trivial: just
# give each person their own root folder.
# ------------------------------------------------------------
