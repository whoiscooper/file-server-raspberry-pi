#!/usr/bin/env python3
"""Run an OpenCode slash command (or compact a session) and stream NDJSON.

Reads a JSON config on stdin:
    {"action": "command"|"compact", "name": "...", "text": "...",
     "session": "ses_..."|null, "model": "opencode/..."}

Connects to the local OpenCode background service, opens the SSE event
stream, triggers the command, and translates session events into the same
NDJSON protocol that `opencode run --format json` produces in app.py:
    {"t":"session","id":...}
    {"t":"step"}
    {"t":"text","id":...,"text":...}
    {"t":"tool","id":...,"tool":...,"status":...,"title":...,"hint":...,"output":...}
    {"t":"error","error":...}
    {"t":"done","ok":true|false,"code":0|...,"session":...}

Run as the `fileserver` user (same user as the web app). SIGTERM interrupts
the running OpenCode execution before exiting (used by /api/ai/stop).
"""
import base64
import json
import os
import queue
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

AI_WORKDIR = os.path.dirname(os.path.abspath(__file__))
HARD_TIMEOUT = 900  # seconds without any event before giving up


def emit(obj):
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def service():
    home = os.environ.get("HOME") or "/home/fileserver"
    path = os.path.join(home, ".local", "state", "opencode", "service.json")
    with open(path, "r", encoding="utf-8") as f:
        st = json.load(f)
    url = str(st.get("url") or "").rstrip("/")
    pw = str(st.get("password") or "")
    if not url.startswith("http://127.0.0.1:") or not pw:
        raise RuntimeError("OpenCode service info is invalid")
    return url, pw


def auth_header(pw):
    return "Basic " + base64.b64encode(("opencode:" + pw).encode()).decode()


def api(url, pw, method, path, body=None, timeout=20):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method, headers={
        "Authorization": auth_header(pw),
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, (json.loads(raw) if raw.strip() else None)
            except Exception:
                return r.status, raw
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise RuntimeError(f"OpenCode API {e.code}: {raw[:300] or e.reason}")


def err_text(val):
    if val is None:
        return ""
    out = _err_raw(val)
    if any(k in out for k in ("go-active", "FreeLimit", "Free usage limit")):
        return ("The free usage limit is used up right now — it resets on its own, "
                "usually within the hour. You can switch to the paid DeepSeek Flash (Go) "
                "model to keep going, or wait for the free reset.")
    return out


def _err_raw(val):
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        for k in ("message", "error", "detail", "reason", "name"):
            v = val.get(k)
            if isinstance(v, str) and v:
                return v
        try:
            return json.dumps(val, ensure_ascii=False)[:800]
        except Exception:
            return str(val)[:800]
    return str(val)[:800]


def content_text(content):
    parts = []
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append(c["text"])
    return "\n".join(parts)


def session_usage(url, pw, sid):
    """Current cumulative cost/tokens of an OpenCode session."""
    try:
        _, res = api(url, pw, "GET", f"/api/session/{sid}", timeout=10)
        d = (res or {}).get("data") if isinstance(res, dict) else None
        if not isinstance(d, dict):
            return None
        toks = d.get("tokens") if isinstance(d.get("tokens"), dict) else {}
        cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
        return {
            "cost": float(d.get("cost") or 0),
            "tokens": {
                "input": int(toks.get("input") or 0),
                "output": int(toks.get("output") or 0),
                "reasoning": int(toks.get("reasoning") or 0),
                "cache": {"read": int(cache.get("read") or 0),
                          "write": int(cache.get("write") or 0)},
            },
        }
    except Exception:
        return None


def usage_delta(before, after):
    """Usage added to the session by this command (non-negative delta)."""
    if not before or not after:
        return None
    bt, at = before.get("tokens") or {}, after.get("tokens") or {}
    bc, ac = bt.get("cache") or {}, at.get("cache") or {}
    delta = {
        "cost": round(max(0.0, float(after.get("cost") or 0) - float(before.get("cost") or 0)), 6),
        "tokens": {
            "input": max(0, int(at.get("input") or 0) - int(bt.get("input") or 0)),
            "output": max(0, int(at.get("output") or 0) - int(bt.get("output") or 0)),
            "reasoning": max(0, int(at.get("reasoning") or 0) - int(bt.get("reasoning") or 0)),
            "cache": {
                "read": max(0, int(ac.get("read") or 0) - int(bc.get("read") or 0)),
                "write": max(0, int(ac.get("write") or 0) - int(bc.get("write") or 0)),
            },
        },
    }
    toks = delta["tokens"]
    if (delta["cost"] <= 0 and not toks["input"] and not toks["output"]
            and not toks["reasoning"] and not toks["cache"]["read"] and not toks["cache"]["write"]):
        return None
    return delta


def main():
    try:
        cfg = json.loads(sys.stdin.read() or "{}")
    except Exception:
        emit({"t": "error", "error": "bad command config"})
        emit({"t": "done", "ok": False, "code": 1, "session": None})
        return
    action = str(cfg.get("action") or "command")
    name = str(cfg.get("name") or "")
    text = str(cfg.get("text") or "")
    session = str(cfg.get("session") or "").strip() or None
    model = str(cfg.get("model") or "").strip()
    provider, _, model_id = model.partition("/")
    model_ref = {"providerID": provider, "id": model_id} if provider and model_id else None

    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    try:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    except Exception:
        pass

    try:
        url, pw = service()
    except Exception as e:
        emit({"t": "error", "error": str(e)[:500]})
        emit({"t": "done", "ok": False, "code": 1, "session": session})
        return

    sid = session
    try:
        if not sid:
            if action == "compact":
                emit({"t": "error", "error": "Nothing to compact yet — start a chat first."})
                emit({"t": "done", "ok": False, "code": 1, "session": None})
                return
            body = {"title": "AI page", "location": {"directory": AI_WORKDIR}}
            if model_ref:
                body["model"] = model_ref
            _, res = api(url, pw, "POST", "/api/session", body)
            data = (res or {}).get("data") if isinstance(res, dict) else None
            sid = (data or {}).get("id") if isinstance(data, dict) else None
            if not sid:
                raise RuntimeError("Could not create an OpenCode session")
            emit({"t": "session", "id": sid})
        elif model_ref:
            # Best-effort: make the command run with the model selected in the UI.
            try:
                api(url, pw, "POST", f"/api/session/{sid}/model", {"model": model_ref}, timeout=10)
            except Exception:
                pass
    except Exception as e:
        emit({"t": "error", "error": err_text(str(e))[:500]})
        emit({"t": "done", "ok": False, "code": 1, "session": sid})
        return

    q = queue.Queue()
    sse_ok = threading.Event()

    def sse_reader():
        try:
            req = urllib.request.Request(url + "/api/event", headers={
                "Authorization": auth_header(pw),
                "Accept": "text/event-stream",
            })
            with urllib.request.urlopen(req, timeout=1800) as r:
                data_lines = []
                for raw in r:
                    if stop.is_set():
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                    elif line == "":
                        if not data_lines:
                            continue
                        payload = "\n".join(data_lines)
                        data_lines = []
                        try:
                            ev = json.loads(payload)
                        except Exception:
                            ev = None
                        if not isinstance(ev, dict):
                            continue
                        if ev.get("type") == "server.connected":
                            sse_ok.set()
                        else:
                            q.put(ev)
        except Exception as e:
            if not stop.is_set():
                q.put({"type": "_reader_error", "error": str(e)[:300]})
        finally:
            sse_ok.set()
            q.put({"type": "_reader_end"})

    threading.Thread(target=sse_reader, daemon=True).start()
    sse_ok.wait(8)

    # Give the reader a moment to deliver an early error (e.g. connection refused).
    try:
        first = q.get(timeout=0.05)
    except queue.Empty:
        first = None
    if isinstance(first, dict) and first.get("type") in ("_reader_error", "_reader_end"):
        emit({"t": "error", "error": "OpenCode event stream: " + str(first.get("error") or "connection closed")[:300]})
        emit({"t": "done", "ok": False, "code": 1, "session": sid})
        return

    def trigger():
        if action == "compact":
            api(url, pw, "POST", f"/api/session/{sid}/compact", {})
        else:
            api(url, pw, "POST", f"/api/session/{sid}/command", {"name": name, "text": text})

    if isinstance(first, dict):
        # put it back for the main loop (Queue has no unget)
        pending = [first]
    else:
        pending = []
    baseline = session_usage(url, pw, sid)
    try:
        trigger()
    except Exception as e:
        emit({"t": "error", "error": err_text(str(e))[:500]})
        emit({"t": "done", "ok": False, "code": 1, "session": sid})
        return

    texts = {}
    tool_names = {}
    ok = None
    last = time.time()

    def next_event(timeout=0.25):
        if pending:
            return pending.pop(0)
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    while not stop.is_set():
        ev = next_event(0.25)
        if ev is None:
            if time.time() - last > HARD_TIMEOUT:
                emit({"t": "error", "error": "Timed out waiting for OpenCode."})
                ok = False
                break
            continue
        last = time.time()
        et = ev.get("type")
        if et == "_reader_error":
            if not stop.is_set():
                emit({"t": "error", "error": "OpenCode event stream: " + err_text(ev.get("error"))[:300]})
                ok = False
                break
            continue
        if et == "_reader_end":
            if not stop.is_set():
                ok = False
            break
        data = ev.get("data")
        if not isinstance(data, dict):
            continue
        esid = data.get("sessionID")
        if esid and esid != sid:
            continue

        if et == "session.step.started":
            emit({"t": "step"})
        elif et == "session.text.started":
            am = str(data.get("assistantMessageID") or "m")
            k = f"{am}:{data.get('ordinal', 0)}"
            texts.setdefault(k, "")
        elif et == "session.text.delta":
            am = str(data.get("assistantMessageID") or "m")
            k = f"{am}:{data.get('ordinal', 0)}"
            texts[k] = texts.get(k, "") + str(data.get("delta") or "")
            emit({"t": "text", "id": k, "text": texts[k]})
        elif et == "session.text.ended":
            am = str(data.get("assistantMessageID") or "m")
            k = f"{am}:{data.get('ordinal', 0)}"
            txt = str(data.get("text") or texts.get(k) or "")
            texts[k] = txt
            emit({"t": "text", "id": k, "text": txt})
        elif et == "session.tool.input.started":
            tool_names[str(data.get("id") or "")] = str(data.get("name") or "tool")
        elif et == "session.tool.called":
            tid = str(data.get("id") or "tool")
            inp = data.get("input") if isinstance(data.get("input"), dict) else {}
            hint = ""
            for key in ("command", "filePath", "path", "pattern", "url", "query", "code"):
                if inp.get(key):
                    hint = str(inp[key])
                    break
            emit({"t": "tool", "id": tid, "tool": tool_names.get(tid, "tool"),
                  "status": "running", "title": "", "hint": hint[:400], "output": ""})
        elif et == "session.tool.success":
            tid = str(data.get("id") or "tool")
            out = content_text(data.get("content"))
            emit({"t": "tool", "id": tid, "tool": tool_names.get(tid, "tool"),
                  "status": "completed", "title": "", "hint": "", "output": out[-1500:]})
        elif et == "session.tool.failed":
            tid = str(data.get("id") or "tool")
            out = content_text(data.get("content")) or err_text(data.get("error"))
            emit({"t": "tool", "id": tid, "tool": tool_names.get(tid, "tool"),
                  "status": "error", "title": "", "hint": "", "output": out[-1500:]})
        elif et == "session.execution.succeeded":
            ok = True
            break
        elif et == "session.execution.failed":
            emit({"t": "error", "error": err_text(data.get("error")) or "OpenCode failed to run the command."})
            ok = False
            break
        elif et == "session.execution.interrupted":
            ok = False
            break
        elif et == "session.compaction.started":
            emit({"t": "step"})
        elif et == "session.compaction.delta":
            texts["compact"] = texts.get("compact", "") + str(data.get("text") or "")
            emit({"t": "text", "id": "compact", "text": texts["compact"]})
        elif et == "session.compaction.ended":
            txt = str(data.get("text") or texts.get("compact") or "")
            emit({"t": "text", "id": "compact", "text": txt})
            ok = True
            break
        elif et == "session.compaction.failed":
            emit({"t": "error", "error": err_text(data.get("error")) or "Compaction failed."})
            ok = False
            break

    def emit_usage_delta():
        delta = usage_delta(baseline, session_usage(url, pw, sid))
        if delta:
            emit({"t": "usage", **delta})

    if stop.is_set():
        try:
            api(url, pw, "POST", f"/api/session/{sid}/interrupt", timeout=5)
        except Exception:
            pass
        emit_usage_delta()
        emit({"t": "done", "ok": False, "code": -15, "session": sid})
        return
    emit_usage_delta()
    emit({"t": "done", "ok": bool(ok), "code": 0 if ok else 1, "session": sid})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # never leave the web stream hanging without a done
        emit({"t": "error", "error": str(exc)[:500]})
        emit({"t": "done", "ok": False, "code": 1, "session": None})
