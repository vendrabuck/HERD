import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app import login_limits, restart_record
from app.api_pages import add_api_pages
from app.auth import (
    SESSION_ENDED_DETAIL,
    create_session_token,
    require_config_session,
    session_holds,
)
from app.config_schema import CONFIG_SCHEMA, SCHEMA_KEYS
from app.config_store import (
    DATA_DIR_NOT_WRITABLE_DETAIL,
    STORE_UNUSABLE_DETAIL,
    ConfigAuthError,
    InvalidPassword,
    SessionEnded,
    bootstrap_from_env,
    data_dir_remedy,
    data_dir_writable,
    is_configured,
    is_password_changed,
    load_config,
    load_env_values,
    refused_file_keys,
    save_config,
    settle_stored_record,
    signed_in_record,
    store_chosen_record,
)
from app.docker_ctl import IN_PROGRESS_ERROR, restart_services
from app.exact_paths import answer_exact_paths
from app.request_limits import max_request_body_bytes
from app.validation_errors import holds_lone_surrogate, install_validation_errors
from app.version import add_version_route, service_version

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A data directory this non-root process cannot write (a volume from a root-run
    # image, issue #1326) is named in ONE error line with its fix; the service still
    # starts and serves reads, and the first-boot bootstrap, which writes, is skipped.
    if data_dir_writable():
        bootstrap_from_env()
        settle_stored_record()
    else:
        logger.error(data_dir_remedy())
    yield


app = FastAPI(
    title="HERD Config Service",
    version=service_version(),
    lifespan=lifespan,
    openapi_url=None,
)

# The description and its pages, which work under the gateway's prefix (issue #2335).
add_api_pages(app)

# A route answers at its own path; any other path is a 404 (app.exact_paths).
answer_exact_paths(app)

# Every 422 is rendered as {type, loc, msg}: never pydantic's input or ctx, so never
# a submitted password, and never a 500 on a lone surrogate (app/validation_errors.py).
# Every request body is bounded at MAX_REQUEST_BODY_BYTES (a 413 before the route
# reads it). Without the shared body check for a lone surrogate: config answers one
# in a password itself (OPS-CONFIG-8), and the check would replace those answers.
install_validation_errors(
    app, max_body_bytes=max_request_body_bytes(), refuse_lone_surrogates=False
)

# The wildcard origin is deliberate (this is the one service that does not use
# herd_common's CORS helper). Credentials are never allowed: the config session
# is a bearer token the page sends in the Authorization header, so no request
# needs credentials mode, and a wildcard with credentials would echo any Origin
# back with Access-Control-Allow-Credentials (issue #1111).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(PermissionError)
async def data_dir_not_writable(_request: Request, exc: PermissionError) -> JSONResponse:
    """A write the data directory refuses is 503 with a fixed detail, never a 500.

    The exception text (a path) and the remedy go to the log; the body is a constant.
    """
    logger.error("%s (%s)", data_dir_remedy(), type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": DATA_DIR_NOT_WRITABLE_DETAIL},
    )


@app.exception_handler(ConfigAuthError)
async def config_store_unusable(_request: Request, exc: ConfigAuthError) -> JSONResponse:
    """A route that meets an unusable password store answers 503, never a 500.

    Every route that needs a session can, since the session is held against the
    stored record; login and /status catch ConfigAuthError themselves.
    load_auth already logged the cause; the body is a constant.
    """
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": STORE_UNUSABLE_DETAIL},
    )


# -- Schemas --


class LoginRequest(BaseModel):
    password: str


class ChangePasswordRequest(BaseModel):
    # Only the type is checked here. Which strings may become the password is
    # config_store.new_password_problem, judged by store_chosen_record itself: a
    # pydantic refusal would echo the password in the 422, and a lone surrogate
    # in that echo cannot be rendered at all (issue #1428).
    new_password: str


class SaveSettingsRequest(BaseModel):
    values: dict


# -- Endpoints --


@app.get("/health")
async def health():
    return {"status": "ok", "service": "config"}


add_version_route(app)


@app.get("/status")
async def get_status():
    return {
        "configured": is_configured(),
        "password_changed": is_password_changed(),
    }


LOGIN_LOCKED_DETAIL = "Too many failed login attempts; try again later"


@app.post("/login")
async def login(req: LoginRequest, request: Request):
    # Attempt limits (app/login_limits.py): a waiting source, or every source
    # during a cross-source lockout, is refused before the password is checked.
    limiter = login_limits.LIMITER
    source = login_limits.client_source(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
    )
    wait = limiter.retry_after(source)
    if wait is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            LOGIN_LOCKED_DETAIL,
            headers={"Retry-After": str(wait)},
        )
    record = signed_in_record(req.password)
    if record is None:
        limiter.record_failure(source)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid password")
    limiter.record_success(source)
    # Both from the record the password was checked against, so a change made
    # meanwhile ends this session too.
    return {
        "token": create_session_token(record),
        "password_changed": record.get("password_changed") is True,
    }


def require_password_rotated(_session: dict = Depends(require_config_session)) -> None:
    """Gate the powerful config-write surface until the seeded password is rotated.

    Layered on require_config_session: the caller is already authenticated, but a
    deploy seeded with an auto-generated (unrotated) password must change it
    before writing config or restarting the stack, so the surface never operates
    under a seeded credential (issue #256). An operator who set
    CONFIG_ADMIN_PASSWORD is already rotated and unaffected. Login, reads, and
    change-password stay open so the operator can clear the lock.
    """
    if not is_password_changed():
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Change the config password before modifying or applying configuration",
        )


@app.post("/change-password")
async def change_password_endpoint(
    req: ChangePasswordRequest,
    session: dict = Depends(require_config_session),
):
    try:
        record = store_chosen_record(req.new_password, lambda auth: session_holds(session, auth))
    except InvalidPassword as exc:
        # A fixed detail, never the submitted value.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except SessionEnded:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, SESSION_ENDED_DETAIL) from None
    # The change ends every session opened before it; this token goes on in place of
    # the one that made it.
    return {"message": "Password changed", "token": create_session_token(record)}


@app.get("/schema")
async def get_schema():
    return {"fields": CONFIG_SCHEMA}


@app.get("/settings")
async def get_settings(_session: dict = Depends(require_config_session)):
    # Layer env values under file values so deployer-supplied env vars show up
    # in the editor when config.json is missing the key; file wins on conflict.
    # This mirrors the runtime source order for a UI-saved file in
    # herd_common.config_loader.herd_settings_sources; keep the two in sync.
    # Only schema keys are shown, so the editor never sends back a key the save
    # refuses (issue #1109); a key placed in the file by hand stays there.
    #
    # A hand-placed key refused_file_keys names (a second spelling of a schema key,
    # OPS-CONFIG-35; `database_url`, OPS-CONFIG-37; the name of any other settings
    # field, OPS-CONFIG-38) is answered as a 409 naming it, not hidden: the services
    # may run with it, and every save is refused until the key is removed.
    saved = load_config()
    conflicts = refused_file_keys(saved)
    if conflicts:
        raise HTTPException(status.HTTP_409_CONFLICT, "; ".join(conflicts))
    merged = {
        key: value for key, value in {**load_env_values(), **saved}.items() if key in SCHEMA_KEYS
    }
    secret_keys = {f["key"] for f in CONFIG_SCHEMA if f.get("secret")}
    redacted = {}
    for key, value in merged.items():
        if key in secret_keys and value:
            redacted[key] = "********"
        else:
            redacted[key] = value
    return {"values": redacted}


# The answer to a save whose values hold a lone surrogate (OPS-CONFIG-31).
SETTINGS_NOT_UTF8_DETAIL = {"errors": ["Settings must be valid UTF-8 text"]}


@app.put("/settings")
async def update_settings(
    req: SaveSettingsRequest,
    _rotated: None = Depends(require_password_rotated),
):
    # Merge: a "********" value means "unchanged". Resolve it to the existing
    # file value, else the env value the editor rendered it from, and never
    # write the placeholder itself: once saved, config.json outranks the
    # environment at runtime (herd_common.config_loader.herd_settings_sources),
    # so a literal "********" would become the live credential.
    #
    # A lone surrogate in a key or value is refused first, with fixed text: the
    # unknown-key detail below quotes keys, and a value would be written to the file
    # that every service reads its settings from, where it cannot be encoded.
    if holds_lone_surrogate(req.values):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, SETTINGS_NOT_UTF8_DETAIL)
    # Only CONFIG_SCHEMA keys may be written (issue #1109): a body naming any
    # other key is refused whole, before anything is resolved or written.
    unknown = sorted(set(req.values) - SCHEMA_KEYS)
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            {"errors": [f"Unknown settings: {', '.join(unknown)}"]},
        )
    existing = load_config()
    env_values = load_env_values()
    secret_keys = {f["key"] for f in CONFIG_SCHEMA if f.get("secret")}
    merged = dict(req.values)
    for key in secret_keys:
        if merged.get(key) == "********":
            if key in existing:
                merged[key] = existing[key]
            elif key in env_values:
                merged[key] = env_values[key]
            else:
                merged.pop(key, None)
    # A key already in the file outside the schema (placed there by hand) is
    # carried over unchanged: the save can neither set nor change it. save_config
    # refuses the whole save while one of them is a key refused_file_keys names, so
    # only keys that name no settings field are carried.
    for key, value in existing.items():
        if key not in SCHEMA_KEYS:
            merged[key] = value

    errors = save_config(merged)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"errors": errors})
    return {"message": "Configuration saved"}


def _restart_and_record(run_id: str) -> dict:
    """Run the restart and record its result, in the worker thread itself.

    Recording here, not in the route after the await, means the result is kept even
    when the browser's request is cut off mid-restart (issue #1433), and the finally
    means a run never stays `running`, so a later apply is never refused for good.
    """
    result = {"restarted": [], "errors": [restart_record.RESULT_LOST_ERROR]}
    try:
        result = restart_services()
    finally:
        restart_record.RECORD.finish(run_id, result)
    return result


@app.post("/apply")
async def apply_config(_rotated: None = Depends(require_password_rotated)):
    if not is_configured():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No configuration to apply")
    # One restart at a time per config process: while the recorded run is still
    # going, a second apply is answered as the restarter's own 409 would be, and
    # leaves the record (and the restarter) alone.
    run_id = restart_record.RECORD.begin()
    if run_id is None:
        return {"restarted": [], "errors": [IN_PROGRESS_ERROR]}
    # One parameterless call to the restarter (ADR 0017); nothing from this request
    # is passed on. It blocks for the whole restart, so it runs in a worker thread.
    return await run_in_threadpool(_restart_and_record, run_id)


@app.get("/apply/last")
async def last_apply(_session: dict = Depends(require_config_session)):
    # The last restart this process started, for a page whose POST /apply was cut
    # off by the restart itself, or that was reloaded meanwhile (issue #1433).
    return restart_record.RECORD.snapshot()
