"""check_config.py against made-up deployments: a correct one comes out clean, and each broken setting is named.

    python -m pytest test_check_config.py      (with the backend's venv python)
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
import check_config as cc  # noqa: E402

CODE = ["backend", "frontend", "linux_manage", "windows_manage", "rimdocs_agent"]
SKIP = shutil.ignore_patterns("node_modules", "dist", "venv", "__pycache__", ".ruff_cache", "logs", "run",
                              ".env", ".env.server", "config.ini", "service_directories.json", "start.sh", "start.bat")
TOKEN = "agent-token-for-the-tests-0123456789"


@pytest.fixture
def site(tmp_path):
    """A copy of the code with a correct config for every part, all on plain http."""
    root = tmp_path / "monitoring"
    for d in CODE:
        shutil.copytree(REPO / d, root / d, ignore=SKIP)
    shutil.copy(REPO / "check_config.py", root)
    files = {
        "backend/.env": f"""MONITORING_DB_DSN=host=db.internal dbname=monitoring user=svc password=Sup3rSecret! sslmode=require
ALLOWED_ORIGINS=http://localhost:8502
AD_GROUP_ADMIN=Monitoring Admins
EPOD_AGENT_DEV_URL=http://127.0.0.1:8090
EPOD_AGENT_DEV_TOKEN={TOKEN}
""",
        "backend/.env.server": "PORT=8501\nTLS_CERT=\nTLS_KEY=\n",
        "backend/config.ini": """[POSTGRES]
host = db.internal
port = 5432
dbname = stats
user = reader
password = An0therSecret
schema = epod1
rimdocs_schema = rimdocs1
sslmode = require

[TABLES]
m1 = ingestion_log_m1 | Module 1 Regional | #29B5E8

[RIMDOCS_TABLES]
us = ingestion_log_us | United States

[NAS]
schema = epod1
""",
        "frontend/.env": "VITE_API_BASE_URL=http://localhost:8501\nVITE_MANAGE_API_DEV_URL=http://localhost:8001\n",
        "frontend/.env.server": f"PORT=8502\nTLS_CERT=\nTLS_KEY=\nNODE_BIN={shutil.which('node') or '/usr/bin/node'}\n"
                                f"NPM_BIN={shutil.which('npm') or '/usr/bin/npm'}\n",
        "linux_manage/.env": "AD_GROUP_ADMIN=Monitoring Admins\nALLOWED_ORIGINS=http://localhost:8502\n",
        "linux_manage/config.ini": f"""[manager]
host = 0.0.0.0
port = 8001

[backend]
name = Backend API
dir = {root}/backend
port = 8501
entry = Backend:app

[frontend]
name = Frontend App
dir = {root}/frontend
port = 8502

[scripts]
backend = {root}/linux_manage/backend.sh
frontend = {root}/linux_manage/frontend.sh

[search_paths]
here = {tmp_path}
""",
        "linux_manage/service_directories.json": json.dumps({
            "backend": [{"label": "Monitoring", "path": str(root / "backend"), "port": 8501, "entry": "Backend:app"}],
            "frontend": [{"label": "Monitoring", "path": str(root / "frontend"), "port": 8502}]}),
        "rimdocs_agent/linux/config.ini": f"""[app]
SCRIPT_PATH = {root}/pipeline/main.py
SCRIPT_ARGS = --workers 1
PYTHON_EXE = {sys.executable}
LOG_PATH = {root}/pipeline/pipeline.log
TERMINAL_LOG = {root}/pipeline/terminal.log
SERVER_NAME = RIMDocs US
PORT = 8090
AGENT_TOKEN = {TOKEN}
""",
    }
    for name, text in files.items():
        (root / name).write_text(text)
    (root / "pipeline").mkdir()
    (root / "pipeline" / "main.py").write_text("print('hi')\n")
    (root / "pipeline" / "pipeline.log").write_text("")
    shutil.copy(root / "rimdocs_agent/linux/start.sh.example", root / "rimdocs_agent/linux/start.sh")
    return root


def run(root, *args):
    # a clean environment: other tests (and this shell) may have app settings like EPOD_CONFIG_PATH set
    keep = ("PATH", "HOME", "LANG", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "USERPROFILE")
    env = {**{k: os.environ[k] for k in keep if k in os.environ}, "CHECK_CONFIG_REEXEC": "1"}
    r = subprocess.run([sys.executable, str(root / "check_config.py"), "--offline", *args], capture_output=True,
                       text=True, env=env, timeout=120)
    return r.returncode, r.stdout


def found(out, file, level, where, text=""):
    """Is there a finding like this under that file?"""
    block = re.search(rf"^{re.escape(file)}\n((?:  .*\n?)*)", out, re.MULTILINE)
    if not block:
        return False
    return any(re.match(rf"  {level}\s+{re.escape(where)}: .*{text}", line) for line in block.group(1).splitlines())


def write(root, name, text):
    (root / name).write_text(text)


def change(root, name, old, new):
    p = root / name
    text = p.read_text()
    assert old in text, f"{old!r} not in {name}"
    p.write_text(text.replace(old, new))


def test_correct_setup_is_clean(site):
    code, out = run(site)
    assert code == 0, out
    assert " ERROR " not in out and " WARN " not in out, out


def test_secrets_are_never_printed(site):
    change(site, "backend/.env", "sslmode=require", "sslmode=require options=-cx")
    change(site, "backend/config.ini", "host = db.internal", "host = <postgres-host>")
    code, out = run(site)
    for secret in ("Sup3rSecret!", "An0therSecret", TOKEN):
        assert secret not in out


# backend/.env
@pytest.mark.parametrize("line,where,text", [
    ("MONITORING_DB_SCHEMA=Monitoring", "MONITORING_DB_SCHEMA", "lowercase SQL name.*won't start"),
    ("MONITORING_DB_POOL_MAX=0", "MONITORING_DB_POOL_MAX", "from 1 to 200: the backend won't start"),
    ("LOG_LEVEL=loud", "LOG_LEVEL", "isn't a log level"),
    ("DISPLAY_TIMEZONE=", "DISPLAY_TIMEZONE", "is empty"),
    ("STALL_THRESHOLD_MINS=1.5", "STALL_THRESHOLD_MINS", "isn't a whole number: the backend won't start"),
    ("PG_POOL_MAX=x", "PG_POOL_MAX", "starts, but whatever uses it fails"),
    ("AUTH_CACHE_MAX_ENTRIES=-1", "AUTH_CACHE_MAX_ENTRIES", "every sign-in fails"),
    ("AZURE_TENANT_ID=contoso.com", "AZURE_TENANT_ID", "isn't a tenant ID"),
    ("EPOD_AGENT_DEV_TOKEN=short", "EPOD_AGENT_DEV_TOKEN", "shorter than 24"),
])
def test_backend_env_errors(site, line, where, text):
    with open(site / "backend/.env", "a") as f:
        f.write(line + "\n")
    code, out = run(site)
    assert code == 1
    assert found(out, "backend/.env", "ERROR", where, text), out


@pytest.mark.parametrize("origins,text", [
    ("https://host.example.org/app", "has a path"),
    ("https://Host.example.org", "capital letters"),
    ("https://host.example.org:443", "default port"),
    ("host.example.org", "isn't an origin"),
])
def test_origins_that_never_match(site, origins, text):
    change(site, "backend/.env", "ALLOWED_ORIGINS=http://localhost:8502", f"ALLOWED_ORIGINS=http://localhost:8502,{origins}")
    assert found(run(site)[1], "backend/.env", "ERROR", "ALLOWED_ORIGINS", text)


def test_manager_has_no_wildcard_origin(site):
    change(site, "linux_manage/.env", "ALLOWED_ORIGINS=http://localhost:8502", "ALLOWED_ORIGINS=*")
    assert found(run(site)[1], "linux_manage/.env", "ERROR", "ALLOWED_ORIGINS", "matches no one")


def test_typos_and_misplaced_names(site):
    with open(site / "backend/.env", "a") as f:
        f.write("ALLOWED_ORIGIN=http://x\nPORT=8501\nEPOD_AGENT_DEV1_URL=http://x:1\nAGENT_TLS_VERIFY=off\n")
    out = run(site)[1]
    assert found(out, "backend/.env", "WARN", "ALLOWED_ORIGIN", "did you mean ALLOWED_ORIGINS")
    assert found(out, "backend/.env", "WARN", "PORT", "goes in .env.server")
    assert found(out, "backend/.env", "WARN", "EPOD_AGENT_DEV1_URL", "EPOD agents are DEV, PROD, QA")
    assert found(out, "backend/.env", "WARN", "AGENT_TLS_VERIFY", "still checks certificates")


def test_env_server_wins_over_env(site):
    with open(site / "backend/.env.server", "a") as f:
        f.write("ALLOWED_ORIGINS=http://localhost:8502,http://other:1\n")
    out = run(site)[1]
    assert found(out, "backend/.env", "WARN", "ALLOWED_ORIGINS", ".env.server wins")
    assert not found(out, "backend/.env.server", "WARN", "ALLOWED_ORIGINS")


def test_missing_dsn_and_bom(site):
    write(site, "backend/.env", "\ufeffMONITORING_DB_DSN=host=x\nALLOWED_ORIGINS=http://localhost:8502\n")
    out = run(site)[1]
    assert found(out, "backend/.env", "ERROR", "(file)", "byte-order mark")
    assert found(out, "backend/.env", "ERROR", "MONITORING_DB_DSN", "isn't set")


# .env.server: bash rules
@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("text,where,msg", [
    ("PORT = 8501\n", "line 1", "spaces around '='"),
    ("FORWARDED_ALLOW_IPS=1.2.3.4 5.6.7.8\n", "FORWARDED_ALLOW_IPS", "space in its value without quotes"),
    ("TLS_CERT=$CERT_DIR/a.pem\nTLS_KEY=$CERT_DIR/b.pem\n", "TLS_CERT", r"uses \$CERT_DIR"),
    ("PORT=99999\n", "PORT", "isn't a port"),
    ("GRACEFUL_TIMEOUT=7200\n", "GRACEFUL_TIMEOUT", "from 1 to 3600"),
    ("APP=Backend:application\n", "APP", "has no 'application'"),
    ("TLS_CERT=/etc/x.pem\n", "TLS_CERT", "go together"),
])
def test_env_server_errors(site, text, where, msg):
    write(site, "backend/.env.server", text)
    assert found(run(site)[1], "backend/.env.server", "ERROR", where, msg)


def test_env_server_line_endings(site):
    (site / "backend/.env.server").write_bytes(b"PORT=8501\r\n")
    assert found(run(site)[1], "backend/.env.server", "ERROR", "(file)", "Windows line endings")


# config.ini
@pytest.mark.parametrize("old,new,where,level,msg", [
    ("[POSTGRES]", "[postgres]", "[POSTGRES]", "ERROR", "case-sensitive"),
    ("port = 5432", "port = 5432 ; default", "[POSTGRES] port", "ERROR", "isn't a number"),
    ("sslmode = require", "sslmode = on", "[POSTGRES] sslmode", "ERROR", "isn't one of"),
    ("ingestion_log_m1 |", "ingestion log m1 |", "[TABLES] m1", "ERROR", "isn't a table name"),
    ("| #29B5E8", "| blue", "[TABLES] m1", "WARN", "colour 'blue'"),
    ("ingestion_log_m1 |", "Ingestion_Log_M1 |", "[TABLES] m1", "WARN", "capital letters"),
    ("[RIMDOCS_TABLES]\nus", "  more = x\n[RIMDOCS_TABLES]\nus", "[TABLES] m1", "ERROR", "runs onto the next line"),
    ("[NAS]\nschema = epod1", "[NAS]\nschema = epod1\nfolder_table = a.b.c", "[NAS] folder_table", "ERROR", "NAS page fails"),
    ("[NAS]\nschema = epod1", "[NAS]\nshcema = epod1", "[NAS] shcema", "WARN", "did you mean schema"),
])
def test_backend_ini(site, old, new, where, level, msg):
    change(site, "backend/config.ini", old, new)
    assert found(run(site)[1], "backend/config.ini", level, where, msg)


def test_unreadable_ini_exits_2(site):
    change(site, "backend/config.ini", "m1 = ", "m1 = a\nm1 = ")
    code, out = run(site)
    assert code == 2
    assert found(out, "backend/config.ini", "ERROR", "(file)", "can't be read")


# frontend
def test_frontend_env(site):
    write(site, "frontend/.env", "VITE_API_BASE_URL=localhost:8501\nVITE_MSAL_CLIENT_ID=abc\nAPI_URL=x\n"
                                 "VITE_MANAGE_API_DEV_URL=http://localhost:8001\nVITE_MANAGE_API_DEV_URI=x\n")
    out = run(site)[1]
    assert found(out, "frontend/.env", "ERROR", "VITE_API_BASE_URL", "isn't a web address")
    assert found(out, "frontend/.env", "ERROR", "VITE_MSAL_CLIENT_ID", "isn't an application")
    assert found(out, "frontend/.env", "WARN", "API_URL", "only VITE_ names")
    assert found(out, "frontend/.env", "WARN", "VITE_MANAGE_API_DEV_URI", "did you mean VITE_MANAGE_API_DEV_URL")


def test_frontend_tenant_must_be_allowed(site):
    with open(site / "frontend/.env", "a") as f:
        f.write("VITE_MSAL_TENANT_ID=11111111-2222-3333-4444-555555555555\n")
    out = run(site)[1]
    assert found(out, "backend/.env", "ERROR", "AZURE_TENANT_ID", "backend refuses every sign-in")
    assert found(out, "linux_manage/.env", "ERROR", "AZURE_TENANT_ID", "Server Manager refuses every sign-in")


def test_vite_names_in_env_server(site):
    with open(site / "frontend/.env.server", "a") as f:
        f.write("VITE_API_BASE_URL=http://elsewhere:1\nDIST_DIR=/srv/site\n")
    out = run(site)[1]
    assert found(out, "frontend/.env.server", "WARN", "VITE_API_BASE_URL", "wins over frontend/.env")
    assert found(out, "frontend/.env.server", "WARN", "DIST_DIR", "old files are still served")


def test_frontend_origin_must_be_allowed(site):
    change(site, "backend/.env", "ALLOWED_ORIGINS=http://localhost:8502", "ALLOWED_ORIGINS=http://localhost:3000")
    assert found(run(site)[1], "backend/.env", "WARN", "ALLOWED_ORIGINS", "no http://...:8502 origin")


def test_ports_clash(site):
    change(site, "frontend/.env.server", "PORT=8502", "PORT=8501")
    assert found(run(site)[1], "frontend/.env.server", "ERROR", "PORT", "both use port 8501")


# linux_manage
def test_manager(site):
    change(site, "linux_manage/.env", "AD_GROUP_ADMIN=Monitoring Admins", "AD_GROUP_ADMIN=")
    with open(site / "linux_manage/.env", "a") as f:
        f.write("TERMINAL_IDLE_SECONDS=\nTERMINAL_KEEP_SECONDS=0\n")
    change(site, "linux_manage/config.ini", "entry = Backend:app", "entry = Backend.py")
    change(site, "linux_manage/config.ini", "port = 8001", "port = 8001\n[ssl]\ncertfile = /etc/x.pem")
    out = run(site)[1]
    assert found(out, "linux_manage/.env", "ERROR", "AD_GROUP_ADMIN", "every request")
    assert found(out, "linux_manage/.env", "ERROR", "TERMINAL_IDLE_SECONDS", "won't start")
    assert found(out, "linux_manage/.env", "WARN", "TERMINAL_KEEP_SECONDS", "can't be picked up again")
    assert found(out, "linux_manage/config.ini", "ERROR", "[backend] entry", "module:variable")
    assert found(out, "linux_manage/config.ini", "ERROR", "[ssl] keyfile", "plain http")


def test_service_directories(site):
    write(site, "linux_manage/service_directories.json", json.dumps({
        "backend": [{"label": "a", "path": "/somewhere/else", "port": "abc", "entri": "x"}, {"label": "no path"}],
        "frontned": []}))
    out = run(site)[1]
    assert found(out, "linux_manage/service_directories.json", "ERROR", "backend[0].port", "switching to it fails")
    assert found(out, "linux_manage/service_directories.json", "WARN", "backend[0].entri", "did you mean entry")
    assert found(out, "linux_manage/service_directories.json", "WARN", "backend[1]", "no path")
    assert found(out, "linux_manage/service_directories.json", "WARN", "frontned", "did you mean frontend")


def test_service_directories_port_as_text_is_fine(site):
    write(site, "linux_manage/service_directories.json", json.dumps({"backend": [
        {"label": "a", "path": str(site / "backend"), "port": "8501"}]}))
    assert "backend[0].port" not in run(site)[1]


def test_bad_json_exits_2(site):
    write(site, "linux_manage/service_directories.json", "{\"backend\": [,]}")
    assert run(site)[0] == 2


# agents
@pytest.mark.parametrize("old,new,where,level,msg", [
    (f"AGENT_TOKEN = {TOKEN}", "AGENT_TOKEN = short", "[app] AGENT_TOKEN", "ERROR", "shorter than 24"),
    ("PORT = 8090", "PORT = 8090 ; agent", "[app] PORT", "ERROR", "isn't a port"),
    ("PORT = 8090", "PORT: 8090", "[app] PORT", "WARN", "written with ':'"),
    ("SCRIPT_ARGS = --workers 1", "SCRIPT_ARGS = --name \"a b", "[app] SCRIPT_ARGS", "ERROR", "can't be split"),
    ("SERVER_NAME = RIMDocs US", "SERVER_NAME = RIMDocs US\nSSL_CERTFILE = /x.pem", "[app] SSL_CERTFILE", "ERROR",
     "checks https"),
    ("SERVER_NAME = RIMDocs US", "SERVER_NAME = RIMDocs US\nRUN_AS_MODULE = Y", "[app] RUN_AS_MODULE", "WARN", "counts as False"),
])
def test_agent(site, old, new, where, level, msg):
    change(site, "rimdocs_agent/linux/config.ini", old, new)
    assert found(run(site)[1], "rimdocs_agent/linux/config.ini", level, where, msg)


def test_agent_logs_must_differ(site):
    change(site, "rimdocs_agent/linux/config.ini", "terminal.log", "pipeline.log")
    assert found(run(site)[1], "rimdocs_agent/linux/config.ini", "ERROR", "[app] TERMINAL_LOG", "same file as LOG_PATH")


def test_agent_with_bom(site):
    p = site / "rimdocs_agent/linux/config.ini"
    p.write_bytes(b"\xef\xbb\xbf" + p.read_bytes())
    code, out = run(site)
    assert code == 2 and found(out, "rimdocs_agent/linux/config.ini", "ERROR", "(file)", "byte-order mark")


def test_agent_token_and_port_against_backend(site):
    change(site, "backend/.env", "EPOD_AGENT_DEV_URL=http://127.0.0.1:8090", "EPOD_AGENT_DEV_URL=https://127.0.0.1:8090")
    assert found(run(site)[1], "rimdocs_agent/linux/config.ini", "ERROR", "[app] SSL_CERTFILE", "can't talk to it")
    change(site, "backend/.env", f"EPOD_AGENT_DEV_TOKEN={TOKEN}", "EPOD_AGENT_DEV_TOKEN=x" * 1 + "y" * 30)
    assert found(run(site)[1], "rimdocs_agent/linux/config.ini", "WARN", "[app] AGENT_TOKEN", "doesn't match")


def test_agent_folder_on_its_own(tmp_path):
    """Copied to a Windows box on its own: check_config.py next to the agent checks just that agent."""
    shutil.copy(REPO / "windows_manage" / "epod_agent.py", tmp_path)
    shutil.copy(REPO / "check_config.py", tmp_path)
    (tmp_path / "config.ini").write_text("[app]\nSCRIPT_PATH = C:\\p\\main.py\nPYTHON_EXE = C:\\p\\python.exe\n"
                                         "LOG_PATH = C:\\p\\a.log\nTERMINAL_LOG = C:\\p\\b.log\nPORT = 8090\n")
    code, out = run(tmp_path)
    assert found(out, "config.ini", "ERROR", "[app] AGENT_TOKEN", "isn't set")


# the parts that copy someone else's rules
def test_vite_reads_files_like_vite(tmp_path):
    node = shutil.which("node")
    vite = REPO / "frontend" / "node_modules" / "vite"
    if not node or not vite.is_dir():
        pytest.skip("needs node and frontend/node_modules")
    (tmp_path / ".env").write_text("VITE_A=plain # comment\nVITE_B='quoted $HOME'\nVITE_C=\"line\\nbreak\"\n"
                                   "export VITE_D=exported\nVITE_E=${VITE_A}-x\nVITE_F=$NOPE!\nVITE_G=a\\$b\n"
                                   "VITE_H: colon\nVITE_I=`tick`\n")
    (tmp_path / ".env.production").write_text("VITE_A=override\n")
    script = (f"import('{vite.as_posix()}/dist/node/index.js').then(v => "
              f"console.log(JSON.stringify(v.loadEnv('production', {json.dumps(str(tmp_path))}, 'VITE_'))))")
    env = {k: v for k, v in os.environ.items() if not k.startswith("VITE_")}
    want = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, env=env, check=True).stdout)
    parsed = {}
    for name in (".env", ".env.production"):
        parsed.update({k: v for k, v, _ in cc.read_vite_file(tmp_path / name)})
    got = {k: v for k, v in cc.vite_expand(parsed, env).items() if k.startswith("VITE_")}
    assert got == want


def test_typo_matcher():
    assert cc._close("ALLOWED_ORIGINS", "ALLOWED_ORIGIN")
    assert cc._close("schema", "shcema")
    assert not cc._close("PORT", "HOST")


def test_node_engines():
    assert cc.node_engines_ok("v20.19.0", "^20.19.0 || >=22.12.0")
    assert not cc.node_engines_ok("v20.11.1", "^20.19.0 || >=22.12.0")
    assert cc.node_engines_ok("v22.12.0", "^20.19.0 || >=22.12.0")
    assert not cc.node_engines_ok("v21.7.0", "^20.19.0 || >=22.12.0")


def test_wildcard_certificate_names():
    assert cc.host_matches("monitor.jnj.com", "*.jnj.com")
    assert not cc.host_matches("a.b.jnj.com", "*.jnj.com")
    assert not cc.host_matches("jnj.com", "*.jnj.com")
