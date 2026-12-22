#!/usr/bin/env python3
"""Check the monitoring app's config files before the servers start on them.

Checks whatever is set up on this machine:
  backend/.env, backend/.env.server and the backend's config.ini
  frontend/.env (.env.local, .env.production, .env.production.local) and frontend/.env.server
  linux_manage/.env, linux_manage/config.ini and linux_manage/service_directories.json
  every agent's config.ini and start script (windows_manage, rimdocs_agent/linux, rimdocs_agent/windows)
and how they fit together: agent tokens, ports, http or https, CORS origins,
tenants, certificates.

  ERROR  something won't start, or a feature that is set up won't work
  WARN   probably a mistake: unknown keys (typos, leftovers), example values,
         settings that don't match each other
  INFO   defaults in use, optional things that are off

It also logs in to both databases (read only) and calls each agent the way the
backend does, so a wrong password, a missing table or a token that doesn't
match shows up too. --offline skips that.

Usage:
  python check_config.py                    # everything set up here
  python check_config.py --agent D:/agent/config.ini   # an agent's config.ini kept somewhere else
  python check_config.py --offline          # no database or agent calls
  python check_config.py --no-files         # config of another machine: don't look for its files here
  python check_config.py --quiet            # errors and warnings only

Exit code: 0 clean or warnings only, 1 errors, 2 a config file can't be read at all.
Never prints a password, token or key, only where it is.
"""
import argparse
import ast
import configparser
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
REPO = HERE

ERROR, WARN, INFO = "ERROR", "WARN", "INFO"
findings = []          # (level, where, message, file)
file_order = []        # files in the order they're checked, for the output
current_file = ""
check_files = True     # off with --no-files: the config belongs to another machine
online = True          # off with --offline
unreadable = []        # config files that can't be read at all (exit code 2)


def report(level, where, msg):
    findings.append((level, where, msg, current_file))


def rel(p):
    try:
        return Path(p).resolve().relative_to(REPO).as_posix()
    except ValueError:
        return str(p)


def checking(path):
    """Findings from here on go under this file."""
    global current_file
    current_file = rel(path)
    if current_file not in file_order:
        file_order.append(current_file)


class at:
    """with at(file): report under another file for a moment."""
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.saved = current_file
        checking(self.path)

    def __exit__(self, *exc):
        global current_file
        current_file = self.saved


# ── names and values ─────────────────────────────────────────────────────────
def _close(a, b):
    """One typo apart (swap, missing, extra or wrong letter), or the same ignoring case, _ and -."""
    if a == b:
        return False
    na, nb = re.sub(r"[_\-\s]", "", a.lower()), re.sub(r"[_\-\s]", "", b.lower())
    if na == nb:
        return True
    if abs(len(na) - len(nb)) > 1 or min(len(na), len(nb)) < 3:
        return False
    if len(na) == len(nb):
        diff = [i for i in range(len(na)) if na[i] != nb[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1 and na[diff[0]] == nb[diff[1]])
    short, long_ = (na, nb) if len(na) < len(nb) else (nb, na)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def not_read(where, name, known, reader, hint=""):
    close = sorted(k for k in known if _close(k, name))
    report(WARN, where, f"isn't read by {reader}" + (f" - did you mean {close[0]}?" if close else hint or " (leftover or typo?)"))


PLACEHOLDER_RE = re.compile(r"<[^<>\n]*>|change[_-]?me|replace[-_ ](me|with)|your[-_](host|password|token|tenant)|"
                            r"example\.(com|org)|Folder_Name", re.IGNORECASE)
SECRET_RE = re.compile(r"password|secret|token|_key$|^key$|dsn", re.IGNORECASE)
GUID_RE = re.compile(r"[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
WIN_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")
LIBPQ_SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


def shown(name, value):
    """': value', or nothing when the name says it's a secret."""
    return "" if SECRET_RE.search(name) else f": {value}"


def example_value(where, name, value, level=WARN, then=""):
    if value and PLACEHOLDER_RE.search(value):
        report(level, where, "still has the example value" + shown(name, value) + then)
        return True
    return False


def as_int(s):
    """int() the way Python's int() reads it (spaces around, _ between digits and a sign are fine)."""
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def as_float(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def web_address(where, s, what="a web address like https://host:port"):
    """urlparse result, or None after saying what's wrong."""
    u = urlparse(s)
    try:
        port = u.port
    except ValueError:
        report(ERROR, where, f"'{s}' has a port that isn't a number from 1 to 65535")
        return None
    if u.scheme not in ("http", "https") or not u.hostname:
        report(ERROR, where, f"'{s}' isn't {what}")
        return None
    if port == 0:
        report(ERROR, where, f"'{s}' has port 0")
        return None
    return u


def url_port(u):
    return u.port or (443 if u.scheme == "https" else 80)


def here_path(p):
    """True when a path can be looked at on this machine (a Windows path can't be checked on Linux, nor the other way)."""
    if not check_files or not p:
        return False
    if WIN_PATH_RE.match(p):
        return os.name == "nt"
    return not (p.startswith("/") and os.name == "nt")


def full_path(p, base=None):
    """The path as its reader sees it: ~ expanded, relative ones under base. None when there's no base for it."""
    path = Path(os.path.expanduser(p))
    if not path.is_absolute():
        return Path(base) / path if base is not None else None
    return path


def missing_file(where, p, then="", base=None, level=ERROR, kind="file"):
    """Report a file (or folder) that isn't there. Returns True when it's missing."""
    if not here_path(p):
        return False
    path = full_path(p, base)
    if path is None:
        return False
    ok = path.is_dir() if kind == "folder" else path.is_file()
    if not ok:
        extra = " (it's a folder)" if kind == "file" and path.is_dir() else ""
        report(level, where, f"{kind} not found: {p}{extra}{then}")
    return not ok


def runnable(p):
    path = Path(os.path.expanduser(p))
    if os.name == "nt":
        return path.is_file() or (not path.suffix and Path(str(path) + ".exe").is_file())
    return path.is_file() and os.access(path, os.X_OK)


def local_addresses():
    """IP addresses of this machine."""
    out = {"127.0.0.1", "::1"}
    for name in {socket.gethostname(), socket.getfqdn()}:
        try:
            out.update(a[4][0] for a in socket.getaddrinfo(name, None))
        except OSError:
            pass
    try:
        import psutil
        out.update(a.address.split("%")[0] for addrs in psutil.net_if_addrs().values() for a in addrs
                   if a.family in (socket.AF_INET, socket.AF_INET6))
    except Exception:  # noqa: BLE001 - psutil is optional
        pass
    return out


_resolved = {}


def points_here(host):
    """True if the host name resolves to this machine, False if it resolves elsewhere, None if it doesn't resolve."""
    if host in _resolved:
        return _resolved[host]
    if host in ("localhost",) or host.startswith("127."):
        _resolved[host] = True
        return True
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(host, None)}
    except OSError:
        _resolved[host] = None
        return None
    _resolved[host] = bool(ips & local_addresses())
    return _resolved[host]


# ── reading files exactly the way their readers do ───────────────────────────
def read_bytes(path):
    try:
        return Path(path).read_bytes()
    except OSError as e:
        report(ERROR, "(file)", f"can't be read: {e.strerror or e}")
        unreadable.append(str(path))
        return None


def read_dotenv(path):
    """[(name, value as written, line, single_quoted)] the way python-dotenv parses the file."""
    raw = read_bytes(path)
    if raw is None:
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        report(ERROR, "(file)", "starts with a byte-order mark (saved as 'UTF-8 with BOM'): the first setting's name "
                                "gets an invisible character in front, so that setting is lost. Save it as plain UTF-8")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        report(ERROR, "(file)", "isn't UTF-8 text (saved as UTF-16 or ANSI?): python-dotenv can't read it, so none of it is used")
        unreadable.append(str(path))
        return None
    out = []
    try:
        from dotenv.parser import parse_stream
    except ImportError:
        parse_stream = None
    if parse_stream:
        import io
        for b in parse_stream(io.StringIO(text)):
            line = b.original.line
            if b.error:
                report(ERROR, f"line {line}", f"python-dotenv can't read this, so it's skipped: {b.original.string.strip()[:60]}")
                continue
            if b.key is None:
                continue
            if b.value is None:
                report(WARN, b.key, f"has no '=' (line {line}): it sets nothing")
                continue
            after = b.original.string.split("=", 1)[-1].lstrip()
            out.append((b.key, b.value, line, after.startswith("'")))
        return out
    for i, row in enumerate(text.splitlines(), 1):   # no python-dotenv here: the simple cases
        line = row.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*)", line)
        if not m:
            report(ERROR, f"line {i}", f"python-dotenv can't read this, so it's skipped: {line[:60]}")
            continue
        k, v = m.groups()
        single = v.startswith("'")
        if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        else:
            v = re.split(r"\s+#", v, maxsplit=1)[0].strip()
        out.append((k, v, i, single))
    return out


def dotenv_fill(value, env):
    """python-dotenv's ${NAME} and ${NAME:-default}."""
    try:
        from dotenv.variables import parse_variables
        return "".join(atom.resolve(env) for atom in parse_variables(value))
    except ImportError:
        return re.sub(r"\$\{([^}:]+)(?::-([^}]*))?\}", lambda m: env.get(m.group(1)) or m.group(2) or "", value)


# Vite's own dotenv (npm dotenv 16 inside vite), ported line for line.
VITE_LINE = re.compile(r"(?:^|^)\s*(?:export\s+)?([\w.-]+)(?:\s*=\s*?|:\s+?)(\s*'(?:\\'|[^'])*'|\s*\"(?:\\\"|[^\"])*\"|"
                       r"\s*`(?:\\`|[^`])*`|[^#\r\n]+)?\s*(?:#.*)?(?:$|$)", re.MULTILINE)


def read_vite_file(path):
    """[(name, value, line)] the way Vite's dotenv reads one file. Lines it doesn't understand are reported."""
    raw = read_bytes(path)
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        report(ERROR, "(file)", "starts with a byte-order mark (saved as 'UTF-8 with BOM'): the first setting's name "
                                "gets an invisible character in front, so that setting is lost. Save it as plain UTF-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out, used = [], set()
    for m in VITE_LINE.finditer(text):
        line = text.count("\n", 0, m.start(1)) + 1
        used.update(range(text.count("\n", 0, m.start()) + 1, text.count("\n", 0, m.end()) + 2))
        value = (m.group(2) or "").strip()
        quote = value[:1]
        value = re.sub(r"^(['\"`])([\s\S]*)\1$", r"\2", value)
        if quote == '"':
            value = value.replace("\\n", "\n").replace("\\r", "\r")
        out.append((m.group(1), value, line))
    for i, row in enumerate(text.split("\n"), 1):
        s = row.strip()
        if s and not s.startswith("#") and i not in used:
            report(WARN, f"line {i}", f"isn't NAME=value, so Vite skips it: {s[:60]}")
    return out


def vite_expand(parsed, process_env):
    """dotenv-expand as Vite 7 runs it: $NAME and ${NAME} (with :- and :+) from the environment first, then the files.
    Single quotes don't stop it; only \\$ does."""
    rx = re.compile(r"(?<!\\)\$\{([^{}]+)\}|(?<!\\)\$([A-Za-z_][A-Za-z0-9_]*)")
    out = dict(parsed)
    for key, value in parsed.items():
        if process_env.get(key) and process_env[key] != value:
            value = process_env[key]
        else:
            env, seen, result = {**out, **process_env}, set(), value
            while True:
                m = rx.search(result)
                if not m:
                    break
                seen.add(result)
                expr = m.group(1) or m.group(2)
                op = re.search(r"(:\+|\+|:-|-)", expr)
                parts = expr.split(op.group(0)) if op else [expr]
                name = parts[0]
                if op and op.group(0) in (":+", "+"):
                    default, val = (op.group(0).join(parts[1:]) if env.get(name) else ""), None
                else:
                    default, val = (op.group(0).join(parts[1:]) if op else ""), env.get(name)
                result = result.replace(m.group(0), default if not val or val in seen else val, 1)
                if result == out.get(name):
                    break
            value = result
        out[key] = value.replace("\\$", "$")
    return out


SHELL_COMMON = {"HOME", "USER", "LOGNAME", "PATH", "SHELL", "PWD", "LANG", "HOSTNAME", "TERM"}


def read_shell_env(path, script_vars):
    """{name: value} as `set -euo pipefail; set -a; source .env.server` leaves them. Lines bash would run as
    commands are errors. When bash is here and nothing in the file runs a command, bash itself reads the file."""
    raw = read_bytes(path)
    if raw is None:
        return None
    if b"\r\n" in raw:
        report(ERROR, "(file)", "has Windows line endings: bash keeps the \\r at the end of every value, so PORT and "
                                "paths break. Convert it with dos2unix")
    if raw.startswith(b"\xef\xbb\xbf"):
        report(ERROR, "(file)", "starts with a byte-order mark: bash can't read the first line and the script stops. "
                                "Save it as plain UTF-8")
    text = raw.decode("utf-8", errors="replace").replace("\r", "")
    values, lines, runs_commands, broken = {}, {}, False, False
    known = set(SHELL_COMMON) | set(script_vars)
    for i, row in enumerate(text.splitlines(), 1):
        line = row.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^export\s+", "", line)
        m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)=", line)
        if not m:
            if re.match(r"[A-Za-z_][A-Za-z0-9_]*\s+=", line):
                report(ERROR, f"line {i}", "has spaces around '=': bash runs the name as a command, which fails, and "
                                           f"the script stops: {line[:60]}")
            else:
                report(ERROR, f"line {i}", f"isn't NAME=value: bash runs it as a command and the script stops: {line[:60]}")
            broken = True
            continue
        name, rest = m.group(1), line[m.end():]
        value, expands, j, ok = "", "", 0, True   # expands: the parts where bash replaces $NAME
        while j < len(rest):   # one shell word: unquoted bits, '...', "..."
            c = rest[j]
            if c == "\\" and j + 1 < len(rest):
                value += rest[j + 1]
                j += 2
            elif c == "'":
                end = rest.find("'", j + 1)
                if end < 0:
                    report(ERROR, name, "has a ' that isn't closed: the script stops")
                    ok, broken = False, True
                    break
                value += rest[j + 1:end]
                j = end + 1
            elif c == '"':
                end = j + 1
                while end < len(rest) and (rest[end] != '"' or rest[end - 1] == "\\"):
                    end += 1
                if end >= len(rest):
                    report(ERROR, name, "has a \" that isn't closed: the script stops")
                    ok, broken = False, True
                    break
                inner = rest[j + 1:end]
                if re.search(r"\$\(|`", inner):
                    runs_commands = True
                    report(WARN, name, "runs a command ($(...) or `...`) every time the script starts")
                value += inner
                expands += re.sub(r"\\.", "", inner)
                j = end + 1
            elif c.isspace():
                tail = rest[j:].strip()
                if tail and not tail.startswith("#"):
                    report(ERROR, name, "has a space in its value without quotes: bash runs the rest as a command and "
                                        f"the script stops. Put the value in \"quotes\": {name}=\"...\"")
                    ok, broken = False, True
                break
            elif c in ";&|<>()":
                report(ERROR, name, f"has '{c}' in its value without quotes: bash reads it as shell syntax. "
                                    f"Put the value in \"quotes\"")
                ok, broken = False, True
                break
            elif c == "`" or rest.startswith("$(", j):
                runs_commands = True
                report(WARN, name, "runs a command ($(...) or `...`) every time the script starts")
                value += c
                j += 1
            else:
                value += c
                expands += c
                j += 1
        if not ok:
            continue
        refs = re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-|-|:=|=|:\+|\+)?", expands)   # ${A:-x} is fine unset
        refs += [(v, "") for v in re.findall(r"\$([A-Za-z_][A-Za-z0-9_]*)", expands)]
        for var, op in refs:
            if op:
                continue
            if var not in known and var not in values:
                report(ERROR, name, f"uses ${var}, which isn't set when the script reads this file: bash stops "
                                    f"('{var}: unbound variable')")
                broken = True
        if name in lines:
            report(WARN, name, f"is set twice (lines {lines[name]} and {i}): the last one is used")
        lines[name] = i
        values[name] = value
    if broken or runs_commands or os.name == "nt" or not shutil.which("bash"):
        return values
    # Let bash read it: escapes, quotes and $NAME end up exactly as the script gets them.
    env = {k: os.environ[k] for k in SHELL_COMMON if k in os.environ}
    env.update({k: v for k, v in script_vars.items() if v is not None})
    try:
        done = subprocess.run(["bash", "-c", 'set -euo pipefail; set -a; source "$1"; set +a; env -0', "check", str(path)],
                              capture_output=True, env=env, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return values
    if done.returncode != 0:
        msg = done.stderr.decode("utf-8", "replace").strip().splitlines()
        why = msg[-1][:120] if msg else f"exit code {done.returncode}"
        report(ERROR, "(file)", f"bash stops reading it, so the script stops: {why}")
        return values
    seen = dict(item.split("=", 1) for item in done.stdout.decode("utf-8", "replace").split("\0") if "=" in item)
    return {k: seen.get(k, v) for k, v in values.items()}


def read_ini(path, crash):
    """configparser exactly as the code reads it (interpolation off, strict, utf-8). None if it can't be read.
    crash: what happens then, for the message."""
    raw = read_bytes(path)
    if raw is None:
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        report(ERROR, "(file)", f"starts with a byte-order mark (Notepad's 'UTF-8 with BOM'): configparser can't read the "
                                f"first section header, {crash}. Save it as plain UTF-8")
        unreadable.append(str(path))
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        report(ERROR, "(file)", f"isn't UTF-8 text (saved as UTF-16 or ANSI?): {crash}")
        unreadable.append(str(path))
        return None
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        cfg.read_string(text, source=Path(path).name)
    except configparser.Error as e:
        report(ERROR, "(file)", f"can't be read ({str(e).splitlines()[0][:160]}): {crash}")
        unreadable.append(str(path))
        return None
    if cfg.defaults():
        report(WARN, "[DEFAULT]", "its keys are added to every other section, which is almost never what's meant: "
                                  + ", ".join(sorted(cfg.defaults())))
    cfg.lines = {}   # (section, key) -> line number, delimiter
    section = None
    for i, row in enumerate(text.splitlines(), 1):
        m = re.match(r"\s*\[([^\]]+)\]", row)
        if m:
            section = m.group(1)
            continue
        m = re.match(r"([^=:\s#;][^=:]*?)\s*([=:])", row)
        if m and section is not None and not row[:1].isspace():
            cfg.lines[(section, m.group(1).strip().lower())] = (i, m.group(2))
    return cfg


def ini_values(where_prefix, sec, inline_hash=True):
    """Look at each value of a section: lines read as part of the value above, and comments after a value."""
    for key, value in sec.items():
        if sec.parser.defaults() and key in sec.parser.defaults() and sec.name != "DEFAULT":
            continue
        w = f"{where_prefix} {key}"
        if "\n" in value:
            nxt = value.split("\n", 1)[1].strip().splitlines()[0][:50] if value.split("\n", 1)[1].strip() else ""
            report(ERROR, w, f"runs onto the next line: an indented line is read as part of the value above it ('{nxt}'). "
                             "Start every line at the left edge")
        if re.search(r"\s;" if not inline_hash else r"\s[;#]", value):
            report(WARN, w, "has ' ;' or ' #' in it: config.ini has no comments after a value, the text is part of the "
                            "value. Put comments on their own line")


def ini_section(cfg, where, name, known, reader):
    """Unknown keys of a section."""
    sec = cfg[name]
    for key in sec:
        if key in cfg.defaults() or key in known:
            continue
        not_read(f"{where} {key}", key, known, reader)


def ini_sections(cfg, known, reader):
    for name in cfg.sections():
        if name not in known:
            close = sorted(k for k in known if _close(k, name))
            report(WARN, f"[{name}]", f"isn't read by {reader}" + (f" - did you mean [{close[0]}]?" if close else
                                                                   " (leftover or typo?)"))


# ── what the code reads (worked out from the source, so this stays in sync) ──
def _parents(tree):
    return {id(c): p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}


def _in_function(tree):
    return {id(x) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            for x in ast.walk(f) if x is not f}


def py_env(files):
    """{name: rule} for every environment variable these Python files read.
    rule: {"kind": int|float|zone|loglevel|text, "empty_ok": bool, "startup": bool, "low": n, "high": n}"""
    out = {}
    for p in files:
        try:
            tree = ast.parse(Path(p).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        parent, inside = _parents(tree), _in_function(tree)
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            fn = ast.unparse(n.func)
            args = [a.value if isinstance(a, ast.Constant) else None for a in n.args]
            if not args or not isinstance(args[0], str) or not re.fullmatch(r"[A-Z][A-Z0-9_]+", args[0]):
                continue
            name, startup = args[0], id(n) not in inside
            if fn in ("_env_int", "_integer") and len(args) >= 4:
                out[name] = {"kind": "int", "empty_ok": True, "startup": startup, "low": args[2], "high": args[3]}
                continue
            if fn not in ("os.getenv", "os.environ.get"):
                continue
            rule = {"kind": "text", "empty_ok": True, "startup": startup}
            node, empty_ok = n, False   # os.getenv(NAME, default) hands back "" when NAME is set but empty
            while id(node) in parent:
                up = parent[id(node)]
                if isinstance(up, ast.BoolOp) and up.values[-1] is not node:
                    empty_ok = True
                if isinstance(up, ast.keyword) and up.arg == "level":
                    rule.update(kind="loglevel", empty_ok=False)
                    break
                if isinstance(up, ast.Call) and node in up.args:
                    f = ast.unparse(up.func)
                    if f in ("int", "float"):
                        rule.update(kind=f, empty_ok=empty_ok)
                    elif f == "ZoneInfo":
                        rule.update(kind="zone", empty_ok=empty_ok)
                    break
                if isinstance(up, (ast.Assign, ast.Return, ast.FunctionDef, ast.comprehension)):
                    break
                node = up
            if name not in out or out[name]["kind"] == "text":
                out[name] = rule
    return out


def literal_names(files):
    """Every NAME_LIKE_THIS string in the code: names read through a variable (os.environ.get(env_key)) count too."""
    out = set()
    for p in files:
        try:
            out.update(re.findall(r"[\"']([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)[\"']", Path(p).read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            pass
    return out


def shell_names(*paths):
    out = set()
    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        out.update(re.findall(r"\$\{?([A-Z_][A-Z0-9_]*)", text))
        out.update(re.findall(r"\benv\.([A-Z_][A-Z0-9_]*)", text))
    return out


def agent_prefixes(backend_py):
    """The agents Backend.py knows ({'epod-dev': 'EPOD_AGENT_DEV', ...}), from its _AGENT_PERMS."""
    try:
        tree = ast.parse(Path(backend_py).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_AGENT_PERMS" for t in node.targets):
            keys = ast.literal_eval(node.value).keys()
            return {k: k.upper().replace("-", "_AGENT_", 1) for k in keys}
    return {}


def vite_names(fe):
    out = set()
    for p in list((fe / "src").rglob("*")) + [fe / "index.html", fe / "vite.config.js"]:
        if p.suffix in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".html") and "node_modules" not in p.parts and p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            out.update(re.findall(r"import\.meta\.env\.(VITE_[A-Z0-9_]+)", text))
            out.update(re.findall(r"%(VITE_[A-Z0-9_]+)%", text))
            out.update(re.findall(r"\benv\.(VITE_[A-Z0-9_]+)", text))
            m = re.search(r"MANAGE_SERVERS\s*=\s*\[([^\]]*)\]", text)
            if m and "VITE_MANAGE_API_${id}_URL" in text:
                out.update(f"VITE_MANAGE_API_{x}_URL" for x in re.findall(r"'([A-Z0-9]+)'", m.group(1)))
    return out


# Read by Python, libpq, httpx or uvicorn rather than by the app's own code.
LIBPQ_ENV = {"PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGPASSFILE", "PGSERVICE",
             "PGSERVICEFILE", "PGOPTIONS", "PGAPPNAME", "PGSSLMODE", "PGSSLCERT", "PGSSLKEY", "PGSSLROOTCERT",
             "PGSSLCRL", "PGCONNECT_TIMEOUT", "PGCLIENTENCODING", "PGTZ", "PGTARGETSESSIONATTRS", "PGSYSCONFDIR"}
NET_ENV = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
           "SSL_CERT_FILE", "SSL_CERT_DIR"}
OS_ENV = {"PATH", "HOME", "TZ", "LANG", "LC_ALL", "TMPDIR", "LD_LIBRARY_PATH"}


def outside_name(name):
    return (name in LIBPQ_ENV or name in NET_ENV or name in OS_ENV or name.startswith(("PYTHON", "UVICORN_", "LC_"))
            or name == "WEB_CONCURRENCY")


def check_typed(where, value, rule, who):
    """A value the code turns into a number, time zone or log level."""
    kind, s = rule["kind"], value
    fails = f"{who} won't start" if rule["startup"] else f"{who} starts, but whatever uses it fails"
    if kind == "text":
        return
    if not s.strip():
        if not rule["empty_ok"]:
            report(ERROR, where, f"is empty, and empty isn't taken as the default here: {fails}. Remove the line or give a value")
        return
    if kind == "int":
        v = as_int(s)
        if v is None:
            report(ERROR, where, f"'{s}' isn't a whole number: {fails}")
        elif rule.get("low") is not None and not rule["low"] <= v <= rule["high"]:
            report(ERROR, where, f"is {v}, must be from {rule['low']} to {rule['high']}: {fails}")
    elif kind == "float" and as_float(s) is None:
        report(ERROR, where, f"'{s}' isn't a number: {fails}")
    elif kind == "zone":
        problem = zone_problem(s)
        if problem:
            report(ERROR, where, f"'{s}' {problem}: {fails}")
    elif kind == "loglevel":
        import logging
        if s.upper() not in logging._nameToLevel:   # what logging.basicConfig(level=...) accepts
            report(ERROR, where, f"'{s}' isn't a log level (DEBUG, INFO, WARNING, ERROR, CRITICAL): {fails}")


def zone_problem(name):
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    except ImportError:
        return None
    try:
        ZoneInfo("UTC")
    except Exception:  # noqa: BLE001 - no time zone database in this Python: can't tell
        return None
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return "isn't a time zone name like America/New_York (names are case-sensitive)"
    except ValueError:
        return "isn't a time zone name like America/New_York"
    return None


# ── certificates ─────────────────────────────────────────────────────────────
def cert_info(path):
    try:
        return ssl._ssl._test_decode_cert(str(path))   # what Python's own ssl module reads from it
    except Exception:  # noqa: BLE001 - not a certificate; load_cert_chain says why
        return None


def host_matches(host, pattern):
    host, pattern = host.lower().rstrip("."), pattern.lower().rstrip(".")
    if pattern.startswith("*."):
        return "." in host and host.split(".", 1)[1] == pattern[2:]
    return host == pattern


def check_cert_pair(cert_where, cert, key_where, key, who, hosts=(), base=None):
    """A certificate and its key, as uvicorn or node would load them. hosts: names browsers use for it.
    base: the folder relative paths are taken from."""
    if not check_files or not (here_path(cert) and here_path(key)):
        return
    if missing_file(cert_where, cert, f": {who} won't start", base) | missing_file(key_where, key, f": {who} won't start", base):
        return
    cert, key = full_path(cert, base), full_path(key, base)
    if cert is None or key is None:
        return
    cert, key = str(cert), str(key)
    try:
        key_text = Path(key).read_text(encoding="utf-8", errors="ignore")
        Path(cert).read_bytes()
    except OSError as e:
        report(ERROR, cert_where, f"can't be read ({e.strerror}): {who} won't start")
        return
    if "ENCRYPTED" in key_text:
        report(ERROR, key_where, f"is protected by a passphrase, which {who} has no way to enter: use a key file "
                                 "without one")
        return
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.load_cert_chain(cert, key, password=lambda: b"")
    except ssl.SSLError as e:
        text = str(e)
        if "KEY_VALUES_MISMATCH" in text or "key values mismatch" in text:
            report(ERROR, key_where, f"isn't the key of this certificate: {who} won't start")
        elif cert_info(cert) is None:
            report(ERROR, cert_where, f"isn't a PEM certificate: {who} won't start")
        else:
            report(ERROR, key_where, f"isn't a PEM private key: {who} won't start")
        return
    except OSError as e:
        report(ERROR, cert_where, f"can't be read ({e.strerror}): {who} won't start")
        return
    info = cert_info(cert) or {}
    try:
        end = ssl.cert_time_to_seconds(info["notAfter"])
        start = ssl.cert_time_to_seconds(info["notBefore"])
    except (KeyError, ValueError):
        return
    days = int((end - time.time()) // 86400)
    when = time.strftime("%Y-%m-%d", time.gmtime(end))
    if end < time.time():
        report(ERROR, cert_where, f"expired on {when}: browsers refuse {who}")
    elif days < 30:
        report(WARN, cert_where, f"expires on {when} ({days} days)")
    if start > time.time():
        report(ERROR, cert_where, f"isn't valid until {time.strftime('%Y-%m-%d', time.gmtime(start))}")
    names = [v for k, v in info.get("subjectAltName", ()) if k in ("DNS", "IP Address")]
    for host in hosts:
        if not names:
            report(WARN, cert_where, "has no subjectAltName: browsers only check names listed there, so they refuse it")
            break
        if not any(host_matches(host, n) for n in names):
            report(ERROR, cert_where, f"isn't for {host} (it covers {', '.join(names[:4])}"
                                      f"{', ...' if len(names) > 4 else ''}): browsers refuse {who} at that address")


# ── the backend ──────────────────────────────────────────────────────────────
class Env(dict):
    """name -> value, and which file each one came from."""

    def __init__(self):
        super().__init__()
        self.src = {}

    def put(self, name, value, src):
        self[name] = value
        self.src[name] = src

    def say(self, level, name, msg, default):
        with at(self.src.get(name, default)):
            report(level, name, msg)


BE = {}         # what the other checks need to know about the backend
FE = {}
MGR = {}
AGENTS = []     # [{"dir", "cfg", "token", "port", "https", "file"}]


def origin_list(env, name, src, star_ok):
    """ALLOWED_ORIGINS as the code splits it, with what's wrong with each one."""
    out = []
    raw = env.get(name, "")
    seen = set()
    for o in (x.strip() for x in raw.split(",") if x.strip()):
        o = o.rstrip("/")
        if o == "*":
            if star_ok:
                env.say(WARN, name, "has '*': any web site can call it from a signed-in user's browser", src)
            else:
                env.say(ERROR, name, "has '*', which isn't supported here: the Server Manager compares origins "
                                     "exactly, so '*' matches no one", src)
            out.append(o)
            continue
        u = urlparse(o)
        try:
            port = u.port
        except ValueError:
            port = -1
        if u.scheme not in ("http", "https") or not u.hostname or port == -1:
            env.say(ERROR, name, f"'{o}' isn't an origin like https://host:port", src)
            continue
        if u.path or u.query or u.fragment:
            env.say(ERROR, name, f"'{o}' has a path; an origin is scheme://host:port only, so it never matches", src)
            continue
        if any(c.isupper() for c in u.netloc):
            env.say(ERROR, name, f"'{o}' has capital letters: browsers send the origin in lower case, so it never matches", src)
        if port is not None and port == (443 if u.scheme == "https" else 80):
            env.say(ERROR, name, f"'{o}' spells out the default port: browsers leave it off "
                                 f"({u.scheme}://{u.hostname}), so it never matches", src)
        if o.lower() in seen:
            env.say(WARN, name, f"'{o}' is listed twice", src)
        seen.add(o.lower())
        out.append(o)
    return out


def tenant_list(env, name, src, default):
    raw = (env.get(name) or "").strip()
    tenants = [t.strip().lower() for t in (raw or default).split(",") if t.strip()]
    for t in tenants:
        if not GUID_RE.fullmatch(t):
            env.say(ERROR, name, f"'{t}' isn't a tenant ID (a GUID): sign-in tokens carry the tenant's GUID, so "
                                 "nobody from it gets in", src)
    return tenants


def check_backend(be):
    env_path, srv_path = be / ".env", be / ".env.server"
    if not any(p.is_file() for p in (env_path, srv_path, be / "config.ini", be / "config" / "config.ini")):
        checking(be)
        report(INFO, "(folder)", "not set up on this machine (no .env, .env.server or config.ini): not checked")
        return
    BE["dir"] = be
    code = [p for p in be.glob("*.py") if not p.name.startswith("test_")]
    rules = py_env(code)
    app_names = set(rules) | literal_names(code)
    agents = agent_prefixes(be / "Backend.py")
    for env_name in agents.values():
        app_names.update({f"{env_name}_URL", f"{env_name}_TOKEN"})
    scripts = [REPO / "linux_manage" / n for n in ("backend.sh", "service.sh")]
    supervise = REPO / "linux_manage" / "supervise.py"
    script_names = shell_names(*scripts)
    script_rules = py_env([supervise])
    server_names = script_names | set(script_rules)

    # .env.server is sourced and exported by backend.sh, so its values are in the app's environment and win
    # over .env (load_dotenv never replaces a variable that's already set).
    env = Env()
    server = {}
    if srv_path.is_file():
        checking(srv_path)
        server = read_shell_env(srv_path, {"APP_DIR": str(be), "SERVICE": "backend", "LIB_DIR": str(REPO / "linux_manage"),
                                           "CONFIG_FILE": str(be / "run" / "backend.config")}) or {}
        for k, v in server.items():
            env.put(k, v, srv_path)
    dotenv = []
    if env_path.is_file():
        checking(env_path)
        dotenv = read_dotenv(env_path) or []
        seen = {}
        filled = {}
        for k, v, line, single in dotenv:
            if k in seen:
                report(WARN, k, f"is set twice (lines {seen[k]} and {line}): the last one is used")
            seen[k] = line
            around = {**filled, **server, **os.environ}
            value = v if single else dotenv_fill(v, around)
            unset = [] if single else [x for x in re.findall(r"\$\{([^}:]+)\}", v) if not around.get(x)]
            if unset:
                report(WARN, k, f"has ${{{unset[0]}}}, which python-dotenv replaces with {unset[0]}'s value, and that "
                                "isn't set, so it becomes empty. Use 'single quotes' if the $ is meant literally")
            filled[k] = value
        for k, value in filled.items():
            if k in server:
                if server[k] != value and (k in app_names or outside_name(k)):
                    report(WARN, k, "is also in .env.server with another value: .env.server wins (backend.sh exports it "
                                    "before the backend reads .env)")
                continue
            env.put(k, value, env_path)
    else:
        checking(env_path)
        report(INFO, "(file)", "not found: the backend's settings come only from .env.server and its own environment")
    BE["env"] = env

    # names, per file: a line in .env is checked even when .env.server sets the same name
    own = [(k, env_path) for k in dict.fromkeys(k for k, *_ in dotenv)] + [(k, srv_path) for k in server]
    for k, src in own:
        if src == env_path:
            if k in app_names or outside_name(k):
                if k.startswith("PYTHON") and k not in app_names:
                    with at(src):
                        report(WARN, k, "is read by Python when it starts, before .env is loaded: put it in .env.server")
                continue
            if k in server_names:
                with at(src):
                    report(WARN, k, "isn't read by the backend: it's a backend.sh setting, so it goes in .env.server")
                continue
            m = re.fullmatch(r"([A-Z0-9]+)_AGENT_([A-Z0-9]+)_(URL|TOKEN)", k)
            with at(src):
                if m:
                    known_envs = sorted(v.split("_AGENT_")[1] for v in agents.values() if v.startswith(m.group(1) + "_AGENT_"))
                    report(WARN, k, f"isn't read by the backend: {m.group(1)} agents are " + ", ".join(known_envs)
                           if known_envs else f"isn't read by the backend: there are no {m.group(1)} agents")
                else:
                    not_read(k, k, app_names, "the backend")
        else:
            if script_owned(k, src, "backend.sh"):
                continue
            if k in app_names or k in server_names or outside_name(k):
                continue
            with at(src):
                not_read(k, k, app_names | server_names, "backend.sh or the backend")

    _backend_values(env, rules, agents, env_path)
    if srv_path.is_file():
        _backend_server(env, server, srv_path, be, script_rules)
    else:
        with at(srv_path):
            report(INFO, "(file)", "not found: backend.sh uses its defaults (port 8501, http, venv/bin/python); only "
                                   "needed on the Linux server")
    check_backend_ini(be, env)


def script_owned(k, src, script):
    """Variables the service script or the Server Manager set themselves."""
    with at(src):
        if k == "APP_DIR":
            report(WARN, k, f"is the folder {script} works in: set here, it switches folders halfway through (logs and "
                            "pid files go to the new one, the server runs from the old one). Leave it out")
        elif k == "MANAGED_BY":
            report(WARN, k, f"is set by the Server Manager when it runs {script}: set here, runs from cron act as if the "
                            "panel started them. Leave it out")
        elif k.startswith("CONFIG_"):
            report(WARN, k, "is how the Server Manager passes its config.ini values: set PORT, APP, TLS_CERT or "
                            "TLS_KEY here instead")
        else:
            return False
    return True


def _backend_values(env, rules, agents, env_path):
    for k, rule in rules.items():
        if k in env:
            with at(env.src[k]):
                check_typed(k, env[k], rule, "the backend")
    for k, v in env.items():
        with at(env.src[k]):
            if PLACEHOLDER_RE.search(v) and k != "MONITORING_DB_DSN":
                report(WARN, k, "still has the example value" + shown(k, v))

    # what the values mean
    dsn = (env.get("MONITORING_DB_DSN") or "").strip()
    if not dsn:
        if os.environ.get("MONITORING_DB_DSN"):
            with at(env_path):
                report(INFO, "MONITORING_DB_DSN", "not in .env or .env.server, only in this shell's environment: the "
                                                  "server needs it in its own")
        else:
            env.say(ERROR, "MONITORING_DB_DSN", "isn't set: the backend won't start (it sets up its own tables in this "
                                                "database first)", env_path)
    else:
        if PLACEHOLDER_RE.search(dsn):
            env.say(ERROR, "MONITORING_DB_DSN", "still has the example's <placeholders>: the backend won't start", env_path)
        else:
            try:
                from psycopg2.extensions import parse_dsn
                parts = parse_dsn(dsn)
            except ImportError:
                parts = None
            except Exception as e:  # noqa: BLE001 - psycopg2.ProgrammingError: libpq can't read it
                env.say(ERROR, "MONITORING_DB_DSN", f"libpq can't read it ({str(e).strip().splitlines()[0][:80]}): "
                                                    "the backend won't start", env_path)
                parts = None
            if parts is not None:
                for p in ("options", "application_name", "connect_timeout", "keepalives", "keepalives_idle"):
                    if p in parts:
                        env.say(WARN, "MONITORING_DB_DSN", f"sets {p}, but the backend passes its own {p}, which "
                                                           "replaces it", env_path)
                mode = parts.get("sslmode")
                if mode and mode not in LIBPQ_SSLMODES:
                    env.say(ERROR, "MONITORING_DB_DSN", f"sslmode '{mode}' isn't one libpq knows: the backend won't start",
                            env_path)
                BE["dsn"] = dsn
    schema = (env.get("MONITORING_DB_SCHEMA") or "").strip() or "monitoring_core"
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        env.say(ERROR, "MONITORING_DB_SCHEMA", f"'{schema}' isn't a lowercase SQL name (a-z, 0-9, _, at most 63): "
                                               "the backend won't start", env_path)
    BE["schema"] = schema

    origins = origin_list(env, "ALLOWED_ORIGINS", env_path, star_ok=True)
    if not (env.get("ALLOWED_ORIGINS") or "").strip():
        env.say(ERROR, "ALLOWED_ORIGINS", "isn't set: browsers block every call from the frontend (unless the "
                                          "frontend and backend are served from one address through a proxy)", env_path)
    BE["origins"] = origins
    BE["tenants"] = tenant_list(env, "AZURE_TENANT_ID", env_path, DEFAULT_TENANT)
    if not (env.get("AZURE_TENANT_ID") or "").strip():
        with at(env_path):
            report(INFO, "AZURE_TENANT_ID", f"not set: sign-ins from tenant {DEFAULT_TENANT} are accepted")

    groups = {}   # rbac keeps one role per group: the later setting replaces the earlier
    for name in ("AD_GROUP_ADMIN", "AD_GROUP_OPERATIONAL_SUPPORT"):
        for g in (x.strip() for x in (env.get(name) or "").split(",") if x.strip()):
            if groups.get(g) == name:
                env.say(WARN, name, f"lists '{g}' twice", env_path)
            elif g in groups:
                env.say(WARN, name, f"'{g}' is in AD_GROUP_ADMIN too: its members get operational support, not "
                                    "admin (this setting replaces that one)", env_path)
            groups[g] = name
    if not (env.get("AD_GROUP_ADMIN") or "").replace(",", "").strip():
        env.say(WARN, "AD_GROUP_ADMIN", "is empty: nobody is an admin through a group, so only roles given in User "
                                        "Management count (with none given there, nobody can manage roles)", env_path)

    # agents
    BE["agents"] = {}
    tokens = {}
    for prefix, name in agents.items():
        url, token = (env.get(f"{name}_URL") or "").strip().rstrip("/"), (env.get(f"{name}_TOKEN") or "").strip()
        uw, tw = f"{name}_URL", f"{name}_TOKEN"
        if url:
            u = None
            with at(env.src.get(uw, env_path)):
                u = web_address(uw, url, "a web address like https://host:port: the agent shows as unreachable")
            if not token:
                env.say(ERROR, tw, f"isn't set but {uw} is: the agent refuses every call (401), so the page shows an "
                                   "error", env_path)
            if u:
                BE["agents"][prefix] = {"url": url, "u": u, "token": token, "name": name}
        elif token:
            env.say(WARN, tw, f"is set but {uw} isn't: this agent isn't shown", env_path)
        if token:
            if len(token) < 24:
                env.say(ERROR, tw, "is shorter than 24 characters, and an agent refuses to start with a token that "
                                   "short, so no agent can have it: every call is refused (401)", env_path)
            if token in tokens:
                env.say(INFO, tw, f"is the same as {tokens[token]}_TOKEN: one token works for both agents", env_path)
            tokens.setdefault(token, name)
    seen_urls = {}
    for prefix, a in BE["agents"].items():
        if a["url"].lower() in seen_urls:
            env.say(WARN, f"{a['name']}_URL", f"is the same address as {seen_urls[a['url'].lower()]}_URL", env_path)
        seen_urls.setdefault(a["url"].lower(), a["name"])
    verify = (env.get("AGENT_TLS_VERIFY", "true")).strip().lower() not in ("false", "0", "no")
    BE["verify"] = verify
    raw = (env.get("AGENT_TLS_VERIFY") or "").strip().lower()
    if raw and raw not in ("true", "false", "0", "1", "yes", "no"):
        env.say(WARN, "AGENT_TLS_VERIFY", f"'{raw}' still checks certificates: only false, 0 or no turn that off", env_path)
    if not verify and any(a["u"].scheme == "https" for a in BE["agents"].values()):
        env.say(INFO, "AGENT_TLS_VERIFY", "is off: the agents' certificates aren't checked", env_path)
    if any(env.get(p) for p in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")) \
            and BE["agents"] and not any(env.get(p) for p in ("NO_PROXY", "no_proxy")):
        env.say(WARN, "HTTPS_PROXY", "is set: the backend sends its agent calls through that proxy too (add the agent "
                                     "hosts to NO_PROXY if they're internal)", env_path)

    docs = env.get("DISABLE_DOCS")
    if docs and docs.lower() not in ("1", "true", "yes", "0", "false", "no"):
        env.say(WARN, "DISABLE_DOCS", f"'{docs}' leaves /docs on: only 1, true or yes turn it off", env_path)
    graph = (env.get("GRAPH_BASE_URL") or "").strip()
    if graph:
        with at(env.src["GRAPH_BASE_URL"]):
            web_address("GRAPH_BASE_URL", graph)
    BE["graph"] = graph.rstrip("/") or "https://graph.microsoft.com/v1.0"

    # ranges beyond "is it a number"
    def num(name, conv=as_int):
        v = env.get(name)
        return conv(v) if v is not None and v.strip() else None

    v = num("PG_POOL_MAX")
    if v is not None and v < 1:
        env.say(ERROR, "PG_POOL_MAX", f"is {v}: every EPOD, RIMDOCS and NAS query fails (it needs at least 1)", env_path)
    v = num("PG_STATEMENT_TIMEOUT_MS")
    if v is not None and not 0 <= v <= 2147483647:
        env.say(ERROR, "PG_STATEMENT_TIMEOUT_MS", f"is {v}: Postgres refuses the connection, so every EPOD, RIMDOCS "
                                                  "and NAS query fails", env_path)
    elif v == 0:
        env.say(INFO, "PG_STATEMENT_TIMEOUT_MS", "is 0: queries never time out", env_path)
    v = num("PG_POOL_ACQUIRE_TIMEOUT", as_float)
    if v is not None and v <= 0:
        env.say(WARN, "PG_POOL_ACQUIRE_TIMEOUT", f"is {v}: when all connections are busy a request fails at once "
                                                 "instead of waiting", env_path)
    v = num("STALL_THRESHOLD_MINS")
    if v is not None and v <= 0:
        env.say(WARN, "STALL_THRESHOLD_MINS", f"is {v}: every running table shows as stalled", env_path)
    v = num("STATS_PARALLELISM")
    if v is not None and v < 1:
        env.say(INFO, "STATS_PARALLELISM", f"is {v}: tables are read one at a time", env_path)
    v = num("AUTH_CACHE_TTL_SECS")
    if v is not None and v <= 0:
        env.say(WARN, "AUTH_CACHE_TTL_SECS", f"is {v}: nothing is cached, every request asks Microsoft Graph again", env_path)
    v = num("AUTH_CACHE_MAX_ENTRIES")
    if v is not None and v < 0:
        env.say(ERROR, "AUTH_CACHE_MAX_ENTRIES", f"is {v}: every sign-in fails (the cache empties itself and then "
                                                 "errors)", env_path)
    elif v == 0:
        env.say(WARN, "AUTH_CACHE_MAX_ENTRIES", "is 0: nothing is cached, every request asks Microsoft Graph again", env_path)
    p = (env.get("EPOD_CONFIG_PATH") or "").strip()
    if p:
        with at(env.src["EPOD_CONFIG_PATH"]):
            missing_file("EPOD_CONFIG_PATH", p, ": the backend quietly looks in the other places instead", level=WARN)


DEFAULT_TENANT = "3ac94b33-9135-4821-9502-eafda6592a35"
APP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")   # backend.sh and manage.py ENTRY_RE


def check_entry(where, entry, folder, who):
    """module:variable is a file in the folder with that name assigned at the top level."""
    if not APP_RE.match(entry):
        report(ERROR, where, f"'{entry}' doesn't look like module:variable (e.g. Backend:app): {who}")
        return
    if not check_files or not here_path(str(folder)) or not Path(folder).is_dir():
        return
    module, var = entry.split(":")
    path = Path(folder, *module.split("."))
    file = path.with_suffix(".py") if not path.is_dir() else path / "__init__.py"
    if not file.is_file():
        report(ERROR, where, f"'{entry}': there's no {file.name} in {folder}, so uvicorn can't load it: {who}")
        return
    try:
        tree = ast.parse(file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return
    names = {t.id for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign))
             for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)}
    names |= {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    names |= {a.asname or a.name for n in tree.body if isinstance(n, ast.ImportFrom) for a in n.names}
    if var not in names:
        report(ERROR, where, f"'{entry}': {file.name} has no '{var}' at the top level: {who}")


def check_service_settings(server, src, who, script, rules, folder):
    """What service.sh checks (PORT, timeouts, TLS pair) plus what supervise.py reads."""
    def say(level, name, msg):
        with at(src):
            report(level, name, msg)

    if "PORT" in server:
        p = server["PORT"]
        if not re.fullmatch(r"[0-9]{1,5}", p) or not 1 <= int(p) <= 65535:
            say(ERROR, "PORT", f"'{p}' isn't a port from 1 to 65535: {script} stops")
        elif int(p) < 1024 and os.name != "nt":
            say(WARN, "PORT", f"is {p}: ports below 1024 need root, so the server can't listen there as a normal user")
    bad = set()
    for name in ("GRACEFUL_TIMEOUT", "START_TIMEOUT"):
        if name in server and not re.fullmatch(r"[1-9][0-9]*", server[name]):
            say(ERROR, name, f"'{server[name]}' isn't a whole number of seconds (1 or more): {script} stops")
            bad.add(name)
    for name, rule in rules.items():
        if name in server and name not in bad:
            v = server[name].strip()
            if v and (as_int(v) is None or not rule["low"] <= as_int(v) <= rule["high"]):
                say(ERROR, name, f"'{server[name]}' must be a whole number from {rule['low']} to {rule['high']}: the "
                                 f"supervisor refuses to start, so {who} doesn't start")
    host = server.get("HOST", "0.0.0.0")
    if host not in ("0.0.0.0", "::") and check_files:
        try:
            ipaddress.ip_address(host)
            literal = True
        except ValueError:
            literal = False
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                s.bind((host, 0))
        except OSError:
            say(ERROR, "HOST", f"'{host}' isn't an address of this machine: {script} can't use it and says the port "
                               "is already in use")
        else:
            if not literal:
                say(INFO, "HOST", f"is a name: the server listens on the address it resolves to, {host}")
    for name in ("SUPERVISOR_PYTHON",):
        if server.get(name) and here_path(server[name]) and not runnable(server[name]):
            say(ERROR, name, f"isn't a program that can run here: {server[name]}: {script} stops")


def service_tls(server, cfg_cert, cfg_key, src, who, script):
    """The certificate the service script ends up with: TLS_CERT / TLS_KEY in .env.server win, even when empty;
    otherwise the Server Manager's [ssl] pair."""
    if "TLS_CERT" in server or "TLS_KEY" in server:
        cert, key, origin = server.get("TLS_CERT", "").strip(), server.get("TLS_KEY", "").strip(), src
    else:
        cert, key, origin = cfg_cert, cfg_key, "manager"
    if bool(cert) != bool(key):
        with at(src):
            report(ERROR, "TLS_CERT", f"and TLS_KEY go together (set both, or leave both empty for http): {script} stops"
                   + ("" if origin == src else " (TLS_CERT or TLS_KEY isn't in here, so the other comes from the "
                                               "Server Manager's [ssl])"))
        return None, None
    folder = Path(src).parent
    if cert and origin != src and check_files:
        for name, p in (("certfile", cert), ("keyfile", key)):
            full = full_path(p, folder)
            if here_path(p) and full is not None and not (full.is_file() and os.access(full, os.R_OK)):
                with at(src):
                    report(ERROR, "TLS_CERT" if name == "certfile" else "TLS_KEY",
                           f"isn't set here, so {script} uses the Server Manager's [ssl] {name}, which can't be read "
                           f"({p}): {script} stops. Fix [ssl], or set TLS_CERT= and TLS_KEY= (empty) here for http")
                return None, None
    return cert or None, key or None


def _backend_server(env, server, srv_path, be, script_rules):
    with at(srv_path):
        app = server.get("APP")
        if app is not None:
            check_entry("APP", app, be, "backend.sh stops")
        py = server.get("PYTHON_BIN")
        if py and here_path(py) and not runnable(py):
            report(ERROR, "PYTHON_BIN", f"isn't a program that can run here: {py}: backend.sh stops")
        elif not py and check_files and os.name != "nt" and not (be / "venv" / "bin" / "python").exists():
            report(INFO, "PYTHON_BIN", "not set and there's no venv yet: backend.sh creates one on the first start")
        fwd = server.get("FORWARDED_ALLOW_IPS", "")
        if fwd.strip() == "*":
            report(WARN, "FORWARDED_ALLOW_IPS", "is '*': anyone can send X-Forwarded-For and put any address in the "
                                                "audit log. List only your proxy's address")
        if server.get("ACCESS_LOG") not in (None, "", "0", "1"):
            report(WARN, "ACCESS_LOG", f"'{server['ACCESS_LOG']}' leaves uvicorn's access log off: only 1 turns it on")
    check_service_settings(server, srv_path, "the backend", "backend.sh", script_rules, be)
    BE["server"] = server
    BE["srv_path"] = srv_path


# ── the backend's config.ini ─────────────────────────────────────────────────
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")   # db_common._IDENT_RE
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")              # db_common._COLOR_RE
POSTGRES_KEYS = {"host", "port", "dbname", "user", "password", "schema", "rimdocs_schema", "sslmode"}
NAS_KEYS = {"base_prefix", "schema", "folder_table", "file_table"}
INI_SECTIONS = {"POSTGRES", "TABLES", "RIMDOCS_TABLES", "NAS"}


def backend_ini_path(be, env):
    """db_common._find_config: the first of these that exists (backend.sh runs it from the backend folder)."""
    configured = (env.get("EPOD_CONFIG_PATH") or os.environ.get("EPOD_CONFIG_PATH") or "")
    cands = [configured, be / "config" / "config.ini", be.parent / "config" / "config.ini", be / "config" / "config.ini",
             be / "config.ini", be / "config.ini"]
    found = [Path(c) for c in cands if c and Path(c).is_file()]
    return (found[0] if found else None), list(dict.fromkeys(found))


def table_name(raw_name, schema):
    """db_common.qualify + table_identifier: (schema, table) or None when the backend refuses it."""
    name = raw_name if "." in raw_name else f"{schema}.{raw_name}"
    parts = [p.strip() for p in name.split(".")]
    if len(parts) != 2 or not all(IDENT_RE.match(p) for p in parts):
        return None
    return parts[0], parts[1]


def check_backend_ini(be, env):
    path, found = backend_ini_path(be, env)
    if path is None:
        checking(be / "config.ini")
        report(ERROR, "(file)", "not found (looked for EPOD_CONFIG_PATH, config/config.ini and config.ini): every EPOD, "
                                "RIMDOCS and NAS page fails")
        return
    checking(path)
    BE["ini_path"] = path
    for other in found[1:]:
        report(INFO, "(file)", f"is the one the backend reads; {rel(other)} is there too but isn't used")
    cfg = read_ini(path, "so every EPOD, RIMDOCS and NAS page fails (500)")
    if cfg is None:
        return
    BE["ini"] = cfg
    ini_sections(cfg, INI_SECTIONS, "the backend")
    if not cfg.has_section("POSTGRES"):
        close = [s for s in cfg.sections() if _close(s, "POSTGRES")]
        report(ERROR, "[POSTGRES]", "is missing: every EPOD, RIMDOCS and NAS page fails" +
               (f" ([{close[0]}] isn't it: section names are case-sensitive)" if close else ""))
        return
    pg = cfg["POSTGRES"]
    ini_values("[POSTGRES]", pg)
    ini_section(cfg, "[POSTGRES]", "POSTGRES", POSTGRES_KEYS, "the backend")
    for key in ("host", "dbname", "user"):
        v = pg.get(key, "")
        if v and PLACEHOLDER_RE.search(v):
            report(ERROR, f"[POSTGRES] {key}", f"still has the example value {v}: the EPOD, RIMDOCS and NAS pages can't "
                                               "reach the database")
    if not pg.get("host"):
        report(INFO, "[POSTGRES] host", "not set: connects to localhost")
    if "dbname" not in pg:
        report(WARN, "[POSTGRES] dbname", "not set: libpq connects to a database named after the user")
    try:
        port = pg.getint("port", 5432)
    except ValueError:
        report(ERROR, "[POSTGRES] port", f"'{pg.get('port')}' isn't a number: every EPOD, RIMDOCS and NAS page fails")
        port = None
    if port is not None and not 1 <= port <= 65535:
        report(ERROR, "[POSTGRES] port", f"is {port}: every EPOD, RIMDOCS and NAS page fails")
    mode = pg.get("sslmode", "prefer")
    if mode not in LIBPQ_SSLMODES:
        report(ERROR, "[POSTGRES] sslmode", f"'{mode}' isn't one of {', '.join(LIBPQ_SSLMODES)}: every EPOD, RIMDOCS "
                                            "and NAS page fails")
    epod_schema = pg.get("schema", "public").strip()
    rim_schema = pg.get("rimdocs_schema", pg.get("schema", "public")).strip()
    for key, schema in (("schema", epod_schema), ("rimdocs_schema", rim_schema)):
        if not IDENT_RE.match(schema):
            report(ERROR, f"[POSTGRES] {key}", f"'{schema}' isn't a plain SQL name: the backend refuses every table in "
                                               "it" if schema else "is empty: the backend refuses every table in it")
    tables = {}
    for section, schema, page in (("TABLES", epod_schema, "EPOD"), ("RIMDOCS_TABLES", rim_schema, "RIMDOCS")):
        tables[section] = check_table_section(cfg, section, schema, page)
    BE["tables"] = tables
    BE["pg"] = pg
    check_nas(cfg, epod_schema)


def check_table_section(cfg, section, schema, page):
    """db_common.load_table_section: key = table | label | #colour per line."""
    w = f"[{section}]"
    if not cfg.has_section(section):
        close = [s for s in cfg.sections() if _close(s, section)]
        report(ERROR, w, f"is missing: the {page} stats page fails" +
               (f" ([{close[0]}] isn't it: section names are case-sensitive)" if close else ""))
        return []
    sec = cfg[section]
    ini_values(w, sec, inline_hash=False)
    out, seen = [], {}
    for key, raw in sec.items():
        kw = f"{w} {key}"
        parts = [p.strip() for p in raw.split("|")]
        name = table_name(parts[0], schema)
        if name is None:
            report(ERROR, kw, f"'{parts[0] or '(empty)'}' isn't a table name the backend accepts (a letter or _ first, "
                              f"then letters, digits, _ or $, up to 63 long; schema.table at most): the whole {page} page fails")
            continue
        if example_value(kw, key, raw):
            pass
        if any(c.isupper() for c in parts[0]):
            report(WARN, kw, f"'{parts[0]}' has capital letters: the backend quotes the name, so the table has to have "
                             "exactly these capitals in Postgres (tables made without quotes are lower case)")
        if len(parts) > 3:
            report(WARN, kw, "has more than three parts (table | label | #colour): the rest is ignored")
        if len(parts) > 2 and parts[2] and not COLOR_RE.match(parts[2]):
            report(WARN, kw, f"colour '{parts[2]}' isn't like #29B5E8, so a default colour is used")
        full = ".".join(name)
        if full in seen:
            report(WARN, kw, f"is the same table as {seen[full]}: it's shown twice")
        seen.setdefault(full, key)
        if section == "RIMDOCS_TABLES":
            t = name[1]
            chunks = "doc_chunks" + (t[len("ingestion_log"):] if t.startswith("ingestion_log") else f"_{t}")
            if not IDENT_RE.match(chunks):
                report(WARN, kw, f"its documents table would be {chunks}, longer than Postgres allows: the 'available' "
                                 "count shows nothing")
            out.append({"key": key, "schema": name[0], "table": name[1], "chunks": chunks})
        else:
            out.append({"key": key, "schema": name[0], "table": name[1]})
    if not list(sec.items()):
        report(ERROR, w, f"has no tables: the {page} stats page fails")
    return out


def check_nas(cfg, epod_schema):
    if not cfg.has_section("NAS"):
        report(INFO, "[NAS]", "not set: the NAS page reads epod1.folder_progress and epod1.file_data")
        nas = {}
    else:
        nas = cfg["NAS"]
        ini_values("[NAS]", nas)
        ini_section(cfg, "[NAS]", "NAS", NAS_KEYS, "the backend")
    schema = (nas.get("schema") or "epod1").strip()
    if not nas.get("schema") and epod_schema != "epod1" and cfg.has_section("NAS"):
        report(WARN, "[NAS] schema", f"not set: the NAS page reads schema epod1, not [POSTGRES] schema {epod_schema}")
    prefix = (nas.get("base_prefix") or r"\\jnj.com\grausdfsroot\ERIS\EPOD\Archive\eCTD").strip().rstrip("\\")
    if "/" in prefix and "\\" not in prefix:
        report(WARN, "[NAS] base_prefix", "uses / : folder paths are matched as they are stored (normally with \\)")
    out = {"prefix": prefix, "section": cfg.has_section("NAS")}
    for key, default in (("folder_table", "folder_progress"), ("file_table", "file_data")):
        raw = (nas.get(key) or default).strip()
        name = table_name(raw, schema)
        if name is None:
            report(ERROR, f"[NAS] {key}", f"'{raw}' isn't a table name the backend accepts: the NAS page fails")
        out[key] = name
    BE["nas"] = out


# ── the frontend ─────────────────────────────────────────────────────────────
VITE_FILES = (".env", ".env.local", ".env.production", ".env.production.local")   # `vite build` (production)
DEFAULT_CLIENT_ID = "574b1b8c-3ee9-44ef-9950-b29cab62a260"


def check_frontend(fe):
    files = [fe / n for n in VITE_FILES if (fe / n).is_file()]
    srv_path = fe / ".env.server"
    if not files and not srv_path.is_file():
        checking(fe)
        report(INFO, "(folder)", "not set up on this machine (no .env or .env.server): not checked")
        return
    FE["dir"] = fe
    known = vite_names(fe)
    parsed, where_set = {}, {}
    for p in files:
        checking(p)
        rows = read_vite_file(p) or []
        mine = {}
        for k, v, line in rows:
            if k in mine:
                report(WARN, k, f"is set twice (lines {mine[k]} and {line}): the last one is used")
            mine[k] = line
            if re.search(r"(?<!\\)\$(\{|[A-Za-z_])", v):
                report(WARN, k, "has a $ that Vite replaces with another variable's value (quotes don't stop it); "
                                "write \\$ for a dollar sign")
            if k in parsed and where_set[k] != p:
                with at(where_set[k]):
                    report(INFO, k, f"is set again in {p.name}, which wins")
            parsed[k] = v
            where_set[k] = p
    server = {}
    if srv_path.is_file():
        checking(srv_path)
        server = read_shell_env(srv_path, {"APP_DIR": str(fe), "SERVICE": "frontend", "LIB_DIR": str(REPO / "linux_manage"),
                                           "CONFIG_FILE": str(fe / "run" / "frontend.config")}) or {}
    shell_vite = {k: v for k, v in os.environ.items() if k.startswith("VITE_")}
    env = vite_expand(parsed, {k: v for k, v in os.environ.items() if not k.startswith("VITE_")})
    env = {k: v for k, v in env.items() if k.startswith("VITE_")}
    # frontend.sh exports .env.server before it builds, and Vite lets the environment win over the files
    built = {**env, **{k: v for k, v in server.items() if k.startswith("VITE_")}}
    main = files[0] if files else fe / ".env"
    FE["env"], FE["files"], FE["src"], FE["main"] = built, files, where_set, main
    if not files:
        checking(main)
        report(ERROR, "(file)", "no .env (or .env.local / .env.production): the build has no backend address")

    def say(level, k, msg):
        with at(where_set.get(k, main)):
            report(level, k, msg)

    for k in parsed:
        if not k.startswith("VITE_"):
            say(WARN, k, "isn't seen by the app: only VITE_ names reach the browser code")
        elif known and k not in known:
            with at(where_set[k]):
                not_read(k, k, known, "the frontend")
    for k, v in shell_vite.items():
        with at(main):
            report(WARN, k, "is set in this shell's environment: an npm run build from this shell uses it instead of "
                            "the .env files")
    for k, v in env.items():
        if v and PLACEHOLDER_RE.search(v):
            say(WARN, k, f"still has the example value: {v}")

    api = env.get("VITE_API_BASE_URL")
    if api is None:
        say(ERROR, "VITE_API_BASE_URL", "isn't set: the pages call their own server, which only serves pages, so no "
                                        "data loads (fine only behind a proxy that forwards the API to the backend)")
    elif not api.strip():
        say(WARN, "VITE_API_BASE_URL", "is empty: the pages call their own server, which only serves pages (fine "
                                       "only behind a proxy that forwards the API to the backend)")
    else:
        with at(where_set["VITE_API_BASE_URL"]):
            FE["api"] = web_address("VITE_API_BASE_URL", api.strip(), "a web address like https://host:8501: no page "
                                                                     "can load data")
    FE["manage"] = {}
    legacy = (env.get("VITE_MANAGE_API_URL") or "").strip()
    for k in sorted(known | set(env)):
        m = re.fullmatch(r"VITE_MANAGE_API_([A-Z0-9]+)_URL", k)
        if not m:
            continue
        v = (env.get(k) or "").strip() or legacy
        if (env.get(k) or "").strip():
            with at(where_set.get(k, main)):
                u = web_address(k, v.rstrip("/"), "a web address like https://host:8001: that Server Manager can't be reached")
            if u:
                FE["manage"][k] = u
        elif legacy:
            say(INFO, k, "not set: VITE_MANAGE_API_URL is used for it")
    if legacy:
        with at(where_set["VITE_MANAGE_API_URL"]):
            web_address("VITE_MANAGE_API_URL", legacy.rstrip("/"))
    if not any((env.get(k) or "").strip() for k in env if k.startswith("VITE_MANAGE_API_")):
        say(INFO, "VITE_MANAGE_API_DEV_URL", "no VITE_MANAGE_API_*_URL set: the Server Manager page has no servers")
    cid = (env.get("VITE_MSAL_CLIENT_ID") or "").strip()
    if cid and not GUID_RE.fullmatch(cid):
        say(ERROR, "VITE_MSAL_CLIENT_ID", f"'{cid}' isn't an application (client) ID: sign-in fails")
    tenant = (env.get("VITE_MSAL_TENANT_ID") or "").strip()
    FE["tenant"] = tenant.lower() or DEFAULT_TENANT
    if tenant and not GUID_RE.fullmatch(tenant):
        if tenant.lower() in ("common", "organizations", "consumers"):
            say(WARN, "VITE_MSAL_TENANT_ID", f"is {tenant}: people from any tenant get the sign-in page, then the "
                                             "backend refuses them. Use your tenant ID")
        else:
            say(INFO, "VITE_MSAL_TENANT_ID", f"'{tenant}' isn't a tenant ID (GUID), so it can't be compared with "
                                             "AZURE_TENANT_ID here")
        FE["tenant"] = None
    host = (env.get("VITE_MSAL_AUTHORITY_HOST") or "").strip()
    if host:
        with at(where_set["VITE_MSAL_AUTHORITY_HOST"]):
            u = web_address("VITE_MSAL_AUTHORITY_HOST", host)
            if u and u.path.strip("/"):
                report(WARN, "VITE_MSAL_AUTHORITY_HOST", "has a path: the tenant is added after it "
                                                         f"({host.rstrip('/')}/<tenant>), so leave it at the host")
            if u and u.scheme != "https":
                report(ERROR, "VITE_MSAL_AUTHORITY_HOST", "isn't https: MSAL refuses it, so sign-in fails")
    graph = (env.get("VITE_GRAPH_BASE_URL") or "").strip()
    if graph:
        with at(where_set["VITE_GRAPH_BASE_URL"]):
            web_address("VITE_GRAPH_BASE_URL", graph)
    FE["graph"] = graph.rstrip("/") or "https://graph.microsoft.com/v1.0"

    # the build is what's served: values are baked in when it's made
    dist = Path(server.get("DIST_DIR") or fe / "dist")
    if check_files and (dist / "index.html").is_file():
        js = ""
        for p in (dist / "assets").glob("*.js"):
            try:
                js += p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                pass
        for k, v in sorted(built.items()):
            v = v.strip().rstrip("/") if k.endswith("_URL") else v.strip()
            if js and v and k in known and v not in js and v.isascii() and "\\" not in v and '"' not in v:
                src = srv_path if k in server else where_set.get(k, main)
                with at(src):
                    report(WARN, k, "isn't in the build that's served (dist/ was built with another value): "
                                    "run frontend.sh restart to rebuild")
    elif check_files and files:
        with at(main):
            report(INFO, "dist", "no build yet: frontend.sh start builds one first")

    if srv_path.is_file():
        check_frontend_server(fe, server, srv_path)
    else:
        with at(srv_path):
            report(INFO, "(file)", "not found: frontend.sh uses its defaults (port 8502, http, node from PATH); only "
                                   "needed on the Linux server")


def node_engines_ok(version, rng):
    """'v20.19.1' against '^20.19.0 || >=22.12.0' (the forms Vite and package.json use)."""
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", version)
    if not m:
        return True
    have = tuple(int(x) for x in m.groups())
    for part in rng.split("||"):
        ok = True
        for cond in part.split():
            c = re.match(r"(\^|>=|>|<=|<|=)?v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", cond)
            if not c:
                continue
            want = tuple(int(x or 0) for x in c.groups()[1:])
            op = c.group(1) or "="
            if op == "^":
                ok &= have >= want and have[0] == want[0]
            elif op == ">=":
                ok &= have >= want
            elif op == ">":
                ok &= have > want
            elif op == "<=":
                ok &= have <= want
            elif op == "<":
                ok &= have < want
            else:
                ok &= have[:len([x for x in c.groups()[1:] if x])] == want[:len([x for x in c.groups()[1:] if x])]
        if ok:
            return True
    return False


def dev_dependency(fe, name):
    try:
        return name in json.loads((fe / "package.json").read_text(encoding="utf-8")).get("devDependencies", {})
    except (OSError, ValueError):
        return False


def check_frontend_server(fe, server, srv_path):
    checking(srv_path)
    scripts = [REPO / "linux_manage" / n for n in ("frontend.sh", "service.sh")] + [fe / "server.mjs"]
    sup_rules = py_env([REPO / "linux_manage" / "supervise.py"])
    names = shell_names(*scripts) | set(sup_rules)
    for k in server:
        if k.startswith("VITE_"):
            report(WARN, k, "is exported by frontend.sh before it builds, so it wins over frontend/.env for builds "
                            "made by frontend.sh (a plain npm run build doesn't see it). Keep VITE_ settings in .env")
        elif script_owned(k, srv_path, "frontend.sh"):
            continue
        elif k == "NODE_ENV" and server[k].strip() == "production" and dev_dependency(fe, "vite"):
            report(ERROR, k, "is production, so npm ci skips devDependencies, vite among them: frontend.sh's build "
                             "fails. Leave it out")
        elif k not in names and not outside_name(k) and not k.startswith("NODE_"):
            not_read(k, k, names, "frontend.sh or server.mjs")
    for k, v in server.items():
        if v and PLACEHOLDER_RE.search(v):
            report(WARN, k, "still has the example value" + shown(k, v))
    for name, tool in (("NODE_BIN", "node"), ("NPM_BIN", "npm")):
        p = server.get(name)
        if p:
            if here_path(p) and not runnable(p):
                report(ERROR, name, f"isn't a program that can run here: {p}: frontend.sh stops")
        elif check_files and os.name != "nt":
            found = shutil.which(tool)
            if not found:
                report(ERROR, name, f"not set and {tool} isn't on this shell's PATH: frontend.sh stops")
            elif Path(found).parent.as_posix() not in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
                report(WARN, name, f"not set: {tool} is at {found}, which isn't on cron's usual PATH (/usr/bin:/bin), so "
                                   "frontend.sh run from cron can't find it and stops. Set the full path")
    node = server.get("NODE_BIN") or (shutil.which("node") if check_files else None)
    if node and check_files and here_path(node) and runnable(node):
        try:
            version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            version = ""
        for pkg, what in ((fe / "node_modules" / "vite" / "package.json", "Vite"), (fe / "package.json", "package.json")):
            try:
                rng = json.loads(pkg.read_text(encoding="utf-8")).get("engines", {}).get("node")
            except (OSError, ValueError):
                rng = None
            if version and rng and not node_engines_ok(version, rng):
                report(ERROR, "NODE_BIN" if server.get("NODE_BIN") else "node", f"is {version}, but {what} needs node "
                                                                                f"{rng}: the build fails")
                break
    if server.get("DIST_DIR"):
        report(WARN, "DIST_DIR", "makes server.mjs serve that folder, but frontend.sh builds into dist/: after a restart "
                                 "the old files are still served")
    check_service_settings(server, srv_path, "the frontend", "frontend.sh", sup_rules, fe)
    if check_files and not (fe / "node_modules").is_dir():
        report(INFO, "node_modules", "not installed yet: frontend.sh installs packages first")
    FE["server"] = server
    FE["srv_path"] = srv_path


# ── the Server Manager (linux_manage) ────────────────────────────────────────
MANAGER_SECTIONS = {"manager": {"host", "port"}, "backend": {"name", "dir", "port", "entry"},
                    "frontend": {"name", "dir", "port", "entry"}, "ssl": {"certfile", "keyfile"},
                    "scripts": {"backend", "frontend"}, "repo": {"dir", "username", "password"}, "search_paths": None}


def check_manager(lm):
    env_path, cfg_path = lm / ".env", lm / "config.ini"
    dirs_path = lm / "service_directories.json"
    if not (env_path.is_file() or cfg_path.is_file() or dirs_path.is_file()):
        checking(lm)
        report(INFO, "(folder)", "not set up on this machine (no .env or config.ini): not checked")
        return
    MGR["dir"] = lm
    cfg = manager_env(lm, env_path)
    check_service_dirs(dirs_path, cfg)


def manager_env(lm, env_path):
    cfg_path = Path(os.environ.get("MANAGE_CONFIG") or lm / "config.ini")
    rules = py_env([lm / "manage.py"])
    names = set(rules) | literal_names([lm / "manage.py"])
    env = Env()
    checking(env_path)
    if env_path.is_file():
        seen, filled = {}, {}
        for k, v, line, single in read_dotenv(env_path) or []:
            if k in seen:
                report(WARN, k, f"is set twice (lines {seen[k]} and {line}): the last one is used")
            seen[k] = line
            filled[k] = v if single else dotenv_fill(v, {**filled, **os.environ})
        for k, v in filled.items():
            env.put(k, v, env_path)
        if (env.get("MANAGE_CONFIG") or "").strip():
            cfg_path = Path(env["MANAGE_CONFIG"].strip())
    else:
        report(ERROR, "(file)", "not found: AD_GROUP_ADMIN isn't set anywhere, so every request is refused (fine only "
                                "if the manager's own environment sets it)")
    for k, v in env.items():
        if k not in names and not outside_name(k):
            not_read(k, k, names, "the Server Manager")
        elif k.startswith("PYTHON") and k not in rules:
            report(WARN, k, "is read by Python when it starts, before .env is loaded: set it in start.sh's environment")
        if k in rules:
            check_typed(k, v, rules[k], "the Server Manager")
        if v and PLACEHOLDER_RE.search(v):
            report(WARN, k, "still has the example value" + shown(k, v))
    if "MANAGE_CONFIG" in env and not env["MANAGE_CONFIG"].strip():
        report(ERROR, "MANAGE_CONFIG", "is empty: the Server Manager looks for its config.ini in the wrong place and "
                                       "won't start. Remove the line")
    if not any(g.strip() for g in (env.get("AD_GROUP_ADMIN") or "").split(",")) and env_path.is_file():
        report(ERROR, "AD_GROUP_ADMIN", "is empty: every request to the Server Manager is refused (nobody can use it)")
    MGR["origins"] = origin_list(env, "ALLOWED_ORIGINS", env_path, star_ok=False)
    if env_path.is_file() and not (env.get("ALLOWED_ORIGINS") or "").strip():
        report(ERROR, "ALLOWED_ORIGINS", "isn't set: browsers block every call from the frontend to the Server Manager")
    MGR["tenants"] = tenant_list(env, "AZURE_TENANT_ID", env_path, DEFAULT_TENANT)
    for name, msg in (("TERMINAL_IDLE_SECONDS", "every terminal closes as soon as it opens"),
                      ("TERMINAL_MAX_SESSIONS", "no terminal can be opened")):
        v = as_int(env.get(name)) if (env.get(name) or "").strip() else None
        if v is not None and v <= 0:
            report(ERROR, name, f"is {v}: {msg}")
    v = as_int(env.get("TERMINAL_KEEP_SECONDS")) if (env.get("TERMINAL_KEEP_SECONDS") or "").strip() else None
    if v is not None and v <= 0:
        report(WARN, "TERMINAL_KEEP_SECONDS", f"is {v}: a closed terminal can't be picked up again, it ends right away")
    v = as_int(env.get("AUTH_CACHE_SECONDS")) if (env.get("AUTH_CACHE_SECONDS") or "").strip() else None
    if v is not None and v <= 0:
        report(WARN, "AUTH_CACHE_SECONDS", f"is {v}: every call asks Microsoft Graph again")
    graph = (env.get("GRAPH_BASE_URL") or "").strip()
    if graph:
        web_address("GRAPH_BASE_URL", graph)
    MGR["graph"] = graph.rstrip("/") or "https://graph.microsoft.com/v1.0"
    MGR["env"] = env

    checking(cfg_path)
    MGR["cfg_path"] = cfg_path
    if not cfg_path.is_file():
        report(ERROR, "(file)", "not found: the Server Manager won't start (copy config.example to config.ini)")
        return None
    cfg = read_ini(cfg_path, "so the Server Manager won't start")
    if cfg is None:
        return None
    MGR["cfg"] = cfg
    start_sh = lm / "start.sh"
    starter = "start.sh" if start_sh.is_file() else None
    ini_sections(cfg, set(MANAGER_SECTIONS), "the Server Manager")
    for name, keys in MANAGER_SECTIONS.items():
        if cfg.has_section(name):
            ini_values(f"[{name}]", cfg[name])
            if keys is not None:
                ini_section(cfg, f"[{name}]", name, keys, "the Server Manager")

    def get(section, key, default=""):
        return cfg[section].get(key, default) if cfg.has_section(section) else default

    port_raw = get("manager", "port", "8001")
    port = as_int(port_raw)
    if port is None or not 1 <= port <= 65535:
        report(ERROR, "[manager] port", f"'{port_raw}' isn't a port from 1 to 65535: the Server Manager won't start")
        port = None
    if starter and cfg.lines.get(("manager", "port"), (0, "="))[1] == ":":
        report(WARN, "[manager] port", "is written with ':' and start.sh only reads 'port = ...': start.sh checks port "
                                       "8001, so it reports a failed start and stops the manager")
    if starter and cfg.lines.get(("ssl", "certfile"), (0, "="))[1] == ":":
        report(WARN, "[ssl] certfile", "is written with ':' and start.sh only reads 'certfile = ...': start.sh checks "
                                       "http, so it reports a failed start and stops the manager")
    host = get("manager", "host", "0.0.0.0")
    cert, key = get("ssl", "certfile"), get("ssl", "keyfile")
    for name, p in (("certfile", cert), ("keyfile", key)):
        if p and not WIN_PATH_RE.match(p) and not p.startswith(("/", "~")):
            report(WARN, f"[ssl] {name}", "is relative: it's taken from whatever folder the manager is started in")
    files_there = all(full_path(p, Path.cwd()).is_file() for p in (cert, key)) if cert and key and check_files else True
    use_ssl = bool(cert and key) and files_there
    MGR["port"], MGR["https"], MGR["host"] = port, use_ssl, host
    if use_ssl:   # a file that isn't there doesn't stop it, it just serves http (said below)
        check_cert_pair("[ssl] certfile", cert, "[ssl] keyfile", key, "the Server Manager",
                        hosts=sorted({u.hostname for u in FE.get("manage", {}).values()
                                      if port and url_port(u) == port and points_here(u.hostname)}), base=Path.cwd())
    then = (", while start.sh checks https, gives up after 20 s and stops it again" if starter and cert else "")
    if cert and not key:
        report(ERROR, "[ssl] keyfile", "isn't set but certfile is: the Server Manager quietly serves plain http" + then)
    elif cert and not use_ssl:
        report(ERROR, "[ssl]", "a certificate file isn't there, so the Server Manager quietly serves plain http" + then)
    elif key and not cert:
        report(WARN, "[ssl] keyfile", "is set without certfile: the Server Manager serves plain http")
    if starter and host not in ("0.0.0.0", "::", "127.0.0.1", "localhost") and check_files:
        try:
            if not ipaddress.ip_address(host).is_loopback:
                report(WARN, "[manager] host", f"is {host}: start.sh checks localhost, which the manager then doesn't "
                                               "answer on, so start.sh reports a failed start and stops it")
        except ValueError:
            pass

    # the services it runs
    for service, script in (("backend", "backend.sh"), ("frontend", "frontend.sh")):
        if not cfg.has_section(service):
            report(WARN, f"[{service}]", f"is missing: the {service} can't be started or stopped from the panel")
            continue
        d = get(service, "dir")
        w = f"[{service}] dir"
        own = env_server_keys(d) if d and here_path(d) else {}
        if not d:
            report(ERROR, w, f"isn't set: starting the {service} from the panel fails")
        elif not missing_file(w, d, f": starting the {service} from the panel fails", kind="folder") and here_path(d):
            for f in (["package.json", "server.mjs"] if service == "frontend" else []):
                if not (Path(d) / f).is_file():
                    report(ERROR, w, f"has no {f}: this isn't the frontend folder")
            mine = REPO / service
            if (mine / ".env").is_file() or (mine / ".env.server").is_file():
                if Path(d).resolve() != mine.resolve():
                    report(INFO, w, f"is {d}, not this checkout's {service} folder: the panel runs that one")
        p_raw = get(service, "port")
        if p_raw and (as_int(p_raw) is None or not 1 <= as_int(p_raw) <= 65535):
            if own.get("PORT"):
                report(WARN, f"[{service}] port", f"'{p_raw}' isn't a port number (not used: its .env.server sets PORT)")
            else:
                report(ERROR, f"[{service}] port", f"'{p_raw}' isn't a port from 1 to 65535: {script} stops")
        if service == "backend":
            entry = get(service, "entry")
            if entry and not APP_RE.match(entry):
                report(ERROR, "[backend] entry", f"'{entry}' doesn't look like module:variable (e.g. Backend:app): the "
                                                 "panel refuses to start or restart the backend")
            elif d and not own.get("APP"):
                check_entry("[backend] entry" if entry else w, entry or "Backend:app", d,
                            "backend.sh can't start it" + ("" if entry else " (no entry here and no APP in its .env.server)"))
        elif get(service, "entry"):
            if not APP_RE.match(get(service, "entry")):
                report(ERROR, "[frontend] entry", "doesn't look like module:variable, and the panel checks it even for "
                                                  "the frontend: it refuses to start or restart the frontend")
            else:
                report(WARN, "[frontend] entry", "does nothing: frontend.sh has no entry. Remove it")
        sc = get("scripts", service)
        if not sc:
            report(ERROR, f"[scripts] {service}", f"isn't set: the panel can't start or stop the {service}")
        else:
            missing_file(f"[scripts] {service}", sc, f": the panel can't start or stop the {service}")
        MGR[service] = {"dir": d, "port": p_raw, "cert": cert, "key": key}
    repo_dir = get("repo", "dir")
    if repo_dir:
        if not missing_file("[repo] dir", repo_dir, ": Git pull fails", kind="folder") and here_path(repo_dir) \
                and not (Path(repo_dir) / ".git").exists():
            report(WARN, "[repo] dir", f"isn't a git checkout (no .git in {repo_dir}): Git pull fails")
    if get("repo", "password") and (env.get("REPO_PASSWORD") or "").strip():
        report(INFO, "[repo] password", "is ignored: REPO_PASSWORD in .env wins")
    if cfg.has_section("search_paths"):
        for k, v in cfg["search_paths"].items():
            if v.strip():
                missing_file(f"[search_paths] {k}", v.strip(), ": the panel can't switch to folders in it", level=WARN,
                             kind="folder")
    if starter:
        check_script_file(start_sh, lm / "start.sh.example")
    return cfg


def env_server_keys(folder):
    """<folder>/.env.server read the way manage.py's read_env_server reads it."""
    out = {}
    try:
        text = (Path(folder) / ".env.server").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        if re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
            out[k] = v.split(" #", 1)[0].strip().strip("'\"")
    return out


def switch_port_problem(port):
    """What the panel's switch request does with this port: the page leaves out empty ones (0, "", null) and the
    manager's model (int, 1 to 65535, read leniently from JSON) checks the rest."""
    if port in (None, 0, "", False):
        return None
    if port is True:
        return "true"
    try:
        from typing import Annotated, Optional

        from pydantic import Field, TypeAdapter, ValidationError
    except ImportError:
        v = as_int(port) if isinstance(port, (int, str)) else (int(port) if isinstance(port, float) and port.is_integer()
                                                               else None)
        return None if v is not None and 1 <= v <= 65535 else "isn't a port number from 1 to 65535"
    try:
        TypeAdapter(Optional[Annotated[int, Field(ge=1, le=65535)]]).validate_json(json.dumps(port))
    except ValidationError:
        return "isn't a port number from 1 to 65535"
    return None


def check_service_dirs(path, cfg):
    checking(path)
    if not path.is_file():
        report(INFO, "(file)", "not found: the panel's folder picker is empty")
        return
    raw = read_bytes(path)
    if raw is None:
        return
    dupes = []

    def no_dupes(pairs):
        keys = [k for k, _ in pairs]
        dupes.extend(k for k in set(keys) if keys.count(k) > 1)
        return dict(pairs)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=no_dupes)
    except (UnicodeDecodeError, ValueError) as e:
        report(ERROR, "(file)", f"isn't valid JSON ({str(e).splitlines()[0][:100]}): the panel's folder picker fails")
        unreadable.append(str(path))
        return
    for k in sorted(set(dupes)):
        report(WARN, k, "is there twice: only the last one counts")
    if not isinstance(data, dict):
        report(ERROR, "(file)", "must be a JSON object {...}: the panel's folder picker fails")
        return
    for k in data:
        if k not in ("backend", "frontend") and not k.startswith("_"):
            not_read(k, k, {"backend", "frontend"}, "the Server Manager")
    roots = [Path.home().resolve()]
    if cfg is not None and cfg.has_section("search_paths"):
        roots += [Path(v.strip()).resolve() for v in cfg["search_paths"].values() if v.strip()]
    for svc in ("backend", "frontend"):
        items = data.get(svc) or []
        if not isinstance(items, list):
            report(ERROR, svc, "must be a list [...]: the panel's folder picker fails")
            continue
        seen = {}
        for i, e in enumerate(items):
            w = f"{svc}[{i}]"
            if not isinstance(e, dict) or not str(e.get("path") or "").strip():
                report(WARN, w, "has no path, so it isn't shown")
                continue
            keys = {"label", "path", "port", "notes"} | ({"entry"} if svc == "backend" else set())
            for k in e:
                if k not in keys:
                    not_read(f"{w}.{k}", k, keys, "the Server Manager",
                             " (the frontend has no entry)" if k == "entry" else "")
            p = str(e["path"]).strip()
            port = e.get("port")
            problem = switch_port_problem(port)
            if problem:
                report(ERROR if problem != "true" else WARN, f"{w}.port",
                       "true is sent as port 1" if problem == "true" else f"'{port}' {problem}: switching to it fails")
            entry = e.get("entry")
            if svc == "backend" and entry not in (None, "") and (not isinstance(entry, str) or not APP_RE.match(entry)):
                report(ERROR, f"{w}.entry", f"'{entry}' doesn't look like module:variable: switching to it fails")
            elif svc == "backend" and entry and here_path(p) and Path(p).is_dir():
                check_entry(f"{w}.entry", entry, p, "the backend won't start from that folder")
            if p in seen:
                report(WARN, f"{w}.path", f"is the same folder as {svc}[{seen[p]}]")
            seen.setdefault(p, i)
            if here_path(p):
                if not Path(p).is_dir():
                    report(WARN, f"{w}.path", f"folder not found: {p}")
                else:
                    r = Path(p).resolve()
                    if not any(r == root or root in r.parents for root in roots):
                        report(WARN, f"{w}.path", "is outside this user's home folder and [search_paths]: the panel "
                                                  "refuses to switch to it")


def check_script_file(path, example):
    """A start script copied from its .example."""
    with at(path):
        raw = path.read_bytes()
        if path.suffix == ".sh" and b"\r\n" in raw:
            report(ERROR, "(file)", "has Windows line endings: bash fails on it ($'\\r': command not found). "
                                    "Convert it with dos2unix")
        if path.suffix == ".bat" and b"\n" in raw and b"\r\n" not in raw:
            report(WARN, "(file)", "has Unix line endings: cmd.exe can miss labels (goto) in such files. Save it with "
                                   "Windows line endings")
        if example.is_file() and raw.replace(b"\r\n", b"\n") != example.read_bytes().replace(b"\r\n", b"\n"):
            report(INFO, "(file)", f"differs from {example.name}: an older copy keeps old bugs")


# ── agents ───────────────────────────────────────────────────────────────────
AGENT_KEYS = {"script_path", "script_args", "python_exe", "log_path", "terminal_log", "server_name", "host", "port",
              "agent_token", "run_as_module", "stop_timeout", "ssl_certfile", "ssl_keyfile"}


def agent_dirs():
    """Folders holding an agent (*_agent.py): this one and two levels down."""
    skip = {"node_modules", "venv", ".venv", ".git", "__pycache__", "dist"}

    def subdirs(d):
        try:
            return [p for p in d.iterdir() if p.is_dir() and p.name not in skip]
        except OSError:
            return []
    found = [REPO] + subdirs(REPO)
    found += [p for d in subdirs(REPO) for p in subdirs(d)]
    return [d for d in found if any(d.glob("*_agent.py"))]


def check_agent(cfg_path):
    checking(cfg_path)
    who = "the agent won't start"
    if not cfg_path.is_file():
        report(INFO, "(file)", "not found: this agent isn't set up on this machine")
        return
    cfg = read_ini(cfg_path, who)
    if cfg is None:
        return
    ini_sections(cfg, {"app"}, "the agent")
    if not cfg.has_section("app"):
        report(ERROR, "[app]", f"is missing: {who}")
        return
    app = cfg["app"]
    ini_values("[app]", app)
    ini_section(cfg, "[app]", "app", AGENT_KEYS, "the agent")

    def get(k):
        return (app.get(k) or "").strip()

    windows = bool(WIN_PATH_RE.match(get("SCRIPT_PATH") or get("PYTHON_EXE"))) or cfg_path.parent.name.lower() in \
        ("windows", "windows_manage")
    for k in ("SCRIPT_PATH", "PYTHON_EXE", "LOG_PATH", "TERMINAL_LOG", "AGENT_TOKEN"):
        if not get(k):
            report(ERROR, f"[app] {k}", f"isn't set: {who}")
    for k in app:
        v = app[k]
        if v and PLACEHOLDER_RE.search(v):
            report(WARN, f"[app] {k.upper()}", "still has the example value" + shown(k, v))
    token = get("AGENT_TOKEN")
    if token and len(token) < 24:
        report(ERROR, "[app] AGENT_TOKEN", f"is shorter than 24 characters: {who}. Make one with: "
                                           "python -c \"import secrets; print(secrets.token_urlsafe(32))\"")
    port_raw = app.get("PORT", "8090")
    port = as_int(port_raw)
    if port == 0:
        report(ERROR, "[app] PORT", "is 0: the agent listens on a random port, so neither the backend nor the start "
                                    "script can reach it")
        port = None
    elif port is None or not 0 < port <= 65535:
        report(ERROR, "[app] PORT", f"'{port_raw}' isn't a port from 1 to 65535: {who}")
        port = None
    stop = app.get("STOP_TIMEOUT", "20")
    if as_float(stop) is None:
        report(ERROR, "[app] STOP_TIMEOUT", f"'{stop}' isn't a number of seconds: {who}")
    elif as_float(stop) <= 0:
        report(WARN, "[app] STOP_TIMEOUT", f"is {stop}: Stop kills the pipeline at once, without letting it finish")
    flag = (app.get("RUN_AS_MODULE") or "False").strip().lower()
    if flag not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        report(WARN, "[app] RUN_AS_MODULE", f"'{app['RUN_AS_MODULE']}' counts as False: only 1, true, yes or on turn it on")
    import shlex
    try:
        shlex.split(app.get("SCRIPT_ARGS", ""), posix=not windows)
    except ValueError as e:
        report(ERROR, "[app] SCRIPT_ARGS", f"can't be split into arguments ({e}): {who}")
    sp = get("SCRIPT_PATH")
    if sp:
        if not (WIN_PATH_RE.match(sp) or sp.startswith("/")):
            report(WARN, "[app] SCRIPT_PATH", "is relative: it's taken from the folder the agent was started in")
        else:
            missing_file("[app] SCRIPT_PATH", sp, ": Start fails")
    py = get("PYTHON_EXE")
    if py and here_path(py) and not runnable(py):
        report(ERROR, "[app] PYTHON_EXE", f"isn't a program that can run here: {py}: Start fails")
    lp, tl = get("LOG_PATH"), get("TERMINAL_LOG")
    if lp and tl and os.path.normcase(os.path.abspath(lp)) == os.path.normcase(os.path.abspath(tl)):
        report(ERROR, "[app] TERMINAL_LOG", "is the same file as LOG_PATH: every Start empties it, so the pipeline's "
                                            "own log is lost")
    if lp and here_path(lp) and not Path(lp).is_file():
        report(INFO, "[app] LOG_PATH", f"not there yet: {lp}: the Logs tab stays empty until the pipeline writes it")
    if tl and here_path(tl) and not Path(tl).parent.is_dir():
        report(INFO, "[app] TERMINAL_LOG", "its folder doesn't exist yet: the agent makes it on the first Start")
    cert, key = get("SSL_CERTFILE"), get("SSL_KEYFILE")
    https = bool(cert and key)
    script = cfg_path.parent / ("start.bat" if windows else "start.sh")
    if cert and not key:
        report(ERROR, "[app] SSL_CERTFILE", f"is set without SSL_KEYFILE: the agent serves plain http, but {script.name} "
                                            "checks https, so it reports a failed start")
    elif key and not cert:
        report(WARN, "[app] SSL_KEYFILE", "is set without SSL_CERTFILE: the agent serves plain http")
    if https:
        hosts = []
        for a in BE.get("agents", {}).values():
            if a["token"] == token and a["u"].scheme == "https" and port and url_port(a["u"]) == port:
                hosts.append(a["u"].hostname)
        check_cert_pair("[app] SSL_CERTFILE", cert, "[app] SSL_KEYFILE", key, "the agent", hosts=hosts)
    host = get("HOST") or "0.0.0.0"
    if host not in ("0.0.0.0", "::"):
        try:
            if not ipaddress.ip_address(host).is_loopback:
                report(WARN, "[app] HOST", f"is {host}: {script.name} checks localhost, which the agent then doesn't "
                                           "answer on, so it reports a failed start")
        except ValueError:
            pass
    # the start script reads PORT and SSL_CERTFILE its own way
    for k in ("port", "ssl_certfile"):
        if cfg.lines.get(("app", k), (0, "="))[1] == ":":
            report(WARN, f"[app] {k.upper()}", f"is written with ':' and {script.name} only reads '{k.upper()} = ...': "
                                               "it checks the wrong address and reports a failed start")
    if script.is_file():
        check_script_file(script, cfg_path.parent / (script.name + ".example"))
        text = script.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'set "AGENT=%AGENT_DIR%([^"]+)"', text) or re.search(r'"\$AGENT_DIR/([^"]+\.py)"', text)
        if m and check_files and not (cfg_path.parent / m.group(1)).is_file():
            with at(script):
                report(ERROR, "(file)", f"starts {m.group(1)}, which isn't in this folder")
    else:
        report(INFO, script.name, f"not found: copy {script.name}.example to {script.name} to start the agent with it")
    AGENTS.append({"dir": cfg_path.parent, "file": cfg_path, "token": token, "port": port, "https": https,
                   "host": host, "windows": windows})


# ── how the pieces fit ───────────────────────────────────────────────────────
def service_address(kind):
    """Port, https and certificate of the backend or frontend as backend.sh / frontend.sh will run it: .env.server
    first, then what the Server Manager passes (its config.ini when it manages this folder, else what it passed
    last time, kept in run/<service>.config for cron)."""
    info = BE if kind == "backend" else FE
    if "dir" not in info:
        return None
    server = info.get("server", {})
    src = info.get("srv_path")
    mgr = MGR.get(kind) or {}
    managed = bool(mgr.get("dir")) and here_path(mgr["dir"]) and Path(mgr["dir"]).resolve() == Path(info["dir"]).resolve()
    if managed:
        passed = {"CONFIG_PORT": mgr.get("port") or "", "CONFIG_TLS_CERT": mgr.get("cert") or "",
                  "CONFIG_TLS_KEY": mgr.get("key") or ""}
    else:
        passed = {}
        try:
            for line in (Path(info["dir"]) / "run" / f"{kind}.config").read_text(encoding="utf-8").splitlines():
                m = re.fullmatch(r"(CONFIG_[A-Z_]+)=(.*)", line.strip())
                if m:
                    passed[m.group(1)] = re.sub(r"\\(.)", r"\1", m.group(2))   # printf %q
        except OSError:
            pass
    port = server.get("PORT") or passed.get("CONFIG_PORT") or ("8501" if kind == "backend" else "8502")
    cert, key = passed.get("CONFIG_TLS_CERT", ""), passed.get("CONFIG_TLS_KEY", "")
    script = "backend.sh" if kind == "backend" else "frontend.sh"
    cert, key = service_tls(server, cert or "", key or "", src or Path(info["dir"]) / ".env.server",
                            f"the {kind}", script)
    return {"port": as_int(port), "https": bool(cert and key), "cert": cert, "key": key, "managed": managed}


def cross_checks():
    be, fe = service_address("backend"), service_address("frontend")
    mgr_port = MGR.get("port")
    # one machine, one port each
    ports = [("backend", be and be["port"]), ("frontend", fe and fe["port"]), ("Server Manager", mgr_port)]
    taken = {}
    for who, p in ports:
        if p and p in taken:
            with at(FE.get("srv_path") if who == "frontend" else BE.get("srv_path") if who == "backend"
                    else MGR.get("cfg_path") or REPO / "linux_manage" / "config.ini"):
                report(ERROR, "PORT" if who != "Server Manager" else "[manager] port",
                       f"the {who} and the {taken[p]} both use port {p}: the second can't start")
        taken.setdefault(p, who)
    by_port = {}
    for a in AGENTS:
        if not a["port"]:
            continue
        with at(a["file"]):
            if not a["windows"] and a["port"] in taken:
                report(WARN, "[app] PORT", f"is {a['port']}, the {taken[a['port']]}'s port: if both run on one machine, "
                                           "the second can't start")
            other = by_port.get((a["windows"], a["port"]))
            if other:
                report(WARN, "[app] PORT", f"is {a['port']}, the same as {rel(other['file'])}: if both agents run on "
                                           "one machine, the second can't start")
        by_port.setdefault((a["windows"], a["port"]), a)

    # certificates of the backend and frontend: they must cover the names browsers use for them
    api = FE.get("api")
    hosts = [api.hostname] if be and api and api.scheme == "https" and url_port(api) == be["port"] \
        and points_here(api.hostname) else []
    if be and be["cert"]:
        with at(BE.get("srv_path") or BE["dir"] / ".env.server"):
            check_cert_pair("TLS_CERT", be["cert"], "TLS_KEY", be["key"], "the backend", hosts, base=BE["dir"])
    if fe and fe["cert"]:
        origins = set(BE.get("origins", [])) | set(MGR.get("origins", []))
        fhosts = sorted({urlparse(o).hostname for o in origins if o != "*" and urlparse(o).scheme == "https"
                         and url_port(urlparse(o)) == fe["port"]})
        with at(FE.get("srv_path") or FE["dir"] / ".env.server"):
            check_cert_pair("TLS_CERT", fe["cert"], "TLS_KEY", fe["key"], "the frontend", fhosts, base=FE["dir"])

    # the frontend calls the backend and the Server Managers from the browser
    if fe and FE.get("api"):
        u = FE["api"]
        with at(FE["src"].get("VITE_API_BASE_URL", FE["main"])):
            if fe["https"] and u.scheme == "http" and not points_here_loopback(u.hostname):
                report(ERROR, "VITE_API_BASE_URL", "is http, but the frontend is served over https: browsers block "
                                                   "every call (mixed content)")
            if be and be["port"] and check_files:
                here = points_here(u.hostname)
                if here is None:
                    report(WARN, "VITE_API_BASE_URL", f"{u.hostname} doesn't resolve from this machine")
                elif here and url_port(u) == be["port"] and (u.scheme == "https") != be["https"]:
                    report(ERROR, "VITE_API_BASE_URL", f"is {u.scheme}, but the backend on this machine serves "
                                                       f"{'https' if be['https'] else 'http'} on port {be['port']}: "
                                                       "no page can load data")
                elif here and url_port(u) != be["port"]:
                    report(WARN, "VITE_API_BASE_URL", f"points at port {url_port(u)} on this machine, but the backend "
                                                      f"listens on {be['port']} (fine only if a proxy here forwards it)")
    for k, u in FE.get("manage", {}).items():
        with at(FE["src"].get(k, FE["main"])):
            if fe and fe["https"] and u.scheme == "http" and not points_here_loopback(u.hostname):
                report(ERROR, k, "is http, but the frontend is served over https: browsers block every call to that "
                                 "Server Manager (mixed content)")
            if mgr_port and check_files and points_here(u.hostname) and url_port(u) == mgr_port \
                    and (u.scheme == "https") != MGR.get("https"):
                report(ERROR, k, f"is {u.scheme}, but the Server Manager on this machine serves "
                                 f"{'https' if MGR.get('https') else 'http'} on port {mgr_port}: the page can't reach it")
    # the backend and Server Manager must allow the frontend's origin
    if fe and fe["port"]:
        scheme = "https" if fe["https"] else "http"
        for info, label in ((BE, "backend"), (MGR, "Server Manager")):
            origins = [o for o in info.get("origins", []) if o != "*"]
            if not origins or "*" in info.get("origins", []):
                continue
            src = info["env"].src.get("ALLOWED_ORIGINS", info["dir"] / ".env")
            if not any(urlparse(o).scheme == scheme and url_port(urlparse(o)) == fe["port"] for o in origins):
                with at(src):
                    report(WARN, "ALLOWED_ORIGINS", f"has no {scheme}://...:{fe['port']} origin, which is where the "
                                                    f"frontend is served: browsers block its calls to the {label} "
                                                    "(fine only if users reach the frontend through a proxy)")
    # one tenant everywhere
    t = FE.get("tenant")
    if "dir" in FE and t:
        for info, label in ((BE, "backend"), (MGR, "Server Manager")):
            if info.get("tenants") and t not in info["tenants"]:
                with at(info["env"].src.get("AZURE_TENANT_ID", info["dir"] / ".env")):
                    report(ERROR, "AZURE_TENANT_ID", f"doesn't include the frontend's tenant {t}: the {label} refuses "
                                                     "every sign-in")
    if "dir" in FE:
        for info, label in ((BE, "backend"), (MGR, "Server Manager")):
            if info.get("graph") and urlparse(info["graph"]).hostname != urlparse(FE["graph"]).hostname:
                with at(info["env"].src.get("GRAPH_BASE_URL", info["dir"] / ".env")):
                    report(WARN, "GRAPH_BASE_URL", f"is on {urlparse(info['graph']).hostname} but the frontend signs in "
                                                   f"for {urlparse(FE['graph']).hostname}: the {label} can't use its tokens")
    # agent tokens
    tokens = {}
    for a in BE.get("agents", {}).values():
        if a["token"]:
            tokens.setdefault(a["token"], []).append(a)
    for ag in AGENTS:
        if not ag["token"] or not BE.get("agents"):
            continue
        with at(ag["file"]):
            if ag["token"] not in tokens:
                report(WARN, "[app] AGENT_TOKEN", "doesn't match any *_AGENT_*_TOKEN in backend/.env: if the backend "
                                                  "calls this agent, the agent refuses it (401)")
                continue
            # several agents can share a token: the one on this agent's port is the one meant
            same = tokens[ag["token"]]
            a = next((x for x in same if ag["port"] and url_port(x["u"]) == ag["port"]), same[0])
            u = a["u"]
            if ag["port"] and url_port(u) != ag["port"]:
                report(WARN, "[app] PORT", f"is {ag['port']}, but the backend calls this agent ({a['name']}_URL) on "
                                           f"port {url_port(u)} (fine only if something forwards it)")
            elif (u.scheme == "https") != ag["https"]:
                report(ERROR, "[app] SSL_CERTFILE", f"the agent serves {'https' if ag['https'] else 'http'}, but "
                                                    f"{a['name']}_URL is {u.scheme}: the backend can't talk to it")


def points_here_loopback(host):
    return host in ("localhost",) or host.startswith("127.") or host == "::1"


# ── online: what the backend will see ────────────────────────────────────────
def first_line(e):
    text = str(e).strip()
    return (text.splitlines()[0] if text else type(e).__name__)[:160]


def pg_connect(kwargs):
    import psycopg2
    return psycopg2.connect(**{**kwargs, "connect_timeout": 5})


def online_checks():
    import importlib.util
    have_pg = importlib.util.find_spec("psycopg2") is not None
    jobs = []
    if BE.get("dsn") or BE.get("pg"):
        if not have_pg:
            with at(BE["dir"] / ".env"):
                report(INFO, "(database)", "not checked: psycopg2 isn't in this Python (run this with the backend's "
                                           "venv python)")
        else:
            if BE.get("dsn"):
                jobs.append(check_core_db)
            if BE.get("pg"):
                jobs.append(check_stats_db)
    jobs += [lambda p=p, a=a: check_agent_call(p, a) for p, a in BE.get("agents", {}).items()]
    jobs += [lambda a=a: check_local_agent(a) for a in AGENTS if a["token"] and a["port"]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda job: capture(job), jobs))
    for found in results:   # reported in the order the jobs were listed, so the output doesn't shuffle
        findings.extend(found)


def capture(job):
    """Run a check and hand back its findings instead of adding them as they come (jobs run side by side)."""
    try:
        return job() or []
    except Exception as e:  # noqa: BLE001 - one broken check mustn't hide the others
        return [(WARN, "(check)", f"couldn't finish: {type(e).__name__}: {first_line(e)}", current_file)]


def check_core_db():
    """What core_db.migrate() does at startup, without changing anything."""
    out, where = [], rel(BE["env"].src.get("MONITORING_DB_DSN", BE["dir"] / ".env"))
    schema = BE["schema"]
    try:
        conn = pg_connect({"dsn": BE["dsn"], "application_name": "check_config"})
    except Exception as e:  # noqa: BLE001 - psycopg2.Error: its message says why
        return [(ERROR, "MONITORING_DB_DSN", f"can't connect ({first_line(e)}): the backend won't start", where)]
    try:
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
        if not cur.fetchone():
            cur.execute("SELECT has_database_privilege(current_database(), 'CREATE')")
            if not cur.fetchone()[0]:
                out.append((ERROR, "MONITORING_DB_SCHEMA", (f"schema {schema} doesn't exist and this user can't create "
                                                           "it: the backend won't start"), where))
            else:
                out.append((INFO, "MONITORING_DB_SCHEMA", (f"schema {schema} isn't there yet: the backend creates it on "
                                                          "its first start"), where))
            return out
        cur.execute("SELECT to_regclass(%s)", (f'"{schema}".schema_migrations',))
        applied = {}
        if cur.fetchone()[0]:
            cur.execute(f'SELECT version, checksum FROM "{schema}".schema_migrations')
            applied = dict(cur.fetchall())
        import hashlib
        pending = []
        for p in sorted((BE["dir"] / "migrations" / "monitoring_core").glob("*.sql")):
            checksum = hashlib.sha256(p.read_text(encoding="utf-8").encode()).hexdigest()
            if p.name in applied and applied[p.name] != checksum:
                out.append((ERROR, "MONITORING_DB_SCHEMA", (f"migration {p.name} was changed after it was applied to "
                                                           f"{schema}: the backend won't start"), where))
            elif p.name not in applied:
                pending.append(p.name)
        if pending:
            cur.execute("SELECT has_schema_privilege(%s, 'CREATE')", (schema,))
            if not cur.fetchone()[0]:
                out.append((ERROR, "MONITORING_DB_SCHEMA", (f"{len(pending)} migration(s) to apply, but this user can't "
                                                           f"create tables in {schema}: the backend won't start"), where))
    finally:
        conn.close()
    return out


def check_stats_db():
    """[POSTGRES] login, and every table the pages read, with the columns they use."""
    pg = BE["pg"]
    where = rel(BE["ini_path"])
    out = []
    try:
        port = pg.getint("port", 5432)
    except ValueError:
        return out
    if PLACEHOLDER_RE.search(pg.get("host", "") + pg.get("dbname", "") + pg.get("user", "")):
        return out
    kwargs = {"host": pg.get("host", "localhost"), "port": port, "dbname": pg.get("dbname"), "user": pg.get("user"),
              "password": pg.get("password"), "sslmode": pg.get("sslmode", "prefer"), "application_name": "check_config"}
    try:
        conn = pg_connect({k: v for k, v in kwargs.items() if v is not None})
    except Exception as e:  # noqa: BLE001 - psycopg2.Error: its message says why
        return [(ERROR, "[POSTGRES]", f"can't connect ({first_line(e)}): every EPOD, RIMDOCS and NAS page fails", where)]
    try:
        conn.set_session(readonly=True, autocommit=True)
        cur = conn.cursor()
        cur.execute("SET statement_timeout = 10000")

        # pg_catalog, not information_schema: that one hides tables this user may not read
        def columns(schema, table):
            cur.execute("SELECT a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped", (schema, table))
            return {r[0] for r in cur.fetchall()}

        def near(schema, table):
            cur.execute("SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE lower(n.nspname) = lower(%s) AND lower(c.relname) = lower(%s)", (schema, table))
            row = cur.fetchone()
            return f" - did you mean {row[0]}?" if row else ""

        def unreadable_by_user(schema, table):
            cur.execute("SELECT has_schema_privilege(%s, 'USAGE') AND has_table_privilege(%s, 'SELECT')",
                        (schema, f'"{schema}"."{table}"'))
            return not cur.fetchone()[0]

        for section, page, need in (("TABLES", "EPOD", {"status", "file_size", "ingested_at", "updated_at"}),
                                    ("RIMDOCS_TABLES", "RIMDOCS", {"status", "file_size", "ingested_at", "updated_at"})):
            for t in BE.get("tables", {}).get(section, []):
                w = f"[{section}] {t['key']}"
                cols = columns(t["schema"], t["table"])
                if not cols:
                    hint = near(t["schema"], t["table"])
                    out.append((WARN, w, f"table {t['schema']}.{t['table']} doesn't exist: its {page} card says "
                                         "'Ingestion not started'"
                                         + (hint or " (right if that ingestion hasn't started yet; otherwise check "
                                                    "the name)"), where))
                    continue
                failed = f"its {page} card says 'Query failed, check the table definition'"
                if unreadable_by_user(t["schema"], t["table"]):
                    out.append((ERROR, w, f"[POSTGRES] user can't read {t['schema']}.{t['table']}: {failed}", where))
                    continue
                lacking = sorted(need - cols)
                if lacking:
                    out.append((ERROR, w, f"{t['schema']}.{t['table']} has no column {', '.join(lacking)}: {failed}",
                                where))
                if section == "RIMDOCS_TABLES" and IDENT_RE.match(t["chunks"]):
                    if "doc_id" not in columns(t["schema"], t["chunks"]) or unreadable_by_user(t["schema"], t["chunks"]):
                        out.append((WARN, w, (f"{t['schema']}.{t['chunks']} doesn't exist, has no doc_id or "
                                             "can't be read: the 'available' count shows nothing"), where))
        nas = BE.get("nas") or {}
        level = ERROR if nas.get("section") else INFO
        need = {"folder_table": {"folder_path", "total_files", "pdf_files", "xml_files", "other_files", "total_size_mb",
                                 "pdf_size_mb", "xml_size_mb", "other_size_mb", "last_modified"},
                "file_table": {"folder_path", "file_name", "file_size_mb", "last_modified"}}
        for key, cols_needed in need.items():
            name = nas.get(key)
            if not name:
                continue
            cols = columns(*name)
            if not cols:
                out.append((level, f"[NAS] {key}", (f"table {'.'.join(name)} doesn't exist: the NAS page says "
                                                   f"'NAS scanner tables not found'{near(*name)}"), where))
                continue
            if unreadable_by_user(*name):
                out.append((ERROR, f"[NAS] {key}", f"[POSTGRES] user can't read {'.'.join(name)}: the NAS page says "
                                                   "'NAS query failed'", where))
                continue
            lacking = sorted(cols_needed - cols)
            if lacking:
                out.append((ERROR, f"[NAS] {key}", (f"{'.'.join(name)} has no column {', '.join(lacking)}: the NAS "
                                                   "page says 'NAS query failed'"), where))
            elif key == "folder_table":
                esc = nas["prefix"].replace("!", "!!").replace("%", "!%").replace("_", "!_")
                cur.execute(f'SELECT EXISTS (SELECT 1 FROM "{name[0]}"."{name[1]}"), '
                            f'EXISTS (SELECT 1 FROM "{name[0]}"."{name[1]}" WHERE folder_path LIKE %s ESCAPE \'!\')',
                            (esc + "\\%",))
                anything, under = cur.fetchone()
                if anything and not under:
                    out.append((WARN, "[NAS] base_prefix", (f"no folder_path in {'.'.join(name)} starts with "
                                                           f"{nas['prefix']}\\ : the NAS page shows nothing"), where))
    except Exception as e:  # noqa: BLE001 - the table check stops, the rest goes on
        out.append((WARN, "[POSTGRES]", f"the table check stopped: {first_line(e)}", where))
    finally:
        conn.close()
    return out


def http_get(url, token, verify, ca=None):
    """(status, error) for a GET the way the backend's httpx client makes it."""
    if verify:
        ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        if not ca:
            try:
                import certifi  # what httpx trusts
                ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                pass
    else:
        ctx = ssl._create_unverified_context()
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=6) as resp:
            return resp.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except urllib.error.URLError as e:
        return None, e.reason
    except (OSError, ValueError) as e:
        return None, e


def describe_failure(err, scheme):
    text = str(err)
    if isinstance(err, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in text:
        return "its certificate isn't trusted (" + (getattr(err, "verify_message", "") or "verify failed") + ")"
    if "WRONG_VERSION_NUMBER" in text or "record layer failure" in text or "packet length too long" in text:
        return "it doesn't speak https (the URL should be http://)" if scheme == "https" else "no answer"
    if "Connection reset" in text or "RemoteDisconnected" in text or "BadStatusLine" in text:
        return "it doesn't speak plain http (the URL should be https://)" if scheme == "http" else "the connection was dropped"
    if isinstance(err, socket.timeout) or "timed out" in text:
        return "no answer within 6 s"
    if "Name or service not known" in text or "getaddrinfo" in text or "nodename nor servname" in text:
        return "the host name doesn't resolve"
    if "refused" in text.lower():
        return "nothing is listening there"
    return text[:100]


def check_agent_call(prefix, a):
    env = BE["env"]
    where = rel(env.src.get(f"{a['name']}_URL", BE["dir"] / ".env"))
    ca = (env.get("SSL_CERT_FILE") or "").strip() or None
    status, err = http_get(a["url"] + "/running", a["token"], BE["verify"], ca)
    w = f"{a['name']}_URL"
    if status is None:
        why = describe_failure(err, a["u"].scheme)
        level = ERROR if "certificate" in why or "speak" in why else WARN
        return [(level, w, f"the agent can't be reached from this machine: {why}", where)]
    if status == 401:
        return [(ERROR, f"{a['name']}_TOKEN", ("the agent refuses this token (401): its AGENT_TOKEN is different, so "
                                              "the page shows an error"), where)]
    if status == 404:
        return [(ERROR, w, "answers 404 for /running: that address isn't a pipeline agent", where)]
    if status >= 400:
        return [(WARN, w, f"the agent answered {status}", where)]
    return []


def check_local_agent(ag):
    """The agent running on this machine (if it is) has the token in its config.ini: an old process doesn't."""
    host = ag["host"] if ag["host"] not in ("0.0.0.0", "::") else "127.0.0.1"
    url = f"{'https' if ag['https'] else 'http'}://{host}:{ag['port']}/running"
    status, err = http_get(url, ag["token"], verify=False)
    where = rel(ag["file"])
    if status is None:
        return [(INFO, "(agent)", f"not running on this machine at {url.rsplit('/', 1)[0]}", where)] \
            if "listening" in describe_failure(err, "http") else []
    if status == 401:
        return [(ERROR, "[app] AGENT_TOKEN", ("the agent running here has another token: restart it so it reads this "
                                             "config.ini"), where)]
    return []


# ── putting it together ──────────────────────────────────────────────────────
def check_everything(agent_files):
    check_backend(REPO / "backend")
    check_frontend(REPO / "frontend")
    check_manager(REPO / "linux_manage")
    if agent_files:
        for p in agent_files:
            check_agent(Path(p).resolve())
    else:
        for d in agent_dirs():
            check_agent(d / "config.ini")
    cross_checks()
    if online:
        online_checks()


def _venv_python():
    """The backend's venv Python, when this one lacks python-dotenv or psycopg2 (they read the files exactly as the
    backend does, and log in to the databases)."""
    import importlib.util
    if os.environ.get("CHECK_CONFIG_REEXEC") or all(importlib.util.find_spec(m) for m in ("dotenv", "psycopg2")):
        return None
    for v in ("venv", ".venv"):
        for p in (REPO / "backend" / v / "Scripts" / "python.exe", REPO / "backend" / v / "bin" / "python"):
            if p.is_file() and Path(sys.prefix).resolve() != p.parent.parent.resolve():
                return p
    return None


def main():
    global check_files, online, REPO
    ap = argparse.ArgumentParser(description="Check the monitoring app's config files for missing, wrong and unused settings.")
    ap.add_argument("--agent", action="append", default=[], metavar="CONFIG_INI",
                    help="check this agent config.ini (can be given more than once) instead of the ones found here")
    ap.add_argument("--repo", default=str(HERE), help="the monitoring folder (default: where this script is)")
    ap.add_argument("--offline", action="store_true", help="don't log in to the databases or call the agents")
    ap.add_argument("--no-files", action="store_true",
                    help="the config is for another machine: don't look for its files, programs or certificates here")
    ap.add_argument("--quiet", "-q", action="store_true", help="errors and warnings only")
    args = ap.parse_args()
    REPO = Path(args.repo).resolve()
    venv = _venv_python()
    if venv:
        return subprocess.call([str(venv), str(Path(__file__).resolve()), *sys.argv[1:]],
                               env={**os.environ, "CHECK_CONFIG_REEXEC": "1"})
    check_files = not args.no_files
    online = not args.offline and check_files

    check_everything(args.agent)

    order = {ERROR: 0, WARN: 1, INFO: 2}
    shown_ = [f for f in findings if not (args.quiet and f[0] == INFO)]
    unique = list(dict.fromkeys(shown_))
    files = list(dict.fromkeys(file_order + [f[3] for f in findings]))
    print("Checked" + ("" if online else " (offline)") + ("" if check_files else " (files not looked at)") + ":")
    for name in files:
        mine = sorted((f for f in unique if f[3] == name), key=lambda f: (order[f[0]], f[1]))
        if not mine:
            if (REPO / name).is_file():
                print(f"\n{name}: OK")
            continue
        print(f"\n{name}")
        for level, where, msg, _ in mine:
            print(f"  {level:<5}  {where}: {msg}")
    n = {lvl: sum(1 for f in unique if f[0] == lvl) for lvl in order}
    print(f"\n{n[ERROR]} error(s), {n[WARN]} warning(s)" + ("" if args.quiet else f", {n[INFO]} note(s)"))
    if unreadable:
        return 2
    return 1 if n[ERROR] else 0


if __name__ == "__main__":
    sys.exit(main())
