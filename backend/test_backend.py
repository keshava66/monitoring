"""Backend test suite.

Graph is faked at the HTTP transport layer. A real PostgreSQL server is
required (TEST_PG_HOST / TEST_PG_PORT / TEST_PG_USER / TEST_PG_PASSWORD,
defaults: localhost:5432 postgres): each run creates a throwaway database for
the app's own tables (core_db) and the ingestion fixtures, then drops it.
"""
import csv
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import psycopg2
import pytest

sys.path.insert(0, str(Path(__file__).parent))

_TMP = Path(tempfile.mkdtemp(prefix="monitoring-test-"))
PG = {
    "host": os.getenv("TEST_PG_HOST", "localhost"),
    "port": int(os.getenv("TEST_PG_PORT", "5432")),
    "user": os.getenv("TEST_PG_USER", "postgres"),
    "password": os.getenv("TEST_PG_PASSWORD", ""),
}
TEST_DB = f"monitoring_test_{uuid.uuid4().hex[:8]}"
_admin = psycopg2.connect(dbname="postgres", connect_timeout=5, **PG)
_admin.autocommit = True
_admin.cursor().execute(f'CREATE DATABASE "{TEST_DB}"')

(_TMP / "config.ini").write_text(
    "[POSTGRES]\n"
    f"host={PG['host']}\nport={PG['port']}\ndbname={TEST_DB}\nuser={PG['user']}\npassword={PG['password']}\n"
    "schema=epod1\nrimdocs_schema=rimdocs1\nsslmode=disable\n\n"
    "[TABLES]\n"
    "t1 = ingestion_log_alpha | Alpha | #112233\n"
    "t2 = ingestion_log_missing | Missing\n\n"
    "[RIMDOCS_TABLES]\n"
    "r1 = ingestion_log_x | X\n"
    "r2 = ingestion_log_y | Y\n\n"
    "[NAS]\nschema=epod1\n"
)
os.environ.update({
    "EPOD_CONFIG_PATH": str(_TMP / "config.ini"),
    "MONITORING_DB_DSN": " ".join(f"{k}={v}" for k, v in {**PG, "dbname": TEST_DB}.items() if v != ""),
    "ALLOWED_ORIGINS": "http://localhost:5173",
    "AD_GROUP_ADMIN": "GRP-ADMIN",
    "AD_GROUP_OPERATIONAL_SUPPORT": "GRP-OPS",
    "EPOD_AGENT_DEV_URL": "http://agent.test",
    "EPOD_AGENT_DEV_TOKEN": "agent-secret",
    "STALL_THRESHOLD_MINS": "30",
})

import audit  # noqa: E402
import auth  # noqa: E402
import Backend  # noqa: E402
import core_db  # noqa: E402
import db_common  # noqa: E402
import rbac  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

USERS = {
    "admin-token": {"mail": "admin@corp.com", "groups": [{"id": "g1", "displayName": "GRP-ADMIN"}]},
    "ops-token": {"mail": "ops@corp.com", "groups": [{"id": "g2", "displayName": "GRP-OPS"}]},
    "viewer-token": {"mail": "viewer@corp.com", "groups": []},
    "paged-token": {"mail": "paged@corp.com", "groups": "paged"},
    "nophoto-token": {"mail": "nophoto@corp.com", "groups": []},
    "helpdesk-token": {"mail": "helpdesk@corp.com", "groups": []},
    # Another tenant's admin can give their user our admin's address and group name.
    "foreign-token": {"mail": "admin@corp.com", "groups": [{"id": "g1", "displayName": "GRP-ADMIN"}], "tenant": "evil-tenant"},
}


def _graph_handler(request: httpx.Request) -> httpx.Response:
    token = request.headers.get("authorization", "")[7:]
    user = USERS.get(token)
    if not user:
        return httpx.Response(401, json={"error": {"code": "InvalidAuthenticationToken"}})
    path = request.url.path
    if path.endswith("/organization"):
        return httpx.Response(200, json={"value": [{"id": user.get("tenant", auth.DEFAULT_TENANT_ID)}]})
    if path.endswith("/me"):
        return httpx.Response(200, json={"id": token, "displayName": user["mail"].split("@")[0].title(),
                                         "mail": user["mail"], "userPrincipalName": user["mail"]})
    if path.endswith("/me/memberOf"):
        if user["groups"] == "paged":
            if "page2" in str(request.url):
                return httpx.Response(200, json={"value": [{"id": "g1", "displayName": "GRP-ADMIN"}]})
            return httpx.Response(200, json={"value": [{"id": f"x{i}", "displayName": f"Other {i}"} for i in range(5)],
                                             "@odata.nextLink": "https://graph.test/v1.0/me/memberOf?page2=1"})
        return httpx.Response(200, json={"value": user["groups"]})
    if "photo" in path:
        if token == "nophoto-token":
            return httpx.Response(404)
        return httpx.Response(200, content=b"\x89PNG fake", headers={"content-type": "image/png"})
    return httpx.Response(404)


auth.graph_client = httpx.Client(transport=httpx.MockTransport(_graph_handler))
auth.GRAPH_BASE = "https://graph.test/v1.0"

AGENT_CALLS = []


def _agent_handler(request: httpx.Request) -> httpx.Response:
    AGENT_CALLS.append(request)
    if request.headers.get("authorization") != "Bearer agent-secret":
        return httpx.Response(401, json={"detail": "Invalid token"})
    if request.url.path in ("/status", "/running"):
        return httpx.Response(200, json={"running": True, "pid": 42})
    if request.url.path == "/info":
        return httpx.Response(200, json={"server_name": "EPOD Box"})
    if request.url.path == "/stop":
        return httpx.Response(200, json={"success": True})
    if request.url.path == "/terminal/stream":
        return httpx.Response(200, stream=httpx.ByteStream(b"data: hello\n\ndata: world\n\n"), headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json={"path": request.url.path, "query": dict(request.url.params)})


Backend._agent_client = httpx.AsyncClient(transport=httpx.MockTransport(_agent_handler))
Backend._agent_read_client = httpx.AsyncClient(transport=httpx.MockTransport(_agent_handler))
Backend._agent_stream_client = httpx.AsyncClient(transport=httpx.MockTransport(_agent_handler))

client = TestClient(Backend.app)
client.__enter__()


def _until(check, seconds: float = 8.0):
    """Wait for check() to return something truthy, and return it."""
    ends = time.monotonic() + seconds
    while time.monotonic() < ends:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out waiting")


def H(token):
    return {"Authorization": f"Bearer {token}"}


ADMIN, OPS, VIEWER = H("admin-token"), H("ops-token"), H("viewer-token")


# ============================================================================
# Postgres fixture
# ============================================================================

@pytest.fixture(scope="session", autouse=True)
def database():
    conn = psycopg2.connect(dbname=TEST_DB, **PG)
    conn.autocommit = True
    cur = conn.cursor()
    now = datetime.now(timezone.utc)
    cur.execute("CREATE SCHEMA epod1; CREATE SCHEMA rimdocs1;")
    for table in ("epod1.ingestion_log_alpha", "rimdocs1.ingestion_log_x", "rimdocs1.ingestion_log_y"):
        cur.execute(f"""CREATE TABLE {table} (id serial, status text, file_size bigint,
                        ingested_at timestamptz, updated_at timestamptz)""")
    rows = [("SUCCESS", 1000), ("SUCCESS", 3000), ("ERROR", 500), ("RUNNING", 250)]
    for status, size in rows:
        cur.execute("INSERT INTO epod1.ingestion_log_alpha (status,file_size,ingested_at,updated_at) VALUES (%s,%s,%s,%s)",
                    (status, size, now - timedelta(hours=5), now - timedelta(hours=2)))
    cur.execute("INSERT INTO rimdocs1.ingestion_log_x (status,file_size,ingested_at,updated_at) VALUES ('SUCCESS',2048,%s,%s)",
                (now - timedelta(minutes=10), now - timedelta(minutes=1)))
    cur.execute("INSERT INTO rimdocs1.ingestion_log_y (status,file_size,ingested_at,updated_at) VALUES ('RUNNING',10,%s,%s)",
                (now - timedelta(minutes=5), now - timedelta(minutes=2)))
    cur.execute("CREATE TABLE rimdocs1.doc_chunks_x (doc_id int)")
    cur.execute("INSERT INTO rimdocs1.doc_chunks_x VALUES (1),(1),(2)")
    base = r"\\jnj.com\grausdfsroot\ERIS\EPOD\Archive\eCTD"
    cur.execute("""CREATE TABLE epod1.folder_progress (folder_path text, total_files int, pdf_files int, xml_files int,
                   other_files int, total_size_mb bigint, pdf_size_mb bigint, xml_size_mb bigint, other_size_mb bigint,
                   last_modified timestamp)""")
    for name, size in (("SEG_A", 5000), ("SEG_B", 9000), ("SEG_100%", 10)):
        cur.execute("INSERT INTO epod1.folder_progress VALUES (%s,10,6,3,1,%s,%s,10,5,%s)",
                    (base + "\\" + name, size, size - 20, datetime(2026, 1, 2, 3, 4, 5)))
    cur.execute("INSERT INTO epod1.folder_progress VALUES (%s,1,1,0,0,1,1,0,0,NULL)", (base + "\\SEG_A\\deep",))
    cur.execute("CREATE TABLE epod1.file_data (folder_path text, file_name text, file_size_mb bigint, last_modified timestamp)")
    cur.execute("INSERT INTO epod1.file_data VALUES (%s,'big.pdf',99999,NULL),(%s,'small.PDF',5,NULL),(%s,'x.xml',1e9,NULL)",
                (base + "\\SEG_B\\sub", base + "\\SEG_A", base))
    conn.close()
    yield
    db_common.close_pool()
    core_db.close_pool()
    _admin.cursor().execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
    _admin.close()


# ============================================================================
# Authentication & authorisation
# ============================================================================

PROTECTED = [
    ("GET", "/api/epod/dashboard"), ("GET", "/api/epod/tables"), ("GET", "/api/epod/diagnose"),
    ("GET", "/api/rimdocs/dashboard"), ("GET", "/api/rimdocs/dashboard/stream"), ("GET", "/api/rimdocs/diagnose"),
    ("GET", "/api/nas/overview"), ("GET", "/api/nas/debug"),
    ("GET", "/api/audit/logs"), ("GET", "/api/audit/stats"), ("GET", "/api/audit/export"),
    ("GET", "/api/audit/active-users"), ("POST", "/api/audit/log"), ("POST", "/api/audit/heartbeat"),
    ("DELETE", "/api/audit/logs/some-id"),
    ("GET", "/api/rbac/config"), ("GET", "/api/rbac/me"), ("POST", "/api/rbac/roles"),
    ("POST", "/api/rbac/user-assignments"), ("GET", "/epod-dev/status"), ("GET", "/epod-qa/status"),
    ("GET", "/api/agents"), ("GET", "/auth/user"),
]


@pytest.mark.parametrize("method,path", PROTECTED)
def test_requires_authentication(method, path):
    assert client.request(method, path, json={} if method == "POST" else None).status_code == 401


@pytest.mark.parametrize("method,path", PROTECTED)
def test_rejects_invalid_token(method, path):
    resp = client.request(method, path, headers=H("bogus"), json={} if method == "POST" else None)
    assert resp.status_code == 401


VIEWER_FORBIDDEN = [
    "/api/epod/dashboard", "/api/rimdocs/dashboard", "/api/nas/overview", "/api/audit/logs",
    "/api/audit/stats", "/api/audit/export", "/api/audit/active-users", "/api/audit/unique-users",
    "/api/rbac/config", "/epod-dev/status",
]


@pytest.mark.parametrize("path", VIEWER_FORBIDDEN)
def test_viewer_is_forbidden(path):
    assert client.get(path, headers=VIEWER).status_code == 403


def test_spoofed_admin_header_ignored():
    resp = client.delete("/api/audit/logs/x", headers={**VIEWER, "X-User-Role": "admin"})
    assert resp.status_code == 403


def test_health_and_security_headers():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-request-id"]


def test_rbac_me_roles():
    assert client.get("/api/rbac/me", headers=ADMIN).json()["role"] == "admin"
    assert client.get("/api/rbac/me", headers=OPS).json()["role"] == "operational_support"
    me = client.get("/api/rbac/me", headers=VIEWER).json()
    assert me["role"] == "viewer" and me["permissions"]["viewDashboard"] and not me["permissions"]["viewAudit"]


def test_group_membership_pagination():
    assert client.get("/api/rbac/me", headers=H("paged-token")).json()["role"] == "admin"


def test_graph_outage_returns_503(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    auth._cache.clear()
    monkeypatch.setattr(auth.graph_client, "get", boom)
    assert client.get("/api/rbac/me", headers=ADMIN).status_code == 503
    monkeypatch.undo()
    auth._cache.clear()


def test_token_from_another_tenant_is_refused():
    resp = client.get("/api/rbac/me", headers=H("foreign-token"))
    assert resp.status_code == 401 and "organization" in resp.json()["detail"]


def test_token_tenant_is_read_from_the_token():
    import base64
    claims = base64.urlsafe_b64encode(json.dumps({"tid": "ABC-1"}).encode()).decode().rstrip("=")
    assert auth._token_tenant(f"h.{claims}.s") == "abc-1"
    assert auth._token_tenant("opaque") is None and auth._token_tenant("a.%%%.c") is None


def test_directory_outage_does_not_drop_people_to_viewer(monkeypatch):
    real = auth.graph_get
    monkeypatch.setattr(auth, "graph_get", lambda url, *a: httpx.Response(429) if "memberOf" in url else real(url, *a))
    auth._cache.clear()
    assert client.get("/api/rbac/me", headers=ADMIN).status_code == 503
    monkeypatch.undo()
    assert client.get("/api/rbac/me", headers=ADMIN).json()["role"] == "admin"


def test_sign_in_lookup_is_shared(monkeypatch):
    import threading
    calls, real = [], auth._fetch_user
    monkeypatch.setattr(auth, "_fetch_user", lambda t: (calls.append(t), time.sleep(0.1), real(t))[2])
    auth._cache.clear()
    threads = [threading.Thread(target=auth.resolve_user, args=("Bearer admin-token",)) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert calls == ["admin-token"]


def test_unexpected_error_is_readable_by_the_browser(monkeypatch):
    monkeypatch.setattr(audit, "_db", lambda: 1 / 0)
    resp = client.get("/api/audit/stats", headers={**ADMIN, "Origin": "http://localhost:5173"})
    assert resp.status_code == 500 and resp.json()["request_id"] == resp.headers["x-request-id"]
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_photo_proxy():
    resp = client.get("/auth/user/photo", headers=VIEWER)
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png"


def test_photo_missing_is_no_content():
    resp = client.get("/auth/user/photo", headers={"Authorization": "Bearer nophoto-token"})
    assert resp.status_code == 204 and not resp.content


# ============================================================================
# RBAC management
# ============================================================================

def _role(name="Analyst", **perms):
    return {"name": name, "description": "d", "color": "#123456", "permissions": perms}


def test_rbac_config_shape():
    cfg = client.get("/api/rbac/config", headers=ADMIN).json()["config"]
    assert set(cfg["builtin_role_ids"]) == {"admin", "operational_support", "viewer"}
    assert cfg["ad_group_roles"] == {"GRP-ADMIN": "admin", "GRP-OPS": "operational_support"}
    assert cfg["permission_catalog"][0]["key"] == "viewDashboard"


def test_role_lifecycle_and_assignment():
    body = {"role_id": "analyst", "role_definition": _role(viewDashboard=True, viewAudit=True)}
    assert client.post("/api/rbac/roles", headers=OPS, json=body).status_code == 403
    assert client.post("/api/rbac/roles", headers=ADMIN, json=body).status_code == 200
    assert client.post("/api/rbac/roles", headers=ADMIN, json=body).status_code == 409

    r = client.post("/api/rbac/user-assignments", headers=ADMIN, json={"user_email": "Viewer@Corp.com", "role_name": "analyst"})
    assert r.status_code == 200
    auth._cache.clear()
    me = client.get("/api/rbac/me", headers=VIEWER).json()
    assert me["role"] == "analyst" and me["permissions"]["viewAudit"]
    assert client.get("/api/audit/logs", headers=VIEWER).status_code == 200

    upd = client.put("/api/rbac/roles/analyst", headers=ADMIN, json={"role_definition": _role("Analyst 2", viewDashboard=True)})
    assert upd.status_code == 200
    assert client.get("/api/audit/logs", headers=VIEWER).status_code == 403

    assert client.delete("/api/rbac/roles/analyst", headers=ADMIN).json()["removed_assignments"] == ["viewer@corp.com"]
    assert client.get("/api/rbac/me", headers=VIEWER).json()["role"] == "viewer"

    logs = client.get("/api/audit/logs", headers=ADMIN, params={"search": "analyst"}).json()["logs"]
    actions = {l["action"] for l in logs}
    assert {"role_created", "role_assigned", "role_updated", "role_deleted"} <= actions
    updated = next(l for l in logs if l["action"] == "role_updated")
    assert "Audit Log disabled" in updated["details"]


@pytest.mark.parametrize("role_id,definition,status", [
    ("Bad ID", _role(), 422),
    ("ok_id", _role(name=""), 422),
    ("ok_id", {**_role(), "color": "red"}, 422),
    ("ok_id", _role(notAPermission=True), 422),
    ("admin", _role(), 409),
])
def test_role_validation(role_id, definition, status):
    resp = client.post("/api/rbac/roles", headers=ADMIN, json={"role_id": role_id, "role_definition": definition})
    assert resp.status_code == status


def test_admin_role_cannot_lock_itself_out():
    resp = client.put("/api/rbac/roles/admin", headers=ADMIN, json={"role_definition": _role("Admin", viewDashboard=True)})
    assert resp.status_code == 422


def test_builtin_override_and_reset():
    perms = dict(rbac.ROLE_DEFINITIONS["viewer"]["permissions"], viewNasScanner=True)
    assert client.put("/api/rbac/roles/viewer", headers=ADMIN, json={"role_definition": _role("Viewer", **perms)}).status_code == 200
    assert client.get("/api/rbac/me", headers=VIEWER).json()["permissions"]["viewNasScanner"]
    resp = client.delete("/api/rbac/roles/viewer", headers=ADMIN)
    assert resp.status_code == 200 and resp.json()["reset"]
    assert not client.get("/api/rbac/me", headers=VIEWER).json()["permissions"]["viewNasScanner"]


def test_nobody_hands_out_access_they_lack():
    """manageUsers / manageRoles must not be a way to become admin."""
    perms = {"viewDashboard": True, "viewUserManagement": True, "manageUsers": True, "manageRoles": True}
    HELP = H("helpdesk-token")
    assert client.post("/api/rbac/roles", headers=ADMIN, json={"role_id": "helpdesk", "role_definition": _role(**perms)}).status_code == 200
    assign = lambda who, email, role: client.post("/api/rbac/user-assignments", headers=who, json={"user_email": email, "role_name": role})
    assert assign(ADMIN, "helpdesk@corp.com", "helpdesk").status_code == 200
    assert assign(ADMIN, "boss@corp.com", "admin").status_code == 200

    resp = assign(HELP, "helpdesk@corp.com", "admin")
    assert resp.status_code == 403 and "don't have yourself" in resp.json()["detail"]
    assert assign(HELP, "boss@corp.com", "viewer").status_code == 403  # nor take it from someone who has it
    assert client.delete("/api/rbac/user-assignments/boss@corp.com", headers=HELP).status_code == 403
    more = {**perms, "viewAudit": True}
    assert client.put("/api/rbac/roles/helpdesk", headers=HELP, json={"role_definition": _role(**more)}).status_code == 403
    assert client.post("/api/rbac/roles", headers=HELP, json={"role_id": "sneaky", "role_definition": _role(**more)}).status_code == 403
    assert assign(HELP, "new@corp.com", "viewer").status_code == 200  # what they do have, they can give

    for email in ("helpdesk@corp.com", "boss@corp.com", "new@corp.com"):
        assert client.delete(f"/api/rbac/user-assignments/{email}", headers=ADMIN).status_code == 200
    client.delete("/api/rbac/roles/helpdesk", headers=ADMIN)


def test_admin_cannot_remove_their_own_access():
    resp = client.post("/api/rbac/user-assignments", headers=ADMIN, json={"user_email": "admin@corp.com", "role_name": "viewer"})
    assert resp.status_code == 403 and "Ask another admin" in resp.json()["detail"]
    assert client.get("/api/rbac/me", headers=ADMIN).json()["role"] == "admin"


def test_child_permission_requires_parent():
    resp = client.post("/api/rbac/roles", headers=ADMIN, json={"role_id": "orphan", "role_definition": _role(manageUsers=True)})
    assert resp.status_code == 200 and resp.json()["role"]["permissions"]["manageUsers"] is False
    client.delete("/api/rbac/roles/orphan", headers=ADMIN)


def test_assignment_validation():
    assert client.post("/api/rbac/user-assignments", headers=ADMIN, json={"user_email": "nope", "role_name": "viewer"}).status_code == 422
    assert client.post("/api/rbac/user-assignments", headers=ADMIN, json={"user_email": "a@b.c", "role_name": "ghost"}).status_code == 422
    assert client.delete("/api/rbac/user-assignments/none@corp.com", headers=ADMIN).status_code == 404


def test_migration_from_old_files(tmp_path):
    import sqlite3
    import migrate_to_postgres
    old = sqlite3.connect(tmp_path / "audit_log.db")
    old.executescript("""
        CREATE TABLE audit_log (id TEXT PRIMARY KEY, timestamp TEXT, action TEXT, performed_by TEXT,
                                target TEXT, details TEXT, ip_address TEXT);
        CREATE TABLE user_preferences (email TEXT PRIMARY KEY, preferences TEXT, updated_at TEXT);
        INSERT INTO audit_log VALUES ('old-1', '2025-03-04T10:11:12.000-05:00', 'legacy_event', 'old@corp.com', 't', 'd', '1.2.3.4');
        INSERT INTO audit_log VALUES ('old-2', 'not a time', 'legacy_event', 'old@corp.com', '', '', '');
        INSERT INTO user_preferences VALUES ('Old@Corp.com', '{"reduce_motion": true}', '2025-03-04');
    """)
    old.executemany("INSERT INTO audit_log VALUES (?, '2025-03-05T09:00:00+00:00', 'legacy_bulk', 'old@corp.com', '', '', '')",
                    [(f"bulk-{i}",) for i in range(250)])
    old.commit()
    old.close()
    (tmp_path / "rbac.json").write_text(json.dumps({
        "custom_roles": {"legacy": {"name": "Legacy", "permissions": {"viewServerManagerDev": True}}},
        "user_role_overrides": {"MiXeD@corp.com": "legacy"},
    }))
    args = ["--audit-db", str(tmp_path / "audit_log.db"), "--rbac-json", str(tmp_path / "rbac.json")]

    assert migrate_to_postgres.main(args + ["--dry-run"]) == 0
    with core_db.transaction() as cur:
        cur.execute("SELECT count(*) FROM audit_log WHERE id LIKE 'old-%'")
        assert cur.fetchone()[0] == 0
    assert migrate_to_postgres.main(args) == 0
    assert migrate_to_postgres.main(args) == 0  # a second run copies nothing twice
    with core_db.transaction() as cur:
        cur.execute("SELECT id, \"timestamp\" FROM audit_log WHERE id LIKE 'old-%'")
        rows = cur.fetchall()
        cur.execute("SELECT preferences FROM user_preferences WHERE email = 'old@corp.com'")
        prefs = cur.fetchone()[0]
    assert [r[0] for r in rows] == ["old-1"] and rows[0][1] == datetime(2025, 3, 4, 15, 11, 12, tzinfo=timezone.utc)
    assert prefs == {"reduce_motion": True}
    with core_db.transaction() as cur:
        cur.execute("SELECT count(*) FROM audit_log WHERE id LIKE 'bulk-%'")
        assert cur.fetchone()[0] == 250
    rbac.store._cache = None
    cfg = rbac.store.load()
    # Roles saved before a parent permission existed are opened up on the way in.
    assert cfg["custom_roles"]["legacy"]["permissions"]["viewServerManager"] is True
    assert cfg["user_role_overrides"]["mixed@corp.com"] == "legacy"
    rbac.store.mutate(lambda c: (c["custom_roles"].pop("legacy"), c["user_role_overrides"].pop("mixed@corp.com")))


def test_rbac_changes_survive_a_fresh_cache():
    """Roles live in the database, not in one process: a new reader sees them."""
    body = {"role_id": "shared_role", "role_definition": _role(viewDashboard=True)}
    assert client.post("/api/rbac/roles", headers=ADMIN, json=body).status_code == 200
    assert "shared_role" in rbac.RBACStore().load()["custom_roles"]
    client.delete("/api/rbac/roles/shared_role", headers=ADMIN)
    assert "shared_role" not in rbac.RBACStore().load()["custom_roles"]


# ============================================================================
# Audit
# ============================================================================

def test_audit_write_filter_export():
    assert client.post("/api/audit/log", headers=VIEWER, json={"action": "page_access", "target": "/x", "details": "=cmd()"}).status_code == 200
    assert client.post("/api/audit/log", headers=VIEWER, json={"action": "role_assigned"}).status_code == 403
    assert client.post("/api/audit/log", headers=VIEWER, json={"action": "Bad Action!"}).status_code == 422

    today = datetime.now(audit.DISPLAY_TZ).date().isoformat()
    page = client.get("/api/audit/logs", headers=ADMIN, params={"performed_by": "viewer@", "date_from": today, "date_to": today}).json()
    assert page["total"] >= 1 and page["logs"][0]["performed_by"] == "viewer@corp.com"
    assert client.get("/api/audit/logs", headers=ADMIN, params={"search": "%"}).json()["total"] == 0
    assert client.get("/api/audit/logs", headers=ADMIN, params={"date_from": "bad"}).status_code == 422

    export = client.get("/api/audit/export", headers=ADMIN, params={"action": "page_access"})
    assert export.status_code == 200 and "attachment" in export.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(export.text)))
    assert rows[0][0] == "id" and any(r[5] == "'=cmd()" for r in rows[1:])

    actions = {a["action"] for a in client.get("/api/audit/actions", headers=ADMIN).json()["actions"]}
    assert {"page_access", "audit_exported"} <= actions
    stats = client.get("/api/audit/stats", headers=ADMIN).json()
    assert stats["today"] >= 1 and stats["total"] >= stats["today"]


def test_audit_odd_input_is_not_a_server_error():
    assert client.get("/api/audit/logs", headers=ADMIN, params={"search": "a\x00b"}).status_code == 200
    assert client.get("/api/audit/logs", headers=ADMIN, params={"date_to": "9999-12-31"}).status_code == 422
    assert client.post("/api/audit/log", headers=OPS, json={"action": "page_access", "details": "nul\x00here"}).status_code == 200


def test_audit_export_batches_lose_nothing(monkeypatch):
    stamp = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)
    with core_db.transaction() as cur:  # many rows share a timestamp: the hard case for paging by it
        for i in range(23):
            cur.execute("INSERT INTO audit_log (id, \"timestamp\", action, performed_by) VALUES (%s, %s, 'batch_test', 'x')",
                        (f"b-{i:02d}", stamp + timedelta(seconds=i // 10)))
    monkeypatch.setattr(audit, "EXPORT_BATCH", 5)
    rows = list(csv.reader(io.StringIO(client.get("/api/audit/export", headers=ADMIN, params={"action": "batch_test"}).text)))[1:]
    assert len(rows) == 23 and len({r[0] for r in rows}) == 23
    assert [r[1] for r in rows] == sorted((r[1] for r in rows), reverse=True)


def test_audit_delete_admin_only():
    client.post("/api/audit/log", headers=OPS, json={"action": "page_access", "target": "delete-me"})
    log_id = client.get("/api/audit/logs", headers=ADMIN, params={"search": "delete-me"}).json()["logs"][0]["id"]
    assert client.delete(f"/api/audit/logs/{log_id}", headers=OPS).status_code == 403
    assert client.delete(f"/api/audit/logs/{log_id}", headers=ADMIN).status_code == 200
    assert client.delete(f"/api/audit/logs/{log_id}", headers=ADMIN).status_code == 404
    ids = client.get("/api/audit/logs/ids", headers=ADMIN, params={"action": "page_access"}).json()["ids"]
    resp = client.request("DELETE", "/api/audit/logs", headers=ADMIN, params={"silent": "true"}, json={"ids": ids})
    assert resp.json()["deleted"] == len(ids)


def test_heartbeat_and_active_users():
    client.post("/api/audit/heartbeat", headers=OPS)
    users = client.get("/api/audit/active-users", headers=ADMIN).json()
    assert any(u["email"] == "ops@corp.com" for u in users["users"])


def test_active_users_expire():
    with core_db.transaction() as cur:
        cur.execute("INSERT INTO active_users VALUES ('gone@corp.com', now() - interval '6 minutes')")
    assert "gone@corp.com" not in [u["email"] for u in client.get("/api/audit/active-users", headers=ADMIN).json()["users"]]


def test_preferences_are_per_user_and_merge():
    assert client.get("/api/audit/preferences").status_code == 401
    assert client.get("/api/audit/preferences", headers=VIEWER).json() == {"preferences": {}}
    resp = client.put("/api/audit/preferences", headers=VIEWER, json={"reduce_motion": True})
    assert resp.status_code == 200 and resp.json()["preferences"]["reduce_motion"] is True
    # Omitted fields leave saved values alone; other people are unaffected.
    client.put("/api/audit/preferences", headers=VIEWER, json={})
    assert client.get("/api/audit/preferences", headers=VIEWER).json()["preferences"] == {"reduce_motion": True}
    assert client.get("/api/audit/preferences", headers=OPS).json()["preferences"] == {}
    assert client.put("/api/audit/preferences", headers=VIEWER, json={"reduce_motion": "sometimes"}).status_code == 422
    client.put("/api/audit/preferences", headers=VIEWER, json={"reduce_motion": False})
    assert client.get("/api/audit/preferences", headers=VIEWER).json()["preferences"]["reduce_motion"] is False


# ============================================================================
# Agent proxy
# ============================================================================

def test_agent_proxy_read_and_token_injection():
    AGENT_CALLS.clear()
    resp = client.get("/epod-dev/status", headers=OPS)
    assert resp.status_code == 200 and resp.json()["running"] is True
    assert AGENT_CALLS[-1].headers["authorization"] == "Bearer agent-secret"
    assert "cookie" not in AGENT_CALLS[-1].headers


def test_agent_proxy_query_filtered():
    resp = client.get("/epod-dev/logs?n=25&evil=1&from=10", headers=ADMIN).json()
    assert resp["query"] == {"n": "25", "from": "10"}


def test_agent_proxy_control_requires_permission():
    assert client.post("/epod-dev/stop", headers=OPS).status_code == 403
    assert client.post("/epod-dev/stop", headers=ADMIN).status_code == 200
    logs = client.get("/api/audit/logs", headers=ADMIN, params={"action": "pipeline_action"}).json()["logs"]
    assert logs and logs[0]["target"] == "epod-dev"


def test_agent_token_mismatch_is_not_the_users_problem(monkeypatch):
    """A 401 from the agent must not look like the user's own session ending."""
    monkeypatch.setitem(Backend.AGENTS["epod-dev"], "token", "wrong")
    for path in ("status", "terminal/stream"):
        resp = client.get(f"/epod-dev/{path}", headers=OPS)
        assert resp.status_code == 502 and "token" in resp.json()["detail"]


def test_agent_action_stands_when_the_audit_write_fails(monkeypatch):
    def down(*_a, **_k):
        raise core_db.DatabaseUnavailable("down")
    monkeypatch.setattr(Backend, "write_audit_event", down)
    assert client.post("/epod-dev/stop", headers=ADMIN).status_code == 200


def test_agent_proxy_unknown_path_and_unconfigured():
    assert client.get("/epod-dev/admin/shell", headers=ADMIN).status_code == 404
    assert client.post("/epod-dev/status", headers=ADMIN).status_code == 404
    assert client.get("/epod-qa/status", headers=ADMIN).status_code == 503


def test_agent_proxy_stream():
    with client.stream("GET", "/epod-dev/terminal/stream", headers=ADMIN) as resp:
        assert resp.status_code == 200
        body = b"".join(resp.iter_bytes())
    assert b"data: hello" in body


def test_agents_status_fans_out_and_respects_permissions():
    agents = client.get("/api/agents/status", headers=OPS).json()["agents"]
    assert agents == [{"id": "epod-dev", "state": "running", "name": "EPOD Box", "last_exit": None}]
    assert client.get("/api/agents/status").status_code == 401
    assert client.get("/api/agents/status", headers=VIEWER).json()["agents"] == []


def test_agents_status_reports_the_last_crash(monkeypatch):
    crash = {"code": 2, "at": "2026-01-05T10:00:00+00:00", "stopped": False}

    async def crashed(prefix, path, timeout):
        body = {"running": False, "pid": None, "last_exit": crash} if path == "/running" else {"name": "EPOD Box"}
        return httpx.Response(200, json=body)
    monkeypatch.setattr(Backend, "_agent_get", crashed)
    agent = client.get("/api/agents/status", headers=OPS).json()["agents"][0]
    assert agent["state"] == "stopped" and agent["last_exit"] == crash


def test_agents_status_marks_unreachable(monkeypatch):
    async def down(*_a, **_k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(Backend._agent_read_client, "get", down)
    assert client.get("/api/agents/status", headers=OPS).json()["agents"][0]["state"] == "unreachable"


def test_agent_copies_are_identical():
    root = Path(__file__).resolve().parent.parent
    master = (root / "windows_manage" / "epod_agent.py").read_bytes()
    for copy in ("rimdocs_agent/linux/RIMDocs_agent.py", "rimdocs_agent/windows/RIMDocs_agent.py"):
        assert (root / copy).read_bytes() == master, f"{copy} drifted from windows_manage/epod_agent.py"


def _load_agent(tmp_path):
    import importlib.util
    script = tmp_path / "main.py"
    script.write_text("print('hi')\n")
    cfg = tmp_path / "config.ini"
    cfg.write_text(
        "[app]\n"
        f"SCRIPT_PATH = {script}\nPYTHON_EXE = {sys.executable}\n"
        f"LOG_PATH = {tmp_path / 'run.log'}\nTERMINAL_LOG = {tmp_path / 'terminal.log'}\n"
        "AGENT_TOKEN = agent-token-0123456789abcdefghij\n"
    )
    os.environ["AGENT_CONFIG"] = str(cfg)
    path = Path(__file__).resolve().parent.parent / "windows_manage" / "epod_agent.py"
    spec = importlib.util.spec_from_file_location(f"agent_{uuid.uuid4().hex}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_agent_auth_probe_and_backlog(tmp_path):
    agent = _load_agent(tmp_path)
    ac = TestClient(agent.app)
    tok = {"Authorization": "Bearer agent-token-0123456789abcdefghij"}
    assert ac.get("/health").status_code == 200
    assert ac.get("/running").status_code == 401
    assert ac.get("/running", headers=tok).json() == {"running": False, "pid": None, "last_exit": None}
    assert ac.get("/status", headers=tok).json()["running"] is False
    log = tmp_path / "terminal.log"
    log.write_bytes(b"one\ntwo\nthree\npart")
    lines, end = agent._backlog(str(log), 2, log.stat().st_size)
    # The trailing partial line is held back so it is never streamed in two pieces.
    assert lines == ["two", "three"] and end == len(b"one\ntwo\nthree\n")
    assert agent._backlog(str(log), 0, log.stat().st_size) == ([], end)
    assert agent._sse("x", "7:5") == "id: 7:5\ndata: x\n\n"
    assert agent._parse_resume("7:5") == (7, 5) and agent._parse_resume("junk") is None and agent._parse_resume(None) is None
    assert agent._sse("", event="reset") == "event: reset\ndata: \n\n"


def test_agent_output_is_plain_text(tmp_path):
    agent = _load_agent(tmp_path)
    assert agent._plain(b"\x1b[31mERROR\x1b[0m boom\r\n") == "ERROR boom"
    assert agent._plain(b" 10%|#   |\r 50%|##  |\r100%|####|") == "100%|####|"
    log = tmp_path / "terminal.log"
    log.write_bytes("a\x0cb\nc\u2028d\ne\n".encode())  # only \\n ends a line, so numbering matches the count
    lines, total = agent.read_tail(str(log), 10)
    assert len(lines) == total == 3
    log.write_bytes(b"")
    assert agent.read_tail(str(log), 10) == ([], 0)


def test_agent_reports_how_a_run_ended(tmp_path):
    agent = _load_agent(tmp_path)
    ac = TestClient(agent.app)
    tok = {"Authorization": "Bearer agent-token-0123456789abcdefghij"}
    try:
        (tmp_path / "main.py").write_text("import sys, time\ntime.sleep(2)\nsys.exit(3)\n")
        assert ac.get("/status", headers=tok).json()["last_exit"] is None
        assert ac.post("/start", headers=tok).status_code == 200
        assert ac.get("/status", headers=tok).json()["running"] is True
        ended = _until(lambda: ac.get("/status", headers=tok).json().get("last_exit"))
        assert ended["code"] == 3 and ended["stopped"] is False

        (tmp_path / "main.py").write_text("import time\ntime.sleep(60)\n")
        assert ac.post("/start", headers=tok).status_code == 200
        assert ac.post("/stop", headers=tok).status_code == 200
        assert _until(lambda: ac.get("/status", headers=tok).json().get("last_exit"))["stopped"] is True
    finally:
        ac.post("/stop", headers=tok)
        agent.PID_FILE.unlink(missing_ok=True)


def test_agent_list():
    agents = client.get("/api/agents", headers=OPS).json()["agents"]
    dev = next(a for a in agents if a["id"] == "epod-dev")
    assert dev["configured"] and dev["can_view"] and not dev["can_control"]


# ============================================================================
# Ingestion stats / NAS (real Postgres)
# ============================================================================

def test_epod_dashboard():
    data = client.get("/api/epod/dashboard", headers=OPS).json()
    alpha, missing = data["tables"]
    assert alpha["counts"] == {"total": 4, "success": 2, "error": 1, "running": 1}
    assert alpha["sizes"]["total_size_bytes"] == 4750 and alpha["sizes"]["pct_ingested"] == round(4000 / 4750, 4)
    assert alpha["timeline"]["duration_secs"] == pytest.approx(3 * 3600, abs=2)
    assert alpha["stall"] and alpha["stall"]["running"] == 1
    assert missing["status"] == "not_started"
    assert data["kpis"]["total_docs"] == 4 and data["chart_donut"] == {"success": 2, "error": 1, "running": 1}


def test_rimdocs_stream_and_available():
    with client.stream("GET", "/api/rimdocs/dashboard/stream", headers=OPS) as resp:
        lines = [json.loads(l) for l in resp.iter_lines() if l]
    order = ["rimdocs1.ingestion_log_x", "rimdocs1.ingestion_log_y"]
    assert lines[0] == {"type": "meta", "data": {"tables": order, "stall_minutes": db_common.STALL_THRESHOLD_MINS}}
    tables = [l["data"] for l in lines if l["type"] == "table"]
    assert {t["label"] for t in tables} == {"X", "Y"}
    assert all(t["stall"] is None for t in tables)
    summary = lines[-1]
    assert summary["type"] == "summary" and summary["data"]["kpis"]["total_docs"] == 2

    avail = client.get("/api/rimdocs/available-counts", headers=OPS).json()["available"]
    assert avail == {"rimdocs1.ingestion_log_x": 2, "rimdocs1.ingestion_log_y": None}


def test_sizes_tell_nothing_from_unknown():
    class Cur:
        def __init__(self, rows):
            self.rows = [{"status": status, "files": files, "size": size, "largest": size, "started_at": None, "updated_at": None}
                         for status, files, size in rows]

        def execute(self, *_):
            pass

        def fetchall(self):
            return self.rows

    def sizes(*rows):
        return db_common.table_stats(Cur(rows), "ingestion_log_x", "rimdocs1")[1]
    clean = sizes(("SUCCESS", 2, 600), ("success", 1, 300), (None, 1, None))
    assert clean["error_size"] == clean["remaining_size"] == "0 B" and clean["ingested_size_bytes"] == 900
    unsized = sizes(("ERROR", 1, None), ("RUNNING", 2, None))
    assert unsized["error_size"] == unsized["remaining_size"] == "N/A"


def test_large_json_is_compressed_and_streams_are_not():
    big = client.get("/api/rbac/config", headers={**ADMIN, "Accept-Encoding": "gzip"})
    plain = client.get("/api/rbac/config", headers={**ADMIN, "Accept-Encoding": "identity"})
    assert big.headers["content-encoding"] == "gzip" and int(big.headers["content-length"]) < len(plain.content)
    assert "Accept-Encoding" in big.headers["vary"] and big.json() == plain.json()
    assert "content-encoding" not in plain.headers
    assert "content-encoding" not in client.get("/health", headers={"Accept-Encoding": "gzip"}).headers
    stream = client.get("/api/rimdocs/dashboard/stream", headers={**OPS, "Accept-Encoding": "gzip"})
    assert "content-encoding" not in stream.headers and len(stream.text.splitlines()) >= 3


def test_expensive_reads_are_shared():
    shared, calls, hold = db_common.SharedResults(), [], threading.Event()

    def slow():
        calls.append(1)
        hold.wait(5)
        return len(calls)
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(shared.get, "k", 0, slow)
        assert _until(lambda: calls)
        late = [pool.submit(shared.get, "k", 60, slow) for _ in range(3)]
        hold.set()
        assert [first.result(), *(f.result() for f in late)] == [1, 1, 1, 1]
    assert shared.get("k", 0, slow) == 2, "no age allowed: read again"
    assert shared.get("k", 60, slow) == 2
    assert shared.get("bad", 60, slow, keep=lambda _v: False) == 3
    assert shared.get("bad", 60, slow) == 4, "failures are not kept"


def test_diagnose():
    assert client.get("/api/epod/diagnose", headers=OPS).status_code == 403
    data = client.get("/api/epod/diagnose", headers=ADMIN).json()
    flags = {t["config_name"]: t["exists"] for t in data["configured_tables"]}
    assert flags == {"epod1.ingestion_log_alpha": True, "epod1.ingestion_log_missing": False}


def test_nas_endpoints():
    ov = client.get("/api/nas/overview", headers=OPS).json()
    assert ov["kpis"]["segments"] == 3
    assert [s["segment"] for s in ov["segments"]] == ["SEG_B", "SEG_A", "SEG_100%"]
    assert ov["segments"][0]["last_modified"].startswith("2026-01-")
    only = client.get("/api/nas/overview", headers=OPS, params={"search": "100%"}).json()
    assert [s["segment"] for s in only["segments"]] == ["SEG_100%"]
    assert client.get("/api/nas/overview", headers=OPS, params={"search": "_"}).json()["kpis"]["segments"] == 3
    pdfs = client.get("/api/nas/largest-pdfs", headers=OPS).json()["files"]
    assert [f["file_name"] for f in pdfs] == ["big.pdf", "small.PDF"] and pdfs[0]["segment"] == "SEG_B"
    trends = client.get("/api/nas/trends", headers=OPS).json()["daily"]
    assert trends[-1]["cumulative"] == 3
    assert client.get("/api/nas/debug", headers=ADMIN).json()["top_level_segments"] == 3


def test_readiness():
    assert client.get("/health/ready").json() == {"status": "ready", "checks": {"core_db": True, "postgres": True}}


def test_broken_config_says_what_is_wrong(tmp_path, monkeypatch):
    broken = tmp_path / "broken.ini"
    broken.write_text("[POSTGRES]\nhost=x\n[TABLES\n")
    monkeypatch.setenv("EPOD_CONFIG_PATH", str(broken))
    resp = client.get("/api/epod/tables", headers=ADMIN)
    assert resp.status_code == 500 and "config.ini is not valid" in resp.json()["detail"]
    broken.write_text("[POSTGRES]\nhost=x\n")
    assert "[TABLES] section missing" in client.get("/api/epod/tables", headers=ADMIN).json()["detail"]
    assert client.get("/health/ready").status_code == 503


def test_pool_survives_a_database_restart():
    import threading
    together = threading.Barrier(4)

    def use():
        with core_db.transaction() as cur:
            cur.execute("SELECT 1")
            together.wait(5)
    threads = [threading.Thread(target=use) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(core_db._pool._idle) >= 4  # kept for the next requests, not closed
    _admin.cursor().execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (TEST_DB,))
    time.sleep(0.2)
    assert [client.get("/api/audit/stats", headers=ADMIN).status_code for _ in range(4)] == [200] * 4
    assert client.get("/api/epod/dashboard", headers=ADMIN).json()["tables"][0]["status"] == "ok"


def test_pool_fails_fast_while_the_database_is_down():
    pool = db_common.BlockingPool(4, host="127.0.0.1", port=_free_port(), dbname="x", user="x", connect_timeout=2)
    for _ in range(5):  # a failed connect gives its slot back
        with pytest.raises(psycopg2.OperationalError):
            pool.getconn()
    assert pool._down is not None


def test_config_injection_rejected(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        db_common.table_identifier("public.t; DROP TABLE x", "public")
    with pytest.raises(ValueError):
        db_common.table_identifier('a"b', "public")


# ── linux_manage/manage.py ───────────────────────────────────────────────────

@pytest.fixture()
def manager(tmp_path, monkeypatch):
    import importlib.util
    svc_dir = tmp_path / "svc"
    svc_dir.mkdir()
    script = tmp_path / "svc.sh"
    script.write_text('echo "step one for $1"\nsleep "${SLEEP:-0}"\necho done\n')
    cfg = tmp_path / "config.ini"
    cfg.write_text(
        f"[backend]\nname = API\ndir = {svc_dir}\nport = 9001\nentry = Backend:app\n"
        f"[frontend]\nname = UI\ndir = {svc_dir}\nport = 9002\n"
        f"[scripts]\nbackend = {script}\nfrontend = {script}\n"
        f"[search_paths]\nroot = {tmp_path}\n"
    )
    monkeypatch.setenv("MANAGE_CONFIG", str(cfg))
    monkeypatch.setenv("AD_GROUP_ADMIN", "admins")
    path = Path(__file__).resolve().parent.parent / "linux_manage" / "manage.py"
    spec = importlib.util.spec_from_file_location(f"manage_{uuid.uuid4().hex}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # pydantic resolves the postponed annotations through it
    spec.loader.exec_module(mod)
    mod.real_admin_email = mod._admin_email
    monkeypatch.setattr(mod, "_admin_email", lambda token: "ops@x.com" if token == "adm" else None)
    mod.svc_dir = svc_dir
    return mod


ADM = {"Authorization": "Bearer adm"}


def test_manager_requires_admin(manager):
    mc = TestClient(manager.app)
    assert mc.get("/health").json() == {"status": "healthy", "api": manager.API_VERSION}
    assert mc.get("/api/overview").status_code == 401
    assert mc.get("/api/overview", headers={"Authorization": "Bearer other"}).status_code == 403
    assert mc.post("/api/terminal/ticket", headers=ADM).json()["expires_in"] == manager.TICKET_TTL
    assert mc.post("/api/reboot/backend", headers=ADM).status_code == 404
    assert mc.post("/api/start/nope", headers=ADM).status_code == 404


def test_manager_overview_and_pid_checks(manager):
    mc = TestClient(manager.app)
    pidfile = manager.svc_dir / "backend.pid"
    pidfile.write_text(str(os.getpid()))
    body = mc.get("/api/overview", headers=ADM).json()
    assert body["services"]["backend"]["running"] and body["services"]["backend"]["pid"] == os.getpid()
    assert body["services"]["backend"]["cpu"] is not None and body["services"]["frontend"]["running"] is False
    assert body["host"]["cores"] >= 1 and body["git"] is None
    history = body["services"]["backend"]["history"]
    assert history["every"] == manager.HISTORY_EVERY and len(history["cpu"]) == len(history["mem"]) >= 1
    deadline = time.time() + 5
    while not manager._history["backend"] and time.time() < deadline:
        time.sleep(0.05)
    cpu, mem = manager._history["backend"][0]  # the sampler is recording
    assert cpu >= 0 and mem > 0
    # A process started long after the pid file was written is a recycled PID.
    os.utime(pidfile, (1, 1))
    assert manager.read_pid(str(manager.svc_dir), "backend") is None


def test_manager_action_streams_and_claims(manager, monkeypatch):
    mc = TestClient(manager.app)
    with mc.stream("POST", "/api/restart/frontend", headers={**ADM, "Accept": "application/x-ndjson"}) as resp:
        events = [json.loads(l) for l in resp.iter_lines() if l]
    assert events[0] == {"type": "ping"}
    assert events[1] == {"type": "line", "text": "step one for restart"}
    assert events[-1] == {"type": "exit", "returncode": 0, "service": "frontend", "action": "restart"}
    plain = mc.post("/api/stop/frontend", headers=ADM).json()
    assert plain["returncode"] == 0 and plain["output"] == "step one for stop\ndone"

    monkeypatch.setitem(manager.CHILD_ENV, "SLEEP", "2")
    import threading
    first = threading.Thread(target=lambda: mc.post("/api/start/backend", headers=ADM))
    first.start()
    deadline = time.time() + 5
    while not manager._busy("backend") and time.time() < deadline:
        time.sleep(0.02)
    busy = mc.post("/api/stop/backend", headers=ADM)
    assert busy.status_code == 409 and "start started by ops@x.com" in busy.json()["detail"]
    assert mc.get("/api/overview", headers=ADM).json()["services"]["backend"]["busy"]["action"] == "start"
    first.join()
    assert manager._busy("backend") is None

    # A quiet job keeps pinging so the browser can tell it from a dead link.
    monkeypatch.setattr(manager, "JOB_HEARTBEAT_SECONDS", 0.3)
    with mc.stream("POST", "/api/start/backend", headers={**ADM, "Accept": "application/x-ndjson"}) as resp:
        events = [json.loads(l) for l in resp.iter_lines() if l]
    assert sum(e == {"type": "ping"} for e in events) >= 4

    # Job output arrives as plain text too.
    script = manager.svc_dir.parent / "svc.sh"
    script.write_text("printf '\\033[32mgreen\\033[0m\\n50%%\\r100%%\\n'\n")
    with mc.stream("POST", "/api/restart/frontend", headers={**ADM, "Accept": "application/x-ndjson"}) as resp:
        lines = [e["text"] for e in map(json.loads, filter(None, resp.iter_lines())) if e["type"] == "line"]
    assert lines == ["green", "100%"]
    assert events[-1]["type"] == "exit" and events[-1]["returncode"] == 0


def test_manager_dir_switch_refused_while_running(manager, tmp_path):
    mc = TestClient(manager.app)
    other = tmp_path / "other"
    other.mkdir()
    (manager.svc_dir / "backend.pid").write_text(str(os.getpid()))
    resp = mc.post("/api/service/backend/dir", headers=ADM, json={"dir": str(other)})
    assert resp.status_code == 409
    (manager.svc_dir / "backend.pid").unlink()
    assert mc.post("/api/service/backend/dir", headers=ADM, json={"dir": str(other)}).json()["dir"] == str(other.resolve())
    assert mc.post("/api/service/backend/dir", headers=ADM, json={"dir": "/"}).status_code == 400


def test_manager_tail_and_logs(manager):
    log = manager.svc_dir / "backend.log"
    log.write_text("".join(f"line {i}\n" for i in range(20000)))
    assert manager.tail_file(log, 3) == "line 19997\nline 19998\nline 19999"
    mc = TestClient(manager.app)
    assert mc.get("/api/logs/backend?lines=2", headers=ADM).json()["logs"] == "line 19998\nline 19999"
    assert mc.get("/api/logs/frontend", headers=ADM).json()["logs"] == ""
    # Colour codes, titles and progress meters come out as plain text.
    log.write_bytes(b"\x1b]0;title\x07\x1b[32mINFO\x1b[0m ok\r\nbuild  10%\rbuild 100%\n\x1b(0qq\x1b(B\tend")
    assert manager.tail_file(log, 5) == "INFO ok\nbuild 100%\nqq\tend"
    assert manager.plain_line(b"\x1b[1;31mfailed\x1b[K\r\n") == "failed"


def _pty_read_until(ws, needle: str, timeout: float = 15) -> str:
    """Terminal output until needle shows up; text frames (control) are skipped."""
    out, deadline = "", time.time() + timeout
    while needle not in out:
        assert time.time() < deadline, f"{needle!r} not seen in {out[-500:]!r}"
        m = ws.receive()
        if m.get("bytes"):
            out += m["bytes"].decode("utf-8", "replace")
    return out


def _no_open_sessions(manager) -> bool:
    deadline = time.time() + 10
    while manager._sessions and time.time() < deadline:
        time.sleep(0.05)
    return not manager._sessions


def test_manager_terminal_is_an_interactive_shell(manager):
    mc = TestClient(manager.app)
    with mc.websocket_connect("/ws/pty?ticket=bad") as ws:
        assert ws.receive() == {"type": "websocket.close", "code": 4401, "reason": "Not authorized"}

    ticket = mc.post("/api/terminal/ticket", headers=ADM).json()["ticket"]
    with mc.websocket_connect(f"/ws/pty?ticket={ticket}&rows=30&cols=100") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["shell"] and ready["host"] and ready["home"] == os.path.expanduser("~")
        ws.send_bytes(b"stty size; echo calc=$((6*7))\r")
        assert "30 100" in _pty_read_until(ws, "calc=42")
        ws.send_text("not json")
        ws.send_json({"type": "resize", "rows": 40, "cols": 120})
        ws.send_bytes(b"stty size; echo calc=$((7*7))\r")
        assert "40 120" in _pty_read_until(ws, "calc=49")
        # Programs that read the keyboard get it, as over SSH.
        ws.send_bytes(b"read -p 'name? ' n; echo \"hi-$n\"\r")
        _pty_read_until(ws, "name? ")
        ws.send_bytes(b"bob\r")
        _pty_read_until(ws, "hi-bob")
        # Ctrl+C interrupts the foreground job only.
        ws.send_bytes(b"sleep 30\r")
        time.sleep(0.5)
        ws.send_bytes(b"\x03")
        ws.send_bytes(b"echo rc=$?\r")
        _pty_read_until(ws, "rc=130")
        # Colour without touching the user's files: levels in logs, ls, a coloured prompt.
        ws.send_bytes(b"printf '2026-11-29T10:00:00 ERROR boom\\n2026-11-29T10:00:01 INFO ok\\n' | colorlog; echo end=$((1+1))\r")
        out = _pty_read_until(ws, "end=2")
        assert "\x1b[31m ERROR boom" in out and "\x1b[32mINFO" in out and "\x1b[2m2026-11-29T10:00:00" in out
        ws.send_bytes(b"alias ls; echo end=$((2+2))\r")
        assert "--color=auto" in _pty_read_until(ws, "end=4")
        ws.send_bytes(b"echo end=$((3+3))\r")
        out = _pty_read_until(ws, "end=6")
        # Shell integration marks: command start before its output, prompt end before input.
        assert out.index("\x1b]133;C\x07") < out.index("end=6")
        ws.send_bytes(b"echo end=$((4+4))\r")
        out += _pty_read_until(ws, "end=8")
        assert "\x1b[1;34m" in out[out.index("end=6"):] and "@" not in out[out.index("end=6"):]  # the folder-only prompt after it
        assert out.index("\x1b]133;B\x07") < out.index("end=8")
        # Output without a final newline still leaves the prompt on its own line.
        ws.send_bytes(b"printf no-newline; false\r")
        ws.send_bytes(b"echo rc=$?\r")
        out = _pty_read_until(ws, "rc=1")
        # The marker follows the output (after the mode resets), and $? survives it.
        assert re.search(r"no-newline(\x1b[^%]*)\x1b\[7m%\x1b\[0m", out)
        ws.send_bytes(b"cls; echo end=$((5+5))\r")
        assert "\x1b[H\x1b[2J\x1b[3J" in _pty_read_until(ws, "end=10")
        ws.send_bytes(b"tty -s && echo has-tty=yes; exit 3\r")
        _pty_read_until(ws, "has-tty=yes")
        while (m := ws.receive()).get("text") is None:
            pass
        assert json.loads(m["text"]) == {"type": "exit", "code": 3, "signal": None}
    assert _no_open_sessions(manager)
    # A ticket works once.
    with mc.websocket_connect(f"/ws/pty?ticket={ticket}") as ws:
        assert ws.receive()["code"] == 4401


def test_manager_terminal_starts_in_the_requested_folder(manager, tmp_path):
    mc = TestClient(manager.app)
    work = tmp_path / "dup here"
    work.mkdir()
    from urllib.parse import quote
    ticket = mc.post("/api/terminal/ticket", headers=ADM).json()["ticket"]
    with mc.websocket_connect(f"/ws/pty?ticket={ticket}&cwd={quote(str(work))}") as ws:
        ws.receive_json()
        ws.send_bytes(b"echo at=$(pwd)=$((1+1))\r")
        out = _pty_read_until(ws, "=2")
        assert f"at={work.resolve()}=2" in out
        ws.send_bytes(b"cd /tmp; echo moved=$((2+2))\r")
        out = _pty_read_until(ws, "moved=4")
        ws.send_bytes(b"echo next=$((3+3))\r")
        out += _pty_read_until(ws, "next=6")
        assert "\x1b]7;file://" in out and "/tmp\x07" in out  # the folder is reported at the prompt
        ws.send_json({"type": "close"})
    ticket = mc.post("/api/terminal/ticket", headers=ADM).json()["ticket"]
    with mc.websocket_connect(f"/ws/pty?ticket={ticket}&cwd=/no/such/folder") as ws:
        ws.receive_json()
        ws.send_bytes(b"echo at=$(pwd)=$((1+1))\r")
        assert f"at={os.path.realpath(os.path.expanduser('~'))}=2" in _pty_read_until(ws, "=2")
        ws.send_json({"type": "close"})
    assert _no_open_sessions(manager)


def test_manager_terminal_reports_a_killed_shell(manager):
    mc = TestClient(manager.app)
    ticket = mc.post("/api/terminal/ticket", headers=ADM).json()["ticket"]
    with mc.websocket_connect(f"/ws/pty?ticket={ticket}") as ws:
        ws.receive_json()
        ws.send_bytes(b"kill -KILL $$\r")
        while (m := ws.receive()).get("text") is None:
            pass
        assert json.loads(m["text"]) == {"type": "exit", "code": 137, "signal": "SIGKILL"}
    assert _no_open_sessions(manager)


def _pty_pid(ws) -> int:
    ws.send_bytes(b"echo pid=$$:\r")
    out, found = "", None
    while not found:
        out += _pty_read_until(ws, ":")
        found = re.search(r"pid=(\d+):", out)
    return int(found.group(1))


def _gone(pid: int, timeout: float = 10) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    return False


def _ticket(mc):
    return mc.post("/api/terminal/ticket", headers=ADM).json()["ticket"]


def test_manager_terminal_outlives_the_browser(manager):
    mc = TestClient(manager.app)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&rows=30&cols=100") as ws:
        ready = ws.receive_json()
        assert ready["resumed"] is False and ready["session"] and ready["keep"] == manager.TERMINAL_KEEP
        sid = ready["session"]
        pid = _pty_pid(ws)
        ws.send_bytes(b"cd /tmp; echo marker-$((20+1))\r")
        _pty_read_until(ws, "marker-21")
    # The window went away: the shell didn't.
    time.sleep(0.5)
    os.kill(pid, 0)
    assert [s["id"] for s in mc.get("/api/terminal/sessions", headers=ADM).json()["sessions"]] == [sid]
    # Back with an empty screen: everything kept is replayed, then it's live again, in the same folder.
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}&rows=30&cols=100") as ws:
        ready = ws.receive_json()
        assert ready["resumed"] is True and ready["replay"] == "full" and ready["cwd"] == "/tmp"
        replay, sizes = b"", []
        while (m := ws.receive()).get("text") is None or json.loads(m["text"])["type"] != "replayed":
            if m.get("bytes"):
                replay += m["bytes"]
            else:
                sizes.append(json.loads(m["text"]))
        assert b"marker-21" in replay
        # The kept output comes at the size it was drawn at.
        assert sizes[0] == {"type": "size", "rows": 30, "cols": 100}
        ws.send_bytes(b"echo again-$((1+1)):$$:\r")
        assert f"again-2:{pid}:" in _pty_read_until(ws, f":{pid}:")
    # Back after a dropped connection: from where that screen left off (here: the start, still kept).
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}&offset=0") as ws:
        ready = ws.receive_json()
        assert ready["replay"] == "delta" and ready["offset"] == 0
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}") as first:
        first.receive_json()
        # Opened somewhere else: that window takes the shell over.
        with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}") as second:
            assert second.receive_json()["resumed"] is True
            while (m := first.receive())["type"] != "websocket.close":
                pass
            assert m["code"] == 4409
            second.send_json({"type": "ping", "t": 5})
            while (m := second.receive()).get("text") is None or json.loads(m["text"])["type"] != "pong":
                pass
            assert json.loads(m["text"]) == {"type": "pong", "t": 5}
            # Closing its pane ends the shell.
            second.send_json({"type": "close"})
    assert _gone(pid) and _no_open_sessions(manager)
    # Asked for again, a closed shell is simply replaced by a new one.
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}") as ws:
        ready = ws.receive_json()
        assert ready["resumed"] is False and ready["session"] != sid
        ws.send_bytes(b"exit\r")
        while (m := ws.receive()).get("text") is None:
            pass
        new_sid = ready["session"]
    # A shell that exited by itself is reported as gone, so the page starts afresh.
    assert _no_open_sessions(manager)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={new_sid}") as ws:
        assert ws.receive_json() == {"type": "gone"}
        assert ws.receive()["code"] == 1000


def test_manager_terminal_delta_replay_after_a_drop(manager):
    mc = TestClient(manager.app)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}") as ws:
        ready = ws.receive_json()
        sid = ready["session"]
        ws.send_bytes(b"echo first-$((1+1))\r")
        _pty_read_until(ws, "first-2")
    time.sleep(0.3)
    total = manager._sessions[sid].total
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}&offset={total}") as ws:
        ready = ws.receive_json()
        assert ready["replay"] == "none" and ready["offset"] == total
        ws.send_bytes(b"echo second-$((2+2))\r")
        _pty_read_until(ws, "second-4")
    # Output made while nobody looked is what comes back.
    manager._sessions[sid].pty.resize(24, 80)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}") as ws:
        ws.receive_json()
        ws.send_bytes(b"(sleep 0.5; echo later-$((3+3))) &\r")
        _pty_read_until(ws, "$")
        mark = manager._sessions[sid].total
    time.sleep(1.5)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}&offset={mark}") as ws:
        ready = ws.receive_json()
        assert ready["replay"] == "delta"
        assert b"later-6" in ws.receive()["bytes"]
        ws.send_json({"type": "close"})
    assert _no_open_sessions(manager)


def test_manager_terminal_is_kept_for_a_while_only(manager, monkeypatch):
    monkeypatch.setattr(manager, "TERMINAL_KEEP", 0)
    monkeypatch.setattr(manager, "SWEEP_SECONDS", 0.2)
    mc = TestClient(manager.app)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}") as ws:
        ws.receive_json()
        pid = _pty_pid(ws)
    # Nobody came back within TERMINAL_KEEP: it ends, as a dropped SSH connection does.
    assert _gone(pid, 15) and _no_open_sessions(manager)


def test_manager_terminal_shells_are_personal(manager, monkeypatch):
    mc = TestClient(manager.app)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}") as ws:
        sid = ws.receive_json()["session"]
    redeem = manager._redeem_ticket
    monkeypatch.setattr(manager, "_redeem_ticket", lambda t: "someone.else@corp.com")
    with mc.websocket_connect(f"/ws/pty?ticket=x&session={sid}") as ws:
        ready = ws.receive_json()
        assert ready["resumed"] is False and ready["session"] != sid
        ws.send_json({"type": "close"})
    monkeypatch.setattr(manager, "_redeem_ticket", redeem)
    with mc.websocket_connect(f"/ws/pty?ticket={_ticket(mc)}&session={sid}") as ws:
        assert ws.receive_json()["resumed"] is True
        ws.send_json({"type": "close"})
    assert _no_open_sessions(manager)


def test_manager_env_stays_out_of_services(manager, monkeypatch, tmp_path):
    # load_dotenv put the manager's own settings into os.environ after start-up.
    monkeypatch.delitem(manager.CHILD_ENV, "ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://manager-only")
    monkeypatch.setenv("REPO_PASSWORD", "s3cret")
    script = tmp_path / "env.sh"
    script.write_text('echo "origins=${ALLOWED_ORIGINS:-unset} pw=${REPO_PASSWORD:-unset}"\n')
    cfg = Path(os.environ["MANAGE_CONFIG"])
    cfg.write_text(cfg.read_text().replace(f"frontend = {tmp_path / 'svc.sh'}", f"frontend = {script}"))
    out = TestClient(manager.app).post("/api/start/frontend", headers=ADM).json()["output"]
    assert out == "origins=unset pw=unset"


def test_manager_auth_lookup_is_shared_and_cached(manager, monkeypatch):
    import base64
    import threading
    calls = []

    def lookup(token):
        calls.append(token)
        time.sleep(0.2)
        return "ops@x.com" if token.endswith("good") else None

    monkeypatch.setattr(manager, "_lookup_admin", lookup)
    threads = [threading.Thread(target=manager.real_admin_email, args=("tok-good",)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["tok-good"] and manager.real_admin_email("tok-good") == "ops@x.com"
    assert manager.real_admin_email("tok-bad") is None and manager.real_admin_email("tok-bad") is None
    assert calls == ["tok-good", "tok-bad"]
    # Never trusted past the token's own expiry.
    claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() - 1}).encode()).decode().rstrip("=")
    expired = f"h.{claims}.s-good"
    manager.real_admin_email(expired)
    manager.real_admin_email(expired)
    assert calls.count(expired) == 2


def test_manager_refuses_other_tenants(manager, monkeypatch):
    """Anyone can name a group in their own tenant after our admin group."""
    tenant = {"id": "evil-tenant"}

    def graph(url, token, params=None):
        body = {"mail": "a@x.com"} if url == "/me" else {"value": [tenant if url == "/organization" else {"displayName": "admins"}]}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(manager, "_graph_get", graph)
    with pytest.raises(manager.HTTPException) as err:
        manager.real_admin_email("tok-foreign")
    assert err.value.status_code == 401
    tenant["id"] = manager.DEFAULT_TENANT_ID
    assert manager.real_admin_email("tok-ours") == "a@x.com"


def test_manager_unexpected_error_keeps_cors(manager, monkeypatch):
    monkeypatch.setattr(manager, "_ALLOWED_ORIGINS", ["http://ui.test"])
    monkeypatch.setattr(manager, "host_stats", lambda *_: 1 / 0)
    resp = TestClient(manager.app).get("/api/overview", headers={**ADM, "Origin": "http://ui.test"})
    assert resp.status_code == 500 and resp.json()["detail"] == "Internal server error"
    assert resp.headers["access-control-allow-origin"] == "http://ui.test"


def test_manager_directory_outage_is_not_a_refusal(manager, monkeypatch):
    class Resp:
        def __init__(self, status, body):
            self.status_code, self._body = status, body
            self.is_success = 200 <= status < 300

        def json(self):
            return self._body

    def graph(url, token, params=None):
        return Resp(200, {"mail": "a@x.com"}) if url == "/me" else Resp(429, {})

    monkeypatch.setattr(manager, "_graph_get", graph)
    with pytest.raises(manager.HTTPException) as err:
        manager.real_admin_email("tok-throttled")
    assert err.value.status_code == 503
    hit, _ = manager._tokens.get(manager._tokens.key("tok-throttled"))
    assert not hit  # nothing cached: the next request asks again


def test_manager_broken_config_is_reported(manager):
    cfg = Path(os.environ["MANAGE_CONFIG"])
    cfg.write_text("this is not an ini file\n")
    resp = TestClient(manager.app).get("/api/overview", headers=ADM)
    assert resp.status_code == 500 and resp.json()["detail"].startswith("config.ini is not valid")


def test_manager_git_pull_waits_for_service_jobs(manager, tmp_path, monkeypatch):
    import subprocess
    mc = TestClient(manager.app)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("REPO_USERNAME", "u")
    monkeypatch.setenv("REPO_PASSWORD", "p")
    helpers = lambda: set(Path(tempfile.gettempdir()).glob("askpass_*"))  # noqa: E731
    before = helpers()
    manager._claim("backend", "restart", "ops@x.com", str(repo / "backend"))
    try:
        resp = mc.post("/api/gitpull", headers=ADM, json={"dir": str(repo)})
        assert resp.status_code == 409 and "restart started by ops@x.com" in resp.json()["detail"]
        assert helpers() == before  # the credentials helper is removed when the pull is refused
    finally:
        manager._release("backend")
    manager._claim("git", "git pull", "ops@x.com", str(tmp_path))
    try:
        resp = mc.post("/api/start/backend", headers=ADM)
        assert resp.status_code == 409 and "git pull" in resp.json()["detail"]
        assert mc.get("/api/overview", headers=ADM).json()["git"] == {"action": "git pull", "by": "ops@x.com",
                                                                         "since": manager._claims["git"]["since"]}
    finally:
        manager._release("git")


def test_manager_dir_switch_keeps_config_comments(manager, tmp_path):
    cfg = Path(os.environ["MANAGE_CONFIG"])
    cfg.write_text("# managed by ops\n" + cfg.read_text().replace("[frontend]", "# the UI\n[frontend]"))
    other = tmp_path / "other"
    other.mkdir()
    resp = TestClient(manager.app).post("/api/service/backend/dir", headers=ADM, json={"dir": str(other), "port": 9100})
    assert resp.status_code == 200 and resp.json()["port"] == "9100"
    text = cfg.read_text()
    assert text.startswith("# managed by ops\n") and "# the UI\n[frontend]" in text
    parsed = manager.read_config()
    assert parsed["backend"]["dir"] == str(other.resolve()) and parsed["backend"]["port"] == "9100"
    assert "entry" not in parsed["backend"] and parsed["backend"]["name"] == "API"
    assert parsed["frontend"]["port"] == "9002"
    manager.update_config(cfg, "newsec", {"key": "v"})
    assert manager.read_config()["newsec"]["key"] == "v"


def test_manager_reports_last_job_and_revision(manager):
    import subprocess
    mc = TestClient(manager.app)
    svc = str(manager.svc_dir)
    subprocess.run(["git", "init", "-q", svc], check=True)
    subprocess.run(["git", "-C", svc, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "--allow-empty", "-m", "first"],
                   check=True)
    assert mc.post("/api/restart/backend", headers=ADM).json()["returncode"] == 0
    body = mc.get("/api/overview", headers=ADM).json()["services"]["backend"]
    assert body["last"]["action"] == "restart" and body["last"]["returncode"] == 0 and body["last"]["by"] == "ops@x.com"
    assert body["rev"]["subject"] == "first" and len(body["rev"]["sha"]) >= 7 and body["rev"]["branch"]


def test_manager_log_stamp_and_service_commands(manager):
    mc = TestClient(manager.app)
    (manager.svc_dir / "logs").mkdir()
    log = manager.svc_dir / "logs" / "backend.log"
    log.write_text("one\n")
    first = mc.get("/api/logs/backend", headers=ADM).json()
    assert first["logs"] == "one"
    again = mc.get("/api/logs/backend", headers=ADM, params={"stamp": first["stamp"]}).json()
    assert again == {"service": "backend", "unchanged": True, "stamp": first["stamp"]}
    with log.open("a") as f:
        f.write("two\n")
    assert mc.get("/api/logs/backend", headers=ADM, params={"stamp": first["stamp"]}).json()["logs"] == "one\ntwo"
    names = {s["name"]: s["cmd"] for s in mc.get("/api/scripts", headers=ADM).json()["services"]}
    assert names["API: last 100 log lines"] == f"tail -n 100 {log} | colorlog"
    assert names["API: follow log"] == f"tail -n 100 -F {log} | colorlog"
    assert names["API: go to folder"] == f"cd {manager.svc_dir}" and "API: health check" in names


def test_core_db_down_answers_503(monkeypatch):
    def down():
        raise core_db.DatabaseUnavailable("connection refused")
    monkeypatch.setattr(audit, "_db", down)
    resp = client.get("/api/audit/stats", headers=ADMIN)
    assert resp.status_code == 503 and resp.json()["detail"] == "Database unavailable, please retry"


def test_changed_migration_is_refused(monkeypatch, tmp_path):
    (tmp_path / "001_init.sql").write_text("SELECT 1;")
    monkeypatch.setattr(core_db, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(core_db, "_migrated", False)
    with pytest.raises(RuntimeError, match="changed after it was applied"):
        core_db.migrate()


# ── linux_manage/supervise.py and the service scripts ─────────────────────────

LINUX_MANAGE = Path(__file__).resolve().parent.parent / "linux_manage"


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _supervise(tmp_path, child: str, extra_env=None, patch: str = "pass"):
    """Run supervise.py (constants optionally patched) over a python child."""
    import subprocess
    code = (f"import sys; sys.path.insert(0, {str(LINUX_MANAGE)!r}); import supervise; {patch}; "
            f"sys.exit(supervise.main(sys.argv[1:]))")
    return subprocess.Popen(
        [sys.executable, "-c", code, "--name", "demo", "--pid-file", str(tmp_path / "run" / "demo.pid"),
         "--log-file", str(tmp_path / "logs" / "demo.log"), "--", sys.executable, "-c", child],
        env={**os.environ, "RESTART_DELAY": "0", **(extra_env or {})},
    )


def test_supervisor_restarts_then_gives_up(tmp_path):
    proc = _supervise(tmp_path, "import sys; sys.exit(3)", patch="supervise.MAX_RESTART_DELAY = 0")
    assert proc.wait(timeout=30) == 1
    log = (tmp_path / "logs" / "demo.log").read_text()
    assert log.count("exited unexpectedly (exit code 3)") == 5 and "giving up" in log
    assert not (tmp_path / "run" / "demo.pid").exists() and not (tmp_path / "run" / "demo.child.pid").exists()


def test_supervisor_stops_child_gracefully_and_logs_output(tmp_path):
    import signal
    child = ("import signal, sys, time\n"
             "signal.signal(signal.SIGTERM, lambda *a: (print('child got SIGTERM', flush=True), sys.exit(0)))\n"
             "print('child up', flush=True)\n"
             "while True: time.sleep(0.1)\n")
    proc = _supervise(tmp_path, child)
    child_pid_file = tmp_path / "run" / "demo.child.pid"
    deadline = time.time() + 10
    while not child_pid_file.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "run" / "demo.pid").read_text().strip() == str(proc.pid)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=15) == 0
    log = (tmp_path / "logs" / "demo.log").read_text()
    assert "child up" in log and "child got SIGTERM" in log and "demo stopped (exit code 0)" in log
    assert not child_pid_file.exists() and not (tmp_path / "run" / "demo.pid").exists()


def test_supervisor_rejects_bad_settings(tmp_path):
    proc = _supervise(tmp_path, "pass", extra_env={"LOG_KEEP": "zero"})
    assert proc.wait(timeout=10) == 2


def _service_dir(tmp_path, port: int) -> Path:
    app_dir = tmp_path / "backend"
    app_dir.mkdir()
    (app_dir / "svcapp.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/health')\ndef health():\n    return {'ok': True}\n")
    (app_dir / ".env.server").write_text(
        f"PORT={port}\nHOST=127.0.0.1\nAPP=svcapp:app\nPYTHON_BIN={sys.executable}\nSTART_TIMEOUT=30\nGRACEFUL_TIMEOUT=5\n")
    return app_dir


def _run_script(app_dir: Path, action: str, **env):
    import subprocess
    return subprocess.run(["bash", str(LINUX_MANAGE / "backend.sh"), action], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "APP_DIR": str(app_dir), "MANAGED_BY": "test", **env})


def test_backend_script_lifecycle(tmp_path):
    port = _free_port()
    app_dir = _service_dir(tmp_path, port)
    try:
        started = _run_script(app_dir, "start")
        assert started.returncode == 0, started.stdout + started.stderr
        assert "backend running" in started.stdout
        assert _run_script(app_dir, "status").returncode == 0
        assert "already running" in _run_script(app_dir, "start").stdout

        # The server dies: the supervisor brings it back.
        child = int((app_dir / "run" / "backend.child.pid").read_text())
        os.kill(child, 9)
        deadline = time.time() + 20
        while time.time() < deadline:
            new = (app_dir / "run" / "backend.child.pid").read_text().strip() if (app_dir / "run" / "backend.child.pid").exists() else ""
            if new and int(new) != child and _run_script(app_dir, "status").returncode == 0:
                break
            time.sleep(0.5)
        else:
            pytest.fail("supervisor did not restart the server")

        restarted = _run_script(app_dir, "restart")
        assert restarted.returncode == 0 and "backend stopped" in restarted.stdout, restarted.stdout + restarted.stderr
        assert "Application startup complete" in (app_dir / "logs" / "backend.log").read_text()

        # Something else on the port: start refuses instead of reporting success.
        assert _run_script(app_dir, "stop").returncode == 0
        import socket
        with socket.socket() as busy:
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            busy.bind(("127.0.0.1", port))
            busy.listen()
            refused = _run_script(app_dir, "start")
            assert refused.returncode != 0 and f"port {port} is already in use" in refused.stderr

        # ensure starts a stopped service.
        assert _run_script(app_dir, "status").returncode == 3
        assert _run_script(app_dir, "ensure").returncode == 0
        assert _run_script(app_dir, "status").returncode == 0
    finally:
        _run_script(app_dir, "stop")
    assert not (app_dir / "run" / "backend.pid").exists()


def test_backend_script_installs_for_a_python_elsewhere(tmp_path):
    """PYTHON_BIN outside the backend's own venv: requirements install, and the next start knows they're in."""
    port = _free_port()
    app_dir = _service_dir(tmp_path, port)
    (app_dir / "requirements.txt").write_text("fastapi\n")   # already there: pip has nothing to fetch
    try:
        first = _run_script(app_dir, "start")
        assert first.returncode == 0, first.stdout + first.stderr
        assert "Installing requirements" in first.stdout
        assert _run_script(app_dir, "stop").returncode == 0
        again = _run_script(app_dir, "start")
        assert again.returncode == 0 and "Requirements unchanged" in again.stdout, again.stdout + again.stderr
        assert not (app_dir / "venv").exists()
    finally:
        _run_script(app_dir, "stop")


def test_backend_script_rejects_bad_settings(tmp_path):
    app_dir = _service_dir(tmp_path, _free_port())
    with (app_dir / ".env.server").open("a") as f:
        f.write("TLS_CERT=/nope/cert.pem\n")
    result = _run_script(app_dir, "start")
    assert result.returncode != 0 and "set both TLS_CERT and TLS_KEY" in result.stderr
    assert _run_script(app_dir, "bogus").returncode == 2


def test_manager_reads_service_script_layout(manager, tmp_path):
    import subprocess
    mc = TestClient(manager.app)
    run = manager.svc_dir / "run"
    run.mkdir()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (run / "backend.pid").write_text(str(os.getpid()))
        (run / "backend.child.pid").write_text(str(child.pid))
        (manager.svc_dir / ".env.server").write_text("# settings\nexport PORT=9555  # comment\nTLS_CERT=\n")
        body = mc.get("/api/overview", headers=ADM).json()["services"]["backend"]
        # Running is the supervisor; the PID and stats shown are the server it keeps up.
        assert body["running"] and body["pid"] == child.pid and body["port"] == "9555"
        logs = manager.svc_dir / "logs"
        logs.mkdir()
        (logs / "backend.log").write_text("new layout\n")
        assert mc.get("/api/logs/backend", headers=ADM).json()["logs"] == "new layout"
    finally:
        child.kill()


def test_manager_passes_config_defaults_to_scripts(manager, tmp_path):
    script = tmp_path / "env.sh"
    script.write_text('echo "$1 $APP_DIR $CONFIG_PORT $CONFIG_APP $MANAGED_BY"\n')
    cfg = Path(os.environ["MANAGE_CONFIG"])
    cfg.write_text(cfg.read_text().replace(f"backend = {tmp_path / 'svc.sh'}", f"backend = {script}"))
    out = TestClient(manager.app).post("/api/restart/backend", headers=ADM).json()["output"]
    assert out == f"restart {manager.svc_dir} 9001 Backend:app server-manager"
