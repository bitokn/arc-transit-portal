"""FastAPI application for the private Edmonton Arc Transit Portal."""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import secrets
import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from html import escape
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.arc_client import ArcFormatError
from app.auth import AuthManager
from app.calendar_render import (
    build_month_calendar_payload,
    build_month_calendar_payload_from_rides,
    render_calendar_png,
)
from app.config import Settings, load_settings
from app.db import Database
from app.gtfs import GTFSError, get_cache_status, load_all_patterns
from app.legacy_import import (
    import_corrections_csv,
    import_legacy_bundle_json,
    import_legacy_month_csv,
)
from app.limits import (
    FORM_OVERHEAD_BYTES,
    MAX_OTHER_BODY_BYTES,
    MAX_UPLOAD_BYTES,
    BodyLimitMiddleware,
    read_upload,
)
from app.ride_rules import InvalidEdit
from app.sync_service import (
    check_myarc_cooldown,
    clear_myarc_cooldown,
    compute_default_fetch_range,
    format_ride_line,
    ingest_arc_csv,
    parse_arc_csv_stateless,
    refresh_queue_analysis,
    run_arc_fetch_sync,
)
from app.widget import build_widget_payload, render_widget_calendar_strip_png

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

PUBLIC_MAX_UPLOAD_BYTES = MAX_UPLOAD_BYTES
PUBLIC_RATE_LIMIT_REQUESTS = 30
PUBLIC_RATE_LIMIT_WINDOW_SECONDS = 60.0
PUBLIC_MAX_PNG_RIDES = 500
PUBLIC_MAX_PNG_ROUTES = 60  # each one adds a legend row, so this bounds the image height
PUBLIC_MAX_JOBS = 2
PUBLIC_MAX_TRACKED_CLIENTS = 5000

_WIDGET_TOKEN_IN_URL = re.compile(r"([?&]token=)[^&\s]+")

# Google's error codes look like "access_denied". Anything else in ?error= did not come from Google.
_OAUTH_ERROR_CODE = re.compile(r"[a-z_]{1,64}")


class _HideWidgetToken(logging.Filter):
    """Widget apps such as KWGT load a plain URL, so the token is part of it. The access log would
    keep it for anyone who reads the log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _WIDGET_TOKEN_IN_URL.sub(r"\1***", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


_hide_widget_token = _HideWidgetToken()


class FetchSyncRequest(BaseModel):
    date_from: str | None = None
    date_to: str | None = None
    refresh_gtfs: bool = False
    auto_pick_first: bool = False
    allow_time_shift: bool = False


class DisambiguateRequest(BaseModel):
    route: str
    direction: str


class RidePatchRequest(BaseModel):
    """Only the fields that are sent change. Null or "" clears one."""

    route: str | None = None
    direction: str | None = None
    entry_stop: str | None = None
    exit_stop: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    note: str | None = None
    status: (
        Literal["confirmed", "needs_disambiguation", "needs_review", "incomplete", "deleted"] | None
    ) = None


class DeleteRideRequest(BaseModel):
    note: str = ""


class PublicRide(BaseModel):
    """The ride fields the calendar image uses. Anything else a client sends is ignored."""

    start_time: str = Field(max_length=40)
    route: str | None = Field(None, max_length=80)
    direction: str | None = Field(None, max_length=80)
    status: str | None = Field(None, max_length=40)


class PublicRenderPngRequest(BaseModel):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    rides: list[PublicRide] = Field(default_factory=list, max_length=PUBLIC_MAX_PNG_RIDES)


def _message_page(
    title: str, text: str, *links: tuple[str, str], status_code: int
) -> HTMLResponse:
    """Small HTML page. Every value is escaped here, so callers can pass outside text safely."""
    link_html = "".join(
        f'<p><a href="{escape(href)}">{escape(label)}</a></p>' for href, label in links
    )
    return HTMLResponse(
        f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{escape(title)}</title>'
        f"<h1>{escape(title)}</h1><p>{escape(text)}</p>{link_html}</html>",
        status_code=status_code,
    )


def _parse_optional_date(raw: str | None) -> dt.date | None:
    if not raw or not raw.strip():
        return None
    try:
        return dt.date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid date '{raw}'. Use YYYY-MM-DD.") from exc


def _rides_to_csv_bytes(rides: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Route",
            "Direction",
            "Entry Stop",
            "Exit Stop",
            "Start Time",
            "End Time",
            "Duration",
            "Is Guessed",
            "Status",
            "Note",
        ]
    )
    for r in rides:
        dur = (
            str(dt.timedelta(seconds=r["duration_seconds"]))
            if r.get("duration_seconds") is not None
            else "Unknown"
        )
        writer.writerow(
            [
                r.get("route") or "Unknown Route",
                r.get("direction") or "Unknown Dir",
                r["entry_stop"],
                r.get("exit_stop") or "Unknown",
                r["start_time"],
                r.get("end_time") or "Unknown",
                dur,
                "True" if r["is_guessed"] else "False",
                r["status"],
                r.get("note", ""),
            ]
        )
    return buf.getvalue().encode("utf-8")


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    if cfg.myarc_email and not cfg.myarc_owner_emails and not cfg.allow_dev_auth:
        logger.warning("MYARC_OWNER_EMAILS is not set, so nobody can start a myarc.ca sync.")
    logging.getLogger("uvicorn.access").addFilter(_hide_widget_token)
    db = Database(cfg.db_path)
    auth = AuthManager(cfg, db)

    app = FastAPI(
        title="Arc Transit Portal",
        description="Private Edmonton Arc Card & ETS GTFS trip reconstruction portal",
        version="1.0.0",
    )
    upload_paths = ("/api/public/parse", "/api/sync/upload", "/api/import/legacy")
    app.add_middleware(
        BodyLimitMiddleware,
        default=MAX_OTHER_BODY_BYTES,
        by_path=dict.fromkeys(upload_paths, MAX_UPLOAD_BYTES + FORM_OVERHEAD_BYTES),
    )

    @app.exception_handler(InvalidEdit)
    def refuse_edit(_request: Request, exc: InvalidEdit) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    app.state.settings = cfg
    app.state.db = db
    app.state.auth = auth

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def current_user(request: Request) -> dict[str, Any]:
        return auth.require_user(request)

    def current_myarc_owner(request: Request) -> dict[str, Any]:
        return auth.require_myarc_owner(request)

    def widget_owner() -> dict[str, Any] | None:
        """The account that WIDGET_TOKEN opens: the owner's, never someone else's."""
        if cfg.myarc_owner_emails:
            emails = sorted(cfg.myarc_owner_emails)
        elif cfg.allow_dev_auth:
            emails = [cfg.dev_auth_email]
        elif len(cfg.allowed_google_emails) == 1:
            emails = list(cfg.allowed_google_emails)
        else:
            emails = []
        accounts = map(db.get_user_by_email, emails)
        return next((account for account in accounts if account), None)

    def current_widget_user(request: Request) -> dict[str, Any]:
        # 1. Accept signed-in session cookie if present
        user = auth.get_current_user(request)
        if user:
            return user

        # 2. Otherwise require WIDGET_TOKEN via Authorization: Bearer or ?token=
        expected = cfg.widget_token
        if not expected:
            raise HTTPException(
                status_code=401,
                detail="Authentication required. Sign in or configure WIDGET_TOKEN.",
            )

        provided = ""
        auth_header = request.headers.get("authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            provided = auth_header[7:].strip()
        if not provided:
            provided = request.query_params.get("token", "").strip()

        if not provided or not secrets.compare_digest(provided, expected):
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing widget token.",
            )

        owner = widget_owner()
        if not owner:
            raise HTTPException(
                status_code=404,
                detail="The owner has no account yet. Set MYARC_OWNER_EMAILS and sign in once.",
            )
        return owner

    # Simple per-IP sliding-window rate limiter for unauthenticated /api/public/* endpoints
    public_rate_hits: dict[tuple[str, str], list[float]] = defaultdict(list)

    def enforce_public_rate_limit(
        request: Request,
        *,
        bucket: str = "default",
        limit: int = PUBLIC_RATE_LIMIT_REQUESTS,
    ) -> None:
        # uvicorn --proxy-headers already resolved the real client. Reading X-Forwarded-For here
        # would trust whatever the visitor typed into it.
        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        cutoff = now - PUBLIC_RATE_LIMIT_WINDOW_SECONDS
        key = (bucket, client_ip)
        recent = [t for t in public_rate_hits[key] if t > cutoff]
        if len(recent) >= limit:
            public_rate_hits[key] = recent
            raise HTTPException(
                status_code=429,
                detail="Too many requests. Please wait a minute and try again.",
            )
        recent.append(now)
        public_rate_hits[key] = recent
        if len(public_rate_hits) > PUBLIC_MAX_TRACKED_CLIENTS:
            for old_key in [k for k, hits in public_rate_hits.items() if hits[-1] <= cutoff]:
                del public_rate_hits[old_key]

    public_jobs = threading.BoundedSemaphore(PUBLIC_MAX_JOBS)

    @contextmanager
    def public_job() -> Iterator[None]:
        """Limits how much memory and CPU visitors can use at once. Extra requests get a 503."""
        if not public_jobs.acquire(blocking=False):
            raise HTTPException(
                status_code=503,
                detail="The converter is busy. Please try again in a few seconds.",
                headers={"Retry-After": "5"},
            )
        try:
            yield
        finally:
            public_jobs.release()

    # --- Health, Root & Public Zero-Login Converter ---

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        index_path = STATIC_DIR / "index.html"
        return HTMLResponse(index_path.read_text(encoding="utf-8"))

    @app.get("/try", response_class=HTMLResponse)
    def public_try() -> HTMLResponse:
        try_path = STATIC_DIR / "try.html"
        return HTMLResponse(try_path.read_text(encoding="utf-8"))

    @app.get("/widget", response_class=HTMLResponse)
    def widget_page() -> HTMLResponse:
        widget_path = STATIC_DIR / "widget.html"
        return HTMLResponse(widget_path.read_text(encoding="utf-8"))

    @app.get("/api/widget")
    def api_widget(
        days: int = Query(5, ge=1, le=7),
        recent: int = Query(6, ge=1, le=20),
        user: dict[str, Any] = Depends(current_widget_user),
    ) -> dict[str, Any]:
        return build_widget_payload(
            db,
            user["id"],
            today=cfg.today_local(),
            days=days,
            recent_limit=recent,
        )

    @app.get("/api/widget/calendar.png")
    def api_widget_calendar_png(
        days: int = Query(5, ge=1, le=7),
        user: dict[str, Any] = Depends(current_widget_user),
    ) -> Response:
        payload = build_widget_payload(
            db,
            user["id"],
            today=cfg.today_local(),
            days=days,
        )
        png_bytes = render_widget_calendar_strip_png(payload)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Content-Disposition": f'inline; filename="widget_calendar_{days}d.png"',
                "Cache-Control": "no-store",
            },
        )

    # Upload endpoints are plain functions on purpose: FastAPI runs them in a worker thread, so a
    # long import cannot freeze the server for everyone else.
    @app.post("/api/public/parse")
    def api_public_parse(
        request: Request,
        file: UploadFile = File(...),
        auto_pick_first: bool = Form(False),
        infer_missing_taps: bool = Form(False),
    ) -> dict[str, Any]:
        """Stateless Arc CSV parser & ETS route matcher — no login, no DB writes."""
        enforce_public_rate_limit(
            request,
            bucket="infer" if infer_missing_taps else "default",
            limit=6 if infer_missing_taps else PUBLIC_RATE_LIMIT_REQUESTS,
        )
        content = read_upload(file)
        with public_job():
            try:
                # Visitors must never start the 22 MB feed download; the owner's syncs refresh it.
                patterns, _ = load_all_patterns(
                    cfg.gtfs_cache_dir, today=cfg.today_local(), allow_download=False
                )
                return parse_arc_csv_stateless(
                    content,
                    patterns,
                    source_name=file.filename or "uploaded_arc.csv",
                    auto_pick_first=auto_pick_first,
                    infer_missing_taps=infer_missing_taps,
                    gtfs_zip_path=(
                        cfg.gtfs_cache_dir / "GTFS.zip" if infer_missing_taps else None
                    ),
                )
            except GTFSError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except csv.Error as exc:
                raise HTTPException(
                    status_code=400, detail="This file is not a readable CSV export."
                ) from exc
            except ArcFormatError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/public/render-png")
    def api_public_render_png(
        request: Request,
        body: PublicRenderPngRequest,
    ) -> Response:
        """Stateless Matplotlib-style PNG calendar renderer for the public /try tool."""
        enforce_public_rate_limit(request)
        if len({(r.route, r.direction) for r in body.rides}) > PUBLIC_MAX_PNG_ROUTES:
            raise HTTPException(
                status_code=400, detail=f"Too many routes (maximum {PUBLIC_MAX_PNG_ROUTES})."
            )
        with public_job():
            payload = build_month_calendar_payload_from_rides(
                [r.model_dump() for r in body.rides], body.year, body.month
            )
            png_bytes = render_calendar_png(payload)
        filename = f"{body.year:04d}_{body.month:02d}.png"
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    # --- Auth ---

    @app.get("/api/me")
    def api_me(request: Request) -> dict[str, Any]:
        user = auth.get_current_user(request)
        can_fetch = auth.is_myarc_owner(user)
        return {
            "authenticated": user is not None,
            "user": (
                {
                    "id": user["id"],
                    "email": user["email"],
                    "display_name": user["display_name"],
                }
                if user
                else None
            ),
            "google_oauth_configured": cfg.google_oauth_configured,
            "dev_auth_enabled": cfg.allow_dev_auth,
            "myarc_configured": bool(cfg.myarc_email and cfg.myarc_password) if can_fetch else False,
            "can_fetch_myarc": can_fetch,
            "local_tz": cfg.local_tz_name,
        }

    @app.get("/auth/login")
    def auth_login() -> Response:
        resp = RedirectResponse(url="/", status_code=302)
        target_url = auth.build_google_login_redirect(resp)
        resp.headers["location"] = target_url
        return resp

    @app.get("/auth/callback")
    async def auth_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> Response:
        if error:
            code_shown = error if _OAUTH_ERROR_CODE.fullmatch(error) else "unknown_error"
            return _message_page(
                "Sign-in cancelled",
                f"Google returned: {code_shown}",
                ("/", "Back to portal"),
                status_code=400,
            )
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing code or state parameter.")

        try:
            user = await auth.complete_google_callback(request, code, state)
        except HTTPException as exc:
            if exc.status_code == 403:
                return _message_page(
                    "Access Restricted",
                    str(exc.detail),
                    ("/try", "Convert your own Arc CSV without signing in"),
                    ("/", "Back"),
                    status_code=403,
                )
            raise

        resp = RedirectResponse(url="/", status_code=302)
        auth.set_session_cookie(resp, user)
        return resp

    @app.post("/auth/dev-login")
    def auth_dev_login(request: Request, response: Response) -> dict[str, Any]:
        # A forwarded request came through a proxy, so this server is exposed whatever BASE_URL says.
        if not cfg.allow_dev_auth or "x-forwarded-for" in request.headers:
            raise HTTPException(status_code=403, detail="Dev auth is disabled.")
        user = db.upsert_user(cfg.dev_auth_email, display_name="Local Owner")
        auth.set_session_cookie(response, user)
        return {"ok": True, "email": user["email"]}

    @app.post("/auth/logout")
    def auth_logout(response: Response) -> dict[str, bool]:
        auth.clear_session_cookie(response)
        return {"ok": True}

    # --- Dashboard Overview / Status ---

    @app.get("/api/overview")
    def api_overview(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        today = cfg.today_local()
        default_from, default_to = compute_default_fetch_range(db, user["id"], today)
        can_fetch = auth.is_myarc_owner(user)
        cooldown = check_myarc_cooldown(db) if can_fetch else None
        gtfs_status = get_cache_status(cfg.gtfs_cache_dir, today)
        return {
            "today": today.isoformat(),
            "local_tz": cfg.local_tz_name,
            "default_fetch_from": default_from.isoformat(),
            "default_fetch_to": default_to.isoformat(),
            "can_fetch_myarc": can_fetch,
            "myarc_configured": bool(cfg.myarc_email and cfg.myarc_password) if can_fetch else False,
            "myarc_cooldown_until": cooldown.isoformat() if cooldown else None,
            "stats": db.get_summary_stats(user["id"]),
            "months": db.list_months(user["id"]),
            "gtfs": {
                "has_zip": gtfs_status.has_zip,
                "has_patterns": gtfs_status.has_patterns,
                "feed_version": gtfs_status.feed_version,
                "feed_start_date": gtfs_status.feed_start_date,
                "feed_end_date": gtfs_status.feed_end_date,
                "age_days": gtfs_status.age_days,
                "is_stale": gtfs_status.is_stale,
                "pattern_count": gtfs_status.pattern_count,
            },
        }

    # --- Sync ('transit' runs) ---

    @app.post("/api/sync/fetch")
    def api_sync_fetch(
        body: FetchSyncRequest,
        user: dict[str, Any] = Depends(current_myarc_owner),
    ) -> dict[str, Any]:
        date_from = _parse_optional_date(body.date_from)
        date_to = _parse_optional_date(body.date_to)
        try:
            run = run_arc_fetch_sync(
                db,
                cfg,
                user["id"],
                date_from=date_from,
                date_to=date_to,
                refresh_gtfs=body.refresh_gtfs,
                auto_pick_first=body.auto_pick_first,
                allow_time_shift=body.allow_time_shift,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"run": run}

    @app.post("/api/sync/upload")
    def api_sync_upload(
        file: UploadFile = File(...),
        refresh_gtfs: bool = Form(False),
        auto_pick_first: bool = Form(False),
        allow_time_shift: bool = Form(False),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        content = read_upload(file)
        run = ingest_arc_csv(
            db,
            cfg,
            user["id"],
            content,
            trigger_type="arc_upload",
            source_name=file.filename or "uploaded_arc.csv",
            refresh_gtfs=refresh_gtfs,
            auto_pick_first=auto_pick_first,
            allow_time_shift=allow_time_shift,
        )
        return {"run": run}

    @app.post("/api/sync/reset-cooldown")
    def api_reset_cooldown(user: dict[str, Any] = Depends(current_myarc_owner)) -> dict[str, bool]:
        clear_myarc_cooldown(db)
        return {"ok": True}

    @app.get("/api/runs")
    def api_runs(
        limit: int = Query(15, ge=1, le=100),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        return {"runs": db.list_sync_runs(user["id"], limit=limit)}

    # --- Queue & Rides ---

    @app.get("/api/queue")
    def api_queue(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {"rides": db.list_queue_rides(user["id"])}

    @app.get("/api/rides")
    def api_rides(
        month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
        status_filter: str | None = Query(None, alias="status"),
        include_deleted: bool = Query(False),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        rides = db.list_rides(
            user["id"],
            month=month,
            status=status_filter,
            include_deleted=include_deleted,
            order_desc=False,
        )
        return {"rides": rides, "count": len(rides)}

    @app.get("/api/rides/text")
    def api_rides_text(
        month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
        user: dict[str, Any] = Depends(current_user),
    ) -> Response:
        rides = db.list_rides(user["id"], month=month, include_deleted=False, order_desc=False)
        text = "\n".join(format_ride_line(r) for r in rides) + ("\n" if rides else "")
        return Response(content=text, media_type="text/plain; charset=utf-8")

    @app.post("/api/rides/{ride_id}/disambiguate")
    def api_disambiguate(
        ride_id: int,
        body: DisambiguateRequest,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        updated = db.update_ride(
            user["id"],
            ride_id,
            {"route": body.route, "direction": body.direction, "status": "confirmed"},
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Ride not found.")
        refresh_queue_analysis(db, user["id"])
        return {"ride": updated}

    @app.post("/api/rides/{ride_id}/apply-suggestion")
    def api_apply_suggestion(
        ride_id: int,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        ride = db.get_ride(user["id"], ride_id)
        if not ride:
            raise HTTPException(status_code=404, detail="Ride not found.")
        sugg = ride.get("suggested_exit")
        if not sugg:
            raise HTTPException(status_code=400, detail="No exit suggestion available for this ride.")
        start = dt.datetime.fromisoformat(ride["start_time"])  # may have been corrected since
        updated = db.update_ride(
            user["id"],
            ride_id,
            {
                "route": sugg["route"],
                "direction": sugg["direction"],
                "exit_stop": sugg["exit_stop"],
                "end_time": (start + dt.timedelta(seconds=sugg["duration_seconds"])).isoformat(),
                "is_guessed": True,
                "status": "confirmed",
            },
        )
        refresh_queue_analysis(db, user["id"])
        return {"ride": updated}

    @app.patch("/api/rides/{ride_id}")
    def api_patch_ride(
        ride_id: int,
        body: RidePatchRequest,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        changes = body.model_dump(exclude_unset=True)
        if changes.get("status", "") is None:
            del changes["status"]
        updated = db.update_ride(user["id"], ride_id, changes)
        if not updated:
            raise HTTPException(status_code=404, detail="Ride not found.")
        refresh_queue_analysis(db, user["id"])
        return {"ride": updated}

    @app.delete("/api/rides/{ride_id}")
    def api_delete_ride(
        ride_id: int,
        note: str = Query(""),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        updated = db.soft_delete_ride(user["id"], ride_id, note=note)
        if not updated:
            raise HTTPException(status_code=404, detail="Ride not found.")
        refresh_queue_analysis(db, user["id"])
        return {"ride": updated}

    @app.post("/api/rides/{ride_id}/restore")
    def api_restore_ride(
        ride_id: int,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        restored = db.restore_ride(user["id"], ride_id)
        if not restored:
            raise HTTPException(status_code=404, detail="Ride not found.")
        refresh_queue_analysis(db, user["id"])
        return {"ride": restored}

    # --- Calendar & Exports ---

    @app.get("/api/calendar/{year}/{month}")
    def api_calendar(
        year: int,
        month: int,
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        if not (1 <= month <= 12) or not (2000 <= year <= 2100):
            raise HTTPException(status_code=400, detail="Invalid year or month.")
        return build_month_calendar_payload(db, user["id"], year, month)

    @app.get("/api/export/png/{year}/{month}")
    def api_export_png(
        year: int,
        month: int,
        user: dict[str, Any] = Depends(current_user),
    ) -> Response:
        if not (1 <= month <= 12) or not (2000 <= year <= 2100):
            raise HTTPException(status_code=400, detail="Invalid year or month.")
        payload = build_month_calendar_payload(db, user["id"], year, month)
        png_bytes = render_calendar_png(payload)
        filename = f"{year:04d}_{month:02d}.png"
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    @app.get("/api/export/csv")
    def api_export_csv(
        month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
        user: dict[str, Any] = Depends(current_user),
    ) -> StreamingResponse:
        rides = db.list_rides(user["id"], month=month, include_deleted=False, order_desc=False)
        csv_bytes = _rides_to_csv_bytes(rides)
        fname = f"{month.replace('-', '_')}.csv" if month else "all_transit_rides.csv"
        return StreamingResponse(
            io.BytesIO(csv_bytes),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    # --- GTFS Cache ---

    @app.get("/api/gtfs/status")
    def api_gtfs_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        s = get_cache_status(cfg.gtfs_cache_dir, cfg.today_local())
        return {
            "has_zip": s.has_zip,
            "has_patterns": s.has_patterns,
            "feed_version": s.feed_version,
            "feed_start_date": s.feed_start_date,
            "feed_end_date": s.feed_end_date,
            "age_days": s.age_days,
            "is_stale": s.is_stale,
            "pattern_count": s.pattern_count,
        }

    @app.post("/api/gtfs/refresh")
    def api_gtfs_refresh(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            patterns, meta = load_all_patterns(
                cfg.gtfs_cache_dir, refresh=True, today=cfg.today_local()
            )
        except GTFSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {
            "ok": True,
            "feed_version": meta.get("feed_version"),
            "feed_end_date": meta.get("feed_end_date"),
            "pattern_count": len(patterns),
        }

    # --- Legacy Importer ---

    @app.post("/api/import/legacy")
    def api_import_legacy(
        file: UploadFile = File(...),
        kind: str = Form("auto"),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        content = read_upload(file)
        fname = (file.filename or "").lower()

        run_id = db.create_sync_run(
            user["id"],
            trigger_type="legacy_import",
            source_name=file.filename or "legacy_upload",
        )
        try:
            if kind == "json" or (kind == "auto" and fname.endswith(".json")):
                stats = import_legacy_bundle_json(db, user["id"], content)
            elif kind == "corrections" or (kind == "auto" and "correction" in fname):
                stats = import_corrections_csv(db, user["id"], content)
            else:
                stats = import_legacy_month_csv(db, user["id"], content)
            refresh_queue_analysis(db, user["id"])

            summary = (
                f"Legacy import ({file.filename}): {stats.imported} imported, "
                f"{stats.skipped_duplicates} duplicates skipped, "
                f"{stats.flagged_incomplete} incomplete, {stats.flagged_review} need review"
                + (f", {stats.corrections_applied} corrections applied" if stats.corrections_applied else "")
                + "".join(f"\nSkipped: {error}" for error in stats.errors)
            )
            run = db.finish_sync_run(
                run_id,
                status="ok",
                added_count=stats.imported,
                skipped_count=stats.skipped_duplicates,
                review_count=stats.flagged_incomplete + stats.flagged_review,
                summary_text=summary,
            )
            return {"stats": stats.to_dict(), "run": run}
        except Exception as exc:
            db.finish_sync_run(
                run_id, status="error", summary_text=f"Import failed: {exc}", error_message=str(exc)
            )
            raise HTTPException(status_code=400, detail=f"Legacy import failed: {exc}") from exc

    return app


app = create_app()
