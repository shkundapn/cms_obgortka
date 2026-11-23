import asyncio
import inspect
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
import httpx
from app.core.exceptions import MoodleAuthError, MoodleException
from app.core.security import get_current_user_session, resolve_workspace_owner
from app.models.grade import GradeOverviewResponse, CourseGrades, GradeItem
from app.services.academic_cache import get_academic_cache
from app.services.moodle_client import MoodleClient
from app.services.workspace_store import get_workspace_store

router = APIRouter(prefix="/api/grades", tags=["Grades"])


@router.get("", response_model=GradeOverviewResponse)
async def get_my_grades(
    request: Request,
    course_id: Optional[int] = None,
    refresh: bool = Query(default=False),
    session: Dict[str, Any] = Depends(get_current_user_session),
):
    """
    Fetch all grades, feedbacks, and course totals concurrently with per-user TTL caching
    and persistent SQLite fallback when Moodle is temporarily unreachable/blocked.
    """
    return await fetch_and_cache_user_grades(
        session=session,
        course_id=course_id,
        refresh=refresh,
        request=request,
    )


async def fetch_and_cache_user_grades(
    session: Dict[str, Any],
    course_id: Optional[int] = None,
    refresh: bool = False,
    request: Optional[Request] = None,
) -> GradeOverviewResponse:
    site_url = session.get("site_url")
    client = MoodleClient(base_url=site_url)
    token = session["moodle_token"]
    user_id = session["user_id"]
    auth_type = session.get("auth_type", "token")
    sesskey = session.get("sesskey")
    cache = get_academic_cache()
    store = get_workspace_store()

    if course_id is not None:
        courses = cache.get(site_url, user_id, "courses") or []
        target_courses = [c for c in courses if int(c["id"]) == int(course_id)]
        if not target_courses:
            fallback_name = f"Course #{course_id}"
            try:
                if request is not None:
                    owner = resolve_workspace_owner(request, response=None, auto_issue=False)
                    bundle = store.get_course_bundle(int(course_id), owner_id=owner.owner_id)
                    if bundle and bundle.get("course"):
                        fallback_name = bundle["course"].title or fallback_name
            except Exception:
                pass
            target_courses = [{"id": course_id, "fullname": fallback_name}]
    else:
        courses = None if refresh else cache.get(site_url, user_id, "courses")
        if courses is None:
            try:
                courses = await client.get_user_courses(
                    token=token,
                    user_id=user_id,
                    auth_type=auth_type,
                    sesskey=sesskey,
                )
                if courses:
                    cache.set(site_url, user_id, "courses", courses, ttl_seconds=300.0)
            except MoodleAuthError as exc:
                if exc.error_code == "upstream_blocked":
                    if not refresh:
                        saved = store.load_user_grades(site_url or "", user_id)
                        if saved:
                            return GradeOverviewResponse(courses=[CourseGrades(**c) for c in saved])
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=exc.message,
                    )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail=exc.message,
                )
            except MoodleException as exc:
                if not refresh:
                    saved = store.load_user_grades(site_url or "", user_id)
                    if saved:
                        return GradeOverviewResponse(courses=[CourseGrades(**c) for c in saved])
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Moodle error fetching user courses for grades: {exc.message}",
                )
        target_courses = courses

    sem = asyncio.Semaphore(5)
    blocked_errors: List[str] = []
    auth_errors: List[str] = []
    supports_http_client = "http_client" in inspect.signature(client.get_user_grades).parameters

    async def _fetch_course_grade(course: Dict[str, Any], shared_http: httpx.AsyncClient) -> CourseGrades:
        cid = int(course["id"])
        cname = course.get("fullname", f"Course #{cid}")
        if not refresh:
            cached_cg = cache.get(site_url, user_id, "grades", str(cid))
            if cached_cg is not None:
                return cached_cg

        async with sem:
            try:
                kwargs: Dict[str, Any] = {
                    "token": token,
                    "course_id": cid,
                    "user_id": user_id,
                    "auth_type": auth_type,
                    "sesskey": sesskey,
                }
                if supports_http_client:
                    kwargs["http_client"] = shared_http
                res = await client.get_user_grades(**kwargs)
                user_grades = res.get("usergrades", [])
                items: List[GradeItem] = []
                if user_grades:
                    for raw_item in user_grades[0].get("gradeitems", []):
                        item_name = raw_item.get("itemname") or ("Course Total" if raw_item.get("itemtype") == "course" else "Item")
                        raw_grade = raw_item.get("gradeformatted")
                        if raw_grade is None:
                            raw_grade = raw_item.get("graderaw")
                        items.append(
                            GradeItem(
                                id=raw_item.get("id"),
                                itemname=item_name,
                                itemtype=raw_item.get("itemtype"),
                                gradeformatted=str(raw_grade) if raw_grade is not None else None,
                                grademin=raw_item.get("grademin"),
                                grademax=raw_item.get("grademax"),
                                percentageformatted=raw_item.get("percentageformatted"),
                                feedback=raw_item.get("feedback"),
                            )
                        )
                cg = CourseGrades(course_id=cid, course_fullname=cname, grade_items=items)
                if items:
                    cache.set(site_url, user_id, "grades", cg, key=str(cid), ttl_seconds=300.0)
                return cg
            except MoodleAuthError as exc:
                if exc.error_code == "upstream_blocked":
                    blocked_errors.append(exc.message)
                    return CourseGrades(course_id=cid, course_fullname=cname, grade_items=[])
                auth_errors.append(exc.message)
                return CourseGrades(course_id=cid, course_fullname=cname, grade_items=[])
            except MoodleException as exc:
                blocked_errors.append(exc.message)
                return CourseGrades(course_id=cid, course_fullname=cname, grade_items=[])
            except Exception as exc:
                blocked_errors.append(str(exc) or "Failed to load grades.")
                return CourseGrades(course_id=cid, course_fullname=cname, grade_items=[])

    async with httpx.AsyncClient(timeout=client.timeout, follow_redirects=False) as shared_http:
        course_grades_list = list(await asyncio.gather(*(_fetch_course_grade(c, shared_http) for c in target_courses)))

    non_empty = [cg.model_dump() for cg in course_grades_list if cg.grade_items]
    if non_empty:
        try:
            store.save_course_grades(site_url or "", user_id, non_empty)
        except Exception:
            pass
    elif target_courses:
        if auth_errors and not blocked_errors:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=auth_errors[0],
            )
        if blocked_errors:
            if not refresh:
                saved = store.load_user_grades(site_url or "", user_id)
                if course_id is not None:
                    saved = [c for c in saved if int(c.get("course_id", 0)) == int(course_id)]
                if saved:
                    return GradeOverviewResponse(courses=[CourseGrades(**c) for c in saved])
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=blocked_errors[0],
            )
        if auth_errors:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=auth_errors[0],
            )

    return GradeOverviewResponse(courses=course_grades_list)


class BrowserCourseGradeInput(BaseModel):
    course_id: int
    course_fullname: str = ""
    grade_items: Optional[List[Dict[str, Any]]] = None
    report_html: Optional[str] = None


class BrowserGradesParseRequest(BaseModel):
    courses: List[BrowserCourseGradeInput]


@router.post("/from-browser", response_model=GradeOverviewResponse)
async def parse_grades_from_browser(
    req: BrowserGradesParseRequest,
    session: Dict[str, Any] = Depends(get_current_user_session),
):
    """Parse Moodle grade report HTML or AJAX items fetched inside the user's browser when VM is blocked."""
    client = MoodleClient(base_url=session.get("site_url"))
    results: List[CourseGrades] = []
    for entry in req.courses:
        raw_items: List[Dict[str, Any]] = []
        if entry.grade_items:
            raw_items = entry.grade_items
        elif entry.report_html:
            if client._looks_like_login_html(entry.report_html):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Moodle session expired.")
            raw_items = client._parse_user_grades_html(entry.report_html)

        items: List[GradeItem] = []
        for raw_item in raw_items:
            item_name = raw_item.get("itemname") or ("Course Total" if raw_item.get("itemtype") == "course" else "Item")
            raw_grade = raw_item.get("gradeformatted")
            if raw_grade is None:
                raw_grade = raw_item.get("graderaw")
            items.append(
                GradeItem(
                    id=raw_item.get("id"),
                    itemname=item_name,
                    itemtype=raw_item.get("itemtype"),
                    gradeformatted=str(raw_grade) if raw_grade is not None else None,
                    grademin=raw_item.get("grademin"),
                    grademax=raw_item.get("grademax"),
                    percentageformatted=raw_item.get("percentageformatted"),
                    feedback=raw_item.get("feedback"),
                )
            )
        results.append(
            CourseGrades(
                course_id=entry.course_id,
                course_fullname=entry.course_fullname or f"Course #{entry.course_id}",
                grade_items=items,
            )
        )
    non_empty = [cg.model_dump() for cg in results if cg.grade_items]
    if non_empty:
        cache = get_academic_cache()
        site_url = session.get("site_url") or ""
        uid = session["user_id"]
        for cg in results:
            if cg.grade_items:
                cache.set(site_url, uid, "grades", cg, key=str(cg.course_id), ttl_seconds=300.0)
        try:
            get_workspace_store().save_course_grades(site_url, uid, non_empty)
        except Exception:
            pass
    return GradeOverviewResponse(courses=results)
