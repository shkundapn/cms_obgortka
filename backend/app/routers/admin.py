import base64
from dataclasses import dataclass
import html
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
import httpx
from pydantic import BaseModel
import secrets
from urllib.parse import urlencode

from app.config import get_settings, Settings
from app.core.exceptions import UnauthorizedError
from app.core.security import (
    AdminIdentity,
    create_session_jwt,
    decode_session_jwt,
    extract_admin_identity,
    is_identity_admin,
    parse_admin_csv,
)
from app.routers.system import check_moodle_health
from app.services.academic_cache import get_academic_cache
from app.services.gdrive_mirror import DRIVE_API_FILES, DRIVE_SCOPE, get_gdrive_mirror
from app.services.workspace_store import get_workspace_store

router = APIRouter(prefix="/api/admin", tags=["Admin"])

_PROCESS_STARTED_AT = time.time()


async def require_admin(request: Request) -> AdminIdentity:
    settings = get_settings()
    identity = extract_admin_identity(request, settings)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Потрібна авторизація для доступу до адмін-панелі.",
        )

    allowed_emails = parse_admin_csv(settings.ADMIN_EMAILS, lower=True)
    allowed_owners = parse_admin_csv(settings.ADMIN_OWNER_IDS, lower=False)
    if not allowed_emails and not allowed_owners:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Адмін-доступ не налаштований на сервері (ADMIN_EMAILS / ADMIN_OWNER_IDS порожні).",
                "email": identity.email,
                "owner_id": identity.owner_id,
            },
        )

    if not is_identity_admin(identity, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Недостатньо прав адміністратора.",
                "email": identity.email,
                "owner_id": identity.owner_id,
            },
        )
    return identity


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
    )


def _safe_table_count(conn: sqlite3.Connection, table_name: str) -> int:
    if not _table_exists(conn, table_name):
        return 0
    return int(conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0])


def _staging_stats(staging_dir: str) -> Dict[str, int]:
    root = Path(staging_dir)
    if not root.exists():
        return {"files": 0, "bytes": 0}
    files = 0
    total_bytes = 0
    for path in root.rglob("*"):
        if path.is_file():
            files += 1
            try:
                total_bytes += path.stat().st_size
            except OSError:
                pass
    return {"files": files, "bytes": total_bytes}


def _collect_all_owner_ids(conn: sqlite3.Connection) -> List[str]:
    owners: set[str] = set()
    for tbl in (
        "platform_users",
        "workspace_courses",
        "learning_provider_settings",
        "temp_staging",
        "oral_defense_sessions",
    ):
        if _table_exists(conn, tbl):
            for (oid,) in conn.execute(f"SELECT DISTINCT owner_id FROM {tbl} WHERE owner_id IS NOT NULL").fetchall():
                if oid:
                    owners.add(str(oid))
    return sorted(owners)


def _auth_type_for_owner(owner_id: str) -> str:
    if owner_id.startswith("google:"):
        return "Google"
    if owner_id.startswith("moodle:"):
        return "Moodle"
    return "Гість"


def _format_institution(authority: Optional[str], moodle_url: Optional[str], owner_id: str = "") -> str:
    auth = (authority or "").strip().upper()
    host = ""
    if moodle_url:
        parsed = urlparse(moodle_url.strip())
        host = (parsed.netloc or parsed.path or "").split("/")[0].lower()
    if not host and owner_id.startswith("moodle:"):
        parts = owner_id.split(":")
        if len(parts) >= 2:
            host = parts[1].lower()
    if auth and host:
        return f"{auth} ({host})"
    return auth or host or "—"


@router.get("/overview")
async def get_admin_overview(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    settings = get_settings()
    store = get_workspace_store()
    db_path = Path(store.db_path)
    db_size_bytes = db_path.stat().st_size if db_path.exists() else 0
    staging = _staging_stats(settings.TEMP_STORAGE_DIR)

    has_vertex = bool((settings.VERTEX_AI_PROJECT or "").strip())
    has_studio = bool((settings.GEMINI_API_KEY or "").strip())
    if has_vertex and has_studio:
        ai_mode = "vertex+studio_fallback"
    elif has_vertex:
        ai_mode = "vertex"
    elif has_studio:
        ai_mode = "studio"
    else:
        ai_mode = "unconfigured"

    institutions: List[Dict[str, Any]] = []
    with sqlite3.connect(store.db_path) as conn:
        all_owners = _collect_all_owner_ids(conn)
        counts = {
            "users": len(all_owners),
            "google_users": _safe_table_count(conn, "platform_users"),
            "personal_ai_keys": _safe_table_count(conn, "learning_provider_settings"),
            "courses": _safe_table_count(conn, "workspace_courses"),
            "topics": _safe_table_count(conn, "topic_snapshots"),
            "topic_mixes": _safe_table_count(conn, "topic_mixes"),
            "materials": _safe_table_count(conn, "temp_staging"),
            "chunks": _safe_table_count(conn, "module_chunks"),
            "cached_assignments": _safe_table_count(conn, "cached_assignments"),
            "oral_defense_sessions": _safe_table_count(conn, "oral_defense_sessions"),
        }
        if _table_exists(conn, "workspace_courses"):
            rows = conn.execute(
                """
                SELECT authority, moodle_url, COUNT(*) AS courses_cnt, COUNT(DISTINCT owner_id) AS users_cnt
                FROM workspace_courses
                GROUP BY authority, moodle_url
                ORDER BY courses_cnt DESC
                """
            ).fetchall()
            for auth, murl, c_cnt, u_cnt in rows:
                institutions.append(
                    {
                        "label": _format_institution(auth, murl),
                        "authority": auth,
                        "moodle_url": murl,
                        "courses": int(c_cnt),
                        "users": int(u_cnt),
                    }
                )

    return {
        "admin": {
            "owner_id": admin.owner_id,
            "email": admin.email,
            "fullname": admin.fullname,
        },
        "system": {
            "uptime_seconds": int(max(0, time.time() - _PROCESS_STARTED_AT)),
            "moodle_base_url": settings.clean_moodle_url,
            "moodle_mock_mode": bool(settings.MOODLE_MOCK_MODE),
            "db_size_bytes": db_size_bytes,
            "staging_files_count": staging["files"],
            "staging_bytes": staging["bytes"],
        },
        "ai": {
            "mode": ai_mode,
            "gemini_model": settings.GEMINI_MODEL,
            "gemini_fast_model": settings.GEMINI_FAST_MODEL,
            "vertex_project": (settings.VERTEX_AI_PROJECT or "").strip() or None,
            "vertex_location": settings.VERTEX_AI_LOCATION,
            "server_gemini_key_configured": has_studio,
        },
        "counts": counts,
        "institutions": institutions,
    }


@router.get("/users")
async def list_admin_users(
    limit: int = 200,
    q: str = "",
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    bounded_limit = max(1, min(limit, 500))
    needle = q.strip().lower()

    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        all_owners = _collect_all_owner_ids(conn)

        platform_map: Dict[str, sqlite3.Row] = {}
        if _table_exists(conn, "platform_users"):
            for r in conn.execute("SELECT * FROM platform_users").fetchall():
                platform_map[str(r["owner_id"])] = r

        provider_map: Dict[str, str] = {}
        if _table_exists(conn, "learning_provider_settings"):
            for r in conn.execute("SELECT owner_id, model FROM learning_provider_settings").fetchall():
                provider_map[str(r["owner_id"])] = str(r["model"] or "")

        courses_map: Dict[str, Dict[str, Any]] = {}
        if _table_exists(conn, "workspace_courses"):
            for r in conn.execute(
                """
                SELECT owner_id, authority, moodle_url, COUNT(*) AS cnt, MAX(updated_at) AS last_upd
                FROM workspace_courses
                GROUP BY owner_id, authority, moodle_url
                """
            ).fetchall():
                oid = str(r["owner_id"])
                entry = courses_map.setdefault(oid, {"count": 0, "institutions": [], "last_upd": ""})
                entry["count"] += int(r["cnt"] or 0)
                inst = _format_institution(r["authority"], r["moodle_url"], oid)
                if inst != "—" and inst not in entry["institutions"]:
                    entry["institutions"].append(inst)
                if (r["last_upd"] or "") > entry["last_upd"]:
                    entry["last_upd"] = r["last_upd"] or ""

        materials_map: Dict[str, Dict[str, Any]] = {}
        if _table_exists(conn, "temp_staging"):
            for r in conn.execute(
                "SELECT owner_id, COUNT(*) AS cnt, MAX(created_at) AS last_at FROM temp_staging GROUP BY owner_id"
            ).fetchall():
                materials_map[str(r["owner_id"])] = {
                    "count": int(r["cnt"] or 0),
                    "last_at": r["last_at"] or "",
                }

    users: List[Dict[str, Any]] = []
    for owner_id in all_owners:
        pu = platform_map.get(owner_id)
        cinfo = courses_map.get(owner_id, {"count": 0, "institutions": [], "last_upd": ""})
        minfo = materials_map.get(owner_id, {"count": 0, "last_at": ""})

        institutions = list(cinfo["institutions"])
        linked_url = pu["linked_moodle_url"] if pu else None
        if not institutions:
            fallback_inst = _format_institution(None, linked_url, owner_id)
            if fallback_inst != "—":
                institutions.append(fallback_inst)

        email = pu["email"] if pu else ""
        fullname = pu["fullname"] if pu else ""
        moodle_username = pu["linked_moodle_username"] if pu else ""
        last_activity = max(
            [
                (pu["last_paired_at"] or pu["updated_at"] or pu["created_at"]) if pu else "",
                cinfo["last_upd"],
                minfo["last_at"],
            ]
        )

        item = {
            "owner_id": owner_id,
            "auth_type": _auth_type_for_owner(owner_id),
            "email": email,
            "fullname": fullname,
            "moodle_username": moodle_username,
            "moodle_url": linked_url,
            "institutions": institutions,
            "course_count": cinfo["count"],
            "materials_count": minfo["count"],
            "has_personal_ai_key": owner_id in provider_map,
            "personal_ai_model": provider_map.get(owner_id),
            "last_paired_at": last_activity or None,
            "created_at": pu["created_at"] if pu else None,
        }

        if needle:
            haystack = " ".join(
                [
                    owner_id,
                    email or "",
                    fullname or "",
                    moodle_username or "",
                    " ".join(institutions),
                    item["auth_type"],
                ]
            ).lower()
            if needle not in haystack:
                continue

        users.append(item)

    users.sort(key=lambda u: u.get("last_paired_at") or "", reverse=True)
    return {"users": users[:bounded_limit], "total": len(users)}


@router.get("/courses")
async def list_admin_courses(
    limit: int = 200,
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    bounded_limit = max(1, min(limit, 1000))
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT
                c.course_id,
                c.owner_id,
                c.authority,
                c.moodle_url,
                c.shortname,
                c.title,
                c.source_type,
                c.updated_at,
                u.email AS owner_email,
                u.fullname AS owner_name,
                (SELECT COUNT(*) FROM topic_snapshots t WHERE t.course_id = c.course_id AND t.owner_id = c.owner_id) AS topic_count,
                (SELECT COUNT(*) FROM temp_staging s WHERE s.course_id = c.course_id AND s.owner_id = c.owner_id) AS materials_count,
                (SELECT COUNT(*) FROM module_chunks m WHERE m.course_id = c.course_id AND m.owner_id = c.owner_id) AS chunks_count
            FROM workspace_courses c
            LEFT JOIN platform_users u ON u.owner_id = c.owner_id
            ORDER BY c.updated_at DESC
            LIMIT ?
            """,
            (bounded_limit,),
        ).fetchall()

    return {
        "courses": [
            {
                "course_id": int(r["course_id"]),
                "owner_id": r["owner_id"],
                "owner_label": r["owner_name"] or r["owner_email"] or r["owner_id"],
                "institution": _format_institution(r["authority"], r["moodle_url"], r["owner_id"]),
                "shortname": html.unescape(r["shortname"] or ""),
                "title": html.unescape(r["title"] or ""),
                "source_type": r["source_type"],
                "topic_count": int(r["topic_count"] or 0),
                "materials_count": int(r["materials_count"] or 0),
                "chunks_count": int(r["chunks_count"] or 0),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    }


def _encode_chunk_ref(owner_id: str, course_id: int, module_id: int, modname: str) -> str:
    raw = json.dumps([owner_id, course_id, module_id, modname], ensure_ascii=False).encode("utf-8")
    return "chunk:" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_chunk_ref(ref: str) -> Optional[tuple[str, int, int, str]]:
    if not ref.startswith("chunk:"):
        return None
    b64 = ref[6:]
    b64 += "=" * (-len(b64) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if isinstance(data, list) and len(data) == 4:
            return str(data[0]), int(data[1]), int(data[2]), str(data[3])
    except Exception:
        return None
    return None


@router.get("/materials")
async def list_admin_materials(
    limit: int = 1000,
    q: str = "",
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    bounded_limit = max(1, min(limit, 2000))
    needle = q.strip().lower()

    materials: List[Dict[str, Any]] = []
    covered_modules: set[tuple[str, int, int]] = set()

    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        if _table_exists(conn, "temp_staging"):
            rows = conn.execute(
                """
                SELECT
                    s.staging_id,
                    s.owner_id,
                    s.course_id,
                    s.module_id,
                    s.filename,
                    s.content_type,
                    s.size_bytes,
                    s.safety_status,
                    s.status,
                    s.created_at,
                    s.purged_at,
                    c.title AS course_title,
                    c.authority,
                    c.moodle_url,
                    u.email AS owner_email,
                    u.fullname AS owner_name,
                    (SELECT COUNT(*) FROM module_chunks m
                     WHERE m.owner_id = s.owner_id AND m.course_id = s.course_id AND m.module_id = s.module_id) AS chunks_count
                FROM temp_staging s
                LEFT JOIN workspace_courses c ON c.owner_id = s.owner_id AND c.course_id = s.course_id
                LEFT JOIN platform_users u ON u.owner_id = s.owner_id
                ORDER BY s.created_at DESC
                """
            ).fetchall()
            for r in rows:
                mod_id = int(r["module_id"] or 0)
                if mod_id > 0:
                    covered_modules.add((str(r["owner_id"]), int(r["course_id"]), mod_id))
                materials.append(
                    {
                        "staging_id": r["staging_id"],
                        "owner_id": r["owner_id"],
                        "owner_label": r["owner_name"] or r["owner_email"] or r["owner_id"],
                        "course_id": int(r["course_id"]),
                        "course_title": r["course_title"] or f"Course #{r['course_id']}",
                        "institution": _format_institution(r["authority"], r["moodle_url"], r["owner_id"]),
                        "module_id": mod_id,
                        "filename": r["filename"],
                        "content_type": r["content_type"],
                        "size_bytes": int(r["size_bytes"] or 0),
                        "safety_status": r["safety_status"],
                        "status": r["status"],
                        "purged": bool(r["purged_at"]),
                        "chunks_count": int(r["chunks_count"] or 0),
                        "created_at": r["created_at"],
                    }
                )

        if _table_exists(conn, "module_chunks"):
            chunk_rows = conn.execute(
                """
                SELECT
                    m.owner_id,
                    m.course_id,
                    m.module_id,
                    m.modname,
                    MIN(m.heading) AS heading,
                    SUM(LENGTH(m.content_text)) AS text_bytes,
                    COUNT(*) AS chunks_count,
                    MAX(m.updated_at) AS updated_at,
                    MAX(m.safety_status) AS safety_status,
                    c.title AS course_title,
                    c.authority,
                    c.moodle_url,
                    u.email AS owner_email,
                    u.fullname AS owner_name
                FROM module_chunks m
                LEFT JOIN workspace_courses c ON c.owner_id = m.owner_id AND c.course_id = m.course_id
                LEFT JOIN platform_users u ON u.owner_id = m.owner_id
                GROUP BY m.owner_id, m.course_id, m.module_id, m.modname
                ORDER BY MAX(m.updated_at) DESC
                """
            ).fetchall()
            for r in chunk_rows:
                key = (str(r["owner_id"]), int(r["course_id"]), int(r["module_id"] or 0))
                if key[2] > 0 and key in covered_modules:
                    continue
                materials.append(
                    {
                        "staging_id": _encode_chunk_ref(key[0], key[1], key[2], str(r["modname"] or "resource")),
                        "owner_id": r["owner_id"],
                        "owner_label": r["owner_name"] or r["owner_email"] or r["owner_id"],
                        "course_id": key[1],
                        "course_title": r["course_title"] or f"Course #{key[1]}",
                        "institution": _format_institution(r["authority"], r["moodle_url"], r["owner_id"]),
                        "module_id": key[2],
                        "filename": r["heading"] or f"{r['modname']} #{key[2]}",
                        "content_type": f"moodle/{r['modname'] or 'resource'}",
                        "size_bytes": int(r["text_bytes"] or 0),
                        "safety_status": r["safety_status"] or "safe_material",
                        "status": "parsed_module",
                        "purged": True,
                        "chunks_count": int(r["chunks_count"] or 0),
                        "created_at": r["updated_at"],
                    }
                )

    if needle:
        materials = [
            m
            for m in materials
            if needle
            in " ".join(
                [
                    m["filename"] or "",
                    m["course_title"] or "",
                    m["owner_label"] or "",
                    m["owner_id"] or "",
                    m["institution"] or "",
                    m["content_type"] or "",
                ]
            ).lower()
        ]

    materials.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    materials = materials[:bounded_limit]
    return {"materials": materials, "total": len(materials)}


@router.get("/materials/{staging_id}/chunks")
async def get_material_chunks(
    staging_id: str,
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    chunk_ref = _decode_chunk_ref(staging_id)
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        if chunk_ref is not None:
            owner_id, course_id, module_id, modname = chunk_ref
            chunks = conn.execute(
                """
                SELECT chunk_id, heading, modname, content_text, safety_status, updated_at
                FROM module_chunks
                WHERE owner_id = ? AND course_id = ? AND module_id = ? AND modname = ?
                ORDER BY order_index ASC
                LIMIT 100
                """,
                (owner_id, course_id, module_id, modname),
            ).fetchall()
            if not chunks:
                raise HTTPException(status_code=404, detail="Матеріал не знайдено.")
            total_bytes = sum(len((c["content_text"] or "").encode("utf-8")) for c in chunks)
            return {
                "staging_id": staging_id,
                "filename": chunks[0]["heading"] or f"{modname} #{module_id}",
                "content_type": f"moodle/{modname}",
                "size_bytes": total_bytes,
                "chunks": [
                    {
                        "chunk_id": c["chunk_id"],
                        "heading": c["heading"],
                        "modname": c["modname"],
                        "content_text": c["content_text"],
                        "safety_status": c["safety_status"],
                        "updated_at": c["updated_at"],
                    }
                    for c in chunks
                ],
            }

        item = conn.execute(
            "SELECT staging_id, owner_id, course_id, module_id, filename, content_type, size_bytes FROM temp_staging WHERE staging_id = ?",
            (staging_id,),
        ).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="Матеріал не знайдено.")
        chunks = conn.execute(
            """
            SELECT chunk_id, heading, modname, content_text, safety_status, updated_at
            FROM module_chunks
            WHERE owner_id = ? AND course_id = ? AND module_id = ?
            ORDER BY order_index ASC
            LIMIT 100
            """,
            (item["owner_id"], item["course_id"], item["module_id"]),
        ).fetchall()

    return {
        "staging_id": item["staging_id"],
        "filename": item["filename"],
        "content_type": item["content_type"],
        "size_bytes": int(item["size_bytes"] or 0),
        "chunks": [
            {
                "chunk_id": c["chunk_id"],
                "heading": c["heading"],
                "modname": c["modname"],
                "content_text": c["content_text"],
                "safety_status": c["safety_status"],
                "updated_at": c["updated_at"],
            }
            for c in chunks
        ],
    }


@router.post("/actions/test-moodle")
async def admin_test_moodle(admin: AdminIdentity = Depends(require_admin)):
    return await check_moodle_health()


@router.post("/actions/clear-cache")
async def admin_clear_cache(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    cache = get_academic_cache()
    if hasattr(cache, "clear_all"):
        cache.clear_all()
    return {"status": "ok"}


class DriveConfigUpdateRequest(BaseModel):
    root_folder_id: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    refresh_token: Optional[str] = None
    verify: bool = True


@router.get("/drive/status")
async def admin_drive_status(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    store = get_workspace_store()
    return get_gdrive_mirror(store.db_path).get_status()


@router.post("/drive/config")
async def admin_drive_save_config(
    req: DriveConfigUpdateRequest,
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    mirror = get_gdrive_mirror(store.db_path)
    mirror.save_runtime_auth(
        root_folder_id=req.root_folder_id,
        client_id=req.client_id,
        client_secret=req.client_secret,
        refresh_token=req.refresh_token,
    )
    cfg = mirror.get_runtime_config()
    folder_name = None
    if req.verify and cfg.is_ready:
        async with httpx.AsyncClient(timeout=20.0) as http:
            token = await mirror._get_access_token(http, cfg)
            meta_res = await http.get(
                f"{DRIVE_API_FILES}/{cfg.root_folder_id}",
                params={"fields": "id,name", "supportsAllDrives": "true"},
                headers={"Authorization": f"Bearer {token}"},
            )
            if meta_res.status_code != 200:
                raise HTTPException(
                    status_code=400,
                    detail=f"Помилка доступу до папки Google Drive ({meta_res.status_code}): {meta_res.text[:200]}",
                )
            folder_name = meta_res.json().get("name")
    return {"status": "ok", "folder_name": folder_name, "drive": mirror.get_status()}


@router.get("/drive/oauth-start")
async def admin_drive_oauth_start(
    redirect: bool = Query(default=True),
    admin: AdminIdentity = Depends(require_admin),
):
    settings = get_settings()
    store = get_workspace_store()
    mirror = get_gdrive_mirror(store.db_path)
    cfg = mirror.get_runtime_config()
    if not cfg.client_id or not cfg.client_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Спочатку задай GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET (або GOOGLE_CLIENT_ID).",
        )

    nonce = secrets.token_urlsafe(24)
    state_jwt = create_session_jwt(
        {
            "token_type": "admin_drive_oauth",
            "oauth_state": nonce,
            "owner_id": admin.owner_id,
        },
        settings,
    )
    callback_uri = f"{settings.HUSTLE_PUBLIC_ORIGIN.rstrip('/')}/api/admin/drive/callback"
    params = urlencode(
        {
            "client_id": cfg.client_id,
            "redirect_uri": callback_uri,
            "response_type": "code",
            "scope": f"{DRIVE_SCOPE} openid email",
            "state": nonce,
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"

    if not redirect:
        res_obj: JSONResponse | RedirectResponse = JSONResponse({"auth_url": auth_url, "callback_url": callback_uri})
    else:
        res_obj = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)

    res_obj.set_cookie(
        key="admin_drive_oauth_state",
        value=state_jwt,
        max_age=600,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return res_obj


@router.get("/drive/callback")
async def admin_drive_oauth_callback(
    request: Request,
    code: str = Query(...),
    state: str = Query(...),
    admin: AdminIdentity = Depends(require_admin),
):
    settings = get_settings()
    state_cookie = request.cookies.get("admin_drive_oauth_state", "")
    try:
        decoded = decode_session_jwt(state_cookie, settings)
    except UnauthorizedError:
        raise HTTPException(status_code=400, detail="Missing or expired admin Drive OAuth state cookie.")

    expected_state = decoded.get("oauth_state")
    if (
        decoded.get("token_type") != "admin_drive_oauth"
        or decoded.get("owner_id") != admin.owner_id
        or not isinstance(expected_state, str)
        or not expected_state
        or not secrets.compare_digest(expected_state, state)
    ):
        raise HTTPException(status_code=400, detail="Invalid admin Drive OAuth state.")

    store = get_workspace_store()
    mirror = get_gdrive_mirror(store.db_path)
    cfg = mirror.get_runtime_config()
    callback_uri = f"{settings.HUSTLE_PUBLIC_ORIGIN.rstrip('/')}/api/admin/drive/callback"

    async with httpx.AsyncClient(timeout=20.0) as http:
        tok_res = await http.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cfg.client_id,
                "client_secret": cfg.client_secret,
                "redirect_uri": callback_uri,
                "grant_type": "authorization_code",
            },
        )
        if tok_res.status_code != 200:
            raise HTTPException(status_code=401, detail=f"Google Drive token exchange failed: {tok_res.text[:250]}")
        tok_json = tok_res.json()
        access_token = str(tok_json.get("access_token") or "")
        refresh_token = str(tok_json.get("refresh_token") or "") or cfg.refresh_token
        if not access_token or not refresh_token:
            raise HTTPException(
                status_code=400,
                detail="Google did not return a refresh_token. Revoke previous app grant and try again.",
            )

        info_res = await http.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        email = str((info_res.json() if info_res.status_code == 200 else {}).get("email") or "").strip()

        if cfg.root_folder_id:
            chk = await http.get(
                f"{DRIVE_API_FILES}/{cfg.root_folder_id}",
                params={"fields": "id,name", "supportsAllDrives": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if chk.status_code != 200:
                raise HTTPException(
                    status_code=400,
                    detail=f"Обраний акаунт ({email or 'Google'}) не має доступу до папки {cfg.root_folder_id} ({chk.status_code}).",
                )

    mirror.save_runtime_auth(
        client_id=cfg.client_id,
        client_secret=cfg.client_secret,
        refresh_token=refresh_token,
        root_folder_id=cfg.root_folder_id,
        connected_email=email,
    )
    redir = RedirectResponse(url="/hustle/admin.html?drive=connected", status_code=status.HTTP_302_FOUND)
    redir.delete_cookie("admin_drive_oauth_state", path="/")
    return redir


@router.post("/drive/backfill")
async def admin_drive_backfill(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    store = get_workspace_store()
    mirror = get_gdrive_mirror(store.db_path)
    counts = mirror.enqueue_backfill_all()
    return {"status": "ok", "queued": counts, "drive": mirror.get_status()}


@router.post("/drive/retry-failed")
async def admin_drive_retry_failed(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    store = get_workspace_store()
    mirror = get_gdrive_mirror(store.db_path)
    retried = mirror.retry_failed()
    return {"status": "ok", "retried": retried, "drive": mirror.get_status()}
