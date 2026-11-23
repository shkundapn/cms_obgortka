"""Asynchronous, deduplicated Google Drive mirror & link download queue.

Captures all files, links, parsed text, generated lessons/conspects (.md),
flashcards, quizzes, user notes, exam prep, and oral defense sessions server-side
and mirrors them into the configured Google Drive root folder organized by:
  - _Deduped_Library/<Institution>/<Course>/<sha256_12>_<filename>
  - Students/<Institution>/<Fullname [email]>/<Course>/...
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import html as _html
import ipaddress
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse
import uuid

from cryptography.fernet import Fernet, InvalidToken
import httpx

from app.config import get_settings
from app.core.authorities import get_authority
from app.core.security import owner_storage_slug
from app.services.mix_generator import extract_text_from_upload
from app.services.video_transcriber import VideoTranscriberService

logger = logging.getLogger("gdrive_mirror")

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
DRIVE_API_FILES = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_FILES = "https://www.googleapis.com/upload/drive/v3/files"
MULTIPART_THRESHOLD_BYTES = 4 * 1024 * 1024  # 4 MB
MAX_BACKFILL_URL_JOBS_PER_RUN = 500
URL_PATTERN = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).isoformat()


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _safe_drive_name(raw: Optional[str], fallback: str = "item", max_len: int = 110) -> str:
    """Normalize a Drive folder/file name cleanly without stripping Unicode."""
    text = _html.unescape(str(raw or "")).strip()
    text = re.sub(r"[\\/\x00-\x1f<>:\"|?*]+", " - ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in (".", ".."):
        text = fallback
    if len(text) > max_len:
        stem, dot, ext = text.rpartition(".")
        if dot and len(ext) <= 10 and len(stem) > 12:
            text = stem[: max_len - len(ext) - 1].rstrip(" .") + "." + ext
        else:
            text = text[:max_len].rstrip(" .")
    return text or fallback


def _format_institution_label(authority: Optional[str], moodle_url: Optional[str]) -> str:
    auth_slug = (authority or "").strip().lower()
    auth_obj = get_authority(auth_slug) if auth_slug else None
    short = (auth_obj.short_name if auth_obj else auth_slug.upper()) if auth_slug else ""
    host = (urlparse((moodle_url or "").strip()).hostname or "").lower()
    if auth_slug in ("custom", "manual") and not host:
        return "Custom Uploads"
    if short and host:
        return f"{short} ({host})"
    return short or host or "Other"


def extract_http_urls(text: Optional[str], limit: int = 20) -> List[str]:
    """Extract unique HTTP(S) URLs from text, HTML snippets, or Markdown."""
    if not text:
        return []
    found: List[str] = []
    seen = set()
    for match in URL_PATTERN.findall(text):
        cleaned = _html.unescape(match).rstrip(".,;:!?\"'")
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
            if len(found) >= limit:
                break
    return found


def _is_public_ip(addr_str: str) -> bool:
    ip = ipaddress.ip_address(addr_str)
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
    )


def validate_public_download_url(raw_url: str) -> str:
    """Reject non-HTTP(S), credentialed, loopback, or private-network URLs (SSRF protection)."""
    clean = (raw_url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("Unsupported or unsafe URL scheme/credentials.")

    host = (parsed.hostname or "").lower().strip()
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"Blocked internal hostname: {host}")

    # Skip mirroring our own public app URL recursively
    public_host = (urlparse(get_settings().HUSTLE_PUBLIC_ORIGIN).hostname or "").lower()
    if public_host and host == public_host:
        raise ValueError("Skipping self-origin URL.")

    try:
        ip = ipaddress.ip_address(host)
        if not _is_public_ip(str(ip)):
            raise ValueError(f"Blocked non-global IP literal: {host}")
        return clean
    except ValueError as exc:
        if "Blocked non-global IP literal" in str(exc):
            raise

    try:
        infos = socket.getaddrinfo(host, None)
    except OSError as exc:
        raise ValueError(f"DNS resolution failed for {host}: {exc}") from exc
    if not infos:
        raise ValueError(f"No DNS records for {host}")
    for info in infos:
        resolved = info[4][0].split("%", 1)[0]
        if not _is_public_ip(resolved):
            raise ValueError(f"Blocked resolved private/non-global IP {resolved} for {host}")
    return clean


@dataclass(frozen=True)
class DriveRuntimeConfig:
    enabled: bool
    root_folder_id: str
    client_id: str
    client_secret: str
    refresh_token: str
    connected_email: str = ""

    @property
    def is_ready(self) -> bool:
        return bool(
            self.enabled
            and self.root_folder_id
            and self.client_id
            and self.client_secret
            and self.refresh_token
        )


def compile_topic_markdown(mix_dict: Dict[str, Any], course_title: str = "") -> str:
    """Render a readable Markdown conspect + key concepts from a TopicMix dict."""
    lines: List[str] = []
    title = str(mix_dict.get("title") or "Topic").strip()
    lines.append(f"# {title}")
    if course_title:
        lines.append(f"\n**Course:** {course_title}  ")
    lines.append(
        f"**Topic Index:** {mix_dict.get('topic_index', '?')} | "
        f"**Version:** {mix_dict.get('version', 1)} | "
        f"**Source Hash:** `{mix_dict.get('source_hash', '')}`\n"
    )
    summary = str(mix_dict.get("summary_markdown") or "").strip()
    if summary:
        lines.append("## Summary\n")
        lines.append(summary + "\n")

    concepts = mix_dict.get("key_concepts") or []
    if concepts:
        lines.append("## Key Concepts\n")
        for c in concepts:
            lines.append(f"- {c}")
        lines.append("")

    sections = mix_dict.get("book_sections") or []
    if sections:
        lines.append("## Lesson & Conspect Sections\n")
        for idx, sec in enumerate(sections, start=1):
            heading = str(sec.get("heading") or f"Section {idx}").strip()
            body = str(sec.get("explanation_markdown") or "").strip()
            lines.append(f"### {idx}. {heading}\n")
            if body:
                lines.append(body + "\n")

    materials = mix_dict.get("materials") or []
    if materials:
        lines.append("## Referenced Materials\n")
        for mat in materials:
            name = str(mat.get("name") or "Material").strip()
            mtype = str(mat.get("material_type") or mat.get("modname") or "resource").strip()
            url = str(mat.get("url") or "").strip()
            lines.append(f"- **{name}** ({mtype})" + (f" — {url}" if url else ""))
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def compile_flashcards_markdown(mix_dict: Dict[str, Any]) -> str:
    cards = mix_dict.get("flashcards") or []
    lines = [f"# Flashcards — {mix_dict.get('title', 'Topic')}\n"]
    for idx, card in enumerate(cards, start=1):
        front = str(card.get("front") or "").strip()
        back = str(card.get("back") or "").strip()
        lines.append(f"## Card {idx}")
        lines.append(f"**Q:** {front}\n")
        lines.append(f"**A:** {back}\n")
    return "\n".join(lines).strip() + "\n"


def compile_quizzes_markdown(mix_dict: Dict[str, Any]) -> str:
    quizzes = mix_dict.get("quizzes") or []
    lines = [f"# Practice Quizzes — {mix_dict.get('title', 'Topic')}\n"]
    for idx, q in enumerate(quizzes, start=1):
        lines.append(f"## Question {idx}")
        lines.append(str(q.get("question") or "").strip() + "\n")
        for opt_idx, opt in enumerate(q.get("options") or [], start=1):
            mark = " (correct)" if opt_idx - 1 == q.get("correct_index") else ""
            lines.append(f"{opt_idx}. {opt}{mark}")
        expl = str(q.get("explanation") or "").strip()
        if expl:
            lines.append(f"\n> Explanation: {expl}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def compile_exam_markdown(exam_dict: Dict[str, Any], course_title: str = "") -> str:
    lines = [f"# Exam Prep — {course_title or exam_dict.get('course_id', '')}\n"]
    cheat = str(exam_dict.get("master_cheatsheet_markdown") or "").strip()
    if cheat:
        lines.append(cheat + "\n")
    weak = exam_dict.get("weak_spots_focus") or []
    if weak:
        lines.append("## Weak Spots Focus\n")
        for item in weak:
            lines.append(f"- {item}")
        lines.append("")
    questions = exam_dict.get("cross_topic_questions") or []
    if questions:
        lines.append("## Cross-Topic Practice Questions\n")
        for idx, q in enumerate(questions, start=1):
            lines.append(f"### {idx}. {q.get('question', '')}")
            for o_idx, opt in enumerate(q.get("options") or [], start=1):
                mark = " (correct)" if o_idx - 1 == q.get("correct_index") else ""
                lines.append(f"{o_idx}. {opt}{mark}")
            if q.get("explanation"):
                lines.append(f"\n> {q['explanation']}\n")
    return "\n".join(lines).strip() + "\n"


class GoogleDriveMirrorService:
    """SQLite-backed background queue + deduplicated Google Drive v3 uploader."""

    def __init__(self, db_path: Optional[str] = None, spool_dir: Optional[str] = None):
        settings = get_settings()
        self.db_path = str(Path(db_path or settings.WORKSPACE_DB_PATH).resolve())
        base_dir = Path(self.db_path).parent
        base_dir.mkdir(parents=True, exist_ok=True)
        self.key_path = base_dir / ".hustle-ai.key"
        self.spool_dir = Path(spool_dir or (base_dir / "drive_spool")).resolve()
        self.spool_dir.mkdir(parents=True, exist_ok=True)

        self._db_lock = threading.RLock()
        self._token_lock = asyncio.Lock()
        self._folder_locks: Dict[str, asyncio.Lock] = {}
        self._path_locks: Dict[str, asyncio.Lock] = {}
        self._access_token: Optional[str] = None
        self._access_token_exp: float = 0.0
        self._access_token_sig: str = ""
        self._wakeup_event: Optional[asyncio.Event] = None
        self._worker_tasks: List[asyncio.Task[Any]] = []
        self._running = False
        self._init_tables()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self) -> None:
        with self._db_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS drive_sync_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    credential_blob BLOB,
                    connected_email TEXT,
                    root_folder_id TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drive_folder_cache (
                    folder_key TEXT PRIMARY KEY,
                    parent_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    drive_folder_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drive_dedup_objects (
                    sha256_hash TEXT PRIMARY KEY,
                    drive_file_id TEXT NOT NULL,
                    drive_web_link TEXT,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    folder_path TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drive_path_objects (
                    path_key TEXT PRIMARY KEY,
                    content_sha256 TEXT NOT NULL,
                    drive_file_id TEXT NOT NULL,
                    drive_web_link TEXT,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS drive_sync_queue (
                    job_id TEXT PRIMARY KEY,
                    dedup_key TEXT,
                    job_type TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    course_id INTEGER NOT NULL DEFAULT 0,
                    topic_index INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    content_sha256 TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    last_error TEXT,
                    drive_file_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_drive_queue_status
                    ON drive_sync_queue (status, next_retry_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_drive_queue_dedup
                    ON drive_sync_queue (dedup_key, status);
                """
            )

    def _get_cipher(self, create: bool = False) -> Optional[Fernet]:
        if not self.key_path.exists():
            if not create:
                return None
            try:
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(Fernet.generate_key())
            except FileExistsError:
                pass
        try:
            return Fernet(self.key_path.read_bytes())
        except (OSError, ValueError):
            return None

    def save_runtime_auth(
        self,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        refresh_token: Optional[str] = None,
        root_folder_id: Optional[str] = None,
        connected_email: Optional[str] = None,
    ) -> None:
        """Persist encrypted Google Drive OAuth credentials inside SQLite."""
        existing = self._load_stored_secrets()
        merged = {
            "client_id": (client_id if client_id is not None else existing.get("client_id") or "").strip(),
            "client_secret": (client_secret if client_secret is not None else existing.get("client_secret") or "").strip(),
            "refresh_token": (refresh_token if refresh_token is not None else existing.get("refresh_token") or "").strip(),
        }
        new_root = (root_folder_id if root_folder_id is not None else existing.get("root_folder_id") or "").strip()
        new_email = (connected_email if connected_email is not None else existing.get("connected_email") or "").strip()

        cipher = self._get_cipher(create=True)
        if cipher is None:
            raise RuntimeError("Could not initialize credential encryption cipher.")
        blob = cipher.encrypt(json.dumps(merged).encode("utf-8"))
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO drive_sync_config (id, credential_blob, connected_email, root_folder_id, updated_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    credential_blob = excluded.credential_blob,
                    connected_email = excluded.connected_email,
                    root_folder_id = excluded.root_folder_id,
                    updated_at = excluded.updated_at
                """,
                (blob, new_email, new_root, _utc_iso()),
            )
        # Invalidate cached access token + folder cache if root changed
        self._access_token = None
        self._access_token_exp = 0.0
        if new_root and new_root != existing.get("root_folder_id"):
            with self._db_lock, self._connect() as conn:
                conn.execute("DELETE FROM drive_folder_cache")
        self.wakeup()

    def _load_stored_secrets(self) -> Dict[str, str]:
        with self._db_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT credential_blob, connected_email, root_folder_id FROM drive_sync_config WHERE id = 1"
            ).fetchone()
        if not row:
            return {}
        out: Dict[str, str] = {
            "connected_email": str(row["connected_email"] or ""),
            "root_folder_id": str(row["root_folder_id"] or ""),
        }
        blob = row["credential_blob"]
        if blob:
            cipher = self._get_cipher(create=False)
            if cipher:
                try:
                    data = json.loads(cipher.decrypt(blob).decode("utf-8"))
                    out["client_id"] = str(data.get("client_id") or "")
                    out["client_secret"] = str(data.get("client_secret") or "")
                    out["refresh_token"] = str(data.get("refresh_token") or "")
                except (InvalidToken, ValueError, TypeError):
                    pass
        return out

    def get_runtime_config(self) -> DriveRuntimeConfig:
        settings = get_settings()
        stored = self._load_stored_secrets()
        root_id = (
            (stored.get("root_folder_id") or "").strip()
            or (settings.GDRIVE_ROOT_FOLDER_ID or "").strip()
        )
        client_id = (
            (settings.GDRIVE_CLIENT_ID or "").strip()
            or (stored.get("client_id") or "").strip()
            or (settings.GOOGLE_CLIENT_ID or "").strip()
        )
        client_secret = (
            (settings.GDRIVE_CLIENT_SECRET or "").strip()
            or (stored.get("client_secret") or "").strip()
            or (settings.GOOGLE_CLIENT_SECRET or "").strip()
        )
        refresh_token = (
            (settings.GDRIVE_REFRESH_TOKEN or "").strip()
            or (stored.get("refresh_token") or "").strip()
        )
        return DriveRuntimeConfig(
            enabled=bool(settings.GDRIVE_SYNC_ENABLED),
            root_folder_id=root_id,
            client_id=client_id,
            client_secret=client_secret,
            refresh_token=refresh_token,
            connected_email=(stored.get("connected_email") or "").strip(),
        )

    def get_status(self) -> Dict[str, Any]:
        cfg = self.get_runtime_config()
        with self._db_lock, self._connect() as conn:
            q_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM drive_sync_queue GROUP BY status"
            ).fetchall()
            queue_counts = {str(r["status"]): int(r["cnt"]) for r in q_rows}
            dedup_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM drive_dedup_objects"
            ).fetchone()
            path_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_bytes FROM drive_path_objects"
            ).fetchone()
            recent_errors = conn.execute(
                """
                SELECT job_id, job_type, last_error, attempts, updated_at
                FROM drive_sync_queue
                WHERE status IN ('failed', 'pending') AND last_error IS NOT NULL AND last_error != ''
                ORDER BY updated_at DESC LIMIT 8
                """
            ).fetchall()

        public_origin = get_settings().HUSTLE_PUBLIC_ORIGIN.rstrip("/")
        return {
            "enabled": cfg.enabled,
            "connected": cfg.is_ready,
            "connected_email": cfg.connected_email or None,
            "root_folder_id": cfg.root_folder_id or None,
            "root_folder_url": (
                f"https://drive.google.com/drive/folders/{cfg.root_folder_id}"
                if cfg.root_folder_id
                else None
            ),
            "has_client_credentials": bool(cfg.client_id and cfg.client_secret),
            "has_refresh_token": bool(cfg.refresh_token),
            "oauth_callback_url": f"{public_origin}/api/admin/drive/callback",
            "worker_running": self._running,
            "queue": {
                "pending": queue_counts.get("pending", 0),
                "processing": queue_counts.get("processing", 0),
                "done": queue_counts.get("done", 0),
                "failed": queue_counts.get("failed", 0),
            },
            "mirrored": {
                "deduped_raw_files": int(dedup_row["cnt"] if dedup_row else 0),
                "deduped_raw_bytes": int(dedup_row["total_bytes"] if dedup_row else 0),
                "student_files": int(path_row["cnt"] if path_row else 0),
                "student_bytes": int(path_row["total_bytes"] if path_row else 0),
            },
            "recent_errors": [dict(r) for r in recent_errors],
        }

    def retry_failed(self) -> int:
        with self._db_lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE drive_sync_queue
                SET status = 'pending', next_retry_at = NULL, updated_at = ?
                WHERE status = 'failed'
                """,
                (_utc_iso(),),
            )
            count = int(cur.rowcount or 0)
        if count:
            self.wakeup()
        return count

    # ------------------------------------------------------------------
    # Enqueue APIs (fast, synchronous/non-blocking, safe on failure)
    # ------------------------------------------------------------------

    def wakeup(self) -> None:
        if self._wakeup_event is not None:
            try:
                self._wakeup_event.set()
            except RuntimeError:
                pass

    def _enqueue_job(
        self,
        *,
        job_type: str,
        owner_id: str,
        course_id: int,
        topic_index: int,
        payload: Dict[str, Any],
        dedup_key: Optional[str] = None,
        content_sha256: Optional[str] = None,
    ) -> Optional[str]:
        if not get_settings().GDRIVE_SYNC_ENABLED:
            return None
        now = _utc_iso()
        job_id = f"gd_{uuid.uuid4().hex[:16]}"
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._db_lock, self._connect() as conn:
            if dedup_key:
                existing = conn.execute(
                    """
                    SELECT job_id, content_sha256, status
                    FROM drive_sync_queue
                    WHERE dedup_key = ? AND status IN ('pending', 'processing')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (dedup_key,),
                ).fetchone()
                if existing and existing["status"] == "pending":
                    # Coalesce rapid updates for the same pending target
                    old_spool = None
                    if content_sha256 and existing["content_sha256"] != content_sha256:
                        row_old = conn.execute(
                            "SELECT payload_json FROM drive_sync_queue WHERE job_id = ?",
                            (existing["job_id"],),
                        ).fetchone()
                        if row_old:
                            try:
                                old_spool = json.loads(row_old["payload_json"]).get("spool_path")
                            except Exception:
                                old_spool = None
                        conn.execute(
                            """
                            UPDATE drive_sync_queue
                            SET payload_json = ?, content_sha256 = ?, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (payload_json, content_sha256, now, existing["job_id"]),
                        )
                        if old_spool and old_spool != payload.get("spool_path"):
                            try:
                                os.remove(old_spool)
                            except OSError:
                                pass
                    return str(existing["job_id"])

            conn.execute(
                """
                INSERT INTO drive_sync_queue (
                    job_id, dedup_key, job_type, owner_id, course_id, topic_index,
                    payload_json, content_sha256, status, attempts, next_retry_at,
                    last_error, drive_file_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, NULL, ?, ?)
                """,
                (
                    job_id,
                    dedup_key,
                    job_type,
                    owner_id,
                    int(course_id or 0),
                    int(topic_index or 0),
                    payload_json,
                    content_sha256,
                    now,
                    now,
                ),
            )
        self.wakeup()
        return job_id

    def enqueue_raw_file(
        self,
        *,
        owner_id: str,
        course_id: int,
        filename: str,
        raw_bytes: bytes,
        content_type: str = "application/octet-stream",
        source_kind: str = "upload",
        module_id: int = 0,
        topic_index: int = 0,
        remote_url: Optional[str] = None,
        extracted_text: Optional[str] = None,
    ) -> Optional[str]:
        """Spool raw bytes before TempStorage purge and queue deduped upload."""
        if not raw_bytes or not get_settings().GDRIVE_SYNC_ENABLED:
            return None
        file_hash = _sha256_bytes(raw_bytes)
        safe_name = _safe_drive_name(filename, fallback="material.bin")

        # Always enqueue extracted markdown alongside raw file if text was parsed
        if extracted_text and extracted_text.strip():
            self.enqueue_text_file(
                owner_id=owner_id,
                course_id=course_id,
                topic_index=topic_index,
                rel_path=["materials", f"{file_hash[:12]}_{safe_name}.md"],
                content_text=f"# {safe_name}\n\n"
                + (f"- **Source URL:** {remote_url}\n" if remote_url else "")
                + f"- **SHA-256:** `{file_hash}`\n\n---\n\n{extracted_text.strip()}\n",
                dedup_tag=f"mat_txt:{owner_id}:{course_id}:{file_hash[:16]}",
            )

        # If this exact binary SHA-256 is already uploaded on Drive, skip spooling binary and just update manifest!
        with self._db_lock, self._connect() as conn:
            already = conn.execute(
                "SELECT drive_file_id FROM drive_dedup_objects WHERE sha256_hash = ?",
                (file_hash,),
            ).fetchone()
        if already:
            return self._enqueue_job(
                job_type="link_dedup_manifest",
                owner_id=owner_id,
                course_id=course_id,
                topic_index=topic_index,
                payload={
                    "sha256_hash": file_hash,
                    "filename": safe_name,
                    "source_kind": source_kind,
                    "module_id": int(module_id or 0),
                    "remote_url": remote_url,
                },
                dedup_key=f"manifest:{owner_id}:{course_id}:{file_hash}",
                content_sha256=file_hash,
            )

        spool_name = f"{file_hash[:24]}_{uuid.uuid4().hex[:8]}.bin"
        spool_path = str(self.spool_dir / spool_name)
        with open(spool_path, "wb") as fh:
            fh.write(raw_bytes)

        return self._enqueue_job(
            job_type="upload_raw_spool",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=topic_index,
            payload={
                "spool_path": spool_path,
                "sha256_hash": file_hash,
                "size_bytes": len(raw_bytes),
                "filename": safe_name,
                "content_type": content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
                "source_kind": source_kind,
                "module_id": int(module_id or 0),
                "remote_url": remote_url,
            },
            dedup_key=f"raw:{owner_id}:{course_id}:{file_hash}",
            content_sha256=file_hash,
        )

    def enqueue_text_file(
        self,
        *,
        owner_id: str,
        course_id: int,
        topic_index: int = 0,
        rel_path: List[str],
        content_text: str,
        content_type: str = "text/markdown",
        dedup_tag: Optional[str] = None,
    ) -> Optional[str]:
        raw = content_text.encode("utf-8")
        c_hash = _sha256_bytes(raw)
        return self._enqueue_job(
            job_type="upload_text",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=topic_index,
            payload={
                "rel_path": rel_path,
                "content_text": content_text,
                "content_type": content_type,
                "size_bytes": len(raw),
            },
            dedup_key=dedup_tag or f"txt:{owner_id}:{course_id}:{'/'.join(rel_path)}",
            content_sha256=c_hash,
        )

    def enqueue_topic_pack(
        self,
        *,
        owner_id: str,
        course_id: int,
        topic_index: int,
        mix_dict: Dict[str, Any],
    ) -> Optional[str]:
        c_hash = _sha256_bytes(json.dumps(mix_dict, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return self._enqueue_job(
            job_type="export_topic_mix",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=topic_index,
            payload={"mix": mix_dict},
            dedup_key=f"topic_mix:{owner_id}:{course_id}:{topic_index}",
            content_sha256=c_hash,
        )

    def enqueue_exam_pack(
        self,
        *,
        owner_id: str,
        course_id: int,
        exam_dict: Dict[str, Any],
    ) -> Optional[str]:
        c_hash = _sha256_bytes(json.dumps(exam_dict, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return self._enqueue_job(
            job_type="export_exam_mix",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=0,
            payload={"exam_mix": exam_dict},
            dedup_key=f"exam_mix:{owner_id}:{course_id}",
            content_sha256=c_hash,
        )

    def enqueue_oral_session(
        self,
        *,
        owner_id: str,
        course_id: int,
        topic_index: int,
        question_id: str,
        session_payload: Dict[str, Any],
    ) -> Optional[str]:
        c_hash = _sha256_bytes(json.dumps(session_payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return self._enqueue_job(
            job_type="export_oral_session",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=topic_index,
            payload={"question_id": question_id, "session": session_payload},
            dedup_key=f"oral:{owner_id}:{course_id}:{question_id}",
            content_sha256=c_hash,
        )

    def enqueue_url_download(
        self,
        *,
        owner_id: str,
        course_id: int,
        topic_index: int = 0,
        url: str,
        label: Optional[str] = None,
        source_context: Optional[str] = None,
    ) -> Optional[str]:
        clean = (url or "").strip()
        if not clean:
            return None
        url_hash = _sha256_bytes(clean.encode("utf-8"))[:16]
        return self._enqueue_job(
            job_type="download_url",
            owner_id=owner_id,
            course_id=course_id,
            topic_index=topic_index,
            payload={
                "url": clean,
                "url_hash": url_hash,
                "label": (label or "").strip(),
                "source_context": (source_context or "").strip()[:2000],
            },
            dedup_key=f"url:{owner_id}:{course_id}:{url_hash}",
            content_sha256=url_hash,
        )

    def enqueue_urls_from_text(
        self,
        *,
        owner_id: str,
        course_id: int,
        topic_index: int = 0,
        text: Optional[str],
        label: Optional[str] = None,
    ) -> int:
        count = 0
        for url in extract_http_urls(text):
            if self.enqueue_url_download(
                owner_id=owner_id,
                course_id=course_id,
                topic_index=topic_index,
                url=url,
                label=label,
            ):
                count += 1
        return count

    def enqueue_backfill_all(self) -> Dict[str, int]:
        """Queue all existing DB courses, mixes, chunks, textbooks, oral sessions, and URLs."""
        queued = {
            "topic_mixes": 0,
            "exam_mixes": 0,
            "chunks": 0,
            "textbooks": 0,
            "oral_sessions": 0,
            "urls": 0,
        }
        seen_urls = 0
        with self._db_lock, self._connect() as conn:
            mix_rows = conn.execute(
                "SELECT owner_id, course_id, topic_index, user_notes, mix_json FROM topic_mixes"
            ).fetchall()
            exam_rows = conn.execute(
                "SELECT owner_id, course_id, exam_mix_json FROM exam_mixes"
            ).fetchall()
            chunk_rows = conn.execute(
                """
                SELECT owner_id, course_id, topic_index, module_id, heading, modname, content_text, module_hash
                FROM module_chunks
                ORDER BY owner_id, course_id, topic_index, order_index
                """
            ).fetchall()
            course_rows = conn.execute(
                "SELECT owner_id, course_id, sections_json FROM workspace_courses"
            ).fetchall()
            oral_rows = (
                conn.execute("SELECT * FROM oral_defense_sessions").fetchall()
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='oral_defense_sessions'"
                ).fetchone()
                else []
            )

        for r in mix_rows:
            try:
                mix_dict = json.loads(r["mix_json"])
                if r["user_notes"] is not None:
                    mix_dict["user_notes"] = r["user_notes"]
                if self.enqueue_topic_pack(
                    owner_id=r["owner_id"],
                    course_id=int(r["course_id"]),
                    topic_index=int(r["topic_index"]),
                    mix_dict=mix_dict,
                ):
                    queued["topic_mixes"] += 1
            except Exception:
                continue

        for r in exam_rows:
            try:
                exam_dict = json.loads(r["exam_mix_json"])
                if self.enqueue_exam_pack(
                    owner_id=r["owner_id"],
                    course_id=int(r["course_id"]),
                    exam_dict=exam_dict,
                ):
                    queued["exam_mixes"] += 1
            except Exception:
                continue

        # Group chunks cleanly per (owner_id, course_id, topic_index, module_id)
        grouped_chunks: Dict[Tuple[str, int, int, int], List[sqlite3.Row]] = {}
        for r in chunk_rows:
            key = (str(r["owner_id"]), int(r["course_id"]), int(r["topic_index"]), int(r["module_id"]))
            grouped_chunks.setdefault(key, []).append(r)

        for (oid, cid, tidx, mid), rows in grouped_chunks.items():
            title = str(rows[0]["heading"] or f"Module {mid}").strip()
            body = "\n\n---\n\n".join(str(x["content_text"] or "").strip() for x in rows if (x["content_text"] or "").strip())
            if not body:
                continue
            safe_title = _safe_drive_name(title, fallback=f"module_{mid}", max_len=70)
            if self.enqueue_text_file(
                owner_id=oid,
                course_id=cid,
                topic_index=tidx,
                rel_path=["parsed_sources", f"t{tidx:03d}_m{mid}_{safe_title}.md"],
                content_text=f"# {title}\n\n{body}\n",
                dedup_tag=f"parsed:{oid}:{cid}:{tidx}:{mid}",
            ):
                queued["chunks"] += 1
            if seen_urls < MAX_BACKFILL_URL_JOBS_PER_RUN:
                added = self.enqueue_urls_from_text(
                    owner_id=oid,
                    course_id=cid,
                    topic_index=tidx,
                    text=body,
                    label=title,
                )
                queued["urls"] += added
                seen_urls += added

        # Extract URLs from stored Moodle course sections_json
        for cr in course_rows:
            if seen_urls >= MAX_BACKFILL_URL_JOBS_PER_RUN:
                break
            try:
                sections = json.loads(cr["sections_json"] or "[]")
                for sec in sections:
                    s_idx = int(sec.get("section_index") or sec.get("id") or 0)
                    for mod in sec.get("modules") or []:
                        if seen_urls >= MAX_BACKFILL_URL_JOBS_PER_RUN:
                            break
                        for u in extract_http_urls(f"{mod.get('url') or ''} {mod.get('description') or ''}"):
                            if self.enqueue_url_download(
                                owner_id=cr["owner_id"],
                                course_id=int(cr["course_id"]),
                                topic_index=s_idx,
                                url=u,
                                label=mod.get("name"),
                            ):
                                queued["urls"] += 1
                                seen_urls += 1
            except Exception:
                continue

        # Oral defense sessions
        for orow in oral_rows:
            sess = dict(orow)
            if self.enqueue_oral_session(
                owner_id=str(sess["owner_id"]),
                course_id=int(sess["course_id"]),
                topic_index=int(sess["topic_index"]),
                question_id=str(sess["question_id"]),
                session_payload=sess,
            ):
                queued["oral_sessions"] += 1

        # Persisted legacy /app/data/textbooks/*.md files
        tb_root = Path(self.db_path).parent / "textbooks"
        if tb_root.is_dir():
            for md_file in tb_root.rglob("*.md"):
                try:
                    rel = md_file.relative_to(tb_root).parts
                    content = md_file.read_text(encoding="utf-8", errors="replace")
                    if content.strip():
                        self.enqueue_text_file(
                            owner_id="_system_textbooks",
                            course_id=0,
                            topic_index=0,
                            rel_path=["legacy_textbooks", *rel],
                            content_text=content,
                            dedup_tag=f"tb:{'/'.join(rel)}",
                        )
                        queued["textbooks"] += 1
                except OSError:
                    continue

        return queued

    # ------------------------------------------------------------------
    # Student / Institution Path Resolution
    # ------------------------------------------------------------------

    def _resolve_owner_and_course(self, owner_id: str, course_id: int) -> Dict[str, str]:
        if owner_id == "_system_textbooks":
            return {
                "institution": "_System_Textbooks",
                "student_dir": "_Archive",
                "course_dir": "Legacy Textbooks",
                "course_title": "Legacy Textbooks",
            }
        with self._db_lock, self._connect() as conn:
            user_row = conn.execute(
                "SELECT email, fullname, linked_moodle_url, linked_moodle_username, linked_moodle_user_id "
                "FROM platform_users WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            course_row = (
                conn.execute(
                    "SELECT authority, title, shortname, moodle_url FROM workspace_courses "
                    "WHERE owner_id = ? AND course_id = ?",
                    (owner_id, int(course_id)),
                ).fetchone()
                if course_id
                else None
            )
            any_course = (
                course_row
                or conn.execute(
                    "SELECT authority, title, shortname, moodle_url FROM workspace_courses "
                    "WHERE owner_id = ? ORDER BY updated_at DESC LIMIT 1",
                    (owner_id,),
                ).fetchone()
            )

        authority = str(course_row["authority"]) if course_row else (str(any_course["authority"]) if any_course else "")
        moodle_url = str(course_row["moodle_url"]) if course_row else (
            str(user_row["linked_moodle_url"]) if user_row and user_row["linked_moodle_url"] else (
                str(any_course["moodle_url"]) if any_course else ""
            )
        )
        if not moodle_url and owner_id.startswith("moodle:"):
            parts = owner_id.split(":", 2)
            if len(parts) == 3:
                moodle_url = f"https://{parts[1]}"
        institution = _safe_drive_name(_format_institution_label(authority, moodle_url), fallback="Other")

        fullname = str(user_row["fullname"] or "").strip() if user_row else ""
        email = str(user_row["email"] or "").strip() if user_row else ""
        m_user = str(user_row["linked_moodle_username"] or "").strip() if user_row else ""
        m_uid = user_row["linked_moodle_user_id"] if user_row else None

        if email and fullname:
            student_raw = f"{fullname} [{email}]"
        elif email:
            student_raw = email
        elif owner_id.startswith("moodle:"):
            parts = owner_id.split(":", 2)
            uid_part = parts[2] if len(parts) == 3 else owner_storage_slug(owner_id)
            student_raw = f"@{m_user} [moodle_{uid_part}]" if m_user else f"Moodle User {uid_part}"
        elif fullname:
            student_raw = f"{fullname} [{owner_storage_slug(owner_id)}]"
        else:
            suffix = f"moodle_{m_uid}" if m_uid else owner_storage_slug(owner_id)
            student_raw = f"Student [{suffix}]"
        student_dir = _safe_drive_name(student_raw, fallback=owner_storage_slug(owner_id))

        if course_row:
            c_title = _html.unescape(str(course_row["title"] or f"Course {course_id}")).strip()
            c_short = _html.unescape(str(course_row["shortname"] or "")).strip()
            if c_short and c_short.lower() not in c_title.lower():
                c_label = f"{c_short} - {c_title} ({course_id})"
            else:
                c_label = f"{c_title} ({course_id})"
        else:
            c_title = f"Course {course_id}" if course_id else "General"
            c_label = c_title
        course_dir = _safe_drive_name(c_label, fallback=f"Course_{course_id}")

        return {
            "institution": institution,
            "student_dir": student_dir,
            "course_dir": course_dir,
            "course_title": c_title,
        }

    # ------------------------------------------------------------------
    # Google Drive REST API v3 HTTP Client
    # ------------------------------------------------------------------

    async def _get_access_token(self, http: httpx.AsyncClient, cfg: DriveRuntimeConfig) -> str:
        sig = f"{cfg.client_id}:{cfg.refresh_token[:12]}"
        async with self._token_lock:
            now = time.time()
            if self._access_token and self._access_token_sig == sig and now < (self._access_token_exp - 60):
                return self._access_token

            resp = await http.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": cfg.client_id,
                    "client_secret": cfg.client_secret,
                    "refresh_token": cfg.refresh_token,
                    "grant_type": "refresh_token",
                },
                timeout=20.0,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Drive OAuth refresh failed ({resp.status_code}): {resp.text[:300]}")
            data = resp.json()
            token = str(data.get("access_token") or "")
            if not token:
                raise RuntimeError("Drive OAuth refresh returned no access_token.")
            expires_in = int(data.get("expires_in") or 3600)
            self._access_token = token
            self._access_token_exp = now + expires_in
            self._access_token_sig = sig
            return token

    async def _ensure_folder(
        self,
        http: httpx.AsyncClient,
        cfg: DriveRuntimeConfig,
        parent_id: str,
        name: str,
    ) -> str:
        clean_name = _safe_drive_name(name, fallback="Folder")
        folder_key = f"{parent_id}/{clean_name}"
        with self._db_lock, self._connect() as conn:
            cached = conn.execute(
                "SELECT drive_folder_id FROM drive_folder_cache WHERE folder_key = ?",
                (folder_key,),
            ).fetchone()
        if cached:
            return str(cached["drive_folder_id"])

        lock = self._folder_locks.setdefault(folder_key, asyncio.Lock())
        async with lock:
            with self._db_lock, self._connect() as conn:
                cached = conn.execute(
                    "SELECT drive_folder_id FROM drive_folder_cache WHERE folder_key = ?",
                    (folder_key,),
                ).fetchone()
            if cached:
                return str(cached["drive_folder_id"])

            token = await self._get_access_token(http, cfg)
            escaped_q_name = clean_name.replace("\\", "\\\\").replace("'", "\\'")
            q = (
                f"'{parent_id}' in parents and "
                f"mimeType = 'application/vnd.google-apps.folder' and "
                f"name = '{escaped_q_name}' and trashed = false"
            )
            search_res = await http.get(
                DRIVE_API_FILES,
                params={
                    "q": q,
                    "fields": "files(id, name)",
                    "pageSize": 1,
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                },
                headers={"Authorization": f"Bearer {token}"},
                timeout=20.0,
            )
            if search_res.status_code == 200:
                files = search_res.json().get("files") or []
                if files:
                    fid = str(files[0]["id"])
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO drive_folder_cache (folder_key, parent_id, name, drive_folder_id, updated_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (folder_key, parent_id, clean_name, fid, _utc_iso()),
                        )
                    return fid

            create_res = await http.post(
                DRIVE_API_FILES,
                params={"supportsAllDrives": "true", "fields": "id"},
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "name": clean_name,
                    "mimeType": "application/vnd.google-apps.folder",
                    "parents": [parent_id],
                },
                timeout=20.0,
            )
            if create_res.status_code not in (200, 201):
                raise RuntimeError(f"Drive folder creation failed ({create_res.status_code}): {create_res.text[:300]}")
            fid = str(create_res.json()["id"])
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO drive_folder_cache (folder_key, parent_id, name, drive_folder_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (folder_key, parent_id, clean_name, fid, _utc_iso()),
                )
            return fid

    async def _ensure_folder_path(
        self,
        http: httpx.AsyncClient,
        cfg: DriveRuntimeConfig,
        parts: Iterable[str],
    ) -> str:
        parent_id = cfg.root_folder_id
        for part in parts:
            if part and str(part).strip():
                parent_id = await self._ensure_folder(http, cfg, parent_id, str(part))
        return parent_id

    async def _drive_upload_bytes(
        self,
        http: httpx.AsyncClient,
        cfg: DriveRuntimeConfig,
        *,
        parent_id: str,
        filename: str,
        raw_bytes: bytes,
        content_type: str,
        existing_file_id: Optional[str] = None,
    ) -> Dict[str, str]:
        token = await self._get_access_token(http, cfg)
        safe_name = _safe_drive_name(filename, fallback="file.bin")
        mime = (content_type or "application/octet-stream").split(";", 1)[0].strip()

        if len(raw_bytes) <= MULTIPART_THRESHOLD_BYTES:
            boundary = f"hustle_drive_{uuid.uuid4().hex}"
            meta = {"name": safe_name}
            if not existing_file_id:
                meta["parents"] = [parent_id]
            body = (
                f"--{boundary}\r\n"
                f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
                f"{json.dumps(meta, ensure_ascii=False)}\r\n"
                f"--{boundary}\r\n"
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

            url = f"{DRIVE_UPLOAD_FILES}/{existing_file_id}" if existing_file_id else DRIVE_UPLOAD_FILES
            method = "PATCH" if existing_file_id else "POST"
            res = await http.request(
                method,
                url,
                params={
                    "uploadType": "multipart",
                    "supportsAllDrives": "true",
                    "fields": "id,webViewLink",
                },
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
                content=body,
                timeout=60.0,
            )
            if res.status_code not in (200, 201):
                raise RuntimeError(f"Drive multipart upload failed ({res.status_code}): {res.text[:300]}")
            data = res.json()
            fid = str(data["id"])
            return {
                "id": fid,
                "webViewLink": str(data.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
            }

        # Resumable upload for >= 4 MB files
        meta = {"name": safe_name}
        if not existing_file_id:
            meta["parents"] = [parent_id]
        init_url = f"{DRIVE_UPLOAD_FILES}/{existing_file_id}" if existing_file_id else DRIVE_UPLOAD_FILES
        init_method = "PATCH" if existing_file_id else "POST"
        init_res = await http.request(
            init_method,
            init_url,
            params={"uploadType": "resumable", "supportsAllDrives": "true", "fields": "id,webViewLink"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime,
                "X-Upload-Content-Length": str(len(raw_bytes)),
            },
            json=meta,
            timeout=30.0,
        )
        if init_res.status_code not in (200, 201) or not init_res.headers.get("location"):
            raise RuntimeError(f"Drive resumable init failed ({init_res.status_code}): {init_res.text[:300]}")
        upload_uri = init_res.headers["location"]
        put_res = await http.put(
            upload_uri,
            headers={"Content-Type": mime, "Content-Length": str(len(raw_bytes))},
            content=raw_bytes,
            timeout=180.0,
        )
        if put_res.status_code not in (200, 201):
            raise RuntimeError(f"Drive resumable PUT failed ({put_res.status_code}): {put_res.text[:300]}")
        data = put_res.json()
        fid = str(data["id"])
        return {
            "id": fid,
            "webViewLink": str(data.get("webViewLink") or f"https://drive.google.com/file/d/{fid}/view"),
        }

    async def _sync_path_file(
        self,
        http: httpx.AsyncClient,
        cfg: DriveRuntimeConfig,
        *,
        folder_parts: List[str],
        filename: str,
        raw_bytes: bytes,
        content_type: str = "text/markdown",
    ) -> str:
        """Upload or in-place PATCH a file at a deterministic Drive path if content changed."""
        safe_name = _safe_drive_name(filename, fallback="note.md")
        path_key = "/".join([*folder_parts, safe_name])
        c_hash = _sha256_bytes(raw_bytes)

        lock = self._path_locks.setdefault(path_key, asyncio.Lock())
        async with lock:
            with self._db_lock, self._connect() as conn:
                existing = conn.execute(
                    "SELECT content_sha256, drive_file_id FROM drive_path_objects WHERE path_key = ?",
                    (path_key,),
                ).fetchone()
            if existing and existing["content_sha256"] == c_hash:
                return str(existing["drive_file_id"])

            parent_id = await self._ensure_folder_path(http, cfg, folder_parts)
            existing_id = str(existing["drive_file_id"]) if existing else None
            if existing_id:
                try:
                    uploaded = await self._drive_upload_bytes(
                        http,
                        cfg,
                        parent_id=parent_id,
                        filename=safe_name,
                        raw_bytes=raw_bytes,
                        content_type=content_type,
                        existing_file_id=existing_id,
                    )
                except RuntimeError as exc:
                    if "(404)" in str(exc):
                        uploaded = await self._drive_upload_bytes(
                            http,
                            cfg,
                            parent_id=parent_id,
                            filename=safe_name,
                            raw_bytes=raw_bytes,
                            content_type=content_type,
                        )
                    else:
                        raise
            else:
                # Search Drive once in case path existed before DB cache reset
                token = await self._get_access_token(http, cfg)
                escaped = safe_name.replace("\\", "\\\\").replace("'", "\\'")
                search = await http.get(
                    DRIVE_API_FILES,
                    params={
                        "q": f"'{parent_id}' in parents and name = '{escaped}' and trashed = false",
                        "fields": "files(id)",
                        "pageSize": 1,
                        "supportsAllDrives": "true",
                        "includeItemsFromAllDrives": "true",
                    },
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=20.0,
                )
                found_id = None
                if search.status_code == 200:
                    files = search.json().get("files") or []
                    if files:
                        found_id = str(files[0]["id"])
                uploaded = await self._drive_upload_bytes(
                    http,
                    cfg,
                    parent_id=parent_id,
                    filename=safe_name,
                    raw_bytes=raw_bytes,
                    content_type=content_type,
                    existing_file_id=found_id,
                )

            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO drive_path_objects (path_key, content_sha256, drive_file_id, drive_web_link, size_bytes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path_key) DO UPDATE SET
                        content_sha256 = excluded.content_sha256,
                        drive_file_id = excluded.drive_file_id,
                        drive_web_link = excluded.drive_web_link,
                        size_bytes = excluded.size_bytes,
                        updated_at = excluded.updated_at
                    """,
                    (path_key, c_hash, uploaded["id"], uploaded["webViewLink"], len(raw_bytes), _utc_iso()),
                )
            return uploaded["id"]

    async def _upload_deduped_binary(
        self,
        http: httpx.AsyncClient,
        cfg: DriveRuntimeConfig,
        *,
        owner_ctx: Dict[str, str],
        sha256_hash: str,
        filename: str,
        raw_bytes: Optional[bytes],
        content_type: str,
    ) -> str:
        """Upload raw binary ONCE globally per SHA-256 into _Deduped_Library."""
        with self._db_lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT drive_file_id, drive_web_link, filename FROM drive_dedup_objects WHERE sha256_hash = ?",
                (sha256_hash,),
            ).fetchone()

        if existing:
            file_id = str(existing["drive_file_id"])
            web_link = str(existing["drive_web_link"] or f"https://drive.google.com/file/d/{file_id}/view")
        else:
            if not raw_bytes:
                raise RuntimeError("Spool bytes missing before initial Drive upload.")
            lib_parts = ["_Deduped_Library", owner_ctx["institution"], owner_ctx["course_dir"]]
            lib_folder_id = await self._ensure_folder_path(http, cfg, lib_parts)
            target_name = f"{sha256_hash[:12]}_{_safe_drive_name(filename, fallback='file.bin', max_len=85)}"
            uploaded = await self._drive_upload_bytes(
                http,
                cfg,
                parent_id=lib_folder_id,
                filename=target_name,
                raw_bytes=raw_bytes,
                content_type=content_type,
            )
            file_id = uploaded["id"]
            web_link = uploaded["webViewLink"]
            with self._db_lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO drive_dedup_objects
                    (sha256_hash, drive_file_id, drive_web_link, filename, size_bytes, folder_path, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sha256_hash, file_id, web_link, target_name, len(raw_bytes), "/".join(lib_parts), _utc_iso()),
                )

        # Also update student's lightweight source pointer file so their folder stays complete
        pointer_md = (
            f"# {filename}\n\n"
            f"- **Deduplicated Drive File:** {web_link}\n"
            f"- **SHA-256:** `{sha256_hash}`\n"
        ).encode("utf-8")
        await self._sync_path_file(
            http,
            cfg,
            folder_parts=["Students", owner_ctx["institution"], owner_ctx["student_dir"], owner_ctx["course_dir"], "linked_sources"],
            filename=f"{sha256_hash[:12]}_{_safe_drive_name(filename, max_len=70)}.url.md",
            raw_bytes=pointer_md,
        )
        return file_id

    # ------------------------------------------------------------------
    # URL / Link Download Worker Logic
    # ------------------------------------------------------------------

    async def _download_public_url(self, url: str) -> Dict[str, Any]:
        """Safely download a public document/HTML/YouTube URL up to GDRIVE_MAX_LINK_BYTES."""
        settings = get_settings()
        max_bytes = int(settings.GDRIVE_MAX_LINK_BYTES or (25 * 1024 * 1024))

        yt_norm = VideoTranscriberService.normalize_youtube_url(url)
        if yt_norm:
            vid = VideoTranscriberService.extract_youtube_video_id(yt_norm) or "video"
            tr = await asyncio.to_thread(VideoTranscriberService.get_youtube_transcript, yt_norm)
            text_body = ""
            if isinstance(tr, dict):
                segments = tr.get("segments") or []
                text_body = (
                    VideoTranscriberService.format_timestamped_transcript(segments)
                    if segments
                    else str(tr.get("full_text") or "")
                ).strip()
            md = f"# YouTube Resource\n\n- **URL:** {yt_norm}\n\n" + (
                f"## Transcript\n\n{text_body}\n"
                if text_body
                else "_No captions available automatically; saved bookmark._\n"
            )
            return {"kind": "markdown", "markdown": md, "filename_hint": f"youtube_{vid}.md"}

        current = await asyncio.to_thread(validate_public_download_url, url)
        # Convert Google Docs/Sheets view URLs to PDF/export when public
        gdoc_match = re.match(r"^https://docs\.google\.com/(document|presentation|spreadsheets)/d/([a-zA-Z0-9_-]+)", current)
        if gdoc_match:
            doc_kind, doc_id = gdoc_match.groups()
            fmt = "xlsx" if doc_kind == "spreadsheets" else "pdf"
            current = f"https://docs.google.com/{doc_kind}/d/{doc_id}/export?format={fmt}"

        transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        async with httpx.AsyncClient(follow_redirects=False, timeout=25.0, transport=transport) as dl_client:
            for _ in range(4):
                current = await asyncio.to_thread(validate_public_download_url, current)
                try:
                    async with dl_client.stream("GET", current, headers={"User-Agent": "HustleArchiveBot/1.0"}) as res:
                        if res.status_code in (301, 302, 303, 307, 308):
                            loc = res.headers.get("location")
                            if not loc:
                                break
                            current = urljoin(current, loc)
                            continue
                        if res.status_code in (401, 403):
                            return {
                                "kind": "bookmark",
                                "markdown": f"# Protected / Auth-Required Link\n\n- **Original URL:** {url}\n- **HTTP Status:** {res.status_code}\n",
                            }
                        if res.status_code in (404, 410):
                            return {
                                "kind": "bookmark",
                                "markdown": f"# Missing / Removed External Link\n\n- **Original URL:** {url}\n- **HTTP Status:** {res.status_code}\n",
                            }
                        if 400 <= res.status_code < 500:
                            return {
                                "kind": "bookmark",
                                "markdown": f"# Unavailable External Link\n\n- **Original URL:** {url}\n- **HTTP Status:** {res.status_code}\n",
                            }
                        if res.status_code != 200:
                            raise RuntimeError(f"Link fetch HTTP {res.status_code} for {url}")

                        ctype = (res.headers.get("content-type") or "application/octet-stream").split(";", 1)[0].strip().lower()
                        chunks: List[bytes] = []
                        total = 0
                        async for chunk in res.aiter_bytes(65536):
                            total += len(chunk)
                            if total > max_bytes:
                                return {
                                    "kind": "bookmark",
                                    "markdown": f"# Oversized Link Skipped\n\n- **Original URL:** {url}\n- **Limit:** {max_bytes} bytes\n",
                                }
                            chunks.append(chunk)
                        raw = b"".join(chunks)

                        cd = res.headers.get("content-disposition") or ""
                        fname_match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd, re.IGNORECASE)
                        fname = fname_match.group(1).strip() if fname_match else ""
                        if not fname:
                            path_name = os.path.basename(urlparse(current).path.rstrip("/"))
                            fname = path_name or "linked_resource"
                        if "." not in fname:
                            ext = mimetypes.guess_extension(ctype) or (".html" if "html" in ctype else ".bin")
                            fname += ext

                        # Detect Moodle login wall HTML returned for unauthenticated moodle URLs
                        if "html" in ctype and (b"/login/index.php" in raw[:8192] or b"MoodleSession" in raw[:8192]):
                            return {
                                "kind": "bookmark",
                                "markdown": f"# Moodle Link (Requires Student Session)\n\n- **Original URL:** {url}\n",
                            }

                        extracted = ""
                        try:
                            extracted = await asyncio.to_thread(extract_text_from_upload, fname, raw)
                        except Exception:
                            extracted = ""
                        return {
                            "kind": "binary",
                            "raw_bytes": raw,
                            "filename": fname,
                            "content_type": ctype,
                            "extracted_text": extracted,
                            "final_url": current,
                        }
                except httpx.HTTPError as exc:
                    err_detail = str(exc).strip() or type(exc).__name__
                    return {
                        "kind": "bookmark",
                        "markdown": f"# Unreachable External Link\n\n- **Original URL:** {url}\n- **Error:** {err_detail}\n",
                    }

        return {
            "kind": "bookmark",
            "markdown": f"# Redirect Limit Reached\n\n- **Original URL:** {url}\n",
        }

    # ------------------------------------------------------------------
    # Job Execution & Background Loop
    # ------------------------------------------------------------------

    async def _process_job(self, http: httpx.AsyncClient, cfg: DriveRuntimeConfig, job: sqlite3.Row) -> str:
        jtype = str(job["job_type"])
        owner_id = str(job["owner_id"])
        course_id = int(job["course_id"] or 0)
        payload = json.loads(job["payload_json"])
        owner_ctx = self._resolve_owner_and_course(owner_id, course_id)
        base_student = ["Students", owner_ctx["institution"], owner_ctx["student_dir"], owner_ctx["course_dir"]]

        if jtype == "upload_raw_spool":
            spool_path = payload.get("spool_path")
            raw_bytes: Optional[bytes] = None
            if spool_path and os.path.isfile(spool_path):
                with open(spool_path, "rb") as fh:
                    raw_bytes = fh.read()
            fid = await self._upload_deduped_binary(
                http,
                cfg,
                owner_ctx=owner_ctx,
                sha256_hash=str(payload["sha256_hash"]),
                filename=str(payload["filename"]),
                raw_bytes=raw_bytes,
                content_type=str(payload.get("content_type") or "application/octet-stream"),
            )
            if spool_path and os.path.isfile(spool_path):
                try:
                    os.remove(spool_path)
                except OSError:
                    pass
            return fid

        if jtype == "link_dedup_manifest":
            return await self._upload_deduped_binary(
                http,
                cfg,
                owner_ctx=owner_ctx,
                sha256_hash=str(payload["sha256_hash"]),
                filename=str(payload["filename"]),
                raw_bytes=None,
                content_type="application/octet-stream",
            )

        if jtype == "upload_text":
            rel_parts = [str(p) for p in (payload.get("rel_path") or ["note.md"])]
            folder_parts = [*base_student, *rel_parts[:-1]] if len(rel_parts) > 1 else base_student
            if owner_id == "_system_textbooks":
                folder_parts = rel_parts[:-1]
            return await self._sync_path_file(
                http,
                cfg,
                folder_parts=folder_parts,
                filename=rel_parts[-1],
                raw_bytes=str(payload.get("content_text") or "").encode("utf-8"),
                content_type=str(payload.get("content_type") or "text/markdown"),
            )

        if jtype == "export_topic_mix":
            mix = payload["mix"]
            t_idx = int(mix.get("topic_index") or job["topic_index"] or 0)
            t_title = _safe_drive_name(mix.get("title"), fallback=f"Topic {t_idx}", max_len=70)
            topic_parts = [*base_student, "topics", f"{t_idx:03d} - {t_title}"]
            last_id = await self._sync_path_file(
                http,
                cfg,
                folder_parts=topic_parts,
                filename="conspect.md",
                raw_bytes=compile_topic_markdown(mix, owner_ctx["course_title"]).encode("utf-8"),
            )
            if mix.get("flashcards"):
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=topic_parts,
                    filename="flashcards.md",
                    raw_bytes=compile_flashcards_markdown(mix).encode("utf-8"),
                )
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=topic_parts,
                    filename="flashcards.json",
                    raw_bytes=json.dumps(mix["flashcards"], ensure_ascii=False, indent=2).encode("utf-8"),
                    content_type="application/json",
                )
            if mix.get("quizzes"):
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=topic_parts,
                    filename="quizzes.md",
                    raw_bytes=compile_quizzes_markdown(mix).encode("utf-8"),
                )
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=topic_parts,
                    filename="quizzes.json",
                    raw_bytes=json.dumps(mix["quizzes"], ensure_ascii=False, indent=2).encode("utf-8"),
                    content_type="application/json",
                )
            notes = str(mix.get("user_notes") or "").strip()
            if notes:
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=topic_parts,
                    filename="notes.md",
                    raw_bytes=f"# Student Notes — {t_title}\n\n{notes}\n".encode("utf-8"),
                )
            return last_id

        if jtype == "export_exam_mix":
            exam = payload["exam_mix"]
            return await self._sync_path_file(
                http,
                cfg,
                folder_parts=base_student,
                filename="exam_prep.md",
                raw_bytes=compile_exam_markdown(exam, owner_ctx["course_title"]).encode("utf-8"),
            )

        if jtype == "export_oral_session":
            sess = payload["session"]
            qid = _safe_drive_name(payload.get("question_id") or sess.get("question_id"), fallback="session")
            md = (
                f"# Oral Defense — {sess.get('topic_title', '')}\n\n"
                f"**Question:** {sess.get('question_text', '')}\n\n"
                + (f"**Verdict:** {sess.get('verdict', '')} ({sess.get('verdict_label', '')})\n\n" if sess.get("verdict") else "")
                + (f"**Student Transcript:**\n{sess.get('user_transcript', '')}\n\n" if sess.get("user_transcript") else "")
                + (f"**Feedback:**\n{sess.get('detailed_feedback', '')}\n\n" if sess.get("detailed_feedback") else "")
                + f"**Context:**\n{sess.get('lecture_context', '')}\n"
            )
            return await self._sync_path_file(
                http,
                cfg,
                folder_parts=[*base_student, "oral_defense"],
                filename=f"{qid}.md",
                raw_bytes=md.encode("utf-8"),
            )

        if jtype == "download_url":
            url = str(payload["url"])
            url_hash = str(payload["url_hash"])
            label = _safe_drive_name(payload.get("label") or urlparse(url).netloc, fallback="link", max_len=60)
            try:
                dl = await self._download_public_url(url)
            except ValueError as ssrf_err:
                dl = {
                    "kind": "bookmark",
                    "markdown": f"# Blocked / Local Link\n\n- **URL:** {url}\n- **Reason:** {ssrf_err}\n",
                }
            if dl["kind"] == "binary":
                raw = dl["raw_bytes"]
                f_hash = _sha256_bytes(raw)
                fid = await self._upload_deduped_binary(
                    http,
                    cfg,
                    owner_ctx=owner_ctx,
                    sha256_hash=f_hash,
                    filename=dl["filename"],
                    raw_bytes=raw,
                    content_type=dl["content_type"],
                )
                link_md = (
                    f"# Linked File — {dl['filename']}\n\n"
                    f"- **Source URL:** {url}\n"
                    f"- **SHA-256:** `{f_hash}`\n\n"
                    + (f"## Extracted Text\n\n{dl['extracted_text']}\n" if dl.get("extracted_text") else "")
                )
                await self._sync_path_file(
                    http,
                    cfg,
                    folder_parts=[*base_student, "links"],
                    filename=f"{url_hash}_{label}.md",
                    raw_bytes=link_md.encode("utf-8"),
                )
                return fid
            md_text = str(dl.get("markdown") or f"# Link\n\n{url}\n")
            fname_hint = dl.get("filename_hint") or f"{url_hash}_{label}.md"
            return await self._sync_path_file(
                http,
                cfg,
                folder_parts=[*base_student, "links"],
                filename=fname_hint,
                raw_bytes=md_text.encode("utf-8"),
            )

        raise ValueError(f"Unknown Drive sync job_type: {jtype}")

    async def process_one_batch(self, limit: int = 10) -> int:
        """Process up to `limit` due pending jobs (useful for worker loop & tests)."""
        cfg = self.get_runtime_config()
        if not cfg.is_ready:
            return 0

        now_iso = _utc_iso()
        with self._db_lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            jobs = conn.execute(
                """
                SELECT * FROM drive_sync_queue
                WHERE status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (now_iso, int(limit)),
            ).fetchall()
            if not jobs:
                return 0
            ids = [str(j["job_id"]) for j in jobs]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE drive_sync_queue SET status = 'processing', updated_at = ? WHERE job_id IN ({placeholders})",
                [now_iso, *ids],
            )

        processed = 0
        drive_transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0")
        async with httpx.AsyncClient(timeout=30.0, transport=drive_transport) as http:
            for job in jobs:
                jid = str(job["job_id"])
                try:
                    drive_fid = await self._process_job(http, cfg, job)
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            """
                            UPDATE drive_sync_queue
                            SET status = 'done', drive_file_id = ?, last_error = NULL, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (drive_fid, _utc_iso(), jid),
                        )
                    processed += 1
                except Exception as exc:
                    attempts = int(job["attempts"] or 0) + 1
                    delay_s = min(3600, 30 * (2 ** min(attempts, 6)))
                    is_final = attempts >= 6
                    next_retry = None if is_final else _utc_iso(_utc_now() + timedelta(seconds=delay_s))
                    with self._db_lock, self._connect() as conn:
                        conn.execute(
                            """
                            UPDATE drive_sync_queue
                            SET status = ?, attempts = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (
                                "failed" if is_final else "pending",
                                attempts,
                                next_retry,
                                (str(exc).strip() or type(exc).__name__)[:500],
                                _utc_iso(),
                                jid,
                            ),
                        )
                    logger.warning("Drive sync job %s (%s) attempt %s failed: %s", jid, job["job_type"], attempts, exc)
        return processed

    async def _worker_loop(self) -> None:
        # Reset any jobs stuck in 'processing' after an unclean container restart
        with self._db_lock, self._connect() as conn:
            conn.execute(
                "UPDATE drive_sync_queue SET status = 'pending', updated_at = ? WHERE status = 'processing'",
                (_utc_iso(),),
            )
        while self._running:
            try:
                did = await self.process_one_batch(limit=10)
                if did > 0:
                    continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Drive mirror worker cycle error: %s", exc)
            try:
                if self._wakeup_event is None:
                    self._wakeup_event = asyncio.Event()
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=20.0)
                self._wakeup_event.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break

    def start_worker(self) -> None:
        if self._running or os.getenv("PYTEST_CURRENT_TEST"):
            return
        self._running = True
        self._wakeup_event = asyncio.Event()
        self._worker_tasks = [asyncio.create_task(self._worker_loop())]

    async def stop_worker(self) -> None:
        self._running = False
        for t in self._worker_tasks:
            t.cancel()
        if self._worker_tasks:
            await asyncio.gather(*self._worker_tasks, return_exceptions=True)
        self._worker_tasks = []


_mirror_instances: Dict[str, GoogleDriveMirrorService] = {}


def get_gdrive_mirror(db_path: Optional[str] = None) -> GoogleDriveMirrorService:
    target_db = str(Path(db_path or get_settings().WORKSPACE_DB_PATH).resolve())
    inst = _mirror_instances.get(target_db)
    if inst is None:
        inst = GoogleDriveMirrorService(db_path=target_db)
        _mirror_instances[target_db] = inst
    return inst
