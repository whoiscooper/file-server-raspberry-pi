"""Add or update a user in users.json with a hashed password.

Usage:
    python add_user.py <name> <password> [--root SUBFOLDER] [--admin]

Examples:
    python add_user.py alice s3cretpass            # sees storage/alice/
    python add_user.py admin s3cretpass --root . --admin   # sees everything
"""
import argparse
import json
import sys
from pathlib import Path

from werkzeug.security import generate_password_hash

USERS_FILE = Path(__file__).parent / "users.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("password")
    ap.add_argument("--root", default=None,
                    help="sub-folder of STORAGE_DIR this user sees (default: their name)")
    ap.add_argument("--admin", action="store_true",
                    help="allow managing trash and seeing all users' roots")
    args = ap.parse_args()

    data = {"users": {}}
    if USERS_FILE.exists():
        data = json.loads(USERS_FILE.read_text(encoding="utf-8"))
    data.setdefault("users", {})
    data["users"][args.name] = {
        "password_hash": generate_password_hash(args.password),
        "root": args.root if args.root is not None else args.name,
        "admin": bool(args.admin),
    }
    USERS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"User '{args.name}' saved to {USERS_FILE} (root='{data['users'][args.name]['root']}')")


if __name__ == "__main__":
    try:
        main()
    except ImportError:
        sys.exit("Run: pip install -r requirements.txt first (werkzeug is needed)")
