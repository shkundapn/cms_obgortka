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
            conn.execute(
                """
                INSERT INTO workspace_courses (
                    owner_id, course_id, authority, title, shortname, moodle_url, source_type, tools_config_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                ("moodle:vns.lpnu.ua:42", 202, "lpnu", "Algorithms", "ALG", "https://vns.lpnu.ua", "moodle", "{}"),
            )
            conn.execute(
                """
                INSERT INTO temp_staging (
                    staging_id, owner_id, course_id, module_id, filename, content_type, size_bytes, sha256_hash, storage_key, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now', '+1 hour'))
                """,
                ("stg-1", "moodle:vns.lpnu.ua:42", 202, 55, "lecture1.pdf", "application/pdf", 12345, "abc", "k1"),
            )
            conn.execute(
                """
                INSERT INTO module_chunks (
                    chunk_key, owner_id, course_id, topic_index, chunk_id, module_id, heading, content_text, module_hash, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                ("ck-1", "moodle:vns.lpnu.ua:42", 202, 1, "c1", 55, "Intro", "Big-O notation basics", "h1",),
            )
            conn.execute(
                """
                INSERT INTO module_chunks (
                    chunk_key, owner_id, course_id, topic_index, chunk_id, module_id, modname, heading, content_text, module_hash, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                """,
                ("ck-ucu-1", "google:sub-admin-1", 101, 1, "c2", 77, "resource", "UCU Slides", "Vector spaces definition", "h2"),
            )

        _, cookies = _make_platform_cookie("boss@ucu.edu.ua", google_sub="sub-admin-1", fullname="Admin Boss")
        client = TestClient(app)

        ov = client.get("/api/admin/overview", cookies=cookies)
        assert ov.status_code == 200
        body = ov.json()
        assert body["counts"]["users"] == 2
        assert body["counts"]["courses"] == 2
        assert body["counts"]["materials"] == 1
        assert body["ai"]["server_gemini_key_configured"] is True
        assert "super-secret-studio-key-123456" not in ov.text

        users = client.get("/api/admin/users?q=lpnu", cookies=cookies)
        assert users.status_code == 200
        lpnu_users = users.json()["users"]
        assert len(lpnu_users) == 1
        assert lpnu_users[0]["auth_type"] == "Moodle"
        assert "LPNU (vns.lpnu.ua)" in lpnu_users[0]["institutions"]

        materials = client.get("/api/admin/materials?q=lecture1", cookies=cookies)
        assert materials.status_code == 200
        mats = materials.json()["materials"]
        assert len(mats) == 1
        assert mats[0]["filename"] == "lecture1.pdf"
        assert mats[0]["chunks_count"] == 1

        chunks = client.get("/api/admin/materials/stg-1/chunks", cookies=cookies)
        assert chunks.status_code == 200
        assert chunks.json()["chunks"][0]["content_text"] == "Big-O notation basics"

        ucu_mats = client.get("/api/admin/materials?q=UCU", cookies=cookies)
        assert ucu_mats.status_code == 200
        ucu_list = ucu_mats.json()["materials"]
        assert len(ucu_list) == 1
        assert ucu_list[0]["staging_id"].startswith("chunk:")
        ucu_chunks = client.get(f"/api/admin/materials/{ucu_list[0]['staging_id']}/chunks", cookies=cookies)
        assert ucu_chunks.status_code == 200
        assert ucu_chunks.json()["chunks"][0]["content_text"] == "Vector spaces definition"

        courses = client.get("/api/admin/courses", cookies=cookies)
        assert courses.status_code == 200
        assert any(c["title"] == "Linear Algebra" for c in courses.json()["courses"])

        cleared = client.post("/api/admin/actions/clear-cache", cookies=cookies)
        assert cleared.status_code == 200
        assert cleared.json()["status"] == "ok"
    finally:
        get_settings.cache_clear()


def test_admin_multi_email_list_and_auth_status_is_admin(monkeypatch, tmp_path):
    db_file = tmp_path / "admin_multi_test.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv(
        "ADMIN_EMAILS",
        "shkunda.pn@ucu.edu.ua, y.melnyk.pn@ucu.edu.ua, kastranets.pn@ucu.edu.ua",
    )
    get_settings.cache_clear()
    store = WorkspaceStore(db_path=str(db_file))
    monkeypatch.setattr("app.routers.admin.get_workspace_store", lambda: store)
    monkeypatch.setattr("app.routers.auth.get_workspace_store", lambda: store)
    try:
        client = TestClient(app)
        assert client.get("/api/auth/status").json()["is_admin"] is False

        for idx, admin_email in enumerate(
            ("shkunda.pn@ucu.edu.ua", "Y.Melnyk.PN@ucu.edu.ua", "kastranets.pn@ucu.edu.ua")
        ):
            _, admin_cookies = _make_platform_cookie(admin_email, google_sub=f"sub-adm-{idx}")
            st = client.get("/api/auth/status", cookies=admin_cookies)
            assert st.status_code == 200
            assert st.json()["is_admin"] is True
            ov = client.get("/api/admin/overview", cookies=admin_cookies)
            assert ov.status_code == 200

        _, student_cookies = _make_platform_cookie("student@ucu.edu.ua", google_sub="sub-stu-1")
        st_stu = client.get("/api/auth/status", cookies=student_cookies)
        assert st_stu.status_code == 200
        assert st_stu.json()["is_admin"] is False
        assert client.get("/api/admin/overview", cookies=student_cookies).status_code == 403
    finally:
        get_settings.cache_clear()


def test_admin_google_oauth_next_allowlist(monkeypatch):
    import httpx
    from urllib.parse import parse_qs, urlparse

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-csec")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://testserver/api/auth/google/callback")
    get_settings.cache_clear()
    try:
        client = TestClient(app)

        # Allowlisted /hustle/admin.html redirects back to /hustle/admin.html after Google callback
        login_res = client.get("/api/auth/google/login?redirect=false&next=/hustle/admin.html")
        assert login_res.status_code == 200
        state_val = parse_qs(urlparse(login_res.json()["auth_url"]).query)["state"][0]

        def fake_google(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "oauth2.googleapis.com/token" in url:
                return httpx.Response(200, json={"access_token": "tok"})
            if "openidconnect.googleapis.com/v1/userinfo" in url:
                return httpx.Response(200, json={"sub": "sub-y", "email": "y.melnyk.pn@ucu.edu.ua", "name": "Yurii"})
            return httpx.Response(404)

        real_async = httpx.AsyncClient
        monkeypatch.setattr("app.routers.auth.httpx.AsyncClient", lambda **kw: real_async(transport=httpx.MockTransport(fake_google)))
        cb = client.get(f"/api/auth/google/callback?code=c1&state={state_val}", follow_redirects=False)
        assert cb.status_code == 302
        assert cb.headers["location"] == "/hustle/admin.html"

        # Untrusted external ?next= must NOT be honored
        bad_login = client.get("/api/auth/google/login?redirect=false&next=https://evil.example/phish")
        assert bad_login.status_code == 200
        bad_state = parse_qs(urlparse(bad_login.json()["auth_url"]).query)["state"][0]
        bad_cb = client.get(f"/api/auth/google/callback?code=c2&state={bad_state}", follow_redirects=False)
        assert bad_cb.status_code == 302
        assert bad_cb.headers["location"] == "/"
    finally:
        get_settings.cache_clear()
