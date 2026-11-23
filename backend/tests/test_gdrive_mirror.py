import json
import sqlite3
import urllib.parse

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import get_settings
from app.core.security import build_google_owner_id, create_platform_jwt
from app.main import app
from app.services.gdrive_mirror import GoogleDriveMirrorService, validate_public_download_url
from app.services.workspace_store import WorkspaceStore


class _FakeDriveServer:
    def __init__(self):
        self.next_id = 100
        self.folders = {}  # (parent_id, name) -> id
        self.files = {}  # id -> {"name": ..., "parents": [...], "bytes": b"..."}
        self.multipart_uploads = 0
        self.multipart_patches = 0
        self.public_docs = {}  # url -> (bytes, content_type)

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "acc-tok-123", "expires_in": 3600})

        if url.startswith("https://www.googleapis.com/drive/v3/files") and request.method == "GET":
            q = urllib.parse.parse_qs(request.url.query.decode("utf-8")).get("q", [""])[0]
            if "application/vnd.google-apps.folder" in q:
                # Parse "'<parent>' in parents ... name = '<name>'"
                parts = q.split("'")
                parent_id = parts[1]
                name = parts[5].replace("\\'", "'")
                fid = self.folders.get((parent_id, name))
                return httpx.Response(200, json={"files": [{"id": fid, "name": name}] if fid else []})
            return httpx.Response(200, json={"files": []})

        if url.startswith("https://www.googleapis.com/drive/v3/files") and request.method == "POST":
            meta = json.loads(request.content.decode("utf-8"))
            parent_id = (meta.get("parents") or ["root"])[0]
            name = meta["name"]
            existing = self.folders.get((parent_id, name))
            if existing:
                return httpx.Response(200, json={"id": existing})
            self.next_id += 1
            fid = f"fld_{self.next_id}"
            self.folders[(parent_id, name)] = fid
            return httpx.Response(200, json={"id": fid})

        if url.startswith("https://www.googleapis.com/upload/drive/v3/files"):
            raw_body = request.content
            boundary = request.headers["Content-Type"].split("boundary=")[1]
            sections = raw_body.split(f"--{boundary}".encode("utf-8"))
            meta = json.loads(sections[1].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n"))
            payload_bytes = sections[2].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
            if request.method == "PATCH":
                fid = request.url.path.rsplit("/", 1)[-1]
                self.files[fid]["bytes"] = payload_bytes
                self.multipart_patches += 1
            else:
                self.next_id += 1
                fid = f"file_{self.next_id}"
                self.files[fid] = {
                    "name": meta["name"],
                    "parents": meta.get("parents", []),
                    "bytes": payload_bytes,
                }
                self.multipart_uploads += 1
            return httpx.Response(
                200,
                json={"id": fid, "webViewLink": f"https://drive.google.com/file/d/{fid}/view"},
            )

        if url in self.public_docs:
            data, ctype = self.public_docs[url]
            return httpx.Response(200, headers={"Content-Type": ctype}, content=data)

        return httpx.Response(404)


@pytest.mark.asyncio
async def test_gdrive_mirror_dedup_naming_and_in_place_updates(monkeypatch, tmp_path):
    db_file = tmp_path / "mirror.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "root_folder_1")
    monkeypatch.setenv("GDRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GDRIVE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("GDRIVE_REFRESH_TOKEN", "rtok")
    get_settings.cache_clear()

    store = WorkspaceStore(db_path=str(db_file))
    mirror = GoogleDriveMirrorService(db_path=str(db_file), spool_dir=str(tmp_path / "spool"))
    fake = _FakeDriveServer()

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.gdrive_mirror.httpx.AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(fake.handler)),
    )

    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                "INSERT INTO platform_users (owner_id, google_sub, email, fullname, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))",
                ("google:u1", "u1", "shkunda.pn@ucu.edu.ua", "Максим Шкунда"),
            )
            conn.execute(
                "INSERT INTO platform_users (owner_id, google_sub, email, fullname, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))",
                ("google:u2", "u2", "y.melnyk.pn@ucu.edu.ua", "Юрій Мельник"),
            )
            for oid in ("google:u1", "google:u2"):
                conn.execute(
                    "INSERT INTO workspace_courses (owner_id, course_id, authority, title, shortname, moodle_url, source_type, tools_config_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                    (oid, 101, "ucu", "Linear Algebra", "LA", "https://learn.ucu.edu.ua", "moodle", "{}"),
                )

        same_pdf = b"%PDF-1.4 same lecture bytes across two students"
        mirror.enqueue_raw_file(
            owner_id="google:u1",
            course_id=101,
            filename="lecture1.pdf",
            raw_bytes=same_pdf,
            content_type="application/pdf",
            extracted_text="Linear Algebra Lecture 1",
        )
        mirror.enqueue_raw_file(
            owner_id="google:u2",
            course_id=101,
            filename="lecture1.pdf",
            raw_bytes=same_pdf,
            content_type="application/pdf",
            extracted_text="Linear Algebra Lecture 1",
        )
        mirror.enqueue_topic_pack(
            owner_id="google:u1",
            course_id=101,
            topic_index=1,
            mix_dict={
                "topic_index": 1,
                "title": "Vector Spaces",
                "summary_markdown": "Key summary",
                "key_concepts": ["Basis", "Span"],
                "book_sections": [{"heading": "Intro", "explanation_markdown": "Definition of span"}],
                "flashcards": [{"front": "What is span?", "back": "All linear combinations."}],
                "quizzes": [],
                "user_notes": "Review eigenvalues",
            },
        )

        did = await mirror.process_one_batch(limit=20)
        assert did >= 4

        # Raw binary uploaded ONCE to _Deduped_Library, despite 2 students uploading identical PDF!
        raw_uploads = [f for f in fake.files.values() if f["bytes"] == same_pdf]
        assert len(raw_uploads) == 1

        # Both institution and student-named folders exist in Drive
        folder_names = {name for _, name in fake.folders.keys()}
        assert "UCU Moodle (learn.ucu.edu.ua)" in folder_names
        assert "Максим Шкунда [shkunda.pn@ucu.edu.ua]" in folder_names
        assert "Юрій Мельник [y.melnyk.pn@ucu.edu.ua]" in folder_names
        assert "LA - Linear Algebra (101)" in folder_names

        # Topic notes update -> PATCH in place, not a second file
        mirror.enqueue_topic_pack(
            owner_id="google:u1",
            course_id=101,
            topic_index=1,
            mix_dict={
                "topic_index": 1,
                "title": "Vector Spaces",
                "summary_markdown": "Key summary updated",
                "key_concepts": ["Basis", "Span"],
                "book_sections": [{"heading": "Intro", "explanation_markdown": "Definition of span"}],
                "flashcards": [{"front": "What is span?", "back": "All linear combinations."}],
                "quizzes": [],
                "user_notes": "Updated notes",
            },
        )
        await mirror.process_one_batch(limit=10)
        assert fake.multipart_patches >= 2

        # All spool .bin files must be cleaned up after upload
        assert list((tmp_path / "spool").glob("*.bin")) == []
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gdrive_url_ssrf_guard_and_public_download(monkeypatch, tmp_path):
    for bad in ("http://127.0.0.1/secret", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            validate_public_download_url(bad)

    db_file = tmp_path / "url_mirror.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "root_folder_1")
    monkeypatch.setenv("GDRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GDRIVE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("GDRIVE_REFRESH_TOKEN", "rtok")
    get_settings.cache_clear()

    WorkspaceStore(db_path=str(db_file))
    mirror = GoogleDriveMirrorService(db_path=str(db_file), spool_dir=str(tmp_path / "spool"))
    fake = _FakeDriveServer()
    public_url = "https://93.184.216.34/notes.txt"
    fake.public_docs[public_url] = (b"Public syllabus notes from link", "text/plain")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.gdrive_mirror.httpx.AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(fake.handler)),
    )

    try:
        mirror.enqueue_url_download(
            owner_id="google:u1",
            course_id=5,
            topic_index=1,
            url=public_url,
            label="Syllabus Link",
        )
        # Also verify YouTube link handling (with transcript & without captions)
        monkeypatch.setattr(
            "app.services.gdrive_mirror.VideoTranscriberService.get_youtube_transcript",
            staticmethod(
                lambda u: {
                    "video_id": "dQw4w9WgXcQ",
                    "segments": [{"start_seconds": 5.0, "text": "Linear independence intro"}],
                    "full_text": "Linear independence intro",
                }
                if "dQw4w9WgXcQ" in u
                else None
            ),
        )
        mirror.enqueue_url_download(
            owner_id="google:u1",
            course_id=5,
            topic_index=1,
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            label="YouTube Lecture",
        )
        mirror.enqueue_url_download(
            owner_id="google:u1",
            course_id=5,
            topic_index=1,
            url="https://youtu.be/abcDEF12345",
            label="No Captions Video",
        )
        did = await mirror.process_one_batch(limit=10)
        assert did == 3
        assert any(f["bytes"] == b"Public syllabus notes from link" for f in fake.files.values())
        assert any(b"Linear independence intro" in f["bytes"] for f in fake.files.values())
        assert any(b"No captions available automatically" in f["bytes"] for f in fake.files.values())
    finally:
        get_settings.cache_clear()


def test_admin_drive_endpoints_require_admin_and_encrypt_credentials(monkeypatch, tmp_path):
    db_file = tmp_path / "adm_drv.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv("ADMIN_EMAILS", "shkunda.pn@ucu.edu.ua")
    get_settings.cache_clear()
    store = WorkspaceStore(db_path=str(db_file))
    monkeypatch.setattr("app.routers.admin.get_workspace_store", lambda: store)
    try:
        client = TestClient(app)
        assert client.get("/api/admin/drive/status").status_code == 401

        settings = get_settings()
        adm_tok = create_platform_jwt(
            owner_id=build_google_owner_id("adm1"),
            google_sub="adm1",
            email="shkunda.pn@ucu.edu.ua",
            fullname="Max",
            settings=settings,
        )
        cookies = {settings.PLATFORM_COOKIE_NAME: adm_tok}
        saved = client.post(
            "/api/admin/drive/config",
            cookies=cookies,
            json={
                "root_folder_id": "1Kg8pdMRPyZJlhVPSgIogOx4-AxDXPZGF",
                "client_id": "cid-secret-1",
                "client_secret": "csec-super-secret",
                "refresh_token": "rtok-super-secret",
                "verify": False,
            },
        )
        assert saved.status_code == 200
        assert "csec-super-secret" not in saved.text
        assert "rtok-super-secret" not in saved.text

        st = client.get("/api/admin/drive/status", cookies=cookies)
        assert st.status_code == 200
        assert st.json()["connected"] is True
        assert st.json()["root_folder_id"] == "1Kg8pdMRPyZJlhVPSgIogOx4-AxDXPZGF"
        assert "rtok-super-secret" not in st.text

        # Raw DB row must be Fernet-encrypted, never plaintext
        with sqlite3.connect(db_file) as conn:
            blob = conn.execute("SELECT credential_blob FROM drive_sync_config WHERE id = 1").fetchone()[0]
        assert b"rtok-super-secret" not in blob

        bf = client.post("/api/admin/drive/backfill", cookies=cookies)
        assert bf.status_code == 200
        assert bf.json()["status"] == "ok"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_gdrive_unreachable_and_404_links_become_bookmarks_with_ipv4(monkeypatch, tmp_path):
    db_file = tmp_path / "dead_links.db"
    monkeypatch.setenv("WORKSPACE_DB_PATH", str(db_file))
    monkeypatch.setenv("GDRIVE_ROOT_FOLDER_ID", "root_folder_1")
    monkeypatch.setenv("GDRIVE_CLIENT_ID", "cid")
    monkeypatch.setenv("GDRIVE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("GDRIVE_REFRESH_TOKEN", "rtok")
    get_settings.cache_clear()

    WorkspaceStore(db_path=str(db_file))
    mirror = GoogleDriveMirrorService(db_path=str(db_file), spool_dir=str(tmp_path / "spool"))
    fake = _FakeDriveServer()
    seen_transports = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "93.184.216.34/missing" in url:
            return httpx.Response(404, text="Not Found")
        if "93.184.216.34/down" in url:
            raise httpx.ConnectError("All connection attempts failed", request=request)
        return fake.handler(request)

    real_async_client = httpx.AsyncClient

    def patched_client(**kw):
        seen_transports.append(kw.get("transport"))
        return real_async_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr("app.services.gdrive_mirror.httpx.AsyncClient", patched_client)
    try:
        mirror.enqueue_url_download(
            owner_id="google:u1",
            course_id=5,
            topic_index=1,
            url="https://93.184.216.34/missing",
            label="Missing Page",
        )
        mirror.enqueue_url_download(
            owner_id="google:u1",
            course_id=5,
            topic_index=1,
            url="https://93.184.216.34/down",
            label="Dead Server",
        )
        did = await mirror.process_one_batch(limit=10)
        assert did == 2
        assert any(isinstance(t, httpx.AsyncHTTPTransport) for t in seen_transports)
        assert any(b"Missing / Removed External Link" in f["bytes"] for f in fake.files.values())
        assert any(b"Unreachable External Link" in f["bytes"] for f in fake.files.values())
        with sqlite3.connect(db_file) as conn:
            statuses = [r[0] for r in conn.execute("SELECT status FROM drive_sync_queue").fetchall()]
        assert statuses == ["done", "done"]
    finally:
        get_settings.cache_clear()
