import hashlib
import os
import secrets
from datetime import datetime, timezone
from typing import Dict, Any, Optional
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from app.config import get_settings
from app.core.events import AcademicEvent, event_bus
from app.core.exceptions import MoodleAuthError, MoodleConnectionError, MoodleAPIError, UnauthorizedError
from app.core.security import (
    build_google_owner_id,
    build_moodle_owner_id,
    create_platform_jwt,
    create_session_jwt,
    decode_session_jwt,
    extract_admin_identity,
    get_current_user_session,
    get_optional_platform_session,
    is_identity_admin,
    refresh_session_cookies,
    resolve_workspace_owner,
    validate_moodle_target_url,
)
from app.models.auth import (
    DevGoogleLoginRequest,
    ExtensionPairRequest,
    LoginRequest,
    LoginResponse,
    PlatformAccountStatus,
    UserProfile,
)
from app.services.academic_cache import get_academic_cache, schedule_background_task
from app.services.moodle_client import MoodleClient
from app.services.workspace_store import get_workspace_store

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


async def _prefetch_academic_snapshot(session_data: Dict[str, Any]) -> None:
    """Warm courses & assignments TTL cache after login/pairing so first UI click feels instant."""
    site_url = session_data.get("site_url")
    user_id = session_data.get("user_id")
    token = session_data.get("moodle_token") or ""
    auth_type = session_data.get("auth_type", "cookie")
    sesskey = session_data.get("sesskey")
    if not site_url or not token or token.startswith("mock_"):
        return

    cache = get_academic_cache()
    client = MoodleClient(base_url=site_url)
    try:
        if cache.get(site_url, user_id, "courses") is None:
            raw_courses = await client.get_user_courses(
                token=token, user_id=user_id, auth_type=auth_type, sesskey=sesskey, base_url=site_url
            )
            cache.set(site_url, user_id, "courses", raw_courses, ttl_seconds=300.0)
    except Exception:
        pass

    try:
        if cache.get(site_url, user_id, "assignments", "all") is None:
            from app.routers.assignments import get_my_assignments
            await get_my_assignments(course_id=None, refresh=True, session=session_data)
    except Exception:
        pass

    try:
        from app.routers.grades import fetch_and_cache_user_grades
        await fetch_and_cache_user_grades(session=session_data, course_id=None, refresh=False)
    except Exception:
        pass


def _schedule_prefetch(session_payload: Dict[str, Any]) -> None:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return
    token = str(session_payload.get("moodle_token", ""))
    if session_payload.get("auth_type") == "cookie" and not token.startswith("mock_"):
        uid = session_payload.get("user_id") or 0
        schedule_background_task(
            _prefetch_academic_snapshot(dict(session_payload)),
            dedup_key=(f"prefetch:{session_payload.get('site_url', '')}:{uid}", int(uid)),
        )


@router.post("/login", response_model=LoginResponse)
async def login(login_req: LoginRequest, response: Response, request: Request):
    """
    Authenticate individual user against UCU Moodle (or specified Moodle instance).
    Issues an encrypted, secure HttpOnly cookie containing the user's Moodle session.
    """
    settings = get_settings()
    validated_url = (
        validate_moodle_target_url(login_req.moodle_url, require_known_host=False)
        if login_req.moodle_url and not settings.MOODLE_MOCK_MODE
        else (login_req.moodle_url or settings.MOODLE_BASE_URL)
    )
    client = MoodleClient(base_url=validated_url)

    try:
        if login_req.cookie and login_req.cookie.strip():
            auth_result = await client.authenticate_with_cookie(
                cookie_input=login_req.cookie.strip(),
                target_moodle_url=login_req.moodle_url,
            )
        elif login_req.token and login_req.token.strip():
            auth_result = await client.authenticate_with_token(
                token=login_req.token.strip(),
                target_moodle_url=login_req.moodle_url,
            )
        else:
            auth_result = await client.authenticate_user(
                username=login_req.username,
                password=login_req.password,
                target_moodle_url=login_req.moodle_url,
            )
    except MoodleAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=exc.message or "Invalid credentials or session.",
        )
    except MoodleConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=exc.message or "Cannot connect to Moodle server.",
        )
    except MoodleAPIError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=exc.message or "Moodle API error occurred.",
        )

    user_info = auth_result["user"]
    moodle_token = auth_result["token"]
    platform_claims = get_optional_platform_session(request, settings)

    # Build signed JWT payload (preserving Google owner_id if already signed in)
    session_payload = {
        "sub": user_info["username"],
        "user_id": user_info["user_id"],
        "fullname": user_info["fullname"],
        "email": user_info.get("email"),
        "userpictureurl": user_info.get("userpictureurl"),
        "site_name": user_info.get("site_name"),
        "site_url": user_info.get("site_url"),
        "role": user_info.get("role", "student"),
        "moodle_token": moodle_token,
        "is_mock": bool(auth_result.get("is_mock")),
        "auth_type": auth_result.get("auth_type", "token"),
        "sesskey": auth_result.get("sesskey"),
    }
    if platform_claims:
        session_payload["owner_id"] = platform_claims["owner_id"]
        get_workspace_store().link_moodle_account(
            owner_id=platform_claims["owner_id"],
            moodle_url=user_info.get("site_url") or client.base_url,
            moodle_user_id=user_info["user_id"],
            moodle_username=user_info["username"],
        )

    jwt_token = create_session_jwt(session_payload, settings)

    # Set secure HttpOnly cookie
    response.set_cookie(
        key=settings.COOKIE_NAME,
        value=jwt_token,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        path="/",
    )

    user_profile = UserProfile(
        user_id=user_info["user_id"],
        username=user_info["username"],
        fullname=user_info["fullname"],
        email=user_info.get("email"),
        userpictureurl=_public_avatar_url(session_payload),
        site_name=user_info.get("site_name"),
        site_url=user_info.get("site_url"),
        role=user_info.get("role", "student"),
    )

    _schedule_prefetch(session_payload)

    return LoginResponse(
        success=True,
        message="Successfully authenticated with Moodle.",
        user=user_profile,
        token=jwt_token,
    )


@router.post("/logout")
async def logout(request: Request, response: Response):
    """Log out user by clearing Moodle and Google platform session cookies."""
    settings = get_settings()
    raw_jwt = request.cookies.get(settings.COOKIE_NAME)
    if raw_jwt:
        try:
            decoded = decode_session_jwt(raw_jwt, settings)
            get_academic_cache().invalidate_user(decoded.get("site_url"), decoded.get("user_id"))
        except Exception:
            pass
    response.delete_cookie(
        key=settings.COOKIE_NAME,
        path="/",
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    response.delete_cookie(
        key=settings.PLATFORM_COOKIE_NAME,
        path="/",
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    return {"success": True, "message": "Logged out successfully."}


@router.post("/refresh")
async def refresh_auth_session(request: Request, response: Response) -> Dict[str, Any]:
    """Refresh active HttpOnly session cookies (moodle_session, platform_session, workspace_session)."""
    settings = get_settings()
    refreshed = refresh_session_cookies(request, response, settings, force=True)
    response.headers["Cache-Control"] = "no-store"
    platform_claims = get_optional_platform_session(request, settings)
    return {
        "success": True,
        "refreshed": any(refreshed.values()),
        "cookies": refreshed,
        "moodle_paired": refreshed["moodle"],
        "google_linked": bool(platform_claims or refreshed["platform"]),
        "needs_reconnect": not refreshed["moodle"],
    }


def _clean_user_email(addr: Optional[str]) -> Optional[str]:
    clean = (addr or "").strip()
    if not clean or "@" not in clean:
        return None
    local = clean.split("@", 1)[0].strip().lower()
    if local in {"helpdesk", "support", "noreply", "no-reply", "donotreply", "admin", "administrator", "moodle", "webmaster", "info", "postmaster"} or local.startswith(("helpdesk", "support", "noreply", "no-reply")):
        return None
    return clean


def _public_avatar_url(session_data: Dict[str, Any]) -> Optional[str]:
    """Proxy authenticated Moodle avatars through /api/auth/avatar so browser <img> tags load without CORS/cookie issues."""
    raw = (session_data.get("userpictureurl") or "").strip()
    if not raw:
        return None
    site_url = (session_data.get("site_url") or "").rstrip("/")
    if (
        session_data.get("auth_type") == "cookie"
        and site_url
        and raw.startswith("https://")
        and urlparse(raw).netloc.lower() == urlparse(site_url).netloc.lower()
        and not str(session_data.get("moodle_token", "")).startswith("mock_")
    ):
        sig = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
        return f"/api/auth/avatar?v={sig}"
    return raw


@router.get("/me", response_model=UserProfile)
async def get_current_user(session: Dict[str, Any] = Depends(get_current_user_session)):
    """Retrieve the currently authenticated user's profile."""
    clean_email = _clean_user_email(session.get("email"))
    return UserProfile(
        user_id=session["user_id"],
        username=session["sub"],
        fullname=session.get("fullname") or clean_email or session["sub"],
        email=clean_email,
        userpictureurl=_public_avatar_url(session),
        site_name=session.get("site_name"),
        site_url=session.get("site_url"),
        role=session.get("role") or "student",
    )


@router.get("/avatar")
async def get_current_user_avatar(session: Dict[str, Any] = Depends(get_current_user_session)):
    """Proxy the authenticated user's Moodle profile photo safely using their MoodleSession cookie."""
    raw_url = (session.get("userpictureurl") or "").strip()
    site_url = (session.get("site_url") or "").rstrip("/")
    moodle_token = session.get("moodle_token") or ""
    if not raw_url or not site_url:
        raise HTTPException(status_code=404, detail="No avatar available.")

    parsed = urlparse(raw_url)
    site_parsed = urlparse(site_url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.netloc.lower() != site_parsed.netloc.lower()
    ):
        raise HTTPException(status_code=400, detail="Invalid avatar origin.")

    headers = {
        "Cookie": f"MoodleSession={moodle_token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            res = await client.get(raw_url, headers=headers)
    except httpx.RequestError:
        raise HTTPException(status_code=502, detail="Could not fetch Moodle avatar.")

    if res.status_code != 200 or len(res.content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=404, detail="Avatar unavailable.")

    ctype = (res.headers.get("content-type") or "image/png").split(";")[0].strip().lower()
    if not ctype.startswith("image/"):
        raise HTTPException(status_code=404, detail="Avatar is not an image.")

    return Response(
        content=res.content,
        media_type=ctype,
        headers={"Cache-Control": "private, max-age=300"},
    )


def _issue_platform_session_cookie(
    response: Response,
    google_sub: str,
    email: str,
    fullname: str,
    picture_url: Optional[str] = None,
    request: Optional[Request] = None,
) -> Dict[str, Any]:
    settings = get_settings()
    owner_id = build_google_owner_id(google_sub)
    # Prevent stale/other-user Moodle session cookies from lingering on account switch
    if request is not None:
        raw_moodle_jwt = request.cookies.get(settings.COOKIE_NAME)
        if raw_moodle_jwt:
            try:
                old_moodle = decode_session_jwt(raw_moodle_jwt, settings)
                if old_moodle.get("owner_id") != owner_id:
                    response.delete_cookie(key=settings.COOKIE_NAME, path="/", samesite=settings.COOKIE_SAMESITE)
            except UnauthorizedError:
                response.delete_cookie(key=settings.COOKIE_NAME, path="/", samesite=settings.COOKIE_SAMESITE)

    user_row = get_workspace_store().upsert_google_user(
        owner_id=owner_id,
        google_sub=google_sub,
        email=email,
        fullname=fullname,
        picture_url=picture_url,
    )
    platform_jwt = create_platform_jwt(
        owner_id=owner_id,
        google_sub=google_sub,
        email=email,
        fullname=fullname,
        picture_url=picture_url,
        settings=settings,
    )
    response.set_cookie(
        key=settings.PLATFORM_COOKIE_NAME,
        value=platform_jwt,
        max_age=settings.WORKSPACE_TOKEN_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        path="/",
    )
    return {"owner_id": owner_id, "platform_token": platform_jwt, "user": user_row}


@router.get("/google/login")
async def google_oauth_login(
    redirect: bool = Query(default=True),
    next: Optional[str] = Query(default=None),
):
    """Start Google OAuth2 sign-in flow so platform accounts never require passwords."""
    settings = get_settings()
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google OAuth is not configured (set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET, or use POST /api/auth/google/dev-login in dev).",
        )

    state_nonce = secrets.token_urlsafe(24)
    state_payload: Dict[str, Any] = {"token_type": "oauth_state", "oauth_state": state_nonce}
    if next == "/hustle/admin.html":
        state_payload["next_path"] = "/hustle/admin.html"
    state_jwt = create_session_jwt(state_payload, settings)
    params = urlencode(
        {
            "client_id": settings.GOOGLE_CLIENT_ID,
            "redirect_uri": settings.GOOGLE_REDIRECT_URI,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state_nonce,
            "access_type": "online",
            "prompt": "select_account",
        }
    )
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"

    if not redirect:
        res_obj = JSONResponse({"auth_url": auth_url})
        res_obj.set_cookie(
            key="google_oauth_state",
            value=state_jwt,
            max_age=600,
            httponly=True,
            secure=settings.COOKIE_SECURE,
            samesite="lax",
            path="/",
        )
        return res_obj

    redir = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    redir.set_cookie(
        key="google_oauth_state",
        value=state_jwt,
        max_age=600,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path="/",
    )
    return redir


@router.get("/google/callback")
async def google_oauth_callback(
    request: Request,
    code: str = Query(...),
    state: str = Query(...),
    format: str = Query(default="redirect"),
):
    """Handle Google OAuth2 callback, create/update platform user, and set HttpOnly platform_session."""
    settings = get_settings()
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured.")

    state_cookie = request.cookies.get("google_oauth_state", "")
    try:
        decoded_state = decode_session_jwt(state_cookie, settings)
    except UnauthorizedError:
        raise HTTPException(status_code=400, detail="Missing or expired OAuth state cookie.")

    expected_state = decoded_state.get("oauth_state")
    if (
        decoded_state.get("token_type") != "oauth_state"
        or not isinstance(expected_state, str)
        or not expected_state
        or not state
        or not secrets.compare_digest(expected_state, state)
    ):
        raise HTTPException(status_code=400, detail="Invalid Google OAuth state.")

    is_calendar_connect = decoded_state.get("purpose") == "calendar_connect"
    calendar_owner_id = str(decoded_state.get("owner_id") or "").strip() if is_calendar_connect else ""
    if is_calendar_connect:
        try:
            current_owner = resolve_workspace_owner(request, response=None, auto_issue=False)
        except HTTPException:
            current_owner = None
        if not calendar_owner_id or (current_owner and current_owner.owner_id != calendar_owner_id):
            raise HTTPException(status_code=403, detail="Calendar OAuth owner mismatch.")

    async with httpx.AsyncClient(timeout=15.0) as client:
        tok_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
        )
        if tok_res.status_code != 200:
            raise HTTPException(status_code=401, detail="Google token exchange failed.")
        tok_json = tok_res.json()
        access_token = tok_json.get("access_token")
        if not access_token:
            raise HTTPException(status_code=401, detail="Google did not return an access_token.")

        info_res = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        profile = info_res.json() if info_res.status_code == 200 else {}

    if is_calendar_connect:
        from app.services.calendar_service import get_calendar_store
        cal_store = get_calendar_store()
        cal_store.save_google_connection(
            calendar_owner_id,
            access_token=access_token,
            refresh_token=tok_json.get("refresh_token"),
            expires_in=int(tok_json.get("expires_in") or 3600),
            email=str(profile.get("email") or "").strip(),
            calendar_id="primary",
        )
        try:
            await cal_store.sync_google_source(calendar_owner_id)
        except Exception:
            pass
        calendar_path = "/prototype/app.html" if decoded_state.get("calendar_view") == "paper" else "/hustle/app.html"
        redir = RedirectResponse(url=f"{calendar_path}#calendar", status_code=status.HTTP_302_FOUND)
        redir.delete_cookie("google_oauth_state", path="/")
        return redir

    if info_res.status_code != 200:
        raise HTTPException(status_code=401, detail="Failed to fetch Google profile.")

    google_sub = str(profile.get("sub") or "").strip()
    email = str(profile.get("email") or "").strip()
    fullname = str(profile.get("name") or email or "Student").strip()
    picture_url = profile.get("picture")
    if not google_sub or not email:
        raise HTTPException(status_code=400, detail="Incomplete Google OpenID profile.")

    if format == "json":
        res = Response()
        issued = _issue_platform_session_cookie(res, google_sub, email, fullname, picture_url, request=request)
        res.delete_cookie("google_oauth_state", path="/")
        import json as _json
        res.body = _json.dumps({"success": True, **issued}).encode("utf-8")
        res.media_type = "application/json"
        res.headers["content-length"] = str(len(res.body))
        return res

    if decoded_state.get("next_path") == "/hustle/admin.html":
        return_url = "/hustle/admin.html"
    else:
        return_url = "/hustle/app.html" if request.cookies.get("hustle_oauth_return") == "workspace" else "/"
    redir = RedirectResponse(url=return_url, status_code=status.HTTP_302_FOUND)
    redir.delete_cookie("hustle_oauth_return", path="/")
    _issue_platform_session_cookie(redir, google_sub, email, fullname, picture_url, request=request)
    redir.delete_cookie("google_oauth_state", path="/")
    return redir


@router.post("/google/dev-login")
async def google_dev_login(req: DevGoogleLoginRequest, request: Request, response: Response):
    """Local dev/sandbox Google sign-in helper when GOOGLE_CLIENT_ID is not yet configured."""
    settings = get_settings()
    if not settings.AUTH_DEV_GOOGLE_ENABLED or settings.GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Dev Google login is disabled unless AUTH_DEV_GOOGLE_ENABLED=true without real OAuth credentials.",
        )

    clean_email = req.email.strip().lower()
    sub = hashlib.sha256(clean_email.encode("utf-8")).hexdigest()[:20]
    fullname = (req.fullname or "").strip() or clean_email.split("@")[0]
    issued = _issue_platform_session_cookie(response, sub, clean_email, fullname, picture_url=None, request=request)
    return {
        "success": True,
        "message": "Signed in with dev Google profile.",
        **issued,
    }


@router.post("/extension-pair")
async def extension_pair_moodle_cookie(
    req: ExtensionPairRequest,
    request: Request,
    response: Response,
) -> Dict[str, Any]:
    """
    Receive MoodleSession cookie from the Chrome extension, verify it live against Moodle,
    pair it to the signed-in Google account (if present), and store it ONLY inside an HttpOnly JWT cookie.
    Zero Moodle passwords or raw cookies are persisted to the database.
    """
    settings = get_settings()
    target_url = validate_moodle_target_url(
        req.moodle_url or settings.MOODLE_BASE_URL,
        require_known_host=True,
    )
    client = MoodleClient(base_url=target_url)

    try:
        auth_result = await client.authenticate_with_cookie(
            cookie_input=req.cookie.strip(),
            target_moodle_url=target_url,
        )
    except MoodleAuthError as exc:
        if exc.error_code == "upstream_blocked":
            if req.browser_my_html and req.browser_my_html.strip():
                try:
                    auth_result = await client.parse_my_page_html(
                        html=req.browser_my_html,
                        clean_cookie=req.cookie.strip(),
                        base_url=target_url,
                        fetch_profile_pages=False,
                    )
                except MoodleAuthError as html_exc:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail=html_exc.message or "MoodleSession cookie is invalid or expired.",
                    )
            else:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=exc.message or "Target Moodle server blocked direct verification from the backend.",
                )
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=exc.message or "MoodleSession cookie is invalid or expired.",
            )
    except MoodleConnectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=exc.message or "Could not reach target Moodle server.",
        )

    user_info = auth_result["user"]
    moodle_site = (user_info.get("site_url") or target_url).rstrip("/")
    platform_claims = get_optional_platform_session(request, settings)

    session_payload: Dict[str, Any] = {
        "sub": user_info["username"],
        "user_id": user_info["user_id"],
        "fullname": user_info["fullname"],
        "email": user_info.get("email"),
        "userpictureurl": user_info.get("userpictureurl"),
        "site_name": user_info.get("site_name"),
        "site_url": moodle_site,
        "role": user_info.get("role", "student"),
        "moodle_token": auth_result["token"],
        "is_mock": bool(auth_result.get("is_mock")),
        "auth_type": "cookie",
        "sesskey": auth_result.get("sesskey"),
    }

    if platform_claims:
        owner_id = platform_claims["owner_id"]
        session_payload["owner_id"] = owner_id
        get_workspace_store().link_moodle_account(
            owner_id=owner_id,
            moodle_url=moodle_site,
            moodle_user_id=user_info["user_id"],
            moodle_username=user_info["username"],
        )
    else:
        raw_uid = user_info.get("user_id") or 0
        uid_key = raw_uid if int(raw_uid) > 0 else hashlib.sha256(
            f"{moodle_site}:{user_info.get('username', '')}".encode("utf-8")
        ).hexdigest()[:12]
        owner_id = build_moodle_owner_id(moodle_site, uid_key)

    moodle_jwt = create_session_jwt(session_payload, settings)
    response.set_cookie(
        key=settings.COOKIE_NAME,
        value=moodle_jwt,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        path="/",
    )

    await event_bus.publish(
        AcademicEvent(
            type="workspace.moodle_paired",
            title="Moodle Session Paired",
            message=f"Connected {moodle_site} ({user_info['username']}) without storing credentials.",
            severity="success",
            owner_id=owner_id,
            data={"moodle_url": moodle_site, "moodle_user_id": user_info["user_id"]},
        )
    )

    _schedule_prefetch(session_payload)

    return {
        "success": True,
        "owner_id": owner_id,
        "google_linked": bool(platform_claims),
        "moodle_paired": True,
        "moodle_url": moodle_site,
        "moodle_user_id": user_info["user_id"],
        "moodle_username": user_info["username"],
        "fullname": user_info["fullname"],
        "email": user_info.get("email"),
        "userpictureurl": _public_avatar_url(session_payload),
        "paired_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/status", response_model=PlatformAccountStatus)
async def get_auth_status(request: Request, response: Response):
    """Return resolved workspace owner, Google account link status, and live Moodle pairing status."""
    settings = get_settings()
    owner = resolve_workspace_owner(request, response=response, auto_issue=True)
    platform_claims = get_optional_platform_session(request, settings)
    store = get_workspace_store()
    user_row = store.get_platform_user(owner.owner_id) if owner.owner_id.startswith("google:") else None

    moodle_session: Optional[Dict[str, Any]] = None
    raw_moodle_jwt = request.cookies.get(settings.COOKIE_NAME)
    if raw_moodle_jwt:
        try:
            decoded_moodle = decode_session_jwt(raw_moodle_jwt, settings)
            if not platform_claims or decoded_moodle.get("owner_id") == owner.owner_id:
                moodle_session = decoded_moodle
        except UnauthorizedError:
            moodle_session = None

    resolved_email = (
        _clean_user_email((platform_claims or {}).get("email"))
        or _clean_user_email((user_row or {}).get("email"))
        or _clean_user_email((moodle_session or {}).get("email"))
    )
    resolved_fullname = (
        (platform_claims or {}).get("fullname")
        or (user_row or {}).get("fullname")
        or (moodle_session or {}).get("fullname")
        or resolved_email
        or (moodle_session or {}).get("sub")
    )
    resolved_picture = (
        (platform_claims or {}).get("picture_url")
        or (user_row or {}).get("picture_url")
        or (_public_avatar_url(moodle_session) if moodle_session else None)
    )

    return PlatformAccountStatus(
        owner_id=owner.owner_id,
        auth_mode=owner.auth_mode,
        google_linked=bool(platform_claims or user_row),
        email=resolved_email,
        fullname=resolved_fullname,
        picture_url=resolved_picture,
        moodle_paired=bool(moodle_session and moodle_session.get("moodle_token")),
        moodle_url=(moodle_session or {}).get("site_url") or (user_row or {}).get("linked_moodle_url"),
        moodle_user_id=(moodle_session or {}).get("user_id") or (user_row or {}).get("linked_moodle_user_id"),
        moodle_username=(moodle_session or {}).get("sub") or (user_row or {}).get("linked_moodle_username"),
        is_admin=is_identity_admin(extract_admin_identity(request, settings), settings),
    )
