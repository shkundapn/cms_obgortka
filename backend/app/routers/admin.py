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


def _resolve_moodle_identities(
    conn: sqlite3.Connection,
    owner_id: str,
    platform_row: Optional[sqlite3.Row],
) -> List[tuple[str, int]]:
    targets: List[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def _add(site: Optional[str], uid: Any) -> None:
        clean_site = (site or "").strip().rstrip("/")
        try:
            uid_int = int(uid or 0)
        except (TypeError, ValueError):
            uid_int = 0
        if clean_site and uid_int > 0 and (clean_site, uid_int) not in seen:
            seen.add((clean_site, uid_int))
            targets.append((clean_site, uid_int))

    if platform_row is not None:
        _add(platform_row["linked_moodle_url"], platform_row["linked_moodle_user_id"])

    if owner_id.startswith("moodle:"):
        parts = owner_id.split(":", 2)
        if len(parts) == 3 and parts[2].isdigit():
            _add(f"https://{parts[1]}", int(parts[2]))

    if _table_exists(conn, "workspace_courses") and platform_row and platform_row["linked_moodle_user_id"]:
        for r in conn.execute(
            "SELECT DISTINCT moodle_url FROM workspace_courses WHERE owner_id = ?",
            (owner_id,),
        ).fetchall():
            _add(r["moodle_url"], platform_row["linked_moodle_user_id"])

    return targets


def _collect_user_grades(
    conn: sqlite3.Connection,
    moodle_targets: List[tuple[str, int]],
) -> List[Dict[str, Any]]:
    by_course: Dict[int, Dict[str, Any]] = {}
    if _table_exists(conn, "cached_grades"):
        for site, uid in moodle_targets:
            rows = conn.execute(
                """
                SELECT course_id, course_fullname, payload_json, updated_at
                FROM cached_grades
                WHERE site_url = ? AND moodle_user_id = ?
                ORDER BY course_fullname ASC
                """,
                (site, uid),
            ).fetchall()
            for r in rows:
                cid = int(r["course_id"])
                try:
                    items = json.loads(r["payload_json"] or "[]")
                except Exception:
                    items = []
                by_course[cid] = {
                    "course_id": cid,
                    "course_fullname": html.unescape(str(r["course_fullname"] or f"Course #{cid}")),
                    "grade_items": items,
                    "updated_at": r["updated_at"],
                    "source": "sqlite_cache",
                }

    # Merge fresher in-memory academic_cache grade snapshots if present
    cache = get_academic_cache()
    with cache._lock:
        for (c_site, c_uid, ns, key), (_, val) in list(cache._entries.items()):
            if ns != "grades":
                continue
            if not any(c_site == site and c_uid == str(uid) for site, uid in moodle_targets):
                continue
            dumped = val.model_dump() if hasattr(val, "model_dump") else (val if isinstance(val, dict) else None)
            if not dumped or not dumped.get("grade_items"):
                continue
            cid = int(dumped.get("course_id") or key or 0)
            if cid > 0:
                by_course[cid] = {
                    "course_id": cid,
                    "course_fullname": html.unescape(str(dumped.get("course_fullname") or f"Course #{cid}")),
                    "grade_items": dumped["grade_items"],
                    "updated_at": by_course.get(cid, {}).get("updated_at"),
                    "source": "memory_cache",
                }

    return sorted(by_course.values(), key=lambda c: c["course_fullname"].lower())


def _collect_user_assignments(
    conn: sqlite3.Connection,
    moodle_targets: List[tuple[str, int]],
) -> tuple[List[Dict[str, Any]], Optional[str]]:
    by_id: Dict[tuple[int, int], Dict[str, Any]] = {}
    latest_updated: Optional[str] = None

    if _table_exists(conn, "cached_assignments"):
        for site, uid in moodle_targets:
            rows = conn.execute(
                """
                SELECT scope_key, payload_json, updated_at
                FROM cached_assignments
                WHERE site_url = ? AND moodle_user_id = ?
                ORDER BY CASE WHEN scope_key = 'all' THEN 0 ELSE 1 END, updated_at DESC
                """,
                (site, uid),
            ).fetchall()
            for r in rows:
                upd = str(r["updated_at"] or "")
                if upd and (not latest_updated or upd > latest_updated):
                    latest_updated = upd
                try:
                    items = json.loads(r["payload_json"] or "[]")
                except Exception:
                    items = []
                for a in items:
                    cid = int(a.get("course_id") or 0)
                    aid = int(a.get("id") or 0)
                    key = (cid, aid)
                    if key not in by_id:
                        by_id[key] = a

    cache = get_academic_cache()
    for site, uid in moodle_targets:
        mem = cache.get(site, uid, "assignments", "all")
        if mem and hasattr(mem, "assignments"):
            for item in mem.assignments:
                dumped = item.model_dump()
                by_id[(int(dumped.get("course_id") or 0), int(dumped.get("id") or 0))] = dumped

    assignments = sorted(
        by_id.values(),
        key=lambda a: (int(a.get("duedate") or 0) if int(a.get("duedate") or 0) > 0 else 9999999999),
    )
    return assignments, latest_updated


@router.get("/user-profile")
async def get_admin_user_profile(
    owner_id: str = Query(..., min_length=1),
    admin: AdminIdentity = Depends(require_admin),
) -> Dict[str, Any]:
    store = get_workspace_store()
    clean_owner = owner_id.strip()

    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        known_owners = set(_collect_all_owner_ids(conn))
        pu = (
            conn.execute("SELECT * FROM platform_users WHERE owner_id = ?", (clean_owner,)).fetchone()
            if _table_exists(conn, "platform_users")
            else None
        )
        if clean_owner not in known_owners and pu is None:
            raise HTTPException(status_code=404, detail="Користувача не знайдено.")

        provider_row = (
            conn.execute(
                "SELECT model, updated_at FROM learning_provider_settings WHERE owner_id = ?",
                (clean_owner,),
            ).fetchone()
            if _table_exists(conn, "learning_provider_settings")
            else None
        )

        courses_rows = (
            conn.execute(
                """
                SELECT
                    c.course_id, c.authority, c.moodle_url, c.shortname, c.title, c.source_type, c.updated_at,
                    (SELECT COUNT(*) FROM topic_snapshots t WHERE t.owner_id = c.owner_id AND t.course_id = c.course_id) AS topic_count,
                    (SELECT COUNT(*) FROM topic_mixes m WHERE m.owner_id = c.owner_id AND m.course_id = c.course_id) AS mix_count,
                    (SELECT COUNT(*) FROM topic_mixes m WHERE m.owner_id = c.owner_id AND m.course_id = c.course_id AND TRIM(COALESCE(m.user_notes, '')) != '') AS notes_count,
                    (SELECT COUNT(*) FROM temp_staging s WHERE s.owner_id = c.owner_id AND s.course_id = c.course_id) AS materials_count,
                    (SELECT COUNT(*) FROM module_chunks mc WHERE mc.owner_id = c.owner_id AND mc.course_id = c.course_id) AS chunks_count
                FROM workspace_courses c
                WHERE c.owner_id = ?
                ORDER BY c.updated_at DESC
                """,
                (clean_owner,),
            ).fetchall()
            if _table_exists(conn, "workspace_courses")
            else []
        )

        institutions: List[str] = []
        courses: List[Dict[str, Any]] = []
        for r in courses_rows:
            inst = _format_institution(r["authority"], r["moodle_url"], clean_owner)
            if inst != "—" and inst not in institutions:
                institutions.append(inst)
            courses.append(
                {
                    "course_id": int(r["course_id"]),
                    "institution": inst,
                    "shortname": html.unescape(r["shortname"] or ""),
                    "title": html.unescape(r["title"] or ""),
                    "source_type": r["source_type"],
                    "topic_count": int(r["topic_count"] or 0),
                    "mix_count": int(r["mix_count"] or 0),
                    "notes_count": int(r["notes_count"] or 0),
                    "materials_count": int(r["materials_count"] or 0),
                    "chunks_count": int(r["chunks_count"] or 0),
                    "updated_at": r["updated_at"],
                }
            )
        if not institutions:
            fallback_inst = _format_institution(None, pu["linked_moodle_url"] if pu else None, clean_owner)
            if fallback_inst != "—":
                institutions.append(fallback_inst)

        moodle_targets = _resolve_moodle_identities(conn, clean_owner, pu)
        moodle_assignments, assignments_updated_at = _collect_user_assignments(conn, moodle_targets)
        grades_courses = _collect_user_grades(conn, moodle_targets)

        calendar_events: List[Dict[str, Any]] = []
        if _table_exists(conn, "calendar_events"):
            ev_rows = conn.execute(
                """
                SELECT event_id, source_type, title, description, start_at, end_at, all_day, course_id, status, updated_at
                FROM calendar_events
                WHERE owner_id = ?
                ORDER BY start_at DESC
                LIMIT 100
                """,
                (clean_owner,),
            ).fetchall()
            calendar_events = [dict(r) for r in ev_rows]

        deadline_reviews: List[Dict[str, Any]] = []
        if _table_exists(conn, "calendar_deadline_reviews"):
            rev_rows = conn.execute(
                """
                SELECT course_id, assignment_id, decision, due_at
                FROM calendar_deadline_reviews
                WHERE owner_id = ?
                ORDER BY due_at DESC
                LIMIT 100
                """,
                (clean_owner,),
            ).fetchall()
            deadline_reviews = [dict(r) for r in rev_rows]

        notes: List[Dict[str, Any]] = []
        if _table_exists(conn, "topic_mixes"):
            note_rows = conn.execute(
                """
                SELECT m.course_id, COALESCE(c.title, '') AS course_title, m.topic_index, m.title AS topic_title, m.user_notes, m.updated_at
                FROM topic_mixes m
                LEFT JOIN workspace_courses c ON c.owner_id = m.owner_id AND c.course_id = m.course_id
                WHERE m.owner_id = ? AND TRIM(COALESCE(m.user_notes, '')) != ''
                ORDER BY m.updated_at DESC
                LIMIT 30
                """,
                (clean_owner,),
            ).fetchall()
            notes = [
                {
                    "course_id": int(r["course_id"]),
                    "course_title": html.unescape(r["course_title"] or ""),
                    "topic_index": int(r["topic_index"]),
                    "topic_title": html.unescape(r["topic_title"] or ""),
                    "user_notes": str(r["user_notes"] or ""),
                    "updated_at": r["updated_at"],
                }
                for r in note_rows
            ]

        quiz_summary: Dict[str, Any] = {
            "total_answered": 0,
            "total_correct": 0,
            "total_wrong": 0,
            "accuracy_pct": None,
            "recent": [],
        }
        if _table_exists(conn, "quiz_telemetry"):
            q_agg = conn.execute(
                """
                SELECT COALESCE(SUM(correct_count), 0) AS c_cnt, COALESCE(SUM(wrong_count), 0) AS w_cnt
                FROM quiz_telemetry WHERE owner_id = ?
                """,
                (clean_owner,),
            ).fetchone()
            c_cnt = int(q_agg["c_cnt"] or 0) if q_agg else 0
            w_cnt = int(q_agg["w_cnt"] or 0) if q_agg else 0
            tot_q = c_cnt + w_cnt
            recent_q = conn.execute(
                """
                SELECT course_id, topic_ref, question, correct_count, wrong_count, updated_at
                FROM quiz_telemetry WHERE owner_id = ?
                ORDER BY updated_at DESC LIMIT 15
                """,
                (clean_owner,),
            ).fetchall()
            quiz_summary = {
                "total_answered": tot_q,
                "total_correct": c_cnt,
                "total_wrong": w_cnt,
                "accuracy_pct": round(100.0 * c_cnt / tot_q, 1) if tot_q > 0 else None,
                "recent": [dict(r) for r in recent_q],
            }

        mistakes_summary = {"total": 0, "unresolved": 0}
        if _table_exists(conn, "topic_mistakes"):
            m_row = conn.execute(
                """
                SELECT COUNT(*) AS tot, COALESCE(SUM(CASE WHEN resolved = 0 THEN 1 ELSE 0 END), 0) AS unres
                FROM topic_mistakes WHERE owner_id = ?
                """,
                (clean_owner,),
            ).fetchone()
            if m_row:
                mistakes_summary = {
                    "total": int(m_row["tot"] or 0),
                    "unresolved": int(m_row["unres"] or 0),
                }

        module_progress_summary = {"modules_touched": 0, "completed_modules": 0, "avg_tutor_score": None}
        if _table_exists(conn, "module_progress"):
            mp_row = conn.execute(
                """
                SELECT COUNT(*) AS tot, COALESCE(SUM(completed), 0) AS comp, AVG(tutor_score) AS avg_score
                FROM module_progress WHERE owner_id = ?
                """,
                (clean_owner,),
            ).fetchone()
            if mp_row:
                module_progress_summary = {
                    "modules_touched": int(mp_row["tot"] or 0),
                    "completed_modules": int(mp_row["comp"] or 0),
                    "avg_tutor_score": round(float(mp_row["avg_score"]), 1) if mp_row["avg_score"] is not None else None,
                }

        anki_summary = {"total_cards": 0, "learned_cards": 0, "due_cards": 0, "review_logs": 0}
        if _table_exists(conn, "anki_cards"):
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
            a_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS tot,
                    COALESCE(SUM(is_learned), 0) AS learned,
                    COALESCE(SUM(CASE WHEN next_review_at IS NULL OR next_review_at <= ? THEN 1 ELSE 0 END), 0) AS due
                FROM anki_cards WHERE owner_id = ?
                """,
                (now_iso, clean_owner),
            ).fetchone()
            logs_cnt = (
                int(conn.execute("SELECT COUNT(*) FROM anki_review_logs WHERE owner_id = ?", (clean_owner,)).fetchone()[0])
                if _table_exists(conn, "anki_review_logs")
                else 0
            )
            if a_row:
                anki_summary = {
                    "total_cards": int(a_row["tot"] or 0),
                    "learned_cards": int(a_row["learned"] or 0),
                    "due_cards": int(a_row["due"] or 0),
                    "review_logs": logs_cnt,
                }

        oral_sessions: List[Dict[str, Any]] = []
        if _table_exists(conn, "oral_defense_sessions"):
            if _table_exists(conn, "oral_defense_attempts"):
                o_rows = conn.execute(
                    """
                    SELECT
                        s.question_id, s.course_id, s.topic_index, s.topic_title, s.question_text, s.created_at,
                        a.verdict, a.user_transcript, a.created_at AS answered_at
                    FROM oral_defense_sessions s
                    LEFT JOIN oral_defense_attempts a ON a.question_id = s.question_id AND a.owner_id = s.owner_id
                        AND a.rowid = (
                            SELECT a2.rowid FROM oral_defense_attempts a2
                            WHERE a2.question_id = s.question_id AND a2.owner_id = s.owner_id
                            ORDER BY a2.created_at DESC, a2.rowid DESC LIMIT 1
                        )
                    WHERE s.owner_id = ?
                    ORDER BY s.created_at DESC LIMIT 15
                    """,
                    (clean_owner,),
                ).fetchall()
            else:
                o_rows = conn.execute(
                    """
                    SELECT question_id, course_id, topic_index, topic_title, question_text, created_at,
                           NULL AS verdict, NULL AS user_transcript, NULL AS answered_at
                    FROM oral_defense_sessions WHERE owner_id = ?
                    ORDER BY created_at DESC LIMIT 15
                    """,
                    (clean_owner,),
                ).fetchall()
            oral_sessions = [dict(r) for r in o_rows]

        cal_settings: Optional[Dict[str, Any]] = None
        if _table_exists(conn, "calendar_settings"):
            cs = conn.execute(
                """
                SELECT timezone, sleep_enabled, sleep_start, sleep_end, avoid_conflicts,
                       buffer_minutes, default_session_minutes, max_daily_study_minutes, sync_deadlines, updated_at
                FROM calendar_settings WHERE owner_id = ?
                """,
                (clean_owner,),
            ).fetchone()
            if cs:
                cal_settings = dict(cs)

        cal_sources: List[Dict[str, Any]] = []
        if _table_exists(conn, "calendar_sources"):
            src_rows = conn.execute(
                """
                SELECT source_id, provider, title, enabled, sync_direction, last_synced_at, last_error, updated_at
                FROM calendar_sources WHERE owner_id = ? ORDER BY updated_at DESC
                """,
                (clean_owner,),
            ).fetchall()
            cal_sources = [dict(r) for r in src_rows]

    return {
        "user": {
            "owner_id": clean_owner,
            "auth_type": _auth_type_for_owner(clean_owner),
            "fullname": pu["fullname"] if pu else "",
            "email": pu["email"] if pu else "",
            "picture_url": pu["picture_url"] if pu else None,
            "moodle_url": pu["linked_moodle_url"] if pu else (moodle_targets[0][0] if moodle_targets else None),
            "moodle_user_id": pu["linked_moodle_user_id"] if pu else (moodle_targets[0][1] if moodle_targets else None),
            "moodle_username": pu["linked_moodle_username"] if pu else None,
            "institutions": institutions,
            "has_personal_ai_key": provider_row is not None,
            "personal_ai_model": str(provider_row["model"] or "") if provider_row else None,
            "created_at": pu["created_at"] if pu else None,
            "last_paired_at": (pu["last_paired_at"] or pu["updated_at"]) if pu else None,
        },
        "deadlines": {
            "moodle_assignments": moodle_assignments,
            "moodle_assignments_updated_at": assignments_updated_at,
            "calendar_events": calendar_events,
            "deadline_reviews": deadline_reviews,
        },
        "grades": {
            "courses": grades_courses,
            "total_courses": len(grades_courses),
            "total_items": sum(len(c.get("grade_items") or []) for c in grades_courses),
        },
        "courses": courses,
        "notes": notes,
        "study_activity": {
            "quiz_telemetry": quiz_summary,
            "topic_mistakes": mistakes_summary,
            "module_progress": module_progress_summary,
            "anki": anki_summary,
            "oral_defense": oral_sessions,
        },
        "calendar": {
            "settings": cal_settings,
            "sources": cal_sources,
        },
    }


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
        async with httpx.AsyncClient(timeout=20.0, transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0")) as http:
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

    async with httpx.AsyncClient(timeout=20.0, transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0")) as http:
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
