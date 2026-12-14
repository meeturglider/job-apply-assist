from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import secrets
import shutil
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import (
    CSRF_HEADER,
    MAX_API_TOKENS,
    Account,
    AccountStore,
    SessionManager,
    clear_session_cookies,
    set_session_cookies,
)
from app.config import Settings, settings
from app.jd.analyze import analyze_job
from app.jd.fetcher import FetchError, validate_url
from app.jobs import JobsError, jobs_enabled, search_recent_jobs
from app.llm import ClaudeClient, LLMError, OllamaClient, anthropic_key_looks_valid, build_llm
from app.matching.scorer import analyze_match
from app.model_keys import load_cipher
from app.models import (
    ExternalJob,
    ExternalVerification,
    QuickFit,
    TailoredResume,
    TrackerStatus,
)
from app.oauth import (
    OAUTH_STATE_COOKIE,
    STATE_TTL_SECONDS,
    OAuthError,
    authorization_url,
    consume_state,
    enabled_providers,
    fetch_identity,
    issue_state,
)
from app.profile.documents import MAX_FILE_BYTES, ResumeFileError, extract_resume_text
from app.profile.master_resume import EMAIL_RE, parse_master_resume
from app.service import ApplicationService
from app.workspaces import account_data_dir, build_account_workspace

WEB_DIR = Path(__file__).parent / "web"
STATIC_DIR = WEB_DIR / "static"
logger = logging.getLogger(__name__)


class AnalyzeRequest(BaseModel):
    url: str = Field(default="", max_length=2048)
    text: str = Field(default="", max_length=100_000)
    company: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=200)
    profile_urls: list[str] = Field(default_factory=list, max_length=5)
    application_id: str = Field(default="", max_length=120)


class JobScoreRequest(BaseModel):
    url: str = Field(default="", max_length=2048)
    text: str = Field(default="", max_length=100_000)
    company: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=200)


def _http_url(value: str, *, required: bool) -> str:
    cleaned = value.strip()
    if not cleaned and not required:
        return ""
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("Must be an http or https URL.")
    return cleaned


class ApiTokenCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class ModelKeyRequest(BaseModel):
    api_key: str = Field(min_length=1, max_length=400)


class IntegrationJobRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    company: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=200)
    location: str = Field(default="", max_length=200)
    posted_at: str = Field(default="", max_length=40)
    requisition_id: str = Field(default="", max_length=120)
    verification: ExternalVerification = "unverified"
    verification_note: str = Field(default="", max_length=1000)
    checked_url: str = Field(default="", max_length=2048)
    fit_notes: str = Field(default="", max_length=4000)
    source: str = Field(default="jobscout", pattern=r"^[a-z0-9_-]{1,40}$")

    @field_validator("url")
    @classmethod
    def _valid_url(cls, value: str) -> str:
        return _http_url(value, required=True)

    @field_validator("checked_url")
    @classmethod
    def _valid_checked_url(cls, value: str) -> str:
        return _http_url(value, required=False)


class ApplicationDetailsRequest(BaseModel):
    company: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=200)
    source_url: str = Field(default="", max_length=2048)


class ResumeUploadRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1_000_000)
    filename: str = Field(default="uploaded_resume.md", max_length=200)


class ResumeFileRequest(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    # Base64 of a file up to MAX_FILE_BYTES (4 characters per 3 bytes, plus padding).
    data_base64: str = Field(min_length=4, max_length=(MAX_FILE_BYTES * 4) // 3 + 4)


RESUME_EXTRACT_TIMEOUT_SECONDS = 20.0


class DismissRequest(BaseModel):
    dismissed: bool = True


# Statuses where the user has not worked on a job yet (no analysis was produced).
_UNTOUCHED_STATUSES = {"draft", "needs_paste", "error"}


def _hidden_removed_job(record: Any) -> bool:
    """A removed JobScout job stays out of history unless the user worked on it."""
    external = record.external
    return bool(
        external is not None
        and external.dismissed_at is not None
        and record.status in _UNTOUCHED_STATUSES
        and not record.score
    )


class NoteInput(BaseModel):
    target: str = Field(min_length=1, max_length=1000)
    text: str = Field(min_length=10, max_length=2000)


class NotesRequest(BaseModel):
    notes: list[NoteInput] = Field(default_factory=list, max_length=25)


def _validated_email(value: str) -> str:
    email = value.strip()
    if (
        len(email) < 3
        or len(email) > 320
        or "@" not in email
        or email.startswith("@")
        or email.endswith("@")
        or any(character.isspace() for character in email)
    ):
        raise ValueError("Enter a valid email address.")
    return email


class DeleteAccountRequest(BaseModel):
    confirm_email: str = Field(min_length=3, max_length=320)


class AccountRequest(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return _validated_email(value)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        if len(value) < 8 or len(value) > 200:
            raise ValueError("Use a password of at least 8 characters.")
        return value


class RecoveryResetRequest(BaseModel):
    email: str
    recovery_code: str = Field(min_length=12, max_length=40)
    new_password: str = Field(min_length=8, max_length=200)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return _validated_email(value)


class ContactRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    name: str = Field(default="", max_length=120)


class OutreachRequest(BaseModel):
    contact_email: str = Field(default="", max_length=320)
    user_note: str = Field(default="", max_length=1000)


class CoverLetterEdit(BaseModel):
    text: str = Field(min_length=1, max_length=20000)


class TrackerRequest(BaseModel):
    status: TrackerStatus


def _configure_logging(level: str) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level.upper(),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    else:
        root.setLevel(level.upper())


def _request_id(request: Request) -> str:
    candidate = request.headers.get("x-request-id", "").strip()
    if (
        candidate
        and len(candidate) <= 64
        and all(character.isalnum() or character in "-_." for character in candidate)
    ):
        return candidate
    return uuid.uuid4().hex[:12]


INTEGRATION_PREFIX = "/api/integrations/"
_INTEGRATION_SCORE_FIELDS = (
    "score",
    "label",
    "provisional",
    "extraction_method",
    "matched_skills",
    "partial_skills",
    "missing_must_have",
    "missing_nice_to_have",
    "warnings",
)


def _bearer_token(request: Request) -> str:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.casefold() == "bearer" else ""


def _basic_auth_valid(request: Request, password: str) -> bool:
    header = request.headers.get("authorization", "").strip()
    scheme, _, token = header.partition(" ")
    if scheme.casefold() != "basic" or not token.strip():
        return False
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    _, separator, supplied = decoded.partition(":")
    return bool(separator) and secrets.compare_digest(supplied, password)


def _client_key(request: Request, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers:
        forwarded = request.headers.get("cf-connecting-ip", "").strip()
        if not forwarded:
            forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded and len(forwarded) <= 64:
            return forwarded
    return request.client.host if request.client else "unknown"


def _error_code(status_code: int) -> str:
    return {
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "payload_too_large",
        422: "validation_error",
        429: "rate_limited",
    }.get(status_code, "request_error")


def _clean_profile_urls(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    for value in values:
        if not value.strip():
            continue
        try:
            url = validate_url(value)
        except FetchError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid profile URL: {exc}") from exc
        if url not in cleaned:
            cleaned.append(url)
    return cleaned


def _clean_notes(values: list[NoteInput]) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in values:
        # Never shorten the target: a note is linked to its requirement by the exact wording,
        # and requirement sentences are often longer than 120 characters.
        target = " ".join(item.target.split())
        text = " ".join(item.text.split())[:2000]
        if len(target) < 1 or len(text) < 10:
            raise HTTPException(
                status_code=422, detail="Each note needs a target and at least 10 characters."
            )
        marker = (target.casefold(), text.casefold())
        if marker in seen:
            continue
        seen.add(marker)
        cleaned.append({"target": target, "text": text})
    return cleaned


def _error_payload(request: Request, detail: Any, code: str) -> dict[str, Any]:
    return {
        "detail": detail,
        "code": code,
        "request_id": getattr(request.state, "request_id", ""),
    }


def _error_response(
    request: Request,
    status_code: int,
    detail: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    response = JSONResponse(
        status_code=status_code,
        content=_error_payload(request, detail, _error_code(status_code)),
        headers=extra_headers,
    )
    response.headers["X-Request-ID"] = request.state.request_id
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    active_settings = custom_settings or settings
    _configure_logging(active_settings.log_level)
    portal_mode = active_settings.portal_mode
    if portal_mode:
        active_settings.data_dir.mkdir(parents=True, exist_ok=True)
        accounts = AccountStore(active_settings.accounts_path)
        sessions = SessionManager(active_settings.session_ttl_minutes)
    else:
        active_settings.ensure_dirs()
        accounts = None
        sessions = None

    service = None if portal_mode else ApplicationService(active_settings)
    workspaces: dict[str, ApplicationService] = {}
    model_key_cipher, model_key_problem = load_cipher(active_settings)

    def _own_model_key(account_id: str) -> str | None:
        """The account's own Anthropic key, decrypted, or None."""
        if accounts is None or model_key_cipher is None:
            return None
        stored = accounts.get_model_key(account_id)
        if stored is None:
            return None
        return model_key_cipher.decrypt(account_id, stored.ciphertext)

    def _account_workspace(account: Account) -> ApplicationService:
        workspace = workspaces.get(account.id)
        if workspace is None:
            workspace = build_account_workspace(
                active_settings,
                account.id,
                use_master_resume=active_settings.owns_master_resume(account.email),
            )
            workspace.llm = build_llm(active_settings, _own_model_key(account.id))
            workspaces[account.id] = workspace
        return workspace

    def _workspace(request: Request) -> ApplicationService:
        if service is not None:
            return service
        session = getattr(request.state, "session", None)
        if session is None or session.workspace is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        return session.workspace

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        problems = active_settings.portal_config_problems()
        if problems:
            raise RuntimeError("Unsafe portal configuration: " + " ".join(problems))
        logger.info(
            "service_started",
            extra={
                "llm_provider": active_settings.llm_provider,
                "llm_model": build_llm(active_settings).model_name,
                "portal_mode": portal_mode,
            },
        )
        try:
            yield
        finally:
            if service is not None:
                await service.shutdown()
            for workspace in workspaces.values():
                await workspace.shutdown()

    app = FastAPI(
        title="Job Apply Assist",
        description="Local, evidence-based ATS resume tailoring",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.settings = active_settings
    app.state.accounts = accounts
    app.state.sessions = sessions
    oauth_states: dict[str, tuple[str, float]] = {}
    app.state.oauth_states = oauth_states
    jobs_cache: dict[tuple[str, str, int], tuple[float, list[Any]]] = {}
    jobs_cache_lock = asyncio.Lock()
    rate_windows: dict[str, deque[float]] = {}
    rate_lock = asyncio.Lock()

    async def _rate_limited(request: Request) -> bool:
        limit = active_settings.rate_limit_per_minute
        unsafe = request.method in {"POST", "PUT", "PATCH", "DELETE"}
        if limit <= 0 or not unsafe or not request.url.path.startswith("/api/"):
            return False
        session = getattr(request.state, "session", None)
        integration_account = getattr(request.state, "integration_account", None)
        if portal_mode and session is not None:
            key = f"user:{session.user_id}"
        elif portal_mode and integration_account is not None:
            key = f"user:{integration_account.id}"
        elif portal_mode:
            key = f"ip:{_client_key(request, active_settings.trust_proxy_headers)}"
        else:
            key = _client_key(request, active_settings.trust_proxy_headers)
        now = time.monotonic()
        async with rate_lock:
            window = rate_windows.setdefault(key, deque())
            while window and now - window[0] >= 60:
                window.popleft()
            if len(window) >= limit:
                return True
            window.append(now)
        return False

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = _request_id(request)
        request.state.session = None
        request.state.principal = None
        started = time.perf_counter()
        path = request.url.path
        auth_free = (
            path.startswith("/api/auth/")
            or path.startswith("/static/")
            or path in {"/", "/api/health", "/favicon.ico"}
        )
        # Integration routes take only a bearer token: cookies are ignored there, so a browser
        # session cannot reach them and a token cannot reach any other route.
        integration = path.startswith(INTEGRATION_PREFIX)
        request.state.integration_account = None
        if portal_mode and accounts is not None and integration:
            account = accounts.authenticate_api_token(_bearer_token(request))
            request.state.integration_account = account
            if account is not None:
                request.state.principal = account.id
        elif portal_mode and sessions is not None:
            sessions.prune()
            session = SessionManager.from_request(request, sessions)
            request.state.session = session
            if session is not None:
                request.state.principal = session.user_id
        password = active_settings.shared_password.strip()
        if portal_mode and integration and request.state.integration_account is None:
            response = _error_response(
                request,
                401,
                "A valid API token is required.",
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
        elif (
            portal_mode
            and sessions is not None
            and not auth_free
            and not integration
            and request.state.session is None
        ):
            response = _error_response(request, 401, "Sign in to continue.")
        elif (
            portal_mode
            and request.state.session is not None
            and not auth_free
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and not secrets.compare_digest(
                request.headers.get(CSRF_HEADER, ""), request.state.session.csrf_token
            )
        ):
            response = _error_response(request, 403, "Invalid CSRF token.")
        elif not portal_mode and password and not _basic_auth_valid(request, password):
            logger.warning(
                "auth_rejected",
                extra={
                    "request_id": request.state.request_id,
                    "path": path,
                },
            )
            response = _error_response(
                request,
                401,
                "A valid username and shared password are required.",
                extra_headers={
                    "WWW-Authenticate": 'Basic realm="Job Apply Assist", charset="UTF-8"'
                },
            )
        elif await _rate_limited(request):
            logger.warning(
                "rate_limit_rejected",
                extra={
                    "request_id": request.state.request_id,
                    "method": request.method,
                    "path": path,
                },
            )
            response = _error_response(
                request,
                429,
                "Too many requests. Try again shortly.",
                extra_headers={"Retry-After": "60"},
            )
        else:
            try:
                response = await call_next(request)
            except Exception:
                logger.exception(
                    "http_request_unhandled",
                    extra={
                        "request_id": request.state.request_id,
                        "method": request.method,
                        "path": path,
                    },
                )
                raise
        response.headers["X-Request-ID"] = request.state.request_id
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
            logger.info(
                "http_request",
                extra={
                    "request_id": request.state.request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(request, detail, _error_code(exc.status_code)),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        errors = []
        for error in exc.errors():
            message = str(error.get("msg", "Invalid value."))
            if message.startswith("Value error, "):
                message = message.removeprefix("Value error, ")
            errors.append(
                {
                    "loc": [str(part) for part in error.get("loc", [])],
                    "msg": message,
                    "type": str(error.get("type", "invalid")),
                }
            )
        return JSONResponse(
            status_code=422,
            content=_error_payload(
                request,
                {"message": "Request validation failed.", "errors": errors},
                "validation_error",
            ),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception(
            "http_request_failed",
            extra={
                "request_id": getattr(request.state, "request_id", ""),
                "method": request.method,
                "path": request.url.path,
            },
        )
        return JSONResponse(
            status_code=500,
            content=_error_payload(
                request,
                "Internal server error. Check the app logs for details.",
                "internal_error",
            ),
            headers={"X-Request-ID": getattr(request.state, "request_id", "")},
        )

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    def _require_portal() -> None:
        if not portal_mode or accounts is None or sessions is None:
            raise HTTPException(status_code=404, detail="Portal accounts are disabled.")

    def _contact_email() -> str:
        """The operator's public contact address: CONTACT_EMAIL, else the master resume's email."""
        configured = active_settings.contact_email.strip()
        if configured.casefold() in {"none", "off", "false"}:
            return ""
        if configured:
            return configured if EMAIL_RE.fullmatch(configured) else ""
        path = active_settings.master_resume_path
        if not path.is_file():
            return ""
        try:
            return parse_master_resume(path).identity.email
        except Exception:
            logger.warning("contact_email_unavailable")
            return ""

    contact_email = _contact_email()

    @app.get("/api/auth/config")
    async def auth_config() -> dict[str, object]:
        return {
            "portal_mode": portal_mode,
            "allow_registration": active_settings.allow_registration,
            "oauth_providers": enabled_providers(active_settings),
            "jobs_enabled": jobs_enabled(active_settings),
            "contact_email": contact_email,
        }

    def _resolve_oauth_account(identity: Any) -> Any:
        assert accounts is not None
        existing = accounts.find_oauth_account(identity.provider, identity.subject)
        if existing is not None:
            return existing
        email_account = accounts.find_by_email(identity.email)
        if email_account is not None:
            accounts.link_oauth(
                identity.provider, identity.subject, email_account.id, identity.email
            )
            linked = accounts.find_oauth_account(identity.provider, identity.subject)
            return linked or email_account
        if not active_settings.can_register(identity.email):
            raise OAuthError("This workspace is invite-only. Ask the owner for an invite.")
        created = accounts.create_social(identity.email)
        if created is None:
            raise OAuthError("Could not create your workspace. Try another provider.")
        accounts.link_oauth(identity.provider, identity.subject, created.id, identity.email)
        return created

    @app.get("/api/auth/oauth/{provider}/start", name="oauth_start")
    async def oauth_start(provider: str, request: Request) -> RedirectResponse:
        _require_portal()
        if provider not in enabled_providers(active_settings):
            message = "That sign-in provider is not set up on this server yet."
            return RedirectResponse(f"/?{urlencode({'oauth_error': message})}", status_code=303)
        redirect_uri = str(request.url_for("oauth_callback", provider=provider))
        state = issue_state(app.state.oauth_states, provider)
        target = authorization_url(
            active_settings,
            provider,
            state,
            redirect_uri,
            active_settings.allow_registration,
        )
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            OAUTH_STATE_COOKIE,
            state,
            httponly=True,
            samesite="lax",
            secure=active_settings.session_cookie_secure,
            max_age=STATE_TTL_SECONDS,
            path="/",
        )
        return response

    @app.get("/api/auth/oauth/{provider}/callback", name="oauth_callback")
    async def oauth_callback(provider: str, request: Request) -> RedirectResponse:
        _require_portal()
        assert accounts is not None and sessions is not None

        def failed(message: str) -> RedirectResponse:
            response = RedirectResponse(f"/?{urlencode({'oauth_error': message})}", status_code=303)
            response.delete_cookie(
                OAUTH_STATE_COOKIE,
                path="/",
                secure=active_settings.session_cookie_secure,
                samesite="lax",
            )
            return response

        if provider not in enabled_providers(active_settings):
            return failed("That provider is not configured.")
        if request.query_params.get("error"):
            return failed("Provider sign-in was cancelled or denied.")
        code = request.query_params.get("code", "")
        state = request.query_params.get("state", "")
        cookie_state = request.cookies.get(OAUTH_STATE_COOKIE, "")
        state_valid = bool(
            cookie_state
            and secrets.compare_digest(state, cookie_state)
            and consume_state(app.state.oauth_states, state, provider)
        )
        if not state_valid:
            return failed("Sign-in session expired. Try again.")
        try:
            identity = await fetch_identity(
                active_settings,
                provider,
                code,
                str(request.url_for("oauth_callback", provider=provider)),
            )
            account = _resolve_oauth_account(identity)
        except OAuthError as exc:
            return failed(str(exc))
        session = sessions.create(account, _account_workspace(account))
        response = RedirectResponse("/?oauth=success", status_code=303)
        set_session_cookies(
            response,
            session,
            secure=active_settings.session_cookie_secure,
            max_age=active_settings.session_ttl_minutes * 60,
        )
        response.delete_cookie(
            OAUTH_STATE_COOKIE,
            path="/",
            secure=active_settings.session_cookie_secure,
            samesite="lax",
        )
        return response

    @app.post("/api/auth/register")
    async def register(payload: AccountRequest, response: Response) -> dict[str, object]:
        _require_portal()
        assert accounts is not None and sessions is not None
        if not active_settings.allow_registration:
            raise HTTPException(status_code=403, detail="Registration is disabled.")
        if not active_settings.can_register(payload.email):
            raise HTTPException(
                status_code=403,
                detail="This workspace is invite-only. Ask the owner for an invite.",
            )
        account, recovery_code = accounts.create_with_recovery(payload.email, payload.password)
        if account is None:
            raise HTTPException(
                status_code=409,
                detail="Use a valid email and a password of at least 8 characters.",
            )
        session = sessions.create(account, _account_workspace(account))
        set_session_cookies(
            response,
            session,
            secure=active_settings.session_cookie_secure,
            max_age=active_settings.session_ttl_minutes * 60,
        )
        return {
            "account": {"email": account.email},
            "csrf_token": session.csrf_token,
            "recovery_code": recovery_code,
            "needs_recovery_code": False,
            "session_only": False,
        }

    @app.post("/api/auth/login")
    async def login(payload: AccountRequest, response: Response) -> dict[str, object]:
        _require_portal()
        assert accounts is not None and sessions is not None
        account = accounts.authenticate(payload.email, payload.password)
        if account is None:
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        session = sessions.create(account, _account_workspace(account))
        set_session_cookies(
            response,
            session,
            secure=active_settings.session_cookie_secure,
            max_age=active_settings.session_ttl_minutes * 60,
        )
        return {
            "account": {"email": account.email},
            "csrf_token": session.csrf_token,
            "needs_recovery_code": not accounts.needs_recovery_code(account.id),
            "session_only": False,
        }

    @app.post("/api/auth/reset")
    async def reset_password(payload: RecoveryResetRequest) -> dict[str, object]:
        _require_portal()
        assert accounts is not None and sessions is not None
        account, recovery_code = accounts.reset_password(
            payload.email, payload.recovery_code, payload.new_password
        )
        if account is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid email, recovery code, or password. Check the code and try again.",
            )
        sessions.delete_for_user(account.id)
        return {
            "account": {"email": account.email},
            "recovery_code": recovery_code,
            "needs_recovery_code": False,
            "session_only": False,
        }

    @app.post("/api/account/recovery-code")
    async def create_recovery_code(request: Request) -> dict[str, object]:
        _require_portal()
        assert accounts is not None
        session = request.state.session
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        recovery_code = accounts.set_recovery_code(session.user_id)
        if not recovery_code:
            raise HTTPException(status_code=404, detail="Account not found.")
        return {"recovery_code": recovery_code}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, object]:
        _require_portal()
        assert sessions is not None
        session = request.state.session
        if session is not None:
            sessions.delete(session.id)
        clear_session_cookies(response, secure=active_settings.session_cookie_secure)
        return {"ok": True}

    @app.delete("/api/account")
    async def delete_account(
        payload: DeleteAccountRequest, request: Request, response: Response
    ) -> dict[str, object]:
        _require_portal()
        assert accounts is not None and sessions is not None
        session = request.state.session
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        if AccountStore.normalize_email(payload.confirm_email) != session.email:
            raise HTTPException(status_code=400, detail="Type your account email to confirm.")
        workspace = workspaces.pop(session.user_id, None)
        if workspace is not None:
            await workspace.shutdown()
        sessions.delete_for_user(session.user_id)
        accounts.delete(session.user_id)
        shutil.rmtree(
            account_data_dir(active_settings.data_dir, session.user_id), ignore_errors=True
        )
        logger.info("account_deleted", extra={"account_id": session.user_id})
        clear_session_cookies(response, secure=active_settings.session_cookie_secure)
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(request: Request) -> dict[str, object]:
        _require_portal()
        assert accounts is not None
        session = request.state.session
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        return {
            "account": {"email": session.email},
            "session_only": False,
            "csrf_token": session.csrf_token,
            "needs_recovery_code": not accounts.needs_recovery_code(session.user_id),
        }

    @app.get("/api/jobs/recent")
    async def recent_jobs(q: str = "", location: str = "", limit: int = 12) -> dict[str, object]:
        if not jobs_enabled(active_settings):
            raise HTTPException(status_code=503, detail="Fresh job search is not configured.")
        query = q.strip()[:120]
        place = location.strip()[:120]
        if not query:
            raise HTTPException(status_code=400, detail="Enter a role or keyword to search.")
        count = max(1, min(limit, active_settings.jobs_max_results, 25))
        cache_key = (query.casefold(), place.casefold(), count)
        now = time.monotonic()
        ttl = active_settings.jobs_cache_minutes * 60
        async with jobs_cache_lock:
            cached = jobs_cache.get(cache_key)
            if cached and now - cached[0] < ttl:
                return {
                    "jobs": [asdict(job) for job in cached[1]],
                    "cached": True,
                    "window_days": 7,
                }
        try:
            jobs = await search_recent_jobs(active_settings, query, place, count)
        except JobsError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        async with jobs_cache_lock:
            jobs_cache[cache_key] = (time.monotonic(), jobs)
        return {
            "jobs": [asdict(job) for job in jobs],
            "cached": False,
            "window_days": 7,
        }

    @app.post("/api/jobs/score")
    async def score_job(request: Request, payload: JobScoreRequest) -> dict[str, object]:
        return await _quick_score(_workspace(request), payload)

    async def _quick_score(
        workspace: ApplicationService, payload: JobScoreRequest
    ) -> dict[str, object]:
        """Deterministic fit score (no LLM), in seconds, without creating an application."""
        text = payload.text.strip()
        url = payload.url.strip()
        if not text and not url:
            raise HTTPException(
                status_code=422, detail="Provide a job URL or job description text."
            )
        profile_status = workspace.profiles.status()
        if not profile_status.get("uploaded_resume") and not profile_status.get(
            "master_resume_exists"
        ):
            raise HTTPException(status_code=422, detail="Upload a resume before scoring a job.")
        score_warnings: list[str] = []
        try:
            if url:
                try:
                    extraction = await workspace._ingest(url=url, text=text)
                except FetchError:
                    if len(text) < 100:
                        raise
                    description = text
                    extraction_method = "source_snippet"
                    score_warnings.append("Full posting unavailable; scored from source snippet.")
                else:
                    description = extraction.text
                    url = extraction.source_url or url
                    extraction_method = extraction.method
            elif len(text) >= 100:
                description = text
                extraction_method = "provided_text"
            else:
                raise ValueError(
                    "Provide a job URL or at least 100 characters of job description text."
                )
            llm = OllamaClient(active_settings.model_copy(update={"llm_provider": "none"}))
            job = await analyze_job(
                description,
                llm,
                title=payload.role.strip(),
                company=payload.company.strip(),
                source_url=url,
            )
            profile = await workspace.profiles.load()
            analysis = analyze_match(job, profile)
        except FetchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        suitability = analysis.score_report.candidate_suitability
        return {
            "score": suitability.percentage,
            "label": analysis.score_label,
            "provisional": True,
            "basis": "profile_evidence",
            "extraction_method": extraction_method,
            "score_report": analysis.score_report.model_dump(mode="json"),
            "matched_skills": analysis.matched_skills,
            "partial_skills": analysis.partial_skills,
            "missing_must_have": analysis.missing_must_have,
            "missing_nice_to_have": analysis.missing_nice_to_have,
            "matches": [match.model_dump(mode="json") for match in analysis.matches[:12]],
            "warnings": score_warnings + list(job.warnings) + list(analysis.warnings),
        }

    def _require_session(request: Request) -> Any:
        _require_portal()
        session = request.state.session
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in to continue.")
        return session

    @app.get("/api/account/tokens")
    async def list_api_tokens(request: Request) -> dict[str, object]:
        session = _require_session(request)
        assert accounts is not None
        return {"tokens": [asdict(token) for token in accounts.list_api_tokens(session.user_id)]}

    @app.post("/api/account/tokens")
    async def create_api_token(
        request: Request, payload: ApiTokenCreateRequest
    ) -> dict[str, object]:
        session = _require_session(request)
        assert accounts is not None
        created = accounts.create_api_token(session.user_id, payload.name)
        if created is None:
            raise HTTPException(
                status_code=422,
                detail=f"Name the token, and keep at most {MAX_API_TOKENS} tokens; revoke unused ones.",
            )
        record, token = created
        logger.info("api_token_created", extra={"account_id": session.user_id})
        return {"token": token, "record": asdict(record)}

    @app.delete("/api/account/tokens/{token_id}")
    async def revoke_api_token(token_id: str, request: Request) -> dict[str, object]:
        session = _require_session(request)
        assert accounts is not None
        if not accounts.revoke_api_token(session.user_id, token_id):
            raise HTTPException(status_code=404, detail="Token not found.")
        logger.info("api_token_revoked", extra={"account_id": session.user_id})
        return {"ok": True}

    def _model_status(account_id: str) -> dict[str, object]:
        assert accounts is not None
        stored = accounts.get_model_key(account_id)
        own_key = None
        if stored is not None:
            own_key = {
                "provider": stored.provider,
                "hint": stored.hint,
                "created_at": stored.created_at,
                "readable": _own_model_key(account_id) is not None,
            }
        default = build_llm(active_settings)
        workspace = workspaces.get(account_id)
        active = workspace.llm if workspace is not None else default
        return {
            "own_key_supported": model_key_cipher is not None,
            "own_key_note": model_key_problem,
            "own_key": own_key,
            "own_key_model": active_settings.claude_model,
            "default": {"provider": default.provider, "model": default.model_name}
            if default.enabled
            else None,
            "active": {"provider": active.provider, "model": active.model_name}
            if active.enabled
            else None,
        }

    @app.get("/api/account/model")
    async def model_status(request: Request) -> dict[str, object]:
        session = _require_session(request)
        return _model_status(session.user_id)

    @app.put("/api/account/model-key")
    async def save_model_key(request: Request, payload: ModelKeyRequest) -> dict[str, object]:
        """Save the user's own Anthropic API key after checking it works. Never echoed back."""
        session = _require_session(request)
        assert accounts is not None
        if model_key_cipher is None:
            raise HTTPException(status_code=503, detail=model_key_problem)
        api_key = payload.api_key.strip()
        if not anthropic_key_looks_valid(api_key):
            raise HTTPException(
                status_code=422,
                detail="That does not look like an Anthropic API key (it starts with sk-ant-).",
            )
        client = ClaudeClient(active_settings, api_key)
        try:
            await client.verify()
        except LLMError as exc:
            status = 422 if not exc.retryable else 502
            raise HTTPException(status_code=status, detail=str(exc)) from exc
        accounts.set_model_key(
            session.user_id,
            "anthropic",
            model_key_cipher.encrypt(session.user_id, api_key),
            api_key[-4:],
        )
        workspace = workspaces.get(session.user_id)
        if workspace is not None:
            workspace.llm = client
        logger.info("model_key_saved", extra={"account_id": session.user_id})
        return _model_status(session.user_id)

    @app.delete("/api/account/model-key")
    async def delete_model_key(request: Request) -> dict[str, object]:
        session = _require_session(request)
        assert accounts is not None
        if not accounts.delete_model_key(session.user_id):
            raise HTTPException(status_code=404, detail="No API key is saved.")
        workspace = workspaces.get(session.user_id)
        if workspace is not None:
            workspace.llm = build_llm(active_settings)
        logger.info("model_key_deleted", extra={"account_id": session.user_id})
        return _model_status(session.user_id)

    @app.get("/api/account/integrations")
    async def integration_status(request: Request) -> dict[str, object]:
        """Signed-in view of what integration tools (JobScout) have done: tokens and jobs."""
        session = _require_session(request)
        assert accounts is not None
        tokens = accounts.list_api_tokens(session.user_id)
        used = [token.last_used_at for token in tokens if token.last_used_at]
        everything = _workspace(request).list_external(limit=500)
        records = [
            record for record in everything if record.external and not record.external.dismissed_at
        ]
        records.sort(
            key=lambda record: (
                record.external.last_seen_at if record.external else record.updated_at
            ),
            reverse=True,
        )
        recent = []
        for record in records[:8]:
            external = record.external
            assert external is not None
            recent.append(
                {
                    "id": record.id,
                    "company": record.company,
                    "role": record.role,
                    "url": record.source_url,
                    "status": record.status,
                    "tracker_status": record.tracker_status,
                    "score": record.score,
                    "source": external.source,
                    "verification": external.verification,
                    "verification_note": external.verification_note,
                    "posted_at": external.posted_at,
                    "fit_notes": external.fit_notes,
                    "quick_fit": external.quick_fit.model_dump(mode="json")
                    if external.quick_fit
                    else None,
                    "first_seen_at": external.first_seen_at.isoformat(),
                    "last_seen_at": external.last_seen_at.isoformat(),
                }
            )
        return {
            "token_count": len(tokens),
            "last_used_at": max(used) if used else None,
            "jobs_total": len(records),
            "verified_total": sum(
                1
                for record in records
                if record.external and record.external.verification == "verified"
            ),
            "dismissed_total": len(everything) - len(records),
            "last_shared_at": recent[0]["last_seen_at"] if recent else None,
            "recent": recent,
        }

    def _integration_workspace(request: Request) -> ApplicationService:
        _require_portal()
        account = getattr(request.state, "integration_account", None)
        if account is None:
            raise HTTPException(status_code=401, detail="A valid API token is required.")
        return _account_workspace(account)

    def _integration_job(request: Request, record: Any) -> dict[str, object]:
        external = record.external
        return {
            "id": record.id,
            "url": record.source_url,
            "company": record.company,
            "role": record.role,
            "status": record.status,
            "tracker_status": record.tracker_status,
            "score": record.score,
            "score_status": record.score_status,
            "created_at": record.created_at.isoformat(),
            "updated_at": record.updated_at.isoformat(),
            "external": external.model_dump(mode="json") if external else None,
            "dismissed": bool(external and external.dismissed_at),
            "open_url": f"{request.base_url}?{urlencode({'application': record.id})}",
        }

    @app.post(f"{INTEGRATION_PREFIX}v1/jobs")
    async def integration_push_job(
        request: Request, payload: IntegrationJobRequest, response: Response
    ) -> dict[str, object]:
        workspace = _integration_workspace(request)
        external = ExternalJob(
            source=payload.source,
            requisition_id=payload.requisition_id.strip(),
            location=payload.location.strip(),
            posted_at=payload.posted_at.strip(),
            verification=payload.verification,
            verification_note=payload.verification_note.strip(),
            checked_url=payload.checked_url,
            fit_notes=payload.fit_notes.strip(),
        )
        record, created = workspace.upsert_external_job(
            url=payload.url,
            company=payload.company.strip(),
            role=payload.role.strip(),
            external=external,
        )
        response.status_code = 201 if created else 200
        return {"created": created, "job": _integration_job(request, record)}

    @app.get(f"{INTEGRATION_PREFIX}v1/jobs")
    async def integration_list_jobs(
        request: Request, source: str = "", limit: int = 100
    ) -> dict[str, object]:
        workspace = _integration_workspace(request)
        records = workspace.list_external(source.strip(), max(1, min(limit, 500)))
        return {"jobs": [_integration_job(request, record) for record in records]}

    @app.post(f"{INTEGRATION_PREFIX}v1/jobs/score")
    async def integration_score_job(
        request: Request, payload: JobScoreRequest
    ) -> dict[str, object]:
        workspace = _integration_workspace(request)
        result = await _quick_score(workspace, payload)
        # Only the verdict leaves the app: the full report can quote resume evidence.
        summary = {key: result[key] for key in _INTEGRATION_SCORE_FIELDS}
        workspace.record_quick_fit(payload.url.strip(), QuickFit.model_validate(summary))
        if payload.url.strip():
            summary["analyze_url"] = f"{request.base_url}?{urlencode({'job': payload.url.strip()})}"
        return summary

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        session = getattr(request.state, "session", None)
        if service is not None:
            llm = service.llm
        elif session is not None and session.workspace is not None:
            llm = session.workspace.llm
        else:
            llm = build_llm(active_settings)
        return {
            "ok": True,
            "llm_provider": llm.provider,
            "llm_model": llm.model_name,
            "llm_available": await llm.available(),
            "profile": service.profiles.status() if service is not None else {},
        }

    @app.get("/api/profile/status")
    async def profile_status(request: Request) -> dict[str, object]:
        return _workspace(request).profiles.status()

    @app.post("/api/profile/refresh")
    async def profile_refresh(request: Request) -> dict[str, object]:
        workspace = _workspace(request)
        profile = await workspace.profiles.load(refresh=True)
        summary = workspace.profiles.summary(profile)
        return {**summary, "profile": summary}

    @app.post("/api/profile/resume")
    async def resume_upload(request: Request, payload: ResumeUploadRequest) -> dict[str, object]:
        workspace = _workspace(request)
        try:
            profile = workspace.profiles.upload_resume(payload.text, payload.filename)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        summary = workspace.profiles.summary(profile)
        return {**summary, "profile": summary, "status": workspace.profiles.status()}

    @app.post("/api/profile/resume/file")
    async def resume_file_upload(request: Request, payload: ResumeFileRequest) -> dict[str, object]:
        """Upload a PDF, Word, Markdown or text resume; its text is extracted on the server."""
        workspace = _workspace(request)
        try:
            data = base64.b64decode(payload.data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=422, detail="The file could not be read.") from exc
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(extract_resume_text, data, payload.filename),
                timeout=RESUME_EXTRACT_TIMEOUT_SECONDS,
            )
            profile = workspace.profiles.upload_resume(text, payload.filename)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=422, detail="Reading that file took too long. Try a simpler export."
            ) from exc
        except (ResumeFileError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        summary = workspace.profiles.summary(profile)
        return {**summary, "profile": summary, "status": workspace.profiles.status()}

    @app.post("/api/profile/resume/reset")
    async def resume_reset(request: Request) -> dict[str, object]:
        workspace = _workspace(request)
        workspace.profiles.reset_resume()
        if portal_mode and not workspace.settings.master_resume_path.exists():
            return {
                "identity": {},
                "experience_count": 0,
                "project_count": 0,
                "skill_count": 0,
                "certification_count": 0,
                "award_count": 0,
                "warnings": [],
                "sources": {},
                "provenance": {},
                "status": workspace.profiles.status(),
            }
        try:
            profile = await workspace.profiles.load()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        summary = workspace.profiles.summary(profile)
        return {**summary, "profile": summary, "status": workspace.profiles.status()}

    @app.post("/api/analyze")
    async def analyze(request: Request, payload: AnalyzeRequest) -> dict[str, object]:
        if not payload.url.strip() and not payload.text.strip():
            raise HTTPException(
                status_code=422, detail="Provide a job URL or paste the job description."
            )
        profile_status = _workspace(request).profiles.status()
        if not profile_status.get("uploaded_resume") and not profile_status.get(
            "master_resume_exists"
        ):
            raise HTTPException(status_code=422, detail="Upload a resume before analyzing a job.")
        try:
            record = _workspace(request).start_analysis(
                url=payload.url.strip(),
                text=payload.text.strip(),
                company=payload.company.strip(),
                role=payload.role.strip(),
                profile_urls=_clean_profile_urls(payload.profile_urls),
                application_id=payload.application_id.strip(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.get("/api/applications")
    async def applications(request: Request, limit: int = 50) -> dict[str, object]:
        records = [
            record
            for record in _workspace(request).list(max(1, min(limit, 1000)))
            if not _hidden_removed_job(record)
        ]
        return {"applications": [record.model_dump(mode="json") for record in records]}

    @app.post("/api/applications/{application_id}/dismiss")
    async def dismiss_application(
        request: Request, application_id: str, payload: DismissRequest
    ) -> dict[str, object]:
        """Remove (or restore) a job shared by JobScout from the panel and untouched history."""
        try:
            record = _workspace(request).dismiss_external(application_id, payload.dismissed)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.post("/api/applications/manual")
    async def create_manual_session(
        request: Request, payload: ApplicationDetailsRequest
    ) -> dict[str, object]:
        record = _workspace(request).create_manual_draft(
            company=payload.company,
            role=payload.role,
            source_url=payload.source_url,
        )
        return {"application": record.model_dump(mode="json")}

    @app.patch("/api/applications/{application_id}/details")
    async def update_application_details(
        request: Request, application_id: str, payload: ApplicationDetailsRequest
    ) -> dict[str, object]:
        try:
            record = _workspace(request).update_details(
                application_id,
                company=payload.company,
                role=payload.role,
                source_url=payload.source_url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.get("/api/applications/{application_id}/status")
    async def application_status(request: Request, application_id: str) -> dict[str, object]:
        record = _workspace(request).get(application_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Application not found.")
        return {
            "application": {
                **record.model_dump(mode="json"),
                "progress_pct": record.progress_pct,
            }
        }

    @app.get("/api/applications/{application_id}")
    async def application_detail(request: Request, application_id: str) -> dict[str, object]:
        try:
            return _workspace(request).analysis_payload(application_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/applications/{application_id}/notes")
    async def save_notes(
        request: Request, application_id: str, payload: NotesRequest
    ) -> dict[str, object]:
        try:
            record = _workspace(request).save_notes(application_id, _clean_notes(payload.notes))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.post("/api/applications/{application_id}/refresh-profile")
    async def refresh_profile(request: Request, application_id: str) -> dict[str, object]:
        """Use the current resume for an analysed job (keeps notes), then rescore."""
        try:
            record = await _workspace(request).refresh_profile(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "application": {
                **record.model_dump(mode="json"),
                "progress_pct": record.progress_pct,
            }
        }

    @app.post("/api/applications/{application_id}/revalidate")
    async def revalidate(request: Request, application_id: str) -> dict[str, object]:
        try:
            record = _workspace(request).start_revalidation(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "application": {
                **record.model_dump(mode="json"),
                "progress_pct": record.progress_pct,
            }
        }

    @app.post("/api/applications/{application_id}/generate")
    async def generate(request: Request, application_id: str) -> dict[str, object]:
        try:
            record = _workspace(request).start_generation(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.put("/api/applications/{application_id}/resume")
    async def update_resume(
        request: Request, application_id: str, payload: TailoredResume
    ) -> dict[str, object]:
        try:
            return await _workspace(request).update_resume(application_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/applications/{application_id}/contacts")
    async def add_contact(
        request: Request, application_id: str, payload: ContactRequest
    ) -> dict[str, object]:
        try:
            record = _workspace(request).add_contact(application_id, payload.email, payload.name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.post("/api/applications/{application_id}/outreach")
    async def outreach(
        request: Request, application_id: str, payload: OutreachRequest
    ) -> dict[str, object]:
        try:
            return _workspace(request).draft_outreach(
                application_id,
                contact_email=payload.contact_email.strip(),
                user_note=payload.user_note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/applications/{application_id}/email.eml")
    async def email_file(request: Request, application_id: str) -> Response:
        try:
            data, filename = _workspace(request).email_file(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(
            data,
            media_type="message/rfc822",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/applications/{application_id}/cover-letter")
    async def cover_letter(request: Request, application_id: str) -> dict[str, object]:
        try:
            record = _workspace(request).start_cover_letter(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.put("/api/applications/{application_id}/cover-letter")
    async def edit_cover_letter(
        request: Request, application_id: str, payload: CoverLetterEdit
    ) -> dict[str, object]:
        try:
            record = _workspace(request).save_cover_letter(application_id, payload.text)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.get("/api/applications/{application_id}/cover-letter.{kind}")
    async def cover_letter_file(request: Request, application_id: str, kind: str) -> Response:
        if kind not in {"docx", "txt"}:
            raise HTTPException(status_code=404, detail="Unknown cover letter format.")
        try:
            data, media_type, filename = _workspace(request).cover_letter_file(application_id, kind)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(
            data,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.patch("/api/applications/{application_id}/tracker")
    async def tracker(
        request: Request, application_id: str, payload: TrackerRequest
    ) -> dict[str, object]:
        try:
            record = _workspace(request).update_tracker(application_id, payload.status)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"application": record.model_dump(mode="json")}

    @app.post("/api/applications/{application_id}/prefill")
    async def prefill(request: Request, application_id: str) -> dict[str, object]:
        try:
            return _workspace(request).prefill_payload(application_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/applications/{application_id}/artifacts/{filename}")
    async def artifact(
        request: Request,
        application_id: str,
        filename: str,
        download: bool = False,
    ) -> Response:
        try:
            return _workspace(request).artifact_response(
                application_id, filename, download=download
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return app


app = create_app()
