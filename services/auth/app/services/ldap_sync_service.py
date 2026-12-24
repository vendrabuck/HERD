"""Directory group reconciler (ADR 0011 phase 3) plus the deactivation and
reactivation sweep (ADR 0011 phase 4).

One pass mirrors every LdapGroupMapping's directory membership into its HERD
group via fail-closed set arithmetic. The error taxonomy is deliberately
asymmetric; each tier acts on exactly what was proven:

- Transport errors (LdapUnavailableError) prove nothing, so they skip the
  WHOLE group and mark the run partial: an unreadable or half-readable
  directory must never strip a team's membership (the #460 rule). This
  covers the group fetch and any error inside the member batch, since
  resolve_members raising mid-batch discards the whole batch by design.
- Directory ANSWERS (a dangling group DN, a member resolved with a
  skip_reason) act only on what was answered about: a dangling group is
  skipped whole (its membership is unknowable), while a skipped member is
  counted and excluded without failing the group's reconcile. The one
  exception is the removal pass itself (see _reconcile_mapping): a member
  the directory still lists but could not identify (missing_email or
  missing_username) makes the whole group's removal set unprovable, since
  that unresolvable entry could be any current row.
- Apply failures are isolated per operation: one racing add or remove is
  counted and the loop continues; it never fails the run.

Changes apply ONLY through group_service._add_member_resolved (the same
core logic add_member's public wrapper delegates to, issue #513 item 9) /
remove_member so sync reproduces manual admin behavior (the "Not Grouped"
auto-remove included),
and only auth_source == "ldap" AND is_active users are visible to the sync
in either direction (an admin-deactivated user is invisible to membership
sync just like a local account; phase 4's sweep owns is_active transitions).
Run rows are committed with status "running" before any directory work so a
crashed pass leaves a visible corpse.

Run serialization (sync-now and the phase 5 interval loop share ONE
running-row invariant) also lives here: an in-process asyncio.Lock plus, on
Postgres, a session-scoped advisory lock so scaled-out auth replicas cannot
execute concurrent directory-wide writes. The advisory key is the single
constant below; changing it would let two builds sync concurrently across a
rolling deploy, so it is part of the cross-replica contract, not a tunable.
Postgres drops that lock when its connection is lost, so a run asks whether it
still holds it before each mapping, before the sweep, and before the sweep's
writes, and stops there when it does not (_ensure_lock_held, issue #2193).

_run_deactivation_sweep runs after the mapping loop, gated on its own
settings.ldap_sync_deactivation_enabled: proves presence via ONE paged
directory enumeration (ldap_service.present_emails) plus this run's
group-presence credit set, deactivates every proven-absent-or-disabled
auth_source=ldap user below a two-term circuit breaker (strict-exceeds on
BOTH max_percent and min_count; boundary-equal never aborts), and reactivates
every sync-deactivated user proven present regardless of the breaker
(reactivation is the safe direction, exempt from abort). Provenance
(deactivated_by_sync) gates reactivation: an admin-deactivated user is never
auto-reactivated, and the manual endpoints (routers/admin.py) always write
deactivated_by_sync=False, admin intent outranking the directory.
"""

import asyncio
import contextlib
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from herd_common import advisory_lock
from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app import database
from app.config import effective_ldap_sync_run_stale_seconds, settings
from app.models.group import GroupMember
from app.models.ldap_group_mapping import DIRECTORY_NAME_MAX, LdapGroupMapping
from app.models.ldap_sync_run import LdapSyncRun
from app.models.user import User
from app.services import auth_service, group_service, ldap_service

logger = logging.getLogger(__name__)

# Per-category cap on records persisted in ldap_sync_runs.detail; overflow is
# summarized by a trailing {"truncated": N} marker so a pathological run (a
# directory answering thousands of skips) cannot bloat the audit row.
DETAIL_CAP = 20

# Group-level skip reasons (persisted in detail; treat as a small API).
GROUP_SKIP_DIRECTORY_UNAVAILABLE = "directory_unavailable"
GROUP_SKIP_DANGLING_DN = "dangling_dn"
GROUP_SKIP_MEMBER_RESOLUTION_UNAVAILABLE = "member_resolution_unavailable"

# Member-level skip reasons added by the reconciler, alongside the
# ldap_service.MEMBER_SKIP_* vocabulary recorded verbatim.
MEMBER_SKIP_USERNAME_TAKEN = "username_taken"
MEMBER_SKIP_EMAIL_OWNED_BY_LOCAL_ACCOUNT = "email_owned_by_local_account"
MEMBER_SKIP_USERNAME_DRIFT_COLLISION = "username_drift_collision"
MEMBER_SKIP_USER_INACTIVE = "user_inactive"
# Distinct from MEMBER_SKIP_USER_INACTIVE: that reason claims a real,
# currently-inactive row; this one means the row itself is gone by the time
# the add-loop's live re-verification ran (round-3 item 1's re-verify
# query), most commonly a user deleted after an earlier mapped group's
# cached success. See that re-verification block for why a missing row also
# forfeits this pass's group-presence credit while a merely inactive one
# does not.
MEMBER_SKIP_USER_MISSING = "user_missing"
# Not a skip: a provisioning IntegrityError whose retry-as-lookup found the
# row (concurrent JIT login). Recorded in detail, member proceeds.
PROVISION_RACE_RECOVERED = "provision_race_recovered"

# ADR 0011 phase 4: deactivation-sweep detail reasons (category "sweep").
SWEEP_REASON_ENUMERATION_UNAVAILABLE = "enumeration_unavailable"
SWEEP_REASON_BREAKER_TRIPPED = "breaker_tripped"
SWEEP_REASON_EMAIL_UNREADABLE = "email_unreadable"
# IAM-SWEEP-11: deactivations held back because a mapped group the account is a
# member of could not be read this pass.
SWEEP_REASON_GROUP_UNREAD = "group_unread"

# C4: a member the directory still lists but could not identify makes the
# whole group's removal set unprovable, since the unresolvable entry could
# be any current row. A proven not_found skip does NOT belong here: a
# proven-absent DN shields nobody, so it never blocks removals.
_REMOVAL_SUPPRESSING_REASONS = frozenset(
    {
        ldap_service.MEMBER_SKIP_MISSING_EMAIL,
        ldap_service.MEMBER_SKIP_MISSING_USERNAME,
        ldap_service.MEMBER_SKIP_NOT_TEXT,
    }
)
# The member_dn recorded for a not_text skip: the value itself is never written
# (it is not text; issue #1448).
MEMBER_DN_NOT_TEXT = "(a member value that is not text)"


@dataclass(frozen=True)
class _RunIdentityOutcome:
    """One email's _ensure_ldap_user classification, memoized for the rest
    of the run (issue #513 item 2): a user in N mapped groups is resolved
    once, and every later group's occurrence replays this outcome against
    ITS OWN group_dn/member_dn instead of repeating the DB round trip.

    user_id is None for a skip (identity_cache holds skip_reason too).
    Whether an outcome is safe to cache is NOT decided here or at each call
    site: see _cache_outcome and _CACHEABLE_SKIP_REASONS below, the single
    structural gate every write to identity_cache goes through (issue #513
    round-3 item 1). A resolved success is always cached: the identity
    email-to-user_id mapping is a structural fact (an email does not
    change which row it names mid-run). A skip is cached only when its
    reason names something this app treats as immutable once a user is
    created (auth_source; verified by grep, no code path reassigns it).
    MEMBER_SKIP_USER_INACTIVE and MEMBER_SKIP_USERNAME_TAKEN are both
    EXCLUDED: is_active is flipped by a live, concurrent admin endpoint
    this reconciler does not coordinate with, and a cached inactive skip
    combined with _reconcile_mapping's LIVE current_ids query stretches
    what was a millisecond-scale race at HEAD into a whole-run-scale one
    (a reactivation mid-run could spuriously remove a member; see
    _reconcile_mapping's stale-add/stale-remove re-verification for the
    other half of that fix). USERNAME_TAKEN is not stable either: a later
    member's drift repair can free the blocked username (round-2 item 5).
    PROVISION_RACE_RECOVERED and a drift collision are not cached AS a
    distinct outcome kind: both resolve to plain success (user_id set,
    skip_reason None), exactly what an uncached second occurrence's own
    independent lookup would have observed anyway (get_user_by_email finds
    the already-settled row), so caching success for them costs nothing.
    """

    user_id: uuid.UUID | None
    skip_reason: str | None = None


# The ONLY skip reasons safe to memoize across the whole run (issue #513
# round-3 item 1): each one names a fact this application treats as
# immutable once a user row exists. auth_source is set once at creation
# (create_user / create_ldap_user) and never reassigned by any router or
# service in this codebase (verified by grep over services/auth/app);
# MEMBER_SKIP_EMAIL_OWNED_BY_LOCAL_ACCOUNT is therefore safe. Deliberately
# NOT here: MEMBER_SKIP_USER_INACTIVE (is_active is admin-mutable live, see
# _RunIdentityOutcome) and MEMBER_SKIP_USERNAME_TAKEN (not stable, round-2
# item 5). A future skip reason is UNCACHED by default: it must be added
# here deliberately, with the same immutability argument, not by
# copy-pasting an existing cache-write call site.
_CACHEABLE_SKIP_REASONS: frozenset[str] = frozenset({MEMBER_SKIP_EMAIL_OWNED_BY_LOCAL_ACCOUNT})


def _cache_outcome(
    identity_cache: dict[str, _RunIdentityOutcome],
    email: str,
    user_id: uuid.UUID | None,
    skip_reason: str | None = None,
) -> None:
    """The SINGLE point that writes into identity_cache. A success
    (skip_reason None) is always cached; a skip is cached only when
    skip_reason is in _CACHEABLE_SKIP_REASONS. Every classification branch
    in this module (_ensure_ldap_user's snapshot path, _finalize_ldap_user,
    _provision_or_recover) calls this instead of constructing
    _RunIdentityOutcome and assigning into identity_cache directly, so the
    cacheable set is enforced in ONE place, not re-decided (and
    potentially miscopied) at each of what used to be seven call sites.
    """
    if skip_reason is None or skip_reason in _CACHEABLE_SKIP_REASONS:
        identity_cache[email] = _RunIdentityOutcome(user_id, skip_reason)


# NotGroupedResolver lives in auth_service (issue #513 round-3 item 3): it
# is constructed here (once per run) but also consumed by
# auth_service.create_ldap_user's internal auto-assign, so BOTH paths share
# the SAME object and no sentinel value is needed anywhere. See its
# docstring in auth_service.py for the full rationale.


class _CappedCategory:
    """A detail category holding at most DETAIL_CAP records plus overflow."""

    def __init__(self) -> None:
        self.records: list[dict] = []
        self.overflow = 0

    def add(self, record: dict) -> None:
        if len(self.records) < DETAIL_CAP:
            self.records.append(record)
        else:
            self.overflow += 1

    def dump(self) -> list[dict]:
        out = list(self.records)
        if self.overflow:
            out.append({"truncated": self.overflow})
        return out


class _Tally:
    """Counters and capped detail for one run.

    degraded distinguishes "partial" from "success" and is DERIVED: any
    category other than provision_races holding a record or overflow makes
    the run partial (a recovered provisioning race is not a skip, nothing
    was skipped, the member proceeded). "deactivated" and "reactivated" are
    likewise excluded: those are the deactivation sweep's normal, intended
    outcome, not degradation, so a clean sweep that deactivated someone must
    not read as "partial". Categories are created lazily via _category, so a
    new category needs no constructor edit unless it also needs excluding
    here.
    """

    _NON_DEGRADING_CATEGORIES = frozenset({"provision_races", "deactivated", "reactivated"})

    def __init__(self) -> None:
        self.users_provisioned = 0
        self.members_added = 0
        self.members_removed = 0
        self.members_skipped = 0
        self.users_deactivated = 0
        self.users_reactivated = 0
        # ADR 0011 phase 4: the circuit breaker overrides success/partial to
        # "aborted" (execute_run reads these two after the sweep runs).
        self.aborted = False
        self.abort_error: str | None = None
        self._categories: dict[str, _CappedCategory] = {}

    def _category(self, name: str) -> _CappedCategory:
        return self._categories.setdefault(name, _CappedCategory())

    @property
    def degraded(self) -> bool:
        return any(
            cat.records or cat.overflow
            for name, cat in self._categories.items()
            if name not in self._NON_DEGRADING_CATEGORIES
        )

    def skip_group(self, group_dn: str, reason: str, error: str | None = None) -> None:
        record: dict = {"group_dn": group_dn, "reason": reason}
        if error is not None:
            record["error"] = error
        self._category("skipped_groups").add(record)
        logger.warning(
            "LDAP sync skipped group %s: %s",
            group_dn,
            reason,
            extra={"action": "ldap_sync_group_skipped", "group_dn": group_dn, "reason": reason},
        )

    def skip_member(self, group_dn: str, member_dn: str, reason: str) -> None:
        self.members_skipped += 1
        self._category("skipped_members").add(
            {"group_dn": group_dn, "member_dn": member_dn, "reason": reason}
        )

    def op_failure(self, group_dn: str, op: str, user_id: uuid.UUID, error: str) -> None:
        self._category("op_failures").add(
            {"group_dn": group_dn, "op": op, "user_id": str(user_id), "error": error}
        )
        logger.warning(
            "LDAP sync %s failed for user %s in %s: %s",
            op,
            user_id,
            group_dn,
            error,
            extra={"action": "ldap_sync_op_failed", "group_dn": group_dn, "op": op},
        )

    def provision_race(self, group_dn: str, email: str) -> None:
        self._category("provision_races").add(
            {"group_dn": group_dn, "email": email, "reason": PROVISION_RACE_RECOVERED}
        )

    def drift_collision(self, group_dn: str, member_dn: str, reason: str) -> None:
        # C6: recorded apart from skip_member. A repair WAS skipped (the run
        # is still partial via degraded), but the member is a proven
        # directory answer and reconciles into the group regardless, so it
        # must not double-count as both skipped and added.
        self._category("drift_collisions").add(
            {"group_dn": group_dn, "member_dn": member_dn, "reason": reason}
        )

    def suppress_removals(self, group_dn: str, unresolved: int, would_remove: int) -> None:
        self._category("suppressed_removals").add(
            {"group_dn": group_dn, "unresolved": unresolved, "would_remove": would_remove}
        )

    def sweep_note(self, reason: str, **fields) -> None:
        """A "sweep" detail record for the deactivation pass itself
        (enumeration_unavailable, breaker_tripped): degrading events distinct
        from any individual user's outcome."""
        self._category("sweep").add({"reason": reason, **fields})
        logger.warning(
            "LDAP deactivation sweep note: %s",
            reason,
            extra={"action": "ldap_sync_sweep_note", "reason": reason, **fields},
        )

    def record_deactivated(self, user_id: uuid.UUID, email: str) -> None:
        self.users_deactivated += 1
        self._category("deactivated").add({"user_id": str(user_id), "email": email})
        logger.info(
            "LDAP sync deactivated user %s (%s): proven absent or disabled",
            user_id,
            email,
            extra={"action": "ldap_sync_user_deactivated", "user_id": str(user_id)},
        )

    def record_reactivated(self, user_id: uuid.UUID, email: str) -> None:
        self.users_reactivated += 1
        self._category("reactivated").add({"user_id": str(user_id), "email": email})
        logger.info(
            "LDAP sync reactivated user %s (%s): proven present",
            user_id,
            email,
            extra={"action": "ldap_sync_user_reactivated", "user_id": str(user_id)},
        )

    def detail(self) -> dict:
        return {name: cat.dump() for name, cat in self._categories.items() if cat.records}

    def counts(self) -> dict[str, int]:
        """The run row's counter columns, by name."""
        return {
            "users_provisioned": self.users_provisioned,
            "members_added": self.members_added,
            "members_removed": self.members_removed,
            "members_skipped": self.members_skipped,
            "users_deactivated": self.users_deactivated,
            "users_reactivated": self.users_reactivated,
        }


def _classify_auth_source_and_active(
    group_dn: str,
    identity: ldap_service.LdapIdentity,
    tally: _Tally,
    identity_cache: dict[str, _RunIdentityOutcome],
    record,
) -> bool:
    """Check record.auth_source and record.is_active, recording and
    caching (via _cache_outcome) a skip when either fails. Returns True
    when record passed both checks (the caller should proceed: read
    record.id/.username for a snapshot, or continue on to the username
    drift check for a live ORM instance).

    record is duck-typed: a plain auth_service.UserSnapshot (the batch
    path, never mutated) or a live ORM User (the fresh-fetch/race-recovery
    path, about to be possibly mutated by the caller's drift check) both
    expose .auth_source/.is_active, and this function only READS them, so
    one implementation serves _ensure_ldap_user's snapshot branch and
    _finalize_ldap_user's live-instance branch identically (issue #513
    round-3 item 6: these were two copies of the same two checks).
    """
    if record.auth_source != "ldap":
        # Mirrors _authenticate_ldap: an email owned by a local account is
        # refused, never silently converted.
        tally.skip_member(group_dn, identity.dn, MEMBER_SKIP_EMAIL_OWNED_BY_LOCAL_ACCOUNT)
        _cache_outcome(
            identity_cache, identity.email, None, MEMBER_SKIP_EMAIL_OWNED_BY_LOCAL_ACCOUNT
        )
        return False
    if not record.is_active:
        # C5: inactive users are invisible to membership sync in both
        # directions, exactly like local accounts. Never re-added here; the
        # current_ids query below excludes their existing rows too, so an
        # admin deactivation is never undone by a later sync pass. Phase 4's
        # sweep is the only sync writer of is_active. NOT cached (round-3
        # item 1): is_active can flip mid-run via a concurrent admin
        # action, so every group's occurrence re-checks it fresh.
        tally.skip_member(group_dn, identity.dn, MEMBER_SKIP_USER_INACTIVE)
        _cache_outcome(identity_cache, identity.email, None, MEMBER_SKIP_USER_INACTIVE)
        return False
    return True


async def _finalize_ldap_user(
    db: AsyncSession,
    group_dn: str,
    identity: ldap_service.LdapIdentity,
    tally: _Tally,
    identity_cache: dict[str, _RunIdentityOutcome],
    user: User,
) -> uuid.UUID | None:
    """Given a FRESH, live ORM User row for identity.email (never a stale
    batch snapshot), apply the auth_source/is_active checks and the
    username drift repair, cache the outcome (via _cache_outcome), and
    return the resolved id (or None for a skip).

    Shared by _ensure_ldap_user's own-snapshot mutation path and
    _provision_or_recover's race-recovery path: both end up holding a live
    ORM instance at this point and need identical finishing logic (issue
    #513 item 1's regression fix keeps this the ONLY place that reads
    .auth_source/.is_active/.username off a live ORM instance and possibly
    mutates one, so a rollback anywhere else in the run can never strand a
    caller mid-attribute-access).
    """
    if not _classify_auth_source_and_active(group_dn, identity, tally, identity_cache, user):
        return None
    user_id = user.id
    if user.username != identity.username:
        # Username drift repair: login never refreshes the stored username,
        # so directory renames drift. A uniqueness collision skips only the
        # repair; the member is still a proven directory answer and its
        # membership still reconciles.
        old_username = user.username
        user.username = identity.username
        try:
            await db.commit()
            logger.info(
                "LDAP sync repaired username drift: %s to %s",
                old_username,
                identity.username,
                extra={"action": "ldap_sync_username_repaired", "user_id": str(user_id)},
            )
        except IntegrityError:
            await db.rollback()
            tally.drift_collision(group_dn, identity.dn, MEMBER_SKIP_USERNAME_DRIFT_COLLISION)
    _cache_outcome(identity_cache, identity.email, user_id)
    return user_id


async def _provision_or_recover(
    db: AsyncSession,
    group_dn: str,
    identity: ldap_service.LdapIdentity,
    tally: _Tally,
    identity_cache: dict[str, _RunIdentityOutcome],
    not_grouped: "auth_service.NotGroupedResolver",
) -> uuid.UUID | None:
    """Create a new HERD user for identity, or recover a concurrently
    created one via IntegrityError-retry-as-lookup.

    Shared by _ensure_ldap_user's "no existing row" path (a batch miss) and
    its rare "existing row vanished between the batch snapshot and a drift
    repair" path, so both go through identical provisioning/race logic.
    not_grouped (item 6) is the run-level lazy resolver threaded all the
    way into create_ldap_user, so this provisioning path and the
    reconciler's own explicit add loop agree on the same resolved
    "Not Grouped" id within one run.
    """
    try:
        # not_grouped is the SAME resolver object create_ldap_user's
        # internal auto-assign consults (issue #513 round-3 item 3): no
        # separate .get(db) call is needed here, since the resolver caches
        # its own result and create_ldap_user calls it exactly once.
        user = await auth_service.create_ldap_user(
            db, identity.email, identity.username, not_grouped=not_grouped
        )
        tally.users_provisioned += 1
        # Freshly provisioned from this identity: source, username, and
        # is_active (default True) are correct by construction, no further
        # checks needed.
        _cache_outcome(identity_cache, identity.email, user.id)
        return user.id
    except IntegrityError:
        # Either a concurrent JIT login provisioned this email (retry as a
        # lookup and proceed) or the username belongs to another account
        # (skip; never take over an existing identity).
        user = await auth_service.get_user_by_email(db, identity.email)
        if user is None:
            tally.skip_member(group_dn, identity.dn, MEMBER_SKIP_USERNAME_TAKEN)
            # Round-2 item 5: deliberately NOT cacheable (see
            # _CACHEABLE_SKIP_REASONS). Not stable within a run: a LATER
            # member's drift repair can rename away the blocking account
            # and free the username, so a repeat occurrence of this same
            # email in a later group must re-attempt resolution from
            # scratch rather than replay a skip that may no longer hold.
            return None
        tally.provision_race(group_dn, identity.email)
    return await _finalize_ldap_user(db, group_dn, identity, tally, identity_cache, user)


async def _ensure_ldap_user(
    db: AsyncSession,
    group_dn: str,
    identity: ldap_service.LdapIdentity,
    tally: _Tally,
    known_users: "dict[str, auth_service.UserSnapshot]",
    identity_cache: dict[str, _RunIdentityOutcome],
    not_grouped: "auth_service.NotGroupedResolver",
) -> uuid.UUID | None:
    """Resolve one desired identity to a HERD user id, provisioning if needed.

    Lookup is by EMAIL, the key JIT provisioning and login resolution trust.
    Returns None when the member must be skipped (collision categories per
    ADR 0011); a recovered provisioning race proceeds.

    known_users (issue #513 item 1) is the caller's batched email-to-
    UserSnapshot dict for this group's proven members (one WHERE email IN
    (...) query per group instead of one SELECT per member), of plain
    SNAPSHOTS, never ORM instances: a snapshot cannot be expired by a LATER
    member's rollback elsewhere in this same loop (the regression the
    original item-1 cut shipped: an ORM instance held here could be
    expired by create_ldap_user's or the drift-repair's own rollback,
    raising MissingGreenlet on the NEXT member's attribute read, outside
    any per-op try, failing the WHOLE run). A batch miss, or a snapshot
    that needs a MUTATING repair, falls back to a fresh, live ORM fetch via
    _provision_or_recover / _finalize_ldap_user, since only a live instance
    can be safely written to.

    identity_cache (item 2) is the run-level memo: on a hit, this function
    replays the CACHED classification against this call's own
    group_dn/identity.dn (skip_member for a skip; a bare return for
    success) without touching the DB again, and returns without falling
    through to any of the branches below. See _RunIdentityOutcome and
    _cache_outcome for exactly which outcomes are cacheable at all (round-3
    item 1: MEMBER_SKIP_USER_INACTIVE is NOT, since is_active is
    admin-mutable mid-run; _reconcile_mapping's add loop carries the other
    half of that fix, a live re-verification right before an add so a
    stale cache-hit success cannot add a since-deactivated user).

    not_grouped (item 6) is threaded into the provisioning path so
    create_ldap_user's internal "Not Grouped" auto-assign agrees with this
    run's cached id, the same one _reconcile_mapping's explicit add loop
    uses.

    Cross-reference (S5): auth_service._authenticate_ldap resolves the same
    identity shape on login but never repairs username drift and never
    retries a provisioning race as a lookup; it refuses instead. That
    divergence is DESIGNED: this function runs inside a long-lived
    reconcile pass whose job is to repair drift and recover races proactively,
    while login is a narrow, latency-sensitive path that must fail closed
    rather than silently mutate an account mid-authentication. Do not "fix"
    one to match the other.
    """
    cached = identity_cache.get(identity.email)
    if cached is not None:
        if cached.skip_reason is not None:
            tally.skip_member(group_dn, identity.dn, cached.skip_reason)
        return cached.user_id

    snapshot = known_users.get(identity.email)
    if snapshot is None:
        return await _provision_or_recover(
            db, group_dn, identity, tally, identity_cache, not_grouped
        )

    if not _classify_auth_source_and_active(group_dn, identity, tally, identity_cache, snapshot):
        return None

    if snapshot.username == identity.username:
        # No mutation needed: the snapshot's fields are already final for
        # this member, so no fresh ORM fetch is spent at all (the whole
        # point of item 1's batching: most members need no per-member
        # query beyond the group's one batched fetch).
        _cache_outcome(identity_cache, identity.email, snapshot.id)
        return snapshot.id

    # Username differs: a mutating repair is needed. A snapshot cannot be
    # re-attached to the session for a write, and reusing its (possibly
    # now-stale) in-memory data for one risks clobbering a concurrent
    # change, so a fresh, live ORM instance is loaded right here.
    user = await auth_service.get_user_by_email(db, identity.email)
    if user is None:
        # Deleted between the batch snapshot and this repair attempt: a
        # genuine concurrent race, not the expired-instance bug item 1
        # fixes. Fall through to the same path a fresh batch miss takes.
        return await _provision_or_recover(
            db, group_dn, identity, tally, identity_cache, not_grouped
        )
    return await _finalize_ldap_user(db, group_dn, identity, tally, identity_cache, user)


async def _reverify_still_present(
    db: AsyncSession, user_ids: list[uuid.UUID]
) -> dict[uuid.UUID, bool]:
    """Batch, chunked {user_id: is_active} re-fetch for ids about to be
    added to a group (round-3 item 1's live re-verification of a
    potentially-stale identity_cache hit; see _reconcile_mapping's to_add
    loop). Mirrors auth_service.get_users_by_emails' own chunking (issue
    #513 item 3, reusing its constant): asyncpg's wire protocol caps a
    single prepared statement at 32767 bind parameters, and user_ids is a
    caller-supplied add set with no size bound of its own.

    An id absent from the returned dict has no row at all: the user was
    deleted between an earlier mapped group's cached success and this
    group's add. That is distinct from a present id mapped to False (a
    real, currently-inactive row); see _reconcile_mapping for how the two
    are recorded under different skip reasons and treated differently for
    group-presence credit.
    """
    out: dict[uuid.UUID, bool] = {}
    if not user_ids:
        return out
    chunk_size = auth_service._EMAIL_LOOKUP_CHUNK_SIZE
    for start in range(0, len(user_ids), chunk_size):
        chunk = user_ids[start : start + chunk_size]
        rows = (await db.execute(select(User.id, User.is_active).where(User.id.in_(chunk)))).all()
        for row in rows:
            out[row.id] = row.is_active
    return out


async def _ldap_member_ids(db: AsyncSession, herd_group_id: uuid.UUID) -> set[uuid.UUID]:
    """The ids of the HERD group's members whose accounts are LDAP accounts."""
    return set(
        (
            await db.execute(
                select(GroupMember.user_id)
                .join(User, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == herd_group_id, User.auth_source == "ldap")
            )
        )
        .scalars()
        .all()
    )


async def _reconcile_mapping(
    db: AsyncSession,
    *,
    mapping_id: uuid.UUID,
    group_dn: str,
    herd_group_id: uuid.UUID,
    directory_name: str,
    tally: _Tally,
    identity_cache: dict[str, _RunIdentityOutcome],
    not_grouped: "auth_service.NotGroupedResolver",
    unread_member_ids: set[uuid.UUID],
    run_holder: "ldap_service.RunConnection | None" = None,
) -> set[uuid.UUID]:
    """Reconcile one mapped group; returns the desired_ids resolved this
    pass (the ADR 0011 phase 4 group-presence credit set), empty on any
    fail-closed skip. Accumulated by execute_run across all mappings so the
    deactivation sweep can treat "resolved as a member this run" as proof of
    presence without a second directory search.

    unread_member_ids (IAM-SWEEP-11): when the group is skipped because the
    directory could not be read (directory_unavailable,
    member_resolution_unavailable), its HERD group's LDAP members are added
    here, so the sweep holds back their deactivation: the credit the group
    would have given is missing, and for a member outside LDAP_USER_BASE_DN
    the pass proved nothing. HERD stores no DN, so it cannot tell such a
    member from one the presence listing covers, and adds every LDAP member
    of the HERD group. A dangling_dn skip adds nothing; the directory answered
    that one.

    identity_cache and not_grouped are run-level state threaded through
    from execute_run (issue #513 items 2, 4, 6): identity_cache lets a user
    in multiple mapped groups resolve once for the whole run, and
    not_grouped lazily resolves and caches the "Not Grouped" group id so
    both this function's explicit adds and _ensure_ldap_user's provisioning
    path (via create_ldap_user's own internal auto-assign) agree on one
    value, resolved only once, on whichever of them needs it first.
    run_holder (item 2/3) is the run-scoped shared connection to reuse for
    fetch_group/resolve_members, explicitly passed rather than read from
    any module state.
    """
    try:
        entry = await ldap_service.fetch_group(group_dn, run_holder=run_holder)
    except ldap_service.LdapUnavailableError as exc:
        tally.skip_group(group_dn, GROUP_SKIP_DIRECTORY_UNAVAILABLE, str(exc))
        unread_member_ids |= await _ldap_member_ids(db, herd_group_id)
        return set()
    if entry is None:
        # The directory answered: the DN resolves nothing (rename or OU
        # move). Fail-closed; the admin re-creates the mapping.
        tally.skip_group(group_dn, GROUP_SKIP_DANGLING_DN)
        return set()

    new_name = entry.name[:DIRECTORY_NAME_MAX]
    if new_name and new_name != directory_name:
        # Display-cache refresh on every successful fetch; a failed fetch
        # above kept the last cached value by returning early.
        await db.execute(
            update(LdapGroupMapping)
            .where(LdapGroupMapping.id == mapping_id)
            .values(directory_name=new_name)
        )
        await db.commit()

    try:
        resolutions = await ldap_service.resolve_members(entry.member_dns, run_holder=run_holder)
    except ldap_service.LdapUnavailableError as exc:
        # A raise mid-batch discarded the whole batch; a half-resolved
        # desired set must never drive removals.
        tally.skip_group(group_dn, GROUP_SKIP_MEMBER_RESOLUTION_UNAVAILABLE, str(exc))
        unread_member_ids |= await _ldap_member_ids(db, herd_group_id)
        return set()

    desired_ids: set[uuid.UUID] = set()
    unresolved_existing_count = 0
    proven_identities: list[ldap_service.LdapIdentity] = []
    for member_dn, resolution in zip(entry.member_dns, resolutions):
        if resolution.identity is None:
            # An answer the directory gave (entry gone, or present without
            # the attributes JIT needs): counted, does not fail the group.
            reason = resolution.skip_reason or "unknown"
            tally.skip_member(group_dn, member_dn, reason)
            if reason in _REMOVAL_SUPPRESSING_REASONS:
                unresolved_existing_count += 1
            continue
        proven_identities.append(resolution.identity)
    # Issue #1448: a member value that is not text names someone the directory
    # lists but HERD cannot identify, so, like an unidentifiable entry, it is a
    # skip that suppresses this group's removals (IAM-SYNC-5).
    for _ in range(entry.unreadable_members):
        tally.skip_member(group_dn, MEMBER_DN_NOT_TEXT, ldap_service.MEMBER_SKIP_NOT_TEXT)
        if ldap_service.MEMBER_SKIP_NOT_TEXT in _REMOVAL_SUPPRESSING_REASONS:
            unresolved_existing_count += 1

    # Item 1: one batched WHERE email IN (...) per group instead of one
    # get_user_by_email SELECT per member (of plain UserSnapshot rows, see
    # auth_service.get_users_by_emails and _ensure_ldap_user's docstring
    # for why: an ORM instance here would be exposed to expiry by a LATER
    # member's rollback in this same loop). Emails already classified
    # earlier THIS RUN (item 2's memo) are excluded: _ensure_ldap_user will
    # hit the cache for them without ever consulting known_users, so
    # fetching them again here would be pure waste.
    emails_to_fetch = {
        identity.email for identity in proven_identities if identity.email not in identity_cache
    }
    known_users = await auth_service.get_users_by_emails(db, emails_to_fetch)

    member_dn_by_user_id: dict[uuid.UUID, str] = {}
    for identity in proven_identities:
        user_id = await _ensure_ldap_user(
            db, group_dn, identity, tally, known_users, identity_cache, not_grouped
        )
        if user_id is not None:
            desired_ids.add(user_id)
            member_dn_by_user_id.setdefault(user_id, identity.dn)

    current_ids = set(
        (
            await db.execute(
                select(GroupMember.user_id)
                .join(User, GroupMember.user_id == User.id)
                .where(
                    GroupMember.group_id == herd_group_id,
                    User.auth_source == "ldap",
                    # C5: an inactive user's existing membership is invisible
                    # to the diff, so it is never removed either.
                    User.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )

    # Not_grouped resolved (or cache-hit) ONCE for the whole add loop
    # (issue #513 round-3 item 6), not once per add.
    not_grouped_id = await not_grouped.get(db)

    # Sorted for deterministic apply order (and deterministic detail).
    to_add = sorted(desired_ids - current_ids, key=str)
    # Round-3 item 1: a cache-hit SUCCESS in identity_cache can be stale by
    # the time this specific group's add actually runs, if an admin
    # deactivated the user (or the row itself was deleted) between an
    # EARLIER group's classification (which cached the success) and now; a
    # fresh classification would catch a since-deactivated or
    # since-deleted user, but a cache hit deliberately skips the DB round
    # trip to avoid the very N+1 items 1/2 exist to kill. One extra
    # batched, chunked live check here, bounded by the number of ids
    # actually about to be ADDED (never the whole membership), closes that
    # gap without reintroducing it.
    presence = await _reverify_still_present(db, to_add)
    for user_id in to_add:
        if user_id not in presence:
            # The row itself is gone (e.g. deleted between an earlier
            # group's cached success and this group's add): a distinct
            # reason from MEMBER_SKIP_USER_INACTIVE, and this pass's
            # group-presence credit is forfeited too (desired_ids, the
            # returned set) since there is no row left for the
            # deactivation sweep to reactivate.
            tally.skip_member(
                group_dn,
                member_dn_by_user_id.get(user_id, str(user_id)),
                MEMBER_SKIP_USER_MISSING,
            )
            desired_ids.discard(user_id)
            continue
        if not presence[user_id]:
            # Proven active when classified, proven inactive now: record
            # exactly like a fresh classification would have, but never
            # cache it (this is a runtime re-check, not identity_cache).
            # The row still exists, so group-presence credit is kept
            # (unlike the missing-row case above): a since-reactivated
            # user must still be recognized present by the deactivation
            # sweep.
            tally.skip_member(
                group_dn,
                member_dn_by_user_id.get(user_id, str(user_id)),
                MEMBER_SKIP_USER_INACTIVE,
            )
            continue
        try:
            await group_service._add_member_resolved(db, herd_group_id, user_id, not_grouped_id)
            tally.members_added += 1
        except IntegrityError as exc:
            # C3: not every IntegrityError here is the benign concurrent
            # duplicate. A commit-time FK violation (the user or group
            # vanished mid-run) raises IntegrityError too, and silently
            # treating it as a no-op would void the add while the run
            # reports success. Disambiguate by proof: the row exists means
            # a concurrent admin already added it (benign); absent means
            # the add never landed (a genuine apply failure).
            await db.rollback()
            exists = (
                await db.execute(
                    select(GroupMember.user_id).where(
                        GroupMember.group_id == herd_group_id,
                        GroupMember.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if exists is None:
                tally.op_failure(group_dn, "add", user_id, str(exc))
        except Exception as exc:
            await db.rollback()
            tally.op_failure(group_dn, "add", user_id, str(exc))

    removals = current_ids - desired_ids
    if unresolved_existing_count:
        # C4: the removal set for this group is unprovable this pass (an
        # unresolvable existing entry could be any current row), so the
        # remove pass does not run at all. Only record the suppression when
        # it would have mattered (a nonempty removal set); the run is
        # already degraded via the member skips above either way.
        if removals:
            tally.suppress_removals(group_dn, unresolved_existing_count, len(removals))
    else:
        for user_id in sorted(removals, key=str):
            try:
                if await group_service.remove_member(db, herd_group_id, user_id):
                    tally.members_removed += 1
            except Exception as exc:
                await db.rollback()
                tally.op_failure(group_dn, "remove", user_id, str(exc))

    return desired_ids


async def _run_deactivation_sweep(
    db: AsyncSession,
    tally: _Tally,
    credited_user_ids: set[uuid.UUID],
    run_holder: "ldap_service.RunConnection | None" = None,
    unread_member_ids: frozenset[uuid.UUID] | set[uuid.UUID] = frozenset(),
) -> None:
    """ADR 0011 phase 4: absence-proof deactivation, disabled-filter, and the
    two-term circuit breaker, with an abort-exempt reactivation pass.

    Gated on settings.ldap_sync_deactivation_enabled: a disabled deployment
    is an unconditional no-op with no detail record (recording a "sweep"
    category here would mark every plain reconcile-only run "partial" for a
    feature the deployment never opted into).

    run_holder (issue #513 item 7): shares the run's connection with
    present_emails/disabled_emails exactly like _reconcile_mapping's
    fetch_group/resolve_members calls, so a run with mappings AND an
    enabled sweep pays only ONE connect+TLS+bind cycle for the whole run.

    unread_member_ids (IAM-SWEEP-11): the LDAP members of the mapped groups
    this run could not read; their deactivation is held back
    (_hold_unread_groups). Reactivations are unaffected.

    Raises SyncLockLost, with no account changed, when the run no longer holds
    its lock at the start or, after the directory reads, right before the flips
    (IAM-SERIAL-5). A disabled sweep and one with nothing to flip write nothing,
    so they do not ask.
    """
    if not settings.ldap_sync_deactivation_enabled:
        return
    await _ensure_lock_held("sweep")

    try:
        present = await ldap_service.present_emails(run_holder=run_holder)
        disabled = (
            await ldap_service.disabled_emails(run_holder=run_holder)
            if settings.ldap_disabled_filter
            else frozenset()
        )
    except (ldap_service.LdapUnavailableError, ValueError) as exc:
        # Error is never absence: reactivations are ALSO skipped here, since
        # presence was not proven either. Zero user changes this pass.
        tally.sweep_note(SWEEP_REASON_ENUMERATION_UNAVAILABLE, error=str(exc))
        return

    candidates = (await db.execute(select(User).where(User.auth_source == "ldap"))).scalars().all()
    swept = len(candidates)

    def present_for(user: User) -> bool:
        email = user.email.lower()
        # Group-presence credit counts as present but does NOT override the
        # disabled filter (checked LAST, so it can veto a credit-based
        # presence): a disabled account still listed in a mapped group must
        # still deactivate, matching the ADR's disabled-equals-proven-absent
        # rule. This ordering is load-bearing.
        credited_or_seen = user.id in credited_user_ids or email in present
        return credited_or_seen and email not in disabled

    to_deactivate = sorted(
        (u for u in candidates if u.is_active and not present_for(u)), key=lambda u: str(u.id)
    )
    to_reactivate = sorted(
        (u for u in candidates if not u.is_active and u.deactivated_by_sync and present_for(u)),
        key=lambda u: str(u.id),
    )

    if present.unreadable_entries:
        to_deactivate = await _hold_unreadable(db, tally, present, disabled, to_deactivate)
    if unread_member_ids:
        to_deactivate = await _hold_unread_groups(
            db, tally, disabled, to_deactivate, unread_member_ids
        )

    # Breaker check BEFORE applying anything: neither list has been touched
    # yet. STRICT exceeds on both terms; boundary-equal never aborts.
    count = len(to_deactivate)
    percent = (count / swept * 100) if swept else 0.0
    aborted = count > (swept * settings.ldap_sync_deactivation_max_percent / 100) and (
        count > settings.ldap_sync_deactivation_min_count
    )

    if aborted:
        percent_display = round(percent, 2)
        tally.aborted = True
        tally.abort_error = (
            f"LDAP deactivation sweep aborted: {count} of {swept} candidates proven "
            f"absent or disabled ({percent_display}%), exceeding both "
            f"max_percent={settings.ldap_sync_deactivation_max_percent} and "
            f"min_count={settings.ldap_sync_deactivation_min_count}; no deactivations applied."
        )
        tally.sweep_note(
            SWEEP_REASON_BREAKER_TRIPPED, count=count, swept=swept, percent=percent_display
        )
    # Both directions apply as GUARDED updates (the #412 discipline): the
    # WHERE clause re-checks the gate at write time, so a concurrent admin
    # activate/deactivate on another replica (which the run advisory lock
    # does not cover) wins instead of being clobbered by this sweep's stale
    # in-memory snapshot. In particular a reactivation re-checks the
    # deactivated_by_sync provenance IN the update, making admin-outranks-
    # directory DB-enforced, not just snapshot-derived. Rows are recorded
    # in the tally only AFTER the commit succeeds and only when the
    # database reports the row actually changed: a failed commit must
    # never leave an audit row claiming flips that were rolled back.
    if aborted:
        to_deactivate = []
    if to_deactivate or to_reactivate:
        # The enumeration above can take minutes, long enough to lose the lock.
        await _ensure_lock_held("sweep_writes")
    applied_deactivated, applied_reactivated = await _apply_sweep_flips(
        db, to_deactivate=to_deactivate, to_reactivate=to_reactivate
    )
    for user_id, email in applied_deactivated:
        tally.record_deactivated(user_id, email)
    for user_id, email in applied_reactivated:
        tally.record_reactivated(user_id, email)


def _held_candidates(
    present: "ldap_service.PresentEmails", disabled: frozenset[str], to_deactivate: list[User]
) -> list[User]:
    """The deactivation candidates IAM-SWEEP-10 holds back.

    A candidate the disabled filter matched is never held: that deactivation is
    proven by the directory saying so, not by absence. Of the rest, when any
    entry with an unreadable email has no readable username either
    (unidentified_entries), nothing ties it to one account, so every one is
    held; otherwise only those whose stored username, casefolded, equals a
    username of such an entry (held_usernames). Casefolded because a username
    provisioned from the typed login name can differ in case from the
    directory's value, and holding one account too many is the safe direction.
    """
    unproven = [u for u in to_deactivate if u.email.lower() not in disabled]
    if present.unidentified_entries:
        return unproven
    return [u for u in unproven if u.username.casefold() in present.held_usernames]


async def _hold_unread_groups(
    db: AsyncSession,
    tally: _Tally,
    disabled: frozenset[str],
    to_deactivate: list[User],
    unread_member_ids: frozenset[uuid.UUID] | set[uuid.UUID],
) -> list[User]:
    """IAM-SWEEP-11: hold back the deactivation of every member of a mapped
    group this pass could not read (_reconcile_mapping's unread_member_ids),
    except one the disabled filter proved; return the deactivations that stand.

    A pass that holds any records one `sweep` record (group_unread, with held,
    the count held, and held_passes, the number of consecutive passes, this one
    included, that held something back for this reason) and logs one ERROR of
    fixed text with those counts (action ldap_sync_deactivation_held_group_unread);
    the run is partial already through the skipped group. The hold has no bound:
    a held member stays active for as long as the group stays unread."""
    held_ids = {
        u.id for u in to_deactivate if u.id in unread_member_ids and u.email.lower() not in disabled
    }
    if held_ids:
        held_passes = await _previous_hold_passes(db, SWEEP_REASON_GROUP_UNREAD) + 1
        tally.sweep_note(SWEEP_REASON_GROUP_UNREAD, held=len(held_ids), held_passes=held_passes)
        logger.error(
            "LDAP deactivation sweep held back %d deactivation(s): a mapped group they "
            "belong to could not be read this pass; held %d pass(es) in a row",
            len(held_ids),
            held_passes,
            extra={
                "action": "ldap_sync_deactivation_held_group_unread",
                "held": len(held_ids),
                "held_passes": held_passes,
            },
        )
    return [u for u in to_deactivate if u.id not in held_ids]


async def _previous_hold_passes(db: AsyncSession, reason: str) -> int:
    """How many passes in a row before this one held deactivations back for
    reason (email_unreadable, IAM-SWEEP-10, or group_unread, IAM-SWEEP-11):
    the `held_passes` of the latest finished run's sweep record of that reason
    that held anything, or 0 (one indexed read of the newest finished row)."""
    detail = (
        await db.execute(
            select(LdapSyncRun.detail)
            .where(LdapSyncRun.finished_at.is_not(None))
            .order_by(LdapSyncRun.finished_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    for record in (detail or {}).get("sweep") or []:
        if record.get("reason") == reason and record.get("held"):
            return int(record.get("held_passes") or 0)
    return 0


async def _hold_unreadable(
    db: AsyncSession,
    tally: _Tally,
    present: "ldap_service.PresentEmails",
    disabled: frozenset[str],
    to_deactivate: list[User],
) -> list[User]:
    """IAM-SWEEP-10: hold back the deactivations an unreadable directory email
    leaves unproven, record why, and return the deactivations that stand.

    The run gets a `sweep` record (email_unreadable) with the entries that
    could not be read, how many of them could not be identified by username,
    how many candidates were held, and held_passes, the number of consecutive
    passes, this one included, that held something back. A pass that holds
    anything logs one ERROR (action ldap_sync_deactivation_held): a hold that
    lasts is a directory problem an operator must fix, since a user who can
    write their own email attribute could otherwise freeze deactivations.
    """
    held = _held_candidates(present, disabled, to_deactivate)
    held_ids = {u.id for u in held}
    held_passes = (
        (await _previous_hold_passes(db, SWEEP_REASON_EMAIL_UNREADABLE)) + 1 if held else 0
    )
    tally.sweep_note(
        SWEEP_REASON_EMAIL_UNREADABLE,
        unreadable_entries=present.unreadable_entries,
        unidentified_entries=present.unidentified_entries,
        held=len(held),
        held_passes=held_passes,
    )
    if held:
        logger.error(
            "LDAP deactivation sweep held back %d deactivation(s): %d directory entr(ies) "
            "have an email value that is not text (%d with no readable username, which "
            "holds back every unproven deactivation); held %d pass(es) in a row",
            len(held),
            present.unreadable_entries,
            present.unidentified_entries,
            held_passes,
            extra={
                "action": "ldap_sync_deactivation_held",
                "held": len(held),
                "unreadable_entries": present.unreadable_entries,
                "unidentified_entries": present.unidentified_entries,
                "held_passes": held_passes,
            },
        )
    return [u for u in to_deactivate if u.id not in held_ids]


async def _apply_sweep_flips(
    db: AsyncSession,
    *,
    to_deactivate: list[User],
    to_reactivate: list[User],
) -> tuple[list[tuple[uuid.UUID, str]], list[tuple[uuid.UUID, str]]]:
    """Apply sweep flag flips as guarded updates; return what actually landed.

    Reactivations are EXEMPT from the breaker (callers pass an empty
    to_deactivate on abort; the safe direction still applies).
    """
    applied_deactivated: list[tuple[uuid.UUID, str]] = []
    applied_reactivated: list[tuple[uuid.UUID, str]] = []
    for user in to_deactivate:
        result = await db.execute(
            update(User)
            .where(User.id == user.id, User.is_active.is_(True))
            .values(is_active=False, deactivated_by_sync=True)
        )
        if result.rowcount == 1:
            applied_deactivated.append((user.id, user.email))
    # The guarded WHERE re-excludes admin-deactivated rows
    # (deactivated_by_sync False) even if the row changed after this
    # sweep's snapshot was taken.
    for user in to_reactivate:
        result = await db.execute(
            update(User)
            .where(
                User.id == user.id,
                User.is_active.is_(False),
                User.deactivated_by_sync.is_(True),
            )
            .values(is_active=True, deactivated_by_sync=False)
        )
        if result.rowcount == 1:
            applied_reactivated.append((user.id, user.email))
    if applied_deactivated or applied_reactivated:
        # One commit for the whole sweep: simple column flips with no
        # cross-row invariants, unlike the per-op membership applies above.
        # A commit failure propagates BEFORE anything is recorded, so the
        # audit row can never claim flips that were rolled back.
        await db.commit()
    return applied_deactivated, applied_reactivated


# The last write of a run's row (IAM-RUN-7). A connection that is gone may take any time
# to say so, so each try is bounded (the value of LOCK_HELD_READ_DEADLINE_SECONDS below:
# no answer in that time counts as none). The window bounds the tries together, since the
# run still holds its slot, and a cancelled run its process: long enough for a try cut off
# at its bound and one more on a new connection, and for a Postgres that restarts.
OUTCOME_TRY_SECONDS = 5
OUTCOME_WINDOW_SECONDS = 10
OUTCOME_PAUSE_SECONDS = 1
# How long Postgres lets the transaction of one try sit idle before it ends that session
# itself. A network that drops between the write and its commit, unnoticed by the server,
# would otherwise leave the old session holding the row's lock, and every later try would
# wait for it. The write is answered, or given up and cancelled, at most
# OUTCOME_TRY_SECONDS after its try began, so a first try's lock is gone after
# 5 + 3 = 8 of the window's 10 seconds, and the second try, which waits for it by then,
# still has 2 to write the row. No step of a try waits for anything but Postgres, so only
# a process that stalls this long between two statements loses a live transaction to it,
# and that is a failed try like any other.
OUTCOME_IDLE_SECONDS = 3

# What no Postgres text column takes: a NUL, and a surrogate code point, which no UTF-8
# text can hold (the characters execution's storable_driver_value replaces, #1804).
_UNSTORABLE_CHARACTER = re.compile("[\x00\ud800-\udfff]")


def _storable_text(value: str) -> str:
    """`value` with each character a text column refuses as its JSON escape (`\\u0000`).
    An exception's text can quote one a directory sent; every try at the run's row would
    be refused for it, and the run's outcome lost with the text."""
    return _UNSTORABLE_CHARACTER.sub(lambda found: f"\\u{ord(found[0]):04x}", value)


async def _drop_uncommitted_work(db: AsyncSession) -> asyncio.CancelledError | None:
    """Roll back what the run had not committed. A failure is dropped: it means the
    run's connection is gone, and the uncommitted work with it. Bounded, since a
    connection that is gone may not answer. A cancellation that arrives here is
    returned, to be raised once the run's outcome is written."""
    try:
        async with asyncio.timeout(OUTCOME_TRY_SECONDS):
            await db.rollback()
    except asyncio.CancelledError as exc:
        return exc
    except Exception:
        pass
    return None


async def _write_outcome(db: AsyncSession, run_id: uuid.UUID, outcome: dict) -> str | None:
    """One try at the run row's last write, and its commit.

    A compare-and-swap like the reaper's: it changes this run's row only while it is
    `running`, so a row the reaper has ended keeps what the reaper wrote. A row that
    already has this outcome's own finished_at counts as a match: an earlier try was
    committed and its answer lost. Returns None when the row holds the outcome, else the
    status the row has ("missing" without a row). RETURNING, and the read when nothing
    matched, also reload the caller's run object, which a rollback expires.

    On Postgres the transaction first bounds its own idle time (OUTCOME_IDLE_SECONDS), on
    the connection that then writes the row and before it takes the row's lock. SET LOCAL
    ends with the transaction, so the connection goes back to the pool without it.
    """
    reload = {"populate_existing": True}
    if advisory_lock.is_postgres_dialect(db.get_bind().dialect.name):
        idle_ms = int(OUTCOME_IDLE_SECONDS * 1000)
        await db.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = '{idle_ms}ms'"))
    written = await db.execute(
        update(LdapSyncRun)
        .where(
            LdapSyncRun.id == run_id,
            or_(
                LdapSyncRun.status == "running",
                LdapSyncRun.finished_at == outcome["finished_at"],
            ),
        )
        .values(**outcome)
        .returning(LdapSyncRun)
        .execution_options(synchronize_session=False, **reload)
    )
    kept = None
    if written.scalar_one_or_none() is None:
        row = await db.get(LdapSyncRun, run_id, **reload)
        kept = "missing" if row is None else row.status
    await db.commit()
    return kept


async def _finish_run(
    db: AsyncSession,
    run_id: uuid.UUID,
    *,
    status: str,
    error: str | None,
    tally: _Tally,
    cancelled: asyncio.CancelledError | None,
) -> None:
    """Record how the run ended: in the log first, then in its row (IAM-RUN-7).

    The log line comes before the first try, so the status and the counts are in the
    log whatever becomes of the write. A try that fails is rolled back, which gives a dead
    connection up, so the next one takes a new one and a pool of one is enough
    (IAM-SERIAL-4). The second follows at once and the later ones after a pause, until
    the window is over. Then the failure is logged and raised, and the row stays
    `running` for the reaper (IAM-RUN-6).

    A cancellation during the write does not end the tries, or it would cost the row an
    outcome the run already has; it is raised when they are over. So is `cancelled`, the
    one the run was stopped by, and always instead of the write's own failure: the
    shutdown in main.py waits for a CancelledError and nothing else.
    """
    fields = {"run_id": str(run_id), "status": status, **tally.counts()}
    logger.info(
        "LDAP sync run finished: %s",
        status,
        extra={"action": "ldap_sync_run_finished", **fields},
    )
    outcome = {
        "status": status,
        "error": error,
        "finished_at": datetime.now(timezone.utc),
        "detail": tally.detail(),
        **tally.counts(),
    }
    clock = asyncio.get_running_loop().time
    deadline = clock() + OUTCOME_WINDOW_SECONDS
    tries, pause = 0, 0
    while True:
        tries += 1
        try:
            if pause:
                await asyncio.sleep(pause)
            async with asyncio.timeout_at(min(deadline, clock() + OUTCOME_TRY_SECONDS)):
                kept = await _write_outcome(db, run_id, outcome)
            break
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
            failure = exc
        except Exception as exc:
            failure = exc
        cancelled = await _drop_uncommitted_work(db) or cancelled
        pause = 0 if tries == 1 else OUTCOME_PAUSE_SECONDS
        if clock() + pause >= deadline:
            logger.error(
                "LDAP sync run finalize commit failed",
                exc_info=failure,
                extra={
                    "action": "ldap_sync_run_finalize_commit_failed",
                    "tries": tries,
                    **fields,
                },
            )
            raise (cancelled or failure) from None
        logger.warning(
            "LDAP sync run could not write its outcome; it tries again on a new connection",
            extra={
                "action": "ldap_sync_run_outcome_retry",
                "run_id": str(run_id),
                "tries": tries,
                "error_class": type(failure).__name__,
            },
        )
    if kept is not None:
        logger.warning(
            "LDAP sync run's row was already ended; its outcome is only in this log",
            extra={"action": "ldap_sync_run_already_ended", "row_status": kept, **fields},
        )
    if cancelled is not None:
        raise cancelled


async def execute_run(db: AsyncSession, run: LdapSyncRun) -> LdapSyncRun:
    """Execute the reconcile pass against an already-committed run row.

    Finalizes the row in a finally (finished_at is always set): "success"
    when nothing was skipped or failed, "partial" on any skip or per-op
    failure, "aborted" when the phase 4 circuit breaker tripped (overrides
    success/partial), "failed" only when the run-level machinery itself
    raised, in which case the exception is recorded and NOT re-raised (and
    takes precedence over "aborted" too, since it means something broke
    after the sweep already ran).

    A run that finds its lock gone (SyncLockLost, IAM-SERIAL-5) stops there and
    ends "failed" with the fixed LOCK_LOST_ERROR, also over a tripped breaker.
    What it did before stays, and stays counted.

    A task cancellation (asyncio.CancelledError, e.g. the phase 5 interval
    loop's task being cancelled mid-tick during service shutdown) is the one
    exception to "not re-raised": CancelledError is a BaseException, not an
    Exception, so the except Exception arm below never catches it, and
    without a dedicated arm it would skip straight past this function's
    "failed runs record their cause" contract, committing status "failed"
    with error left None. The dedicated except records a fixed cause string
    and RE-RAISES (cancellation must keep propagating so the caller's
    task-cancel/await actually completes), while the finally below still
    runs first and commits the row exactly like any other failure: status
    "failed" (its default, since a mid-tick cancellation never reaches the
    success/partial/aborted assignment), with that cause string as the
    recorded error. No new status value: the five-valued vocabulary
    (running/success/partial/aborted/failed) is unchanged.

    The finally is _finish_run, which writes the outcome on a new connection when
    the session's own is gone, and lets a cancellation win over a write that fails.
    """
    run_id = run.id
    logger.info(
        "LDAP sync run started",
        extra={"action": "ldap_sync_run_started", "run_id": str(run_id), "trigger": run.trigger},
    )
    tally = _Tally()
    status = "failed"
    error: str | None = None
    # The cancellation the caller still has to see: the one that stopped the run, or
    # one that arrived in the rollback of an arm below.
    cancelled: asyncio.CancelledError | None = None
    try:
        mappings = (
            await db.execute(
                select(
                    LdapGroupMapping.id,
                    LdapGroupMapping.group_dn,
                    LdapGroupMapping.herd_group_id,
                    LdapGroupMapping.directory_name,
                ).order_by(LdapGroupMapping.created_at, LdapGroupMapping.id)
            )
        ).all()
        # ADR 0011 phase 4: accumulate every user id resolved as a member by
        # any mapping this run, the group-presence credit set the
        # deactivation sweep below treats as proven present without a
        # second directory search.
        credited_user_ids: set[uuid.UUID] = set()
        # IAM-SWEEP-11: members of the mapped groups this run could not read.
        unread_member_ids: set[uuid.UUID] = set()
        # Item 2: memoizes _ensure_ldap_user's classification per email for
        # the whole run. Items 4/6: auth_service.NotGroupedResolver resolves "Not
        # Grouped" LAZILY, on whichever of _reconcile_mapping's explicit
        # adds or _ensure_ldap_user's provisioning calls needs it first, so
        # a run with zero adds and zero provisioning never queries for it
        # at all, and both paths agree on the SAME resolved value.
        identity_cache: dict[str, _RunIdentityOutcome] = {}
        not_grouped = auth_service.NotGroupedResolver()
        # Item 3/7: one shared connection for every fetch_group/
        # resolve_members/present_emails/disabled_emails call this run
        # instead of one connect+TLS+bind cycle per call, covering both the
        # mapping loop and the sweep. run_connection() itself is a no-op
        # (opens nothing, closes nothing) when neither ever gets called, so
        # a mapping-less run with the sweep disabled costs nothing extra;
        # no separate needs_connection branch is needed here (issue #513
        # round-3 item 2).
        async with ldap_service.run_connection() as run_holder:
            for mapping_id, group_dn, herd_group_id, directory_name in mappings:
                await _ensure_lock_held("mapping")
                desired_ids = await _reconcile_mapping(
                    db,
                    mapping_id=mapping_id,
                    group_dn=group_dn,
                    herd_group_id=herd_group_id,
                    directory_name=directory_name,
                    tally=tally,
                    identity_cache=identity_cache,
                    not_grouped=not_grouped,
                    unread_member_ids=unread_member_ids,
                    run_holder=run_holder,
                )
                credited_user_ids |= desired_ids
            await _run_deactivation_sweep(
                db,
                tally,
                credited_user_ids,
                run_holder=run_holder,
                unread_member_ids=unread_member_ids,
            )
        status = "partial" if tally.degraded else "success"
        if tally.aborted:
            # Overrides success/partial; a later exception in this try block
            # (none currently possible after this point, but kept as the
            # documented ordering) would still win via the except branch.
            status = "aborted"
            error = tally.abort_error
    except asyncio.CancelledError as exc:
        # Mirrors the Exception arm below: a cancel delivered between a
        # per-op db.add and its commit (e.g. mid _reconcile_mapping) leaves a
        # torn, uncommitted write on the session. Without this rollback the
        # finally's commit would flush that partial write together with the
        # run-row finalization, silently landing a half-applied membership
        # change alongside a "failed" run. In this arm and the next two the
        # cause is recorded first, and the rollback may fail: the run's own
        # connection can be gone (a Postgres restart), and the finally's
        # write, on this same session, then takes a new one.
        error = "cancelled during service shutdown"
        cancelled = exc
        await _drop_uncommitted_work(db)
        raise
    except SyncLockLost as exc:
        error = LOCK_LOST_ERROR
        logger.warning(
            "LDAP sync run lost its lock; it stops before its next write",
            extra={
                "action": "ldap_sync_run_lock_lost",
                "run_id": str(run_id),
                "step": exc.step,
                "error_class": exc.error_class,
            },
        )
        cancelled = await _drop_uncommitted_work(db)
    except Exception as exc:
        error = _storable_text(str(exc))
        logger.exception(
            "LDAP sync run failed",
            extra={"action": "ldap_sync_run_failed", "run_id": str(run_id)},
        )
        cancelled = await _drop_uncommitted_work(db)
    finally:
        await _finish_run(db, run_id, status=status, error=error, tally=tally, cancelled=cancelled)
    return run


async def create_run(db: AsyncSession, trigger: str) -> LdapSyncRun:
    """Create and commit a run row with status "running" (the crash-corpse
    invariant: a run row exists and is visible before any directory work
    starts). Both start_background_run and run_sync go through this single
    source so the guarantee cannot drift between the two callers."""
    run = LdapSyncRun(trigger=trigger, status="running")
    db.add(run)
    await db.commit()
    return run


# ---------------------------------------------------------------------------
# Stale-run reaper (issue #528). A hard process death mid-run (OOM kill,
# container crash, power loss) never reaches execute_run's finally block, so
# the row it created via create_run is left at status "running" with
# finished_at null forever: the retention prune in ldap_sync_loop.py
# deliberately never touches running rows (they may be genuinely in flight),
# and nothing else flips them. This function is the reap. It has ONE cadence:
# the start of every sync run, whether triggered by the phase 5 interval loop
# or by sync-now, so an interval deployment and a sync-now-only one are both
# covered without the loop needing a reap call of its own.
#
# It runs INSIDE the run-serialization slot (see run_sync and
# start_background_run), never before it. Outside the slot the reap would
# also fire on a call that is about to raise SyncBusyError, which is exactly
# the moment another run is provably alive and holding the slot: the one
# case where a table-wide "flip every old running row" UPDATE could reach a
# live run's row rather than a corpse. Inside the slot, this process holds
# the only run in flight, so every other running row is either this
# replica's corpse or (on Postgres, where the advisory lock is
# cross-replica) another replica's corpse.
# ---------------------------------------------------------------------------

STALE_RUN_ERROR = "run did not finalize (process died mid-run)"


async def reap_stale_running_runs(db: AsyncSession) -> int:
    """Flip ldap_sync_runs rows stuck in status "running" past the effective
    stale threshold to "failed" (issue #528).

    The threshold is read through
    config.effective_ldap_sync_run_stale_seconds(), never from the raw
    setting: the accessor floors it at the larger of 60 seconds and twice
    the effective sync interval, so a value tuned at or below the interval
    (the default 7200 sits at exactly twice the default 3600 interval)
    cannot make the reaper fail runs that are merely slow.

    The frontend already renders a "running" row as stale after 30 minutes
    (PR #526) well before the backend's default 7200-second threshold here
    flips it; that ordering is intentional defense in depth, not a bug: the
    UI mitigation covers the common case immediately, while this reaper is
    the backstop that eventually corrects the audit record itself, on a
    longer, more conservative timer so it never races a merely slow (but
    still alive) run.

    Takes an AsyncSession and COMMITS it: callers hand it a session they own
    (see _reap_stale_running_runs_on_own_session, the only production call
    path) rather than one carrying uncommitted work of their own.

    Mirrors reservations' PENDING_PROVISION timeout backstop (issue #276,
    services/reservations/app/services/reservation_service.py's
    _claim_provision_transition): a single conditional
    UPDATE ... WHERE status = 'running' AND started_at < cutoff is a
    compare-and-swap, so a run whose finally block finalizes it (success,
    partial, aborted, or a genuine failure) between this function's cutoff
    computation and its UPDATE keeps that legitimate outcome, since the
    UPDATE simply matches zero rows for it. Returns the number of rows
    reaped.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=effective_ldap_sync_run_stale_seconds())
    result = await db.execute(
        update(LdapSyncRun)
        .where(
            LdapSyncRun.status == "running",
            LdapSyncRun.started_at < cutoff,
        )
        .values(
            status="failed",
            error=STALE_RUN_ERROR,
            finished_at=datetime.now(timezone.utc),
        )
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    reaped = result.rowcount or 0
    if reaped:
        logger.warning(
            "Reaped %d stale ldap_sync_runs row(s) stuck in running",
            reaped,
            extra={"action": "ldap_sync_stale_run_reaped", "count": reaped},
        )
    return reaped


# Session factory the reaper opens its OWN session from. None means the
# application factory (database.AsyncSessionLocal), resolved at CALL time
# rather than captured at import, so a caller that rebinds
# database.AsyncSessionLocal (the live-LDAP loop test does exactly that) is
# still followed. Tests that build a private engine point this at that
# engine's sessionmaker instead, via the use_reap_session_factory fixture
# in tests/conftest.py: without it the reap looks at a database whose
# ldap_sync_runs table does not exist, and the corpse it is supposed to flip
# is invisible to it.
_reap_session_factory: async_sessionmaker[AsyncSession] | None = None


def reap_session_factory() -> async_sessionmaker[AsyncSession]:
    """The sessionmaker the reaper's own session comes from."""
    return _reap_session_factory or database.AsyncSessionLocal


async def _reap_stale_running_runs_on_own_session() -> int:
    """Best-effort reap on a FRESH session, never the caller's.

    run_sync takes the caller's session (a request session, or the interval
    loop's tick session) and hands it to create_run and execute_run, which
    own its transaction boundaries. The reap ends in a commit, so running it
    on that same session would commit whatever the caller had pending before
    the run row even exists, and its UPDATE ... synchronize_session=False
    would leave any LdapSyncRun the caller already had loaded stale in that
    session's identity map. A separate session keeps the reap's commit to
    the reap, matching how _run_in_background and the retention prune each
    take their own session from the same factory.

    NEVER fails the sync run that called it: the reaper is housekeeping, so
    every failure is logged and swallowed. The try deliberately wraps the
    WHOLE async with, not just the reap call inside it, so a factory that
    raises on open and a session whose __aexit__ raises on close are covered
    too; with the try inside the block, a raising teardown would escape into
    run_sync and take a healthy sync run down with it.
    """
    try:
        factory = reap_session_factory()
        async with factory() as session:
            return await reap_stale_running_runs(session)
    except Exception:
        logger.exception(
            "LDAP sync stale-run reap failed",
            extra={"action": "ldap_sync_stale_run_reap_failed"},
        )
        return 0


# ---------------------------------------------------------------------------
# Run serialization (S1). One invariant, ONE implementation: a run is a run
# whether started from the router's sync-now endpoint, called directly
# (run_sync, used by the live tests and any script), or the phase 5 interval
# loop (app/tasks/ldap_sync_loop.py, started from main.py's lifespan). Two
# layers: an in-process
# asyncio.Lock (blocks a second call in THIS process) and, on Postgres only,
# a session-scoped advisory lock (blocks a second call on ANOTHER replica).
# SQLite (unit tests) has no advisory locks, so tests exercise only the
# asyncio-lock layer.
# ---------------------------------------------------------------------------

# Rolling-deploy invariant: this STRING constant, not the SQL used to send
# it to Postgres, is what must stay byte-identical across every build.
# Changing it would let two builds sync concurrently mid-rollout, since old
# and new replicas would then hold different advisory locks for what is
# meant to be one run invariant (see herd_common.advisory_lock's module
# docstring, issue #513 item 5).
_ADVISORY_LOCK_KEY = "herd_ldap_group_sync"

# The bound on one "do I still hold it" read (_SyncSlot.ensure_held), the value of
# execution's WIRING_PASS_HELD_READ_DEADLINE_SECONDS: a read with no answer within it
# counts as a lost lock, so a run whose lock connection stopped answering stops.
LOCK_HELD_READ_DEADLINE_SECONDS = 5

# The run row's error when the run stopped because its lock was gone (IAM-SERIAL-5).
# The LDAP Sync page shows it as it is, so no exception text is ever added.
LOCK_LOST_ERROR = (
    "stopped early: the run lost its database lock; changes already made are kept, "
    "and the next run does the rest"
)

_sync_lock = asyncio.Lock()
# The slot this process holds: set and cleared together with _sync_lock, so there is
# at most one. execute_run asks it through _ensure_lock_held, which no caller of
# execute_run can forget to pass on.
_current_slot: "_SyncSlot | None" = None
# Strong references so a scheduled run is never garbage-collected mid-flight.
_background_tasks: set[asyncio.Task] = set()


class SyncBusyError(Exception):
    """Raised instead of acquiring the run-serialization slot when it is
    already held. .reason is "in_process" (this process is already running
    a sync) or "replica" (the Postgres advisory lock is held elsewhere);
    callers map these to their own presentation (the router to a 409)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"LDAP sync busy: {reason}")


class SyncLockLost(Exception):
    """The run's advisory lock is no longer held (issue #2193): its connection was
    lost and Postgres freed the lock with it, so another replica can start a run.
    .step is what the run was about to do ("mapping", "sweep", "sweep_writes");
    .error_class is the class name of what the read raised, None when it answered
    that the lock is not held."""

    def __init__(self, step: str, error_class: str | None = None) -> None:
        self.step = step
        self.error_class = error_class
        super().__init__(step)


async def _ensure_lock_held(step: str) -> None:
    """Raise SyncLockLost unless the run still holds its lock. Asks nothing when no
    slot is held (execute_run called on its own, as some unit tests do)."""
    if _current_slot is not None:
        await _current_slot.ensure_held(step)


class _SyncSlot:
    """Async context manager for the run-serialization slot.

    __aenter__ raises SyncBusyError instead of acquiring when the slot is
    held, and releases anything it already acquired before raising (the
    in-process lock is only held between a successful asyncio.Lock.acquire
    and either a raised exception or release()). By default __aexit__ calls
    release(); a background task that takes the slot over calls hand_off()
    first, so __aexit__ becomes a no-op and the task's own finally calls
    release() instead.

    On Postgres the advisory lock is held on a connection of its own from
    advisory_lock.dedicated_connection (issue #2175), outside auth's pool, so
    a run holds no pooled connection for its lock. That helper is a context
    manager, and the slot can outlive the block that entered it (the
    hand-off), so the slot keeps it open on an AsyncExitStack, which
    release() unwinds from whichever task owns the slot by then.
    """

    def __init__(self) -> None:
        # Not None only while the advisory lock is held on it.
        self.lock_conn: AsyncConnection | None = None
        self._lock_context = contextlib.AsyncExitStack()
        self._handed_off = False

    async def __aenter__(self) -> "_SyncSlot":
        global _current_slot
        if _sync_lock.locked():
            raise SyncBusyError("in_process")
        # No await sits between the locked() check and this acquire, and an
        # uncontended asyncio.Lock.acquire completes without suspending, so
        # two rapid callers cannot both pass the check and both acquire.
        await _sync_lock.acquire()
        try:
            # Cross-replica layer, on one connection held for the whole run
            # because advisory locks are session-scoped: acquire and release
            # must happen on one connection.
            if advisory_lock.is_postgres_dialect(database.engine.dialect.name):
                # Until pop_all() below, leaving this block closes the
                # connection, or invalidates it when the block raised (a
                # failed lock call, a cancellation), so no early exit leaves
                # a session or a lock behind.
                async with contextlib.AsyncExitStack() as opening:
                    conn = await opening.enter_async_context(
                        advisory_lock.dedicated_connection(database.engine)
                    )
                    acquired = await advisory_lock.session_try_lock(conn, _ADVISORY_LOCK_KEY)
                    if acquired:
                        # C1: a transaction left open here would idle for the
                        # whole run, and a server-side idle_in_transaction_
                        # session_timeout could kill it, silently dropping the
                        # cross-replica lock mid-run. The connection is in
                        # AUTOCOMMIT mode, so none is open on the server; the
                        # commit ends SQLAlchemy's own transaction state and
                        # keeps this true whatever the mode. Session-level
                        # advisory locks survive transaction end.
                        await conn.commit()
                        self._lock_context = opening.pop_all()
                        self.lock_conn = conn
                if not acquired:
                    raise SyncBusyError("replica")
        except BaseException:
            # Every early exit from here (replica busy, connect failure,
            # cancellation) still owns the asyncio lock.
            _sync_lock.release()
            raise
        _current_slot = self
        return self

    def hand_off(self) -> None:
        self._handed_off = True

    async def ensure_held(self, step: str) -> None:
        """Raise SyncLockLost unless the lock connection's backend still holds the
        advisory lock, judged as execution's WiringPassSlot.ensure_held judges it
        (WIRE-LAG-4): a read that raises counts as lost, and so does one with no
        answer within LOCK_HELD_READ_DEADLINE_SECONDS. A cancellation from outside
        passes through unchanged: asyncio.timeout turns only its own deadline's
        cancellation into TimeoutError. No SQL without a lock connection (a
        database that is not Postgres)."""
        if self.lock_conn is None:
            return
        error_class = None
        try:
            async with asyncio.timeout(LOCK_HELD_READ_DEADLINE_SECONDS):
                held = await advisory_lock.session_lock_held(self.lock_conn, _ADVISORY_LOCK_KEY)
        except Exception as exc:
            held, error_class = False, type(exc).__name__
        if not held:
            raise SyncLockLost(step, error_class)

    async def release(self) -> None:
        """Release the advisory lock (on the SAME connection that acquired it;
        advisory locks are session-scoped), end that connection, and then
        release the in-process lock. Called once, by whoever owns the slot.

        C2: when the unlock raises, the exception unwinds dedicated_connection,
        which invalidates the connection instead of politely closing it: a hard
        close that ends the Postgres session, and the lock with it. When the
        close after a good unlock raises, the helper does the same, and the log
        line names the close, not the unlock. The except is BaseException, not
        Exception, so a task cancellation arriving in either is logged the same
        way; anything that is not a plain Exception (cancellation, SystemExit,
        ...) is re-raised so it is never swallowed. The asyncio lock release
        always happens in the outermost finally, regardless of how this method
        exits.
        """
        global _current_slot
        lock_conn, self.lock_conn = self.lock_conn, None
        unlocked = False
        try:
            async with self._lock_context:
                if lock_conn is not None:
                    await advisory_lock.session_unlock(lock_conn, _ADVISORY_LOCK_KEY)
                unlocked = True
        except BaseException as exc:
            if unlocked:
                logger.exception(
                    "closing the lock connection failed after the unlock; connection invalidated",
                    extra={"action": "ldap_sync_lock_connection_close_failed"},
                )
            else:
                logger.exception(
                    "advisory unlock failed; connection invalidated to drop the session lock",
                    extra={"action": "ldap_sync_advisory_unlock_failed"},
                )
            if not isinstance(exc, Exception):
                raise
        finally:
            _current_slot = None
            _sync_lock.release()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if not self._handed_off:
            await self.release()


async def _run_in_background(run_id: uuid.UUID, slot: _SyncSlot) -> None:
    """Background half of start_background_run: takes the slot over in its
    first statement and must release it on every path.

    The pass runs on its own session (database.AsyncSessionLocal), never the
    caller's, which may already be closed by the time this executes.
    execute_run finalizes the run row itself (finished_at, status) even on
    failure; the except here is a belt for machinery outside it, so the task
    never ends with an unretrieved exception.
    """
    slot.hand_off()
    try:
        try:
            async with database.AsyncSessionLocal() as session:
                run = await session.get(LdapSyncRun, run_id)
                if run is None:
                    # The handler committed the row before scheduling; only
                    # external deletion explains this.
                    logger.error(
                        "sync run row not found for background execution",
                        extra={"action": "ldap_sync_run_missing", "run_id": str(run_id)},
                    )
                    return
                await execute_run(session, run)
        finally:
            await slot.release()
    except Exception:
        logger.exception(
            "LDAP sync background task failed",
            extra={"action": "ldap_sync_task_failed", "run_id": str(run_id)},
        )


async def start_background_run(trigger: str) -> uuid.UUID:
    """Acquire the run-serialization slot, create the run row, and schedule
    the reconcile pass as a background task that owns the slot from here on.

    Raises SyncBusyError (never an HTTP code; that mapping is the router's
    job) when the slot is already held, either in this process or (fail-safe
    fallback for the router) on another replica.

    Also reaps stale "running" corpses (issue #528), best-effort, INSIDE the
    slot and before creating this run's row: this is the router's actual
    sync-now entry point, so a sync-now-only deployment (never running the
    phase 5 interval loop) still gets corpses reaped on every manual
    trigger. Inside the slot, not before it, so a call that ends in
    SyncBusyError reaps nothing: that path is precisely when another run is
    alive and its row must not be touched.

    Takes at most one pooled connection at a time (the reap's session, the
    run row's, then the task's), beside the lock's own connection outside the
    pool (issue #2175). A caller that holds a session of its own gives its
    connection back first (the router does), or a pool of one cannot serve
    both.
    """
    async with _SyncSlot() as slot:
        await _reap_stale_running_runs_on_own_session()
        async with database.AsyncSessionLocal() as session:
            run = await create_run(session, trigger)
            run_id = run.id
        # eager_start runs the task's first step here, before Task() returns,
        # so the task owns the slot (hand_off is its first statement) and is
        # inside its try/finally before anything can cancel it. A task from
        # create_task that is cancelled before its first step never runs its
        # body, so its finally would never release the slot. If Task() itself
        # fails, the body never ran, hand_off was never called, and this block
        # releases the slot.
        background = _run_in_background(run_id, slot)
        try:
            task = asyncio.Task(background, loop=asyncio.get_running_loop(), eager_start=True)
        except BaseException:
            background.close()
            raise
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return run_id


async def run_sync(db: AsyncSession, *, trigger: str = "manual") -> LdapSyncRun:
    """Create a run row (committed first, so a crash leaves a visible
    "running" corpse) and execute the reconcile pass against it, serialized
    through the same run-invariant slot start_background_run uses (S1): the
    obvious direct-call API (used by the live tests and any script) is
    serialized exactly like the router's sync-now endpoint. On SQLite the
    advisory-lock layer is dialect-gated out, so tests exercise only the
    uncontended asyncio-lock layer and behave exactly as before.

    Also reaps stale "running" corpses (issue #528) at the start of every
    run, best-effort and on its own session
    (_reap_stale_running_runs_on_own_session), so this is the single reap
    cadence for both the interval loop's ticks and sync-now. It runs INSIDE
    the slot: outside it, a call about to raise SyncBusyError would still
    have fired a table-wide UPDATE at the exact moment a concurrent run is
    alive, and it would have committed the caller's session as a side
    effect before the run row existed. A reap failure is logged and
    swallowed by _reap_stale_running_runs_on_own_session itself, never
    allowed to fail this sync run.

    Pooled connections (issue #2175): db's own, plus the reap's before db is
    first used, never both at once unless the caller's db already holds one.
    The interval loop's does not, so its run completes on a pool of one. The
    lock's connection is outside the pool.
    """
    async with _SyncSlot():
        await _reap_stale_running_runs_on_own_session()
        run = await create_run(db, trigger)
        return await execute_run(db, run)
