from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.config import get_settings, Settings
from app.core.security import decode_platform_jwt, decode_session_jwt
from app.routers.system import check_moodle_health
from app.services.academic_cache import get_academic_cache
from app.services.workspace_store import get_workspace_store

router = APIRouter(prefix="/api/admin", tags=["Admin"])

_PROCESS_STARTED_AT = time.time()


@dataclass(frozen=True)
class AdminIdentity:
    owner_id: str
    email: str
    fullname: str


def _parse_csv_set(raw: str, lower: bool = False) -> set[str]:
    items = [part.strip() for part in (raw or "").split(",") if part.strip()]
    return {item.lower() for item in items} if lower else set(items)


def _extract_identity(request: Request, settings: Settings) -> Optional[AdminIdentity]:
    platform_token = request.cookies.get(settings.PLATFORM_COOKIE_NAME)
    if platform_token:
        payload = decode_platform_jwt(platform_token, settings)
        if payload:
            return AdminIdentity(
                owner_id=str(payload.get("owner_id") or ""),
                email=str(payload.get("email") or ""),
                fullname=str(payload.get("fullname") or ""),
            )

    moodle_token = request.cookies.get(settings.COOKIE_NAME)
    if moodle_token:
        try:
            payload = decode_session_jwt(moodle_token, settings)
        except Exception:
            payload = None
        if payload and payload.get("user_id"):
            site_url = str(payload.get("site_url") or settings.clean_moodle_url)
            from app.core.security import build_moodle_owner_id

            return AdminIdentity(
                owner_id=build_moodle_owner_id(site_url, payload["user_id"]),
                email="",
                fullname=str(payload.get("fullname") or payload.get("username") or ""),
            )
    return None


async def require_admin(request: Request) -> AdminIdentity:
    settings = get_settings()
    identity = _extract_identity(request, settings)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Потрібна авторизація для доступу до адмін-панелі.",
        )

    allowed_emails = _parse_csv_set(settings.ADMIN_EMAILS, lower=True)
    allowed_owners = _parse_csv_set(settings.ADMIN_OWNER_IDS, lower=False)
    if not allowed_emails and not allowed_owners:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Адмін-доступ не налаштований на сервері (ADMIN_EMAILS / ADMIN_OWNER_IDS порожні).",
                "email": identity.email,
                "owner_id": identity.owner_id,
            },
        )

    email_match = bool(identity.email and identity.email.lower() in allowed_emails)
    owner_match = bool(identity.owner_id and identity.owner_id in allowed_owners)
    if not (email_match or owner_match):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Недостатньо прав адміністратора.",
                "email": identity.email,
                "owner_id": identity.owner_id,
            },
        )
    return identity


def _safe_table_count(conn: sqlite3.Connection, table_name: str) -> int:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    if not row:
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

    with sqlite3.connect(store.db_path) as conn:
        counts = {
            "users": _safe_table_count(conn, "platform_users"),
            "personal_ai_keys": _safe_table_count(conn, "learning_provider_settings"),
            "courses": _safe_table_count(conn, "workspace_courses"),
            "topics": _safe_table_count(conn, "topic_snapshots"),
            "topic_mixes": _safe_table_count(conn, "topic_mixes"),
            "cached_assignments": _safe_table_count(conn, "cached_assignments"),
            "oral_defense_sessions": _safe_table_count(conn, "oral_defense_sessions"),
        }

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
    }


@router.get("/users")
async def list_admin_users(
    limit: int = 100,
    q: str = "",
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    bounded_limit = max(1, min(limit, 500))
    needle = f"%{q.strip().lower()}%"

    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        has_provider_table = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_provider_settings'"
            ).fetchone()
        )
        rows = conn.execute(
            """
            SELECT
                u.owner_id,
                u.email,
                u.fullname,
                u.linked_moodle_username,
                u.linked_moodle_url,
                u.last_paired_at,
                u.created_at,
                (SELECT COUNT(*) FROM workspace_courses c WHERE c.owner_id = u.owner_id) AS course_count
            FROM platform_users u
            WHERE (? = '%%'
                OR LOWER(u.email) LIKE ?
                OR LOWER(u.fullname) LIKE ?
                OR LOWER(COALESCE(u.linked_moodle_username, '')) LIKE ?
                OR LOWER(u.owner_id) LIKE ?)
            ORDER BY COALESCE(u.last_paired_at, u.updated_at, u.created_at) DESC
            LIMIT ?
            """,
            (needle, needle, needle, needle, needle, bounded_limit),
        ).fetchall()

        provider_by_owner: Dict[str, str] = {}
        if has_provider_table:
            for prow in conn.execute("SELECT owner_id, model FROM learning_provider_settings").fetchall():
                provider_by_owner[str(prow["owner_id"])] = str(prow["model"] or "")

    users: List[Dict[str, Any]] = []
    for row in rows:
        owner_id = str(row["owner_id"])
        personal_model = provider_by_owner.get(owner_id)
        users.append(
            {
                "owner_id": owner_id,
                "email": row["email"],
                "fullname": row["fullname"],
                "moodle_username": row["linked_moodle_username"],
                "moodle_url": row["linked_moodle_url"],
                "course_count": int(row["course_count"] or 0),
                "has_personal_ai_key": owner_id in provider_by_owner,
                "personal_ai_model": personal_model,
                "last_paired_at": row["last_paired_at"],
                "created_at": row["created_at"],
            }
        )
    return {"users": users, "total": len(users)}


@router.get("/courses")
async def list_admin_courses(
    limit: int = 100,
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    bounded_limit = max(1, min(limit, 500))
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT
                c.course_id,
                c.owner_id,
                c.title,
                c.source_type,
                c.updated_at,
                (SELECT COUNT(*) FROM topic_snapshots t WHERE t.course_id = c.course_id AND t.owner_id = c.owner_id) AS topic_count
            FROM workspace_courses c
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
                "title": r["title"],
                "source_type": r["source_type"],
                "topic_count": int(r["topic_count"] or 0),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
    }


@router.post("/actions/test-moodle")
async def admin_test_moodle(admin: AdminIdentity = Depends(require_admin)):
    return await check_moodle_health()


@router.post("/actions/clear-cache")
async def admin_clear_cache(admin: AdminIdentity = Depends(require_admin)) -> Dict[str, Any]:
    cache = get_academic_cache()
    cleared = cache.clear_all() if hasattr(cache, "clear_all") else 0
    return {"status": "ok", "cleared_entries": cleared}
