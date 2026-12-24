import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from herd_common.api_pages import add_api_pages
from herd_common.cors import add_cors_middleware
from herd_common.exact_paths import answer_exact_paths
from herd_common.logging import RequestLoggingMiddleware, setup_logging
from herd_common.schema_init import create_all_and_stamp
from herd_common.validation_errors import install_validation_errors
from herd_common.version import add_version_route, service_version
from sqlalchemy.exc import IntegrityError

from app.config import log_oidc_startup_warnings, settings
from app.database import AsyncSessionLocal, Base, engine
from app.models.api_token import ApiToken  # noqa: F401
from app.models.federated_identity import FederatedIdentity  # noqa: F401
from app.models.federated_relink_candidate import (  # noqa: F401
    FederatedRelinkCandidate,
    FederatedRelinkCaptureTotal,
)
from app.models.group import GroupMember, UserGroup  # noqa: F401
from app.models.ldap_group_mapping import LdapGroupMapping  # noqa: F401
from app.models.ldap_sync_run import LdapSyncRun  # noqa: F401
from app.models.oidc_login_flow import OidcLoginFlow  # noqa: F401
from app.models.user import Role
from app.routers.admin import router as admin_router
from app.routers.auth import router as auth_router
from app.routers.federated_identities import router as federated_identities_router
from app.routers.groups import router as groups_router
from app.routers.internal import router as internal_router
from app.routers.ldap_sync import router as ldap_sync_router
from app.routers.oidc import router as oidc_router
from app.routers.tokens import router as tokens_router
from app.schemas.auth import registration_refusal_code, superadmin_seed_email_verdict
from app.services.ldap_service import log_ldap_startup_problems
from app.tasks.ldap_sync_loop import (
    effective_interval_seconds,
    ldap_group_sync_loop_enabled,
    ldap_sync_loop,
)

setup_logging("auth", level=settings.log_level)
logger = logging.getLogger(__name__)

# The one ERROR the seed logs when SUPERADMIN_PASSWORD breaks a registration
# password rule (issue #1450, IAM-BOOT-3). The argument is the rule's fixed text
# from SEED_REFUSED_RULE_TEXT, never the value.
SEED_VALUE_REFUSED_LOG = (
    "SUPERADMIN_PASSWORD breaks a registration password rule: %s. "
    "The superadmin account was not created; set a value that registration "
    "accepts and recreate auth."
)
# The text logged for each code registration_refusal_code answers. Plain
# literals by design: a text built from a constant whose name is about passwords
# reads as a logged password to CodeQL (py/clear-text-logging-sensitive-data).
# tests/test_main.py pins them to the registration bounds and to
# validate_password's messages, and requires a text for every code.
SEED_REFUSED_RULE_TEXT = {
    "too_short": "Password must be at least 8 characters",
    "too_long": "Password must be at most 72 characters",
    "nul": "Password must not contain a NUL character",
    "not_utf8": "Password must be encodable as UTF-8",
    "other": "Password must be one registration accepts",
}

# The one ERROR the seed logs when SUPERADMIN_EMAIL is an address registration
# would refuse (issue #1400, owner decision 2026-11-29). The argument is the
# rule's fixed text from SEED_EMAIL_RULE_TEXT, never the value: the value may
# be anything an operator typed.
SEED_EMAIL_REFUSED_LOG = (
    "SUPERADMIN_EMAIL breaks a registration email rule: %s. "
    "The superadmin account was not created; set a value that registration "
    "accepts and recreate auth."
)
# The text logged for each code superadmin_seed_email_verdict answers; the code
# itself goes out as the line's `reason`. tests/test_seed_superadmin_email.py
# (test_every_email_refusal_code_has_its_text) requires a text for every code
# and pins the ASCII one to registration's own message.
SEED_EMAIL_RULE_TEXT = {
    "not_an_email": "Email must be a valid email address",
    "not_ascii": "Email must contain only ASCII characters",
    "other": "Email must be one registration accepts",
}


# The one WARNING the seed logs when it creates the superadmin with an email
# that differs from the configured value (issue #1400): the account holds the
# address registration would store (or, for a reserved or dotless domain, the
# seed's fallback stores in the same way), and login compares emails exactly
# (IAM-LOGIN-1), so the configured spelling is not the one to sign in with.
# Fixed text, never the value.
SEED_EMAIL_STORED_NORMALIZED_LOG = (
    "SUPERADMIN_EMAIL was stored as registration stores it, which differs from "
    "the configured value (the domain in lower case and IDNA-mapped, the part "
    "before the @ NFC-normalized and a role name such as Postmaster in lower "
    "case, a display name dropped). Sign in with that form, and set "
    "SUPERADMIN_EMAIL to it for the tools that read the setting."
)


# The one WARNING the seed logs when its insert loses to a unique constraint
# (issue #1400 review): the username is held by an account under another email,
# or another auth instance created the account between the existence check and
# the insert. The argument is a fixed text from SEED_CONFLICT_TEXT, looked up by
# a code read from the database's state after the rollback, never from the
# error: no value and no driver text reach the line.
SEED_CONFLICT_LOG = (
    "The superadmin account was not created: %s. If another auth instance created "
    "it at the same moment, nothing needs doing; otherwise set a value no account "
    "holds and recreate auth."
)
SEED_CONFLICT_TEXT = {
    "email_taken": "SUPERADMIN_EMAIL is already held by an account",
    "username_taken": "SUPERADMIN_USERNAME is already held by an account",
    "other": "a value it needs is already held by an account",
}


async def _seed_conflict_code(db, lookup: list[str], username: str) -> str:
    """Which unique value the lost insert collided with, read from the rows now
    present (id-only reads, issue #1261): the email, in either form the
    existence check uses, before the username; "other" when neither is held."""
    from app.services.auth_service import email_registered, username_registered

    if await email_registered(db, *lookup):
        return "email_taken"
    if await username_registered(db, username):
        return "username_taken"
    return "other"


def _refuse_seed_email(code: str) -> None:
    """What a SUPERADMIN_EMAIL that registration would refuse does at startup
    (issue #1400): log SEED_EMAIL_REFUSED_LOG once, with the fixed reason code,
    and return, so the seed creates no superadmin and auth keeps starting, as it
    does for a refused SUPERADMIN_PASSWORD (IAM-BOOT-3). The one place that
    decides this: to make such a value stop auth at startup instead, raise here
    (lifespan does not catch it, so auth would exit and its container restart)."""
    logger.error(
        SEED_EMAIL_REFUSED_LOG,
        SEED_EMAIL_RULE_TEXT[code],
        extra={"action": "superadmin_seed_refused", "setting": "SUPERADMIN_EMAIL", "reason": code},
    )


async def _seed_superadmin() -> None:
    """
    Create the superadmin account on first startup if the three SUPERADMIN_*
    environment variables are all set and no superadmin already exists.
    This runs exactly once; subsequent startups are a no-op.

    The email and the password are held to registration's rules (issues #1400
    and #1450), so the account is one `POST /register` would have created and
    the configured password is one `POST /login` takes, with one exception by
    owner decision (option C, 2026-11-29): an otherwise acceptable ASCII address
    on a reserved or dotless domain such as `corp.local` or `localhost`, which
    registration refuses. The email is judged and stored in the form
    registration stores (superadmin_seed_email_verdict). The checks run only
    while no superadmin exists: a stack that already has its superadmin,
    whatever its email, never judges the values and never logs
    about them. The email is judged before the existence check of the email,
    the password after it, so an email already held by an account (as
    configured, or in the stored form) is the WARNING below and the password
    is not judged. Each refused value logs its own ERROR once (the email's
    first, then the password's), creates nothing, and startup continues. An
    insert that loses to a unique value after all (the username, or a
    concurrent auth instance's row) is rolled back and logged once as
    SEED_CONFLICT_LOG, and startup continues too.

    Its two existence checks read ids only (issue #1261): this runs before
    `make migrate` can, so a release that adds a column to users must not
    keep auth from booting on the previous release's stamped schema. The
    create branch runs only when no superadmin exists, which on an upgraded
    stack is never, and on a fresh stack create_all has built every column.
    """
    email = settings.superadmin_email.strip()
    username = settings.superadmin_username.strip()
    password = settings.superadmin_password.strip()

    if not (email and username and password):
        return

    from app.services.auth_service import (
        create_user,
        email_registered,
        superadmin_exists,
    )

    async with AsyncSessionLocal() as db:
        if await superadmin_exists(db):
            return

        # Issue #1400: judged first, as registration judges its schema before
        # the collision pre-check, so only a value EmailStr or the fallback's
        # ASCII label rule accepted (no NUL, no lone surrogate, no control
        # character) ever reaches a query.
        stored_email, email_refusal = superadmin_seed_email_verdict(email)
        if email_refusal is not None:
            _refuse_seed_email(email_refusal)
        else:
            # The address registration would store, and the value as
            # configured too, so an account that holds the typed spelling (a
            # single sign-on account with an upper-case domain) is found as
            # it was before the rule.
            lookup = [email] if stored_email == email else [email, stored_email]
            if await email_registered(db, *lookup):
                logger.warning(
                    "SUPERADMIN_EMAIL '%s' is already registered as a regular user. "
                    "Superadmin was not created.",
                    email,
                )
                return

        refusal_code = registration_refusal_code(password)
        if refusal_code is not None:
            rule_text = SEED_REFUSED_RULE_TEXT[refusal_code]
            logger.error(
                SEED_VALUE_REFUSED_LOG,
                rule_text,
                extra={"action": "superadmin_seed_refused"},
            )

        if stored_email is None or refusal_code is not None:
            return

        try:
            await create_user(
                db, email=stored_email, username=username, password=password, role=Role.SUPERADMIN
            )
        except IntegrityError:
            # A unique value is taken after all (issue #1400 review): the
            # username, which the seed does not check beforehand, or a row
            # another auth instance inserted after the existence check.
            # Escaping here would stop auth and restart it into the same loss.
            await db.rollback()
            code = await _seed_conflict_code(db, lookup, username)
            logger.warning(
                SEED_CONFLICT_LOG,
                SEED_CONFLICT_TEXT[code],
                extra={"action": "superadmin_seed_conflict", "reason": code},
            )
            return
        logger.info("Superadmin account created for '%s'.", username)
        if stored_email != email:
            logger.warning(
                SEED_EMAIL_STORED_NORMALIZED_LOG,
                extra={"action": "superadmin_seed_email_normalized"},
            )


async def _seed_not_grouped() -> None:
    """Create the 'Not Grouped' default user group on first startup.

    The existence check reads the id only, for the reason _seed_superadmin
    gives (issue #1261).
    """
    from sqlalchemy.exc import IntegrityError

    from app.services.group_service import group_name_exists

    async with AsyncSessionLocal() as db:
        if await group_name_exists(db, "Not Grouped"):
            return
        try:
            db.add(UserGroup(name="Not Grouped", description="Default group for unassigned users"))
            await db.commit()
            logger.info("Default user group 'Not Grouped' created.")
        except IntegrityError:
            await db.rollback()
            logger.debug("'Not Grouped' group already exists.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await create_all_and_stamp(
        engine,
        Base.metadata,
        schema=settings.db_schema,
        script_location=Path(__file__).resolve().parents[1] / "migrations",
        log=logger,
        service="auth",
        migrate=settings.db_migrate_on_start,
    )
    await _seed_superadmin()
    await _seed_not_grouped()
    # ADR 0016: one WARNING each for incomplete OIDC settings, a plain-HTTP
    # lab provider, and the break-glass switch; silent outside OIDC mode.
    log_oidc_startup_warnings(settings)
    # Issue #1446: one ERROR for an unusable LDAP_USER_FILTER; LDAP mode only.
    log_ldap_startup_problems(settings)

    # ADR 0011 phase 5: the LDAP group sync interval loop, started only when
    # both auth_method == "ldap" and ldap_group_sync_enabled are true (dark
    # by default even in LDAP mode, mirroring the sync-now and deactivation
    # opt-ins). Cancelled and awaited on shutdown, mirroring
    # services/reservations/app/main.py's expiration_task handling.
    ldap_sync_task = None
    if ldap_group_sync_loop_enabled():
        interval = effective_interval_seconds(settings.ldap_sync_interval_seconds)
        ldap_sync_task = asyncio.create_task(ldap_sync_loop(interval))

    yield

    if ldap_sync_task is not None:
        ldap_sync_task.cancel()
        try:
            await ldap_sync_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="HERD Auth Service",
    description="Authentication and authorization for HERD",
    version=service_version("herd-auth"),
    lifespan=lifespan,
    openapi_url=None,
)

# The description and its pages, which work under the gateway's prefix (issue #2335).
add_api_pages(app)

# A route answers at its own path; any other path is a 404 (herd_common.exact_paths).
answer_exact_paths(app)

add_cors_middleware(app, settings.cors_origins)

app.add_middleware(RequestLoggingMiddleware)

# Every 422 is `{type, loc, msg}`: no `input` or `ctx`, so no submitted password,
# and it always encodes (issue #1426). `msg` and `loc` can still quote part of an
# email, a UUID, or a key name (see app/validation_errors.py).
# Every request body is bounded at MAX_REQUEST_BODY_BYTES (a 413 before it is read
# past the limit, before authentication; upload routes add their own bound).
install_validation_errors(app, max_body_bytes=settings.max_request_body_bytes)

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(federated_identities_router)
app.include_router(groups_router)
app.include_router(internal_router)
app.include_router(ldap_sync_router)
app.include_router(oidc_router)
app.include_router(tokens_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "auth"}


add_version_route(app, service="auth", distribution="herd-auth")
