"""Projects workspace helpers for Pi File Server (admin only).

Lives next to app.py so the Flask routes stay thin. Project folders live in
<file-server>/projects (owned by the `fileserver` user). Metadata is kept in
projects/.projects.json and an optional GitHub token in projects/.github.json
(mode 600, never returned to the browser). Git operations run as `fileserver`
with the token passed only through a GIT_ASKPASS helper via env — never in
argv, URLs, or process command lines.
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).parent.resolve()
PROJECTS_DIR = (BASE_DIR / "projects").resolve()
META_FILE = PROJECTS_DIR / ".projects.json"
GITHUB_FILE = PROJECTS_DIR / ".github.json"
ASKPASS_FILE = PROJECTS_DIR / ".git-askpass.sh"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,60}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
GITHUB_API = "https://api.github.com"
UA = "pi-file-server"

MAX_PROJECTS = 200
MAX_FILE_READ = 512 * 1024
MAX_FILE_WRITE = 2 * 1024 * 1024
MAX_UPLOAD_TOTAL = 50 * 1024 * 1024
MAX_REPO_KB = 300 * 1024
MAX_ZIP_BYTES = 200 * 1024 * 1024
GIT_TIMEOUT = 180


class GitHubError(Exception):
    def __init__(self, message, status=0, reconnect=False):
        super().__init__(message)
        self.status = status
        self.reconnect = reconnect


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _mtime_iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _contained(child, parent):
    try:
        Path(child).relative_to(Path(parent))
        return True
    except ValueError:
        return False


def ensure_base():
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(PROJECTS_DIR, 0o755)
    except OSError:
        pass
    if not ASKPASS_FILE.exists():
        ASKPASS_FILE.write_text(
            '#!/bin/sh\n'
            'case "$1" in\n'
            '  *[Uu]sername*) echo "x-access-token" ;;\n'
            '  *) echo "$PI_GIT_TOKEN" ;;\n'
            'esac\n',
            encoding="utf-8",
        )
        os.chmod(ASKPASS_FILE, 0o700)
    for f in (META_FILE, GITHUB_FILE):
        if f.exists():
            try:
                os.chmod(f, 0o600)
            except OSError:
                pass


# ---------- json helpers ----------
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json_private(path, data):
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def _load_meta():
    d = _read_json(META_FILE, {})
    if not isinstance(d, dict):
        return {}
    projects = d.get("projects")
    return projects if isinstance(projects, dict) else {}


def _save_meta(projects):
    ensure_base()
    _write_json_private(META_FILE, {"projects": projects})


# ---------- GitHub account / token ----------
def load_github():
    d = _read_json(GITHUB_FILE, {})
    if not isinstance(d, dict) or not d.get("token"):
        return None
    return d


def save_github(d):
    ensure_base()
    _write_json_private(GITHUB_FILE, d)


def clear_github():
    try:
        GITHUB_FILE.unlink()
    except FileNotFoundError:
        pass


def github_status():
    g = load_github()
    if not g:
        return {"connected": False}
    return {
        "connected": True,
        "login": g.get("login") or "",
        "name": g.get("name") or "",
        "avatar_url": g.get("avatar_url") or "",
        "html_url": g.get("html_url") or "",
        "scopes": g.get("scopes") or "",
        "connected_at": g.get("connected_at") or "",
    }


def _get_header(headers, name):
    low = name.lower()
    for k, v in (headers or {}).items():
        if k.lower() == low:
            return v
    return ""


def _gh_request(method, path, token=None, body=None, timeout=20):
    url = path if path.startswith("https://") else GITHUB_API + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "User-Agent": UA,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                js = json.loads(raw.decode("utf-8", "replace")) if raw else None
            except Exception:
                js = None
            return r.status, dict(r.headers.items()), js
    except urllib.error.HTTPError as e:
        raw = b""
        try:
            raw = e.read()
        except Exception:
            pass
        msg = ""
        try:
            j = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(j, dict):
                msg = str(j.get("message") or "")
        except Exception:
            msg = raw.decode("utf-8", "replace")[:200]
        raise GitHubError(msg or f"GitHub error {e.code}", e.code)
    except Exception as e:
        raise GitHubError(f"Could not reach GitHub: {str(e)[:140]}")


def github_connect(token):
    token = str(token or "").strip()
    if not token:
        raise GitHubError("Paste a GitHub token first.", 400)
    if len(token) > 512 or any(c in token for c in "\r\n\t "):
        raise GitHubError("That doesn't look like a valid GitHub token.", 400)
    try:
        _, headers, user = _gh_request("GET", "/user", token)
    except GitHubError as e:
        if e.status == 401:
            raise GitHubError("GitHub rejected that token — check it's copied correctly and hasn't expired.", 401)
        raise
    if not isinstance(user, dict) or not user.get("login"):
        raise GitHubError("Could not read a GitHub account from that token.", 400)
    scopes = _get_header(headers, "X-OAuth-Scopes")
    rec = {
        "token": token,
        "login": str(user.get("login") or ""),
        "name": str(user.get("name") or ""),
        "avatar_url": str(user.get("avatar_url") or ""),
        "html_url": str(user.get("html_url") or ""),
        "scopes": str(scopes or ""),
        "connected_at": _now_iso(),
    }
    save_github(rec)
    return github_status()


def github_repos(page=1, per_page=30):
    g = load_github()
    if not g:
        raise GitHubError("Link your GitHub account first to browse your repositories.", 400)
    try:
        page = max(1, min(100, int(page or 1)))
        per_page = max(1, min(100, int(per_page or 30)))
    except (TypeError, ValueError):
        raise GitHubError("Bad page number.", 400)
    path = ("/user/repos?affiliation=owner,collaborator,organization_member"
            f"&sort=updated&per_page={per_page}&page={page}")
    try:
        _, headers, data = _gh_request("GET", path, g["token"])
    except GitHubError as e:
        if e.status == 401:
            raise GitHubError("GitHub rejected the saved token — reconnect your account.", 401, True)
        if e.status == 403:
            raise GitHubError("GitHub API rate limit reached — try again shortly.", 403)
        raise
    repos = []
    if isinstance(data, list):
        for r in data:
            if not isinstance(r, dict):
                continue
            owner = (r.get("owner") or {}).get("login") or ""
            repos.append({
                "full_name": str(r.get("full_name") or ""),
                "name": str(r.get("name") or ""),
                "owner": owner,
                "private": bool(r.get("private")),
                "fork": bool(r.get("fork")),
                "archived": bool(r.get("archived")),
                "description": str(r.get("description") or "")[:300],
                "html_url": str(r.get("html_url") or ""),
                "default_branch": str(r.get("default_branch") or "main"),
                "language": str(r.get("language") or ""),
                "updated_at": str(r.get("updated_at") or ""),
                "stars": int(r.get("stargazers_count") or 0),
                "size": int(r.get("size") or 0),
            })
    link = _get_header(headers, "Link")
    return {"repos": repos, "page": page, "per_page": per_page,
            "has_more": 'rel="next"' in (link or "")}


def github_repo(full_name):
    full_name = str(full_name or "").strip()
    if not REPO_RE.match(full_name):
        raise GitHubError("Repository must look like owner/name.", 400)
    g = load_github()
    token = g["token"] if g else None
    try:
        _, _, r = _gh_request("GET", "/repos/" + full_name, token)
    except GitHubError as e:
        if e.status == 404:
            msg = ("Repository not found — check the name" +
                   ("." if token else ", or link your GitHub account for private repos."))
            raise GitHubError(msg, 404)
        if e.status == 401:
            raise GitHubError("GitHub rejected the saved token — reconnect your account.", 401, True)
        if e.status == 403:
            raise GitHubError("GitHub API rate limit reached — try again shortly or link your account.", 403)
        if e.status == 400:
            raise GitHubError("Repository not found.", 404)
        raise
    if not isinstance(r, dict):
        raise GitHubError("Unexpected response from GitHub.", 502)
    return r


# ---------- git helpers ----------
def _git_env(token=None):
    env = dict(os.environ)
    env["HOME"] = "/home/fileserver"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    if token:
        ensure_base()
        env["GIT_ASKPASS"] = str(ASKPASS_FILE)
        env["PI_GIT_TOKEN"] = token
        env["GIT_ASKPASS_REQUIRE"] = "force"
    else:
        env.pop("PI_GIT_TOKEN", None)
    return env


def _redact(text, token=None):
    text = str(text or "")
    if token:
        text = text.replace(token, "***")
    return text


def _git(args, cwd, token=None, timeout=120, identity=None):
    cmd = ["git", "-c", "credential.helper="]
    if identity:
        cmd += ["-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}"]
    cmd += list(args)
    try:
        p = subprocess.run(cmd, cwd=str(cwd), env=_git_env(token),
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "git timed out"
    except FileNotFoundError:
        return 127, "", "git is not installed on this Pi"
    except Exception as e:
        return 1, "", str(e)[:300]
    return p.returncode, _redact(p.stdout or "", token), _redact(p.stderr or "", token)


def _git_error_message(err, token=None):
    text = _redact(str(err or "").strip(), token)
    low = text.lower()
    if ("authentication failed" in low or "could not read username" in low
            or "terminal prompts disabled" in low or "invalid username or password" in low
            or "could not read password" in low or "permission denied (publickey)" in low):
        return ("GitHub authentication failed — link your GitHub account, and make sure the "
                "token can access this repository (write access is needed to push).")
    if "repository not found" in low or "not found" in low and "404" in low:
        return "Repository not found — check the name, or link GitHub for private repos."
    if "not possible to fast-forward" in low or "diverging" in low or "non-fast-forward" in low or "fetch first" in low:
        return "Pull would overwrite local work — commit or discard local changes first."
    if "couldn't find remote ref" in low or "remote branch" in low and "not found" in low:
        return "That branch doesn't exist on GitHub."
    if "nothing to commit" in low or "no changes added to commit" in low:
        return "Nothing to commit — the working tree is clean."
    if "failed to push some refs" in low or "rejected" in low and "non-fast-forward" in low:
        return "Push rejected — pull first (the GitHub branch has newer commits)."
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    return (lines[-1] if lines else "git command failed")[:300]


# ---------- paths / slugs ----------
def slugify(name):
    s = str(name or "").strip().lower()
    s = re.sub(r"[^a-z0-9._-]+", "-", s.replace(" ", "-"))
    s = re.sub(r"-{2,}", "-", s).strip("-._")
    if len(s) > 60:
        s = s[:60].rstrip("-._")
    return s if SLUG_RE.match(s) else ""


def _project_dir(slug, must_exist=True):
    slug = str(slug or "").strip()
    if not SLUG_RE.match(slug):
        raise ValueError("Bad project name.")
    p = (PROJECTS_DIR / slug).resolve()
    if not _contained(p, PROJECTS_DIR):
        raise ValueError("Bad project name.")
    if must_exist and not p.is_dir():
        raise FileNotFoundError("Project not found.")
    return p


def _safe_rel(rel):
    rel = str(rel or "").replace("\\", "/").strip()
    if rel.startswith("/") or "\x00" in rel:
        raise ValueError("Bad path.")
    parts = [x for x in rel.split("/") if x not in ("", ".")]
    if any(x == ".." for x in parts):
        raise ValueError("Bad path.")
    if any(x == ".git" or x.startswith(".git") for x in parts):
        raise ValueError("The .git folder is managed by git and can't be edited here.")
    if any(x.startswith(".tmp-") for x in parts):
        raise ValueError("Bad path.")
    return "/".join(parts)


def _project_path(slug, rel, must_exist=False):
    pdir = _project_dir(slug, must_exist=True)
    rel = _safe_rel(rel)
    target = (pdir / rel).resolve() if rel else pdir
    if not _contained(target, pdir):
        raise ValueError("Bad path.")
    if must_exist and not target.exists():
        raise FileNotFoundError("Path not found.")
    return pdir, rel, target


# ---------- templates / create / import ----------
def _template_files(slug, display, desc):
    readme = f"# {display}\n\n{desc or 'A project on the Pi File Server.'}\n"
    gitignore = ""
    files = {}
    if slug:
        files["README.md"] = readme
    return files, gitignore


def _project_files(template, slug, display, desc):
    readme = f"# {display}\n\n{desc or 'A project on the Pi File Server.'}\n"
    files = {"README.md": readme}
    gi = ""
    if template == "python":
        files["main.py"] = (
            f'"""Entry point for {display}."""\n\n\n'
            'def main():\n'
            f'    print("Hello from {display}!")\n\n\n'
            'if __name__ == "__main__":\n'
            '    main()\n'
        )
        files["requirements.txt"] = "# add dependencies here, one per line\n"
        gi = "__pycache__/\n*.pyc\n.venv/\nvenv/\n.env\n"
    elif template == "node":
        pkg = {
            "name": slug,
            "version": "0.1.0",
            "private": True,
            "description": desc or "",
            "scripts": {"start": "node index.js"},
        }
        files["package.json"] = json.dumps(pkg, indent=2) + "\n"
        files["index.js"] = f'console.log("Hello from {display}!");\n'
        gi = "node_modules/\n.env\n.DS_Store\n"
    elif template == "web":
        files["index.html"] = (
            "<!doctype html>\n<html lang=\"en\">\n<head>\n"
            "  <meta charset=\"utf-8\">\n"
            "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"  <title>{display}</title>\n"
            "  <link rel=\"stylesheet\" href=\"style.css\">\n"
            "</head>\n<body>\n"
            f"  <main>\n    <h1>{display}</h1>\n    <p>{desc or 'Ready to build.'}</p>\n  </main>\n"
            "  <script src=\"script.js\"></script>\n"
            "</body>\n</html>\n"
        )
        files["style.css"] = (
            ":root { color-scheme: dark; }\n"
            "body { margin: 0; font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; }\n"
            "main { max-width: 720px; margin: 12vh auto; padding: 0 24px; }\n"
            "h1 { font-size: 2.4rem; margin-bottom: .4rem; }\n"
            "p { color: #94a3b8; font-size: 1.05rem; }\n"
        )
        files["script.js"] = "console.log(\"ready\");\n"
        gi = ".DS_Store\n"
    elif template == "blank":
        files = {"README.md": readme}
        gi = ".DS_Store\n"
    elif template == "readme":
        files["README.md"] = readme
        gi = ".DS_Store\n"
    else:
        template = "blank"
        files = {"README.md": readme}
        gi = ".DS_Store\n"
    if gi:
        files[".gitignore"] = gi
    return files


def _touch_meta(meta_all, slug, **fields):
    m = meta_all.setdefault(slug, {})
    m.update(fields)
    m["updated_at"] = _now_iso()
    return m


def create_project(name, description="", template="blank", init_git=True):
    ensure_base()
    display = str(name or "").strip()[:120]
    if not display:
        raise ValueError("Project name is required.")
    slug = slugify(display)
    if not slug:
        raise ValueError("Use letters or numbers in the project name.")
    dest = PROJECTS_DIR / slug
    if dest.exists():
        raise ValueError(f"A project named '{slug}' already exists.")
    meta_all = _load_meta()
    if len(meta_all) >= MAX_PROJECTS:
        raise ValueError("Too many projects.")
    template = str(template or "blank").strip().lower()
    if template not in ("blank", "readme", "python", "node", "web"):
        template = "blank"
    desc = str(description or "").strip()[:300]
    files = _project_files(template, slug, display, desc)
    dest.mkdir(mode=0o755)
    try:
        for rel, content in files.items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    except Exception:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    now = _now_iso()
    g = load_github()
    git_name = (g.get("name") or g.get("login") or "Pi File Server") if g else "Pi File Server"
    git_email = (f"{g.get('login')}@users.noreply.github.com" if g and g.get("login")
                 else "fileserver@raspberrypi.local")
    meta = {
        "name": display, "slug": slug, "description": desc, "source": "local",
        "template": template, "created_at": now, "updated_at": now,
        "git_name": git_name, "git_email": git_email,
    }
    if init_git:
        rc, _, _ = _git(["init", "-b", "main"], dest, timeout=15)
        if rc == 0:
            _git(["add", "-A"], dest, timeout=15)
            _git(["commit", "-m", "Initial commit"], dest,
                 identity=(git_name, git_email), timeout=30)
    meta_all[slug] = meta
    _save_meta(meta_all)
    return project_detail(slug)["project"]


def _import_meta(g, repo, slug, branch):
    now = _now_iso()
    login = (g or {}).get("login") or ""
    return {
        "name": str(repo.get("name") or slug),
        "slug": slug,
        "description": str(repo.get("description") or "")[:300],
        "source": "github",
        "repo": str(repo.get("full_name") or ""),
        "repo_url": str(repo.get("html_url") or f"https://github.com/{repo.get('full_name') or ''}"),
        "branch": branch,
        "private": bool(repo.get("private")),
        "language": str(repo.get("language") or ""),
        "stars": int(repo.get("stargazers_count") or 0),
        "forks": int(repo.get("forks_count") or 0),
        "open_issues": int(repo.get("open_issues_count") or 0),
        "licence": str(((repo.get("license") or {}) or {}).get("spdx_id") or ""),
        "created_at": now,
        "updated_at": now,
        "imported_at": now,
        "git_name": (g or {}).get("name") or login or "Pi File Server",
        "git_email": (f"{login}@users.noreply.github.com" if login else "fileserver@raspberrypi.local"),
    }


def _clone_into(full_name, branch, dest, token, timeout=GIT_TIMEOUT):
    url = f"https://github.com/{full_name}.git"
    rc, out, err = _git(["clone", "--depth", "1", "--no-tags", "--branch", branch, url, str(dest)],
                        PROJECTS_DIR, token=token, timeout=timeout)
    if rc != 0:
        raise GitHubError(_git_error_message(err or out, token), 502)
    # make sure the stored remote never carries credentials
    _git(["remote", "set-url", "origin", url], dest, timeout=15)


def import_project(full_name, ref=None):
    ensure_base()
    full_name = str(full_name or "").strip()
    if not REPO_RE.match(full_name):
        raise ValueError("Repository must look like owner/name.")
    g = load_github()
    token = g["token"] if g else None
    repo = github_repo(full_name)
    if repo.get("size") and int(repo["size"]) > MAX_REPO_KB:
        raise ValueError("That repository is too large to clone on the Pi (over 300 MB).")
    slug = slugify(str(repo.get("name") or full_name.split("/")[1]))
    if not slug:
        slug = slugify(full_name.replace("/", "-"))
    if not slug or not SLUG_RE.match(slug):
        raise ValueError("Could not make a project name from that repository.")
    dest = PROJECTS_DIR / slug
    if dest.exists():
        raise ValueError(f"A project named '{slug}' already exists.")
    meta_all = _load_meta()
    if len(meta_all) >= MAX_PROJECTS:
        raise ValueError("Too many projects.")
    branch = str(ref or repo.get("default_branch") or "main")
    tmp = PROJECTS_DIR / f".tmp-{slug}-{int(time.time() * 1000)}"
    try:
        _clone_into(full_name, branch, tmp, token)
        if dest.exists():
            raise ValueError(f"A project named '{slug}' already exists.")
        os.replace(str(tmp), str(dest))
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    meta = _import_meta(g, repo, slug, branch)
    meta_all[slug] = meta
    _save_meta(meta_all)
    return project_detail(slug)["project"]


def refresh_project(slug):
    ensure_base()
    pdir = _project_dir(slug)
    meta_all = _load_meta()
    meta = meta_all.get(slug) or {}
    if meta.get("source") != "github" or not meta.get("repo"):
        raise ValueError("Refresh is only available for projects imported from GitHub.")
    full_name = meta["repo"]
    if not REPO_RE.match(full_name):
        raise ValueError("Bad repository metadata.")
    g = load_github()
    token = g["token"] if g else None
    repo = github_repo(full_name)
    branch = meta.get("branch") or repo.get("default_branch") or "main"
    tmp = PROJECTS_DIR / f".tmp-{slug}-{int(time.time() * 1000)}"
    old = PROJECTS_DIR / f".tmp-old-{slug}-{int(time.time() * 1000)}"
    try:
        _clone_into(full_name, branch, tmp, token)
        os.replace(str(pdir), str(old))
        try:
            os.replace(str(tmp), str(pdir))
        except Exception:
            os.replace(str(old), str(pdir))
            raise
        shutil.rmtree(old, ignore_errors=True)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    now = _now_iso()
    new_meta = _import_meta(g, repo, slug, branch)
    new_meta["created_at"] = meta.get("created_at") or now
    new_meta["updated_at"] = now
    new_meta["imported_at"] = meta.get("imported_at") or now
    meta_all[slug] = new_meta
    _save_meta(meta_all)
    return project_detail(slug)["project"]


def delete_project(slug):
    pdir = _project_dir(slug)
    meta_all = _load_meta()
    shutil.rmtree(pdir)
    meta_all.pop(slug, None)
    _save_meta(meta_all)
    return {"deleted": slug}


# ---------- reading / listing ----------
def _dir_stats(root, skip_git=True):
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        if skip_git:
            dp = Path(dirpath)
            if dp.name == ".git" or ".git" in dp.parts:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d != ".git" and not d.startswith(".tmp-")]
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
                count += 1
            except OSError:
                pass
    return total, count


def _detect_language(pdir):
    if (pdir / "package.json").exists():
        return "JavaScript / Node"
    if (pdir / "requirements.txt").exists() or (pdir / "pyproject.toml").exists() or any(pdir.glob("*.py")):
        return "Python"
    if (pdir / "index.html").exists():
        return "HTML / CSS"
    if (pdir / "Cargo.toml").exists():
        return "Rust"
    if (pdir / "go.mod").exists():
        return "Go"
    return ""


def _project_summary(slug, m=None):
    pdir = _project_dir(slug)
    m = m or {}
    st = pdir.stat()
    size, count = _dir_stats(pdir)
    return {
        "slug": slug,
        "name": m.get("name") or slug,
        "description": m.get("description") or "",
        "source": m.get("source") or "local",
        "repo": m.get("repo") or "",
        "repo_url": m.get("repo_url") or "",
        "branch": m.get("branch") or "",
        "private": bool(m.get("private")),
        "language": m.get("language") or _detect_language(pdir),
        "stars": int(m.get("stars") or 0),
        "template": m.get("template") or "",
        "created_at": m.get("created_at") or "",
        "updated_at": m.get("updated_at") or _mtime_iso(st.st_mtime),
        "size": size,
        "size_human": _human_size(size),
        "file_count": count,
        "git": (pdir / ".git").exists(),
        "path": str(pdir),
    }


def list_projects():
    ensure_base()
    meta_all = _load_meta()
    out = []
    for p in PROJECTS_DIR.iterdir():
        if not p.is_dir() or not SLUG_RE.match(p.name):
            continue
        try:
            out.append(_project_summary(p.name, meta_all.get(p.name)))
        except Exception:
            continue
    out.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
    return out


def _git_info(pdir, meta):
    info = {"is_repo": False, "branch": "", "changes": [], "commits": [], "remote": "", "dirty": False, "summary": ""}
    if not (pdir / ".git").exists():
        return info
    info["is_repo"] = True
    rc, out, _ = _git(["branch", "--show-current"], pdir, timeout=10)
    info["branch"] = out.strip() or (meta or {}).get("branch") or "HEAD"
    rc, out, _ = _git(["status", "--porcelain=v1"], pdir, timeout=15)
    changes = []
    for line in (out or "").splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        code = line[:2].strip() or "M"
        path = line[3:].strip() if len(line) > 3 else line.strip()
        changes.append({"status": code, "path": path[:300]})
    info["changes"] = changes[:80]
    info["change_count"] = len(changes)
    info["dirty"] = bool(changes)
    rc, out, _ = _git(["log", "-6", "--pretty=format:%h|%ad|%s", "--date=short"], pdir, timeout=15)
    commits = []
    for line in (out or "").splitlines():
        parts = line.split("|", 2)
        if len(parts) >= 3:
            commits.append({"hash": parts[0], "date": parts[1], "subject": parts[2][:200]})
    info["commits"] = commits
    rc, out, _ = _git(["remote", "get-url", "origin"], pdir, timeout=10)
    url = (out or "").strip()
    if url:
        url = re.sub(r"https?://[^/@\s]+@", "https://", url)
        info["remote"] = url[:300]
    return info


def _read_readme(pdir):
    for name in ("README.md", "readme.md", "Readme.md", "README.txt", "README"):
        f = pdir / name
        if f.is_file():
            try:
                if f.stat().st_size > 64 * 1024:
                    continue
                raw = f.read_bytes()
                if b"\x00" in raw:
                    continue
                return {"path": name, "content": raw.decode("utf-8", "replace")}
            except OSError:
                continue
    return None


def project_detail(slug):
    pdir = _project_dir(slug)
    meta_all = _load_meta()
    m = meta_all.get(slug) or {}
    summary = _project_summary(slug, m)
    git = _git_info(pdir, m)
    return {
        "project": summary,
        "git": git,
        "readme": _read_readme(pdir),
    }


def list_files(slug, rel=""):
    pdir, rel, target = _project_path(slug, rel, must_exist=True)
    if not target.is_dir():
        raise ValueError("Not a folder.")
    entries = []
    try:
        items = list(target.iterdir())
    except OSError:
        items = []
    for p in items:
        name = p.name
        if name == ".git" or name.startswith(".tmp-"):
            continue
        try:
            rp = p.resolve()
            if not _contained(rp, pdir):
                continue
            st = p.stat()
            is_dir = p.is_dir()
            entries.append({
                "name": name,
                "path": (f"{rel}/{name}" if rel else name),
                "is_dir": is_dir,
                "size": 0 if is_dir else st.st_size,
                "size_human": "" if is_dir else _human_size(st.st_size),
                "modified": _mtime_iso(st.st_mtime),
            })
        except OSError:
            continue
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return {"name": slug, "path": rel, "entries": entries}


def read_project_file(slug, rel):
    pdir, rel, target = _project_path(slug, rel, must_exist=True)
    if not rel:
        raise ValueError("Pick a file to open.")
    if target.is_dir():
        raise ValueError("That's a folder.")
    size = target.stat().st_size
    if size > MAX_FILE_READ:
        return {"editable": False, "reason": f"File is too large to edit here ({_human_size(size)}). Download it instead.", "size": size, "size_human": _human_size(size)}
    raw = target.read_bytes()
    if b"\x00" in raw:
        return {"editable": False, "reason": "Binary file — download it to view it locally.", "size": size, "size_human": _human_size(size)}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {"editable": False, "reason": "Not UTF-8 text — download it to view it locally.", "size": size, "size_human": _human_size(size)}
    return {"editable": True, "content": text, "size": size, "size_human": _human_size(size), "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0)}


def _touch_project(slug):
    meta_all = _load_meta()
    if slug in meta_all:
        meta_all[slug]["updated_at"] = _now_iso()
        _save_meta(meta_all)


def write_project_file(slug, rel, content):
    pdir, rel, target = _project_path(slug, rel)
    if not rel:
        raise ValueError("File name is required.")
    if not isinstance(content, str):
        raise ValueError("content must be text")
    if len(content.encode("utf-8")) > MAX_FILE_WRITE:
        raise ValueError("File is too large to save here (max 2 MB).")
    if target.exists() and target.is_dir():
        raise ValueError("A folder with that name already exists.")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".tmp-{int(time.time() * 1000)}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(str(tmp), str(target))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    _touch_project(slug)
    return {"path": rel, "size": len(content.encode("utf-8"))}


def make_dir(slug, rel):
    pdir, rel, target = _project_path(slug, rel)
    if not rel:
        raise ValueError("Folder name is required.")
    if target.exists():
        raise ValueError("Something with that name already exists.")
    target.mkdir(parents=True, exist_ok=False)
    _touch_project(slug)
    return {"path": rel}


def delete_entry(slug, rel):
    pdir, rel, target = _project_path(slug, rel, must_exist=True)
    if not rel:
        raise ValueError("Can't delete the project root.")
    if target == pdir:
        raise ValueError("Can't delete the project root.")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    _touch_project(slug)
    return {"deleted": rel}


def _safe_upload_name(name):
    name = str(name or "").replace("\\", "/").split("/")[-1].strip()
    name = name.lstrip(".") or "file"
    bad = '<>:"|?*\x00\r\n\t'
    name = "".join(c for c in name if c not in bad).strip()
    return name[:180] or "file"


def save_uploads(slug, rel, files):
    pdir, rel, target_dir = _project_path(slug, rel, must_exist=True)
    if not target_dir.is_dir():
        raise ValueError("Upload target is not a folder.")
    saved = []
    total = 0
    for f in files or []:
        if not f or not getattr(f, "filename", ""):
            continue
        base = _safe_upload_name(f.filename)
        dest = target_dir / base
        stem, suffix = (base.rsplit(".", 1) + [""])[:2] if "." in base else (base, "")
        n = 1
        while dest.exists():
            dest = target_dir / (f"{stem}-{n}" + (f".{suffix}" if suffix else ""))
            n += 1
        with open(dest, "wb") as out:
            while True:
                chunk = f.stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_UPLOAD_TOTAL:
                    out.close()
                    try:
                        dest.unlink()
                    except OSError:
                        pass
                    raise ValueError("Upload is too large (max 50 MB total).")
                out.write(chunk)
        saved.append(f"{rel}/{dest.name}" if rel else dest.name)
    if saved:
        _touch_project(slug)
    return {"saved": saved}


def safe_file_path(slug, rel):
    pdir, rel, target = _project_path(slug, rel, must_exist=True)
    if not rel or target.is_dir():
        raise ValueError("That's not a file.")
    return target


def build_zip(slug):
    pdir = _project_dir(slug)
    total = 0
    for dirpath, dirnames, filenames in os.walk(pdir):
        dirnames[:] = [d for d in dirnames if d != ".git" and not d.startswith(".tmp-")]
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                pass
    if total > MAX_ZIP_BYTES:
        raise ValueError("Project is too large to zip here (over 200 MB).")
    ensure_base()
    tmp = PROJECTS_DIR / f".tmp-zip-{slug}-{int(time.time() * 1000)}.zip"
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for dirpath, dirnames, filenames in os.walk(pdir):
                dirnames[:] = sorted(d for d in dirnames if d != ".git" and not d.startswith(".tmp-"))
                for fn in sorted(filenames):
                    fp = Path(dirpath) / fn
                    try:
                        if not fp.is_file() or fp.is_symlink():
                            continue
                        rel = fp.relative_to(pdir).as_posix()
                        zf.write(fp, f"{slug}/{rel}")
                    except OSError:
                        continue
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return tmp, f"{slug}.zip"


# ---------- git actions ----------
def _ident_for(meta, g=None):
    g = g if g is not None else load_github()
    name = (meta or {}).get("git_name") or (g or {}).get("name") or (g or {}).get("login") or "Pi File Server"
    email = (meta or {}).get("git_email") or (f"{(g or {}).get('login')}@users.noreply.github.com" if g and g.get("login") else "fileserver@raspberrypi.local")
    return name, email


def git_init(slug):
    pdir = _project_dir(slug)
    if (pdir / ".git").exists():
        raise ValueError("This project is already a git repository.")
    meta_all = _load_meta()
    meta = meta_all.get(slug) or {}
    rc, out, err = _git(["init", "-b", "main"], pdir, timeout=15)
    if rc != 0:
        raise GitHubError(_git_error_message(err), 500)
    ident = _ident_for(meta)
    meta_all.setdefault(slug, {})["git_name"], meta_all[slug]["git_email"] = ident
    meta_all[slug]["updated_at"] = _now_iso()
    _save_meta(meta_all)
    # make an initial commit if there are files
    rc, out, _ = _git(["status", "--porcelain"], pdir, timeout=15)
    if (out or "").strip():
        _git(["add", "-A"], pdir, timeout=20)
        _git(["commit", "-m", "Initial commit"], pdir, identity=ident, timeout=30)
    return project_detail(slug)


def git_commit(slug, message):
    message = str(message or "").strip()
    if not message:
        raise ValueError("Write a commit message first.")
    if len(message) > 500:
        raise ValueError("Commit message is too long (max 500 characters).")
    pdir = _project_dir(slug)
    if not (pdir / ".git").exists():
        raise ValueError("This project isn't a git repository yet — initialize git first.")
    meta_all = _load_meta()
    meta = meta_all.get(slug) or {}
    ident = _ident_for(meta)
    _git(["add", "-A"], pdir, timeout=30)
    rc, out, _ = _git(["status", "--porcelain"], pdir, timeout=15)
    if not (out or "").strip():
        raise ValueError("Nothing to commit — the working tree is clean.")
    rc, out, err = _git(["commit", "-m", message], pdir, identity=ident, timeout=60)
    if rc != 0:
        raise GitHubError(_git_error_message(err or out), 500)
    if slug in meta_all:
        meta_all[slug]["updated_at"] = _now_iso()
        _save_meta(meta_all)
    detail = project_detail(slug)
    detail["output"] = _redact((out or "").strip())[:500]
    return detail


def git_pull(slug):
    pdir = _project_dir(slug)
    meta_all = _load_meta()
    meta = meta_all.get(slug) or {}
    if meta.get("source") != "github" or not meta.get("repo"):
        raise ValueError("Pull is only available for projects imported from GitHub.")
    if not REPO_RE.match(meta["repo"]):
        raise ValueError("Bad repository metadata.")
    if not (pdir / ".git").exists():
        raise ValueError("This project isn't a git repository.")
    g = load_github()
    token = g["token"] if g else None
    url = f"https://github.com/{meta['repo']}.git"
    branch = meta.get("branch") or "main"
    rc, out, err = _git(["pull", "--ff-only", "--depth=1", url, branch], pdir, token=token, timeout=GIT_TIMEOUT)
    if rc != 0:
        raise GitHubError(_git_error_message(err or out, token), 502)
    if slug in meta_all:
        meta_all[slug]["updated_at"] = _now_iso()
        _save_meta(meta_all)
    detail = project_detail(slug)
    detail["output"] = _redact((out or "").strip())[:500]
    return detail


def git_push(slug):
    pdir = _project_dir(slug)
    meta_all = _load_meta()
    meta = meta_all.get(slug) or {}
    if meta.get("source") != "github" or not meta.get("repo"):
        raise ValueError("Push is only available for projects imported from GitHub.")
    if not REPO_RE.match(meta["repo"]):
        raise ValueError("Bad repository metadata.")
    if not (pdir / ".git").exists():
        raise ValueError("This project isn't a git repository.")
    g = load_github()
    if not g:
        raise GitHubError("Link your GitHub account first — pushing needs a token with write access.", 400)
    branch = meta.get("branch") or "main"
    rc, out, err = _git(["push", f"https://github.com/{meta['repo']}.git", f"HEAD:{branch}"],
                        pdir, token=g["token"], timeout=GIT_TIMEOUT)
    if rc != 0:
        raise GitHubError(_git_error_message(err or out, g["token"]), 502)
    detail = project_detail(slug)
    detail["output"] = _redact(((err or out) or "").strip(), g["token"])[-800:]
    return detail
