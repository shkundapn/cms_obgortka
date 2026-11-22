import sqlite3
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core.security import build_google_owner_id, create_platform_jwt
from app.main import app
from app.services.workspace_store import WorkspaceStore


def _make_platform_cookie(email: str, google_sub: str = "sub-admin-1", fullname: str = "Admin User"):
    settings = get_settings()
    owner_id = build_google_owner_id(google_sub)
    token = create_platform_jwt(
        owner_id=owner_id,
        google_sub=google_sub,
        email=email,
        fullname=fullname,
        settings=settings,
    )
    return owner_id, {settings.PLATFORM_COOKIE_NAME: token}


def test_admin_requires_authentication(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "admin@ucu.edu.ua")
    get_settings.cache_clear()
    try:
        client = TestClient(app)
        res = client.get("/api/admin/overview")
        assert res.status_code == 401
    finally:
        get_settings.cache_clear()


def test_admin_fails_closed_when_not_configured(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "")
    monkeypatch.setenv("ADMIN_OWNER_IDS", "")
    get_settings.cache_clear()
    try:
        _, cookies = _make_platform_cookie("student@ucu.edu.ua", google_sub="sub-1")
        client = TestClient(app)
        res = client.get("/api/admin/overview", cookies=cookies)
        assert res.status_code == 403
    finally:
        get_settings.cache_clear()


def test_admin_rejects_non_admin_user(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "boss@ucu.edu.ua")
    get_settings.cache_clear()
    try:
        _, cookies = _make_platform_cookie("student@ucu.edu.ua", google_sub="sub-2")
        client = TestClient(app)
        res = client.get("/api/admin/overview", cookies=cookies)
        assert res.status_code == 403
    finally:
        get_settings.cache_clear()


def test_admin_overview_users_courses_and_cache_clear(monkeypatch, tmp_path):
    db_file = tmp_path / "admin_test.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv("ADMIN_EMAILS", "Boss@ucu.edu.ua")
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-studio-key-123456")
    get_settings.cache_clear()
    store = WorkspaceStore(db_path=str(db_file))
    monkeypatch.setattr("app.routers.admin.get_workspace_store", lambda: store)
    try:
        with sqlite3.connect(store.db_path) as conn:
            conn.execute(
                """
                INSERT INTO platform_users (owner_id, google_sub, email, fullname, created_at, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))
                """,
                ("google:sub-admin-1", "sub-admin-1", "boss@ucu.edu.ua", "Admin Boss"),
            )
            conn.execute(
                """
                INSERT INTO workspace_courses (
                    owner_id, course_id, authority, title, shortname, moodle_url, source_type, tools_config_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                ("google:sub-admin-1", 101, "ucu", "Linear Algebra", "LA", "https://learn.ucu.edu.ua", "moodle", "{}"),
            )

        _, cookies = _make_platform_cookie("boss@ucu.edu.ua", google_sub="sub-admin-1", fullname="Admin Boss")
        client = TestClient(app)

        ov = client.get("/api/admin/overview", cookies=cookies)
        assert ov.status_code == 200
        body = ov.json()
        assert body["counts"]["users"] >= 1
        assert body["counts"]["courses"] >= 1
        assert body["ai"]["server_gemini_key_configured"] is True
        assert "super-secret-studio-key-123456" not in ov.text

        users = client.get("/api/admin/users?q=boss", cookies=cookies)
        assert users.status_code == 200
        assert any(u["email"] == "boss@ucu.edu.ua" for u in users.json()["users"])

        courses = client.get("/api/admin/courses", cookies=cookies)
        assert courses.status_code == 200
        assert any(c["title"] == "Linear Algebra" for c in courses.json()["courses"])

        cleared = client.post("/api/admin/actions/clear-cache", cookies=cookies)
        assert cleared.status_code == 200
        assert cleared.json()["status"] == "ok"
    finally:
        get_settings.cache_clear()
