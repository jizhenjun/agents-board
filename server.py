#!/usr/bin/env python3
"""Agents Board: local web dashboard for Claude Code agent sessions.

Serves a single-page HTML board plus a small JSON API:
  * lists local agent sessions (interactive + background) via `claude agents --json --all`
  * shows each agent's output by tailing its transcript (or job timeline)
  * lets the board spawn and talk to its own stream-json Claude agents
  * best-effort command injection into existing sessions that expose a local
    Claude Code messaging socket (token supplied by the operator)
"""
import base64
import glob
import hashlib
import hmac
import json
import mimetypes
import os
import pwd
import re
import secrets
import signal
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BOARD_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BOARD_DIR, "data")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)

CLAUDE_HOME = os.environ.get("AGENTS_BOARD_CLAUDE_HOME", os.path.expanduser("~/.claude"))
PROJECTS_DIR = os.path.join(CLAUDE_HOME, "projects")
SESSIONS_DIR = os.path.join(CLAUDE_HOME, "sessions")
JOBS_DIR = os.path.join(CLAUDE_HOME, "jobs")
ROSTER_PATH = os.path.join(CLAUDE_HOME, "daemon", "roster.json")

HOST = os.environ.get("AGENTS_BOARD_HOST", "0.0.0.0")
PORT = int(os.environ.get("AGENTS_BOARD_PORT", "8788"))


def _load_or_create_token():
    env_tok = os.environ.get("AGENTS_BOARD_TOKEN", "").strip()
    if env_tok:
        return env_tok
    path = os.path.join(DATA_DIR, "board_token.txt")
    try:
        with open(path, "r", encoding="utf-8") as f:
            tok = f.read().strip()
    except OSError:
        tok = ""
    if not tok:
        tok = secrets.token_urlsafe(24)
        with open(path, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
    return tok


BOARD_TOKEN = _load_or_create_token()
# Off by default: opt in explicitly to read each session's local messaging
# token from /proc/<pid>/environ so commands can be injected into its socket.
ALLOW_PROC_TOKENS = os.environ.get("AGENTS_BOARD_ALLOW_PROC_TOKENS", "") in (
    "1", "true", "yes", "on")

CLAUDE_BIN = shutil.which("claude") or \
    "/root/.nvm/versions/node/v22.23.4/bin/claude"
CLAUDE_OC_BIN = shutil.which("claude-oc") or (
    "/usr/local/bin/claude-oc"
    if os.access("/usr/local/bin/claude-oc", os.X_OK) else None)
# New board-managed agents always go through claude-oc (OpenCode Go models).
SPAWN_CLAUDE_BIN = os.environ.get("AGENTS_BOARD_SPAWN_BIN") or \
    CLAUDE_OC_BIN or CLAUDE_BIN

_STRIP_ENV_PREFIXES = ("CLAUDE_CODE_MESSAGING_",)
_STRIP_ENV_EXACT = {
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_CHILD_NOTES_DIR",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_STARTER_READS_FOLDER_SETTINGS",
}


def clean_env(extra=None):
    env = {}
    for k, v in os.environ.items():
        if k in _STRIP_ENV_EXACT:
            continue
        if any(k.startswith(p) for p in _STRIP_ENV_PREFIXES):
            continue
        env[k] = v
    if extra:
        env.update(extra)
    return env


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def read_json(path, default=None):
    try:
        with open(path, "r", errors="ignore") as f:
            return json.load(f)
    except Exception:
        return default


def load_tokens():
    tokens = read_json(os.path.join(DATA_DIR, "tokens.json"), {})
    if not isinstance(tokens, dict):
        return {}
    return {str(k): str(v) for k, v in tokens.items()}


# ---------------------------------------------------------------------------
# Transcript tail parsing
# ---------------------------------------------------------------------------
_TCACHE = {}
_TLOCK = threading.Lock()
_TCACHE_MAX = 96


def _content_summary(inp):
    if not isinstance(inp, dict):
        return str(inp)[:200]
    for key in ("command", "file_path", "path", "pattern", "description", "url"):
        if key in inp and inp[key]:
            s = str(inp[key])
            if key == "command":
                s = re.sub(r"\s+", " ", s)
            return s[:320]
    try:
        return json.dumps(inp, ensure_ascii=False)[:240]
    except Exception:
        return str(inp)[:240]


def _parse_records(lines, max_messages):
    msgs = []
    seen_ids = set()
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        typ = rec.get("type")
        if typ not in ("user", "assistant"):
            continue
        msg = rec.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        role = msg.get("role") or typ
        ts = rec.get("timestamp") or ""
        text_parts = []
        tools = []
        if isinstance(content, str):
            if content.strip():
                text_parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                bt = block.get("type")
                if bt == "text":
                    t = block.get("text") or ""
                    if t.strip():
                        text_parts.append(t)
                elif bt == "tool_use":
                    tools.append({
                        "name": block.get("name") or "tool",
                        "summary": _content_summary(block.get("input")),
                    })
                elif bt == "tool_result":
                    # tool outputs/errors are not user chat messages; do not
                    # surface them in the conversation view
                    continue
                elif bt == "image":
                    text_parts.append("[image]")
        text = "\n".join(text_parts).strip()
        if role == "user":
            stripped = text.lstrip()
            if stripped.startswith("[Request interrupted"):
                role = "interrupted"
                text = ("操作已中断 / 已撤回"
                        if "for tool use" in stripped
                        else "消息已中断 / 已撤回")
            elif stripped.startswith("<task-notification>") or \
                    stripped.startswith("<system-reminder>"):
                text = ""
        if not text and not tools:
            continue
        uid = rec.get("uuid") or msg.get("id")
        if uid:
            if uid in seen_ids:
                continue
            seen_ids.add(uid)
        model = msg.get("model") if typ == "assistant" else None
        msgs.append({
            "role": role,
            "ts": ts,
            "text": text[:6000],
            "tools": tools,
            "model": model,
            "uuid": uid,
        })
    if max_messages and len(msgs) > max_messages:
        msgs = msgs[-max_messages:]
    return msgs


def parse_transcript_tail(path, max_messages=120, max_bytes=1024 * 1024):
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_size, st.st_mtime_ns)
    with _TLOCK:
        cached = _TCACHE.get(path)
        if cached and cached[0] == key:
            msgs = cached[1]
            return msgs[-max_messages:] if max_messages else msgs
    start = max(0, st.st_size - max_bytes)
    try:
        with open(path, "rb") as f:
            if start:
                f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    msgs = _parse_records(
        (ln.decode("utf-8", "replace") for ln in lines), 400)
    with _TLOCK:
        _TCACHE[path] = (key, msgs)
        if len(_TCACHE) > _TCACHE_MAX:
            _TCACHE.pop(next(iter(_TCACHE)))
    return msgs[-max_messages:] if max_messages else msgs


_META_CACHE = {}
_META_LOCK = threading.Lock()


def clean_task_text(value, limit=240):
    s = str(value or "").strip()
    if not s:
        return ""
    if s.startswith("<task-notification>") or s.startswith("<system-reminder>"):
        return ""
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return s


def is_generic_agent_name(name):
    n = str(name or "").strip().lower()
    return bool(re.match(r"^claude(?:[-_][0-9a-z]+)?$", n))


def parse_transcript_meta(path):
    """Read human-readable aiTitle / last-prompt metadata from a transcript."""
    if not path:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    key = (st.st_size, st.st_mtime_ns)
    with _META_LOCK:
        cached = _META_CACHE.get(path)
        if cached and cached[0] == key:
            return cached[1]
    start = max(0, st.st_size - 1024 * 1024)
    title = ""
    last_prompt = ""
    try:
        with open(path, "rb") as f:
            if start:
                f.seek(start)
            data = f.read()
        lines = data.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        for ln in lines:
            if b"ai-title" not in ln and b"last-prompt" not in ln and \
                    b"custom-title" not in ln and b"customTitle" not in ln:
                continue
            try:
                rec = json.loads(ln.decode("utf-8", "replace"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            t = rec.get("type")
            if t == "ai-title" and rec.get("aiTitle"):
                title = str(rec["aiTitle"])
            elif t == "custom-title" and rec.get("customTitle"):
                title = str(rec["customTitle"])
            elif t == "last-prompt" and rec.get("lastPrompt"):
                last_prompt = str(rec["lastPrompt"])
            elif rec.get("customTitle"):
                title = str(rec["customTitle"])
    except OSError:
        pass
    meta = {"title": clean_task_text(title, 140),
            "lastPrompt": clean_task_text(last_prompt, 300)}
    with _META_LOCK:
        _META_CACHE[path] = (key, meta)
        if len(_META_CACHE) > 128:
            _META_CACHE.pop(next(iter(_META_CACHE)))
    return meta


def find_transcript(session_id, cwd=None, job_state=None):
    if not session_id:
        return None
    cands = []
    if isinstance(job_state, dict) and job_state.get("linkScanPath"):
        cands.append(job_state["linkScanPath"])
    if cwd:
        enc = cwd.replace("/", "-") or "-"
        cands.append(os.path.join(PROJECTS_DIR, enc, session_id + ".jsonl"))
    cands.extend(glob.glob(os.path.join(PROJECTS_DIR, "*", session_id + ".jsonl")))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def last_snippet(msgs):
    """Return the last actually displayed chat message (user/assistant text).
    Tool-only rows, thinking, task notifications and metadata are excluded."""
    for m in reversed(msgs or []):
        if m.get("role") not in ("user", "assistant"):
            continue
        text = (m.get("text") or "").strip()
        if not text:
            continue
        one = re.sub(r"\s+", " ", text)
        return one[:220], m.get("ts") or ""
    return "", ""


# ---------------------------------------------------------------------------
# Existing session discovery
# ---------------------------------------------------------------------------
def query_claude_agents():
    try:
        p = subprocess.run(
            [CLAUDE_BIN, "agents", "--json", "--all"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=8, env=clean_env())
        data = json.loads(p.stdout or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def load_session_registry():
    by_pid = {}
    by_sid = []
    for path in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        d = read_json(path)
        if not isinstance(d, dict):
            continue
        pid = d.get("pid")
        if pid is not None:
            d["_path"] = path
            by_pid[str(pid)] = d
        by_sid.append(d)
    return by_pid, by_sid


def load_job(job_id):
    if not job_id:
        return None, []
    base = os.path.join(JOBS_DIR, str(job_id))
    state = read_json(os.path.join(base, "state.json"), None)
    timeline = []
    tl = os.path.join(base, "timeline.jsonl")
    if os.path.isfile(tl):
        try:
            with open(tl, "rb") as f:
                f.seek(max(0, os.path.getsize(tl) - 128 * 1024))
                raw = f.read().splitlines()
            for ln in raw[-80:]:
                try:
                    j = json.loads(ln)
                    if isinstance(j, dict):
                        timeline.append({
                            "at": j.get("at") or "",
                            "state": j.get("state") or "",
                            "detail": (j.get("detail") or "")[:300],
                        })
                except Exception:
                    pass
        except OSError:
            pass
    return state, timeline


_TOKEN_DIAG = {}


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def resolve_session_socket(agent, sessions_by_pid, sessions_by_sid):
    """Return (socket_path, pid, session_json) for a live agent session."""
    pid = agent.get("pid")
    if pid and str(pid) in sessions_by_pid:
        s = sessions_by_pid[str(pid)]
        if pid_alive(pid) and s.get("messagingSocketPath"):
            return s.get("messagingSocketPath"), int(pid), s
    sid = agent.get("sessionId")
    if sid:
        for s in sessions_by_sid:
            if s.get("sessionId") == sid and s.get("messagingSocketPath") and \
                    pid_alive(s.get("pid")):
                return s["messagingSocketPath"], int(s["pid"]), s
    return None, None, None


_ALLOW_SESSION_KEYS = ALLOW_PROC_TOKENS or os.environ.get(
    "AGENTS_BOARD_ALLOW_SESSION_KEYS", "") in ("1", "true", "yes", "on")


def find_session_key_token(pid, session_json=None):
    """Read the per-session messaging auth key published by Claude Code.

    File layout: ~/.claude/sessions/<pid>.<hash>.key containing
    {"peerToken": "...", "procStart": "...", "pidDomain": "..."}.
    """
    if not _ALLOW_SESSION_KEYS or not pid:
        return None
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return None
    if session_json is None:
        session_json = read_json(
            os.path.join(SESSIONS_DIR, "%d.json" % pid), None)
    files = glob.glob(os.path.join(SESSIONS_DIR, "%d.*.key" % pid))
    if not files:
        return None
    try:
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    except OSError:
        pass
    want_proc = str((session_json or {}).get("procStart") or "")
    want_domain = str((session_json or {}).get("pidDomain") or "")
    fallback = None
    for path in files:
        d = read_json(path, None)
        if not isinstance(d, dict):
            continue
        tok = d.get("peerToken")
        if not tok:
            continue
        if fallback is None:
            fallback = str(tok)
        got_proc = str(d.get("procStart") or "")
        got_domain = str(d.get("pidDomain") or "")
        if want_proc and got_proc and got_proc != want_proc:
            continue
        if want_domain and got_domain and got_domain != want_domain:
            continue
        return str(tok)
    return fallback


def resolve_token(agent, pid=None, session_json=None):
    tokens = load_tokens()
    global _TOKEN_DIAG
    keys = []
    if agent.get("key"):
        keys.append(agent["key"])
    if agent.get("id"):
        keys.append(str(agent["id"]))
    if agent.get("sessionId"):
        keys.append(str(agent["sessionId"]))
    if pid:
        keys.append(str(pid))
    for k in keys:
        if k in tokens and tokens[k]:
            return tokens[k], "tokens.json"
    key_tok = find_session_key_token(pid, session_json)
    if key_tok:
        return key_tok, "session-key"
    if ALLOW_PROC_TOKENS and pid:
        diag = ""
        try:
            with open("/proc/%d/environ" % int(pid), "rb") as f:
                data = f.read()
            items = data.split(b"\0")
            for item in items:
                if item.startswith(b"CLAUDE_CODE_MESSAGING_TOKEN="):
                    return item.split(b"=", 1)[1].decode(
                        "utf-8", "replace"), "proc-environ"
            names = sorted(it.split(b"=", 1)[0].decode("utf-8", "replace")
                           for it in items
                           if it and it.startswith((b"CLAUDE", b"ANTHROPIC")))
            diag = "no messaging token; env names: " + ",".join(names)[:400]
        except Exception as exc:
            diag = "read error: %s" % exc
        _tok_diag = _TOKEN_DIAG.get(pid)
        if _tok_diag != diag:
            _TOKEN_DIAG[pid] = diag
            sys.stderr.write("[token-diag] pid=%s %s\n" % (pid, diag))
    return None, None


def parse_epoch_ms(v):
    if v is None:
        return None
    try:
        v = float(v)
        if v > 1e12:
            v = v / 1000.0
        return v
    except Exception:
        return None


def parse_iso_ms(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def build_existing_agents():
    raw = query_claude_agents()
    sessions_by_pid, sessions_by_sid = load_session_registry()
    roster = read_json(ROSTER_PATH, {}) or {}
    workers = roster.get("workers") or {}

    agents = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind") or "interactive"
        sid = item.get("sessionId")
        cwd = item.get("cwd") or "/"
        if kind == "background":
            jid = item.get("id") or ""
            state = item.get("state") or item.get("status") or "unknown"
            job, timeline = load_job(jid)
            detail = ""
            if isinstance(job, dict):
                detail = job.get("detail") or ""
            if not detail and timeline:
                detail = timeline[-1].get("detail") or ""
            name = item.get("name") or (job or {}).get("name") or jid
            tpath = find_transcript(sid, cwd, job)
            msgs = parse_transcript_tail(tpath) if tpath else []
            snip, sts = last_snippet(msgs)
            meta = parse_transcript_meta(tpath) if tpath else {}
            task_prompt = meta.get("lastPrompt") or ""
            task_title = meta.get("title") or name
            started = parse_epoch_ms(item.get("startedAt")) or \
                parse_iso_ms((job or {}).get("createdAt"))
            # a live worker (daemon-managed) may still exist for this job
            worker = None
            for wk, wv in workers.items():
                if isinstance(wv, dict):
                    disp = wv.get("dispatch") or {}
                    if wk == jid or disp.get("short") == jid or \
                            wv.get("sessionId") == sid:
                        worker = wv
                        break
            wp = None
            if isinstance(worker, dict):
                wp = worker.get("replPid") or worker.get("pid")
            probe_agent = {"key": "bg:" + jid, "id": jid, "sessionId": sid,
                           "pid": wp}
            sock, spid, sjson = resolve_session_socket(
                probe_agent, sessions_by_pid, sessions_by_sid)
            token, token_src = resolve_token(probe_agent, spid, sjson)
            can_send = bool(sock and token)
            hint = None
            if not can_send:
                if not sock:
                    hint = ("后台 session 当前没有存活的 daemon 工作进程，"
                            "无法通过 messaging socket 发送命令")
                else:
                    hint = ("已找到 session 的 messaging socket，但缺少 token："
                            "可在 data/tokens.json 配置，或以 "
                            "AGENTS_BOARD_ALLOW_PROC_TOKENS=1 启动 board")
            msg_model = None
            for m in reversed(msgs):
                if m.get("model"):
                    msg_model = m["model"]
                    break
            agents.append({
                "key": "bg:" + jid,
                "kind": "background",
                "id": jid,
                "pid": spid,
                "name": name,
                "taskTitle": task_title,
                "taskPrompt": task_prompt,
                "status": state,
                "detail": detail,
                "sessionId": sid,
                "cwd": cwd,
                "model": msg_model,
                "version": (job or {}).get("cliVersion"),
                "startedAt": started,
                "lastActivity": parse_iso_ms(sts) if sts else "",
                "lastSnippet": snip,
                "lastTs": sts,
                "tokens": (job or {}).get("tokens"),
                "transcript": tpath,
                "timeline": timeline[-8:],
                "socketPath": sock,
                "canSend": can_send,
                "sendMode": "messaging-uds" if can_send else None,
                "sendHint": hint,
            })
        else:
            pid = item.get("pid")
            s = sessions_by_pid.get(str(pid)) or {}
            name = item.get("name") or s.get("name") or f"claude-{pid}"
            status = item.get("status") or s.get("status") or "unknown"
            waiting_for = item.get("waitingFor") or s.get("waitingFor")
            detail = ("waiting for " + waiting_for) if waiting_for else ""
            tpath = find_transcript(sid, cwd)
            msgs = parse_transcript_tail(tpath) if tpath else []
            snip, sts = last_snippet(msgs)
            meta = parse_transcript_meta(tpath) if tpath else {}
            task_prompt = meta.get("lastPrompt") or ""
            if meta.get("title"):
                task_title = meta["title"]
            elif name and not is_generic_agent_name(name):
                task_title = name
            elif task_prompt:
                task_title = task_prompt[:90].strip()
            else:
                task_title = ""
            last_act = parse_iso_ms(sts) if sts else ""
            probe_agent = {"key": "pid:" + str(pid), "pid": pid,
                           "sessionId": sid}
            sock, spid, sjson = resolve_session_socket(
                probe_agent, sessions_by_pid, sessions_by_sid)
            token, token_src = resolve_token(probe_agent, spid or pid, sjson)
            can_send = bool(sock and token)
            hint = None
            if not can_send:
                if not sock:
                    hint = "该交互式 session 没有可用的 messaging socket"
                else:
                    hint = ("该 session 有本地 messaging socket，但缺少 token："
                            "可在 data/tokens.json 配置，或以 "
                            "AGENTS_BOARD_ALLOW_PROC_TOKENS=1 启动 board")
            msg_model = None
            for m in reversed(msgs):
                if m.get("model"):
                    msg_model = m["model"]
                    break
            agents.append({
                "key": "pid:" + str(pid),
                "kind": "interactive",
                "id": None,
                "pid": pid,
                "name": name,
                "taskTitle": task_title,
                "taskPrompt": task_prompt,
                "status": status,
                "detail": detail,
                "sessionId": sid,
                "cwd": cwd,
                "model": msg_model,
                "version": s.get("version"),
                "startedAt": parse_epoch_ms(item.get("startedAt")),
                "lastActivity": last_act,
                "lastSnippet": snip,
                "lastTs": sts,
                "transcript": tpath,
                "timeline": [],
                "socketPath": sock,
                "canSend": can_send,
                "sendMode": "messaging-uds" if can_send else None,
                "sendHint": hint,
            })
    return agents


# ---------------------------------------------------------------------------
# Board-managed stream-json agents
# ---------------------------------------------------------------------------
_MANAGED = {}
_MANAGED_LOCK = threading.Lock()
_MANAGED_ORDER = []
MANAGED_DIR = os.path.join(DATA_DIR, "managed")
os.makedirs(MANAGED_DIR, exist_ok=True)


class ManagedAgent:
    def __init__(self, name, cwd, model, permission_mode, prompt):
        self.ident = "m" + uuid.uuid4().hex[:7]
        self.name = name or self.ident
        self.cwd = cwd
        self.model = model or ""
        self.permission_mode = permission_mode or "auto"
        self.session_id = None
        self.proc = None
        self.status = "starting"
        self.created_at = time.time()
        self.last_activity = time.time()
        self.messages = []
        self.msg_by_id = {}
        self.last_result = None
        self.error = ""
        self.stderr_tail = []
        self.write_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._interrupting = False
        self.pending_permissions = {}
        self.log_path = os.path.join(MANAGED_DIR, self.ident + ".jsonl")
        self.log_fp = open(self.log_path, "a", encoding="utf-8")
        self.prompt = prompt

    @property
    def key(self):
        return "managed:" + self.ident

    def append_msg(self, msg):
        mid = msg.get("id")
        ts = now_iso()
        if mid and mid in self.msg_by_id:
            old = self.msg_by_id[mid]
            if msg.get("text") and msg["text"] != old.get("text"):
                old["text"] = msg["text"]
            if msg.get("tools"):
                old["tools"] = msg["tools"]
            old["ts"] = old.get("ts") or ts
            self.last_activity = time.time()
            return
        rec = {"role": msg.get("role", "assistant"), "ts": ts,
               "text": (msg.get("text") or "")[:6000],
               "tools": msg.get("tools") or [], "model": msg.get("model"),
               "uuid": mid or uuid.uuid4().hex}
        if msg.get("attachments"):
            rec["attachments"] = msg["attachments"]
        self.messages.append(rec)
        if mid:
            self.msg_by_id[mid] = rec
        if len(self.messages) > 2000:
            self.messages = self.messages[-1500:]
        self.last_activity = time.time()
        try:
            self.log_fp.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self.log_fp.flush()
        except Exception:
            pass

    def start(self):
        cmd = [SPAWN_CLAUDE_BIN, "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--permission-mode", self.permission_mode,
               "--permission-prompt-tool", "stdio"]
        if self.model:
            cmd += ["--model", self.model]
        env = clean_env({"TERM": "dumb"})
        self.proc = subprocess.Popen(
            cmd, cwd=self.cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env=env)
        try:
            init_req = {
                "type": "control_request",
                "request_id": "board-init-" + uuid.uuid4().hex[:12],
                "request": {"subtype": "initialize"},
            }
            with self.write_lock:
                self.proc.stdin.write(json.dumps(init_req) + "\n")
                self.proc.stdin.flush()
        except Exception:
            pass
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        if self.prompt:
            ok, err = self.send(self.prompt)
            if not ok:
                self.error = err

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                line = line.rstrip("\n")
                if line:
                    self.stderr_tail.append(line[:400])
                    self.stderr_tail = self.stderr_tail[-20:]
        except Exception:
            pass

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                self._handle_event(ev)
        except Exception as exc:
            self.error = "stdout reader: %s" % exc
        finally:
            rc = self.proc.poll()
            if rc is None:
                rc = self.proc.wait()
            if self.stop_event.is_set():
                self.status = "stopped"
            else:
                self.status = "exited" if rc == 0 else "error"
                if rc != 0 and not self.error:
                    self.error = "claude exited with code %s" % rc
                if self.status == "error" and self.stderr_tail:
                    self.error = " | ".join(self.stderr_tail[-3:])[:500]
            self.last_activity = time.time()

    def _handle_event(self, ev):
        typ = ev.get("type")
        if typ == "control_request":
            req = ev.get("request") or {}
            if isinstance(req, dict) and req.get("subtype") == "can_use_tool":
                rid = str(ev.get("request_id") or "")
                tool = str(req.get("tool_name") or req.get("toolName") or "tool")
                inp = req.get("input") if isinstance(req.get("input"), dict) else {}
                self.pending_permissions[rid] = {
                    "request_id": rid,
                    "tool_name": tool,
                    "input": inp,
                    "input_summary": _content_summary(inp),
                    "suggestions": req.get("permission_suggestions") or [],
                }
                self.status = "waiting"
                self.last_activity = time.time()
            return
        if typ == "system" and ev.get("subtype") == "init":
            self.session_id = ev.get("session_id")
            if ev.get("model"):
                self.model = ev["model"]
            if self.status == "starting":
                self.status = "idle"
            self.last_activity = time.time()
        elif typ == "assistant":
            msg = ev.get("message") or {}
            content = msg.get("content")
            text_parts = []
            tools = []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    bt = block.get("type")
                    if bt == "text":
                        t = block.get("text") or ""
                        if t.strip():
                            text_parts.append(t)
                    elif bt == "tool_use":
                        tools.append({
                            "name": block.get("name") or "tool",
                            "summary": _content_summary(block.get("input")),
                        })
            elif isinstance(content, str) and content.strip():
                text_parts.append(content)
            if text_parts or tools:
                self.append_msg({
                    "role": "assistant",
                    "text": "\n".join(text_parts).strip(),
                    "tools": tools,
                    "model": msg.get("model"),
                    "id": msg.get("id") or ev.get("uuid"),
                })
        elif typ == "result":
            self.pending_permissions.clear()
            was_interrupted = self._interrupting and (
                bool(ev.get("is_error")) or
                str(ev.get("subtype") or "") == "error_during_execution")
            self._interrupting = False
            self.last_result = {
                "subtype": "interrupted" if was_interrupted else ev.get("subtype"),
                "is_error": False if was_interrupted else bool(ev.get("is_error")),
                "interrupted": was_interrupted,
                "duration_ms": ev.get("duration_ms"),
                "total_cost_usd": ev.get("total_cost_usd"),
                "num_turns": ev.get("num_turns"),
                "result": (ev.get("result") or "")[:1000],
                "session_id": ev.get("session_id") or self.session_id,
            }
            if ev.get("session_id"):
                self.session_id = ev["session_id"]
            if was_interrupted:
                self.status = "idle"
                self.error = ""
                self.last_activity = time.time()
                return
            result_text = ev.get("result") or ""
            if result_text and (not self.messages or
                                result_text.strip() !=
                                (self.messages[-1].get("text") or "").strip()):
                self.append_msg({
                    "role": "assistant",
                    "text": result_text,
                    "tools": [],
                    "model": self.model,
                    "id": (ev.get("session_id") or "") + ":result:" +
                          str(ev.get("num_turns")),
                })
            if ev.get("is_error"):
                self.status = "error"
                self.error = (result_text or "turn failed")[:400]
            else:
                self.status = "idle"
                self.error = ""
            self.last_activity = time.time()

    def send(self, text, attachments=None):
        if not self.proc or self.proc.poll() is not None:
            return False, "进程已退出"
        text = str(text or "").strip()
        atts = normalize_attachments(attachments)
        lines = []
        if text:
            lines.append(text)
        for att in atts:
            lines.append("[附件] %s: %s" % (att["name"], att["path"]))
        display_text = "\n".join(lines)
        blocks = []
        if display_text:
            blocks.append({"type": "text", "text": display_text})
        for att in atts:
            if att.get("isImage") and att.get("mime") in (
                    "image/png", "image/jpeg", "image/gif", "image/webp"):
                try:
                    with open(att["path"], "rb") as f:
                        raw = f.read()
                    blocks.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": att["mime"],
                            "data": base64.b64encode(raw).decode("ascii"),
                        },
                    })
                except OSError as exc:
                    return False, "读取图片附件失败: %s" % exc
        if not blocks:
            return False, "empty text"
        payload = {"type": "user",
                   "message": {"role": "user", "content": blocks}}
        with self.write_lock:
            try:
                self.proc.stdin.write(json.dumps(payload) + "\n")
                self.proc.stdin.flush()
            except Exception as exc:
                return False, "写入失败: %s" % exc
        rec = {"role": "user", "text": display_text, "tools": [],
               "id": "user:" + uuid.uuid4().hex}
        if atts:
            rec["attachments"] = atts
        self.append_msg(rec)
        self.status = "busy"
        self._interrupting = False
        self.last_activity = time.time()
        return True, None

    def interrupt(self):
        if not self.proc or self.proc.poll() is not None:
            return False, "进程已退出"
        req = {
            "type": "control_request",
            "request_id": "board-int-" + uuid.uuid4().hex[:12],
            "request": {"subtype": "interrupt"},
        }
        with self.write_lock:
            try:
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()
            except Exception as exc:
                return False, "写入中断请求失败: %s" % exc
        self._interrupting = True
        return True, None

    def public_permissions(self):
        out = []
        for p in self.pending_permissions.values():
            try:
                input_text = json.dumps(p.get("input") or {}, ensure_ascii=False)
            except Exception:
                input_text = str(p.get("input"))
            if len(input_text) > 2500:
                input_text = input_text[:2500] + "…"
            out.append({
                "request_id": p.get("request_id"),
                "tool_name": p.get("tool_name"),
                "input_summary": p.get("input_summary"),
                "input_text": input_text,
            })
        return out

    def respond_permission(self, request_id, behavior, message=""):
        if not self.proc or self.proc.poll() is not None:
            return False, "进程已退出"
        info = self.pending_permissions.get(str(request_id))
        if info is None:
            return False, "授权请求不存在或已处理"
        behavior = "allow" if behavior == "allow" else "deny"
        resp = {"behavior": behavior}
        if behavior == "allow":
            resp["updatedInput"] = info.get("input") or {}
        else:
            resp["message"] = message or \
                "The user denied this action from Agents Board."
        payload = {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "request_id": str(request_id),
                "response": resp,
            },
        }
        with self.write_lock:
            try:
                self.proc.stdin.write(json.dumps(payload) + "\n")
                self.proc.stdin.flush()
            except Exception as exc:
                return False, "写入授权结果失败: %s" % exc
        self.pending_permissions.pop(str(request_id), None)
        if not self.pending_permissions:
            self.status = "busy"
        self.last_activity = time.time()
        return True, None

    def stop(self):
        self.stop_event.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.status = "stopped"
        self.last_activity = time.time()

    def as_record(self):
        alive = bool(self.proc and self.proc.poll() is None)
        snip, sts = last_snippet(self.messages)
        task_prompt = ""
        for m in reversed(self.messages):
            if m.get("role") == "user" and (m.get("text") or "").strip():
                task_prompt = clean_task_text(m.get("text"), 300)
                break
        task_title = self.name or (task_prompt[:80] if task_prompt else "")
        can_send = alive and self.status not in ("stopped", "exited", "error")
        return {
            "key": self.key,
            "kind": "managed",
            "id": self.ident,
            "pid": self.proc.pid if self.proc else None,
            "name": self.name,
            "taskTitle": task_title,
            "taskPrompt": task_prompt,
            "status": self.status,
            "detail": self.error or "",
            "sessionId": self.session_id,
            "cwd": self.cwd,
            "model": self.model or None,
            "version": "stream-json",
            "startedAt": self.created_at,
            "lastActivity": parse_iso_ms(sts) if sts else "",
            "lastSnippet": snip,
            "lastTs": sts,
            "transcript": None,
            "timeline": [],
            "permissionMode": self.permission_mode,
            "pendingPermissions": self.public_permissions(),
            "lastResult": self.last_result,
            "alive": alive,
            "canSend": can_send,
            "sendMode": "stream-json" if can_send else None,
            "sendHint": None if can_send else "该 board agent 已停止",
        }


def spawn_managed(spec):
    name = (spec.get("name") or "").strip()[:80] or "board-agent"
    cwd = (spec.get("cwd") or os.path.expanduser("~")).strip()
    if not os.path.isdir(cwd):
        return None, "cwd 不存在: " + cwd
    model = (spec.get("model") or "").strip()
    pm = (spec.get("permissionMode") or "auto").strip()
    if pm not in ("acceptEdits", "auto", "manual", "dontAsk", "plan"):
        pm = "auto"
    prompt = (spec.get("prompt") or "").strip()
    ag = ManagedAgent(name, cwd, model, pm, prompt)
    try:
        ag.start()
    except Exception as exc:
        return None, "启动失败: %s" % exc
    with _MANAGED_LOCK:
        _MANAGED[ag.key] = ag
        _MANAGED_ORDER.append(ag.key)
    return ag, None


def save_upload_bytes(display_name, mime, data):
    raw_name = str(display_name or "").replace("\\", "/")
    display_name = os.path.basename(raw_name).strip() or "upload.bin"
    display_name = display_name[:180]
    mime = str(mime or "").split(";")[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        mime = mimetypes.guess_type(display_name)[0] or \
            mime or "application/octet-stream"
    ext = os.path.splitext(display_name)[1].lower()
    if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
        ext = mimetypes.guess_extension(mime) or ".bin"
        if ext == ".jpe":
            ext = ".jpg"
    stored = "%d_%s%s" % (int(time.time() * 1000),
                          secrets.token_hex(6), ext)
    fp = os.path.join(UPLOADS_DIR, stored)
    try:
        with open(fp, "wb") as f:
            f.write(data)
        ug = _board_uid_gid()
        if ug:
            try:
                os.chown(fp, ug[0], ug[1])
                os.chmod(fp, 0o644)
            except OSError:
                pass
    except OSError as exc:
        return {"ok": False, "error": "save failed: %s" % exc}
    return {
        "ok": True,
        "name": display_name,
        "path": fp,
        "url": "/uploads/" + stored,
        "size": len(data),
        "mime": mime,
        "isImage": mime.startswith("image/"),
    }


def normalize_attachments(raw):
    """Validate attachment descriptors; only files inside UPLOADS_DIR allowed.
    Supports preview-channel uploads referenced by upload_id."""
    out = []
    if not isinstance(raw, list):
        return out
    base = os.path.realpath(UPLOADS_DIR)
    for item in raw[:12]:
        if not isinstance(item, dict):
            continue
        p = str(item.get("path") or "").strip()
        rp = ""
        up_id = str(item.get("upload_id") or "")
        if up_id:
            with _PREVIEW_UPLOADS_LOCK:
                done = _PREVIEW_UPLOAD_DONE.get(up_id)
            if done and done.get("ok") and os.path.isfile(done.get("path") or ""):
                rp = os.path.realpath(done["path"])
            elif not p:
                continue
        if not rp and p:
            rp = os.path.realpath(p)
        if not rp or not rp.startswith(base + os.sep) or not os.path.isfile(rp):
            continue
        name = os.path.basename(str(item.get("name") or "").strip()) or \
            os.path.basename(rp)
        mime = str(item.get("mime") or "").split(";")[0].strip().lower()
        if not mime:
            mime = mimetypes.guess_type(name)[0] or \
                mimetypes.guess_type(rp)[0] or "application/octet-stream"
        out.append({
            "name": name[:200],
            "path": rp,
            "mime": mime,
            "size": os.path.getsize(rp),
            "isImage": mime.startswith("image/"),
            "url": "/uploads/" + os.path.basename(rp),
        })
    return out


def count_raw_attachments(raw):
    if not isinstance(raw, list):
        return 0
    return sum(1 for x in raw if isinstance(x, dict))


def compose_text_with_attachments(text, attachments=None):
    text = str(text or "").strip()
    atts = normalize_attachments(attachments)
    lines = []
    if text:
        lines.append(text)
    for att in atts:
        lines.append("[附件] %s: %s" % (att["name"], att["path"]))
    return "\n".join(lines), atts


def send_existing_messaging(agent, text, attachments=None):
    sock_path = agent.get("socketPath")
    if not sock_path:
        return False, "该 session 没有可用的 messaging socket"
    if not os.path.exists(sock_path):
        return False, "messaging socket 不存在（session 可能已结束）"
    pid = agent.get("pid")
    token, src = resolve_token(agent, pid)
    if not token:
        return False, ("缺少该 session 的 messaging token：可在 "
                       "agents-board/data/tokens.json 里配置 "
                       "{\"<pid 或 sessionId>\": \"<token>\"}，"
                       "或以 AGENTS_BOARD_ALLOW_PROC_TOKENS=1 启动 server")
    text, _atts = compose_text_with_attachments(text, attachments)
    if not text:
        return False, "empty text"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(6)
    try:
        s.connect(sock_path)
        auth = json.dumps({"type": "auth", "token": token})
        msg = json.dumps({"type": "user",
                          "message": {"role": "user", "content": text}})
        s.sendall((auth + "\n").encode("utf-8"))
        time.sleep(0.2)
        s.sendall((msg + "\n").encode("utf-8"))
        time.sleep(0.1)
        return True, None
    except Exception as exc:
        return False, "发送失败: %s" % exc
    finally:
        try:
            s.close()
        except Exception:
            pass


def _proc_env_map(pid):
    try:
        with open("/proc/%d/environ" % int(pid), "rb") as f:
            raw = f.read()
    except Exception:
        return None
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    return env


def is_claude_oc_agent(agent):
    """Whether an agent was launched via claude-oc (OpenCode Go provider)."""
    if agent.get("kind") == "managed":
        return True
    pid = agent.get("pid")
    if pid and pid_alive(pid):
        env = _proc_env_map(pid)
        if env is not None:
            base = env.get("ANTHROPIC_BASE_URL", "")
            headers = env.get("ANTHROPIC_CUSTOM_HEADERS", "")
            if "opencode.ai" in base or "x-opencode-session" in headers:
                return True
            if base or headers or env.get("ANTHROPIC_API_KEY"):
                return False
            # fall through to model-based fallback if no provider markers
    model = str(agent.get("model") or "").strip().lower()
    if model and not model.startswith("claude"):
        return True
    return False


def interrupt_agent(key):
    key = str(key or "")
    if key.startswith("managed:"):
        ag = find_managed(key)
        if ag is None:
            return False, "managed agent not found"
        return ag.interrupt()
    return False, ("现有交互式/后台 session 的 messaging socket 只支持投递消息，"
                   "无法发送中断请求；请对它点击「关闭 Agent」，或在终端按 Esc 中断")


def respond_permission_agent(key, request_id, behavior, message=""):
    key = str(key or "")
    if not key.startswith("managed:"):
        return False, "只有看板创建的 managed agent 支持前端授权"
    ag = find_managed(key)
    if ag is None:
        return False, "managed agent not found"
    return ag.respond_permission(request_id, behavior, message)


def find_managed(key):
    with _MANAGED_LOCK:
        return _MANAGED.get(key)


def close_agent(key):
    """Stop/close an agent: managed agents, live interactive sessions,
    or background jobs (stop live worker / remove exited job record)."""
    key = str(key or "")
    if key.startswith("managed:"):
        ag = find_managed(key)
        if ag is None:
            return False, "managed agent not found"
        ag.stop()
        return True, None
    agent = next((a for a in all_agents() if a.get("key") == key), None)
    if agent is None:
        return False, "agent not found"
    kind = agent.get("kind")
    if kind == "interactive":
        pid = agent.get("pid")
        if not pid:
            return False, "没有 pid，无法关闭"
        if not pid_alive(pid):
            return False, "进程已不存在"
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception as exc:
            return False, "发送 SIGTERM 失败: %s" % exc
        return True, None
    if kind == "background":
        jid = agent.get("id") or ""
        if not jid:
            return False, "缺少后台任务 id"
        if agent.get("pid"):
            cmd = [CLAUDE_BIN, "stop", jid]
        elif str(agent.get("status") or "").lower() in (
                "done", "blocked", "error", "failed", "exited", "stopped"):
            cmd = [CLAUDE_BIN, "rm", jid]
        else:
            return False, "后台任务没有存活进程，无法关闭"
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, timeout=10,
                               env=clean_env())
        except Exception as exc:
            return False, "执行 %s 失败: %s" % (" ".join(cmd), exc)
        if p.returncode != 0:
            msg = (p.stderr or p.stdout or "").strip()[:300]
            return False, "关闭失败: %s" % (msg or ("rc=%d" % p.returncode))
        return True, None
    return False, "不支持的 agent 类型"


def all_agents():
    agents = build_existing_agents()
    with _MANAGED_LOCK:
        managed = [_MANAGED[k].as_record() for k in _MANAGED_ORDER
                   if k in _MANAGED]
    agents = managed + agents
    # only expose claude-oc (OpenCode Go) agents on the board
    agents = [a for a in agents if is_claude_oc_agent(a)]
    # sort: active first, then recent activity
    order = {"busy": 0, "working": 0, "starting": 1, "waiting": 2,
             "blocked": 3, "idle": 4, "done": 5, "exited": 6,
             "stopped": 6, "error": 7}

    def sort_key(a):
        la = a.get("lastActivity") or a.get("lastTs") or 0
        if isinstance(la, str):
            la = parse_iso_ms(la) or 0
        return (order.get(a.get("status"), 8), -(la or 0))
    agents.sort(key=sort_key)
    for a in agents:
        a["btwId"] = btw_hash(a.get("key") or "")
    return agents


def agent_output(agent, limit=80):
    limit = max(1, min(int(limit or 80), 400))
    if agent.get("kind") == "managed":
        ag = find_managed(agent["key"])
        if ag:
            return {"messages": ag.messages[-limit:],
                    "timeline": [],
                    "state": {"state": ag.status,
                              "detail": ag.error,
                              "lastResult": ag.last_result,
                              "stderr": ag.stderr_tail[-5:]}}
        return {"messages": [], "timeline": [], "state": {}}
    tpath = agent.get("transcript")
    msgs = parse_transcript_tail(tpath, max_messages=limit, max_bytes=2 * 1024 * 1024) \
        if tpath else []
    job = None
    if agent.get("kind") == "background" and agent.get("id"):
        job, tl = load_job(agent["id"])
        timeline = tl[-30:]
    else:
        timeline = agent.get("timeline") or []
    return {"messages": msgs, "timeline": timeline,
            "state": job if isinstance(job, dict) else {}}


# ---------------------------------------------------------------------------
# /btw side chat (independent read-only conversation per agent)
# ---------------------------------------------------------------------------
BTW_DIR = os.path.join(DATA_DIR, "btw")
os.makedirs(BTW_DIR, exist_ok=True)
_BTW_SESSIONS = {}
_BTW_SESSIONS_LOCK = threading.Lock()


def btw_hash(key):
    return hashlib.md5(str(key).encode("utf-8")).hexdigest()[:16]


def _btw_clean_text(raw):
    t = str(raw or "").strip()
    header = "Another Claude session sent a message:"
    if t.startswith(header):
        rest = t[len(header):].lstrip()
        m = re.search(
            r"\n\nThis came from another Claude session[\s\S]*?permission laundering\.?",
            rest)
        if m:
            tail = rest[m.end():].strip()
            rest = rest[:m.start()].strip()
            if tail:
                rest = (rest + "\n\n" + tail).strip() if rest else tail
        return rest
    return t


def build_btw_context(agent):
    key = agent.get("key") or ""
    msgs = []
    if agent.get("kind") == "managed":
        ag = find_managed(key)
        if ag:
            msgs = ag.messages
    else:
        tpath = agent.get("transcript")
        if tpath:
            msgs = parse_transcript_tail(tpath, max_messages=100,
                                         max_bytes=1024 * 1024)
    visible = []
    for m in msgs or []:
        if m.get("role") not in ("user", "assistant"):
            continue
        text = _btw_clean_text(m.get("text") or "")
        if not text:
            continue
        visible.append((m.get("role"), text))
    picked = []
    budget = 12000
    for role, text in reversed(visible[-40:]):
        piece = text[:1600]
        if len(piece) > budget:
            break
        picked.append((role, piece))
        budget -= len(piece)
    picked.reverse()
    lines = [
        "[旁聊 /btw 背景]",
        "你是主对话旁边的一个只读旁聊助手，回答用户关于当前任务的旁支问题。",
        "规则：只能读取文件/内容来回答；不要修改任何文件，不要执行写操作或命令，"
        "不要尝试向主 Agent 发消息。若需要主 Agent 执行操作，请提示用户回到主对话提出。",
        "主 Agent 名称：%s" % (agent.get("name") or key),
    ]
    title = agent.get("taskTitle") or ""
    if title:
        lines.append("任务标题：%s" % title)
    prompt = agent.get("taskPrompt") or ""
    if prompt:
        lines.append("最近主指令：%s" % prompt[:500])
    cwd = agent.get("cwd") or "/"
    lines.append("工作目录：%s" % cwd)
    if agent.get("transcript"):
        lines.append("主会话 transcript 文件（如需更多历史可用只读工具读取）：%s" %
                     agent["transcript"])
    lines.append("最近主对话（仅显示文本，可能已截断）：")
    if picked:
        for role, text in picked:
            lines.append(("%s: %s" % ("用户" if role == "user" else "助手",
                                      text)).replace("\n", "\n  "))
    else:
        lines.append("（暂无可见对话）")
    lines.append("[/旁聊背景]")
    return "\n".join(lines)


class BtwSession:
    def __init__(self, key):
        self.key = key
        self.btw_id = btw_hash(key)
        self.history_path = os.path.join(BTW_DIR, self.btw_id + ".json")
        self.cwd = "/"
        self.messages = []
        self.status = "idle"
        self.error = ""
        self.proc = None
        self._context_sent = False
        self._msg_by_id = {}
        self._stderr_tail = []
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._load_history()

    def _load_history(self):
        d = read_json(self.history_path, None)
        if isinstance(d, dict) and isinstance(d.get("messages"), list):
            self.messages = d["messages"][-200:]

    def _save_history(self):
        try:
            _atomic_write(self.history_path, json.dumps(
                {"key": self.key, "messages": self.messages[-200:]},
                ensure_ascii=False))
        except Exception:
            pass

    def _proc_alive(self):
        return bool(self.proc and self.proc.poll() is None)

    def _start(self):
        cmd = [SPAWN_CLAUDE_BIN, "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--permission-mode", "dontAsk",
               "--tools", "Read,Grep,Glob"]
        env = clean_env({"TERM": "dumb"})
        self.proc = subprocess.Popen(
            cmd, cwd=self.cwd, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env=env)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stderr(self):
        try:
            for line in self.proc.stderr:
                line = line.rstrip("\n")
                if line:
                    self._stderr_tail.append(line[:400])
                    self._stderr_tail = self._stderr_tail[-10:]
        except Exception:
            pass

    def _append_assistant(self, text, model=None, mid=None):
        text = str(text or "").strip()
        if not text:
            return
        if mid and mid in self._msg_by_id:
            old = self._msg_by_id[mid]
            if old.get("text") != text[:6000]:
                old["text"] = text[:6000]
                self._save_history()
            return
        rec = {"role": "assistant", "text": text[:6000], "ts": now_iso()}
        if model:
            rec["model"] = model
        if mid:
            rec["id"] = mid
            self._msg_by_id[mid] = rec
        self.messages.append(rec)
        if len(self.messages) > 300:
            self.messages = self.messages[-200:]
        self._save_history()

    def _handle_event(self, ev):
        typ = ev.get("type")
        if typ == "assistant":
            msg = ev.get("message") or {}
            content = msg.get("content")
            parts = []
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text":
                        t = b.get("text") or ""
                        if t.strip():
                            parts.append(t)
            elif isinstance(content, str) and content.strip():
                parts.append(content)
            if parts:
                self._append_assistant("\n".join(parts), msg.get("model"),
                                       msg.get("id") or ev.get("uuid"))
        elif typ == "result":
            text = ev.get("result") or ""
            if text:
                last = self.messages[-1] if self.messages else None
                if not last or last.get("role") != "assistant" or \
                        (last.get("text") or "").strip() != text.strip():
                    self._append_assistant(
                        text, None,
                        "res:" + str(ev.get("session_id") or "") + ":" +
                        str(ev.get("num_turns")))
            if ev.get("is_error"):
                self.status = "error"
                self.error = (text or "旁聊失败")[:400]
            else:
                self.status = "idle"
                self.error = ""
        elif typ == "system" and ev.get("subtype") == "init":
            if self.status == "starting":
                self.status = "idle"

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if isinstance(ev, dict):
                    self._handle_event(ev)
        except Exception as exc:
            self.error = "旁聊输出读取失败: %s" % exc
            self.status = "error"
        finally:
            if self.status == "busy":
                self.status = "error"
                if not self.error:
                    self.error = "旁聊进程已退出"

    def ask(self, text, agent):
        question = str(text or "").strip()
        if not question:
            return False, "empty text"
        if len(question) > 8000:
            question = question[:8000]
        with self._lock:
            if self._proc_alive() and self.status == "busy":
                return False, "旁聊正在回复中，请稍候"
            if not self._proc_alive():
                self.cwd = agent.get("cwd") or "/"
                if not os.path.isdir(self.cwd):
                    self.cwd = "/"
                self._context_sent = False
                self._msg_by_id = {}
                try:
                    self._start()
                except Exception as exc:
                    return False, "旁聊启动失败: %s" % exc
            prev_msgs = list(self.messages)
            self.messages.append({"role": "user", "text": question,
                                  "ts": now_iso()})
            self._save_history()
            body = question
            if not self._context_sent:
                ctx = build_btw_context(agent)
                hist = ""
                for m in prev_msgs[-12:]:
                    if m.get("role") in ("user", "assistant") and m.get("text"):
                        hist += "%s: %s\n" % (
                            "用户" if m["role"] == "user" else "助手",
                            (m.get("text") or "")[:800])
                if hist:
                    hist = "此前旁聊记录：\n" + hist + "\n"
                body = ctx + "\n\n" + hist + "用户旁聊问题：\n" + question
                self._context_sent = True
            self.status = "busy"
            self.error = ""
            payload = {"type": "user",
                       "message": {"role": "user",
                                   "content": [{"type": "text", "text": body}]}}
            try:
                with self._write_lock:
                    self.proc.stdin.write(json.dumps(payload) + "\n")
                    self.proc.stdin.flush()
            except Exception as exc:
                self.status = "error"
                self.error = "旁聊写入失败: %s" % exc
                return False, self.error
            return True, None

    def stop_process(self):
        with self._lock:
            if self._proc_alive():
                try:
                    self.proc.terminate()
                except Exception:
                    pass
            self.proc = None
            self._context_sent = False
            if self.status == "busy":
                self.status = "idle"

    def clear(self):
        with self._lock:
            if self._proc_alive():
                try:
                    self.proc.terminate()
                except Exception:
                    pass
            self.proc = None
            self._context_sent = False
            self._msg_by_id = {}
            self.messages = []
            self.status = "idle"
            self.error = ""
            self._save_history()

    def public_state(self):
        with self._lock:
            return {
                "ok": True,
                "key": self.key,
                "status": self.status,
                "error": self.error,
                "messages": list(self.messages[-200:]),
            }


def get_btw_session(key, create=True):
    with _BTW_SESSIONS_LOCK:
        sess = _BTW_SESSIONS.get(key)
        if sess is None and create:
            sess = BtwSession(key)
            _BTW_SESSIONS[key] = sess
        return sess


def btw_public_state(key):
    sess = get_btw_session(key, create=False)
    if sess is None:
        hist = os.path.join(BTW_DIR, btw_hash(key) + ".json")
        if os.path.isfile(hist):
            sess = get_btw_session(key, create=True)
    if sess is None:
        return {"ok": True, "key": key, "status": "idle",
                "error": "", "messages": []}
    return sess.public_state()


def btw_ask(key, text):
    agent = next((a for a in all_agents() if a.get("key") == key), None)
    if agent is None:
        return False, "agent not found"
    sess = get_btw_session(key, create=True)
    return sess.ask(text, agent)


def btw_clear(key):
    sess = get_btw_session(key, create=True)
    if sess is not None:
        sess.clear()
    return True, None


# ---------------------------------------------------------------------------
# Static snapshot exporter (for viewing through the host's file preview server)
# ---------------------------------------------------------------------------
PUBLIC_DIR = os.path.join(DATA_DIR, "public")
PUBLIC_OUT_DIR = os.path.join(PUBLIC_DIR, "out")
PUBLIC_ACK_DIR = os.path.join(PUBLIC_DIR, "ack")
PUBLIC_BTW_DIR = os.path.join(PUBLIC_DIR, "btw")
os.makedirs(PUBLIC_OUT_DIR, exist_ok=True)
os.makedirs(PUBLIC_ACK_DIR, exist_ok=True)
os.makedirs(PUBLIC_BTW_DIR, exist_ok=True)

_STATIC_WRITTEN = {}
_STATIC_LOCK = threading.Lock()


def _board_uid_gid():
    try:
        pw = pwd.getpwnam("marshalji")
        return pw.pw_uid, pw.pw_gid
    except Exception:
        return None


def _atomic_write(path, text):
    tmp = path + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        ug = _board_uid_gid()
        if ug:
            try:
                os.chown(tmp, ug[0], ug[1])
            except OSError:
                pass
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _static_out_name(key):
    return hashlib.md5(key.encode("utf-8")).hexdigest()[:16] + ".json"


def static_export_once():
    agents = all_agents()
    pub_agents = []
    changed = False
    seen_out = set()
    for a in agents:
        rec = dict(a)
        out_name = _static_out_name(a["key"])
        rec["staticOut"] = "out/" + out_name
        pub_agents.append(rec)
        seen_out.add(out_name)
        try:
            out = agent_output(a, 120)
        except Exception:
            out = {"messages": [], "timeline": [], "state": {}}
        payload = {"ok": True, "agent": rec, **out}
        text = json.dumps(payload, ensure_ascii=False)
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()
        out_path = os.path.join(PUBLIC_OUT_DIR, out_name)
        with _STATIC_LOCK:
            if _STATIC_WRITTEN.get(out_name) != digest or not os.path.exists(out_path):
                _atomic_write(out_path, text)
                _STATIC_WRITTEN[out_name] = digest
                changed = True
    # keep stale output files for a while instead of deleting immediately;
    # only prune very old files so transient agent-list gaps cannot 404
    try:
        now = time.time()
        for fn in os.listdir(PUBLIC_OUT_DIR):
            if fn.endswith(".json") and fn not in seen_out:
                fp = os.path.join(PUBLIC_OUT_DIR, fn)
                try:
                    if now - os.path.getmtime(fp) > 1800:
                        os.unlink(fp)
                except OSError:
                    pass
    except OSError:
        pass
    # export /btw side-chat state per agent for the static preview channel
    for a in agents:
        try:
            bid = a.get("btwId") or btw_hash(a["key"])
            st = btw_public_state(a["key"])
            btxt = json.dumps(st, ensure_ascii=False)
            bdigest = hashlib.md5(btxt.encode("utf-8")).hexdigest()
            bpath = os.path.join(PUBLIC_BTW_DIR, bid + ".json")
            with _STATIC_LOCK:
                if _STATIC_WRITTEN.get("btw:" + bid) != bdigest or \
                        not os.path.exists(bpath):
                    _atomic_write(bpath, btxt)
                    _STATIC_WRITTEN["btw:" + bid] = bdigest
        except Exception:
            pass
    agents_text = json.dumps({"ok": True, "time": now_iso(),
                              "previewChannel": True,
                              "agents": pub_agents},
                             ensure_ascii=False)
    agents_digest = hashlib.md5(agents_text.encode("utf-8")).hexdigest()
    if changed or _STATIC_WRITTEN.get("agents.json") != agents_digest or \
            not os.path.exists(os.path.join(PUBLIC_DIR, "agents.json")):
        _atomic_write(os.path.join(PUBLIC_DIR, "agents.json"), agents_text)
        _STATIC_WRITTEN["agents.json"] = agents_digest


def static_export_loop():
    while True:
        try:
            static_export_once()
        except Exception as exc:
            sys.stderr.write("[static-export] %s\n" % exc)
        time.sleep(1.5)


# ---------------------------------------------------------------------------
# Command channel through the host preview server's request log
# (browser GETs /agents-board/__cmd__/<base64url>; VS Code preview server logs
#  the GET path into ~/.vscode-server/.*.log shared with the container)
# ---------------------------------------------------------------------------
_PREVIEW_LOG_LOCK = threading.Lock()
_PREVIEW_SEEN_NONCES = {}


def preview_log_candidates():
    env_path = os.environ.get("AGENTS_BOARD_PREVIEW_LOG", "").strip()
    if env_path:
        return [env_path]
    paths = []
    for pattern in ("/home/*/.vscode-server/.*.log",
                    "/root/.vscode-server/.*.log"):
        try:
            paths.extend(glob.glob(pattern))
        except Exception:
            pass
    paths.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0,
               reverse=True)
    return paths


def _b64url_decode(s):
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.replace(" ", "") + pad)


def _write_ack(nonce, obj):
    if not re.match(r"^[A-Za-z0-9_-]{6,80}$", nonce or ""):
        return
    out = {"time": now_iso(), **obj}
    _atomic_write(os.path.join(PUBLIC_ACK_DIR, nonce + ".json"),
                  json.dumps(out, ensure_ascii=False))
    # prune old ack files
    try:
        now = time.time()
        for fn in os.listdir(PUBLIC_ACK_DIR):
            fp = os.path.join(PUBLIC_ACK_DIR, fn)
            try:
                if now - os.path.getmtime(fp) > 600:
                    os.unlink(fp)
            except OSError:
                pass
    except OSError:
        pass


_PREVIEW_UPLOADS = {}
_PREVIEW_UPLOAD_DONE = {}
_PREVIEW_UPLOADS_LOCK = threading.Lock()
_PREVIEW_UPLOAD_CHUNK_MAX = 10000
_PREVIEW_UPLOAD_TOTAL_MAX = 25 * 1024 * 1024


def _preview_upload_init(payload):
    upload_id = str(payload.get("upload_id") or "")
    if not re.match(r"^[A-Za-z0-9_-]{6,80}$", upload_id):
        return
    try:
        total = int(payload.get("total") or 0)
    except (TypeError, ValueError):
        return
    if total <= 0 or total > 4000:
        return
    name = str(payload.get("name") or "upload.bin")[:180]
    mime = str(payload.get("mime") or "")
    now = time.time()
    with _PREVIEW_UPLOADS_LOCK:
        for k, sess in list(_PREVIEW_UPLOADS.items()):
            if now - sess.get("ts", 0) > 900:
                _PREVIEW_UPLOADS.pop(k, None)
        for k, done in list(_PREVIEW_UPLOAD_DONE.items()):
            if now - done.get("ts", 0) > 900:
                _PREVIEW_UPLOAD_DONE.pop(k, None)
        _PREVIEW_UPLOADS[upload_id] = {
            "ts": now, "total": total, "name": name, "mime": mime,
            "parts": {}, "bytes": 0,
        }


def _preview_upload_part(payload):
    upload_id = str(payload.get("upload_id") or "")
    if not re.match(r"^[A-Za-z0-9_-]{6,80}$", upload_id):
        return None
    try:
        seq = int(payload.get("seq"))
    except (TypeError, ValueError):
        return None
    data_s = str(payload.get("data") or "")
    if len(data_s) > _PREVIEW_UPLOAD_CHUNK_MAX:
        return None
    try:
        raw = _b64url_decode(data_s)
    except Exception:
        return None
    done = None
    with _PREVIEW_UPLOADS_LOCK:
        sess = _PREVIEW_UPLOADS.get(upload_id)
        if not sess:
            return None
        total = sess["total"]
        if seq < 0 or seq >= total or seq in sess["parts"]:
            return None
        if sess["bytes"] + len(raw) > _PREVIEW_UPLOAD_TOTAL_MAX:
            _PREVIEW_UPLOADS.pop(upload_id, None)
            return {"ok": False, "error": "file too large (max 25MB)"}
        sess["parts"][seq] = raw
        sess["bytes"] += len(raw)
        sess["ts"] = time.time()
        if len(sess["parts"]) == total:
            done = _PREVIEW_UPLOADS.pop(upload_id)
    if done is None:
        return None
    parts = done["parts"]
    if any(i not in parts for i in range(done["total"])):
        return {"ok": False, "error": "missing upload chunks"}
    data = b"".join(parts[i] for i in range(done["total"]))
    res = save_upload_bytes(done["name"], done["mime"], data)
    if res.get("ok"):
        with _PREVIEW_UPLOADS_LOCK:
            _PREVIEW_UPLOAD_DONE[upload_id] = {"ts": time.time(), **res}
    return res


def _preview_exec(payload):
    token = str(payload.get("token") or "")
    if not token or not hmac.compare_digest(token, BOARD_TOKEN):
        return None  # ignore unauthenticated commands
    action = str(payload.get("action") or "send")
    if action == "upload_init":
        _preview_upload_init(payload)
        return None
    if action == "upload_part":
        return _preview_upload_part(payload)
    nonce = str(payload.get("nonce") or "")
    now = time.time()
    with _PREVIEW_LOG_LOCK:
        for k, ts in list(_PREVIEW_SEEN_NONCES.items()):
            if now - ts > 900:
                _PREVIEW_SEEN_NONCES.pop(k, None)
        if not nonce or nonce in _PREVIEW_SEEN_NONCES:
            return None
        _PREVIEW_SEEN_NONCES[nonce] = now
    if action == "send":
        key = str(payload.get("key") or "")
        text = str(payload.get("text") or "").strip()
        raw_atts = payload.get("attachments")
        attachments = normalize_attachments(raw_atts)
        if count_raw_attachments(raw_atts) > len(attachments):
            return {"ok": False,
                    "error": "附件尚未上传完成或无效，请重试"}
        if not text and not attachments:
            return {"ok": False, "error": "empty text"}
        try:
            if key.startswith("managed:"):
                ag = find_managed(key)
                if ag is None:
                    return {"ok": False, "error": "managed agent not found"}
                ok, err = ag.send(text, attachments)
            else:
                agent = next((a for a in all_agents()
                              if a.get("key") == key), None)
                if agent is None:
                    return {"ok": False, "error": "agent not found"}
                ok, err = send_existing_messaging(agent, text, attachments)
            return {"ok": bool(ok), "error": err}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    if action == "spawn":
        try:
            ag, err = spawn_managed(payload)
            if err:
                return {"ok": False, "error": err}
            return {"ok": True, "key": ag.key}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    if action in ("stop", "close"):
        ok, err = close_agent(str(payload.get("key") or ""))
        return {"ok": bool(ok), "error": err}
    if action == "interrupt":
        ok, err = interrupt_agent(str(payload.get("key") or ""))
        return {"ok": bool(ok), "error": err}
    if action == "permission":
        ok, err = respond_permission_agent(
            payload.get("key"), payload.get("request_id"),
            payload.get("behavior"), payload.get("message") or "")
        return {"ok": bool(ok), "error": err}
    if action == "btw_send":
        try:
            ok, err = btw_ask(str(payload.get("key") or ""),
                              str(payload.get("text") or ""))
            return {"ok": bool(ok), "error": err}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    if action == "btw_clear":
        ok, err = btw_clear(str(payload.get("key") or ""))
        return {"ok": bool(ok), "error": err}
    return {"ok": False, "error": "unknown action"}


def _handle_preview_cmd_token(token):
    try:
        payload = json.loads(_b64url_decode(token).decode("utf-8"))
        if not isinstance(payload, dict):
            return
    except Exception:
        return
    nonce = str(payload.get("nonce") or "")
    action = str(payload.get("action") or "send")
    res = _preview_exec(payload)
    if res is not None:
        ack_key = nonce
        if not ack_key and action in ("upload_part", "upload_init"):
            ack_key = str(payload.get("upload_id") or "")
        if ack_key:
            _write_ack(ack_key, res)


_CMD_RE = re.compile(rb"GET\s+(\S*?__cmd__/([A-Za-z0-9_-]+))")


def preview_command_loop():
    path = None
    offset = 0
    partial = b""
    while True:
        try:
            if not path or not os.path.isfile(path):
                cands = preview_log_candidates()
                path = cands[0] if cands else None
                offset = os.path.getsize(path) if path else 0
                partial = b""
            if path:
                size = os.path.getsize(path)
                if size < offset:
                    offset = 0
                    partial = b""
                if size > offset:
                    with open(path, "rb") as f:
                        f.seek(offset)
                        chunk = f.read(512 * 1024)
                        offset = f.tell()
                    data = partial + chunk
                    *lines, partial = data.split(b"\n")
                    for line in lines:
                        m = _CMD_RE.search(line)
                        if m:
                            try:
                                _handle_preview_cmd_token(
                                    m.group(2).decode("ascii", "replace"))
                            except Exception as exc:
                                sys.stderr.write(
                                    "[preview-cmd] handle %s\n" % exc)
        except Exception as exc:
            sys.stderr.write("[preview-cmd] %s\n" % exc)
            path = None
            offset = 0
            partial = b""
        time.sleep(0.25)


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "AgentsBoard/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _cors_headers(self):
        # allow opening index.html via file:// and talking to 127.0.0.1:8787
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Board-Token, X-File-Name")
        self.send_header("Access-Control-Allow-Methods",
                         "GET, POST, OPTIONS")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _check_auth(self):
        if not BOARD_TOKEN:
            return True
        q = parse_qs(urlparse(self.path).query)
        tok = self.headers.get("X-Board-Token") or (q.get("token") or [""])[0]
        return tok == BOARD_TOKEN

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        n = min(n, 1024 * 1024)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _handle_upload(self, parsed):
        q = parse_qs(parsed.query)
        raw_name = str((q.get("name") or [""])[0] or "").replace("\\", "/")
        display_name = os.path.basename(raw_name).strip()
        if not display_name:
            display_name = "upload.bin"
        display_name = display_name[:180]
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._json({"ok": False, "error": "empty upload"}, 400)
            return
        if length > 25 * 1024 * 1024:
            self._json({"ok": False, "error": "file too large (max 25MB)"}, 413)
            return
        data = self.rfile.read(length)
        if len(data) != length:
            self._json({"ok": False, "error": "incomplete upload"}, 400)
            return
        res = save_upload_bytes(display_name,
                                self.headers.get("Content-Type") or "", data)
        self._json(res, 200 if res.get("ok") else 500)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(BOARD_DIR, "index.html"), "rb") as f:
                    data = f.read()
            except OSError:
                self._send(500, b"index.html missing", "text/plain")
                return
            self._send(200, data, "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._json({"ok": True, "time": now_iso()})
            return
        if path.startswith("/assets/"):
            name = os.path.basename(path)
            if not re.match(r"^[A-Za-z0-9._-]+$", name or ""):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            fp = os.path.join(BOARD_DIR, "assets", name)
            if not os.path.isfile(fp):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            ctype = "image/png" if name.lower().endswith(".png") else (
                "image/jpeg" if name.lower().endswith((".jpg", ".jpeg")) else
                "application/octet-stream")
            try:
                with open(fp, "rb") as f:
                    data = f.read()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, data, ctype)
            return
        if path.startswith("/uploads/"):
            if not self._check_auth():
                self._json({"ok": False, "error": "unauthorized"}, 401)
                return
            name = os.path.basename(path)
            if not re.match(r"^[A-Za-z0-9._-]+$", name or ""):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            fp = os.path.join(UPLOADS_DIR, name)
            if not os.path.isfile(fp):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            mime = mimetypes.guess_type(fp)[0] or "application/octet-stream"
            ctype = mime if mime.startswith("image/") else "application/octet-stream"
            try:
                with open(fp, "rb") as f:
                    data = f.read()
            except OSError:
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            self._send(200, data, ctype)
            return
        if not self._check_auth():
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return
        if path == "/api/agents":
            agents = all_agents()
            self._json({"ok": True, "time": now_iso(), "agents": agents,
                        "allowProcTokens": ALLOW_PROC_TOKENS})
            return
        if path == "/api/agent":
            q = parse_qs(parsed.query)
            key = (q.get("key") or [""])[0]
            limit = int((q.get("limit") or ["80"])[0] or 80)
            agents = all_agents()
            agent = next((a for a in agents if a.get("key") == key), None)
            if agent is None:
                self._json({"ok": False, "error": "agent not found"}, 404)
                return
            out = agent_output(agent, limit)
            self._json({"ok": True, "agent": agent, **out})
            return
        if path == "/api/agents/btw":
            q = parse_qs(parsed.query)
            key = (q.get("key") or [""])[0]
            agents = all_agents()
            if not any(a.get("key") == key for a in agents):
                self._json({"ok": False, "error": "agent not found"}, 404)
                return
            self._json(btw_public_state(key))
            return
        self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._check_auth():
            self._json({"ok": False, "error": "unauthorized"}, 401)
            return
        if path == "/api/upload":
            self._handle_upload(parsed)
            return
        body = self._read_body()
        if path == "/api/agents/send":
            key = body.get("key") or ""
            text = (body.get("text") or "").strip()
            raw_atts = body.get("attachments")
            attachments = normalize_attachments(raw_atts)
            if count_raw_attachments(raw_atts) > len(attachments):
                self._json({"ok": False,
                            "error": "附件尚未上传完成或无效，请重试"}, 400)
                return
            if not text and not attachments:
                self._json({"ok": False, "error": "empty text"}, 400)
                return
            if key.startswith("managed:"):
                ag = find_managed(key)
                if ag is None:
                    self._json({"ok": False, "error": "agent not found"}, 404)
                    return
                ok, err = ag.send(text, attachments)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return
            agent = next((a for a in all_agents() if a.get("key") == key),
                         None)
            if agent is None:
                self._json({"ok": False, "error": "agent not found"}, 404)
                return
            ok, err = send_existing_messaging(agent, text, attachments)
            self._json({"ok": ok, "error": err}, 200 if ok else 409)
            return
        if path == "/api/agents/spawn":
            ag, err = spawn_managed(body)
            if err:
                self._json({"ok": False, "error": err}, 400)
                return
            self._json({"ok": True, "key": ag.key,
                        "agent": ag.as_record()})
            return
        if path in ("/api/agents/stop", "/api/agents/close"):
            key = body.get("key") or ""
            ok, err = close_agent(key)
            self._json({"ok": bool(ok), "error": err}, 200 if ok else 400)
            return
        if path == "/api/agents/interrupt":
            key = body.get("key") or ""
            ok, err = interrupt_agent(key)
            self._json({"ok": bool(ok), "error": err}, 200 if ok else 400)
            return
        if path == "/api/agents/permission":
            ok, err = respond_permission_agent(
                body.get("key"), body.get("request_id"),
                body.get("behavior"), body.get("message") or "")
            self._json({"ok": bool(ok), "error": err}, 200 if ok else 400)
            return
        if path == "/api/agents/btw":
            try:
                ok, err = btw_ask(str(body.get("key") or ""),
                                  str(body.get("text") or ""))
            except Exception as exc:
                ok, err = False, str(exc)
            self._json({"ok": bool(ok), "error": err}, 200 if ok else 400)
            return
        if path == "/api/agents/btw/clear":
            ok, err = btw_clear(str(body.get("key") or ""))
            self._json({"ok": bool(ok), "error": err}, 200 if ok else 400)
            return
        if path == "/api/board/post":
            # external agents can push a line of output onto the board feed
            item = {"time": now_iso(), "source": str(body.get("source") or
                                                      "agent")[:80],
                    "text": str(body.get("text") or "")[:4000]}
            if not item["text"].strip():
                self._json({"ok": False, "error": "empty text"}, 400)
                return
            with open(os.path.join(DATA_DIR, "feed.jsonl"), "a",
                      encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
            self._json({"ok": True, "item": item})
            return
        self._json({"ok": False, "error": "not found"}, 404)


def main():
    threading.Thread(target=static_export_loop, daemon=True).start()
    threading.Thread(target=preview_command_loop, daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Agents Board listening on http://%s:%d  (API token in data/board_token.txt)"
          % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
