"""Server manager: start / stop / restart the backend and frontend services on
this host, tail their logs, git pull, and an interactive admin terminal.
Action and git pull output streams as NDJSON when the client sends
Accept: application/x-ndjson.

Every route except /health requires a Microsoft Graph token from our own
tenant (AZURE_TENANT_ID) whose user is a member of AD_GROUP_ADMIN
(comma-separated names or object ids). The terminal
(/ws/pty, a login shell on a pseudo-terminal) authenticates with a
short-lived one-time ticket obtained from POST /api/terminal/ticket, so no
bearer token ever appears in a URL.
"""
from __future__ import annotations

import asyncio
import atexit
import base64
import configparser
import fcntl
import hashlib
import json
import logging
import os
import pwd
import queue
import re
import secrets
import select
import shlex
import shutil
import signal as _signal
import socket
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx
import psutil
import uvicorn
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from starlette.responses import Response as StarletteResponse, StreamingResponse

BASE_DIR = Path(__file__).resolve().parent
# Services, git and the terminal get the environment the manager was started
# with. The manager's own .env (its ALLOWED_ORIGINS, admin group, repo
# credentials) must not leak into them: the backend would inherit the
# manager's ALLOWED_ORIGINS in place of the one in its own .env.
CHILD_ENV = dict(os.environ)
load_dotenv(BASE_DIR / ".env")
CONFIG_FILE = Path(os.environ.get("MANAGE_CONFIG", BASE_DIR / "config.ini"))
SERVICE_DIRS_FILE = BASE_DIR / "service_directories.json"
SERVICES = ("backend", "frontend")
GRAPH_BASE = os.getenv("GRAPH_BASE_URL", "https://graph.microsoft.com/v1.0").rstrip("/")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("manage")


# ── AUTH ─────────────────────────────────────────────────────────────────────

_graph = httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0))
_ADMIN_GROUPS = {g.strip() for g in os.environ.get("AD_GROUP_ADMIN", "").split(",") if g.strip()}
if not _ADMIN_GROUPS:
    logger.warning("AD_GROUP_ADMIN is not set, every request will be rejected.")


# Graph accepts tokens from any Microsoft tenant, and whoever runs a tenant can
# name a group whatever they like, AD_GROUP_ADMIN included. Only tokens from
# our own tenant count. Same default as the frontend's VITE_MSAL_TENANT_ID.
DEFAULT_TENANT_ID = "3ac94b33-9135-4821-9502-eafda6592a35"
ALLOWED_TENANTS = frozenset(
    t.strip().lower() for t in (os.environ.get("AZURE_TENANT_ID") or DEFAULT_TENANT_ID).split(",") if t.strip()
)


# An admin verdict is reused for AUTH_CACHE_SECONDS (never past the token's
# own expiry), a refusal for AUTH_DENY_CACHE_SECONDS so a user just added to
# the group gets in quickly.
AUTH_CACHE_SECONDS = int(os.environ.get("AUTH_CACHE_SECONDS", "300"))
AUTH_DENY_CACHE_SECONDS = 30


def _claims_of(token: str) -> dict:
    """The JWT's claims, read without verification (Graph verifies the token
    itself); empty when the token isn't a readable JWT."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims if isinstance(claims, dict) else {}
    except (IndexError, ValueError):
        return {}


def _token_seconds_left(token: str) -> Optional[float]:
    try:
        return float(_claims_of(token)["exp"]) - time.time()
    except (ValueError, KeyError, TypeError):
        return None


def _tenant_of(token: str) -> Optional[str]:
    """The tenant of a token Graph has accepted; asks Graph when it isn't a readable JWT."""
    tid = _claims_of(token).get("tid")
    if isinstance(tid, str) and tid:
        return tid.lower()
    resp = _graph_get("/organization", token, {"$select": "id"})
    if resp.status_code == 429 or resp.status_code >= 500:
        raise HTTPException(status_code=503, detail="Identity provider unavailable, please retry")
    orgs = resp.json().get("value") if resp.is_success else None
    return str(orgs[0].get("id") or "").lower() if orgs else None


class _TokenCache:
    def __init__(self, max_entries: int = 1024):
        self.max_entries = max_entries
        self._data: "OrderedDict[str, Tuple[float, Optional[str]]]" = OrderedDict()
        self._lock = threading.Lock()
        self._lookups: Dict[str, list] = {}  # key -> [lock, waiters]

    @staticmethod
    def key(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def get(self, k: str):
        with self._lock:
            hit = self._data.get(k)
            if hit and hit[0] > time.monotonic():
                return True, hit[1]
            self._data.pop(k, None)
            return False, None

    def put(self, k: str, email: Optional[str], ttl: float):
        if ttl <= 0:
            return
        with self._lock:
            self._data[k] = (time.monotonic() + ttl, email)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    @contextmanager
    def lookup(self, k: str):
        """One Graph lookup per token at a time: a page load fires several
        requests with the same new token, and they all wait for the first."""
        with self._lock:
            entry = self._lookups.setdefault(k, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._lock:
                entry[1] -= 1
                if not entry[1]:
                    self._lookups.pop(k, None)


_tokens = _TokenCache()


def _graph_get(url: str, token: str, params: Optional[Dict] = None) -> httpx.Response:
    try:
        return _graph.get(url if url.startswith("http") else GRAPH_BASE + url, params=params,
                          headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Identity provider unavailable") from exc


def _admin_email(token: str) -> Optional[str]:
    """Email of the token's user if they're an admin, else None."""
    k = _tokens.key(token)
    hit, email = _tokens.get(k)
    if hit:
        return email
    with _tokens.lookup(k):
        hit, email = _tokens.get(k)
        if hit:
            return email
        email = _lookup_admin(token)
        ttl = AUTH_CACHE_SECONDS if email else AUTH_DENY_CACHE_SECONDS
        left = _token_seconds_left(token)
        _tokens.put(k, email, ttl if left is None else min(ttl, left))
        return email


def _lookup_admin(token: str) -> Optional[str]:
    me = _graph_get("/me", token, {"$select": "mail,userPrincipalName"})
    if me.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    if not me.is_success:
        raise HTTPException(status_code=503, detail="Identity provider unavailable")
    tenant = _tenant_of(token)
    if tenant not in ALLOWED_TENANTS:
        logger.warning("Refused a token from tenant %s", tenant or "unknown")
        raise HTTPException(status_code=401, detail="This account's organization is not allowed")
    profile = me.json()
    email = (profile.get("mail") or profile.get("userPrincipalName") or "").lower()
    is_admin = False
    url: Optional[str] = "/me/memberOf"
    params: Optional[Dict] = {"$select": "id,displayName", "$top": "999"}
    for _ in range(20):
        if not url or is_admin or not _ADMIN_GROUPS:
            break
        resp = _graph_get(url, token, params)
        if not resp.is_success:
            # A throttled or failing directory must not lock admins out (and
            # have the refusal cached): ask the caller to retry instead.
            raise HTTPException(status_code=503, detail="Identity provider unavailable, please retry")
        body = resp.json()
        is_admin = any(g.get("displayName") in _ADMIN_GROUPS or g.get("id") in _ADMIN_GROUPS for g in body.get("value", []))
        url, params = body.get("@odata.nextLink"), None
    return email if is_admin and email else None


def require_admin(authorization: Optional[str] = Header(None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    email = _admin_email(authorization[7:].strip())
    if not email:
        raise HTTPException(status_code=403, detail="Admin role required")
    return email


# One-time terminal tickets: browsers can't send headers on a WebSocket
# handshake, so the authenticated REST call mints a 30-second ticket instead.
_tickets: Dict[str, Tuple[float, str]] = {}
_tickets_lock = threading.Lock()
TICKET_TTL = 30


def _mint_ticket(email: str) -> str:
    ticket = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _tickets_lock:
        for k in [k for k, (exp, _) in _tickets.items() if exp <= now]:
            del _tickets[k]
        _tickets[ticket] = (now + TICKET_TTL, email)
    return ticket


def _redeem_ticket(ticket: str) -> Optional[str]:
    with _tickets_lock:
        entry = _tickets.pop(ticket, None)
    if entry and entry[0] > time.monotonic():
        return entry[1]
    return None


# ── APP / CORS ───────────────────────────────────────────────────────────────

app = FastAPI(title="Server Manager", version="2.0.0", docs_url=None, redoc_url=None, openapi_url=None)
_protected = APIRouter(dependencies=[Depends(require_admin)])
_ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]


class _CORSMiddleware:
    """Minimal CORS for bearer-token APIs, and a JSON 500 for anything that
    goes wrong unexpectedly: without CORS headers on it, the browser would
    report the server as unreachable. WebSocket and lifespan scopes pass
    straight through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        origin = dict(scope.get("headers") or []).get(b"origin", b"").decode("latin-1")
        allowed = origin if origin in _ALLOWED_ORIGINS else ""
        if scope.get("method") == "OPTIONS" and origin:
            headers = {"Vary": "Origin"}
            if allowed:
                headers.update({
                    "Access-Control-Allow-Origin": allowed,
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type",
                    "Access-Control-Max-Age": "7200",
                })
            await StarletteResponse(status_code=204 if allowed else 403, headers=headers)(scope, receive, send)
            return

        started = False

        async def _inject(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = list(message.get("headers", []))
                headers.append((b"vary", b"Origin"))
                headers.append((b"x-content-type-options", b"nosniff"))
                if allowed:
                    headers.append((b"access-control-allow-origin", allowed.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, _inject)
        except Exception:
            logger.exception("Unhandled error on %s %s", scope.get("method"), scope.get("path"))
            if started:
                raise  # too late to answer: drop the connection so the client sees it broke
            await StarletteResponse(json.dumps({"detail": "Internal server error"}), status_code=500,
                                    media_type="application/json")(scope, receive, _inject)


app.add_middleware(_CORSMiddleware)


# ── helpers ──────────────────────────────────────────────────────────────────

def read_config() -> configparser.ConfigParser:
    if not CONFIG_FILE.is_file():
        raise HTTPException(status_code=500, detail=f"config.ini not found at {CONFIG_FILE}")
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read(CONFIG_FILE, encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"{CONFIG_FILE.name} is not valid: {exc}".splitlines()[0][:300]) from exc
    return cfg


def _section(cfg: configparser.ConfigParser, name: str) -> Dict[str, str]:
    return dict(cfg[name]) if cfg.has_section(name) else {}


DEFAULT_PORTS = {"backend": "8501", "frontend": "8502"}


def read_env_server(svc_dir: str) -> Dict[str, str]:
    """KEY=VALUE pairs from <dir>/.env.server, the file backend.sh / frontend.sh read."""
    out: Dict[str, str] = {}
    try:
        text = (Path(svc_dir) / ".env.server").read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.split(" #", 1)[0].strip().strip("'\"")
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", key):
            out[key] = value
    return out


def service_port(svc_dir: str, service: str, sec: Dict[str, str]) -> str:
    """The port the service script will use: .env.server, else config.ini, else its default."""
    return read_env_server(svc_dir).get("PORT") or sec.get("port", "") or DEFAULT_PORTS[service]


def _script_env(cfg: configparser.ConfigParser, service: str) -> Dict[str, str]:
    """Defaults the service script applies when the service's .env.server
    doesn't set them: port and entry from this service's config.ini section,
    and the [ssl] certificate."""
    sec, ssl = _section(cfg, service), _section(cfg, "ssl")
    env = {"APP_DIR": sec.get("dir", ""), "MANAGED_BY": "server-manager"}
    for key, value in (("CONFIG_PORT", sec.get("port", "")), ("CONFIG_APP", sec.get("entry", "")),
                       ("CONFIG_TLS_CERT", ssl.get("certfile", "")), ("CONFIG_TLS_KEY", ssl.get("keyfile", ""))):
        if value:
            env[key] = value
    return env


def allowed_roots(cfg: configparser.ConfigParser) -> List[Path]:
    roots = [Path.home().resolve()]
    roots += [Path(p.strip()).resolve() for p in _section(cfg, "search_paths").values() if p.strip()]
    return roots


def within_roots(path: Path, roots: List[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def validate_service(service: str) -> None:
    if service not in SERVICES:
        raise HTTPException(status_code=404, detail=f"Unknown service '{service}'. Valid: {list(SERVICES)}")


def _pid_from(pidfile: Path) -> Optional[int]:
    """PID in the file if that process is still the one that wrote it: a
    process born well after the file was written is a recycled PID."""
    try:
        pid = int(pidfile.read_text().strip())
        written = pidfile.stat().st_mtime
        born = psutil.Process(pid).create_time()
    except (OSError, ValueError, psutil.Error):
        return None
    return pid if born <= written + 5 else None


def service_pids(svc_dir: str, service: str) -> Tuple[Optional[int], Optional[int]]:
    """(process that owns the service, process doing the work). Under the
    service scripts that is the supervisor and the server it keeps running;
    a service still running from the old start scripts (<dir>/<service>.pid)
    is one process."""
    if not svc_dir:
        return None, None
    run = Path(svc_dir) / "run"
    owner = _pid_from(run / f"{service}.pid")
    if owner:
        return owner, _pid_from(run / f"{service}.child.pid") or owner
    legacy = _pid_from(Path(svc_dir) / f"{service}.pid")
    return legacy, legacy


def read_pid(svc_dir: str, service: str) -> Optional[int]:
    return service_pids(svc_dir, service)[0]


def _duration(seconds: int) -> str:
    return f"{seconds // 60} min" if seconds >= 60 else f"{seconds}s"


def fmt_uptime(seconds: float) -> str:
    secs = max(0, int(seconds))
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


# psutil measures CPU between two calls on the same object, so keep the
# Process objects. Readings closer than CPU_MIN_WINDOW apart are noise, so a
# fresh process gets one short sample and quick repeat calls reuse the last.
CPU_MIN_WINDOW = 1.0
_procs: Dict[int, list] = {}  # pid -> [Process, last cpu %, measured at]
_procs_lock = threading.Lock()
_host_cpu = [psutil.cpu_percent(None), time.monotonic()]


def _cpu(entry: list) -> float:
    now = time.monotonic()
    if now - entry[2] >= CPU_MIN_WINDOW:
        entry[1], entry[2] = round(entry[0].cpu_percent(None), 1), now
    return entry[1]


def proc_stats(pids: Dict[str, Optional[int]]) -> Dict[str, dict]:
    empty = {"cpu": None, "mem": None, "uptime": None}
    live = set(filter(None, pids.values()))
    with _procs_lock:
        for pid in [p for p in _procs if p not in live]:
            del _procs[pid]
        fresh = []
        for pid in live - _procs.keys():
            try:
                proc = psutil.Process(pid)
                proc.cpu_percent(None)
                _procs[pid] = [proc, 0.0, 0.0]
                fresh.append(pid)
            except psutil.Error:
                pass
        if fresh:
            time.sleep(0.1)
            for pid in fresh:
                _procs[pid][1], _procs[pid][2] = round(_procs[pid][0].cpu_percent(None), 1), time.monotonic()
        out, now = {}, time.time()
        for svc, pid in pids.items():
            entry = _procs.get(pid) if pid else None
            try:
                out[svc] = {"cpu": _cpu(entry), "mem": round(entry[0].memory_percent(), 1),
                            "uptime": fmt_uptime(now - entry[0].create_time())} if entry else empty
            except psutil.Error:
                _procs.pop(pid, None)
                out[svc] = empty
        return out


def _host_cpu_percent() -> float:
    with _procs_lock:
        now = time.monotonic()
        if now - _host_cpu[1] >= CPU_MIN_WINDOW:
            _host_cpu[0], _host_cpu[1] = psutil.cpu_percent(None), now
        return round(_host_cpu[0], 1)


def host_stats(paths: List[str]) -> dict:
    mount = next((p for p in paths if p and Path(p).is_dir()), str(Path.home()))
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except OSError:
        load = None
    return {
        "hostname": socket.gethostname(),
        "cpu": _host_cpu_percent(),
        "cores": psutil.cpu_count() or 1,
        "load": load,
        "mem": round(psutil.virtual_memory().percent, 1),
        "disk": round(psutil.disk_usage(mount).percent, 1),
        "disk_path": mount,
        "uptime": fmt_uptime(time.time() - psutil.boot_time()),
    }


def log_file_for(svc_dir: str, service: str) -> Optional[Path]:
    """The log the service writes: logs/<service>.log under the service
    scripts, <service>.log under the old start scripts; the newer if both."""
    if not svc_dir:
        return None
    current = Path(svc_dir) / "logs" / f"{service}.log"
    candidates = [p for p in (current, Path(svc_dir) / f"{service}.log") if p.is_file()]
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else current


# What each service directory has checked out, for the cards. Cached briefly
# and dropped whenever a job ends, since a pull or restart may change it.
GIT_REV_TTL = 30
_git_revisions: Dict[str, Tuple[float, Optional[dict]]] = {}
_GIT_ENV = {**CHILD_ENV, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def git_revision(path: str) -> Optional[dict]:
    if not path:
        return None
    hit = _git_revisions.get(path)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    rev = None
    try:
        out = subprocess.run(["git", "-C", path, "log", "-1", "--format=%h%x1f%ct%x1f%s"],
                             capture_output=True, text=True, timeout=3, env=_GIT_ENV)
        if out.returncode == 0 and out.stdout.count("\x1f") >= 2:
            sha, at, subject = out.stdout.rstrip("\n").split("\x1f", 2)
            branch = subprocess.run(["git", "-C", path, "symbolic-ref", "--short", "-q", "HEAD"],
                                    capture_output=True, text=True, timeout=3, env=_GIT_ENV).stdout.strip()
            rev = {"sha": sha, "at": int(at), "subject": subject[:200], "branch": branch or None}
    except (OSError, subprocess.SubprocessError, ValueError):
        rev = None
    _git_revisions[path] = (time.monotonic() + GIT_REV_TTL, rev)
    return rev


_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_KEY_RE = re.compile(r"^\s*([^=:\s#;][^=:]*?)\s*[=:]")


def update_config(path: Path, section: str, values: Dict[str, str], remove: Tuple[str, ...] = ()) -> None:
    """Set and remove keys of one section, keeping every other line (comments
    included) as it is; written atomically, owner-only."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pending = {k.lower(): v for k, v in values.items()}
    drop = {k.lower() for k in remove} - pending.keys()
    out: List[str] = []
    inside = found = skipping = False
    last_value_at = None

    def flush_missing():
        at = len(out) if last_value_at is None else last_value_at + 1
        out[at:at] = [f"{k} = {v}" for k, v in pending.items()]
        pending.clear()

    for line in lines:
        header = _SECTION_RE.match(line)
        if header:
            if inside:
                flush_missing()
            inside = header.group(1).strip() == section
            found = found or inside
            skipping = False
            out.append(line)
            last_value_at = len(out) - 1 if inside else None
            continue
        if inside:
            # Indented lines continue the previous value.
            if skipping and line[:1] in (" ", "\t") and line.strip():
                continue
            skipping = False
            key = _KEY_RE.match(line)
            name = key.group(1).strip().lower() if key and line[:1] not in (" ", "\t") else None
            if name in pending:
                out.append(f"{name} = {pending.pop(name)}")
                skipping = True
                last_value_at = len(out) - 1
                continue
            if name in drop:
                skipping = True
                continue
            out.append(line)
            if line.strip() and not line.lstrip().startswith(("#", ";")):
                last_value_at = len(out) - 1
            continue
        out.append(line)
    if inside:
        flush_missing()
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.append(f"[{section}]")
        out.extend(f"{k} = {v}" for k, v in pending.items())
    text = "\n".join(out) + "\n"
    check = configparser.ConfigParser(interpolation=None)
    check.read_string(text)
    for k, v in values.items():
        if check.get(section, k, fallback=None) != v:
            raise HTTPException(status_code=500, detail=f"Could not write {section}.{k} to {path.name}")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".config_", suffix=".ini")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


# Terminal escapes (colours, cursor moves, titles) and stray control bytes:
# the console and log views show plain text.
_TERMINAL_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\|[ -/]*[0-~])"
                             r"|[\x00-\x08\x0b-\x1f\x7f]")


def plain_line(raw: bytes) -> str:
    """One output line as text: a progress meter rewritten with \\r keeps its
    final state, terminal codes go."""
    line = raw.decode("utf-8", errors="replace").rstrip("\r\n").rstrip("\r").rsplit("\r", 1)[-1]
    return _TERMINAL_CODES.sub("", line)


def tail_file(path: Path, lines: int) -> str:
    """Last `lines` lines of a file, read backwards in blocks."""
    block, data = 64 * 1024, b""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        while pos > 0 and data.count(b"\n") <= lines:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            data = f.read(step) + data
    return "\n".join(plain_line(l) for l in data.rstrip(b"\n").split(b"\n")[-lines:])


# ── long-running jobs ────────────────────────────────────────────────────────
# Service actions and git pull run in their own process group. A reader
# thread owns the pipe, so the job always runs to completion and releases its
# claim even when the browser that started it goes away mid-way.

_claims: Dict[str, dict] = {}
_last: Dict[str, dict] = {}  # key -> how the most recent job ended
_claims_lock = threading.Lock()


def _overlaps(a: str, b: str) -> bool:
    pa, pb = Path(a), Path(b)
    return pa == pb or pa in pb.parents or pb in pa.parents


def _claim(key: str, action: str, email: str, path: Optional[str] = None) -> None:
    """Take the lock for key. A job that works on files (path) also waits for
    any other job in the same tree: a git pull must not change the sources a
    restart is installing from or building."""
    with _claims_lock:
        held = _claims.get(key)
        if held:
            raise HTTPException(status_code=409, detail=f"{key} is busy: {held['action']} started by {held['by']}.")
        if path:
            for other_key, other in _claims.items():
                if other.get("path") and _overlaps(path, other["path"]):
                    raise HTTPException(status_code=409, detail=(
                        f"{other_key} is busy: {other['action']} started by {other['by']} in {other['path']}. "
                        "Wait for it to finish."))
        _claims[key] = {"action": action, "by": email, "since": int(time.time()), "path": path}


def _release(key: str, result: Optional[dict] = None) -> None:
    with _claims_lock:
        _claims.pop(key, None)
        if result:
            _last[key] = result


def _busy(key: str) -> Optional[dict]:
    with _claims_lock:
        held = _claims.get(key)
        return {k: held[k] for k in ("action", "by", "since")} if held else None


def _last_result(key: str) -> Optional[dict]:
    with _claims_lock:
        last = _last.get(key)
        return dict(last) if last else None


def _kill_group(proc, sig=_signal.SIGTERM) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass


class Job:
    _END = object()

    def __init__(self, key: str, action: str, email: str, argv: List[str], env: Dict[str, str], timeout: int,
                 redact: str = "", cleanup: Optional[str] = None):
        self.key, self.action, self.email = key, action, email
        self.timeout, self.redact, self.cleanup = timeout, redact, cleanup
        self.queue: "queue.SimpleQueue" = queue.SimpleQueue()
        self.returncode: Optional[int] = None
        self.started = time.time()
        self.proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     env=env, start_new_session=True)
        threading.Thread(target=self._pump, name=f"job-{key}", daemon=True).start()

    def _pump(self) -> None:
        timed_out = threading.Event()

        def expire():
            timed_out.set()
            _kill_group(self.proc, _signal.SIGKILL)

        timer = threading.Timer(self.timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = plain_line(raw)
                self.queue.put(line.replace(self.redact, "***") if self.redact else line)
            rc = self.proc.wait()
            if timed_out.is_set():
                self.queue.put(f"Timed out after {self.timeout}s.")
                rc = -1
            self.returncode = rc
        finally:
            timer.cancel()
            self.proc.stdout.close()
            if self.cleanup:
                Path(self.cleanup).unlink(missing_ok=True)
            _git_revisions.clear()
            now = time.time()
            _release(self.key, {"action": self.action, "by": self.email, "at": int(now),
                                "seconds": round(now - self.started, 1),
                                "returncode": -1 if self.returncode is None else self.returncode})
            self.queue.put(self._END)

    def lines(self, heartbeat: Optional[float] = None):
        """Output lines; None every `heartbeat` seconds of silence when asked."""
        while True:
            try:
                item = self.queue.get(timeout=heartbeat)
            except queue.Empty:
                yield None
                continue
            if item is self._END:
                return
            yield item


def _respond(request: Request, job: Job, extra: dict):
    """NDJSON stream for clients that ask for it, one JSON document otherwise."""
    if "application/x-ndjson" in request.headers.get("accept", ""):
        def stream():
            # Pings keep a quiet job's stream alive and let the client spot a dead
            # one; the first says this manager sends them.
            yield json.dumps({"type": "ping"}) + "\n"
            for line in job.lines(heartbeat=JOB_HEARTBEAT_SECONDS):
                yield json.dumps({"type": "line", "text": line} if line is not None else {"type": "ping"}) + "\n"
            yield json.dumps({"type": "exit", "returncode": job.returncode, **extra}) + "\n"
        return StreamingResponse(stream(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
    output = "\n".join(job.lines()).strip()
    return {**extra, "output": output, "returncode": job.returncode}


def _start_job(key: str, action: str, email: str, argv: List[str], env: Dict[str, str], timeout: int,
               path: Optional[str] = None, **kw) -> Job:
    # The cleanup file (a credentials helper) goes whenever the job doesn't run.
    try:
        _claim(key, action, email, path)
    except HTTPException:
        if kw.get("cleanup"):
            Path(kw["cleanup"]).unlink(missing_ok=True)
        raise
    try:
        return Job(key, action, email, argv, env, timeout, **kw)
    except OSError as exc:
        _release(key)
        if kw.get("cleanup"):
            Path(kw["cleanup"]).unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"Could not start {action}: {exc}") from exc


def _service_script(cfg, service: str) -> str:
    script = _section(cfg, "scripts").get(service, "")
    if not script or not Path(script).is_file():
        raise HTTPException(status_code=400, detail=f"scripts.{service} not found: {script or '(not set)'}")
    if not _section(cfg, service).get("dir", ""):
        raise HTTPException(status_code=400, detail=f"{service}.dir not set in config.ini")
    entry = _section(cfg, service).get("entry", "")
    if entry and not ENTRY_RE.match(entry):
        raise HTTPException(status_code=400, detail=f"{service}.entry must look like module:app in config.ini")
    return script


ACTION_TIMEOUTS = {"start": 600, "stop": 60, "restart": 900}


# ── routes ───────────────────────────────────────────────────────────────────

# Bumped when the HTTP API changes, so the UI can still drive managers that
# have not been redeployed yet (no "api" field means version 1).
API_VERSION = 5  # 3: the terminal is an interactive shell on a pseudo-terminal (/ws/pty); 4: job streams ping;
# 5: shells outlive the window (/api/terminal/sessions, resume by session id)
JOB_HEARTBEAT_SECONDS = 10


@app.get("/health")
def health():
    return {"status": "healthy", "api": API_VERSION}


# CPU and memory history for the service cards' trend lines: one sample per service every
# HISTORY_EVERY seconds, the last HISTORY_LEN kept (10 minutes). Started at
# boot; the first overview call starts it too when the module is imported.
HISTORY_EVERY = 10
HISTORY_LEN = 60
_history: Dict[str, deque] = {svc: deque(maxlen=HISTORY_LEN) for svc in SERVICES}  # (cpu %, mem %)
_sampler_started = threading.Event()


def _sample_forever() -> None:
    while True:
        try:
            cfg = read_config()
            pids = {svc: service_pids(_section(cfg, svc).get("dir", ""), svc)[1] for svc in SERVICES}
            for svc, st in proc_stats(pids).items():
                _history[svc].append((st["cpu"] or 0.0, st["mem"] or 0.0))
        except HTTPException as exc:
            # A missing or broken config.ini: said once per change, not with a traceback every tick.
            if exc.detail != getattr(_sample_forever, "last_problem", None):
                logger.warning("Resource sampler paused: %s", exc.detail)
                _sample_forever.last_problem = exc.detail
        except Exception:
            logger.exception("Resource sampler tick failed")
        time.sleep(HISTORY_EVERY)


def _ensure_sampler() -> None:
    if not _sampler_started.is_set():
        _sampler_started.set()
        threading.Thread(target=_sample_forever, name="resource-sampler", daemon=True).start()


@_protected.get("/api/overview")
def overview():
    """Everything the panel shows in one call: per-service config, process
    state and any action in progress, plus host vitals."""
    _ensure_sampler()
    cfg = read_config()
    sections = {svc: _section(cfg, svc) for svc in SERVICES}
    pids = {svc: service_pids(sec.get("dir", ""), svc) for svc, sec in sections.items()}
    stats = proc_stats({svc: server for svc, (_, server) in pids.items()})
    services = {
        svc: {"name": sec.get("name", ""), "port": service_port(sec.get("dir", ""), svc, sec), "dir": sec.get("dir", ""),
              "running": pids[svc][0] is not None, "pid": pids[svc][1], **stats[svc], "busy": _busy(svc),
              "last": _last_result(svc), "rev": git_revision(sec.get("dir", "")),
              # Ends with the reading shown next to it, so line and number agree.
              "history": {"cpu": [*(c for c, _ in _history[svc]), stats[svc]["cpu"] or 0.0],
                          "mem": [*(m for _, m in _history[svc]), stats[svc]["mem"] or 0.0],
                          "every": HISTORY_EVERY}}
        for svc, sec in sections.items()
    }
    return {"services": services, "git": _busy("git"), "git_last": _last_result("git"),
            "host": host_stats([sec.get("dir", "") for sec in sections.values()])}


def _action_route(action: str):
    def run(service: str, request: Request, email: str = Depends(require_admin)):
        validate_service(service)
        cfg = read_config()
        script = _service_script(cfg, service)
        logger.info("%s requested %s %s", email, action, service)
        svc_dir = str(Path(_section(cfg, service)["dir"]).resolve())
        job = _start_job(service, action, email, ["bash", script, action], {**CHILD_ENV, **_script_env(cfg, service)},
                         ACTION_TIMEOUTS[action], path=svc_dir)
        return _respond(request, job, {"service": service, "action": action})
    run.__name__ = f"{action}_service"
    return run


for _action in ACTION_TIMEOUTS:
    _protected.add_api_route(f"/api/{_action}/{{service}}", _action_route(_action), methods=["POST"])


@_protected.get("/api/logs/{service}")
def logs(service: str, lines: int = Query(200, ge=1, le=5000), stamp: str = Query("", max_length=128)):
    """Last lines of the service log. stamp identifies what the caller already
    has: when the file hasn't changed since, only {"unchanged": true} is sent."""
    validate_service(service)
    log_file = log_file_for(_section(read_config(), service).get("dir", ""), service)
    if not log_file or not log_file.is_file():
        return {"service": service, "logs": "", "missing": str(log_file or "(service dir not set)")}
    try:
        st = log_file.stat()
        current = f"{log_file.name}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{lines}"
        if stamp == current:
            return {"service": service, "unchanged": True, "stamp": current}
        return {"service": service, "logs": tail_file(log_file, lines), "stamp": current}
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Cannot read {log_file}: {exc}") from exc


@_protected.get("/api/scripts")
def list_scripts():
    cfg = read_config()
    dirs = {str(Path.home())}
    for svc in SERVICES:
        d = _section(cfg, svc).get("dir", "").strip()
        if d and Path(d).is_dir():
            dirs.add(d)
    scripts = {}
    for d in dirs:
        for path in Path(d).glob("*.sh"):
            if path.is_file():
                scripts[str(path)] = {"name": path.name, "path": str(path), "cmd": f"bash {shlex.quote(str(path))}"}
    # Ready-made commands for the managed services, built from config.ini so
    # they point at the right folder whatever the terminal's working directory.
    services = []
    for svc in SERVICES:
        sec = _section(cfg, svc)
        svc_dir, label = sec.get("dir", "").strip(), sec.get("name") or svc.capitalize()
        if not svc_dir:
            continue
        q_dir = shlex.quote(svc_dir)
        services.append({"name": f"{label}: go to folder", "cmd": f"cd {q_dir}"})
        script = _section(cfg, "scripts").get(svc, "").strip()
        if script and Path(script).is_file():
            services.append({"name": f"{label}: health check", "cmd": f"APP_DIR={q_dir} bash {shlex.quote(script)} status"})
        log = shlex.quote(str(log_file_for(svc_dir, svc)))
        services.append({"name": f"{label}: follow log", "cmd": f"tail -n 100 -F {log} | colorlog"})
        services.append({"name": f"{label}: last 100 log lines", "cmd": f"tail -n 100 {log} | colorlog"})
        services.append({"name": f"{label}: recent errors",
                         "cmd": f"grep -iE 'error|exception|traceback' {log} | tail -n 30 | colorlog"})
    return {"scripts": sorted(scripts.values(), key=lambda s: (s["name"], s["path"])), "services": services}


_repo_cache: Dict[Tuple[str, ...], Tuple[float, List[str]]] = {}
REPO_CACHE_TTL = 120


@_protected.get("/api/repos")
def list_repos(refresh: bool = False):
    cfg = read_config()
    bases = tuple(sorted(p for p in (v.strip() for v in _section(cfg, "search_paths").values()) if p and Path(p).is_dir()))
    bases = bases or (str(Path.home()),)
    hit = _repo_cache.get(bases)
    if hit and hit[0] > time.monotonic() and not refresh:
        return {"repos": hit[1]}
    repos = set()
    for base in bases:
        try:
            result = subprocess.run(
                ["find", base, "-maxdepth", "5", "(", "-name", "node_modules", "-o", "-name", ".venv", "-o", "-name", "venv", ")",
                 "-prune", "-o", "-name", ".git", "-type", "d", "-print", "-prune"],
                capture_output=True, text=True, timeout=15,
            )
            repos.update(str(Path(l.strip()).parent) for l in result.stdout.splitlines() if l.strip())
        except subprocess.TimeoutExpired:
            logger.warning("Repo scan under %s timed out", base)
    _repo_cache[bases] = (time.monotonic() + REPO_CACHE_TTL, sorted(repos))
    return {"repos": _repo_cache[bases][1]}


@_protected.get("/api/service-directories")
def list_service_directories():
    if not SERVICE_DIRS_FILE.is_file():
        return {svc: [] for svc in SERVICES}
    try:
        data = json.loads(SERVICE_DIRS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="service_directories.json is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=500, detail="service_directories.json must hold a JSON object.")
    result = {}
    for svc in SERVICES:
        out = []
        for entry in data.get(svc) or []:
            path = str(entry.get("path") or "").strip() if isinstance(entry, dict) else ""
            if path:
                out.append({"path": path, "label": entry.get("label") or path, "notes": entry.get("notes", ""),
                            "port": entry.get("port"), "entry": entry.get("entry", ""), "exists": Path(path).is_dir()})
        result[svc] = out
    return result


class ServiceDirUpdate(BaseModel):
    dir: str = Field(..., min_length=1, max_length=1024)
    port: Optional[int] = Field(None, ge=1, le=65535)
    entry: Optional[str] = Field(None, max_length=128)


@_protected.post("/api/service/{service}/dir")
def update_service_dir(service: str, body: ServiceDirUpdate, email: str = Depends(require_admin)):
    validate_service(service)
    cfg = read_config()
    resolved = Path(body.dir.strip()).resolve()
    if not resolved.is_dir():
        raise HTTPException(status_code=400, detail=f"Directory does not exist: {body.dir}")
    if not within_roots(resolved, allowed_roots(cfg)):
        raise HTTPException(status_code=400, detail="Directory is outside the configured search_paths / home directory.")
    if body.entry and not ENTRY_RE.match(body.entry):
        raise HTTPException(status_code=400, detail="entry must look like module:app")
    # The pid file lives in the service directory: switching while the old
    # process runs would orphan it where this panel can no longer stop it.
    _claim(service, "switch directory", email)
    try:
        cfg = read_config()
        if read_pid(_section(cfg, service).get("dir", ""), service):
            raise HTTPException(status_code=409, detail=f"Stop {service} before switching its directory.")
        values = {"dir": str(resolved)}
        if body.port:
            values["port"] = str(body.port)
        if body.entry:
            values["entry"] = body.entry
        # A different directory almost always means a different app module;
        # never carry the previous one over silently.
        try:
            update_config(CONFIG_FILE, service, values, remove=() if body.entry else ("entry",))
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not write {CONFIG_FILE.name}: {exc}") from exc
    finally:
        _release(service)
    logger.info("%s set %s dir to %s", email, service, resolved)
    return {"success": True, "service": service, "dir": str(resolved),
            "port": service_port(str(resolved), service, _section(read_config(), service))}


def _make_askpass(username: str, password: str, directory: Optional[str] = None) -> str:
    """0700 GIT_ASKPASS helper; the caller deletes it."""
    content = (
        "#!/usr/bin/env python3\nimport sys\n"
        "prompt = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        f"print({username!r} if 'username' in prompt.lower() else {password!r})\n"
    )
    fd, path = tempfile.mkstemp(prefix="askpass_", suffix=".py", dir=directory)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    os.chmod(path, stat.S_IRWXU)
    return path


def _repo_credentials(cfg) -> Tuple[str, str]:
    repo = _section(cfg, "repo")
    return (os.environ.get("REPO_USERNAME") or repo.get("username", ""),
            os.environ.get("REPO_PASSWORD") or repo.get("password", ""))


class GitPullRequest(BaseModel):
    dir: Optional[str] = Field(None, max_length=1024)


@_protected.post("/api/gitpull")
def gitpull(request: Request, body: GitPullRequest = GitPullRequest(), email: str = Depends(require_admin)):
    cfg = read_config()
    repo_dir = (body.dir or _section(cfg, "repo").get("dir", "")).strip()
    if not repo_dir:
        raise HTTPException(status_code=400, detail="No target directory. Pass dir or set repo.dir in config.ini.")
    target = Path(repo_dir).resolve()
    if body.dir and not within_roots(target, allowed_roots(cfg)):
        raise HTTPException(status_code=400, detail="Repository is outside the configured search_paths / home directory.")
    if not (target / ".git").exists():
        raise HTTPException(status_code=400, detail=f"Not a git repository: {repo_dir}")
    env = {**CHILD_ENV, "GIT_TERMINAL_PROMPT": "0"}
    username, password = _repo_credentials(cfg)
    askpass = _make_askpass(username, password) if username and password else None
    if askpass:
        env["GIT_ASKPASS"] = askpass
    logger.info("%s requested git pull in %s", email, target)
    job = _start_job("git", "git pull", email, ["git", "-C", str(target), "pull", "--ff-only"], env, 180,
                     path=str(target), redact=password, cleanup=askpass)
    return _respond(request, job, {"dir": str(target)})


@_protected.post("/api/terminal/ticket")
def terminal_ticket(email: str = Depends(require_admin)):
    return {"ticket": _mint_ticket(email), "expires_in": TICKET_TTL}


app.include_router(_protected)


# ── TERMINAL ─────────────────────────────────────────────────────────────────
# A real login shell on a pseudo-terminal, the same thing an SSH client such
# as PuTTY gets: full-screen programs (vim, top, less), prompts that read the
# keyboard (sudo, passwords, REPLs), job control, the shell's own Tab
# completion and history, window resizing. Binary WebSocket frames carry raw
# bytes both ways; text frames carry JSON control messages.
#
# A shell outlives its browser window: closing the terminal, a reload or a
# dropped connection only detaches it, and the same person can pick it up
# again (output that came meanwhile is replayed) for TERMINAL_KEEP_SECONDS.
# It ends when its shell exits, when the person closes its pane, or after
# TERMINAL_IDLE_SECONDS without input or output.

TERMINAL_IDLE = int(os.environ.get("TERMINAL_IDLE_SECONDS", "1800"))
TERMINAL_KEEP = int(os.environ.get("TERMINAL_KEEP_SECONDS", "1800"))
TERMINAL_MAX_SESSIONS = int(os.environ.get("TERMINAL_MAX_SESSIONS", "20"))
PTY_READ = 64 * 1024
MAX_INPUT_FRAME = 64 * 1024
REPLAY_BYTES = 1024 * 1024  # output kept per shell for whoever attaches next
HANGUP_GRACE = 3
SWEEP_SECONDS = 5


# Colours for every session, as most desktop terminals ship them. Nothing
# here touches the user's own files, and nothing overrides what they set.
#
# colorlog: log lines with the level picked out (errors red, warnings yellow,
# INFO green, DEBUG grey, timestamps dimmed). A file of its own so it works
# in any shell and in pipes: tail -f app.log | colorlog
_COLORLOG = r"""#!/bin/sh
exec awk '
BEGIN { R = "\033[0m" }
{
  line = $0; ts = ""; rest = line
  if (match(line, /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][T ][0-9:.,]+([+-][0-9][0-9]:?[0-9][0-9])?/)) {
    ts = "\033[2m" substr(line, 1, RLENGTH) R; rest = substr(line, RLENGTH + 1)
  }
  if (rest ~ /CRITICAL|FATAL|ERROR|Traceback|Exception|[A-Za-z]Error:|FAILED/) rest = "\033[31m" rest R
  else if (rest ~ /WARN/) rest = "\033[33m" rest R
  else {
    gsub(/INFO/, "\033[32m&" R, rest); gsub(/DEBUG/, "\033[90m&" R, rest)
    gsub(/\[supervisor\]/, "\033[35m&" R, rest)
  }
  print ts rest; fflush()
}' "$@"
"""
# bash gets this as its rc file: it reads the same login files `bash -l`
# would, then adds colour defaults only where those files left none.
_BASH_RC = r"""[ -r /etc/profile ] && . /etc/profile
if [ -r ~/.bash_profile ]; then . ~/.bash_profile
elif [ -r ~/.bash_login ]; then . ~/.bash_login
elif [ -r ~/.profile ]; then . ~/.profile
fi
case ":$PATH:" in *":$__SM_BIN:"*) ;; *) PATH="$__SM_BIN:$PATH" ;; esac
unset __SM_BIN
if [ -z "${LS_COLORS:-}" ] && command -v dircolors >/dev/null 2>&1; then eval "$(dircolors -b)"; fi
alias ls >/dev/null 2>&1 || alias ls='ls --color=auto'
alias grep >/dev/null 2>&1 || alias grep='grep --color=auto'
alias egrep >/dev/null 2>&1 || alias egrep='grep -E --color=auto'
alias fgrep >/dev/null 2>&1 || alias fgrep='grep -F --color=auto'
diff --color=auto /dev/null /dev/null >/dev/null 2>&1 && { alias diff >/dev/null 2>&1 || alias diff='diff --color=auto'; }
ip -color=auto -V >/dev/null 2>&1 && { alias ip >/dev/null 2>&1 || alias ip='ip -color=auto'; }
# The prompt is just the folder: the tab bar already names the server.
PS1='\[\e[1;34m\]\w\[\e[0m\]\$ '
# Shell integration (OSC 133, as VS Code and Windows Terminal use): invisible
# marks where the prompt ends and where a command starts running, so the
# browser terminal knows which text is the command being typed and can offer
# editor-style selection on it. Output and full-screen programs are untouched.
# OSC 7 reports the working directory at every prompt, so a duplicated tab
# opens where this one is.
case "$PS1" in *'133;B'*) ;; *) PS1='\[\e]133;A\a\e]7;file://\h${PWD}\a\]'"$PS1"'\[\e]133;B\a\]' ;; esac
case "${PS0:-}" in *'133;C'*) ;; *) PS0='\e]133;C\a'"${PS0:-}" ;; esac
# Output that ends without a newline (cat of such a file) would leave the
# prompt glued to its last line. As zsh does: mark it with an inverse % and
# start the prompt on a fresh line. At column 0 the padding just fills the
# line and \r\e[K wipes it, so nothing shows.
# A program that crashed or was killed can leave the terminal in a mode
# meant only for it. At a prompt nothing full-screen runs, so undo those:
# back to the main screen (1047 leaves the cursor alone), the normal
# character set (binary output can switch to line drawing), plain colours,
# insert mode off, line wrap on, cursor shown, mouse reporting off, normal
# cursor keys and keypad, the whole screen as the scroll region.
__sm_fresh_line() {
  local rc=$?
  printf '\033[?1047l\033(B\017\033[0m\033[4l\033[?7h\033[?25h\033[?1000;1002;1003;1005;1006;1015;1004l\033[?1l\033>\0337\033[r\0338'
  # The width right now: COLUMNS lags behind a window resized while the command ran.
  local cols=${COLUMNS:-80} size
  size=$(stty size 2>/dev/null) && cols=${size#* }
  printf '\033[7m%%\033[0m%*s\r\033[K' "$(( cols - 1 ))" ''
  return $rc
}
case "${PROMPT_COMMAND:-}" in *__sm_fresh_line*) ;; *) PROMPT_COMMAND="__sm_fresh_line${PROMPT_COMMAND:+;$PROMPT_COMMAND}" ;; esac
# cls as in Windows: clears the screen and the scrollback.
if ! type cls >/dev/null 2>&1; then cls() { printf '\033[H\033[2J\033[3J'; }; fi
# Not started as a login shell (the rc file above stands in for that), so
# logout would refuse; it ends the session like exit.
logout() { exit "$@"; }
"""


def _write_private(path: Path, text: str, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _login_shell() -> str:
    try:
        shell = pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        shell = ""
    if not shell or not os.access(shell, os.X_OK) or shell.endswith(("nologin", "false")):
        shell = shutil.which("bash") or "/bin/sh"
    return shell


def _clamp(value, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _set_size(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def _start_dir(requested: str, home: str) -> str:
    """The directory a new terminal starts in: the one asked for (a tab being
    duplicated) when it is an existing folder this user can enter, else home."""
    for candidate in (requested, urllib.parse.unquote(requested)):
        if candidate and os.path.isabs(candidate) and os.path.isdir(candidate) and os.access(candidate, os.X_OK):
            return os.path.realpath(candidate)
    return home


class _PtySession:
    def __init__(self, rows: int, cols: int, cwd: str = ""):
        self.shell = _login_shell()
        self.state = tempfile.mkdtemp(prefix="term_")
        env = {k: v for k, v in CHILD_ENV.items() if not k.startswith("REPO_") and k not in ("COLUMNS", "LINES")}
        env.update({"TERM": "xterm-256color", "COLORTERM": "truecolor", "SHELL": self.shell,
                    "TERM_PROGRAM": "server-manager", "HOME": env.get("HOME") or str(Path.home())})
        env.setdefault("LANG", "C.UTF-8")
        try:
            username, password = _repo_credentials(read_config())
        except HTTPException:
            username = password = ""
        if username and password:
            env["GIT_ASKPASS"] = _make_askpass(username, password, self.state)
        tools = Path(self.state, "bin")
        tools.mkdir(mode=0o700)
        _write_private(tools / "colorlog", _COLORLOG, 0o700)
        env["PATH"] = f"{tools}:{env.get('PATH') or os.defpath}"
        if os.path.basename(self.shell) == "bash":
            rc = Path(self.state, "bashrc")
            _write_private(rc, _BASH_RC, 0o600)
            env["__SM_BIN"] = str(tools)
            argv = [self.shell, "--rcfile", str(rc), "-i"]
        else:
            argv = [self.shell, "-l"]
        master, slave = os.openpty()
        try:
            _set_size(master, rows, cols)
            # The shell gets a session of its own (setsid, done by subprocess
            # itself, so nothing runs between fork and exec), and reopening the
            # terminal device as that session's leader makes it the controlling
            # terminal: Ctrl+C, Ctrl+Z and job control reach the right processes.
            tty = os.ttyname(slave)
            self.proc = subprocess.Popen(["/bin/sh", "-c", 'tty=$1; shift; exec "$@" <"$tty" >"$tty" 2>&1', "sh", tty, *argv],
                                         stdin=slave, stdout=slave, stderr=slave, cwd=_start_dir(cwd, env["HOME"]), env=env,
                                         close_fds=True, start_new_session=True)
        except BaseException:
            os.close(master)
            shutil.rmtree(self.state, ignore_errors=True)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.fd = master
        self.closed = False

    def resize(self, rows: int, cols: int) -> None:
        try:
            _set_size(self.fd, rows, cols)  # the kernel sends SIGWINCH to the foreground job
        except OSError:
            pass

    def exit_status(self) -> Optional[Tuple[int, Optional[str]]]:
        """(exit code, signal name when a signal ended the shell); None while it runs.
        A shell that ran `exit` after an interrupted command also reports 130,
        so only the signal tells a kill from an ordinary exit."""
        rc = self.proc.poll()
        if rc is None:
            return None
        if rc >= 0:
            return rc, None
        try:
            name = _signal.Signals(-rc).name
        except ValueError:
            name = f"signal {-rc}"
        return 128 - rc, name

    def hangup(self) -> None:
        """Close the terminal as a dropped SSH connection does: SIGHUP to the
        shell and its jobs now, SIGKILL for whatever still ignores it after
        HANGUP_GRACE. Jobs started with nohup or disown keep running. Never
        blocks, and needs no event loop, so it holds during server shutdown."""
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self.fd)
        except OSError:
            pass
        if self.proc.poll() is None:
            _kill_group(self.proc, _signal.SIGHUP)
        threading.Thread(target=self._reap, name=f"pty-reap-{self.proc.pid}", daemon=True).start()

    def _reap(self) -> None:
        try:
            self.proc.wait(HANGUP_GRACE)
        except subprocess.TimeoutExpired:
            _kill_group(self.proc, _signal.SIGKILL)
            self.proc.wait()
        shutil.rmtree(self.state, ignore_errors=True)


async def _wait_fd(fd: int, writable: bool = False) -> None:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    add, remove = (loop.add_writer, loop.remove_writer) if writable else (loop.add_reader, loop.remove_reader)
    add(fd, lambda: ready.done() or ready.set_result(None))
    try:
        await ready
    finally:
        remove(fd)


async def _write_all(fd: int, data: bytes) -> bool:
    """Write everything, waiting while the terminal's input buffer is full (a
    large paste). False once the shell side is gone."""
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view):]
        except BlockingIOError:
            await _wait_fd(fd, writable=True)
        except OSError:
            return False
    return True


_ALT_SCREEN = re.compile(rb"\x1b\[\?(?:1049|1047|47)([hl])")


class _Live:
    """A shell and whoever is looking at it. A thread of its own reads the
    terminal whether or not a browser is attached, so programs never stall
    on a full pipe, and keeps the last REPLAY_BYTES of output."""

    def __init__(self, email: str, pty: "_PtySession", rows: int, cols: int):
        self.id = secrets.token_urlsafe(18)
        self.email = email
        self.pty = pty
        self.rows, self.cols = rows, cols
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.total = 0           # bytes of output since the shell started; offsets count these
        self.alt = False         # a full-screen program (vim, top, less) has the screen
        self.sizes = [(0, rows, cols)]   # (output offset, rows, cols): the size each stretch of output was drawn at
        self.sink = None         # (loop, queue, token) of the attached browser
        self.opened = self.last_active = self.detached_at = time.monotonic()
        self.ending = ""         # set when this side ends it: close, idle, kept
        threading.Thread(target=self._read, name=f"pty-{pty.proc.pid}", daemon=True).start()

    def _read(self) -> None:
        fd = self.pty.fd
        while True:
            try:
                ready, _, _ = select.select([fd], [], [], 1.0)
                if not ready:
                    continue
                data = os.read(fd, PTY_READ)
            except BlockingIOError:
                continue
            except (OSError, ValueError):
                break  # EIO: the shell and everything it started closed the terminal; EBADF: hung up
            if not data:
                break
            modes = _ALT_SCREEN.findall(data)
            with self.lock:
                self.buf += data
                self.total += len(data)
                if len(self.buf) > 2 * REPLAY_BYTES:
                    del self.buf[:len(self.buf) - REPLAY_BYTES]
                    start = self.total - len(self.buf)
                    while len(self.sizes) > 1 and self.sizes[1][0] <= start:
                        self.sizes.pop(0)
                if modes:
                    self.alt = modes[-1] == b"h"
                self.last_active = time.monotonic()
                sink = self.sink
            if sink:
                _deliver(sink, data)
        self._finished()

    def _finished(self) -> None:
        ended = None
        for _ in range(50):  # the terminal closed; the shell exits within moments
            ended = self.pty.exit_status()
            if ended is not None or self.ending:
                break
            time.sleep(0.02)
        with _sessions_lock:
            _sessions.pop(self.id, None)
            if not self.ending:
                # Exited by itself: whoever comes back to it is told, and starts afresh.
                _ended[self.id] = (self.email, time.monotonic())
                while len(_ended) > 500:
                    _ended.popitem(last=False)
        with self.lock:
            sink, self.sink = self.sink, None
        code, killed_by = ended or (None, None)
        if sink:
            if self.ending == "idle":
                _deliver(sink, ("close", 4408, f"Closed after {_duration(TERMINAL_IDLE)} idle"))
            elif self.ending != "close":
                _deliver(sink, ("exit", {"type": "exit", "code": code, "signal": killed_by}))
        self.pty.hangup()
        logger.info("Terminal of %s ended (%s) after %s", self.email, self.ending or "shell exited",
                    _duration(int(time.monotonic() - self.opened)))

    def resize(self, rows: int, cols: int) -> None:
        with self.lock:
            if (rows, cols) == (self.rows, self.cols):
                return
            self.rows, self.cols = rows, cols
            self.sizes.append((self.total, rows, cols))
            if len(self.sizes) > 1000:
                del self.sizes[:500]
        self.pty.resize(rows, cols)

    def end(self, why: str) -> None:
        if not self.ending:
            self.ending = why
        self.pty.hangup()

    def attach(self, loop, queue_, token, offset: Optional[int]):
        """Become the one browser this shell talks to. Returns the output it
        missed: just what came after `offset` when that is still kept, else
        everything kept (replay 'full', from the start of a line), as
        (rows, cols, bytes) stretches: each drawn at the size it was made at."""
        with self.lock:
            start = self.total - len(self.buf)
            if offset is not None and start <= offset <= self.total:
                mode, at = "delta", offset
                parts = [(self.rows, self.cols, bytes(self.buf[offset - start:]))]
            else:
                cut = self.buf.find(b"\n") + 1 if start > 0 else 0
                mode, at = "full", start + cut
                parts = []
                for i, (pos, rows, cols) in enumerate(self.sizes):
                    end = self.sizes[i + 1][0] if i + 1 < len(self.sizes) else self.total
                    lo, hi = max(pos, at), end
                    if hi > lo or (not parts and i + 1 == len(self.sizes)):
                        parts.append((rows, cols, bytes(self.buf[lo - start:hi - start])))
            previous, self.sink = self.sink, (loop, queue_, token)
            alt = self.alt
        if previous:
            _deliver(previous, ("close", 4409, "Opened in another window"))
        return parts, mode, at, alt

    def detach(self, token) -> None:
        with self.lock:
            if self.sink and self.sink[2] is token:
                self.sink = None
                self.detached_at = time.monotonic()

    def cwd(self) -> str:
        try:
            return os.readlink(f"/proc/{self.pty.proc.pid}/cwd")
        except OSError:
            return ""


def _deliver(sink, item) -> None:
    loop, queue_, _ = sink
    try:
        loop.call_soon_threadsafe(queue_.put_nowait, item)
    except RuntimeError:
        pass  # that browser's event loop is gone


_sessions: Dict[str, _Live] = {}
_ended: "OrderedDict[str, Tuple[str, float]]" = OrderedDict()   # shells that exited by themselves
_sessions_lock = threading.Lock()
_starting = 0   # shells being started, counted against the cap
_sweeper: Optional[threading.Thread] = None


def _sweep() -> None:
    """End shells nobody has used for TERMINAL_IDLE, and shells nobody has
    looked at for TERMINAL_KEEP."""
    while True:
        time.sleep(SWEEP_SECONDS)
        now = time.monotonic()
        with _sessions_lock:
            live = list(_sessions.values())
            for sid in [k for k, (_, at) in _ended.items() if now - at > max(TERMINAL_KEEP, 60)]:
                _ended.pop(sid, None)
        for s in live:
            if now - s.last_active > TERMINAL_IDLE:
                s.end("idle")
            elif s.sink is None and now - s.detached_at > TERMINAL_KEEP:
                s.end("kept")


def _start_sweeper() -> None:
    global _sweeper
    with _sessions_lock:
        if _sweeper is None:
            _sweeper = threading.Thread(target=_sweep, name="pty-sweep", daemon=True)
            _sweeper.start()


@atexit.register
def _hang_up_all() -> None:
    """The manager is going away: its shells go with it, as with a closed SSH connection."""
    with _sessions_lock:
        live = list(_sessions.values())
    for s in live:
        s.end("close")


@app.get("/api/terminal/sessions")
def terminal_sessions(email: str = Depends(require_admin)):
    """This person's shells that no window is showing, newest first: another
    browser (or one that lost its saved layout) can take them up again."""
    now = time.monotonic()
    with _sessions_lock:
        mine = [s for s in _sessions.values() if s.email == email and s.sink is None]
    mine.sort(key=lambda s: s.detached_at, reverse=True)
    return {"keep": TERMINAL_KEEP, "sessions": [
        {"id": s.id, "cwd": s.cwd(), "idle": int(now - s.last_active), "away": int(now - s.detached_at)} for s in mine]}


@app.websocket("/ws/pty")
async def terminal_ws(websocket: WebSocket):
    """Query: ticket (from POST /api/terminal/ticket), rows, cols, cwd (where a
    new shell starts; home when missing or not a folder), and to pick up a
    shell again: session (its id) and offset (output bytes already shown;
    leave out for a fresh screen).
    Client → server: binary frames are keyboard input; text frames are JSON
    {"type": "resize", "rows", "cols"}, {"type": "ping", "t"} (answered with
    pong) and {"type": "close"} (end the shell: its pane was closed).
    Server → client: JSON {"type": "ready", "session", "resumed", "replay"
    (none|delta|full), "offset", "cwd", "keep", "shell", "user", "host", "home"}
    first, then the missed output (a fresh screen gets it as {"type": "size", "rows",
    "cols"} + binary stretches, ended by {"type": "replayed"}), then binary terminal output; {"type": "exit",
    "code", "signal"} when the shell ends by itself; {"type": "gone"} when the
    shell asked for had already exited (instead of ready).
    Closing the socket any other way leaves the shell running.
    Close codes: 4401 bad ticket, 4408 idle, 4409 opened in another window,
    4429 too many sessions."""
    await websocket.accept()
    email = _redeem_ticket(websocket.query_params.get("ticket", ""))
    if not email:
        await websocket.close(code=4401, reason="Not authorized")
        return
    rows = _clamp(websocket.query_params.get("rows"), 2, 500, 24)
    cols = _clamp(websocket.query_params.get("cols"), 10, 1000, 80)
    sid = websocket.query_params.get("session", "")[:64]
    raw_offset = websocket.query_params.get("offset", "")
    offset = int(raw_offset) if raw_offset.isdigit() else None
    global _starting
    with _sessions_lock:
        live = _sessions.get(sid) if sid else None
        if live and live.email != email:
            live = None  # someone else's: not even its existence is told
        gone = bool(sid) and live is None and _ended.get(sid, ("",))[0] == email
        full = live is None and not gone and len(_sessions) + _starting >= TERMINAL_MAX_SESSIONS
        if live is None and not gone and not full:
            _starting += 1  # holds a place, so a burst can't slip under the cap
    if gone:
        await websocket.send_text(json.dumps({"type": "gone"}))
        await websocket.close(code=1000, reason="Shell exited")
        return
    if full:
        await websocket.close(code=4429, reason=f"This server already has {TERMINAL_MAX_SESSIONS} terminal sessions open")
        return
    resumed = live is not None
    if not resumed:
        cwd = websocket.query_params.get("cwd", "")[:4096]
        try:
            pty = await asyncio.to_thread(_PtySession, rows, cols, cwd)
        except Exception as exc:
            with _sessions_lock:
                _starting -= 1
            logger.exception("Could not start a terminal for %s", email)
            await websocket.close(code=1011, reason=f"Could not start a shell: {exc}".encode()[:120].decode("utf-8", "ignore"))
            return
        live = _Live(email, pty, rows, cols)
        with _sessions_lock:
            _starting -= 1
            _sessions[live.id] = live
        _start_sweeper()
        logger.info("%s opened a terminal (pid %s, %s)", email, pty.proc.pid, pty.shell)
    else:
        logger.info("%s took up terminal pid %s again", email, live.pty.proc.pid)

    loop = asyncio.get_running_loop()
    outbox: asyncio.Queue = asyncio.Queue()
    token = object()
    parts, mode, at, alt = live.attach(loop, outbox, token, offset if resumed else None)
    replay = any(p[2] for p in parts)
    if (live.rows, live.cols) != (rows, cols):
        live.resize(rows, cols)
    elif resumed and mode == "full" and alt:
        # A fresh screen under a full-screen program: make it draw itself again.
        live.pty.resize(rows, max(10, cols - 1))
        loop.call_later(0.05, live.pty.resize, rows, cols)
    account = pwd.getpwuid(os.getuid())
    tasks = {}
    try:
        await websocket.send_text(json.dumps({
            "type": "ready", "session": live.id, "resumed": resumed, "replay": mode if replay else "none", "offset": at,
            "cwd": live.cwd(), "keep": TERMINAL_KEEP, "shell": live.pty.shell, "host": socket.gethostname(),
            "user": account.pw_name, "home": account.pw_dir}))
        if mode == "full" and replay:
            # Each stretch at the size it was drawn at, so the screen comes back as it was.
            for p_rows, p_cols, data in parts:
                await websocket.send_text(json.dumps({"type": "size", "rows": p_rows, "cols": p_cols}))
                if data:
                    await websocket.send_bytes(data)
            await websocket.send_text(json.dumps({"type": "replayed"}))
        elif replay:
            await websocket.send_bytes(parts[0][2])

        async def output():
            """Shell → browser, in order; a burst goes out as one frame."""
            while True:
                item = await outbox.get()
                if isinstance(item, bytes):
                    chunk = [item]
                    size = len(item)
                    while size < 256 * 1024 and not outbox.empty() and isinstance(outbox._queue[0], bytes):  # noqa: SLF001
                        more = outbox.get_nowait()
                        chunk.append(more)
                        size += len(more)
                    await websocket.send_bytes(b"".join(chunk))
                elif item[0] == "json":
                    await websocket.send_text(json.dumps(item[1]))
                elif item[0] == "exit":
                    await websocket.send_text(json.dumps(item[1]))
                    await websocket.close(code=1000, reason="Shell exited")
                    return "exit"
                elif item[0] == "close":
                    await websocket.close(code=item[1], reason=item[2])
                    return "closed"

        async def keyboard():
            """Browser → shell. Returns when the browser goes away or closes the shell."""
            while True:
                msg = await websocket.receive()
                if msg["type"] == "websocket.disconnect":
                    return "left"
                if msg.get("bytes") is not None:
                    data = msg["bytes"]
                    if len(data) > MAX_INPUT_FRAME:
                        await websocket.close(code=1009, reason="Input frame too large")
                        return "left"
                    live.last_active = time.monotonic()
                    if not await _write_all(live.pty.fd, data):
                        return "gone"
                    continue
                try:
                    ctl = json.loads(msg.get("text") or "")
                except ValueError:
                    continue
                if not isinstance(ctl, dict):
                    continue
                if ctl.get("type") == "resize":
                    live.resize(_clamp(ctl.get("rows"), 2, 500, live.rows), _clamp(ctl.get("cols"), 10, 1000, live.cols))
                elif ctl.get("type") == "ping":
                    outbox.put_nowait(("json", {"type": "pong", "t": ctl.get("t")}))
                elif ctl.get("type") == "close":
                    live.end("close")
                    await websocket.close(code=1000, reason="Session closed")
                    return "closed"

        tasks = {asyncio.create_task(output()), asyncio.create_task(keyboard())}
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and task.exception():
                raise task.exception()
    except Exception as exc:
        # The browser going away mid-send is routine (uvicorn raises an OSError,
        # Starlette a RuntimeError about the closed socket); anything else is a fault.
        if not (isinstance(exc, (WebSocketDisconnect, OSError)) or (isinstance(exc, RuntimeError) and "close" in str(exc).lower())):
            logger.exception("Terminal for %s failed", email)
    finally:
        # No awaits here: this also runs when the handler is cancelled. The shell stays.
        for task in tasks:
            task.cancel()
        live.detach(token)


# ── entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    _ensure_sampler()
    cfg = read_config()
    mgr = _section(cfg, "manager")
    ssl = _section(cfg, "ssl")
    cert, key = ssl.get("certfile", ""), ssl.get("keyfile", "")
    use_ssl = bool(cert and key and Path(cert).is_file() and Path(key).is_file())
    host, port = mgr.get("host", "0.0.0.0"), int(mgr.get("port", "8001"))
    logger.info("Starting manager on %s://%s:%s", "https" if use_ssl else "http", host, port)
    # Open terminal sessions and log streams must not hold a restart up.
    uvicorn.run(app, host=host, port=port, timeout_keep_alive=75, ssl_certfile=cert if use_ssl else None, ssl_keyfile=key if use_ssl else None,
                timeout_graceful_shutdown=10)
