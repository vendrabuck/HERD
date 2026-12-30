# Identity and access specification

| | |
|---|---|
| Area prefix | `IAM` (used in rule identifiers, for example `IAM-ROLE-2`) |
| Last full review | 2026-10-05 |
| Owning services | auth (`services/auth/`), acl (`services/acl/`), the shared `herd_common` auth, internal-token, and ACL helpers (`services/common/herd_common/`) |
| Other services involved | every service that verifies a JWT (all but config), notifications (admin and contact lookups), inventory (group lookups, ACL and reservation-owner checks), secrets (ACL checks), reservations (batch group lookup, the reservation-owner answer), an LDAP or Active Directory server |
| Design records | [ADR 0011](../design/0011-ldap-group-sync.md), [ADR 0016](../design/0016-oidc-single-sign-on.md) |
| Related guides | [ROLES.md](../ROLES.md), [ARCHITECTURE.md](../ARCHITECTURE.md) (Authentication, Machine-token exchange), [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md), [ENV_VARS.md](../ENV_VARS.md), [SECURITY.md](../../SECURITY.md) |

All API paths below are each service's own paths. Through the gateway the auth
service's paths are prefixed with `/api/auth` and the acl service's with `/api/acl`
(for example `POST /api/auth/login`).

## 1. Purpose

This area answers two questions for every request HERD receives: who is calling, and
what may they do. The auth service holds user accounts, signs people in with a local
password or a directory (LDAP) password, issues the short-lived access tokens every
other service trusts, holds user groups, mirrors directory groups into them, and issues
long-lived API tokens for machines. The acl service holds per-resource grants that let a
user group view or manage one device, topology, reservation, or secret. This area
specifies the mechanisms other areas use to authorize; it does not specify each other
service's per-route rule.

## 2. Actors and permissions

The endpoint matrix is in [ROLES.md](../ROLES.md). The rules that go beyond role are
numbered in section 8.

| Actor | May | May not |
|---|---|---|
| Unauthenticated caller | Register (local mode only), log in, refresh, log out, exchange an API token, read the login options, use the three single sign-on routes (OIDC mode only, section 8.19), read `/health` and `/version` | Anything else; every other route answers 401 |
| User | Read their own account, edit their own profile (name, contact email, phone), list groups by name, read any user's group memberships, ask the acl service about their own access | Read a group's members, change any group, list users, change roles or activation, create API tokens, manage grants, ask about another user's access |
| Admin | Everything a user may; list users; edit any account's profile, the superadmin's included; activate any account; deactivate any account other than their own and the superadmin's; manage groups and members; manage directory mappings and run directory sync; create API tokens for any principal of their rank or lower; list and revoke every API token; manage grants; ask about any user's access | Change any role; assign the superadmin role; deactivate the superadmin or themselves; mint a token above their own rank |
| Superadmin | Everything an admin may; set any other non-superadmin account's role to user or admin; mint superadmin tokens; rewrite the issuer of every single sign-on identity under one issuer, and relink one single sign-on account to a named identity (section 8.19) | Change their own role or another superadmin's; assign the superadmin role; deactivate themselves; link a local or LDAP account to an identity |
| Another service (internal token) | List active admin ids, read a user's contact details, read an active user's groups (auth); run a permission check for a user id (acl) | Anything through the user-facing routes |

## 3. Concepts and data

| Concept | Meaning | Owner | Stored in |
|---|---|---|---|
| User account | Email, username, role, `auth_source` (`local`, `ldap`, or `oidc`), `is_active`, `deactivated_by_sync`, a bcrypt hash for local accounts only, and the profile: `full_name` (required), `contact_email` and `phone` (optional) | auth | `users` (`User` in `services/auth/app/models/user.py`) |
| Role | `user`, `admin`, or `superadmin`, ranked in that order | auth | `users.role` |
| Access token | A signed JWT carrying `sub`, `username`, `email`, `role`, `exp`, `iat` (and `auth_source` when minted from an API token). Never stored | auth (issues); every service verifies | the client |
| Refresh token | An opaque random value; only its SHA-256 hash is stored, with an expiry and a revoked flag | auth | `refresh_tokens` (`RefreshToken`) |
| API token | A long-lived machine credential for a principal account, with its own role and optional expiry; only its SHA-256 hash is stored | auth | `api_tokens` (`ApiToken` in `services/auth/app/models/api_token.py`) |
| User group | A named team of users | auth | `user_groups` (`UserGroup` in `services/auth/app/models/group.py`) |
| Group membership | One user in one group | auth | `group_members` (`GroupMember`) |
| "Not Grouped" | An ordinary group, found by that exact name, that holds users who belong to no other group | auth | `user_groups` |
| Directory mapping | One directory group DN mirrored into one HERD group | auth | `ldap_group_mappings` (`LdapGroupMapping` in `services/auth/app/models/ldap_group_mapping.py`) |
| Sync run | The audit row of one directory sync pass: trigger, status, counters, capped detail | auth | `ldap_sync_runs` (`LdapSyncRun` in `services/auth/app/models/ldap_sync_run.py`) |
| OIDC login flow | One single sign-on attempt (ADR 0016): the SHA-256 hashes of its `state`, its browser-binding secret, and, once authenticated, its handoff secret; the `nonce` as issued; the PKCE verifier until the callback claims the row; the sanitized return path; a status; the flow expiry (600 s) and the handoff expiry (60 s). Written only by the single sign-on routes, which answer only in OIDC mode (IAM-OIDC-15) | auth | `oidc_login_flows` (`OidcLoginFlow` in `services/auth/app/models/oidc_login_flow.py`) |
| Federated identity | One identity-provider account, keyed by the ID token's (`iss`, `sub`) pair, linked to exactly one `oidc` account; never keyed by email. Holds `last_login_at`. Written by a first login (IAM-OIDC-9), by a returning login (`last_login_at` only), and by the two superadmin recovery routes (IAM-OIDC-30, IAM-OIDC-31) | auth | `federated_identities` (`FederatedIdentity` in `services/auth/app/models/federated_identity.py`) |
| Relink candidate | The (issuer, subject) of a single sign-on login refused because its email belongs to an `oidc` account, kept against that account for 24 hours so a superadmin can relink the account to it after confirming with the person out of band; evidence that someone tried, never a link. With a per-account count of the distinct pairs ever captured | auth | `federated_relink_candidates`, `federated_relink_capture_totals` (`FederatedRelinkCandidate`, `FederatedRelinkCaptureTotal` in `services/auth/app/models/federated_relink_candidate.py`) |
| Resource grant | A user group's `view` or `manage` permission on one resource. `group_id` is a bare auth id and `resource_id` a bare id of another service's resource, neither with a foreign key | acl | `resource_grants` (`ResourceGrant` in `services/acl/app/models/grant.py`) |
| Internal token | The shared secret `INTERNAL_API_TOKEN` sent as `X-Internal-Token` on service-to-service calls with no acting user | every service | environment |

## 4. State model

Five things in this area have a lifecycle: an account's active flag, a refresh token, an
API token, a sync run, and an OIDC login flow.

**Statuses.**

- Account `active`: `is_active` true; the account can sign in.
- Account `inactive (manual)`: `is_active` false and `deactivated_by_sync` false. Only an
  admin brings it back.
- Account `inactive (sync)`: `is_active` false and `deactivated_by_sync` true. The
  directory sync may bring it back.
- Refresh token `live`: not revoked. It stops working when `expires_at` passes; expiry
  writes nothing.
- Refresh token `revoked`: consumed by a refresh or revoked by a logout. Terminal.
- API token `active` and `revoked` (`is_active` false, terminal). An optional
  `expires_at` stops an active token without a write.
- Sync run `running`, then one of `success`, `partial`, `aborted`, `failed`. The four
  outcomes are terminal.
- OIDC flow `pending` (begun, waiting for the identity provider's callback), `claimed`
  (the callback holds it), `authenticated` (a user and a handoff are attached),
  `exchanged` and `failed` (both terminal). Expiry writes nothing: an expired row stays
  in its status until pruned (IAM-OIDC-3).

**Transitions.**

| From | To | Performed by | Guard | Stages | Rule |
|---|---|---|---|---|---|
| (none) | account `active` | `POST /register`; LDAP login; directory sync provisioning; startup seed; OIDC first login (`GET /oidc/callback` through `resolve_federated_user`) | see the feature rules | nothing | IAM-ACCT-6, IAM-OIDC-9 |
| account `active` | account `inactive (manual)` | `POST /users/{id}/deactivate` | admin; not self; not the superadmin | nothing | IAM-ACCT-1 |
| any account status | account `active` | `POST /users/{id}/activate` | admin | nothing | IAM-ACCT-2 |
| account `active` | account `inactive (sync)` | directory sync deactivation sweep | proven absent or disabled; breaker not tripped; row still active at write time | nothing | IAM-ACCT-3 |
| account `inactive (sync)` | account `active` | directory sync deactivation sweep | proven present and not disabled; row still inactive with sync provenance at write time | nothing | IAM-ACCT-4 |
| (none) | refresh token `live` | `POST /login`, `POST /refresh` | credentials valid | nothing | IAM-SESSION-1 |
| refresh token `live` | refresh token `revoked` | `POST /refresh` | not revoked, not expired, owner active, all at write time | nothing | IAM-SESSION-2 |
| refresh token `live` | refresh token `revoked` | `POST /logout` | none | nothing | IAM-SESSION-3 |
| (none) | API token `active` | `POST /tokens` | admin; rank checks | nothing | IAM-APITOK-1, IAM-APITOK-2 |
| API token `active` | API token `revoked` | `DELETE /tokens/{id}` | admin | nothing | IAM-APITOK-7 |
| (none) | run `running` | sync-now, interval tick, direct `run_sync` | run slot acquired | nothing | IAM-RUN-1 |
| run `running` | `success`, `partial`, `aborted`, `failed` | the run's own finalizer | still `running` at write time; see rules | nothing | IAM-RUN-2, IAM-RUN-3, IAM-RUN-4, IAM-RUN-5, IAM-RUN-7, IAM-SERIAL-5 |
| run `running` | run `failed` | stale-run reaper | older than the stale threshold, still `running` at write time | nothing | IAM-RUN-6 |
| (none) | OIDC flow `pending` | `GET /oidc/login` (`start_flow`) | none; prunes first | nothing | IAM-OIDC-1, IAM-OIDC-3, IAM-OIDC-17 |
| OIDC flow `pending` | OIDC flow `claimed` | `GET /oidc/callback` (`claim_flow`) | state and binding hashes match, `pending`, unexpired, all at write time | nothing | IAM-OIDC-4 |
| OIDC flow `claimed` | OIDC flow `authenticated` | `GET /oidc/callback` (`complete_flow`) | `claimed`, unexpired, at write time | nothing | IAM-OIDC-5 |
| OIDC flow `claimed` | OIDC flow `failed` | `GET /oidc/callback` (`fail_flow`), on every failure after the claim | `claimed` at write time | nothing | IAM-OIDC-6, IAM-OIDC-18 |
| OIDC flow `authenticated` | OIDC flow `exchanged` | `POST /oidc/exchange` (`exchange_handoff`) | handoff hash matches, `authenticated`, handoff unexpired, user active, all at write time | nothing | IAM-OIDC-7, IAM-OIDC-20 |

The deactivation sweep and the manual endpoints are the only writers of `is_active`;
nothing deletes a user account.

**Concurrency.** The sweep's flips, the reaper, and a run's own last write are conditional
`UPDATE ... WHERE` compare-and-swaps, so a concurrent admin write wins over the sweep, and
of a finalizing run and the reaper the first to commit wins (IAM-ACCT-3, IAM-ACCT-4,
IAM-RUN-6, IAM-RUN-7). Refresh consumes its token with a conditional update that
re-checks every liveness condition (IAM-SESSION-2). Every OIDC flow transition is one
conditional update naming the expected status, so of concurrent claims, exchanges, or a
completion racing a failure exactly one wins (IAM-OIDC-4 to IAM-OIDC-7); concurrent first
logins of one identity create one account (IAM-OIDC-11). The superadmin issuer rewrite
and identity relink are judged by the unique constraints of `federated_identities`, and
relinks of one account apply in turn on its row lock (IAM-OIDC-34); a returning
login's `last_login_at` write is a compare-and-swap, so a login in flight when either
commits is refused (IAM-OIDC-39); relink candidate captures are serialized by one
advisory lock (IAM-OIDC-36): each captured refusal holds that one global lock on a
pooled connection, and auth sets no statement timeout, but logins that capture nothing
never wait on it and captures are bounded by sign-ins at the provider. Manual activate and
deactivate are plain ORM writes; only one sync run can execute at a time (IAM-SERIAL-1),
except in the window IAM-SERIAL-5 names after a lost lock connection.

**Rules.**

- **IAM-ACCT-1.** Deactivate is refused 409 when the target is the caller (checked
  before the target is looked up), 404 for an unknown id, and 400 when the target holds
  the superadmin role; otherwise it sets `is_active` false and `deactivated_by_sync`
  false. An admin may deactivate another admin. \
  Enforced in: `services/auth/app/routers/admin.py` (`deactivate_user`); `services/auth/app/services/auth_service.py` (`set_user_active`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_cannot_deactivate_own_account`, `test_deactivate_nonexistent_user_404`, `test_admin_cannot_deactivate_superadmin`, `test_superadmin_cannot_deactivate_another_superadmin`, `test_admin_can_deactivate_user`, `test_deactivate_and_activate_clear_sync_provenance`)
- **IAM-ACCT-2.** Activate answers 404 for an unknown id and otherwise sets `is_active`
  true and `deactivated_by_sync` false, on any target including the superadmin and an
  account that is already active. The missing superadmin carve-out is by decision
  (docstring of `deactivate_user`; [ROLES.md](../ROLES.md), Admin Management): it is the
  recovery path. \
  Enforced in: `services/auth/app/routers/admin.py` (`activate_user`); `services/auth/app/services/auth_service.py` (`set_user_active`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_activate_nonexistent_user_404`, `test_activate_superadmin_has_no_carve_out`, `test_superadmin_can_deactivate_and_reactivate_user`); `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_activate_user_direct_success_clears_sync_provenance`)
- **IAM-ACCT-3.** A sweep deactivation is `UPDATE users SET is_active = false,
  deactivated_by_sync = true WHERE id = :id AND is_active`; a row an admin changed after
  the sweep read it is left alone. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_apply_sweep_flips`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_guarded_update_yields_to_concurrent_admin_write`, `test_sweep_counters_and_detail_apply_to_run_row`)
- **IAM-ACCT-4.** A sweep reactivation is `UPDATE users SET is_active = true,
  deactivated_by_sync = false WHERE id = :id AND NOT is_active AND deactivated_by_sync`,
  so an account an admin deactivated is never reactivated by the directory. By decision;
  see ADR 0011, Reactivation. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_apply_sweep_flips`, `_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_provenance_gate`, `test_sweep_guarded_update_yields_to_concurrent_admin_write`)
- **IAM-ACCT-5.** An inactive account cannot log in (local or LDAP), refresh, exchange
  an API token for itself, or pass any JWT-guarded auth route (401), and auth's internal
  group lookup answers 404 for it (IAM-INTERNAL-5), which the no-user check reads as no
  (IAM-HELPER-4). Other services keep accepting an access token it
  already holds until that token expires (IAM-CLAIM-2). \
  Enforced in: `services/auth/app/dependencies/auth.py` (`get_current_user`); `services/auth/app/services/auth_service.py` (`_authenticate_local`, `_authenticate_ldap`, `rotate_refresh_token`); `services/auth/app/services/api_token_service.py` (`exchange_api_token`); `services/auth/app/routers/internal.py` (`get_user_groups_internal`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_inactive_user_blocked_from_me_and_refresh`); `services/auth/tests/test_auth_service_unit.py` (`test_authenticate_user_rejects_deactivated_local_user`); `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_inactive_user_returns_401`); `services/auth/tests/test_api_tokens.py` (`test_exchange_inactive_principal_returns_none`); `services/auth/tests/test_internal.py` (`test_internal_user_groups_404_for_inactive_user`)
- **IAM-ACCT-6.** Every account is created active: by registration (local, role user),
  by LDAP login or directory sync provisioning (LDAP, role user, no password hash), by
  OIDC first-login provisioning (`oidc`, role user, no password hash; reached only
  through `GET /oidc/callback` in OIDC mode), or by the startup seed (local, role superadmin). \
  Enforced in: `services/auth/app/services/auth_service.py` (`create_user`, `create_ldap_user`, `create_oidc_user`); `services/auth/app/models/user.py` (`User`) \
  Pinned by: `services/auth/tests/test_routers_direct.py` (`test_register_endpoint_success`); `services/auth/tests/test_ldap_sync_service.py` (`test_preprovision_creates_ldap_user_without_password`); `services/auth/tests/test_oidc_provisioning.py` (`test_first_login_creates_an_oidc_user_with_no_password_and_role_user`); `services/auth/tests/test_main.py` (`test_seed_superadmin_creates_new_superadmin`)
- **IAM-SESSION-1.** Login and refresh each issue one new refresh token: a random UUID4
  of which only the SHA-256 hash is stored, expiring after
  `AUTH_REFRESH_TOKEN_EXPIRE_DAYS` (default 7). \
  Enforced in: `services/auth/app/utils/jwt.py` (`create_refresh_token`, `hash_token`); `services/auth/app/services/auth_service.py` (`create_tokens_for_user`) \
  Pinned by: none
- **IAM-SESSION-2.** Refresh consumes the presented token with one conditional update
  that requires it to be unrevoked, unexpired, and owned by an active account at write
  time; the loser of a race with a logout, another refresh, an expiry, or a deactivation
  issues nothing and answers 401. \
  Enforced in: `services/auth/app/services/auth_service.py` (`rotate_refresh_token`) \
  Pinned by: `services/auth/tests/test_auth_service_unit.py` (`test_concurrent_logout_during_refresh_does_not_resurrect_session`, `test_concurrent_refresh_single_winner`, `test_token_expiring_during_refresh_does_not_mint`, `test_user_deactivated_during_refresh_does_not_mint`); `services/auth/tests/test_auth.py` (`test_refresh_with_already_used_token`, `test_expired_refresh_token_rejected`)
- **IAM-SESSION-3.** Logout revokes the presented refresh token if it exists and always
  answers 204, even for an unknown token; it does not touch the access token, which
  stays valid until it expires (its `exp` plus the 10 s leeway, IAM-JWT-6). \
  Enforced in: `services/auth/app/routers/auth.py` (`logout`); `services/auth/app/services/auth_service.py` (`revoke_refresh_token`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_logout_revokes_refresh_token`, `test_logout_with_invalid_token`, `test_full_auth_lifecycle`)
- **IAM-RUN-1.** A sync run row is committed with status `running` before any directory
  work starts, so a process that dies mid-run leaves a visible row. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`create_run`, `run_sync`, `start_background_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_running_row_is_committed_before_directory_work`, `test_insert_run_applies_server_defaults`)
- **IAM-RUN-2.** A run that completes ends `success` when no degrading detail was
  recorded and `partial` otherwise; every detail category degrades except
  `provision_races`, `deactivated`, and `reactivated`. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`execute_run`, `_Tally`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_set_difference_applies_exact_diff_through_group_service`, `test_member_skip_reasons_counted_without_failing_group`, `test_tally_counts_deactivations_and_stays_non_degrading`)
- **IAM-RUN-3.** A tripped circuit breaker (IAM-SWEEP-7) makes the run `aborted` with
  the breaker message as `error`, overriding `success` and `partial`; a lock found lost
  after that, before the sweep's reactivations, overrides it (IAM-SERIAL-5). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`execute_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_breaker_both_terms_exceeded_aborts_but_still_reactivates`)
- **IAM-RUN-4.** An exception in the run machinery rolls back the uncommitted work and
  ends the run `failed` with the exception text as `error`, also when the rollback
  itself fails; the exception is not re-raised. A NUL character and a surrogate code
  point in that text, which no Postgres text column takes, are stored as their JSON
  escapes (`\u0000`), so they do not cost the run its row. A lost lock is the exception
  to the text: its `error` is fixed (IAM-SERIAL-5). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`execute_run`, `_storable_text`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_machinery_exception_yields_failed_run_with_error`); `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_a_rollback_that_raises_does_not_hide_why_the_run_stopped`, `test_an_error_text_no_column_takes_is_stored_with_its_escape`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_an_error_text_postgres_refuses_does_not_cost_the_run_its_row`)
- **IAM-RUN-5.** A cancellation (service shutdown) rolls back, ends the run `failed`
  with error `cancelled during service shutdown`, and re-raises the cancellation, also
  when the rollback or the finalizing write itself fails. A cancellation that arrives in
  the rollback after a lost lock or an exception, or during the finalizing write, does not
  change the outcome the run already has; it is raised once that write is over
  (IAM-RUN-7). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`execute_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_execute_run_cancelled_mid_reconcile_commits_failed_with_cancelled_error`, `test_execute_run_cancelled_with_broken_finalize_commit_still_raises_cancelled`); `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_a_rollback_that_raises_does_not_hide_why_the_run_stopped`, `test_a_cancellation_during_the_last_write_reaches_the_caller_and_costs_no_outcome`, `test_a_cancellation_wins_over_a_last_write_that_never_goes_through`, `test_a_cancellation_in_a_rollback_wins_over_a_last_write_that_fails`, `test_a_cancellation_in_the_rollback_between_two_tries_reaches_the_caller`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_a_run_cancelled_at_any_await_has_its_row_ended_and_its_outcome_logged`)
- **IAM-RUN-6.** The reaper sets every row still `running` whose `started_at` is older
  than the stale threshold (IAM-REAP-2) to `failed` with error `run did not finalize
  (process died mid-run)` and a `finished_at`, by one conditional update, so a run that
  finalized first keeps its outcome. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`reap_stale_running_runs`, `STALE_RUN_ERROR`) \
  Pinned by: `services/auth/tests/test_ldap_sync_stale_run_reaper.py` (`test_stale_running_row_flips_to_failed_with_exact_error_and_finished_at`, `test_fresh_running_row_younger_than_threshold_is_untouched`, `test_terminal_rows_untouched_regardless_of_age`, `test_cas_leaves_a_row_a_racing_finalize_claimed_between_cutoff_and_update`)
- **IAM-RUN-7.** A run that is over, however it ended (IAM-RUN-2 to IAM-RUN-5,
  IAM-SERIAL-5), first logs its status and its six counts in one INFO line (action
  `ldap_sync_run_finished`) and then writes its status, `error`, counts, details, and
  `finished_at` to its row, in one conditional update of that one row. The update matches
  while the row is still `running`, or when it has this run's own `finished_at`, which only
  an earlier try can have written whose commit had no answer. A row the reaper has ended is
  therefore not changed; the run then logs the WARNING `ldap_sync_run_already_ended` with
  its status, its counts, and the row's status (`row_status`, `missing` without a row).
  When a try fails, for example because the run's connection is gone, it is rolled back and
  the row is written again on a new connection, on the same session (IAM-SERIAL-4): the
  second try at once, each later one after `OUTCOME_PAUSE_SECONDS` (1 second). A try with
  no answer within `OUTCOME_TRY_SECONDS` (5 seconds) counts as failed, and no try starts,
  and none goes on, more than `OUTCOME_WINDOW_SECONDS` (10 seconds) after the first began;
  giving up a connection that does not answer can add 2 seconds. The rollback before the
  write (IAM-RUN-4, IAM-RUN-5, IAM-SERIAL-5) has the same bound of 5 seconds. These bounds
  are constants, and the run holds its slot meanwhile. Each failed try but the last logs the
  WARNING `ldap_sync_run_outcome_retry` with an exception's class name only. After the last
  one the ERROR `ldap_sync_run_finalize_commit_failed`, with the traceback, carries the
  status and the counts again, the failure is raised (IAM-RUN-5 for a cancelled run), and
  the row stays `running` until the reaper ends it (IAM-RUN-6), unless the last try's
  commit landed without an answer. The details and the `error` are not in these lines.
  A network that drops between the write and its commit, unnoticed by the server, leaves
  the old session holding the row's lock, and every new write waits for it. On Postgres
  each try therefore begins with `SET LOCAL idle_in_transaction_session_timeout`
  (`OUTCOME_IDLE_SECONDS`, 3 seconds), on the connection that then writes the row: the
  server ends a session that sits idle in that transaction for so long, and gives up its
  lock. After a drop in the first try that is at most 5 + 3 = 8 seconds after the try
  began, which leaves the second try the rest of the 10 to write the row. The bound ends
  with the transaction, so the run's other transactions, which wait for the directory, do
  not have it, nor does the next user of the connection. A write that Postgres is slow to
  answer is not idle. A process that stalls for 3 seconds between two statements of a try
  loses that transaction, which is a failed try like any other. A drop in a later try is
  survived only when the window leaves room for one more. A network outage, or a stall of
  the process, that outlasts the window leaves the row `running` as above, also when it is
  over soon after: the bounds are fixed, and nothing tries again. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_finish_run`, `_write_outcome`, `_drop_uncommitted_work`, `execute_run`, `OUTCOME_TRY_SECONDS`, `OUTCOME_WINDOW_SECONDS`, `OUTCOME_PAUSE_SECONDS`, `OUTCOME_IDLE_SECONDS`) \
  Pinned by: `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_a_last_write_that_fails_once_is_written_again`, `test_a_last_write_that_keeps_failing_leaves_the_outcome_in_the_log`, `test_the_second_try_comes_at_once_and_no_later_one_is_put_past_the_window`, `test_a_last_write_that_is_never_answered_is_given_up_and_written_again`, `test_a_try_does_not_go_on_past_the_window`, `test_the_idle_bound_leaves_a_later_try_time_to_write_the_row`, `test_every_try_bounds_its_idle_time_on_postgres_before_it_writes`, `test_a_commit_that_landed_without_an_answer_counts_as_written`, `test_a_rollback_that_is_never_answered_is_given_up`, `test_a_row_the_reaper_has_ended_is_not_changed`, `test_a_row_that_is_gone_is_said_to_be_missing`, `test_sync_now_through_the_routes_shows_the_outcome_of_a_retried_write`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_a_run_whose_backend_ends_at_its_end_keeps_its_outcome`, `test_a_run_waits_a_short_time_for_a_postgres_that_comes_back`, `test_a_run_no_connection_can_be_had_for_leaves_its_outcome_in_the_log`, `test_a_run_whose_connection_stops_answering_at_its_end_keeps_its_outcome`, `test_a_drop_the_server_has_not_noticed_does_not_hold_the_row_against_the_run`, `test_a_run_that_stalls_longer_than_the_idle_bound_still_writes_its_outcome`, `test_a_write_postgres_answers_slowly_is_not_cut_off_by_the_idle_bound`, `test_the_idle_bound_holds_for_the_last_write_only`, `test_a_row_the_reaper_ended_first_is_not_changed`, `test_an_admin_reads_the_outcome_of_a_run_whose_connection_was_lost_at_its_end`)
- **IAM-OIDC-1.** A new OIDC flow row is `pending`, expires 600 s after it is written,
  and stores the SHA-256 hashes of `state` and the binding secret, never the raw values;
  the `nonce` and the PKCE verifier are stored as given (the callback compares the
  first verbatim and must send the second). A `state` or binding secret under 43
  characters (32 random bytes in base64url) or not a string, an empty `nonce`, or a
  verifier outside 43 to 128 characters is a `ValueError` and writes nothing; a reused
  `state` is an `IntegrityError`, after a rollback. Nothing in the flow store logs a
  secret, the nonce, or the verifier; the flow id is the correlation key. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`start_flow`, `FLOW_TTL`); `services/auth/app/models/oidc_login_flow.py` (`OidcLoginFlow`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_start_flow_stores_hashes_never_the_raw_state_or_binding`, `test_start_flow_refuses_an_empty_secret`, `test_start_flow_minimum_secret_length`, `test_start_flow_verifier_length_bounds`, `test_start_flow_refuses_a_reused_state`, `test_no_flow_operation_logs_a_secret`)
- **IAM-OIDC-2.** The return path stored in a flow row is the requested `next` only when
  it is at most 512 characters, starts with exactly one `/`, holds no backslash and no
  control character, and has no scheme or host; anything else, an absent or
  non-string value included, is stored as `/topology`, silently. The stored value is
  only ever the sanitized one, so it is what a claim and an exchange return. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`sanitize_next_path`, `start_flow`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_next_path_accepted`, `test_next_path_replaced_by_topology`, `test_next_path_non_string_is_replaced_not_raised`, `test_start_flow_stores_the_sanitized_next_path`)
- **IAM-OIDC-3.** Before each insert, in its own committed transaction, `start_flow`
  deletes at most 500 flow rows whose `expires_at` is more than one hour past, in any
  status and in no set order; a row at or inside that hour, and every live row, stays.
  On Postgres the batch is selected `FOR UPDATE SKIP LOCKED`, so a row another
  transaction holds is skipped, not waited on. The prune is best effort: a database
  error in it is rolled back and logged once by class name, and the insert still runs. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`_prune_expired`, `PRUNE_AFTER`, `PRUNE_BATCH`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_prune_boundary_by_status`, `test_prune_deletes_at_most_one_batch_per_start`, `test_prune_commits_in_its_own_transaction_before_the_insert`, `test_prune_failure_never_fails_the_begin`, `test_prune_selects_its_batch_for_update_skip_locked`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_start_flow_prunes_only_rows_more_than_an_hour_expired`, `test_prune_skips_rows_another_transaction_holds`, `test_concurrent_begins_on_a_table_full_of_prunable_rows_all_succeed`)
- **IAM-OIDC-4.** A claim moves a flow from `pending` to `claimed` with one conditional
  update requiring the state hash, the binding hash, `pending`, and an unexpired row at
  write time, and sets the verifier to NULL; it returns the flow id, nonce, verifier,
  and return path, or nothing. A wrong binding secret writes nothing and leaves the row
  `pending`. Of concurrent claims of one state exactly one wins. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`claim_flow`, `ClaimedFlow`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_status_by_operation_matrix_live_rows`, `test_status_by_operation_matrix_expired_rows`, `test_claim_expiry_boundary`, `test_claim_with_a_wrong_binding_secret_leaves_the_row_pending_and_usable`, `test_claim_loses_to_a_claim_that_lands_between_its_read_and_its_update`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_concurrent_claims_of_one_state_have_exactly_one_winner`, `test_wrong_binding_claims_racing_the_right_one_change_nothing`)
- **IAM-OIDC-5.** Completion moves a flow from `claimed` to `authenticated` only while
  the row is unexpired, attaching the user, the SHA-256 hash of the handoff secret, and
  a handoff expiry 60 s ahead. It answers False, writing nothing, for an expired flow
  and on an IntegrityError (a handoff hash another row holds, an unknown user), and
  raises `ValueError` for a handoff secret under 43 characters. So no handoff outlives
  its flow by more than 60 s. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`complete_flow`, `HANDOFF_TTL`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_status_by_operation_matrix_live_rows`, `test_complete_expiry_boundary`, `test_complete_with_a_handoff_hash_another_row_holds_writes_nothing`, `test_complete_flow_minimum_handoff_length`, `test_a_live_handoff_can_never_be_prunable`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_complete_racing_fail_on_one_claimed_row_has_exactly_one_winner`)
- **IAM-OIDC-6.** Failure moves a flow from `claimed` to `failed`, expired or not, and
  from no other status; completion and failure exclude each other. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`fail_flow`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_status_by_operation_matrix_live_rows`, `test_status_by_operation_matrix_expired_rows`, `test_complete_and_fail_exclude_each_other`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_complete_racing_fail_on_one_claimed_row_has_exactly_one_winner`)
- **IAM-OIDC-7.** A handoff exchange moves a flow from `authenticated` to `exchanged`
  with one conditional update requiring the handoff hash, `authenticated`, an unexpired
  handoff, and that the row's own user is active at write time, and returns the user id
  and return path, or nothing. Of concurrent exchanges of one handoff exactly one gets
  the user. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`exchange_handoff`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_status_by_operation_matrix_live_rows`, `test_exchange_expiry_boundary`, `test_exchange_refused_for_an_inactive_user_in_every_status`, `test_exchange_checks_its_own_rows_user_not_any_active_user`, `test_second_exchange_of_one_handoff_gets_nothing`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_concurrent_exchanges_of_one_handoff_have_exactly_one_winner`, `test_expired_rows_are_neither_claimable_nor_exchangeable_on_timestamptz`, `test_exchange_refused_while_the_user_is_deactivated_then_admitted`)
- **IAM-OIDC-8.** A known (issuer, subject) signs in as its linked account only when that
  account is an active `oidc` account; the login writes the identity's `last_login_at`
  and never changes the account's email, username, name, or role, whatever the
  identity provider now sends. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `_returning_federated_login`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_returning_login_returns_the_same_user_and_updates_nothing_but_last_login`, `test_returning_login_refused_for_an_inactive_user_and_last_login_untouched`, `test_identity_linked_to_a_non_oidc_account_is_refused`, `test_identity_whose_user_is_gone_is_refused`)
- **IAM-OIDC-9.** A first login creates an active `oidc` account with no password hash,
  role user, and `full_name` from the login (each Cc or Cs character replaced by a
  space, stripped, cut to 200 characters) or the username when that leaves nothing,
  together with its federated identity in one transaction, then adds it to "Not
  Grouped". It is refused when the email is absent, not a string, empty, or whitespace
  only (`email_missing`); `email_verified` is present and not true (`email_unverified`;
  an absent claim is accepted); the email has leading or trailing whitespace, a Cc, Cf,
  or Cs character, any character outside ASCII (owner option (a), issue #1400), or not
  exactly one `@` with text on both sides (`email_invalid`); the email is over 255
  characters (`email_too_long`); the username is absent, not a
  string, empty, or whitespace only (`username_missing`); it has leading or trailing
  whitespace or a Cc, Cf, or Cs character (`username_invalid`); it is over 100
  characters (`username_too_long`); or it does not match the option C allowlist
  `OIDC_USERNAME_PATTERN` in full (`username_invalid`, IAM-OIDC-19); a username of
  None is `username_invalid` instead of `username_missing` when the login is marked
  `username_unusable` (IAM-OIDC-19). No other
  character rule applies to the email. The ASCII rule covers the whole address, local
  part and domain, and is checked on the configured email claim exactly as it is
  stored and as the collision check reads it: nothing between the ID token and the row
  normalizes it (no NFC or NFKC, no case fold, no trim), so a fullwidth or
  mathematical letter that NFKC would fold to ASCII is refused, never folded, and an
  internationalized domain is accepted only in its ASCII `xn--` form, stored as sent
  and never decoded. The ASCII judgement is `email_is_ascii`, the one predicate local
  registration also applies to the address it stores (IAM-REG-2). The rule applies to
  a first login only; a returning login never
  reads the email (IAM-OIDC-8), so an account provisioned with a non-ASCII email
  before the rule keeps signing in. The reasons above are those
  `resolve_federated_user` gives for the login it is handed. Through the callback an
  email claim holding a Cc or Cs character (a tab, a newline, any other C0 control,
  DEL, a C1 control U+0080 to U+009F, which is also outside ASCII, or a lone
  surrogate) never reaches them: `VerifiedIdToken` holds such a claim as None, so the
  refusal logged is `email_missing`; a Cf character and every other non-ASCII
  character reach the checks and are `email_invalid`. Either way the callback answers
  the same generic failure (IAM-OIDC-18). \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `create_oidc_user`, `_first_login_refusal`, `email_is_ascii`, `FederatedLogin`, `OIDC_USERNAME_PATTERN`); `services/auth/app/services/oidc_service.py` (`_optional_string`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_first_login_refuses_a_username_outside_the_allowlist`, `test_first_login_creates_an_oidc_user_with_no_password_and_role_user`, `test_first_login_full_name_defaults_and_truncation`, `test_full_name_control_characters_are_replaced`, `test_first_login_auto_assigns_not_grouped`, `test_email_verified_true_or_absent_is_accepted`, `test_values_at_the_column_width_are_accepted`, `test_first_login_refusal_creates_nothing_and_logs_one_fixed_reason`, `test_email_and_username_content_refusals`, `test_create_oidc_user_rolls_back_both_rows_on_a_conflict`, `test_a_non_ascii_first_login_email_is_refused_before_any_name_query`, `test_the_ascii_refusal_keeps_the_reason_order`, `test_an_ascii_first_login_email_is_provisioned_and_stored_as_sent`, `test_a_non_ascii_display_name_with_an_ascii_email_is_provisioned`, `test_a_returning_login_never_reads_the_email_so_non_ascii_is_admitted`, `test_an_account_provisioned_before_the_rule_keeps_signing_in`); `services/auth/tests/test_oidc_routes.py` (`test_a_non_ascii_email_at_first_login_answers_failed_and_creates_nothing`, `test_a_control_character_in_the_email_claim_is_refused_as_email_missing`, `test_an_ascii_email_with_a_plus_tag_and_a_non_ascii_name_signs_in`, `test_a_returning_login_with_a_now_non_ascii_email_signs_in`); `services/auth/tests/test_oidc_service.py` (`test_an_optional_claim_with_a_control_character_is_none`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_control_characters_in_full_name_are_replaced_on_postgres`)
- **IAM-OIDC-10.** A first login whose email or username is held by any account, local,
  LDAP, or `oidc`, active or not, compared case-insensitively with the database's
  `lower()`, is refused; no account is linked, converted, or changed. This holds between
  concurrent first logins on Postgres: the check and the insert run under
  transaction-scoped advisory locks on the case-folded email and username, taken in key
  order, so of first logins whose emails or usernames differ only in case one account
  is created. On SQLite the locks are a no-op, so the unit suites prove the refusal and
  the lock wiring, and only the Postgres-live suite proves the concurrent case. The lock
  key folds with Python's `str.casefold`, which agrees with `lower()` for ASCII, and
  both names are ASCII by then (the email by IAM-OIDC-9, the username by IAM-OIDC-19).
  There is no Unicode normalization or confusable check; instead a look-alike built
  from a non-ASCII character (a Cyrillic or Greek letter, a dotless i, a fullwidth
  form, a combining mark) is refused as `email_invalid` by IAM-OIDC-9 before the
  locks and the collision check run, so the answer is the same whether or not the
  account it imitates exists, and no relink candidate is kept for it. Not covered, by
  the owner's choice of option (a) over a confusable skeleton: an all-ASCII
  look-alike (`rn` for `m`, `1` or `I` for `l`) and a punycode (`xn--`) domain are
  ASCII and compare as written. Not covered and still an open defect (section 13): an
  account that already holds a non-ASCII email (an LDAP account, whose path has no
  such rule by the owner's decision, or a local or `oidc` account created before
  issue #1400 gave its path the rule) can be imitated by an ASCII email, which
  compares as a different email and is provisioned. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `_first_login_refusal`, `_email_taken`, `_username_taken`, `_lock_first_login_names`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_collision_matrix_refuses_and_never_links`, `test_collision_refusal_holds_for_an_inactive_existing_account`, `test_another_account_taking_the_email_inside_the_window_is_refused`, `test_lookalike_of_an_existing_email_is_refused`, `test_a_non_ascii_first_login_email_is_refused_before_any_name_query`, `test_first_login_takes_both_name_locks_in_key_order_before_the_checks`, `test_name_lock_keys_ignore_case`, `test_refusals_before_the_insert_take_no_name_lock`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_case_insensitive_email_collision_on_postgres`, `test_concurrent_first_logins_of_different_subjects_with_one_email_create_one_user`, `test_concurrent_first_logins_differing_only_in_case_create_one_account`)
- **IAM-OIDC-11.** Concurrent first logins of one (issuer, subject) create one account
  and one identity, and every one of them signs in as that account: a login that loses
  a collision check or the insert to it looks the identity up again and proceeds as a
  returning login. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`); `services/auth/app/models/federated_identity.py` (`FederatedIdentity`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_concurrent_first_login_of_the_same_identity_yields_one_user`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_concurrent_first_logins_of_one_identity_create_one_user`)
- **IAM-OIDC-12.** Every refused federated login is logged once at WARNING with a fixed
  `reason` and, when an account is known, its HERD id, and with no email, username,
  name, issuer, or subject. A refused login's issuer and subject are never logged; the
  only place they are kept is a relink candidate (IAM-OIDC-36), a table only the
  superadmin routes read, and the capture's own log line names only the account and the
  candidate. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_refuse_federated`, `_capture_relink_candidate`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_refusal_logs_carry_no_claim_values`, `test_first_login_refusal_creates_nothing_and_logs_one_fixed_reason`); `services/auth/tests/test_federated_identity_routes.py` (`test_a_refusal_on_an_oidc_accounts_email_captures_a_candidate`, `test_a_capture_failure_never_changes_the_refusal`)
- **IAM-OIDC-13.** `resolve_federated_user` returns the account or nothing for every
  login and never raises on claim content. The issuer and subject are refused
  (`issuer_invalid`, `subject_invalid`) before the identity lookup when either is not a
  string, empty, whitespace only, over 255 characters, or holds a Cc or Cs character
  (Postgres rejects NUL in text and a lone surrogate cannot be encoded, so the lookup
  itself would raise); every other claim is checked by IAM-OIDC-9 before anything is
  written. SQLite stores NUL, so only the Postgres-live suite shows the raise these
  checks prevent. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `_identity_key_refusal`, `_first_login_refusal`, `_clean_full_name`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_issuer_and_subject_refused_before_the_identity_lookup`, `test_issuer_at_255_characters_is_accepted_by_the_key_check`, `test_resolve_never_raises_on_claim_content`); `services/auth/tests/test_oidc_flow_service_live_pg.py` (`test_unstorable_character_in_a_claim_is_refused_not_raised`)
- **IAM-OIDC-14.** Every flow-store function, on every outcome, and
  `resolve_federated_user` on every refusal, ends by committing or rolling back the
  session it is handed; a successful `resolve_federated_user` commits its writes and
  then reloads the user it returns, a read that leaves a transaction open (as
  `create_user` does). `start_flow` commits the prune and then the insert, so it also
  commits work its caller left pending, and a rollback expires the ORM instances the
  session holds. Claims and exchanges answer nothing, and completions and failures
  False, for every refusal. \
  Enforced in: `services/auth/app/services/oidc_flow_service.py` (`start_flow`, `claim_flow`, `complete_flow`, `fail_flow`, `exchange_handoff`); `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `_returning_federated_login`) \
  Pinned by: `services/auth/tests/test_oidc_flow_service.py` (`test_every_flow_function_ends_its_transaction_on_every_outcome`, `test_start_flow_commits_work_its_caller_left_pending`); `services/auth/tests/test_oidc_provisioning.py` (`test_resolve_ends_its_transaction_on_every_refusal_and_commits_a_success`)

## 5. API surface

Auth service:

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| GET | `/login-options` | anyone, unauthenticated; every mode | 200 | IAM-OIDC-16 |
| POST | `/register` | anyone, unauthenticated; local mode only | 201 | IAM-REG-1 to IAM-REG-6, IAM-PROFILE-9, IAM-LOGIN-7, IAM-HASH-7 |
| POST | `/login` | anyone, unauthenticated | 200 | IAM-LOGIN-1 to IAM-LOGIN-7, IAM-LDAP-1 to IAM-LDAP-16, IAM-OIDC-21, IAM-HASH-7 |
| GET | `/oidc/login` | anyone, unauthenticated; OIDC mode only, else 404 | 302 | IAM-OIDC-15, IAM-OIDC-17 |
| GET | `/oidc/callback` | anyone holding the `herd_oidc_flow` cookie; OIDC mode only, else 404 | 302 | IAM-OIDC-15, IAM-OIDC-18, IAM-OIDC-19 |
| POST | `/oidc/exchange` | anyone holding the `herd_oidc_handoff` cookie; OIDC mode only, else 404 | 200 | IAM-OIDC-15, IAM-OIDC-20 |
| POST | `/refresh` | anyone holding a refresh token | 200 | IAM-SESSION-1, IAM-SESSION-2, IAM-JWT-2 |
| POST | `/logout` | anyone, unauthenticated | 204 | IAM-SESSION-3 |
| GET | `/me` | any signed-in active account | 200 | IAM-JWT-3, IAM-ROLE-8, IAM-PROFILE-10 |
| PATCH | `/me/profile` | any signed-in active account, for itself | 200 | IAM-PROFILE-3 to IAM-PROFILE-8 |
| GET | `/users` | admin, superadmin | 200 | IAM-USER-1, IAM-PROFILE-10 |
| PATCH | `/users/{id}/profile` | any signed-in active account; a user only for their own id, admin and superadmin for any | 200 | IAM-PROFILE-1 to IAM-PROFILE-8 |
| PUT | `/users/{id}/role` | superadmin | 200 | IAM-USER-2 to IAM-USER-7 |
| PUT | `/users/{id}/federated-identity` | superadmin; any auth mode | 200 | IAM-OIDC-29, IAM-OIDC-31 to IAM-OIDC-35, IAM-OIDC-38 |
| GET | `/users/{id}/federated-identity/candidates` | superadmin; any auth mode | 200 | IAM-OIDC-29, IAM-OIDC-37, IAM-OIDC-38 |
| POST | `/users/{id}/activate` | admin, superadmin | 200 | IAM-ACCT-2 |
| POST | `/users/{id}/deactivate` | admin, superadmin | 200 | IAM-ACCT-1 |
| POST | `/tokens` | admin, superadmin | 201 | IAM-APITOK-1 to IAM-APITOK-5 |
| GET | `/tokens` | admin, superadmin | 200 | IAM-APITOK-6 |
| DELETE | `/tokens/{id}` | admin, superadmin | 204 | IAM-APITOK-7 |
| POST | `/tokens/exchange` | anyone, unauthenticated | 200 | IAM-APITOK-8, IAM-APITOK-9, IAM-APITOK-10 |
| GET | `/groups` | any signed-in active account | 200 | IAM-GROUP-1, IAM-GROUP-14 |
| POST | `/groups` | admin, superadmin | 201 | IAM-GROUP-3 |
| GET | `/groups/{id}` | admin, superadmin | 200 | IAM-GROUP-2 |
| PUT | `/groups/{id}` | admin, superadmin | 200 | IAM-GROUP-3, IAM-GROUP-4 |
| DELETE | `/groups/{id}` | admin, superadmin | 204 | IAM-GROUP-5 |
| POST | `/groups/{id}/members` | admin, superadmin | 201 | IAM-GROUP-6 |
| DELETE | `/groups/{id}/members/{user_id}` | admin, superadmin | 204 | IAM-GROUP-7 |
| POST | `/groups/{id}/members/bulk` | admin, superadmin | 200 | IAM-GROUP-8, IAM-GROUP-13 |
| POST | `/groups/{id}/members/bulk-remove` | admin, superadmin | 200 | IAM-GROUP-9 |
| GET | `/groups/user/{user_id}` | any signed-in active account, for any user id | 200 | IAM-GROUP-10 |
| POST | `/groups/users/groups` | any signed-in active account, for any user ids | 200 | IAM-GROUP-10 |
| POST | `/admin/federated-identities/rewrite-issuer` | superadmin; any auth mode | 200 | IAM-OIDC-29, IAM-OIDC-30, IAM-OIDC-32 to IAM-OIDC-35 |
| GET | `/admin/ldap-sync/status` | admin, superadmin; any auth mode | 200 | IAM-LOOP-7 |
| POST | `/admin/ldap-sync/mappings` | admin, superadmin; LDAP mode only | 201 | IAM-MAP-1 to IAM-MAP-7 |
| GET | `/admin/ldap-sync/mappings` | admin, superadmin; any auth mode | 200 | IAM-MAP-8 |
| DELETE | `/admin/ldap-sync/mappings/{id}` | admin, superadmin; any auth mode | 204 | IAM-MAP-8 |
| POST | `/admin/ldap-sync/run` | admin, superadmin; LDAP mode only | 202 | IAM-SERIAL-1, IAM-SERIAL-2 |
| GET | `/admin/ldap-sync/runs` | admin, superadmin | 200 | IAM-LOOP-8 |
| GET | `/admin/ldap-sync/runs/{id}` | admin, superadmin | 200 | IAM-LOOP-8 |

Every route marked admin or superadmin checks the effective role (IAM-ROLE-5), answers
401 to an unauthenticated caller or an inactive account and 403 to a lower role, and
checks the role before it looks anything up (IAM-ROLE-7). List routes take `skip`
(default 0) and `limit` (1 to 500, default 50) and answer `{items, total, skip, limit}`.

ACL service:

| Method | Path | Who may call | Success | Rules |
|---|---|---|---|---|
| POST | `/grants` | admin, superadmin (role claim) | 201 | IAM-ACL-1 to IAM-ACL-5 |
| GET | `/grants` | admin, superadmin (role claim) | 200 | IAM-ACL-4, IAM-ACL-6 |
| GET | `/grants/{id}` | admin, superadmin (role claim) | 200 | IAM-ACL-4 |
| DELETE | `/grants/{id}` | admin, superadmin (role claim) | 204 | IAM-ACL-4, IAM-ACL-13 |
| POST | `/check` | any signed-in caller, about themselves; admin about anyone | 200 | IAM-ACL-7 to IAM-ACL-9 |
| POST | `/check/batch` | any signed-in caller, about themselves; admin about anyone | 200 | IAM-ACL-8, IAM-ACL-9, IAM-ACL-10 |
| GET | `/resources` | any signed-in caller, about themselves; admin about anyone | 200 | IAM-ACL-8, IAM-ACL-9, IAM-ACL-11 |

Both services also serve unauthenticated `GET /health` and `GET /version`
(`operations-and-observability.md`).

## 6. Events

None. Neither service publishes or consumes a NATS event.

## 7. Internal API

| Method | Path | Auth | Caller | Answers | Rules |
|---|---|---|---|---|---|
| GET | `/internal/admins` (auth) | `X-Internal-Token` | notifications (health fan-out); reservations (whether a reservation's owner is an admin, `reservations.md`) | list of user ids | IAM-INTERNAL-2, IAM-INTERNAL-3 |
| GET | `/internal/users/{user_id}/contact` (auth) | `X-Internal-Token` | notifications (outbound channels) | `{user_id, email, username}`; `email` is the contact email when set, else the login email | IAM-INTERNAL-2, IAM-INTERNAL-4 |
| GET | `/internal/users/{user_id}/groups` (auth) | `X-Internal-Token` | acl (`POST /internal/check`); inventory (whether a scheduled job's creator has an active account, through `herd_common`) | list of groups, same shape as `GET /groups/user/{user_id}` | IAM-INTERNAL-2, IAM-INTERNAL-5, IAM-HELPER-4 |
| POST | `/internal/check` (acl) | `X-Internal-Token` | inventory (scheduled apply re-check, through `herd_common`) | `{allowed, grants}` | IAM-INTERNAL-2, IAM-ACL-12 |

Two user-facing auth routes are also called service to service with a forwarded user
JWT: `GET /groups/user/{user_id}` by acl and inventory, and `POST /groups/users/groups`
by reservations reporting (IAM-GROUP-10).

## 8. Features

### 8.1 Registration

**What it does.** On a deployment that uses local passwords, anyone can create an
account with an email, a username, and a password, then sign in with it.

**Surfaces.** User interface `frontend/src/pages/RegisterPage.tsx`; route
`POST /register` (body `RegisterRequest` in `services/auth/app/schemas/auth.py`).

**Rules.**

- **IAM-REG-1.** When `AUTH_METHOD=ldap`, registration is refused with 409 before the
  body is used; in OIDC mode likewise, with the detail `Local registration is disabled;
  this deployment uses single sign-on.`, also for a body naming an existing account. \
  Enforced in: `services/auth/app/routers/auth.py` (`register`, `REGISTER_DISABLED_LDAP_DETAIL`, `REGISTER_DISABLED_OIDC_DETAIL`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_register_blocked_when_ldap_mode`, `test_register_blocked_when_oidc_mode`)
- **IAM-REG-2.** The email must be a valid address; the username 3 to 32 characters of
  letters, digits, `_`, and `-`; the password 8 to 72 characters. The bound counts
  characters, not bytes: a longer UTF-8 form is accepted and hashed on its first 72
  bytes (IAM-HASH-2). The password must also be one hashing accepts, and exactly that
  (IAM-HASH-3, issue #1426): one holding a NUL character is the 422 `value_error` at
  `["body", "password"]` with the message `Value error, Password must not contain a
  NUL character`. One holding a lone surrogate is the shared body check's 422, one
  `string_unicode` item at `["body"]` (OPS-VALID-6 in `operations-and-observability.md`,
  which answers before the schema runs, so the field is not named). No account is
  created. \
  The email must also be ASCII as stored (issue #1400, owner decision 2026-11-28),
  judged by `email_is_ascii`, the predicate a single sign-on first login uses
  (IAM-OIDC-9), on the address `EmailStr` produced: its domain is IDNA-processed and
  kept in Unicode form, so a punycode `xn--` domain is decoded and judged decoded (an
  internationalized domain is refused in either form), a fullwidth letter or
  fullwidth or ideographic full stop in the domain is mapped to ASCII and accepted as
  that ASCII address, and the local part is NFC-normalized first (the Kelvin sign
  becomes `K`; a combining mark stays non-ASCII). Any other character outside ASCII,
  local part or domain, is the 422 `value_error` at `["body", "email"]` with the
  message `Value error, Email must contain only ASCII characters`, answered before the
  collision pre-check, so a look-alike of an existing account gets that 422, never the
  409. Zero-width characters, a no-break space, C1 controls, and bidi controls never
  reach the rule: `EmailStr` refuses them with its own `value_error` (`value is not a
  valid email address: ...`). The startup superadmin seed applies the same field to
  `SUPERADMIN_EMAIL`, with a narrow fallback for an ASCII address on a reserved or
  dotless domain such as `corp.local` (IAM-BOOT-7). The rule applies to creating an account only: login
  takes the email as a plain string, so an existing account whose email is not ASCII
  still signs in. \
  Enforced in: `services/auth/app/schemas/auth.py` (`RegisterRequest`, `EMAIL_NOT_ASCII_MESSAGE`); `services/auth/app/services/auth_service.py` (`email_is_ascii`); `services/auth/app/services/passwords.py` (`validate_password`, `PASSWORD_NUL_MESSAGE`); `services/common/herd_common/validation_errors.py` (`RefuseLoneSurrogates`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_register_invalid_email`, `test_register_username_too_short`, `test_register_username_invalid_chars`, `test_register_username_max_length`, `test_register_password_too_short`, `test_register_password_too_long`); `services/auth/tests/test_password_input_validation.py` (`test_register_accepts_a_password_exactly_when_hashing_does`, `test_register_schema_names_the_password_and_the_pinned_message`, `test_register_with_a_nul_is_422_with_the_pinned_wording_and_creates_nothing`, `test_register_with_a_lone_surrogate_is_422_string_unicode_and_creates_nothing`, `test_a_register_with_an_honest_8_character_password_still_succeeds`); `services/auth/tests/test_register_email_ascii.py` (`test_registration_and_first_login_share_one_predicate`, `test_emailstr_normalizes_each_refused_case_to_the_form_the_rule_judges`, `test_a_registration_whose_stored_email_would_not_be_ascii_is_refused`, `test_the_refusal_is_the_same_when_the_imitated_account_exists`, `test_invisible_and_control_characters_are_refused_by_emailstr_first`, `test_a_lone_surrogate_in_the_email_is_the_shared_body_check`, `test_an_address_whose_stored_form_is_ascii_registers`, `test_a_folded_lookalike_of_an_existing_account_collides`, `test_registration_accepts_an_address_exactly_when_first_login_accepts_its_stored_form`, `test_an_existing_account_with_a_non_ascii_email_still_signs_in`); `tests/integration/test_auth_flow.py` (`test_register_with_a_refused_password_is_422_through_the_gateway`, `test_register_with_a_non_ascii_email_is_422_through_the_gateway`)
- **IAM-REG-3.** An email or username that already exists, found by the pre-check or by
  a concurrent insert, answers one generic 409 `Email or username already exists`. \
  Enforced in: `services/auth/app/routers/auth.py` (`register`) \
  Pinned by: `services/auth/tests/test_routers_direct.py` (`test_register_endpoint_duplicate_email`, `test_register_endpoint_duplicate_username`, `test_register_endpoint_integrity_error_fallback`)
- **IAM-REG-4.** A registered account is local, role `user`, active, with a bcrypt hash
  of the password; the response is the account and carries no token. \
  Enforced in: `services/auth/app/services/auth_service.py` (`create_user`, `get_password_hash`); `services/auth/app/services/passwords.py` (`hash_password`) \
  Pinned by: `services/auth/tests/test_routers_direct.py` (`test_register_endpoint_success`); `services/auth/tests/test_auth_service_unit.py` (`test_get_password_hash_produces_verifiable_hash`); `services/auth/tests/test_password_hashing.py` (`test_a_30_character_password_over_72_bytes_registers_and_signs_in_on_its_first_72_bytes`)
- **IAM-REG-5.** A new account (registered or LDAP-provisioned) is added to "Not
  Grouped" when a group of that exact name exists; a failure there is rolled back and
  logged and never fails the account creation. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_auto_assign_not_grouped`) \
  Pinned by: `services/auth/tests/test_auth_service_unit.py` (`test_create_user_auto_assigns_to_not_grouped`, `test_create_user_handles_not_grouped_failure`); `services/auth/tests/test_auth_ldap.py` (`test_ldap_jit_provision_auto_assigns_to_not_grouped`)
- **IAM-REG-6.** No email verification exists: an account is usable as soon as it is
  created. \
  Enforced in: `services/auth/app/routers/auth.py` (`register`) \
  Pinned by: `tests/e2e/test_register_and_roles.py` (`test_registered_user_can_login`)

**Out of scope.** Password reset, password change, and account deletion do not exist.

### 8.2 Local login

**What it does.** A user signs in with their email and password and receives a
short-lived access token and a refresh token.

**Surfaces.** User interface `frontend/src/pages/LoginPage.tsx`; route `POST /login`
(body `LoginRequest`).

**Rules.**

- **IAM-LOGIN-1.** In local mode the account is found by exact email; an unknown email,
  an LDAP-sourced or `oidc` account, a wrong password, and an inactive account all
  answer the same 401 `Invalid credentials`. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_local`, `authenticate_user`); `services/auth/app/routers/auth.py` (`login`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_login_wrong_password`, `test_login_nonexistent_email`); `services/auth/tests/test_auth_ldap.py` (`test_local_mode_blocks_ldap_user`, `test_local_mode_blocks_oidc_user`); `services/auth/tests/test_auth_service_unit.py` (`test_authenticate_user_rejects_deactivated_local_user`)
- **IAM-LOGIN-2.** For an unknown email or a non-local account, bcrypt still runs
  against a fixed dummy hash, so response time does not reveal whether the email exists.
  Every local-mode answer (success, wrong password, unknown email, inactive account,
  LDAP account, local account without a hash, unusable stored hash, refused password)
  costs exactly one bcrypt computation and hashes nothing new: at cost 12 for every
  refusal that uses the dummy hash, and at the stored hash's own cost otherwise, which
  is 12 for every hash HERD wrote and never above 14 (IAM-HASH-4, IAM-HASH-5). \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_local`, `_DUMMY_HASH`); `services/auth/app/services/passwords.py` (`verify_password`, `DUMMY_HASH`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_every_local_login_answer_costs_one_bcrypt_at_the_configured_cost`, `test_the_dummy_hash_has_the_ident_and_cost_of_every_new_hash`)
- **IAM-LOGIN-3.** The login identifier is 1 to 255 characters. The password bound is
  IAM-LOGIN-6. \
  Enforced in: `services/auth/app/schemas/auth.py` (`LoginRequest`) \
  Pinned by: none
- **IAM-LOGIN-4.** A successful login answers `{access_token, refresh_token,
  token_type: "bearer"}`. \
  Enforced in: `services/auth/app/routers/auth.py` (`login`); `services/auth/app/schemas/auth.py` (`TokenResponse`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_login`)
- **IAM-LOGIN-5.** A login body holding a lone surrogate, in the password or anywhere
  else, is the shared body check's 422, one `string_unicode` item at `["body"]`
  (OPS-VALID-6), before the schema's own refusal. The login body has no NUL check, by
  decision (issue #1426): in local mode and the break-glass login a NUL in the password
  reaches `verify_password` and is the 401 of IAM-HASH-3; in LDAP mode it is the 401 of
  IAM-LDAP-13, before any directory call. A NUL in the email names no account
  (issue #1764): `get_user_by_email` answers none and reads nothing, since PostgreSQL
  refuses a NUL in the bound value (SQLSTATE 22021), so the login is the unknown-account
  401 after the one bcrypt of IAM-LOGIN-2, where before it was a 500. \
  Enforced in: `services/auth/app/schemas/auth.py` (`LoginRequest`); `services/common/herd_common/validation_errors.py` (`validation_error_handler`, `RefuseLoneSurrogates`); `services/auth/app/services/auth_service.py` (`get_user_by_email`) \
  Pinned by: `services/auth/tests/test_password_input_validation.py` (`test_login_with_a_lone_surrogate_is_422_string_unicode`, `test_login_with_a_nul_stays_401`, `test_login_schema_still_takes_a_nul_so_login_answers_401`); `services/auth/tests/test_login_password_bound.py` (`test_a_long_lone_surrogate_is_string_unicode_in_every_mode`, `test_ldap_mode_refuses_a_nul_before_the_directory`); `services/auth/tests/test_request_text_nul.py` (`test_a_login_email_holding_a_nul_is_the_401_and_reads_nothing`, `test_an_email_holding_a_nul_names_no_account_without_a_query`)
- **IAM-LOGIN-6.** The login password bound is the bound of the mode that judges the
  password (issue #1404), read from the live `AUTH_METHOD` when the request arrives: at
  most 72 characters in local mode and for the OIDC break-glass login, which check a
  bcrypt hash (registration's bound, IAM-REG-2), and at most 1024 characters in LDAP
  mode, where every login, a local account's included, goes to the directory and is
  never hashed (IAM-LDAP-1). The LDAP bound is only a ceiling on the request: 1024
  characters are at most 4096 UTF-8 bytes, the most hashing takes (IAM-HASH-3). HERD
  hands the password to ldap3 unchanged, and ldap3 prepares it with SASLprep before the
  bind is sent (IAM-LDAP-13). A longer password is the 422
  `string_too_long` at `["body", "password"]` with `String should have at most <N>
  characters`, N the mode's bound, and never reaches the judge; past 1024 characters
  every mode names 1024, the schema's ceiling, which runs first. The bound counts
  characters, not bytes. \
  Enforced in: `services/auth/app/schemas/auth.py` (`LoginRequest`, `login_password_max_length`, `PASSWORD_MAX_LENGTH`, `LDAP_LOGIN_PASSWORD_MAX_LENGTH`) \
  Pinned by: `services/auth/tests/test_login_password_bound.py` (`test_every_mode_has_its_judges_bound`, `test_the_ldap_bound_never_exceeds_the_hashing_bound`, `test_ldap_mode_passes_a_long_password_to_the_directory_unchanged`, `test_ldap_mode_takes_1024_four_byte_characters`, `test_ldap_mode_refuses_past_1024_before_the_directory`, `test_local_mode_refuses_73_with_the_unchanged_422_before_bcrypt`, `test_local_mode_past_1024_is_refused_at_the_ceiling_of_every_mode`, `test_local_mode_signs_in_with_72`, `test_local_mode_422_matches_registrations`, `test_oidc_break_glass_refuses_73_before_bcrypt`, `test_oidc_break_glass_takes_72`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_long_password_reaches_the_directory_unchanged`, `test_login_endpoint_accepts_a_100_character_directory_password`); `tests/integration/test_ldap_auth.py` (`test_ldap_user_with_a_100_character_password_signs_in`)

- **IAM-LOGIN-7.** Every password attempt counts against the source address it comes
  from, admitted or refused, a success as much as a failure: `POST /login` in every
  mode, and `POST /register` in local mode unless it carries the bearer access token of
  an active account whose effective role (IAM-ROLE-5) is admin or superadmin (the seed
  registers its population that way). Each source has an allowance of `AUTH_LOGIN_MAX_ATTEMPTS`
  attempts (default 60) that refills evenly over `AUTH_LOGIN_WINDOW_SECONDS` (default
  60): a burst of 60, then one a second. An attempt with none left is the 429 `Too many
  attempts; try again later` with `Retry-After` in whole seconds (at least 1, the time
  until one attempt refills) and no `WWW-Authenticate`, with the same body and headers
  for every account, known or unknown, right password or wrong; a refused attempt does
  not lengthen the wait. A login is refused before any query, bcrypt, or directory call.
  A registration is refused before any bcrypt and before the duplicate check; one
  carrying a bearer token that verifies, admin or not, has first cost one account read,
  released before the count (the effective role needs the stored role, so a non-admin
  token cannot be turned away without it, and `GET /me` gives any token holder the same
  read); an absent or invalid token costs no query.
  Successes count so that one working password, which anyone can register in local
  mode, cannot buy unlimited checks. Login and registration share the allowance.
  Registration in LDAP or OIDC mode stays the 409 of IAM-REG-1 and counts nothing.
  Nothing is keyed by email or login name, so no client can lock an account out and the
  answer says nothing about whether an account exists; there is no cross-source
  lockout, which one client could turn on everyone (the bound across sources is
  IAM-HASH-7). The source is the last `X-Forwarded-For` entry when it parses as an IP
  address, else the TCP peer: Traefik drops the forwarded headers a client sends and
  appends the address it saw, so the last entry is the one no client wrote; an IPv6
  source is keyed by its /64 network and an IPv4-mapped address as the IPv4 address.
  The first refusal of a run logs one WARNING `auth_login_limited` with the source and
  the wait, never an email or a password. State lives in the auth process on the
  monotonic clock: a restart clears it, several workers or replicas would each count
  separately, a source whose allowance has refilled is forgotten, and at most 10,000
  sources are kept, the least recently seen dropped first. A setting below 1 falls back
  to its default with a warning. \
  Enforced in: `services/auth/app/services/login_limits.py` (`SourceLimiter`, `client_source`, `request_source`, `LIMITER`, `MAX_TRACKED_SOURCES`, `IPV6_PREFIX_LENGTH`, `LIMITED_ACTION`); `services/auth/app/routers/auth.py` (`login`, `register`, `_check_attempt_allowance`, `_registered_by_an_admin`, `ATTEMPTS_LIMITED_DETAIL`); `services/auth/app/config.py` (`auth_login_max_attempts`, `auth_login_window_seconds`) \
  Pinned by: `services/auth/tests/test_login_limits.py` (`test_a_burst_of_max_attempts_is_admitted_then_refused_with_the_refill_wait`, `test_the_allowance_refills_evenly_one_attempt_per_interval`, `test_waiting_the_retry_after_always_admits_the_next_attempt`, `test_refusals_do_not_extend_the_wait`, `test_sources_are_isolated`, `test_a_source_whose_allowance_refilled_is_forgotten`, `test_tracked_sources_are_bounded_least_recently_seen_first`, `test_a_flood_of_distinct_sources_never_holds_more_than_the_cap`, `test_defaults_are_60_attempts_a_minute`, `test_a_setting_below_one_falls_back_to_its_default_with_a_warning`, `test_one_warning_per_run_of_refusals`, `test_the_last_forwarded_entry_is_the_source_never_one_the_client_wrote`, `test_a_last_entry_that_is_not_an_address_falls_back_to_the_peer_not_an_earlier_entry`, `test_an_ipv6_source_is_keyed_by_its_64_network`, `test_an_ipv4_mapped_address_is_keyed_as_ipv4`, `test_the_429_has_the_fixed_body_and_a_whole_second_retry_after`, `test_the_429_is_identical_for_known_and_unknown_accounts`, `test_a_refused_attempt_runs_no_query_no_bcrypt_and_no_directory_call`, `test_successful_logins_count_as_attempts`, `test_every_login_mode_is_limited_before_its_judge`, `test_an_unauthenticated_registration_counts_and_a_refused_one_creates_nothing`, `test_login_and_registration_share_one_allowance`, `test_a_registration_by_an_admin_is_not_counted`, `test_a_registration_by_anyone_else_is_counted`, `test_a_refused_registration_reads_an_account_only_for_a_token_that_verifies`, `test_registration_in_ldap_or_oidc_mode_stays_409_and_counts_nothing`, `test_the_source_is_the_last_forwarded_entry_through_the_route`, `test_the_limited_log_line_holds_no_email_and_no_password`); `tests/integration/test_login_limits_flow.py` (`test_a_source_past_its_allowance_gets_the_fixed_429_for_every_account`)

**Out of scope.** Lockout of an account after failed attempts does not exist, by
design (IAM-LOGIN-7 is per source, never per account).

### 8.3 LDAP login and just-in-time provisioning

**What it does.** On a deployment set to `AUTH_METHOD=ldap`, a user signs in with their
directory login name and password. The first successful sign-in creates their HERD
account automatically.

**Surfaces.** Route `POST /login`; directory client `services/auth/app/services/ldap_service.py`.

**Rules.**

- **IAM-LDAP-1.** The mode is global: with `AUTH_METHOD=ldap` every login goes to the
  directory, so a local account, including the seeded superadmin, cannot log in. \
  Enforced in: `services/auth/app/services/auth_service.py` (`authenticate_user`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_ldap_mode_rejects_existing_local_account`)
- **IAM-LDAP-2.** The login `email` field is the directory login name; it is
  filter-escaped and substituted into `LDAP_USER_FILTER` (the template's rules are
  IAM-LDAP-14). \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_search_user`, `render_user_filter`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_filter_escaping_via_ldap3_conv`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_filter_metacharacters_are_escaped`)
- **IAM-LDAP-3.** Login binds twice: first as the service account (anonymously when
  `LDAP_BIND_DN` is empty) to search `LDAP_USER_BASE_DN` for the one entry the filter
  matches (IAM-LDAP-16), then as that entry's DN with the submitted password. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_bind_user_sync`, `_search_user`, `_bind_as_user`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_bind_user_success`, `test_bind_user_wrong_password`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_success_returns_identity`)
- **IAM-LDAP-4.** An empty password is refused before any directory call (an LDAP
  simple bind with an empty password would succeed anonymously). \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_bind_user_sync`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_bind_user_empty_password_rejected`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_empty_password_rejected`)
- **IAM-LDAP-5.** Every answer the directory gives about the login itself is the 401
  `Invalid credentials`: a search that succeeds with no match (an unknown login name,
  or an entry the filter leaves out), a user bind the directory refuses with any result
  code at all (a wrong password, the codes directories use for a disabled, locked, or
  expired account, busy or unavailable, and a referral, which is not followed,
  IAM-LDAP-17: only an existing user reaches the user bind, so any other answer there
  would tell an existing account from an unknown one),
  and an entry with no email value that is text (no email attribute, or only values
  IAM-LDAP-15 leaves out). A search that returned one entry is a match only when it
  ended in success; more than one entry is IAM-LDAP-16, and one entry with any other
  result code is IAM-LDAP-16 or IAM-LDAP-12 (before issue #1447 a size- or time-limited
  search that returned an entry signed in as it). Timing, by decision (issue #1449):
  these refusals share their status, body, and headers, but not their time. A name that
  matches exactly one entry costs one more directory round trip than a name that matches
  none or several (a second connection, StartTLS when it is on, and the user bind), so
  the response time can reveal that a login name names a directory entry, whatever the
  password; unlike local mode (IAM-LOGIN-2) nothing evens this out. It is not hidden:
  a dummy bind for every name that does not match one entry would add traffic to every
  mistyped login and can touch lockout counters, and a time floor on every login would
  slow every login and still leak whenever the directory answers above the floor.
  The per-source attempt limit (IAM-LOGIN-7) bounds how fast one address may probe
  names, but nothing bounds addresses together, so across many sources only the
  directory's and auth's own throughput limit the probing, unless an operator
  rate-limits `POST /api/auth/login` at a proxy in front of the gateway. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_bind_user_sync`, `_search_user`, `_bind_as_user`, `_checked_search`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_bind_user_not_found`, `test_bind_user_missing_email_rejected`, `test_bind_user_answers_none_for_what_the_directory_said`, `test_bind_user_one_entry_and_success_still_signs_in`); `services/auth/tests/test_ldap_login_outage.py` (`test_what_the_directory_said_stays_the_401`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_unknown_user_returns_none`, `test_login_endpoint_rejects_bad_password_against_live_ldap`)
- **IAM-LDAP-6.** Every directory connection uses StartTLS before binding unless the
  URL is `ldaps://` or `LDAP_USE_TLS` is false, and validates the server certificate
  unless `LDAP_TLS_VALIDATE` is false (which logs a warning); `LDAP_CA_CERT` names a CA
  bundle. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_build_tls`, `_build_server`, `_open_service_connection`, `_bind_as_user`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_search_user_starts_tls_before_bind`, `test_bind_as_user_starts_tls_before_bind`, `test_no_start_tls_for_ldaps_url`, `test_no_start_tls_when_disabled`, `test_build_tls_validates_certificate_by_default`, `test_build_tls_uses_ca_cert_when_set`, `test_build_tls_can_opt_out_of_validation`)
- **IAM-LDAP-7.** The HERD account is found by the directory entry's email; when none
  exists one is created (`auth_source` ldap, no password hash, role user, active). \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_ldap`, `create_ldap_user`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_jit_provisions_user`); `tests/integration/test_ldap_auth.py` (`test_ldap_login_provisions_ldap_user`)
- **IAM-LDAP-8.** An existing LDAP account is reused as stored; login never updates its
  username or role. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_ldap`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_reuses_existing_ldap_user`)
- **IAM-LDAP-9.** A directory email that belongs to a local or `oidc` account answers
  401; the account is never converted. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_ldap`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_ldap_mode_rejects_existing_local_account`, `test_ldap_mode_rejects_existing_oidc_account`); `services/auth/tests/test_ldap_service_live.py` (`test_authenticate_user_rejects_local_account_with_same_email`)
- **IAM-LDAP-10.** When provisioning collides with an existing username, login answers
  401 and creates nothing; it neither retries nor renames. By decision: the comment in
  `_authenticate_ldap` records that login fails closed where the directory sync repairs
  (IAM-SYNC-9, IAM-SYNC-12). \
  Enforced in: `services/auth/app/services/auth_service.py` (`_authenticate_ldap`) \
  Pinned by: `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_username_collision_returns_401`)
- **IAM-LDAP-11.** The provisioned username is the entry's first `LDAP_USERNAME_ATTRIBUTE`
  value that is text and fits the username column (IAM-LDAP-15), or the typed login
  name when the entry has none. A login name that is not such text either (over 100
  characters, say) cannot stand in: a returning user, found by email, still signs in,
  and only a login that would provision a new account is the 401 `Invalid
  credentials`, logged as `login_failure` with reason `missing_username`. Whether the
  account exists is decided after a successful bind, so the difference is no existence
  oracle. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_bind_user_sync`, `_first_text_value`, `LdapIdentity`); `services/auth/app/services/auth_service.py` (`_authenticate_ldap`) \
  Pinned by: `services/auth/tests/test_ldap_attribute_text.py` (`test_a_missing_username_falls_back_to_the_login_name`, `test_a_username_that_is_not_text_falls_back_to_the_login_name`, `test_a_text_username_attribute_is_used`, `test_a_username_longer_than_the_column_falls_back_to_the_login_name`, `test_a_login_name_that_cannot_stand_in_gives_no_username`, `test_without_a_username_a_new_account_is_refused_and_a_returning_one_signs_in`); `services/auth/tests/test_ldap_service_live.py` (`test_bind_user_binary_username_attribute_falls_back_to_login_name`)
- **IAM-LDAP-12.** When the directory cannot be asked, login answers 503 `Directory
  unavailable, credentials not checked` (issue #1403): incomplete configuration
  (`LDAP_SERVER_URL` or `LDAP_USER_BASE_DN` empty), an `LDAP_USER_FILTER` that
  IAM-LDAP-14 refuses, a malformed server URL, a refused or
  timed-out connection, a TLS failure, a refused service-account bind (anonymous
  included), a search that raises, or that found no entry and ended with any result code but
  success (a missing base DN, a referral, which is never followed (IAM-LDAP-17), busy,
  access denied),
  or that found one entry and ended with any result code but success or
  `sizeLimitExceeded` (a time or administrative limit: a search that stopped early does
  not prove the entry is the only match, IAM-LDAP-16; the same 503 a name with no entry
  gets from that search), and a user bind
  that could not be attempted or answered at all: its connection could not be built or
  opened, TLS failed, or no answer came within the 30 s receive timeout (as on the
  service connection). The cause of those last three does not depend on the username, and a
  client cannot cause them through HERD, but only an existing username reaches the
  user bind, so during an intermittently failing directory an existing username sees a
  503 somewhat more often than an unknown one; a directory that delays the user bind of existing accounts past 30 s would
  still answer them 503, and is not known among the directories HERD targets. It is
  still fail closed: no session, no account
  created, no local fallback (IAM-LDAP-1), and the body never holds the directory
  client's text. The client logs one WARNING `LDAP unavailable during login` (action
  `ldap_error`, the client's text in the message, the cause's class in
  `exception_class`; incomplete configuration and an unusable `LDAP_USER_FILTER` log
  one ERROR instead), and auth logs a
  WARNING `login_failure` with reason `directory_unavailable`; no line holds the
  password. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_bind_user_sync`, `_search_user`, `_bind_as_user`, `_checked_search`); `services/auth/app/services/auth_service.py` (`_authenticate_ldap`); `services/auth/app/routers/auth.py` (`login`, `LOGIN_DIRECTORY_UNAVAILABLE_DETAIL`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_bind_user_raises_unavailable_when_the_directory_could_not_be_asked`, `test_bind_user_missing_config_raises_unavailable`, `test_user_bind_connection_has_the_receive_timeout`, `test_bind_user_one_entry_from_a_search_that_stopped_early_is_unavailable`); `services/auth/tests/test_ldap_login_outage.py` (`test_an_outage_is_503_with_the_fixed_detail_and_no_session`, `test_incomplete_configuration_is_503`, `test_an_outage_never_falls_back_to_a_local_password`); `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_directory_unavailable_returns_503`); `services/auth/tests/test_ldap_service_live.py` (`test_bad_service_account_raises_unavailable`, `test_bind_user_unreachable_server_raises_unavailable`, `test_bind_user_missing_base_dn_raises_unavailable`, `test_login_endpoint_unreachable_directory_is_503`, `test_login_endpoint_bad_service_account_is_503`)
- **IAM-LDAP-13.** ldap3 prepares every simple-bind password with SASLprep (RFC 4013)
  inside the bind and refuses, client-side, a password holding an ASCII or other
  control character (NUL and tab included), a private-use, non-character, or tagging
  code point, a display-changing character, or mixed right-to-left and left-to-right
  text, or one that maps to nothing. Login asks the same check
  (`validate_simple_password`) before any directory call, after the empty-password
  check of IAM-LDAP-4, and refuses such a password with the 401 `Invalid credentials`
  for every username, with no directory traffic and one WARNING (action
  `ldap_password_refused`, the username and the error class, never the password or a
  part of it) (the #1403 review: asked only at the user bind, which an existing user
  alone reaches, it answered existing users 503 and unknown ones 401). The user bind
  treats the same refusal as a refusal too. A character SASLprep maps instead of
  refusing reaches the directory mapped: a soft hyphen maps to nothing, a
  non-breaking space to a space, a fullwidth letter to ASCII, so a directory password
  that literally holds one can never match (ldap3's behavior, not HERD's). Timing: a
  pre-check refusal makes no directory round trip where an unknown user costs one
  search; the difference depends on the password alone, the same for every username. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_password_refused_by_saslprep`, `_bind_user_sync`, `_bind_as_user`, `_USER_BIND_INPUT_REFUSALS`) \
  Pinned by: `services/auth/tests/test_ldap_login_input_oracle.py` (`test_a_password_saslprep_refuses_gets_the_same_answer_for_every_username`, `test_the_route_answers_known_and_unknown_users_identically`, `test_the_user_bind_itself_refuses_what_saslprep_refuses`, `test_a_password_saslprep_maps_goes_to_the_directory_mapped`); `services/auth/tests/test_login_password_bound.py` (`test_ldap_mode_refuses_a_nul_before_the_directory`); `services/auth/tests/test_ldap_service_live.py` (`test_login_endpoint_answers_known_and_unknown_users_alike_for_a_saslprep_refusal`, `test_bind_user_a_saslprep_mapped_password_reaches_the_directory_mapped`)

- **IAM-LDAP-14.** `LDAP_USER_FILTER` is a strict template, checked without any
  login name (issue #1446). Its only replacement field is `{username}`, written
  exactly so: no other name, no positional or empty field (`{0}`, `{}`), no attribute or
  index access (`{username.__class__}`, `{username[0]}`), no conversion or format spec.
  `{{` and `}}` are literal braces, and the template must hold `{username}` at least
  once. The login name is filter-escaped and inserted as text, never formatted. The
  check then refuses, in this order: a template over 4096 characters (`too_long`); one
  that does not build into a search request through ldap3's own parser and encoder,
  client-side, rendered with fixed probe names, where any exception while building
  counts (`invalid_filter`, the exception's class logged: an LDAP syntax error, a
  `RecursionError` from deep nesting, a `UnicodeEncodeError` from a lone surrogate an
  environment variable can carry); and, from the parse tree of three renders (two
  different plain alphanumeric probe names and one holding every escaped character,
  every operator character, a space, a comma, and a non-ASCII letter), a template whose
  tree differs between the renders other than in the probe inside assertion values,
  whose tree SHAPE (tags, parents, keys, attributes, matching rules) differs for a
  fourth probe with ASCII and non-ASCII white space at both edges, or where
  `{username}` falls outside an assertion value, in an attribute description or a
  matching rule (`username_outside_value`); one with `{username}` inside a `(!...)`
  (`username_negated`); and one with an `(|...)` that holds `{username}` in some branch
  but not all (`or_branch_without_username`). So the login name can never supply an
  attribute, an assertion, or a whole filter (`({username})` with the login name
  `uid=alice` is refused), and every entry the filter matches matches through an
  assertion whose value holds the login name; a filter without `{username}`, or with a
  branch without it, would match an entry whatever the name, so any name with that
  entry's password would sign in as it. White space: ldap3 strips the edges of an
  assertion value, so a login name that is white space alone would reshape
  `(uid=*{username})` into the presence filter `(uid=*)` and sign in as the first
  entry; login refuses such a name (empty after `str.strip()`) with the 401 `Invalid
  credentials` before any directory call, like an empty password (IAM-LDAP-4), the same
  for every name, logged as `ldap_login_name_refused`. A name with white space at its
  edges keeps the filter's shape (the fourth probe) and reaches at most what the
  stripped name reaches: the same entries, or fewer when padding beside a `*` is kept.
  The tree comparison and the attribute check overlap for every template known;
  the comparison is kept as the test of that property, and a test pins that it refuses
  a template once a name could reshape it. Allowed but discouraged: `{username}` in a
  substring, approximate, or ordering assertion (`(uid={username}*)`,
  `(uid~={username})`, `(uid>={username})`), which matches more than the named entry: a
  name it matches to one entry signs in as that entry with that entry's password, and a
  name it matches to more than one is refused (IAM-LDAP-16).
  A refused template makes every LDAP login answer the 503 of IAM-LDAP-12, before any
  directory call and before the empty-password check, the same for every login name and
  password, with one ERROR (action `ldap_user_filter_invalid`, the setting in
  `setting`, the defect in `reason`, the class in `exception_class`, never the login
  name). In LDAP mode auth logs the same ERROR once at startup and still boots. The
  verdict is memoized per template string, so the check runs once per value, and a
  value saved on the config page takes effect at the next auth start. Before the fix
  `str.format` raised and the login answered 500. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`render_user_filter`, `user_filter_problem`, `_check_user_filter`, `_structure_problem`, `_tree_shape`, `_filter_nodes`, `_USER_FILTER_PROBES`, `_USER_FILTER_SHAPE_PROBES`, `USER_FILTER_MAX_LENGTH`, `_bind_user_sync`, `_search_user`, `log_ldap_startup_problems`); `services/auth/app/main.py` (`lifespan`) \
  Pinned by: `services/auth/tests/test_ldap_user_filter.py` (`test_every_defect_is_found_with_its_reason`, `test_a_usable_template_has_no_problem`, `test_render_never_interprets_the_login_name`, `test_a_login_gets_the_same_outage_for_every_name_and_password`, `test_a_login_name_can_never_supply_an_assertion`, `test_the_probes_keep_the_makeup_the_check_relies_on`, `test_the_shape_probe_has_edge_white_space_and_is_not_blank`, `test_the_tree_comparison_catches_a_reshaping_name`, `test_a_blank_login_name_is_refused_before_any_directory_call`, `test_edge_white_space_never_reaches_more_than_the_stripped_name`, `test_the_check_runs_once_per_template`, `test_the_search_itself_never_raises_anything_but_unavailable`, `test_startup_reports_a_defect_once_in_ldap_mode`, `test_startup_is_silent_outside_ldap_mode`, `test_the_lifespan_reports_it_and_still_boots`, `test_the_route_answers_503_never_500`); `services/auth/tests/test_ldap_service_live.py` (`test_login_endpoint_unusable_filter_is_503_for_every_login`, `test_login_endpoint_a_login_name_never_supplies_an_assertion`, `test_login_endpoint_a_blank_name_never_becomes_a_presence_filter`)
- **IAM-LDAP-15.** A directory attribute value that is not text never becomes account
  data (issue #1448). ldap3 returns a value that is not UTF-8 as `bytes`, and every
  read of an identity attribute goes through one conversion. A value is text when it is
  a `str`, or `bytes` that decode as strict UTF-8, that is not empty once Unicode white
  space is stripped, and that holds no control character (Cc, NUL included, which
  Postgres cannot store), format character (Cf: the bidi embeddings, overrides, and
  isolates, zero width space, word joiner, byte order mark, soft hyphen; the zero
  width non-joiner and joiner, which Persian and Indic text needs, only between two
  letters or marks and never at either end), line or paragraph separator (Zl, Zp),
  surrogate, or noncharacter; an email must also fit the 255-character email
  column and a username the 100-character username column. A value that passes is used
  exactly as the directory gave it; anything else is left out and counts as absent. So
  login refuses an entry with no email value that is text (IAM-LDAP-5) and falls back
  to the login name for the username (IAM-LDAP-11); member resolution skips the member
  as `missing_email` or `missing_username` (IAM-SYNC-4); the group's display name falls
  back to its DN (IAM-MAP-4); a member value that is not text is a `not_text` member
  skip (IAM-SYNC-4, IAM-SYNC-5); and the presence enumeration leaves the value out and
  counts an entry with any email value that is not text, holding back the deactivations it leaves unproven (IAM-SWEEP-2, IAM-SWEEP-10). Of a
  multi-valued attribute, the first value that is text in the directory's order is the
  one used. Each read that left a value out logs one WARNING (action
  `ldap_attribute_not_text`, the attribute, the DN, the count, and the value classes,
  never a value); the enumeration logs one for the whole pass. Login reads the
  attributes only after the user bind succeeded, so the difference is reachable only
  with the user's password. Before the fix each read called `str()` on the raw value,
  so `bytes` became the text of its repr (`"b'\\xff...'"`) and was provisioned as the
  email or username; such accounts stay as they are (see the CHANGELOG upgrade note and
  TROUBLESHOOTING). \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_text_value`, `_text_values`, `_first_text_value`, `_REFUSED_CATEGORIES`, `_refused_character`, `_JOINERS`, `EMAIL_MAX_LENGTH`, `USERNAME_MAX_LENGTH`, `_bind_user_sync`, `_resolution_for`, `_fetch_group_sync`, `_paged_user_emails_sync`) \
  Pinned by: `services/auth/tests/test_ldap_attribute_text.py` (`test_text_value_is_text_or_none`, `test_the_bounds_are_the_columns`, `test_a_value_longer_than_its_column_is_not_text`, `test_ldap3_returns_a_value_that_is_not_utf8_as_bytes`, `test_a_login_whose_only_email_is_not_text_is_refused`, `test_a_login_whose_email_holds_no_usable_text_is_refused`, `test_an_email_longer_than_the_column_is_refused`, `test_two_entries_whose_email_is_a_space_never_share_an_account`, `test_the_first_text_email_is_used`, `test_the_attributes_are_read_only_after_the_user_bind`, `test_the_route_refuses_an_email_that_is_not_text_and_creates_nothing`, `test_the_route_provisions_only_text`, `test_a_member_whose_identity_is_not_text_is_skipped_as_missing`, `test_a_member_with_a_text_value_after_a_binary_one_resolves`, `test_a_group_name_or_member_that_is_not_text_is_left_out`, `test_the_enumeration_leaves_out_what_is_not_text_with_one_line`, `test_a_sync_pass_never_provisions_a_bytes_repr_and_keeps_removals_suppressed`, `test_a_mapping_of_a_group_whose_name_is_not_text_caches_the_dn`); `services/auth/tests/test_ldap_service_live.py` (`test_login_endpoint_binary_email_attribute_is_401`, `test_resolve_members_binary_email_attribute_is_missing_email`, `test_present_emails_leaves_out_a_binary_value`)
- **IAM-LDAP-16.** An LDAP login signs in only as the single entry `LDAP_USER_FILTER`
  matches for that name (issue #1447); zero matches and more than one match are both
  refusals that look the same to the client. The login search asks the directory for at
  most two entries. Two entries returned, whatever the result code, or one entry with
  `sizeLimitExceeded` (the directory's own size limit is one, and it says more matched
  than it sent), is ambiguous: the 401 `Invalid credentials` whatever the password, with
  the status, body, and headers of an unknown name and of a wrong password, no bind as
  any entry (no password is tried, so no lockout counter is touched), no account
  created, and one ERROR (action `ldap_user_ambiguous`, `setting` `LDAP_USER_FILTER`,
  `count` the matches the answer proves, at least 2, and the login name in `username`
  as on the `ldap_user_not_found` line; never a DN or any attribute of the entries).
  Auth's own line is the `login_failure` a wrong password logs. An empty password is
  refused before the search (IAM-LDAP-4), as for every name. Timing: an ambiguous name
  costs what an unknown name costs, one service connection and one search with no user
  bind; its search carries up to two entries' email and username attributes where an
  unknown name's carries none. Only entries count: a search result reference (a
  continuation into another server's part of the tree, which Active Directory sends on
  many searches from the domain root) is not an entry and is not followed, so a match
  behind one is not seen. One entry returned twice, which RFC 4511 allows through alias
  dereferencing, is refused too: the count does not compare DNs. A directory that cuts
  the answer to one entry and still reports success would hide a second match; one that
  honors the requested limit of two sends the second entry. Before the fix login took
  the first entry the directory returned, so a second person matching the same name
  could never sign in, and under a substring filter (IAM-LDAP-14) a prefix signed in as
  whichever entry came first, with that entry's password. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_search_user`, `_bind_user_sync`, `_AmbiguousLoginNameError`, `_LOGIN_SEARCH_SIZE_LIMIT`, `_checked_search`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_bind_user_refuses_a_name_more_than_one_entry_matches`, `test_the_login_search_asks_for_two_entries`, `test_bind_user_one_entry_and_success_still_signs_in`); `services/auth/tests/test_ldap_login_ambiguous.py` (`test_the_mock_directory_holds_two_entries_for_one_name`, `test_a_name_two_entries_match_is_refused_whatever_the_password`, `test_an_ambiguous_name_costs_what_an_unknown_name_costs`, `test_one_entry_still_signs_in`, `test_a_substring_filter_refuses_a_prefix_two_entries_match`, `test_a_substring_filter_still_signs_in_a_name_one_entry_matches`, `test_a_search_result_reference_is_not_an_entry`, `test_the_route_answers_an_ambiguous_name_like_an_unknown_name_and_a_wrong_password`, `test_the_route_still_signs_in_a_name_one_entry_matches`, `test_the_route_refuses_a_prefix_two_entries_match_under_a_substring_filter`); `services/auth/tests/test_ldap_service_live.py` (`test_the_directory_answers_both_ambiguous_shapes`, `test_login_endpoint_refuses_a_name_two_entries_match`, `test_bind_user_refuses_a_prefix_many_entries_match`)

- **IAM-LDAP-17.** Auth sends a bind, a StartTLS, and every search only to the server
  `LDAP_SERVER_URL` names, over the transport security its settings ask for, and follows
  no referral. Every ldap3 server and connection auth opens (the service connection, a
  sync run's shared connection, and the user bind) is built by `_build_server`, with
  `allowed_referral_hosts=[]` (no host is a referral target), and `_build_connection`,
  with `auto_referrals=False` (an answer that names another server is returned as it
  came); each option alone keeps the connection on the configured server. A guard
  fails on a call named `Server(`, `Connection(`, or `ServerPool(` anywhere else in
  `services/auth/app/`, whatever library it comes from, and there on a class that
  subclasses one of those names, a call of `from_definition`, and a write, a `del`, a
  `setattr`, or a method call on an attribute named `auto_referrals` or
  `allowed_referral_hosts`; its module docstring lists what it cannot see. An answer
  whose result code is referral is read as the
  directory being unavailable for that operation, whatever entries came with it: a
  search (the login search, a group fetch, member resolution, and each page of the
  presence and disabled enumerations), a service-account bind, and a
  StartTLS on either connection raise `LdapUnavailableError` with fixed text (`<operation>:
  the directory answered with a referral, which auth does not follow`, the operation
  being `search`, `paged_search`, `service_bind`, or `start_tls`), never retried on a
  run's shared connection. So login answers the 503 of IAM-LDAP-12, a sync run skips the
  group (IAM-SYNC-2) and holds back its members' deactivation (IAM-SWEEP-11), the sweep
  takes IAM-SWEEP-5, and a mapping create answers its 503. The user bind is the
  exception, by IAM-LDAP-5: a referral there is the 401 refusal, as any answer to it is.
  Each referral answer logs one WARNING of fixed text (action
  `ldap_referral_not_followed`, the operation in `operation`), never the referral's URI
  or host. The bind and the StartTLS are read with ldap3's pyasn1 decoder, since its
  fast decoder raises `KeyError` on a bind or StartTLS answer that carries a
  referral list; searches keep the fast decoder, which reads one. Search result
  references (continuations into another server's part of the tree) are not followed
  either: a search returns the configured server's entries alone, so a login name whose
  only match lies behind a reference is not found (IAM-LDAP-16), and the presence
  enumeration lists only the configured server's entries. Following referrals is not a
  setting; what an operator whose users live behind one does is in
  `docs/TROUBLESHOOTING.md`. Each range search of a group's member list is a search
  under this rule too (IAM-LDAP-18). \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_build_server`, `_build_connection`, `_refuse_referral`, `_log_referral`, `_start_tls_and_bind`, `_REFERRAL_TEXT`, `_checked_search`, `_paged_user_emails_sync`, `_open_service_connection`, `_bind_as_user`) \
  Pinned by: `services/auth/tests/test_ldap_referrals.py` (`test_the_wire_records_a_connection_ldap3_opens_on_its_own`, `test_every_connection_kind_follows_no_referral`, `test_a_search_answered_with_a_referral_is_unavailable_at_every_caller`, `test_a_base_search_with_an_entry_and_a_referral_result_is_unavailable`, `test_a_service_bind_answered_with_a_referral_is_unavailable`, `test_a_user_bind_answered_with_a_referral_is_refused_on_the_configured_server`, `test_a_user_bind_refused_without_a_referral_logs_no_referral`, `test_a_start_tls_answered_with_a_referral_is_unavailable`, `test_each_option_alone_opens_nothing_elsewhere`, `test_a_login_search_with_a_reference_signs_in_the_configured_servers_entry`, `test_an_enumeration_with_references_lists_the_configured_servers_entries`, `test_a_name_whose_only_match_is_behind_a_reference_is_not_found`, `test_the_login_route_answers_a_referral_without_a_session_or_an_account`, `test_the_login_route_still_signs_in_through_the_wire`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_whose_searches_are_answered_with_referrals_changes_nothing`, `test_sync_run_whose_group_is_answered_with_a_referral_keeps_its_members`, `test_create_mapping_answered_with_a_referral_is_the_fixed_503`); `tests/unit/test_ldap_connection_builders.py` (`test_auth_builds_every_ldap_server_and_connection_in_its_builders`, `test_a_server_or_connection_changed_after_its_builder_is_reported`, `test_honest_code_near_those_names_is_not_reported`, `test_the_builders_pass_the_change_checks`)

- **IAM-LDAP-18.** A group's member list is read whole or the group is unread (issue
  #2030). Active Directory answers a multi-valued attribute that holds more values than
  its MaxValRange (1,500 by default) in ranges: the values of the group's own base
  search arrive under `member;range=0-1499` (an empty plain `member` beside it, if a
  server sends one, carries no value and is ignored), and each base search for
  `member;range=<next>-*` returns the next range until one ends in `*`. Every
  connection auth builds turns the library's own walk off: `_build_connection` passes
  `auto_range=False`, and `return_empty_attributes=False`, without which ldap3's
  back-fill deletes the plain attribute of a ranged one and raises `KeyError` on every
  range search after the first. The guard of IAM-LDAP-17 fails on a `_build_connection`
  whose call does not pass each of the two as the constant `False`, and on a write, a
  `del`, a `setattr`, or a method call on an attribute named `auto_range` or
  `empty_attributes` (the attribute ldap3 keeps `return_empty_attributes` under).
  The group read walks the ranges itself, on one connection (`_member_values`): every
  answer, the group's own search included, must end in success and hold the member
  attribute in exactly one range and not also as a plain attribute with a value (a
  plain one with no value beside the range is ignored), a range `<first>-<last>` (last at
  least first) or `<first>-*` that starts where the last one ended (0 for the first);
  the attribute type and the `range` option match without regard to case. Each next
  range is asked for with a base search on the group's DN for
  `<attribute>;range=<last + 1>-*` through `_checked_search` (a referral answer there
  is refused as IAM-LDAP-17 says), and the read ends with the answer whose range ends in
  `*`, one with no values included. Any other answer (a result code other than success,
  with or without an entry; no entry; no range of the attribute; more than one range,
  or the attribute both with values and in a range; a malformed range; a range that starts
  elsewhere) raises `LdapUnavailableError` with fixed text (`group member read stopped:
  <what>`, a result code as its number, no directory text) and logs one WARNING (action
  `ldap_group_member_range_unread`, with `reason`, one of `result_code`, `no_entry`,
  `no_range`, `ambiguous_range`, `malformed_range`, `wrong_start`, and `searches`, the
  number of the search that stopped the read); nothing gathered is used. One read sends
  at most 1,000 searches, the group's own included (`_MEMBER_RANGE_MAX_SEARCHES`): at
  Active Directory's 1,500 values a range that is a group of up to 1,500,000 members,
  and a directory with a smaller range size admits 1,000 times it (1,000,000 members at
  1,000 a range, 100,000 at 100). A read whose 1,000th search does not bring the final
  range raises `LdapUnavailableError` (`group member read did not end within 1000 range
  searches`) and logs one ERROR of fixed text (action `ldap_group_member_range_bound`,
  with `max_searches` and `values_read`, the count of values gathered); a group whose
  final range comes with the 1,000th search is read whole. None of these errors has a
  cause, so a run's shared connection does not retry them; a transport failure during
  the read restarts it once from the group's own search on a fresh connection
  (IAM-SYNC-17), so one group fetch sends at most 2,000 searches. The group is then
  skipped as `directory_unavailable` with zero changes (IAM-SYNC-2), the deactivation
  of its HERD group's members is held back (IAM-SWEEP-11), the run is `partial`, and
  the next mapping is reconciled; a mapping create answers its 503. An honest group
  costs the searches ldap3's own walk sent and reads the same members. The bound counts
  searches, not time: the 30 s receive timeout applies to each. Every other attribute
  auth reads from an entry (the email and username attributes at login and at member
  resolution, the email attribute in the presence and disabled enumerations and the
  username of an entry there whose email is not text, IAM-SWEEP-10, and the group's
  name attribute) is read through `_attr_values`, which raises `LdapUnavailableError`
  (`the directory answered an attribute in ranges, which auth reads only for the group
  member attribute`) when the entry carries that attribute in ranges, so it is never
  read as empty: login answers the 503 of IAM-LDAP-12 before any user bind, member
  resolution skips the group (`member_resolution_unavailable`), the sweep takes
  IAM-SWEEP-5, and a group fetch is `directory_unavailable`. The disabled filter is
  matched by the directory and reads no attribute. What an operator does when a group
  is skipped this way is in `docs/TROUBLESHOOTING.md`. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_build_connection`, `_fetch_group_sync`, `_member_values`, `_member_range_search`, `_member_range_unread`, `_parse_range`, `_ranged_names`, `_raw_values`, `_attr_values`, `_MEMBER_RANGE_MAX_SEARCHES`, `_ATTRIBUTE_IN_RANGES_TEXT`) \
  Pinned by: `services/auth/tests/test_ldap_member_ranges.py` (`test_the_bound_is_one_thousand_searches`, `test_a_member_attribute_answered_whole_is_read_in_one_search`, `test_a_group_in_one_range_is_read_whole`, `test_a_group_in_several_ranges_is_read_whole`, `test_a_final_range_with_no_values_ends_the_list`, `test_a_range_named_in_another_case_is_read_whole`, `test_a_member_value_that_is_not_text_in_a_range_is_counted`, `test_a_range_that_fails_makes_the_group_unread`, `test_every_fault_the_double_scripts_is_in_the_matrix`, `test_an_empty_plain_member_beside_a_range_is_ignored_and_the_group_read_whole`, `test_a_range_answered_with_a_referral_is_the_referral_refusal`, `test_a_transport_failure_mid_walk_restarts_the_read_once_and_reads_it_whole`, `test_a_transport_failure_on_a_private_connection_is_unavailable`, `test_a_group_whose_last_range_comes_with_the_bound_is_read_whole`, `test_a_read_that_does_not_end_within_the_bound_makes_the_group_unread`, `test_a_restarted_read_sends_at_most_two_bounds`, `test_the_ranged_group_double_stops_a_read_with_no_bound`, `test_an_honest_group_reads_the_members_and_searches_ldap3_would`, `test_ldap3s_own_walk_reads_a_failed_range_as_the_end`, `test_ldap3s_own_walk_raises_index_error_on_an_answer_with_no_range`, `test_an_attribute_answered_in_ranges_is_refused_never_read_as_empty`, `test_the_same_attributes_answered_whole_are_read`, `test_every_connection_kind_reads_no_range_by_itself`, `test_a_group_search_with_no_entry_is_still_a_dangling_group`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_whose_group_range_fails_skips_that_group_and_reconciles_the_next`, `test_create_mapping_of_a_group_whose_range_fails_is_the_fixed_503`, `test_create_mapping_of_a_group_in_ranges_reads_its_members`); `tests/unit/test_ldap_connection_builders.py` (`test_auth_builds_every_ldap_server_and_connection_in_its_builders`, `test_a_builder_without_its_option_is_reported`, `test_a_server_or_connection_changed_after_its_builder_is_reported`, `test_honest_code_near_those_names_is_not_reported`)

**Out of scope.** Roles never come from the directory (ADR 0011, Blast radius). SAML and
OIDC do not exist (issue #37).

### 8.4 Access tokens

**What it does.** Every signed-in request carries a short-lived access token that each
service checks on its own; the browser renews it silently with the refresh token.

**Surfaces.** Routes `POST /login`, `POST /refresh`, `GET /me`; the signer in
`services/auth/app/utils/jwt.py`.

**Rules.**

- **IAM-JWT-1.** An access token is signed with `AUTH_SECRET_KEY` using
  `AUTH_ALGORITHM` (default HS256), carries `sub` (account id), `username`, `email`,
  `role`, `iat`, and `exp`, and lives `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` (default 30). \
  Enforced in: `services/auth/app/utils/jwt.py` (`create_access_token`); `services/auth/app/services/auth_service.py` (`create_tokens_for_user`) \
  Pinned by: none
- **IAM-JWT-2.** The `role` claim is the account's database role at the moment of issue,
  at login and again at every refresh, so a role change reaches a session at its next
  refresh. \
  Enforced in: `services/auth/app/services/auth_service.py` (`create_tokens_for_user`, `rotate_refresh_token`) \
  Pinned by: none
- **IAM-JWT-3.** Inside the auth service a request is authenticated only by a bearer
  token that verifies, whose `sub` is a UUID naming an existing active account;
  anything else answers 401 `Could not validate credentials`, and a missing
  Authorization header answers 401. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`get_current_user`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_me_without_token`, `test_me_with_invalid_token`, `test_me_with_non_uuid_subject_returns_401`, `test_me_with_empty_bearer`, `test_me_without_bearer_prefix`); `services/auth/tests/test_routers_direct.py` (`test_get_current_user_nonexistent_user`, `test_get_current_user_inactive_user`, `test_get_current_user_no_sub_in_token`)
- **IAM-JWT-4.** Every service that checks access tokens validates its token settings
  when its Settings model loads, so the service does not start on a refused value.
  `AUTH_SECRET_KEY` (read as `SECRET_KEY`) is refused with `AUTH_SECRET_KEY is unset, blank, or still a placeholder; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32` when it has no printable
  character other than white space (empty, white space only, or only invisible format
  characters such as a zero-width space or a byte-order mark) or when, trimmed, it starts
  with `<` and ends with `>` (a placeholder). Under compose an `AUTH_SECRET_KEY` missing
  from `.env` reaches every service as an empty `SECRET_KEY` (compose passes an unset
  variable as blank) and gets that message too; a process started with no `SECRET_KEY` at
  all fails instead with pydantic's `secret_key Field required`. A value shaped like a
  key, or one PyJWT cannot sign and then verify one HS256 token with, is refused with `AUTH_SECRET_KEY cannot be used as an HMAC secret; set it in .env, or in the config UI if a configuration was saved there, to a random value, for example the output of openssl rand -hex 32`; the check neither logs nor returns the value. PyJWT itself refuses a complete PEM block
  (BEGIN and END lines both present), an ssh key at the very start of the value, and a JSON
  value carrying a `kty` member (a JSON Web Key). HERD refuses the partial shapes PyJWT
  would accept itself, before the round trip: any value containing `-----BEGIN ` (so a lone
  BEGIN line or a truncated block) and any value whose stripped form starts with `ssh-` or
  `ecdsa-sha2-` (so a key behind leading white space). A value that cannot be encoded as
  UTF-8 (a lone surrogate) is refused with the same message. Any other JSON-shaped value (an
  array, a string, an object without `kty`) is an ordinary HMAC secret and loads (since
  #1186; the library HERD used before refused it). The round trip ignores PyJWT's `InsecureKeyLengthWarning` for its own two
  calls only, so a short value loads under `filterwarnings = ["error"]`. A value under 32 bytes in
  UTF-8 loads and logs one warning giving only its byte length; it fires when the module's
  `Settings()` runs at import, before the service sets up logging, so it is a plain-text
  line. `AUTH_ALGORITHM` (read as `ALGORITHM`) must be HS256, HS384, or HS512, else
  `AUTH_ALGORITHM must be one of HS256, HS384, HS512`. A configuration saved in the config
  UI outranks the environment (OPS-SET-1), so a refused value in `config.json` stops the
  services with the same messages, which name both places; the config UI's save and the
  first-boot bootstrap refuse a blank or placeholder secret and another algorithm before
  writing (OPS-CONFIG-23). Every service's Settings model declares the two fields with the
  shared types and no secret default, and the text of a Settings load error names the
  field and the rule but never the refused value. \
  Enforced in: `services/common/herd_common/auth_settings.py` (`validate_auth_secret`, `_is_key_shaped`, `_signs_and_verifies`, `InsecureKeyLengthWarning`, `validate_jwt_algorithm`, `AuthSecretKey`, `JwtAlgorithm`, `SECRET_KEY_REFUSED_MESSAGE`, `SECRET_KEY_UNUSABLE_MESSAGE`, `ALGORITHM_REFUSED_MESSAGE`); `services/common/herd_common/base_settings.py` (`HerdBaseSettings`) \
  Pinned by: `services/common/tests/test_auth_settings.py` (`test_secret_refused_with_the_fixed_message`, `test_secret_pyjwt_cannot_sign_and_verify_with_is_refused`, `test_a_json_object_without_kty_is_an_ordinary_secret_and_loads`, `test_a_json_array_or_string_is_an_ordinary_secret_and_loads`, `test_the_round_trip_signs_and_verifies_with_the_value_itself`, `test_a_short_secret_raises_no_python_warning_at_load`, `test_another_warning_raised_inside_the_round_trip_still_surfaces`, `test_the_round_trip_does_not_silence_the_warning_outside_itself`, `test_secret_of_31_bytes_loads_and_logs_one_warning_with_only_the_length`, `test_secret_of_32_bytes_loads_and_logs_nothing`, `test_other_algorithms_are_refused_naming_the_three_allowed`, `test_settings_refuse_an_empty_secret_key_env`, `test_settings_require_the_secret_key`, `test_settings_refuse_an_unusable_secret_from_env`, `test_settings_refuse_the_placeholder_from_a_saved_config_file`, `test_settings_error_text_names_the_field_and_rule_but_not_the_value`); `tests/unit/test_jwt_settings_wiring.py` (`test_every_settings_model_uses_the_shared_types`)
- **IAM-JWT-5.** Every access-token decode goes through one PyJWT call, the shared
  `decode_access_token`, which passes exactly one algorithm, the configured one, and keeps
  signature verification on, so a token whose header names another algorithm (`none` or
  another HS size) is refused; any `jwt.PyJWTError`, including the `InvalidKeyError`
  PyJWT raises while preparing the key, answers 401 `Could not validate credentials`. An
  error that is not a `jwt.InvalidTokenError` is a key PyJWT could not use, so each decode
  site also logs one ERROR line, `access token not checked: the configured key is unusable (<ClassName>)`,
  with action `jwt_key_unusable` and the class name only; a token that does not verify is
  not logged. Two other PyJWT decodes exist, and a repository guard fails on any
  further one: the config service's own session decode (it may not import
  `herd_common`), and `decode_id_token` beside `decode_access_token`, the OpenID Connect
  ID-token decode ([ADR 0016](../design/0016-oidc-single-sign-on.md)). That decode passes exactly one algorithm, which must be one of the nine
  asymmetric ones in `ID_TOKEN_ALGORITHMS`
  (never `none`, never an HS algorithm, so an HMAC token keyed by the client secret or by
  the public key is refused before any decode), requires `exp`, `iat`, `iss`, `aud`,
  `sub`, and `nonce`, compares `iss` exactly and `aud` by membership, refuses an empty
  expected issuer or audience, refuses an RSA key under 2048 bits (PyJWT's minimum key
  length, turned on for this decode only), and allows its own 60 s of clock skew,
  `ID_TOKEN_LEEWAY_SECONDS` (an owner decision, ID tokens only; access tokens keep the
  10 s of IAM-JWT-6).
  Its one caller, auth's `oidc_service`, reads the token header's `kid` and `alg`
  before choosing the provider's key, the one unverified header read the guard admits. \
  Enforced in: `services/common/herd_common/jwt_codec.py` (`decode_access_token`, `decode_id_token`, `ID_TOKEN_ALGORITHMS`); `services/auth/app/services/oidc_service.py` (`_unverified_kid_and_alg`, `_verify_id_token`); `services/common/herd_common/auth.py` (`make_auth_dependencies`, `log_unusable_key`, `PyJWTError`); `services/auth/app/utils/jwt.py` (`verify_access_token`, `PyJWTError`); `services/notifications/app/routers/notifications.py` (`get_bearer_credentials`, `PyJWTError`) \
  Pinned by: `services/common/tests/test_auth.py` (`test_decode_is_given_exactly_the_configured_algorithm`, `test_token_with_alg_none_raises_401`, `test_token_signed_with_another_hmac_algorithm_raises_401`, `test_key_that_pyjwt_cannot_use_raises_401_not_a_key_error`, `test_key_error_is_logged_once_by_class_name`, `test_a_token_that_does_not_verify_is_not_logged`, `test_valid_token_returns_payload`); `services/auth/tests/test_token_verification.py` (`test_verify_gives_decode_exactly_the_configured_algorithm`, `test_verify_refuses_alg_none`, `test_verify_refuses_another_hmac_algorithm`, `test_verify_raises_a_key_error_as_invalid_token_error`, `test_verify_logs_a_key_error_once_by_class_name`, `test_me_refuses_with_401`, `test_me_answers_200_for_a_correct_token`, `test_me_answers_401_for_a_key_pyjwt_cannot_use`); `services/notifications/tests/test_router.py` (`test_get_bearer_credentials_gives_decode_exactly_the_configured_algorithm`, `test_get_bearer_credentials_rejects_alg_none`, `test_get_bearer_credentials_rejects_another_hmac_algorithm`, `test_get_bearer_credentials_answers_401_for_a_key_pyjwt_cannot_use`, `test_get_bearer_credentials_logs_a_key_error_once_by_class_name`, `test_get_bearer_credentials_accepts_valid_token`); `services/acl/tests/test_grants_route_contract.py` (`test_token_check_uses_the_configured_algorithm`); `services/common/tests/test_jwt_codec.py` (`test_each_failure_raises_its_exact_class_and_message`, `test_each_failure_answers_401_over_http_and_is_not_logged`, `test_a_key_pyjwt_cannot_use_raises_invalid_key_error_not_a_token_error`, `test_a_key_pyjwt_cannot_use_answers_401_over_http_and_is_logged`, `test_id_decode_is_given_one_algorithm_issuer_audience_leeway_and_required_claims`, `test_id_decode_refuses_a_non_asymmetric_algorithm_before_decoding`, `test_id_decode_refuses_an_hmac_token_keyed_by_the_client_secret`, `test_id_decode_refuses_an_hmac_token_keyed_by_the_public_key_pem`, `test_id_decode_refuses_alg_none`, `test_each_id_token_failure_raises_its_exact_class`, `test_id_token_leeway_is_sixty_seconds_and_the_access_leeway_stays_ten`); `services/auth/tests/test_oidc_service.py` (`test_each_id_token_rule_refuses_a_token_otherwise_valid`); `tests/unit/test_jwt_settings_wiring.py` (`test_every_decode_goes_through_the_helper_with_one_algorithm`, `test_the_only_direct_decodes_are_the_helper_and_the_allowed_table`, `test_every_token_verifying_function_calls_the_shared_helper`, `test_unverified_read_allowlist_has_no_stale_entries`); `services/user-profile/tests/test_preferences_route_contract.py` (`test_token_check_uses_the_configured_algorithm`); `services/secrets/tests/test_route_contract.py` (`test_token_check_uses_the_configured_algorithm`)
- **IAM-JWT-6.** The shared decode allows 10 s of clock skew between the auth service
  that signs and a service that verifies (`ACCESS_TOKEN_LEEWAY_SECONDS`): a token still
  verifies up to 10 s after its `exp`, and one whose `iat` (or `nbf`) is up to 10 s in the
  future verifies; an `iat` further ahead is refused (`The token is not yet valid (iat)`)
  and answers 401. A key shorter than 32 bytes is not refused at decode
  (`enforce_minimum_key_length` stays off): the token verifies and PyJWT emits one
  `InsecureKeyLengthWarning` through `warnings`, while startup reports the short key
  (IAM-JWT-4). Token format and claims did not change with the move to PyJWT (#1186), so a
  token signed by an earlier build verifies. \
  Enforced in: `services/common/herd_common/jwt_codec.py` (`decode_access_token`, `ACCESS_TOKEN_LEEWAY_SECONDS`) \
  Pinned by: `services/common/tests/test_jwt_codec.py` (`test_leeway_is_ten_seconds`, `test_decode_is_given_one_algorithm_and_the_leeway`, `test_an_iat_inside_the_leeway_verifies`, `test_an_exp_inside_the_leeway_still_verifies`, `test_each_failure_raises_its_exact_class_and_message`, `test_a_good_token_answers_200_over_http`, `test_a_short_key_verifies_with_one_insecure_key_length_warning`, `test_a_short_key_answers_200_over_http_with_the_warning`, `test_a_token_the_previous_library_signed_verifies`, `test_a_token_the_previous_library_signed_answers_200_over_http`)

**Out of scope.** Token revocation lists do not exist; an access token is valid until
its `exp` plus the 10 s leeway (IAM-JWT-6).

### 8.5 Roles and the effective role

**What it does.** Every account has one of three roles. Inside the auth service a
request is held to the lower of the role its token claims and the role the account has
now, so a demotion takes effect there at once.

**Surfaces.** The dependencies in `services/auth/app/dependencies/auth.py`; frontend
predicate `frontend/src/lib/roles.ts`.

**Rules.**

- **IAM-ROLE-1.** Roles rank `user` below `admin` below `superadmin`. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`_ROLE_RANK`); `services/auth/app/services/api_token_service.py` (`_ROLE_RANK`, `_role_exceeds`) \
  Pinned by: `services/auth/tests/test_effective_role_unit.py` (`test_effective_role_is_the_lower_of_claim_and_db_role`)
- **IAM-ROLE-2.** The effective role is the lower of the token's `role` claim and the
  account's current database role; a missing, empty, or unknown claim counts as `user`. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`effective_role`) \
  Pinned by: `services/auth/tests/test_effective_role_unit.py` (`test_claim_never_exceeds_db_role`, `test_db_role_never_exceeds_claim`, `test_missing_claim_counts_as_user`, `test_empty_claim_counts_as_user`, `test_unknown_claim_counts_as_user`, `test_matching_claim_and_db_role_is_a_no_op`)
- **IAM-ROLE-3.** The claim is read from the request's own Authorization header with
  the same parsing the bearer scheme uses (scheme compared case-insensitively). \
  Enforced in: `services/auth/app/dependencies/auth.py` (`_decode_role_claim`) \
  Pinned by: `services/auth/tests/test_effective_role_unit.py` (`test_decode_role_claim_valid_token_returns_the_claim`, `test_decode_role_claim_lowercase_scheme_matches_titlecase`); `services/auth/tests/test_effective_role_http.py` (`test_bearer_scheme_casing_does_not_change_the_outcome`)
- **IAM-ROLE-4.** With no Authorization header at all (reachable only when a test
  replaces `get_current_user`) the database role is used as is; a header that is present
  but not a decodable bearer token (wrong scheme, empty, bad signature, expired) fails
  closed to `user`. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`get_effective_role`, `_ClaimAvailability`) \
  Pinned by: `services/auth/tests/test_effective_role_unit.py` (`test_get_effective_role_no_header_passes_db_role_through`, `test_get_effective_role_undecodable_fails_closed_to_user_even_for_superadmin`, `test_decode_role_claim_wrong_scheme_is_undecodable`, `test_decode_role_claim_bearer_with_empty_token_is_undecodable`, `test_decode_role_claim_garbage_token_is_undecodable`, `test_decode_role_claim_expired_token_is_undecodable`)
- **IAM-ROLE-5.** Every role gate in the auth service compares the effective role and
  answers 403 `You do not have permission to perform this action` below the required
  role. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`require_role`) \
  Pinned by: `services/auth/tests/test_effective_role_http.py` (`test_user_claim_on_superadmin_row_is_refused_everywhere`, `test_admin_claim_on_superadmin_row_caps_at_admin`, `test_superadmin_claim_on_superadmin_row_is_unchanged`, `test_no_role_claim_on_admin_row_is_treated_as_user`)
- **IAM-ROLE-6.** A role gate still requires an active account, whatever the claim. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`require_role`, `get_current_user`) \
  Pinned by: `services/auth/tests/test_effective_role_http.py` (`test_inactive_account_is_refused_regardless_of_claim`)
- **IAM-ROLE-7.** A role gate runs before the route looks anything up, so a lower role
  learns nothing about whether an id exists. \
  Enforced in: `services/auth/app/routers/groups.py` (`get_group`); `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_get_group_not_found_user_forbidden`); `services/auth/tests/test_auth.py` (`test_admin_cannot_change_role`)
- **IAM-ROLE-8.** `GET /me` reports the account's stored role and active flag, not the
  effective role. \
  Enforced in: `services/auth/app/routers/auth.py` (`me`) \
  Pinned by: none

**Out of scope.** Ownership rules of other areas (reservations, topologies) are in
their own specifications.

### 8.6 Role trust in other services

**What it does.** Every service other than auth and config checks a caller's access
token on its own, with the shared signing key, and trusts the role the token claims.

**Surfaces.** `make_auth_dependencies` and `caller_id` in
`services/common/herd_common/auth.py`, used by acl and every other JWT-checking service.

**Rules.**

- **IAM-CLAIM-1.** A token is accepted when its signature and `exp` verify with the
  shared key and algorithm and its `sub` is non-empty; otherwise 401 `Could not validate
  credentials`. No database is consulted. \
  Enforced in: `services/common/herd_common/auth.py` (`make_auth_dependencies`) \
  Pinned by: `services/common/tests/test_auth.py` (`test_valid_token_returns_payload`, `test_expired_token_raises_401`, `test_invalid_signature_raises_401`, `test_missing_sub_raises_401`, `test_empty_sub_raises_401`, `test_malformed_token_raises_401`)
- **IAM-CLAIM-2.** The admin gate accepts a `role` claim of `admin` or `superadmin` and
  answers 403 `Admin or superadmin role required` otherwise. A demotion or deactivation
  therefore binds in these services only when the token expires. By decision; see
  [SECURITY.md](../../SECURITY.md) (Threat model, JWT) and [ROLES.md](../ROLES.md). \
  Enforced in: `services/common/herd_common/auth.py` (`make_auth_dependencies`, `ADMIN_ROLES`) \
  Pinned by: `services/common/tests/test_auth.py` (`test_require_admin_with_admin_role`, `test_require_admin_with_superadmin_role`, `test_require_admin_with_user_role_raises_403`)
- **IAM-CLAIM-3.** `caller_id` turns `sub` into a UUID and answers 401 `Invalid subject
  in token` when it is missing, not a string, or not a UUID. \
  Enforced in: `services/common/herd_common/auth.py` (`caller_id`) \
  Pinned by: `services/common/tests/test_auth.py` (`test_caller_id_parses_valid_uuid_subject`, `test_caller_id_rejects_missing_subject`, `test_caller_id_rejects_non_uuid_subject`, `test_caller_id_rejects_non_string_subject`)

**Out of scope.** How each service uses the payload (ownership, visibility) is in that
service's area.

### 8.7 API tokens

**What it does.** An admin creates a long-lived token for a machine account. The
machine trades it for a short-lived access token whenever it needs one, and an admin
can revoke it.

**Surfaces.** Routes `POST /tokens`, `GET /tokens`, `DELETE /tokens/{id}`,
`POST /tokens/exchange` (`services/auth/app/routers/tokens.py`). User interface
`frontend/src/pages/admin/ApiTokensPage.tsx` at `/admin/api-tokens` (Administration,
API Tokens; issue #1330) with `frontend/src/components/admin/CreateApiTokenDialog.tsx`,
`frontend/src/components/admin/OneTimeSecretPanel.tsx`,
`frontend/src/components/admin/OneTimeSecretLeaveGuard.tsx`, `frontend/src/api/apiTokens.ts`,
`frontend/src/api/oneTimeSecret.ts`, and `frontend/src/lib/apiTokens.ts` (the panel, the
leave guard, and the request hook are shared with the Webhooks page, INTEG-UI-8 in
`integration.md`); the exchange has no user interface.

**Rules.**

- **IAM-APITOK-1.** Creating a token needs an admin or superadmin effective role and a
  principal account that exists (404 `Principal user not found`); the principal may be
  any account, active or not. \
  Enforced in: `services/auth/app/routers/tokens.py` (`create_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_create_unknown_principal_404`, `test_non_admin_cannot_create`, `test_admin_create_returns_raw_token_once`)
- **IAM-APITOK-2.** Creation is refused 403 when the requested role or the principal's
  role outranks the caller's effective role; an equal rank is allowed, so an admin may
  mint an admin token for another admin. By decision; see issue #312 and the comment in
  `create_token`. \
  Enforced in: `services/auth/app/routers/tokens.py` (`create_token`); `services/auth/app/services/api_token_service.py` (`_role_exceeds`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_admin_cannot_mint_superadmin_token`, `test_admin_cannot_mint_for_superadmin_principal_even_at_admin_role`, `test_admin_cannot_request_superadmin_role`, `test_superadmin_can_mint_superadmin_token`, `test_admin_can_mint_admin_token_for_admin_principal`)
- **IAM-APITOK-3.** A token's role may not exceed its principal's role: 400 `Token role
  cannot exceed the principal's role`. \
  Enforced in: `services/auth/app/services/api_token_service.py` (`create_api_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_role_cannot_exceed_principal_role`, `test_role_equal_to_principal_role_allowed`, `test_create_role_exceeds_principal_400`)
- **IAM-APITOK-4.** The raw token (`secrets.token_urlsafe(32)`) is returned once, in the
  create response; only its SHA-256 hash is stored and no later route returns it. \
  Enforced in: `services/auth/app/services/api_token_service.py` (`create_api_token`); `services/auth/app/schemas/api_token.py` (`ApiTokenResponse`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_create_stores_only_hash_returns_raw_once`, `test_admin_create_returns_raw_token_once`)
- **IAM-APITOK-5.** `name` is 1 to 100 characters and `expires_at` is optional (no
  expiry when absent or null). An `expires_at` is taken as the instant it names, once,
  in the request schema: a value with an offset is converted to UTC and one without is
  taken as UTC, never in the process's zone; that instant is what is judged, stored,
  and answered. One the exchange
  would already refuse (IAM-APITOK-8: at or before now, by the same comparison,
  `expiry_has_passed`) is refused 422, a validation list located at the field whose
  message is `expires_at must be in the future`, and nothing is written; so at any one
  instant the create accepts exactly the expiries the exchange accepts. The judge is
  the auth service's own clock when it reads the request, with no grace either way: a
  grace for a value just past would create a token the exchange already refuses, and a
  margin ahead would refuse one the exchange accepts. The expiry is judged when the
  request is read, and the row is written after the principal lookup, so an expiry
  that falls in that interval (milliseconds) still produces a token the exchange
  refuses. A value whose instant has no UTC
  equivalent (an offset near year 1 or year 9999) is 422 at the field with the message
  `expires_at must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z
  once converted to UTC`, never a 500; a year past 9999 does not parse as a datetime
  and is pydantic's own 422. A stated limit, with no code for it: on Postgres the last
  representable instant (`9999-12-31T23:59:59.999999`) is stored as the database's
  infinity and read back without an offset, and the exchange treats it as never
  expiring, as before. By decision (issue #1735). \
  Enforced in: `services/auth/app/schemas/api_token.py` (`CreateApiTokenRequest`, `expires_in_the_future`); `services/auth/app/models/api_token.py` (`expiry_has_passed`); `services/common/herd_common/timeutil.py` (`to_utc_instant`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_a_token_name_is_1_to_100_characters`); `services/auth/tests/test_api_token_expiry.py` (`test_an_expiry_at_or_before_now_is_refused_and_one_after_is_taken_as_its_utc_instant`, `test_no_expiry_is_accepted_absent_or_null`, `test_an_expiry_with_no_utc_equivalent_is_a_field_error`, `test_the_last_utc_instant_is_accepted_and_nothing_past_it_parses`, `test_the_create_accepts_exactly_the_expiries_the_exchange_accepts`, `test_post_with_an_expiry_at_or_before_now_is_422_and_writes_nothing`, `test_post_with_an_expiry_one_second_after_now_is_201_and_exchanges`, `test_post_answers_and_stores_the_utc_instant_of_an_offset_expiry`, `test_post_with_an_expiry_with_no_utc_equivalent_is_422_not_500`, `test_the_create_judges_a_value_with_no_offset_as_utc_whatever_the_host_zone`, `test_expiry_has_passed_reads_a_value_with_no_offset_as_utc_whatever_the_host_zone`, `test_the_create_and_the_exchange_agree_whatever_the_host_zone`); `tests/integration/test_auth_flow.py` (`test_an_api_token_expiring_in_the_past_is_refused_and_a_future_one_exchanges`)
- **IAM-APITOK-6.** Listing returns every token, newest first, as metadata (no hash, no
  raw value), to any admin or superadmin, including tokens of a superadmin principal. \
  Enforced in: `services/auth/app/routers/tokens.py` (`list_tokens`); `services/auth/app/services/api_token_service.py` (`list_api_tokens`) \
  Pinned by: `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_list_tokens_direct_returns_metadata`); `services/auth/tests/test_api_tokens.py` (`test_non_admin_cannot_list`)
- **IAM-APITOK-7.** Revoking sets `is_active` false and answers 204, also for an unknown
  or already revoked id; any admin may revoke any token. \
  Enforced in: `services/auth/app/routers/tokens.py` (`delete_token`); `services/auth/app/services/api_token_service.py` (`revoke_api_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_revoke_is_idempotent`, `test_admin_delete_revokes`, `test_non_admin_cannot_delete`)
- **IAM-APITOK-8.** The exchange needs no authentication and answers one generic 401
  `Invalid or expired token` for an unknown, revoked, or expired token (`expires_at` at
  or before now, a value with no tzinfo read as UTC: `expiry_has_passed`, the comparison
  the create also judges by, IAM-APITOK-5) and for a missing or inactive principal. \
  Enforced in: `services/auth/app/services/api_token_service.py` (`exchange_api_token`); `services/auth/app/models/api_token.py` (`expiry_has_passed`); `services/auth/app/routers/tokens.py` (`exchange_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_exchange_unknown_token_returns_none`, `test_exchange_revoked_token_returns_none`, `test_exchange_expired_token_returns_none`, `test_exchange_inactive_principal_returns_none`, `test_exchange_needs_no_auth`, `test_exchange_bad_token_generic_401`); `services/auth/tests/test_api_token_expiry.py` (`test_the_create_accepts_exactly_the_expiries_the_exchange_accepts`, `test_expiry_has_passed_reads_a_value_with_no_offset_as_utc_whatever_the_host_zone`, `test_the_create_and_the_exchange_agree_whatever_the_host_zone`)
- **IAM-APITOK-9.** A successful exchange answers an access token whose `sub` is the
  principal, whose `role` is the lower of the token's role and the principal's current
  role, and which carries `auth_source: api_token`; no refresh token is issued, and
  `expires_in` is the access token lifetime in seconds. \
  Enforced in: `services/auth/app/services/api_token_service.py` (`exchange_api_token`); `services/auth/app/routers/tokens.py` (`exchange_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_exchange_valid_token_mints_jwt`, `test_exchange_clamps_role_when_principal_demoted`, `test_exchange_keeps_lower_token_role_below_principal`, `test_exchange_role_unchanged_when_principal_role_unchanged`)
- **IAM-APITOK-10.** A successful exchange stamps `last_used_at`. \
  Enforced in: `services/auth/app/services/api_token_service.py` (`exchange_api_token`) \
  Pinned by: `services/auth/tests/test_api_tokens.py` (`test_exchange_sets_last_used_at`)
- **IAM-APITOK-11.** A clamped token is held to its lower role inside auth: it cannot
  pass a higher role gate or mint a token above that role. \
  Enforced in: `services/auth/app/dependencies/auth.py` (`get_effective_role`); `services/auth/app/routers/tokens.py` (`create_token`) \
  Pinned by: `services/auth/tests/test_effective_role_http.py` (`test_api_token_exchange_clamp_binds_end_to_end`)

- **IAM-APITOK-12.** The API Tokens page sits in the AdminGuard route group, so only an
  admin or superadmin reaches it (any other viewer is sent to `/topology`), and it has
  no role check of its own. It lists every token the list route answers, in its order,
  with the principal's username (`Loading name` while the account list is out, `Unknown
  account` when it failed or does not hold the account, never any part of the id, which is
  the cell's tooltip; issue #2152), role, a status, expiry, last use, and creation date. The
  status is Revoked when `is_active` is false, else Expired when `expires_at` is at or
  before the moment the page renders, else Active. The status is the token's own: the
  exchange also refuses an Active token whose principal is inactive (IAM-APITOK-8), so
  the principal cell adds "(account inactive)" when the account list shows the account
  inactive, whatever the status. Every row that is not Revoked has a Revoke action,
  which asks in a confirm dialog before it sends the delete. The dialog's sentence names
  the token in a `<bdi>` holding `containedText` of its name and broken anywhere
  (`BREAK_ANYWHERE_CLASS`; CONVENTIONS, Toasts), so no character of the name reorders
  the sentence around it; the action's accessible name (`Revoke API token <name>`)
  keeps the raw name. While that delete is out,
  the dialog's Revoke and Cancel are disabled and the dialog refuses Escape and every
  other close request (`ConfirmDialog` waits for the promise its handler returns), so a
  double click, or a second Enter or Space, sends one request; it closes once the answer
  is in. The list is refetched whatever the outcome. A refusal shows the service's text;
  a revoke with no usable answer (no answer, an unreadable one, a 500, a gateway 502 or
  504) says, in a toast that stays until dismissed, that the token may have been
  revoked (`toastWriteFailure`: the route is idempotent and answers its 4xx before any
  write). After a revoke the server took, every row's Revoke is held (`aria-disabled`,
  its click ignored, focus kept) from that success until the list read after it (the one
  it started, or the next one when the page was left before the answer) has landed or
  failed, whenever the rows shown were stored before that success, the page left and
  opened again meanwhile included, so a revoked token is never revoked again from the
  old list; before a success, and after that read, no read of the list holds it
  (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/routes.tsx` (`ApiTokensPage`); `frontend/src/lib/adminNav.ts` (`ADMIN_NAV`); `frontend/src/lib/apiTokens.ts` (`apiTokenStatus`); `frontend/src/pages/admin/ApiTokensPage.tsx` (`ApiTokensPage`, `REVOKE_ANSWER_LOST_TEXT`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`); `frontend/src/api/apiTokens.ts` (`useRevokeApiToken`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/components/ui/ConfirmDialog.tsx` (`ConfirmDialog`) \
  Pinned by: `frontend/src/test/routes.test.tsx` (`the set of AdminGuard-guarded paths equals the expected list exactly`); `frontend/src/test/lib/apiTokens.test.ts` (`is expired exactly at now and before it, as the exchange judges (expires_at <= now)`, `is revoked whenever is_active is false, expired or not`); `frontend/src/test/pages/ApiTokensPage.test.tsx` (`says Unknown account for a created token whose principal the account list lacks, never its id (issue #2152)`, `renders one row per token with principal, role, and status, and Revoke only on rows not revoked`, `marks the principal of a token whose account is inactive, which the exchange refuses whatever the status`, `asks first, and Cancel sends nothing`, `the confirmation holds a name with %s contained in its <bdi>, the sentence around it exact`, `Revoke revokes that token, toasts, and the row turns Revoked with no action`, `a double click on Revoke's confirm sends one request; both buttons wait for the answer`, `a revoke with no usable answer (%s) says it may have happened, until dismissed, and refetches the list`, `a refused revoke refetches the list too`); `frontend/src/test/components/ConfirmDialog.test.tsx` (`a double click calls onConfirm once, and both buttons wait for the answer`, `two activations in one task, before the next render, call onConfirm once`, `pressing %s twice on Confirm calls onConfirm once`, `Cancel, Escape, and the cancel event do not reach onCancel while it is out, and do once it settled`); `tests/e2e/test_api_tokens_playwright.py` (`test_api_token_create_shows_secret_once_then_revoke`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **IAM-APITOK-13.** The page shows the raw token from the create answer once, in the
  create dialog, read-only, with a copy action and a note that it will not be shown
  again. It is held only in the state of the dialog's inner flow, which unmounts when the
  dialog closes (Done, the close button, or Escape), so closing drops it; the dialog
  does not close while the create request is in flight, and its Create button is
  disabled then. That holds whatever the browser does natively: focus stays in the
  dialog when its Create button disables itself, so Escape pressed any number of times
  reaches the shared `Modal` as a close request the dialog refuses, and a close the
  browser makes by itself (Chrome closes a dialog on a repeated Escape with no click
  between, without a cancelable `cancel` event) is undone by `Modal`, which shows the
  dialog again while its owner keeps it open. While the request is in flight or the
  token is shown, the page asks before an in-app navigation leaves it and the browser
  asks before a reload or a tab close (`useUnsavedChangesGuard`). The list is
  refetched after every create request, whatever its outcome. A failure the server
  answered with a 4xx created nothing (the create route refuses with a 4xx
  before it writes anything, and never answers 503 itself): its text is shown through
  `errorDetail` in a toast. Any other failure may have created the token
  (`REFUSES_WITH_4XX_OR_503`): no answer at all (a network error, a timeout), an answer the
  client cannot read, a 500 (the route can fail after its commit), a gateway's 502, 503, or 504, or any
  other 5xx, any other status that reaches the page as a failure (a 1xx or a 3xx, which
  the route never answers), and a 2xx whose body has no non-empty string `token` or a
  field the dialog renders of another type (`isUsableApiTokenCreated`; such a body is
  never rendered). The toast then says no usable answer came back, so the token may
  have been created without being shown, to check the list before creating another and
  to revoke it if it is there. Either way the form stays as typed, so creating again is
  the admin's choice, made with the refetched list on the page. An answer that lands
  after the flow unmounted (Leave) is never shown and never toasted as a
  success: an error toast names the token as created but not shown, to be revoked (one
  that lands after a sign-out is dropped, IAM-UI-2, and the list shows the token); the
  name is operator text, held as `isolated` gives it (`containedText` of it between
  U+2068 and U+2069, CONVENTIONS, Toasts) and broken anywhere (`BREAK_ANYWHERE_CLASS`).
  That toast and the may-have-been-created one stay
  until the admin closes them with their Dismiss button (`toastErrorUntilDismissed`).
  Create is
  not a TanStack mutation, so the token never enters the query or mutation cache, and
  the page puts it in no store, web storage, history state, router state,
  `window.name`, attribute of the document, cookie, URL, toast, or console line. \
  Enforced in: `frontend/src/api/apiTokens.ts` (`useCreateApiToken`, `isUsableApiTokenCreated`); `frontend/src/api/oneTimeSecret.ts` (`useOneTimeSecretRequest`); `frontend/src/lib/removalOutcome.ts` (`REFUSES_WITH_4XX_OR_503`, `UnusableAnswerError`, `toastWriteFailure`); `frontend/src/components/admin/CreateApiTokenDialog.tsx` (`CreateApiTokenDialog`, `CreateApiTokenFlow`); `frontend/src/lib/operatorText.ts` (`isolated`, `BREAK_ANYWHERE_CLASS`); `frontend/src/lib/toastUntilDismissed.ts` (`toastErrorUntilDismissed`); `frontend/src/components/ui/DismissibleToastText.tsx` (`DismissibleToastText`); `frontend/src/components/admin/OneTimeSecretLeaveGuard.tsx` (`OneTimeSecretLeaveGuard`); `frontend/src/components/admin/OneTimeSecretPanel.tsx` (`OneTimeSecretPanel`); `frontend/src/components/ui/Modal.tsx` (`Modal`); `frontend/src/hooks/useModalDialog.ts` (`useModalDialog`) \
  Pinned by: `frontend/src/test/pages/ApiTokensPage.test.tsx` (`shows the token once with copy and the warning, and holds it nowhere else, before or after close`, `a token holding characters that markup escapes is held nowhere else either`, `does not close while the create request is in flight, so its answer is still shown`, `stays open through repeated Escapes and a native close while the request is out, and shows its answer`, `takes focus back from the disabled Create button on every request: a refused one, then a second submit`, `after %s the page says it may have been created, keeps the form, and the refetched list shows the row`, `the may-have-been-created toast stays until dismissed, and its Dismiss button closes it`, `a retry after a lost answer is the admin's choice, and the row is on the page before they make it`, `%s shows the server's text and keeps the form`, `an answer that lands after the page unmounted is reported as created but not shown, never as a success`, `the late-answer toast stays until dismissed, and its Dismiss button closes it`, `the late-answer toast isolates the name between U+2068 and U+2069 and breaks it anywhere`, `asks while the request is out and while the token is shown; Keep editing stays`, `Leave while the request is out goes, and the late answer is reported as created but not shown`, `does not ask %s`); `frontend/src/test/lib/toastUntilDismissed.test.tsx` (`stays past the default error duration, in the polite status region, until its Dismiss button closes it`); `frontend/src/test/api/apiTokens.test.tsx` (`create keeps the raw token out of the query client entirely (IAM-APITOK-13)`); `frontend/src/test/api/oneTimeSecret.test.ts` (`a %i is a refusal: nothing was created`, `a %i leaves the outcome unknown`, `a %i, neither a 4xx nor a 503, leaves the outcome unknown`, `%s leaves the outcome unknown`, `accept a full answer, an expiry string, and an absent description`, `a token answer with %s is refused`); `frontend/src/test/components/OneTimeSecretPanel.test.tsx` (`copies the exact value and announces it in the status region`, `moves focus to the copy button, which the note also describes`); `frontend/src/test/components/ModalNativeClose.test.tsx` (`an Escape asks the owner once and cancels the key's default action; a refusing owner keeps it open`, `%i Escapes in a row with a refusing owner: one request each, still open, focus kept`, `with an allowing owner the first Escape closes it, focus returns to the opener, and it stays closed`, `a native close while open is true reopens it, puts focus back where it was, and asks once`, `%i native closes in a row with a refusing owner: reopened each time, one request each`, `a native close with an allowing owner asks once and ends closed; the opener opens it again`, `a cancel the page cannot refuse, then the native close, asks once in all`, `focus that falls from a control in the dialog to the body comes back to the dialog, and the next Escape is a close request`, `focus that falls from a control in the dialog to the body comes back to the dialog every time, not only the first`); `tests/e2e/test_api_tokens_playwright.py` (`test_api_token_create_shows_secret_once_then_revoke`); `frontend/src/test/lib/operatorText.test.ts` (`wraps text between U+2068 and U+2069, and leaves a plain or right-to-left name as it is`, `the two reported shapes stay inside: db, U+2069, U+202E, -root; and U+05D0, U+2067, x`, `treats an unmatched opener, an extra closer, a nested pair, and a separator together, each by its own rule`, `holds the invariant for every one, ordered pair, and ordered triple of the class, between ordinary and right-to-left letters`)
- **IAM-APITOK-14.** The create form offers exactly what the server accepts: as
  principals, every account (active or not) whose role is not above the viewer's
  (IAM-APITOK-2); as roles, those above neither the viewer's nor the chosen principal's
  (IAM-APITOK-2, IAM-APITOK-3); nothing for an unknown role. Changing the principal keeps
  the chosen role while the new principal allows it, else falls back to `user`. An empty
  name or no principal is refused in a toast before any request (a name of spaces is sent:
  the client is never stricter than the server's `min_length=1`), as is an expiry the
  browser reports as half typed (it would otherwise read as no expiry); an expiry is sent
  as the instant the local date and time name. An expiry already past is sent too, and the
  server refuses it (IAM-APITOK-5): the server judges by its own clock, which the
  browser's may not match, so a check in the form could refuse an expiry the server
  accepts. A refusal from the server (400, 403, 404, 422) is shown through `errorDetail`
  in a toast and the form stays. Each principal option's label, `<username> (<role>)` with
  `, inactive` for an inactive account, puts the username through `isolated`, and its
  value stays the account's id (CONVENTIONS, Toasts; issue #1854). \
  Enforced in: `frontend/src/lib/apiTokens.ts` (`canMintForPrincipal`, `mintableRoles`, `expiryChoice`); `frontend/src/components/admin/CreateApiTokenDialog.tsx` (`CreateApiTokenFlow`, `principalLabel`); `frontend/src/lib/operatorText.ts` (`isolated`) \
  Pinned by: `frontend/src/test/lib/apiTokens.test.ts` (`offers a principal and role pair exactly when the server would accept it, over all 27 triples`, `fails closed on an unknown caller or principal role`, `sends an instant already past: only the server's clock judges it (IAM-APITOK-5)`); `frontend/src/test/pages/ApiTokensPage.test.tsx` (`an admin is offered no superadmin principal and no superadmin role`, `a superadmin is offered every account, and roles up to the principal's`, `the role waits for a principal, and falls back to user when the new principal cannot carry it`, `sends the role the select shows after the principal changes, never a role the new principal cannot carry`, `a name of spaces is sent, since the server's rule is only min_length=1`, `a half-typed expiry is refused, never sent as a token that never expires`, `sends the expiry as the instant the local field names`, `a past expiry is sent, and the server's refusal is shown with the form kept`)

**Out of scope.** The `/api/v1` facade's use of exchanged tokens is in `integration.md`.

### 8.8 User administration

**What it does.** Admins see every account; the superadmin promotes users to admin and
demotes them back. Activation is in the State model (IAM-ACCT-1, IAM-ACCT-2).

**Surfaces.** User interface `frontend/src/pages/admin/UsersPage.tsx` with
`frontend/src/components/admin/UserManagementTable.tsx`; routes `GET /users`,
`PUT /users/{id}/role`.

**Rules.**

- **IAM-USER-1.** Admins and superadmins list every account, active or not, ordered by
  creation time, oldest first; accounts created at the same instant are ordered by id
  ascending, so `skip` and `limit` pages never overlap or skip (issue #1589). \
  Enforced in: `services/auth/app/routers/admin.py` (`list_users`); `services/auth/app/services/auth_service.py` (`get_all_users`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_admin_can_list_users`, `test_superadmin_can_list_users`, `test_non_superadmin_gets_403`); `services/auth/tests/test_routers_direct.py` (`test_list_users_pagination`); `services/auth/tests/test_list_order_tiebreak.py` (`test_users_list_breaks_created_at_ties_by_id`)
- **IAM-USER-2.** Only a superadmin effective role may change a role. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_admin_cannot_change_role`, `test_superadmin_can_change_role`)
- **IAM-USER-3.** Assigning the `superadmin` role is refused 400, so the startup seed is
  the only way an account becomes superadmin. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_cannot_set_superadmin_role`)
- **IAM-USER-4.** Changing one's own role is refused 400, before the target is looked
  up. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_cannot_change_own_role`)
- **IAM-USER-5.** An unknown target answers 404 and a target holding the superadmin role
  answers 400. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_change_role_nonexistent_user`, `test_cannot_change_role_of_another_superadmin`)
- **IAM-USER-6.** Setting the role an account already has answers 200 and changes
  nothing else. \
  Enforced in: `services/auth/app/services/auth_service.py` (`set_user_role`) \
  Pinned by: `services/auth/tests/test_auth.py` (`test_set_role_to_same_role`)
- **IAM-USER-7.** A role change records the caller in `modified_by`; it does not revoke
  sessions, so the new role reaches the account's tokens at their next refresh
  (IAM-JWT-2) and binds in auth at once (IAM-ROLE-2). \
  Enforced in: `services/auth/app/services/auth_service.py` (`set_user_role`) \
  Pinned by: `services/auth/tests/test_auth_service_unit.py` (`test_set_user_role_success`)
- **IAM-USER-8.** The Users page shows promote and demote controls only to a superadmin,
  and disables them on the viewer's own row and on the superadmin's row. While a role
  change is out every row's control is disabled, and after a change the server took
  every row's control is held (`aria-disabled`, its click ignored) from that success
  until the list read after it (the one it started, or the next one when the page was
  left before the answer) has landed or failed, whenever the rows shown were stored
  before that success, the page left and opened again meanwhile included, so none sends
  a role from the old row; before a success, and after that read, no read of the list
  holds them (`useReadAfterAction`, issue #1799). \
  Enforced in: `frontend/src/pages/admin/UsersPage.tsx` (`UsersPage`); `frontend/src/components/admin/UserManagementTable.tsx` (`UserManagementTable`) \
  Pinned by: `frontend/src/test/pages/UsersPage.test.tsx` (`enables role controls only for a superadmin`, `renders the heading and table for a regular admin without role controls`); `tests/e2e/test_roles_playwright.py` (`test_superadmin_promotes_then_demotes_user`); `frontend/src/test/components/UserManagementTable.test.tsx` (`is held until the list read the change starts lands, then offers the stored role's opposite`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **IAM-USER-9.** While `AUTH_METHOD=ldap`, no login yields a superadmin session: the
  only superadmin accounts are seeded local ones (IAM-USER-3, IAM-BOOT-5), a local
  account cannot log in (IAM-LDAP-1), and sync never changes a role (IAM-SYNC-18). A
  role change (IAM-USER-2) then needs a superadmin refresh token issued before the
  switch or a superadmin API token, because neither refresh nor token exchange checks
  the mode. \
  Enforced in: `services/auth/app/services/auth_service.py` (`authenticate_user`, `rotate_refresh_token`); `services/auth/app/services/api_token_service.py` (`exchange_api_token`); `services/auth/app/routers/admin.py` (`update_user_role`) \
  Pinned by: none

**Out of scope.** The user interface has no activate or deactivate control; that
exists only through the API. API tokens have their own page (section 8.7). Nothing deletes an account. Profile
editing from the same page is section 8.18.

### 8.9 User groups

**What it does.** Admins organize users into named teams. Groups drive which devices a
user can see (`inventory.md`) and which resources ACL grants open to them (section 8.14).

**Surfaces.** User interface `frontend/src/pages/admin/GroupsPage.tsx`,
`frontend/src/pages/admin/GroupDetailPage.tsx`; the `/groups` routes in section 5.

**Rules.**

- **IAM-GROUP-1.** Any signed-in account lists all groups (id, name, description,
  timestamps), without members. \
  Enforced in: `services/auth/app/routers/groups.py` (`list_groups`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_list_groups`)
- **IAM-GROUP-14.** The group list is ordered by creation time, oldest first; groups
  created at the same instant are ordered by id ascending, so `skip` and `limit` pages
  never overlap or skip (issue #1589). \
  Enforced in: `services/auth/app/services/group_service.py` (`get_all_groups`) \
  Pinned by: `services/auth/tests/test_list_order_tiebreak.py` (`test_groups_list_breaks_created_at_ties_by_id`)
- **IAM-TEXT-1.** A write whose text field holds a NUL character, anywhere in the
  string, answers 422 with one item `{"type": "text_holds_nul", "loc": ["body",
  "<field>"], "msg": "Value holds a NUL character, which no database column takes"}`
  before the route runs, and stores nothing: a group's `name` and `description` on
  create and update, an API token's `name`, an LDAP group mapping's `group_dn`, and a
  `full_name` on registration and on a profile update. PostgreSQL refuses a NUL in a
  text column and in a bound value (SQLSTATE 22021); before issue #1764 each answered
  500. A tab or a line break is not refused here. The other request strings refuse a
  NUL by their own rules (an email by its syntax, a username and a phone by their
  patterns, a password by IAM-HASH-3, an issuer or a subject by
  IAM-OIDC-32) or are hashed before any lookup (a refresh token, an API token, an OIDC
  state); the login email is IAM-LOGIN-5. \
  Enforced in: `services/common/herd_common/column_text.py` (`ColumnText`, `refuse_nul`, `NUL_TEXT_TYPE`, `NUL_TEXT_MESSAGE`); `services/auth/app/schemas/group.py` (`GroupCreateRequest`, `GroupUpdateRequest`); `services/auth/app/schemas/api_token.py` (`CreateApiTokenRequest`); `services/auth/app/schemas/ldap_sync.py` (`MappingCreateRequest`); `services/auth/app/schemas/auth.py` (`FullName`) \
  Pinned by: `services/auth/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_an_admin_write_with_a_nul_is_a_422_and_stores_nothing`, `test_a_registration_with_a_nul_full_name_is_a_422_and_stores_nothing`)
- **IAM-GROUP-2.** A group's detail with its members' usernames and emails is admin and
  superadmin only. By decision; see issue #711. \
  Enforced in: `services/auth/app/routers/groups.py` (`get_group`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_get_group_user_forbidden`, `test_get_group_admin_sees_members_with_email`)
- **IAM-GROUP-3.** Group names are 1 to 100 characters and unique (409 `A group with
  this name already exists` on create or rename); descriptions are at most 2000
  characters. \
  Enforced in: `services/auth/app/schemas/group.py` (`GroupCreateRequest`, `GroupUpdateRequest`); `services/auth/app/routers/groups.py` (`create_group_endpoint`, `update_group_endpoint`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_create_group_duplicate_name`, `test_create_group_empty_name`, `test_update_group_duplicate_name`); `services/auth/tests/test_schema_bounds.py` (`test_group_description_over_cap_rejected`)
- **IAM-GROUP-4.** An update changes only the fields its body names and records the
  caller in `modified_by`: an omitted field is kept, and an explicit null clears the
  description. An explicit null name answers 422 `name cannot be null; omit the field
  to leave it unchanged` and changes nothing. The group page sends its name and its
  description on every save, a blank or whitespace-only description as null (issue
  #1654: the null description used to be ignored, so a description could not be
  cleared, and a null name answered 200 and changed nothing). \
  Enforced in: `services/auth/app/services/group_service.py` (`update_group`); `services/auth/app/schemas/group.py` (`GroupUpdateRequest`); `services/common/herd_common/explicit_null.py` (`refuse_explicit_null`); `frontend/src/pages/admin/GroupDetailPage.tsx` (`GroupDetailPage`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_update_group_partial_name_only`, `test_update_group_null_description_clears_it`, `test_update_group_explicit_null_name_is_422_and_changes_nothing`); `services/auth/tests/test_groups_service_unit.py` (`test_update_group_with_modified_by`, `test_update_group_explicit_null_description_clears_it`); `services/common/tests/test_explicit_null.py` (`test_a_null_on_a_listed_field_is_refused_naming_the_field`); `frontend/src/test/pages/GroupDetailPage.test.tsx` (`sends null for a cleared description on edit, which the server stores as cleared (#1654)`)
- **IAM-GROUP-5.** Deleting a group deletes its memberships and its directory mapping;
  its former members are not added back to "Not Grouped". \
  Enforced in: `services/auth/app/services/group_service.py` (`delete_group`); `services/auth/app/models/group.py` (`UserGroup`); `services/auth/app/models/ldap_group_mapping.py` (`LdapGroupMapping`) \
  Pinned by: none
- **IAM-GROUP-6.** Adding a member answers 404 for an unknown group or user and 409 for
  an existing membership; adding to any group other than "Not Grouped" removes the user
  from "Not Grouped". \
  Enforced in: `services/auth/app/routers/groups.py` (`add_member_endpoint`); `services/auth/app/services/group_service.py` (`_add_member_resolved`, `_remove_from_not_grouped`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_add_member_user_not_found`, `test_add_member_group_not_found`, `test_add_member_duplicate`, `test_add_member_removes_from_not_grouped`, `test_add_to_not_grouped_does_not_remove`)
- **IAM-GROUP-7.** Removing a member answers 404 for an unknown group or membership; a
  user removed from their last group is not added back to "Not Grouped". By decision;
  see ADR 0011, Blast radius. \
  Enforced in: `services/auth/app/routers/groups.py` (`remove_member_endpoint`); `services/auth/app/services/group_service.py` (`remove_member`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_remove_member`, `test_remove_member_not_found`, `test_remove_member_group_not_found`)
- **IAM-GROUP-8.** Bulk add takes at most 500 ids, skips ids that are already members,
  removes the added users from "Not Grouped", and answers `{added, skipped}`; an
  unknown group answers 404. \
  Enforced in: `services/auth/app/services/group_service.py` (`bulk_add_members`); `services/auth/app/schemas/group.py` (`BulkAddMembersRequest`); `services/auth/app/routers/groups.py` (`bulk_add_members_endpoint`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_bulk_add_members_success`, `test_bulk_add_members_skips_duplicates`, `test_bulk_add_removes_from_not_grouped`); `services/auth/tests/test_schema_bounds.py` (`test_bulk_add_members_over_cap_rejected`); `services/auth/tests/test_routers_direct.py` (`test_groups_bulk_add_group_not_found`)
- **IAM-GROUP-13.** A bulk add that repeats an id counts the repeat as skipped. Any id
  with no account refuses the whole request with 404 `Users not found: <ids>` (each
  unknown id once, in request order, the first ten listed and the rest counted as
  `and N more`) and nothing is added, the bulk twin of single add's 404 (IAM-GROUP-6);
  the ids are checked before any insert, so the refusal never depends on the
  database's foreign key (issue #1009). \
  Enforced in: `services/auth/app/services/group_service.py` (`bulk_add_members`, `UnknownUsersError`); `services/auth/app/routers/groups.py` (`bulk_add_members_endpoint`, `bulk_unknown_users_detail`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_bulk_add_members_unknown_among_valid_is_404_and_adds_nobody`, `test_bulk_add_members_all_unknown_is_404_naming_each_once`, `test_bulk_add_members_unknown_detail_lists_ten_then_counts`); `services/auth/tests/test_groups_service_unit.py` (`test_bulk_add_members_unknown_id_refuses_all_and_adds_nothing`, `test_bulk_add_members_existing_member_still_skipped_with_known_ids`)
- **IAM-GROUP-9.** Bulk remove takes at most 500 ids and answers `{removed, not_found}`;
  an unknown group answers 404. \
  Enforced in: `services/auth/app/services/group_service.py` (`bulk_remove_members`); `services/auth/app/routers/groups.py` (`bulk_remove_members_endpoint`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_bulk_remove_members_success`, `test_bulk_remove_members_not_found`, `test_bulk_remove_members_group_not_found`); `services/auth/tests/test_schema_bounds.py` (`test_bulk_remove_members_over_cap_rejected`)
- **IAM-GROUP-10.** Any signed-in account may read the groups of any user id, one at a
  time or up to 500 at once; an unknown or groupless id answers an empty list, and the
  batch answer has a key for every requested id. By decision; see the API Reference by
  Role table in [ROLES.md](../ROLES.md). \
  Enforced in: `services/auth/app/routers/groups.py` (`get_user_groups_endpoint`, `get_users_groups_endpoint`); `services/auth/app/services/group_service.py` (`get_user_groups_map`) \
  Pinned by: `services/auth/tests/test_groups.py` (`test_get_user_groups_nonexistent_user`, `test_get_users_groups_batch`, `test_get_users_groups_batch_unknown_user`); `services/auth/tests/test_groups_service_unit.py` (`test_get_user_groups_map_includes_user_with_no_groups`)
- **IAM-GROUP-11.** "Not Grouped" is found by its exact name every time; renaming or
  deleting it turns the automatic assignment off until the next service start recreates
  a group of that name. \
  Enforced in: `services/auth/app/services/group_service.py` (`get_group_by_name`, `group_name_exists`); `services/auth/app/main.py` (`_seed_not_grouped`) \
  Pinned by: none
- **IAM-GROUP-12.** The group detail page does not fetch the user list for a non-admin
  viewer. \
  Enforced in: `frontend/src/pages/admin/GroupDetailPage.tsx` (`GroupDetailPage`) \
  Pinned by: `frontend/src/test/pages/GroupDetailPage.test.tsx` (`does not fetch the user list for a non-admin viewer`)
- **IAM-GROUP-15.** On the group detail page a move between Available Users and Members
  sends only the ids of users who are listed and ticked in that pane when its button is
  pressed (issue #2269). The button says how many that is, in its text (`Move 2`) and its
  tooltip (`Move 2 to members`), and is disabled when there are none. A tick lasts only
  while its user is listed: a search that hides the user, or a read of the group or of
  the users that takes them from the pane, drops the tick for good, so it is not back
  when the user is listed again; a tick on a user who stays listed is kept until a
  move takes it. A removal clears that pane's ticks at the press, whatever the server
  answers; an add clears the ticks it sent once the server has taken it, and a refused
  one keeps them (IAM-GROUP-16). Neither touches the other pane's ticks or the
  searches. The pane says how many ticks were dropped, in a status line under
  its search box (`role="status"`, so a screen reader announces a change of it politely):
  `1 ticked item left the list, so it was unticked.`, or, with their number,
  `2 ticked items left the list, so they were unticked.` The number counts every
  tick dropped since the last tick, untick, or move in that pane, any of which empties
  the line, as does the answer that an add was taken; the line stays when a dropped item is listed again. The rule is the page's:
  the bulk routes judge the ids alone and cannot know what was listed (IAM-GROUP-8,
  IAM-GROUP-9, IAM-GROUP-13). The device group page's two lists are the same component
  (`inventory.md`, INV-GRP-22). \
  Enforced in: `frontend/src/components/ui/TransferList.tsx` (`usePane`, `moveText`, `droppedText`) \
  Pinned by: `frontend/src/test/components/TransferList.test.tsx` (`with ticks in both panes, a move sends its own pane's ticks and leaves the other's, and its search stays`, `the pane says how many ticks were dropped, until the next tick or move there`, `with two ticked and a search for one of them, only that one moves`, `with a search that hides every ticked item, nothing can be moved`, `a tick the search hid does not come back when the search is cleared, and one it kept stays`, `a ticked item that a new read takes from the list is not moved, and comes back not ticked`, `a ticked item that a new read renames out of the search is not moved`, `a new read of the same items, or Loading in between, keeps the ticks and the search`); `frontend/src/test/pages/transferListSearch.test.tsx` (`sends only the ticked item the search still lists`, `sends nothing when the search hides the only ticked item, and it is not ticked when it is back`); `tests/e2e/test_user_groups_playwright.py` (`test_a_move_leaves_out_a_ticked_user_the_search_hides`)
- **IAM-GROUP-16.** After an add that failed, the group detail page reads the group and the
  list of users again, so a user deleted meanwhile (IAM-GROUP-13) is no longer offered
  once those reads land; the message does not wait for them. Each id in the refusal's
  sentence that is a user Available Users offered when the add was sent is written as the
  username shown there, isolated (`Users not found: alice`); an id the page did not offer
  stays as the server sent it, and a refusal that names no offered user reads as
  `errorDetail` words it. With no usable answer the members may have been added: the
  message says so, stays until dismissed, and asks to check the list, which the read then
  shows as stored (issue #2489). The add's ticks stay (issue #2333): the ones on users still
  listed go with the next press, and the one on a user the read took away is dropped and
  counted in the pane's status line (IAM-GROUP-15), also when it left before the
  refusal came. To the list, an add whose promise rejects was not taken. From the press of an add until its
  answer both move buttons are disabled; the page shows `Loading...` in place of the
  panes meanwhile. The device group page's two lists do the same (`inventory.md`,
  INV-GRP-23). \
  Enforced in: `frontend/src/api/groups.ts` (`useBulkAddMembers`); `frontend/src/pages/admin/GroupDetailPage.tsx` (`handleAssign`); `frontend/src/lib/refusedAdd.ts` (`toastFailedAdd`); `frontend/src/components/ui/TransferList.tsx` (`moveOnceTaken`) \
  Pinned by: `frontend/src/test/pages/refusedAdd.test.tsx` (`%s says that the items may have been added, until dismissed, and shows what is stored`); `tests/e2e/test_lost_write_answers_playwright.py` (`test_an_add_whose_answer_is_cut_says_the_member_may_have_been_added`); `frontend/src/test/pages/refusedAdd.test.tsx` (`names the refused item, drops it from the list, and keeps the rest ticked for a second press`, `with a failure that names nothing, shows its fallback and still reads again and keeps the rest ticked`); `frontend/src/test/components/TransferList.test.tsx` (`a refused add keeps its ticks, and the next press sends what is still listed`, `an item that leaves before the refusal is counted as unticked, and the rest stay ticked`, `an add whose promise rejects counts as not taken: the ticks stay and the buttons are freed`, `an add that was taken drops the ticks it sent and no other`, `an item an add took is not said to be unticked when it leaves before the answer`, `both buttons are disabled until the answer (%s) is there`, `a removal drops its ticks at the press, before any answer`); `frontend/src/test/lib/refusedAdd.test.ts` (`writes each listed id as its name, and leaves an id the list does not hold`, `keeps the rest of the sentence, the count of the ids it does not list included`, `puts a name in as it is: an id, a replacement pattern, or an open isolate in it changes nothing else`, `names every id of a sentence whose ids alone pass the length bound`, `%s shows its own words`, `%s says that the items may have been added, until dismissed (issue #2489)`)

**Out of scope.** Device groups and device visibility are in `inventory.md`.

### 8.10 Directory group mappings

**What it does.** On an LDAP deployment, an admin links a directory group to a HERD
group so the HERD group's membership follows the directory.

**Surfaces.** User interface `frontend/src/pages/admin/LdapSyncPage.tsx`; routes under
`/admin/ldap-sync/mappings` (`services/auth/app/routers/ldap_sync.py`).

**Rules.**

- **IAM-MAP-1.** Creating a mapping needs `AUTH_METHOD=ldap` (409 otherwise) and an
  existing HERD group (404). \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`create_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_create_mapping_refused_outside_ldap_mode`, `test_create_mapping_unknown_herd_group_is_404`)
- **IAM-MAP-2.** A DN or a HERD group that is already mapped answers 409 before the
  directory is asked. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`create_mapping`, `_conflicting_mapping_detail`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_create_mapping_duplicate_dn_is_409`, `test_create_mapping_herd_group_already_mapped_is_409`); `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_create_mapping_direct_duplicate_dn_precheck_409`, `test_create_mapping_direct_group_already_mapped_precheck_409`)
- **IAM-MAP-3.** The DN is checked against the live directory: a directory that cannot
  be asked answers 503, and a DN the directory proves resolves nothing (no such entry,
  or invalid DN syntax) answers 422. The 503 detail is the fixed string `Directory
  unavailable, mapping not validated`; the directory client's error text, which can
  carry the underlying exception, goes only to the log message (issue #1009). \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`create_mapping`, `MAPPING_DIRECTORY_UNAVAILABLE_DETAIL`); `services/auth/app/services/ldap_service.py` (`fetch_group`, `_base_entry`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_create_mapping_dangling_dn_is_422`, `test_create_mapping_directory_outage_is_503_not_422`, `test_create_mapping_503_detail_never_carries_directory_text`); `services/auth/tests/test_ldap_service_live.py` (`test_fetch_group_nonexistent_dn_is_dangling_none`, `test_fetch_group_invalid_dn_syntax_is_proven_unresolvable`)
- **IAM-MAP-4.** The stored DN is the canonical DN the directory returned, not the typed
  one; the cached display name is the group's first `LDAP_GROUP_NAME_ATTRIBUTE` value
  that is text (IAM-LDAP-15) cut to 255 characters, or the DN when it has none. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`create_mapping`); `services/auth/app/services/ldap_service.py` (`_fetch_group_sync`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_create_mapping_stores_canonical_directory_dn`, `test_create_mapping_truncates_long_directory_name`); `services/auth/tests/test_ldap_service.py` (`test_fetch_group_missing_name_attribute_falls_back_to_dn`)
- **IAM-MAP-5.** An entry with no members is accepted with a `warning` in the response,
  never refused. By decision; see ADR 0011, the 2026-08-12 amendment. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`create_mapping`, `NO_MEMBERS_WARNING`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_create_mapping_with_no_members_warns_but_succeeds`)
- **IAM-MAP-6.** One directory group maps to at most one HERD group and one HERD group to
  at most one directory group. A create that loses a race answers 404 when the HERD group
  vanished, 409 naming the constraint when one now conflicts, and 409 `Mapping conflicts
  with concurrent changes; retry` otherwise. \
  Enforced in: `services/auth/app/models/ldap_group_mapping.py` (`LdapGroupMapping`); `services/auth/app/routers/ldap_sync.py` (`create_mapping`) \
  Pinned by: `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_create_mapping_direct_race_group_deleted_after_lookup`, `test_create_mapping_direct_race_concurrent_duplicate`, `test_create_mapping_direct_race_no_matching_constraint_falls_back`)
- **IAM-MAP-7.** Mapping validation and every sync directory call bind as the service
  account; an empty `LDAP_BIND_DN` counts as the directory being unavailable, never as
  an anonymous bind. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_open_service_connection`, `_call_with_connection`) \
  Pinned by: `services/auth/tests/test_ldap_service_live.py` (`test_sync_client_anonymous_bind_refused`, `test_sync_client_bad_service_account_raises`)
- **IAM-MAP-8.** Listing (oldest first) and deleting work in any auth mode, so stale
  mappings can be cleaned up; deleting an unknown mapping answers 404. The admin page asks
  before a delete; its confirmation,
  `Delete the mapping for "<group DN>"? The HERD group "<group name>" keeps its current members; it simply stops syncing from the directory.`,
  holds the DN and the group's name each in a `<bdi>` holding `containedText` of it and
  carrying `BREAK_ANYWHERE_CLASS` (CONVENTIONS, Toasts; issue #1854); while the list gives
  no name, `Its HERD group` stands for `The HERD group "<group name>"`. The page names each
  mapping's HERD group from the group list: `Loading name` while it is out, `Unknown
  group` when it failed, and `Deleted group` when it does not hold the group, never any
  part of the id, which is the words' tooltip (issue #2152). \
  Enforced in: `frontend/src/lib/nameLabels.ts` (`groupLabel`); `services/auth/app/routers/ldap_sync.py` (`list_mappings`, `delete_mapping`); `frontend/src/pages/admin/LdapSyncPage.tsx` (`LdapSyncPage`); `frontend/src/lib/operatorText.ts` (`containedText`, `BREAK_ANYWHERE_CLASS`) \
  Pinned by: `frontend/src/test/pages/adminPagesNameThings.test.tsx` (`shows words %s, the id only in their tooltip`); `services/auth/tests/test_ldap_sync.py` (`test_list_and_delete_work_outside_ldap_mode`, `test_list_mappings_paginates`, `test_delete_missing_mapping_is_404`); `frontend/src/test/pages/LdapSyncPage.test.tsx` (`delete shows a confirm dialog and, on confirm, deletes and toasts`, `the delete confirmation holds a group DN and a group name with a stray U+2069, an open isolate, and a separator each in its <bdi>, the sentence exact (issue #1854)`, `the delete confirmation quotes no name for a HERD group that %s (issue #2152)`)
- **IAM-MAP-9.** Every mapping and run route is admin and superadmin only, and 401 to an
  unauthenticated caller. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`_admin_or_superadmin`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_non_admin_is_403_on_all_mapping_endpoints`, `test_non_admin_is_403_on_all_run_endpoints`, `test_status_non_admin_is_403`, `test_unauthenticated_is_401`)

**Out of scope.** A renamed or moved directory group leaves its mapping dangling until
an admin re-creates it; stable directory ids are not tracked (ADR 0011, Out of scope).

### 8.11 Directory group sync

**What it does.** A sync pass makes each mapped HERD group's LDAP members match the
directory group, creating HERD accounts for directory members who have none. It never
removes anyone when the directory could not be read completely.

**Surfaces.** Route `POST /admin/ldap-sync/run`, the interval loop (section 8.13), and
`services/auth/app/services/ldap_sync_service.py`.

**Rules.**

- **IAM-SYNC-1.** A pass reconciles every mapping, oldest first, over one shared
  directory connection for the whole run. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`execute_run`); `services/auth/app/services/ldap_service.py` (`run_connection`, `RunConnection`) \
  Pinned by: `services/auth/tests/test_ldap_service_run_connection.py` (`test_shared_run_connection_one_bind_for_three_mappings`, `test_run_with_mapping_and_sweep_shares_one_connection`)
- **IAM-SYNC-2.** A group whose entry cannot be fetched is skipped whole
  (`directory_unavailable`), a DN that resolves nothing is skipped whole (`dangling_dn`),
  and a group where any member DN could not be resolved is skipped whole
  (`member_resolution_unavailable`); a skipped group gets zero changes. By decision; see
  ADR 0011, Reconciliation. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`); `services/auth/app/services/ldap_service.py` (`resolve_members`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_fetch_error_skips_whole_group_with_zero_changes`, `test_dangling_dn_skips_whole_group_with_zero_changes`, `test_member_resolution_error_skips_whole_group`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_whose_group_range_fails_skips_that_group_and_reconciles_the_next`)
- **IAM-SYNC-3.** A successful group fetch refreshes the mapping's cached display name. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`) \
  Pinned by: none
- **IAM-SYNC-4.** A member the directory proves unusable is counted and skipped without
  failing the group: `not_found` (entry gone), `missing_email`, `missing_username` (an
  attribute with no value that is text counts as missing, IAM-LDAP-15), and `not_text`
  (a value of the group's member attribute that is not text, recorded with the
  `member_dn` `(a member value that is not text)`, never the value). \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_resolution_for`); `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_member_skip_reasons_counted_without_failing_group`); `services/auth/tests/test_ldap_service_live.py` (`test_resolve_members_skip_reasons`)
- **IAM-SYNC-5.** When any member of a group skipped as `missing_email`,
  `missing_username`, or `not_text`, no member is removed from that group this pass
  (recorded as `suppressed_removals` when removals were due); a `not_found` skip never
  suppresses. By decision; see ADR 0011, phase 3 amendment 1 (`not_text` added by issue
  #1448: the directory lists someone HERD cannot identify, which proves no one gone). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`, `_REMOVAL_SUPPRESSING_REASONS`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_unidentifiable_member_skip_suppresses_group_removals`, `test_not_found_skip_does_not_suppress_removal`); `services/auth/tests/test_ldap_attribute_text.py` (`test_member_values_that_are_not_text_are_skipped_and_suppress_removals`)
- **IAM-SYNC-6.** A member is matched to a HERD account by email. A member with no
  account is provisioned (LDAP, no password, role user) and then added. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_ensure_ldap_user`, `_provision_or_recover`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_preprovision_creates_ldap_user_without_password`)
- **IAM-SYNC-7.** A provisioning collision whose retry lookup finds the email (a
  concurrent login created it) proceeds and is recorded as `provision_races`; one that
  finds nothing (the username belongs to another account) is skipped as
  `username_taken`. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_provision_or_recover`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_provision_race_recovered_via_lookup_retry`, `test_collision_username_taken_skips_member`)
- **IAM-SYNC-8.** A member whose email belongs to a local account is skipped as
  `email_owned_by_local_account`; local accounts in a mapped group are never added or
  removed by sync. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_classify_auth_source_and_active`, `_reconcile_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_collision_email_owned_by_local_account_skips_member`, `test_local_group_member_never_removed`)
- **IAM-SYNC-9.** An inactive LDAP account is invisible to sync in both directions:
  skipped as `user_inactive` when listed, and never removed when already a member. By
  decision; see ADR 0011, phase 3 amendment 2. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_classify_auth_source_and_active`, `_reconcile_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_inactive_ldap_member_survives_and_is_not_readded`, `test_inactive_ldap_member_already_grouped_is_untouched`, `test_inactive_ldap_user_is_not_added`)
- **IAM-SYNC-10.** Adds are the resolved members not yet in the group, removals are the
  group's active LDAP members no longer listed; both go through the same group
  operations as manual administration, including the "Not Grouped" removal. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`); `services/auth/app/services/group_service.py` (`_add_member_resolved`, `remove_member`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_set_difference_applies_exact_diff_through_group_service`); `services/auth/tests/test_ldap_service_live.py` (`test_run_sync_herd_eng_builds_membership_from_live_directory`)
- **IAM-SYNC-11.** Right before adding, each account is re-read: one deleted since it
  was resolved is skipped as `user_missing` and loses its presence credit (IAM-SWEEP-4);
  one deactivated since is skipped as `user_inactive` and keeps it. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`, `_reverify_still_present`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service_scaling.py` (`test_deleted_mid_run_records_missing_not_inactive_and_drops_credit`, `test_deactivate_mid_run_does_not_add`, `test_reactivate_mid_run_does_not_remove`)
- **IAM-SYNC-12.** A stored username that differs from the directory's is updated; when
  the new name is taken, only the rename is skipped (`drift_collisions`, run `partial`)
  and the member is still reconciled. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_finalize_ldap_user`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_username_drift_repaired`, `test_username_drift_collision_skips_repair_not_membership`)
- **IAM-SYNC-13.** One failing add or remove is isolated: an add refused because the
  membership already exists is a no-op, any other failure is recorded under
  `op_failures`, and the pass continues. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_add_integrity_error_with_existing_row_is_benign_noop`, `test_add_integrity_error_without_row_is_op_failure`, `test_other_op_failure_is_isolated_and_loop_continues`)
- **IAM-SYNC-14.** Within one run an email resolved in one group is reused in later
  groups; only a success and `email_owned_by_local_account` are remembered, every other
  skip is re-checked per group. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_cache_outcome`, `_CACHEABLE_SKIP_REASONS`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service_scaling.py` (`test_cache_outcome_only_caches_the_structural_frozenset`, `test_shared_member_across_two_groups_resolved_once`, `test_username_taken_skip_not_memoized_across_groups`)
- **IAM-SYNC-15.** A second pass against an unchanged directory changes nothing. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_second_run_against_unchanged_directory_is_noop`); `services/auth/tests/test_ldap_service_live.py` (`test_run_sync_second_run_is_idempotent`)
- **IAM-SYNC-16.** Each detail category keeps at most 20 records followed by a
  `{"truncated": N}` marker. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`DETAIL_CAP`, `_CappedCategory`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_detail_categories_cap_with_truncation_marker`)
- **IAM-SYNC-17.** On the shared connection, only a transport failure on a connection
  that was already open is retried, once, on a fresh connection; a first-bind failure
  or a directory error code is not retried. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`_call_with_connection`, `_is_transport_failure`) \
  Pinned by: `services/auth/tests/test_ldap_service_run_connection.py` (`test_dropped_connection_reconnects_once_and_succeeds`, `test_persistent_transport_failure_raises_after_exactly_one_retry`, `test_non_benign_result_code_on_live_connection_does_not_retry`, `test_initial_bind_failure_attempts_exactly_one_connect_no_retry`)
- **IAM-SYNC-18.** Sync never changes a role. By decision; see ADR 0011, Blast radius. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`) \
  Pinned by: none

**Out of scope.** Nested groups and `memberUid` groups are not followed (ADR 0011).

### 8.12 Deactivation and reactivation sweep

**What it does.** When enabled, each sync pass also turns off the HERD accounts of
people who left the directory or were disabled there, and turns back on accounts it
turned off earlier once they reappear. A circuit breaker stops a mass deactivation.

**Surfaces.** The end of every sync pass; settings `LDAP_SYNC_DEACTIVATION_ENABLED`,
`LDAP_DISABLED_FILTER`, `LDAP_SYNC_DEACTIVATION_MAX_PERCENT`,
`LDAP_SYNC_DEACTIVATION_MIN_COUNT`. The status writes are IAM-ACCT-3 and IAM-ACCT-4.

**Rules.**

- **IAM-SWEEP-1.** With `LDAP_SYNC_DEACTIVATION_ENABLED` false (the default) the sweep
  does nothing and records nothing. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_disabled_when_setting_off`)
- **IAM-SWEEP-2.** Presence is one paged enumeration of every email attribute value
  that is text (lowercased, IAM-LDAP-15) under `LDAP_USER_BASE_DN`; a failed page or a non-success result raises
  instead of returning a partial set. Each walk of the enumeration, and of the
  disabled-account one (IAM-SWEEP-3), asks for at most 2,000 pages of 500
  (`_PAGED_SEARCH_MAX_PAGES`, issue #2020); a transport failure on a run's shared
  connection restarts the walk once from its first page (IAM-SYNC-17), so one enumeration
  sends at most 4,000 searches. When the directory still sends a paging cookie with a
  walk's 2,000th page, the walk raises `LdapUnavailableError` (`present-emails
  enumeration did not end within 2000 pages`, or `disabled-emails`), which is not itself
  retried, and logs one ERROR of fixed text (action `ldap_enumeration_page_bound`, with
  the enumeration, the bound, and `entries_seen`, the count of entries that walk read;
  no directory text); the sweep then takes IAM-SWEEP-5. A listing that ends on its
  2,000th page is whole, and a page with no entry that carries a cookie does not end it.
  A cookie equal to the one just sent is not a stop: 389 Directory Server sends the same
  cookie on every page of one search but the last. A directory that pages fewer than 500
  entries lists at most 2,000 times its page size before the bound (200,000 at 100 a
  page). The bound counts searches, not time: the 30 s receive timeout
  (`_RECEIVE_TIMEOUT_SECONDS`) applies to each receive, so a directory that answers each
  page just inside it keeps one walk going for about 16 h 40 min (2,000 times 30 s), and
  longer when a page arrives in several receives; an overall time bound for a run is not
  built (out of scope of issue #2020). What an operator does when an honest directory
  reaches the bound is in `docs/TROUBLESHOOTING.md`. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`present_emails`, `_paged_user_emails_sync`, `_PAGED_SEARCH_MAX_PAGES`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_present_emails_collects_across_multiple_pages_lowercased`, `test_present_emails_collects_multivalued_attribute`, `test_present_emails_missing_control_after_success_ends_pages`, `test_present_emails_raises_on_non_success_page`, `test_present_emails_raises_on_ldap_exception`, `test_paged_enumeration_raises_at_the_page_bound_when_the_listing_never_ends`, `test_paged_enumeration_that_ends_within_the_bound_is_returned_whole`, `test_paged_enumeration_repeated_cookie_is_not_a_stop`, `test_paged_enumeration_bound_on_a_shared_connection_is_not_retried`, `test_paged_enumeration_restarted_by_a_transport_failure_sends_at_most_two_bounds`, `test_paged_enumeration_empty_page_with_a_cookie_is_not_the_end`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_on_a_listing_that_never_ends_is_partial_and_releases_the_lock`)
- **IAM-SWEEP-3.** When `LDAP_DISABLED_FILTER` is set it must start with `(`, and the
  emails it matches (with an email attribute) form the disabled set. \
  Enforced in: `services/auth/app/services/ldap_service.py` (`disabled_emails`, `_disabled_emails_sync`) \
  Pinned by: `services/auth/tests/test_ldap_service.py` (`test_disabled_emails_conjoins_filter_with_presence`, `test_disabled_emails_filter_not_starting_with_paren_raises_value_error`, `test_disabled_emails_empty_filter_raises_value_error`)
- **IAM-SWEEP-4.** An account counts as present when it was resolved as a member of any
  mapped group this pass or its lowercased email is in the presence set, and it is not
  in the disabled set; disabled wins over both. By decision; see ADR 0011, phase 4
  amendment 2. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_group_presence_credit_beats_absent_enumeration`, `test_sweep_disabled_filter_deactivates_even_when_present_and_credited`)
- **IAM-SWEEP-5.** A failed enumeration changes no account in either direction and
  marks the run `partial` (`enumeration_unavailable`). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_enumeration_failure_touches_no_one`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_on_a_listing_that_never_ends_is_partial_and_releases_the_lock`)
- **IAM-SWEEP-6.** Candidates are every LDAP account, active or inactive, whatever its
  role; active ones not present are to be deactivated, and inactive ones with sync
  provenance that are present are to be reactivated. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_provenance_gate`, `test_sweep_counters_and_detail_apply_to_run_row`)
- **IAM-SWEEP-7.** The breaker trips only when the deactivation count (active LDAP
  accounts found not present) is strictly greater than
  `LDAP_SYNC_DEACTIVATION_MAX_PERCENT` percent of every LDAP account, active or inactive
  and whatever its role (the IAM-SWEEP-6 candidates), and strictly greater than
  `LDAP_SYNC_DEACTIVATION_MIN_COUNT`; a tripped breaker deactivates no one but still
  applies the reactivations. By decision: ADR 0011 (as amended 2026-08-12) makes the
  sweep one pass over all LDAP users, so every candidate is swept and counts in the
  denominator; phase 4 amendment 1 sets the strict comparison and Reactivation the
  exempt reactivations. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_breaker_boundary_equal_min_count_applies`, `test_sweep_breaker_boundary_equal_percent_applies`, `test_sweep_breaker_both_terms_exceeded_aborts_but_still_reactivates`)
- **IAM-SWEEP-8.** Flips are counted and recorded only after their single commit and
  only for rows the guarded update changed; a failed commit records none. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_apply_sweep_flips`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_sweep_commit_failure_records_no_counters`)
- **IAM-SWEEP-9.** The sweep's deactivation and reactivation work end to end against a
  real directory. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`) \
  Pinned by: `services/auth/tests/test_ldap_service_live.py` (`test_live_deactivation_and_reactivation_sweep`)
- **IAM-SWEEP-10.** When the presence enumeration finds an entry with any email value
  that is not text (IAM-LDAP-15), even beside a readable one, that person is still
  listed and one of their addresses may be the one an account holds, so the sweep holds
  back the deactivations it cannot prove. A deactivation the disabled filter proved
  (IAM-SWEEP-3) is never held. Of the rest, when some such entry has no text value of
  `LDAP_USERNAME_ATTRIBUTE` either, nothing ties it to one account and every one is
  held; otherwise only the candidates whose stored username, casefolded, equals a
  username value of such an entry. Reactivations and group additions are unaffected.
  The run is `partial` with a `sweep` record (`email_unreadable`: the unreadable
  entries, how many of them have no readable username, how many candidates were held,
  and `held_passes`, the number of consecutive passes, this one included, that held
  something back), and a pass that holds anything logs one ERROR (action
  `ldap_sync_deactivation_held`). Residual risk, by decision: a person who can write
  both their own email and username attributes (OpenLDAP with `by self write`, say;
  IA5String admits control characters) can make both unreadable and so hold back every
  unproven deactivation for as long as that lasts, at the cost of their own HERD login;
  the ERROR and `held_passes` make that visible, and who can write those attributes is
  the deployment's to decide. By decision (issue #1448 reviews); before it, an account
  provisioned from a binary email was deactivated by the first sweep. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_run_deactivation_sweep`, `_hold_unreadable`, `_held_candidates`, `_previous_hold_passes`, `SWEEP_REASON_EMAIL_UNREADABLE`); `services/auth/app/services/ldap_service.py` (`PresentEmails`, `_paged_user_emails_sync`) \
  Pinned by: `services/auth/tests/test_ldap_attribute_text.py` (`test_an_unreadable_email_holds_back_only_the_account_of_that_username`, `test_an_unreadable_value_beside_a_readable_one_still_holds`, `test_an_entry_with_neither_attribute_readable_holds_every_unproven_one`, `test_a_disabled_proven_deactivation_applies_under_a_narrow_hold`, `test_a_hold_that_lasts_counts_its_passes`, `test_an_unreadable_entry_that_holds_no_one_is_still_recorded`, `test_a_readable_directory_still_deactivates_the_absent`, `test_reactivations_still_apply_when_deactivations_are_suppressed`, `test_an_enumeration_with_every_email_readable_counts_none`); `services/auth/tests/test_ldap_service_live.py` (`test_present_emails_leaves_out_a_binary_value`)
- **IAM-SWEEP-11.** When a pass skips a mapped group because the directory could not be
  read (`directory_unavailable` or `member_resolution_unavailable`, IAM-SYNC-2; a
  referral answer included, IAM-LDAP-17, and a member list not read whole,
  IAM-LDAP-18), the sweep holds back the deactivation of every
  LDAP account that is a member of that group's HERD group. The presence credit the
  group would have given (IAM-SWEEP-4) is missing, and for a member outside
  `LDAP_USER_BASE_DN`, whom the presence enumeration never lists, the pass proved
  nothing; a member inside it whom the enumeration did not list is proven absent. HERD
  stores no DN, so it cannot tell the two apart, and holds every LDAP-source member of
  the HERD group, including one an admin added by hand and one who belongs through
  another mapping to the same HERD group. A deactivation the disabled filter proved
  (IAM-SWEEP-3) is never held, a `dangling_dn` skip holds nothing (the directory
  answered), and reactivations are unaffected. The hold is applied before the breaker
  (IAM-SWEEP-7) counts, so held accounts are not in its count. A pass that holds any
  records one `sweep` record (`group_unread`: `held`, the count held, and
  `held_passes`, the number of consecutive passes, this one included, that held
  something back for this reason; the IAM-SWEEP-10 hold counts its own) and logs one
  ERROR of fixed text with those two counts and no group or account name (action
  `ldap_sync_deactivation_held_group_unread`); the run is `partial` already through the
  skipped group. Residual: while the group stays unread, a member whose directory entry
  is gone stays active, API tokens included; only a member the disabled filter matches
  is deactivated. The hold has no bound, and the signal is the run's `group_unread`
  record and the ERROR. Whether the hold should end after some number of passes is the owner's
  decision. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_reconcile_mapping`, `_ldap_member_ids`, `_hold_unread_groups`, `_previous_hold_passes`, `_run_deactivation_sweep`, `SWEEP_REASON_GROUP_UNREAD`, `execute_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service.py` (`test_an_unread_group_holds_back_its_members_deactivation`, `test_an_unread_group_does_not_hold_a_deactivation_the_disabled_filter_proved`, `test_a_dangling_group_holds_back_nothing`, `test_an_unread_group_holds_only_its_own_members`, `test_the_group_unread_hold_comes_before_the_breaker_counts`, `test_a_group_unread_hold_that_lasts_counts_its_passes`, `test_the_group_unread_count_is_its_own`, `test_a_group_unread_hold_logs_one_error_of_counts_only`); `services/auth/tests/test_ldap_sync.py` (`test_sync_run_whose_group_is_answered_with_a_referral_keeps_its_members`, `test_sync_run_whose_group_range_fails_skips_that_group_and_reconciles_the_next`)

**Out of scope.** Deactivation never deletes an account and never revokes tokens; the
inactive checks of IAM-ACCT-5 do the blocking.

### 8.13 Sync runs, sync-now, and the interval loop

**What it does.** An admin starts a sync on demand and watches its progress; a
deployment can also run sync on a schedule. Only one sync runs at a time, across every
copy of the auth service.

**Surfaces.** User interface `frontend/src/pages/admin/LdapSyncPage.tsx`; routes
`POST /admin/ldap-sync/run`, `GET /admin/ldap-sync/runs`,
`GET /admin/ldap-sync/runs/{id}`, `GET /admin/ldap-sync/status`; background task
`services/auth/app/tasks/ldap_sync_loop.py` (interval `LDAP_SYNC_INTERVAL_SECONDS`).

**Rules.**

- **IAM-SERIAL-1.** A run holds a slot made of an in-process lock and, on Postgres, a
  session advisory lock on the fixed key `herd_ldap_group_sync`; a second run in the same
  process is refused as busy `in_process` and one on another replica as busy `replica`,
  each mapped by sync-now to its own 409. The advisory lock is taken on a connection of
  its own, opened outside auth's pool in AUTOCOMMIT mode
  (`herd_common.advisory_lock.dedicated_connection`), idle outside any transaction while
  the run lasts, and closed when the run ends; it costs one Postgres connection beyond
  the pool, at most one per auth replica, since the in-process lock comes first. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_SyncSlot`, `SyncBusyError`, `_ADVISORY_LOCK_KEY`); `services/auth/app/routers/ldap_sync.py` (`start_sync_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_sync_run_409_while_in_progress_and_lock_released_after`); `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_start_sync_run_direct_in_process_busy_409`, `test_start_sync_run_direct_replica_busy_409`); `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_the_lock_connection_is_a_dedicated_one_on_the_engine_of_the_moment`, `test_a_busy_replica_closes_the_connection_without_an_unlock`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_sync_slot_replica_busy_when_another_connection_holds_the_lock`, `test_sync_slot_acquires_cleanly_once_the_other_replica_releases`, `test_another_replica_stays_out_while_a_run_holds_the_lock`, `test_an_interval_run_completes_on_a_pool_of_one`); `tests/integration/test_ldap_sync_admin.py` (`test_concurrent_sync_now_runs_never_overlap`)
- **IAM-SERIAL-2.** Sync-now is refused 409 outside LDAP mode without taking the slot;
  otherwise it creates the run row, hands the slot, its lock connection still open, to a
  background task, and answers 202 with `run_id` at once. The task owns the slot from its
  first step, which runs before the hand-off returns, so a task cancelled at any point
  releases it; if the task cannot be created, the request releases it. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`start_sync_run`); `services/auth/app/services/ldap_sync_service.py` (`start_background_run`, `_run_in_background`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_sync_run_202_then_run_visible_and_finalized`, `test_sync_run_refused_outside_ldap_mode_without_leaking_lock`); `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_the_connection_stays_open_across_the_hand_off_and_ends_with_the_task`, `test_a_task_cancelled_as_soon_as_it_exists_still_releases_the_slot`, `test_a_task_that_cannot_be_created_leaves_the_slot_to_the_caller`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_a_hand_off_that_fails_releases_the_slot`, `test_a_task_cancelled_before_the_loop_runs_it_again_releases_the_slot`); `tests/integration/test_ldap_sync_admin.py` (`test_concurrent_sync_now_runs_never_overlap`)
- **IAM-SERIAL-3.** The slot never outlives the run: whether the run succeeds, raises, or
  is cancelled at any await from the lock connection's opening to its close, HERD ends its
  side of the connection, and the in-process lock is freed. The connection's Postgres
  session ends with it, and the advisory lock with the session, except after a network loss
  the server has not noticed: it keeps both until it does (IAM-SERIAL-5). The unlock has no
  time bound yet (issue #2248): when it is never answered, the run does not end and the
  in-process lock stays held until the operating system gives the connection up. A failed
  unlock is logged (`ldap_sync_advisory_unlock_failed`), and so is a close that fails
  after a good unlock (`ldap_sync_lock_connection_close_failed`); in both cases the
  connection is invalidated, which ends its session within the same limit, and the run's
  own outcome stands. A cancellation during either is logged the same way and is raised
  again. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_SyncSlot`, `_run_in_background`); `services/common/herd_common/advisory_lock.py` (`dedicated_connection`) \
  Pinned by: `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_a_failed_unlock_is_logged_and_unwinds_the_connection`, `test_a_cancellation_during_the_unlock_is_not_swallowed`, `test_a_failed_close_is_logged_as_the_close_and_not_as_the_unlock`, `test_a_connection_that_cannot_be_opened_frees_the_in_process_lock`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_a_run_that_raises_leaves_no_lock_and_no_session`, `test_a_failed_unlock_ends_the_lock_with_its_session`, `test_a_run_cancelled_at_any_await_leaves_no_lock_and_no_session`, `test_sync_now_cancelled_at_any_await_before_the_hand_off_leaves_nothing`, `test_a_background_run_cancelled_at_any_await_leaves_nothing`)
- **IAM-SERIAL-4.** A run uses one pooled connection at a time, so it completes on the
  smallest pool the settings accept (`DB_POOL_SIZE=1`, `DB_MAX_OVERFLOW=0`): its reap, its
  run row, and its reconcile use their sessions one after another, and sync-now closes
  the request's session, which the role check read the user on, before it starts the run.
  The reconcile keeps that connection from one commit to the next, directory calls
  included, so on a pool of one every other request that needs the database waits for the
  next commit or the end of the run, and answers 500 when that takes longer than the
  pool's timeout of 30 seconds. A second sync-now is one of those requests: its role
  check reads the user before the slot is asked, so its 409 of IAM-SERIAL-1 comes late
  or not at all. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`start_sync_run`); `services/auth/app/services/ldap_sync_service.py` (`run_sync`, `start_background_run`, `_run_in_background`); `services/auth/app/tasks/ldap_sync_loop.py` (`_run_interval_tick`) \
  Pinned by: `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_an_interval_run_completes_on_a_pool_of_one`, `test_sync_now_completes_on_a_pool_of_one`); `services/auth/tests/test_routers_direct_ldap_admin.py` (`test_start_sync_run_direct_accepted`)
- **IAM-SERIAL-5.** A run starts no mapping and no deactivation sweep after its lock
  connection has stopped holding the lock. If that connection is lost mid-run (a Postgres
  restart or failover, a terminated backend, a network drop, an `idle_session_timeout`),
  Postgres releases the lock and a run on another replica can start, so the run asks
  `_SyncSlot.ensure_held` before each mapping, before an enabled sweep, and again right
  before the sweep's flips when there is any, since the directory listing between those
  two can take minutes. The ask is one `session_lock_held` read of `pg_locks` for the lock
  connection's backend, judged as WIRE-LAG-4 judges it: an answer that the lock is not
  held, a read that raises, and a read with no answer within
  `LOCK_HELD_READ_DEADLINE_SECONDS` (5 seconds, a constant, as execution's is) all count
  as lost; a cancellation during the read stays a cancellation (IAM-RUN-5). At the first
  ask that finds the lock lost the run stops: no later mapping, sweep, or flip runs, and
  the row ends `failed`, also over a tripped breaker, with the fixed error `stopped early:
  the run lost its database lock; changes already made are kept, and the next run does
  the rest`. What the run did before stays and stays counted. It is `failed` and no new
  status because, like a cancelled run (IAM-RUN-5), it did not reach its end: `partial`
  is a run that did, and `aborted` is the breaker's. One WARNING is logged (action
  `ldap_sync_run_lock_lost`, with the run id, the step `mapping`, `sweep`, or
  `sweep_writes`, and an exception's class name only). Both the error and the WARNING
  are set before the run's rollback, so they stand when the run's own connection is gone
  too, as after a restart, and that rollback fails; the row is then written on a new
  connection, with the tries and the time IAM-RUN-7 gives that write. The slot is released as after any run (IAM-SERIAL-3), where the unlock on
  a lost connection logs `ldap_sync_advisory_unlock_failed`, and the next run starts
  normally once the lock's old session has ended on the server: after a network loss
  that Postgres has not noticed, it keeps that session and its lock, and until it drops
  them a run on any replica is refused as busy `replica` (IAM-SERIAL-1). The run row's
  own final write is not preceded by an ask: it is that run's record, and it changes no row
  that has been ended (IAM-RUN-7). Without a lock connection (a
  database that is not Postgres) nothing is asked. A lock lost inside a step is noticed
  only at the next ask (section 13, Limits by decision). \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`_SyncSlot`, `SyncLockLost`, `_ensure_lock_held`, `execute_run`, `_run_deactivation_sweep`, `LOCK_HELD_READ_DEADLINE_SECONDS`, `LOCK_LOST_ERROR`); `services/common/herd_common/advisory_lock.py` (`session_lock_held`) \
  Pinned by: `services/auth/tests/test_ldap_sync_slot_lock.py` (`test_a_run_asks_before_each_mapping_before_the_sweep_and_before_its_writes`, `test_a_run_with_the_sweep_off_asks_before_each_mapping_only`, `test_a_sweep_with_nothing_to_write_does_not_ask_a_second_time`, `test_a_run_that_lost_its_lock_stops_before_its_next_write`, `test_a_rollback_that_raises_does_not_hide_why_the_run_stopped`, `test_a_lost_lock_outranks_a_tripped_breaker`, `test_sync_now_stops_the_same_way_and_the_next_run_does_the_rest`, `test_a_slow_read_that_answers_within_the_bound_does_not_stop_the_run`, `test_a_cancellation_during_the_held_read_stays_a_cancellation`, `test_a_run_without_a_lock_connection_asks_nothing`, `test_the_slot_a_run_asks_is_cleared_with_the_in_process_lock`); `services/auth/tests/test_ldap_sync_service_live_pg.py` (`test_a_run_whose_lock_backend_ends_between_two_mappings_stops_there`, `test_an_admin_reads_why_a_run_that_lost_its_lock_stopped`, `test_a_run_that_lost_its_lock_writes_nothing_beside_another_replicas_run`, `test_a_lock_lost_while_the_directory_is_listed_stops_the_sweeps_writes`, `test_a_held_lock_read_slowly_stops_nothing_and_opens_no_transaction`, `test_a_held_read_the_server_does_not_answer_in_time_stops_the_run`, `test_a_run_with_a_mapping_cancelled_at_any_await_leaves_nothing`)
- **IAM-REAP-1.** The stale-run reaper runs at the start of every run, inside the slot,
  on its own session; a busy slot reaps nothing, and a reaper failure is logged and
  never fails the run. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`run_sync`, `start_background_run`, `_reap_stale_running_runs_on_own_session`) \
  Pinned by: `services/auth/tests/test_ldap_sync_stale_run_reaper.py` (`test_run_sync_reaps_inside_the_slot_and_survives_a_reaper_failure`, `test_run_sync_on_a_busy_slot_does_not_reap`, `test_start_background_run_reaps_inside_the_slot_and_survives_a_failure`, `test_start_background_run_on_a_busy_slot_does_not_reap`, `test_own_session_reap_swallows_a_raising_reaper`)
- **IAM-REAP-2.** The stale threshold is `LDAP_SYNC_RUN_STALE_SECONDS` (default 7200),
  raised with a warning to the larger of 60 seconds and twice the effective interval. \
  Enforced in: `services/auth/app/config.py` (`effective_ldap_sync_run_stale_seconds`) \
  Pinned by: `services/auth/tests/test_ldap_sync_stale_run_reaper.py` (`test_effective_stale_seconds_passes_a_value_above_both_floor_terms_through`, `test_effective_stale_seconds_clamps_below_the_absolute_floor_and_warns`, `test_effective_stale_seconds_clamps_a_value_under_twice_the_interval`, `test_reaper_uses_the_clamped_threshold_not_the_raw_setting`)
- **IAM-LOOP-1.** The interval loop starts only when `AUTH_METHOD=ldap` and
  `LDAP_GROUP_SYNC_ENABLED` is true, and is cancelled at shutdown. \
  Enforced in: `services/auth/app/tasks/ldap_sync_loop.py` (`ldap_group_sync_loop_enabled`); `services/auth/app/main.py` (`lifespan`) \
  Pinned by: `services/auth/tests/test_ldap_sync_loop.py` (`test_loop_enabled_requires_both_ldap_method_and_flag`, `test_loop_disabled_when_flag_off_even_in_ldap_mode`, `test_loop_disabled_in_local_mode_even_when_flag_on`); `services/auth/tests/test_main.py` (`test_lifespan_starts_ldap_sync_loop_when_enabled`, `test_lifespan_skips_ldap_sync_loop_when_disabled`)
- **IAM-LOOP-2.** An interval below 60 seconds is raised to 60 with a warning; the
  service still starts. \
  Enforced in: `services/auth/app/config.py` (`effective_ldap_sync_interval_seconds`, `MIN_LDAP_SYNC_INTERVAL_SECONDS`) \
  Pinned by: `services/auth/tests/test_ldap_sync_loop.py` (`test_effective_interval_seconds_clamps_and_warns_below_floor`, `test_effective_interval_seconds_clamps_zero`, `test_effective_interval_seconds_passes_through_at_or_above_floor`)
- **IAM-LOOP-3.** The first tick waits a full interval before syncing; each tick runs a
  run with trigger `interval`. \
  Enforced in: `services/auth/app/tasks/ldap_sync_loop.py` (`ldap_sync_loop`, `_run_interval_tick`) \
  Pinned by: `services/auth/tests/test_ldap_sync_loop.py` (`test_first_tick_sleeps_before_syncing`, `test_tick_invokes_run_sync_with_interval_trigger`)
- **IAM-LOOP-4.** A busy slot is logged as a skipped tick, and any other tick failure is
  logged; the loop never stops on either. \
  Enforced in: `services/auth/app/tasks/ldap_sync_loop.py` (`ldap_sync_loop`, `_run_interval_tick`) \
  Pinned by: `services/auth/tests/test_ldap_sync_loop.py` (`test_sync_busy_error_is_swallowed_as_skip`, `test_tick_exception_is_logged_and_loop_continues`)
- **IAM-LOOP-5.** The loop deletes run rows older than `LDAP_SYNC_RUNS_RETENTION_DAYS`
  (default 90) that are not `running`, on its first tick and then at most once per 24
  hours; a failed prune is retried on the next tick. \
  Enforced in: `services/auth/app/tasks/ldap_sync_loop.py` (`_prune_old_runs`, `ldap_sync_loop`, `_PRUNE_INTERVAL`) \
  Pinned by: `services/auth/tests/test_ldap_sync_loop.py` (`test_prune_old_runs_deletes_only_old_non_running_rows`, `test_first_tick_prunes_because_last_prune_starts_unseeded`, `test_prune_runs_at_most_once_per_24h_across_two_ticks`, `test_failed_prune_retries_next_tick_succeeding_prune_then_rate_limits`)
- **IAM-LOOP-6.** Sync-now never prunes, so a deployment without the loop keeps every
  run row. By decision; see the module docstring of `ldap_sync_loop.py` and ADR 0011,
  Audit. \
  Enforced in: `services/auth/app/services/ldap_sync_service.py` (`start_background_run`) \
  Pinned by: none
- **IAM-LOOP-7.** The status route answers `{auth_method, group_sync_enabled,
  sync_interval_seconds}` in any auth mode, `oidc` included (its `auth_method` type is
  `AuthMethod` in `services/auth/app/config.py`, the one `Settings` uses), with the
  effective interval, not the raw setting. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`get_sync_status`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_status_reports_ldap_mode`, `test_status_reports_local_mode`, `test_status_reports_oidc_mode`, `test_status_reports_the_clamped_interval_not_the_raw_setting`, `test_status_never_409s_under_local_mode`)
- **IAM-LOOP-8.** Runs list newest first (id breaks ties); an unknown run id answers 404. \
  Enforced in: `services/auth/app/routers/ldap_sync.py` (`list_sync_runs`, `get_sync_run`) \
  Pinned by: `services/auth/tests/test_ldap_sync.py` (`test_list_runs_paginates_newest_first`, `test_get_missing_run_is_404`)
- **IAM-LOOP-9.** The admin page disables mapping create and sync-now unless the status
  says LDAP mode, and shows the interval only when the loop is on. \
  Enforced in: `frontend/src/pages/admin/LdapSyncPage.tsx` (`LdapSyncPage`) \
  Pinned by: `frontend/src/test/pages/LdapSyncPage.test.tsx` (`local-auth mode shows the inactive banner and disables create/sync-now`, `single sign-on mode keeps create/sync-now disabled (fail closed)`, `ldap mode with the loop enabled shows the interval and enables actions`, `ldap mode with the loop disabled notes manual-only sync`)
- **IAM-LOOP-10.** The page shows a `running` row older than 30 minutes as `running
  (stale)` and polls the runs list every 2 seconds while any run is running and not
  stale. The 30 minutes is a display hint below the reaper's threshold by decision
  (docstring of `reap_stale_running_runs`). \
  Enforced in: `frontend/src/api/ldapSync.ts` (`STALE_RUNNING_THRESHOLD_MS`, `isRunStale`, `runsRefetchInterval`) \
  Pinned by: `frontend/src/test/api/ldapSync.test.ts` (`is true for a running row older than the staleness threshold`, `is false exactly at the threshold boundary (strict exceeds)`, `polls every 2s while a run is actively running`, `stops polling once the only running row is stale`)
- **IAM-LOOP-11.** The page treats sync-now's two busy 409s as information and every
  other failure, including the mode refusal, as an error. \
  Enforced in: `frontend/src/pages/admin/LdapSyncPage.tsx` (`LdapSyncPage`) \
  Pinned by: `frontend/src/test/pages/LdapSyncPage.test.tsx` (`sync now shows an informational (non-error) toast on the in-process 409 lock detail`, `sync now shows an informational toast on the cross-replica 409 lock detail`, `sync now surfaces the mode-refusal 409 as an error, not informational`)

**Out of scope.** Event-driven sync and SCIM do not exist (ADR 0011, Out of scope).

### 8.14 Resource-level ACL grants

**What it does.** An admin gives a user group view or manage access to one device,
topology, reservation, or secret. Other services ask the acl service whether a user
holds such a grant.

**Surfaces.** User interface `frontend/src/pages/admin/GrantsPage.tsx`; the acl routes
in section 5 (`services/acl/app/routers/grants.py`).

**Rules.**

- **IAM-ACL-1.** A grant names a group, a resource type in {`device`, `topology`,
  `reservation`, `secret`}, a resource id, and a permission in {`view`, `manage`}; any
  other type or permission answers 422. The grant create, the check, the internal
  check, the batch check, the resource list (IAM-ACL-11), and the grant list's type
  filter (IAM-ACL-6) take the values they name through one check each, so they accept
  and refuse the same values the same way: each refused string is one 422 item of type
  `value_error` at the field, whose message is `Value error, resource_type must be one
  of: device, reservation, secret, topology` or `Value error, permission must be one
  of: manage, view`, with two exceptions. A body value that is not a string (a number,
  null, a list, an object) is one item of type `string_type`, `Input should be a valid
  string`. A query value holding a NUL character is one item of type `text_holds_nul`
  (IAM-ACL-11, IAM-ACL-15). The value is compared exactly: a case change or a
  surrounding space is refused. The `resource_grants` table refuses a row
  that lacks any one of those four; `granted_by` may be empty, and `granted_at` is
  filled in by the database. \
  Enforced in: `services/acl/app/schemas/grant.py` (`GrantCreateRequest`, `VALID_RESOURCE_TYPES`, `VALID_PERMISSIONS`, `one_of_resource_types`, `one_of_permissions`, `ResourceType`, `Permission`); `services/acl/app/routers/grants.py` (`list_grants_endpoint`, `get_resources_endpoint`); `services/acl/app/models/grant.py` (`ResourceGrant`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_create_grant_invalid_resource_type`, `test_create_grant_invalid_permission`); `services/acl/tests/test_permission_and_type_values.py` (`test_the_accepted_values_are_the_two_sets`, `test_grant_create_stores_each_accepted_value`, `test_each_route_refuses_a_permission_outside_the_set`, `test_each_route_refuses_a_resource_type_outside_the_set`, `test_each_route_refuses_both_values_with_one_item_each`, `test_each_body_route_refuses_a_value_that_is_not_a_string`, `test_each_query_route_refuses_a_nul_as_text_holds_nul_alone`, `test_every_permission_and_type_parameter_takes_the_one_check`, `test_the_walk_reports_each_shape_without_the_check`, `test_the_walk_passes_each_shape_with_the_check`, `test_an_exemption_holds_only_for_its_exact_place_and_a_stale_one_fails`); `services/acl/tests/test_grant_columns.py` (`test_a_grant_without_one_required_column_is_refused`, `test_a_grant_without_granted_by_is_stored_with_its_time`)
- **IAM-ACL-2.** A grant is unique on group, type, resource, and permission (409 `This
  grant already exists`); the same resource with the other permission is a separate
  grant. \
  Enforced in: `services/acl/app/models/grant.py` (`ResourceGrant`); `services/acl/app/routers/grants.py` (`create_grant_endpoint`) \
  Pinned by: `services/acl/tests/test_grants_errors.py` (`test_create_duplicate_grant_returns_409_with_detail`, `test_create_grant_same_resource_different_permission_is_not_conflict`)
- **IAM-ACL-3.** Neither the group nor the resource is checked for existence; a grant
  for an unknown id is stored. \
  Enforced in: `services/acl/app/services/grant_service.py` (`create_grant`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_grant_for_nonexistent_group`)
- **IAM-ACL-4.** Creating, listing, reading, and deleting grants need an `admin` or
  `superadmin` role claim (403 otherwise, 401 without a valid token). \
  Enforced in: `services/acl/app/routers/grants.py` (`require_admin`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_create_grant_user_forbidden`, `test_create_grant_unauthenticated`, `test_list_grants_user_forbidden`, `test_delete_grant_user_forbidden`)
- **IAM-ACL-5.** `granted_by` is the caller's `sub`. \
  Enforced in: `services/acl/app/routers/grants.py` (`create_grant_endpoint`) \
  Pinned by: `services/acl/tests/test_grants_handlers_direct.py` (`test_create_grant_endpoint_returns_grant_with_granted_by`)
- **IAM-ACL-6.** The list filters by any of `group_id`, `resource_type`, `resource_id`
  and is ordered oldest first; grants made at the same instant are ordered by id
  ascending, so `skip` and `limit` pages never overlap or skip (issue #1589). `skip`
  defaults to 0 and must be at least 0; `limit` defaults to 50 and must be from 1 to
  500; a value outside answers 422. A `resource_type` filter outside the set of
  IAM-ACL-1 answers 422 with the check's message, one `value_error` item at
  `["query", "resource_type"]`, before any query; before issue #1852 it answered 200
  with an empty list. Without the filter the list holds every type. \
  Enforced in: `services/acl/app/services/grant_service.py` (`list_grants`); `services/acl/app/routers/grants.py` (`list_grants_endpoint`); `services/acl/app/schemas/grant.py` (`one_of_resource_types`) \
  Pinned by: `services/acl/tests/test_permission_and_type_values.py` (`test_grant_list_filters_by_each_accepted_type`, `test_grant_list_without_a_type_filter_lists_every_type`, `test_each_route_refuses_a_resource_type_outside_the_set`); `tests/integration/test_acl_flow.py` (`test_grant_list_filter_refuses_a_type_the_check_refuses`); `services/acl/tests/test_grants.py` (`test_list_grants_filter_group_id`, `test_list_grants_filter_resource_type`, `test_list_grants_filter_resource_id`, `test_list_grants_filter_combined`); `services/acl/tests/test_grant_service_unit.py` (`test_list_grants_orders_by_granted_at_ascending`, `test_list_grants_defaults_to_the_first_page_of_50`); `services/acl/tests/test_grants.py` (`test_list_grants_breaks_granted_at_ties_by_id`); `services/acl/tests/test_grant_query_predicates.py` (`test_list_grants_filter_leaves_out_a_row_one_column_away`); `services/acl/tests/test_grants_route_contract.py` (`test_list_grants_route_defaults_to_skip_0_and_limit_50`, `test_list_grants_route_accepts_each_bound`, `test_list_grants_route_refuses_one_past_each_bound`)
- **IAM-ACL-7.** A check is allowed when any of the user's groups holds a grant on that
  exact type and resource with the requested permission; a `view` check also accepts
  `manage`, a `manage` check does not accept `view`. The answer lists the matching
  grants. \
  Enforced in: `services/acl/app/services/grant_service.py` (`check_permission`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_check_allowed`, `test_check_denied_no_grant`, `test_check_denied_wrong_permission`, `test_check_manage_implies_view`, `test_check_denied_wrong_group`); `services/acl/tests/test_grant_service_unit.py` (`test_check_permission_manage_request_does_not_match_view_grant`); `services/acl/tests/test_grant_query_predicates.py` (`test_check_permission_refuses_a_row_one_column_away`, `test_check_permission_returns_only_the_matching_row`, `test_check_routes_refuse_a_row_one_column_away`, `test_check_routes_answer_only_the_matching_row`)
- **IAM-ACL-8.** A caller whose role claim is not admin or superadmin may ask only about
  their own `sub` (403 `Cannot query permissions for another user`), on the check, the
  batch check, and the resource list. \
  Enforced in: `services/acl/app/routers/grants.py` (`_authorize_subject`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_check_rejects_other_user`, `test_check_batch_rejects_other_user`, `test_resources_rejects_other_user`, `test_check_allows_self`, `test_check_admin_may_query_other_user`)
- **IAM-ACL-9.** The user's groups come from auth's `GET /groups/user/{user_id}` with the
  caller's own token. A 401 from auth (the caller's account is inactive or gone, or its
  token refused) counts as no groups. When auth did not answer (a transport error, any
  other status than 200, or a 200 whose body cannot be used), the
  check, the batch check, and the resource list answer 503 `Could not read the user's
  groups, so the permission was not checked. Retry the request.`, never "not allowed" and
  never a yes (issue #2254); before, they answered as for a user in no group. A body is
  usable only when it is a JSON list of objects each with a UUID `id` in the canonical
  spelling: one that is not JSON, is nested too deep, is of another type, or holds one
  group without such an id (a number, null) leaves the groups not known, and is logged by
  the reader's fixed reason, never its text (issue #2256). Every
  caller in HERD reads a status other than 200 as no grant (IAM-HELPER-1, and secrets'
  read of the resource list), so what those callers allow did not change. \
  Enforced in: `services/acl/app/services/auth_client.py` (`fetch_user_groups`, `_read_groups`, `GroupsUnavailable`, `groups_unavailable`, `GROUPS_UNAVAILABLE_DETAIL`); `services/acl/app/routers/grants.py` (`_groups_of`); `services/acl/app/services/grant_service.py` (`check_permission`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/acl/tests/test_auth_client.py` (`test_an_account_auth_refuses_has_no_groups`, `test_any_other_status_is_not_an_answer`, `test_a_transport_failure_is_not_an_answer`, `test_a_body_that_cannot_be_read_is_not_an_answer`); `services/acl/tests/test_auth_answers_that_cannot_be_used.py` (`test_a_body_that_cannot_be_used_is_not_known`, `test_every_route_answers_503_on_such_a_body`, `test_the_same_grant_is_answered_from_a_usable_body`); `services/acl/tests/test_internal.py` (`test_a_route_that_cannot_read_the_groups_answers_503`, `test_an_account_auth_refuses_is_a_real_no`, `test_the_groups_auth_names_decide`); `services/acl/tests/test_grants.py` (`test_check_fetch_user_groups_returns_empty_allows_false`)
- **IAM-ACL-10.** A batch check takes at most 500 resource ids and answers a result for
  every id, keyed by its string form; each id is allowed exactly when a check of that id
  would be (IAM-ACL-7), and it reads the grants of the asked-for ids only. \
  Enforced in: `services/acl/app/schemas/grant.py` (`BatchCheckRequest`); `services/acl/app/services/grant_service.py` (`batch_check`) \
  Pinned by: `services/acl/tests/test_schema_bounds.py` (`test_batch_check_resource_ids_over_cap_rejected`); `services/acl/tests/test_grant_service_unit.py` (`test_batch_check_no_groups_returns_all_false_keyed_by_str`, `test_batch_check_preserves_input_ordering`); `services/acl/tests/test_grant_query_predicates.py` (`test_batch_check_refuses_a_row_one_column_away`, `test_batch_check_admits_only_through_the_matching_row`, `test_batch_check_query_reads_only_the_asked_for_resources`, `test_batch_route_refuses_a_row_one_column_away`)
- **IAM-ACL-11.** The resource list answers the resources of the asked-for type on which
  any of the user's groups holds the asked-for permission (a `view` list also counts
  `manage`; a `manage` list counts only `manage`), each resource id at most once. A
  `resource_type` or `permission` query value outside the sets of IAM-ACL-1 answers 422
  with the check's message, one item at `["query", "<name>"]` for each refused value,
  the type first, before any group lookup or query; before issue #1852 the list took
  both as free text and answered 200 with an empty list. A value holding a NUL
  character is refused as IAM-ACL-15 says instead. \
  Enforced in: `services/acl/app/services/grant_service.py` (`get_accessible_resources`); `services/acl/app/routers/grants.py` (`get_resources_endpoint`); `services/acl/app/schemas/grant.py` (`one_of_resource_types`, `one_of_permissions`) \
  Pinned by: `services/acl/tests/test_grant_service_unit.py` (`test_get_accessible_resources_deduplicates`); `services/acl/tests/test_grant_query_predicates.py` (`test_accessible_resources_leave_out_a_row_one_column_away`, `test_accessible_resources_count_a_manage_grant_for_view_and_manage_only`, `test_resources_route_leaves_out_a_row_one_column_away`, `test_resources_route_counts_a_manage_grant_for_view_and_manage_only`); `services/acl/tests/test_permission_and_type_values.py` (`test_each_route_answers_each_accepted_value_through_its_grant`, `test_each_route_refuses_a_permission_outside_the_set`, `test_each_route_refuses_a_resource_type_outside_the_set`, `test_each_route_refuses_both_values_with_one_item_each`); `tests/integration/test_acl_flow.py` (`test_resource_list_refuses_a_value_the_check_refuses`)
- **IAM-ACL-12.** The internal check evaluates the same way but resolves groups through
  auth's internal groups route, which answers 404 for an unknown or inactive account:
  no groups, so `allowed` is false. When auth did not answer, a body IAM-ACL-9 cannot use
  included, or no internal token is configured, it answers a 503 (IAM-ACL-9's, or IAM-INTERNAL-2's), so its caller,
  inventory's apply scheduler, can tell "not authorized" from "not known" (issue #2254;
  CFG-AUTH-7 in [device-configuration.md](device-configuration.md)). \
  Enforced in: `services/acl/app/routers/internal.py` (`check_permission_internal`); `services/acl/app/services/auth_client.py` (`fetch_user_groups_internal`, `_read_groups`); `services/common/herd_common/internal_client.py` (`call_service`, `internal_client_lifespan`) \
  Pinned by: `services/acl/tests/test_internal.py` (`test_internal_check_allowed`, `test_internal_check_denied_no_grant`, `test_a_route_that_cannot_read_the_groups_answers_503`, `test_an_account_auth_refuses_is_a_real_no`, `test_the_groups_auth_names_decide`, `test_internal_check_503_when_token_not_configured`); `services/acl/tests/test_grant_query_predicates.py` (`test_check_routes_refuse_a_row_one_column_away`, `test_check_routes_answer_only_the_matching_row`); `services/acl/tests/test_auth_client.py` (`test_an_account_auth_refuses_has_no_groups`, `test_any_other_status_is_not_an_answer`, `test_a_transport_failure_is_not_an_answer`, `test_a_body_that_cannot_be_read_is_not_an_answer`, `test_fetch_user_groups_internal_without_a_token_asks_nobody`); `services/acl/tests/test_auth_answers_that_cannot_be_used.py` (`test_a_body_that_cannot_be_used_is_not_known`, `test_every_route_answers_503_on_such_a_body`); `tests/integration/test_config_apply_flow.py` (`test_a_scheduled_apply_follows_its_creators_grant_at_the_due_time`)
- **IAM-ACL-13.** Deleting a grant takes effect on the next check. \
  Enforced in: `services/acl/app/services/grant_service.py` (`delete_grant`) \
  Pinned by: `services/acl/tests/test_grants.py` (`test_delete_grant_then_check_denied`); `tests/integration/test_acl_flow.py` (`test_delete_grant_denies_access`)
- **IAM-ACL-14.** The Grants page refuses to send a grant without a group or with a
  resource id that is not a UUID. \
  Enforced in: `frontend/src/pages/admin/GrantsPage.tsx` (`GrantsPage`) \
  Pinned by: `frontend/src/test/pages/GrantsPage.test.tsx` (`blocks create and shows a validation toast when no group is selected`, `blocks create and shows a validation toast when resource id is not a uuid`)
- **IAM-ACL-15.** A `resource_type` filter of `GET /grants`, or a `resource_type` or
  `permission` of `GET /resources`, holding a NUL character answers 422 with one item
  of type `text_holds_nul` at `["query", "<name>"]` and the message `Value holds a NUL
  character, which no database column takes`, before any query: each is compared with
  a text column, which PostgreSQL refuses a NUL in (SQLSTATE 22021), so before issue
  #1764 each answered 500. The bodies' `resource_type` and `permission` are held to
  fixed sets and need no such rule. \
  Enforced in: `services/acl/app/routers/grants.py` (`list_grants_endpoint`, `get_resources_endpoint`); `services/common/herd_common/column_text.py` (`ColumnText`) \
  Pinned by: `services/acl/tests/test_request_text_nul.py` (`test_every_request_string_is_classified_and_column_bound_text_refuses_a_nul`, `test_a_filter_holding_a_nul_is_a_422_naming_it`); `services/acl/tests/test_permission_and_type_values.py` (`test_each_query_route_refuses_a_nul_as_text_holds_nul_alone`)
- **IAM-ACL-16.** The Grants page names each grant's user group (`Loading name`, `Unknown
  group`, `Deleted group`, as IAM-MAP-8) and, under Resource, what the grant is about,
  with the resource's id on a line under the name (issue #2152): a device by its name, a
  topology by its name, a reservation by its purpose and owner, either one alone when the
  other is blank, and a secret by its name. Each name is read with the admin's own token
  through a route they may already call, at most one request per resource type for a page
  of grants (50) and none for a type the page does not show: `POST
  /inventory/devices/batch` (INV-BATCH-4), the topology list's `id` filter (TOPO-LIST-7),
  the admin reservation list's `id` filter (RES-LIST-16), and the secrets list, which
  answers names and never a value (OPS-SECRET-5). Where no name can be had words stand:
  `Loading name` (`Loading` for a topology) while the read is out; `Unknown device`, `Name
  not available`, `Unknown reservation`, or `Unknown secret` when it failed, one type's
  failure leaving the others named; `Unknown device`, `Deleted topology`, `Unknown
  reservation`, or `Deleted secret <first 8>` for a resource that does not exist; `Unnamed
  reservation` for one with neither purpose nor owner. The id is never the name. \
  Enforced in: `frontend/src/pages/admin/GrantsPage.tsx` (`GrantsPage`); `frontend/src/hooks/useGrantResourceNames.ts` (`useGrantResourceNames`); `frontend/src/api/reservations.ts` (`fetchAdminReservationNames`, `useAdminReservationNames`); `frontend/src/api/secrets.ts` (`useSecrets`); `frontend/src/lib/nameLabels.ts` (`adminReservationLabel`, `topologyLabel`, `secretLabel`, `groupLabel`) \
  Pinned by: `frontend/src/test/pages/GrantsPage.test.tsx` (`names each resource by its type, and keeps the id under the name`, `shows words %s, never the id as the name`, `sends one read per type for a full page of grants, none for a type it does not show, and no other`, `fails the reservations read on an answer it did not ask for or cannot read, never a name`); `frontend/src/test/lib/nameLabels.test.ts` (`a reservation by purpose and owner`); `tests/e2e/test_acl_grants_playwright.py` (`test_the_grants_page_names_each_resource_and_says_words_for_a_deleted_one`)

**Out of scope.** What each resource's owning service does with a grant is in that
service's area; secrets are in `operations-and-observability.md`.

### 8.15 Service-to-service authentication and shared checks

**What it does.** Services call each other with a shared secret when no user is acting,
and share one implementation of the "has a manage grant or owns an active reservation"
check.

**Surfaces.** `services/common/herd_common/internal_auth.py`,
`services/common/herd_common/acl.py`, and each service's internal routes (section 7).

**Rules.**

- **IAM-INTERNAL-1.** The internal token is compared in constant time, as the UTF-8
  bytes of both sides, and an empty presented or configured value never matches. A
  presented value of any content is a match or a mismatch, never an error: one holding
  a non-ASCII character (a header byte past ASCII arrives as one) is compared like any
  other, and a value with no UTF-8 encoding (a lone surrogate) on either side never
  matches. Before issue #1650's fix a non-ASCII presented value raised `TypeError`, so
  the route answered 500 where every other wrong token answers 403. \
  Enforced in: `services/common/herd_common/internal_auth.py` (`internal_token_matches`) \
  Pinned by: `services/common/tests/test_internal_auth.py` (`test_correct_token_matches`, `test_wrong_token_does_not_match`, `test_empty_configured_token_refuses_even_with_empty_header`, `test_empty_provided_header_refuses`, `test_uses_constant_time_comparison`, `test_prefix_match_does_not_short_circuit_match`, `test_a_non_ascii_header_is_a_mismatch_not_an_error`, `test_a_non_ascii_configured_token_matches_the_same_text`, `test_a_non_ascii_configured_token_refuses_other_text`, `test_a_lone_surrogate_on_either_side_never_matches_and_never_raises`); `services/secrets/tests/test_managed_secrets.py` (`test_an_internal_token_holding_a_non_ascii_byte_is_403`)
- **IAM-INTERNAL-2.** On auth's and acl's internal routes, an unset `INTERNAL_API_TOKEN`
  answers 503 `Internal API token not configured`, a wrong token 403 `Invalid internal
  token`, and a missing header 422. \
  Enforced in: `services/auth/app/routers/internal.py` (`_require_internal_token`); `services/acl/app/routers/internal.py` (`_require_internal_token`) \
  Pinned by: `services/auth/tests/test_internal.py` (`test_internal_admins_503_when_token_not_configured`, `test_internal_admins_requires_valid_token`, `test_internal_admins_rejects_correct_prefix_token`, `test_internal_admins_requires_token_header`); `services/acl/tests/test_internal.py` (`test_internal_check_503_when_token_not_configured`, `test_internal_check_requires_valid_token`, `test_internal_check_requires_token_header`)
- **IAM-INTERNAL-3.** `GET /internal/admins` lists the ids of active admin and
  superadmin accounts only. \
  Enforced in: `services/auth/app/routers/internal.py` (`list_admin_user_ids`) \
  Pinned by: `services/auth/tests/test_internal.py` (`test_internal_admins_returns_admin_and_superadmin`, `test_internal_admins_excludes_inactive_users`)
- **IAM-INTERNAL-4.** The contact route answers any existing account, active or not, and
  404 for an unknown id; the caller decides whether to send. Its `email` is the
  account's `contact_email` when one is set and the login email otherwise (issue
  #1252), with the response shape unchanged, so notifications addresses email there
  with no change of its own. A changed address reaches notifications within its contact
  cache TTL (`PREFERENCES_CACHE_TTL_SECONDS`, 30 s by default); nothing invalidates the
  cache on a profile write. The contact-email answer is pinned by the two
  `contact_email` tests in `test_internal.py` and the integration test; the
  notifications test cited here stubs auth's answer and proves only the other half, that
  the email dispatcher addresses SMTP to whatever `email` the route returns. \
  Enforced in: `services/auth/app/routers/internal.py` (`get_user_contact`); `services/notifications/app/services/contact_client.py` (`ContactClient`) \
  Pinned by: `services/auth/tests/test_internal.py` (`test_internal_user_contact_returns_email_and_username`, `test_internal_user_contact_404_for_unknown_user`, `test_internal_user_contact_returns_contact_email_when_set`, `test_internal_user_contact_returns_login_email_when_contact_email_is_null`); `tests/integration/test_user_profile_flow.py` (`test_contact_route_answers_contact_email_then_the_login_email`); `services/notifications/tests/test_email_dispatcher.py` (`test_email_is_addressed_to_the_contact_email_auth_reports`)
- **IAM-INTERNAL-5.** The internal groups route answers the same shape as
  `GET /groups/user/{user_id}`, and 404 for an unknown or inactive account. \
  Enforced in: `services/auth/app/routers/internal.py` (`get_user_groups_internal`) \
  Pinned by: `services/auth/tests/test_internal.py` (`test_internal_user_groups_returns_same_shape_as_groups_user_endpoint`, `test_internal_user_groups_404_for_unknown_user`, `test_internal_user_groups_404_for_inactive_user`)
- **IAM-HELPER-1.** `user_has_grant` asks acl `POST /check` with the caller's forwarded
  token and answers false on a transport error, a non-200 answer, or a body without a
  JSON boolean `allowed` (fails closed; CFG-AUTH-4 in
  [device-configuration.md](device-configuration.md)). \
  Enforced in: `services/common/herd_common/acl.py` (`user_has_grant`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_acl_service_unreachable_still_tries_reservations`, `test_acl_5xx_falls_through_to_reservations`, `test_malformed_acl_response_falls_through_to_reservations`, `test_a_person_s_request_reads_an_unanswered_question_as_no`, `test_a_json_boolean_is_the_answer`, `test_any_other_answer_is_never_a_yes_and_is_logged_by_its_reason`)
- **IAM-HELPER-2.** The manage check is true when the user holds an explicit device
  `manage` grant (asked only when a bearer token is present) or owns an `ACTIVE`
  reservation containing the device now (asked with the internal token); the
  reservation-owner pass is by decision ([ROLES.md](../ROLES.md), the reservation-owner
  free pass). \
  Enforced in: `services/common/herd_common/acl.py` (`user_has_manage_or_owns_active_reservation`, `_owns_active_reservation`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_explicit_grant_returns_true`, `test_no_explicit_grant_falls_through_to_reservation_check`, `test_no_grant_no_reservation_returns_false`, `test_no_bearer_token_skips_acl_check_and_tries_reservations`)
- **IAM-HELPER-3.** In the manage check of IAM-HELPER-2 the reservation leg counts as
  false, without calling, when no internal token is configured, and on a transport error,
  a non-200 answer, or an unreadable body. \
  Enforced in: `services/common/herd_common/acl.py` (`_owns_active_reservation`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_no_internal_token_skips_reservation_lookup`, `test_reservations_service_unreachable_returns_false`, `test_reservations_non_200_returns_false`, `test_malformed_reservation_response_returns_false`)
- **IAM-HELPER-4.** The no-user variant, for a background job that can ask again, first
  asks auth whether the account is active, by the internal groups route
  (IAM-INTERNAL-5): a 404 is false, and without a usable answer it raises
  `AuthorityNotKnown`; in both cases nobody else is asked. For an active account it asks acl
  `POST /internal/check`, then the reservation leg. A yes from either is true, a no from
  both is false, and anything else raises `AuthorityNotKnown`, so a failure is neither a
  yes nor a no (issue #2254; CFG-AUTH-7). Every call carries the internal token. \
  Enforced in: `services/common/herd_common/acl.py` (`user_has_manage_or_owns_active_reservation_internal`, `_account_is_active`, `_explicit_acl_manage_internal`, `_owns_active_reservation`, `AuthorityNotKnown`) \
  Pinned by: `services/common/tests/test_acl.py` (`test_the_internal_check_is_yes_no_or_not_known`, `test_the_internal_check_is_yes_only_for_an_active_account`, `test_the_internal_check_without_a_token_is_not_known_and_calls_nobody`)

**Out of scope.** Each other service's internal routes and their callers are in that
service's area. What reservations answers at `GET /internal/active` is
`reservations.md` (RES-INTERNAL-3).

### 8.16 First-startup superadmin

**What it does.** The very first account with full control is created from three
settings when the auth service starts.

**Surfaces.** Startup hook `services/auth/app/main.py`; settings `SUPERADMIN_EMAIL`,
`SUPERADMIN_USERNAME`, `SUPERADMIN_PASSWORD`.

**Rules.**

- **IAM-BOOT-1.** At startup, when all three settings are non-empty and no superadmin
  account exists, a local, active superadmin account is created from them (and joins
  "Not Grouped" like any new account), unless IAM-BOOT-2, IAM-BOOT-3, or IAM-BOOT-7
  refuses it; otherwise nothing happens. When the insert itself loses to a unique
  value (the username, which is not checked beforehand, held by an account under
  another email; or a row another auth instance inserted after the existence check),
  the seed rolls back, creates nothing, and logs exactly one WARNING, `The superadmin
  account was not created: <reason>. If another auth instance created it at the same
  moment, nothing needs doing; otherwise set a value no account holds and recreate
  auth.`, with action `superadmin_seed_conflict` and a fixed `reason` read from the
  rows present after the rollback (id-only reads), never from the error: `email_taken`
  (`SUPERADMIN_EMAIL is already held by an account`, the email in either form
  IAM-BOOT-2 looks up), else `username_taken` (`SUPERADMIN_USERNAME is already held by
  an account`), else `other` (`a value it needs is already held by an account`). No
  value and no driver or exception text is logged, and startup continues. \
  Enforced in: `services/auth/app/main.py` (`_seed_superadmin`, `lifespan`, `SEED_CONFLICT_LOG`, `SEED_CONFLICT_TEXT`, `_seed_conflict_code`); `services/auth/app/services/auth_service.py` (`username_registered`) \
  Pinned by: `services/auth/tests/test_main.py` (`test_seed_superadmin_creates_new_superadmin`, `test_seed_superadmin_skips_when_env_vars_empty`, `test_seed_superadmin_skips_partial_env_vars`, `test_seed_superadmin_skips_when_already_exists`, `test_lifespan_runs_seeding`); `services/auth/tests/test_seed_superadmin_email.py` (`test_the_conflict_log_text_is_pinned`, `test_a_username_held_under_another_email_is_one_warning_not_a_crash`, `test_an_insert_that_loses_a_race_is_one_warning_not_a_crash`, `test_a_loss_on_no_known_value_is_the_generic_warning`, `test_the_seed_rolls_back_a_lost_insert_itself`)
- **IAM-BOOT-2.** When `SUPERADMIN_EMAIL` already belongs to an account, no superadmin is
  created and a warning is logged. The check runs after IAM-BOOT-7 has accepted the
  value and looks for an account holding exactly either the trimmed value as
  configured or the address IAM-BOOT-7 stores (registration's form, or the fallback's
  for a reserved or dotless domain), the same exact
  comparison as registration's pre-check (IAM-REG-3): so a value that differs from an
  account's email only by that normalization (a fullwidth domain letter, an upper-case
  domain, a display name) finds that account, never a second one or a unique-constraint
  failure, and an account holding the configured spelling exactly is found as before
  the rule. The part before the `@` is compared exactly, as registration compares it,
  on the fallback path too. \
  Enforced in: `services/auth/app/main.py` (`_seed_superadmin`); `services/auth/app/services/auth_service.py` (`email_registered`) \
  Pinned by: `services/auth/tests/test_main.py` (`test_seed_superadmin_skips_when_email_already_registered`); `services/auth/tests/test_seed_superadmin_email.py` (`test_a_value_that_normalizes_to_an_existing_email_finds_that_account`, `test_an_account_holding_the_value_as_configured_is_still_found`, `test_accounts_holding_both_forms_are_one_warning_not_a_crash`, `test_the_part_before_the_at_compares_exactly_as_registration_does`); `services/auth/tests/test_seed_superadmin_email_fallback.py` (`test_a_regular_account_holding_the_stored_form_is_found`, `test_the_part_before_the_at_compares_exactly_on_the_fallback_path`)
- **IAM-BOOT-3.** The three values are trimmed of leading and trailing white space as
  Python's `str.strip()` defines it, the password included, so the account's password
  is the trimmed value and the untrimmed one is a wrong password at login. The trimmed
  password is held to the registration password rules (issue #1450): it is judged by
  the constraints and field validators of `RegisterRequest`'s password field
  (IAM-REG-2), run through that model's validator on that one field, so 8 to 72
  characters, counted as characters and not UTF-8 bytes, and one hashing accepts (no
  NUL character, encodable as UTF-8, IAM-HASH-3). A model-level validator would not be
  run; `RegisterRequest` has none, and a test fails if one is added. So every value the
  seed accepts is a password `POST /login` takes in local mode and at the break-glass
  login (IAM-LOGIN-6). The check runs only while no superadmin exists, after the
  existence checks of IAM-BOOT-1 and IAM-BOOT-2: with a superadmin present, or the email
  taken, the value is never judged and nothing is logged about it. When IAM-BOOT-7 has
  refused the email, IAM-BOOT-2's check does not run and the password is still judged,
  so one boot shows both refusals. A value that breaks
  a rule creates no account and logs exactly one ERROR, `SUPERADMIN_PASSWORD breaks a
  registration password rule: <rule>. The superadmin account was not created; set a
  value that registration accepts and recreate auth.`, where `<rule>` is a fixed text,
  looked up by the code the judge answers, that never holds the value: `Password must
  be at least 8 characters`, `Password must be at most 72 characters`, `Password must
  not contain a NUL character`, or `Password must be encodable as UTF-8`; the fallback
  `Password must be one registration accepts` appears only if the password field gains
  a rule this list does not know. Startup continues, as it does when a value is
  missing. Recreate, not restart: the container keeps the environment it was created
  with. \
  Enforced in: `services/auth/app/main.py` (`_seed_superadmin`, `SEED_VALUE_REFUSED_LOG`, `SEED_REFUSED_RULE_TEXT`); `services/auth/app/schemas/auth.py` (`registration_refusal_code`, `REGISTRATION_REFUSAL_CODES`) \
  Pinned by: `services/auth/tests/test_main.py` (`test_the_refusal_log_text_is_pinned`, `test_every_refusal_code_has_its_registration_text`, `test_seed_superadmin_refuses_a_value_registration_refuses`, `test_seed_superadmin_creates_at_every_accepted_bound`, `test_an_existing_superadmin_is_untouched_and_a_refused_value_logs_nothing`, `test_a_taken_email_skips_the_seed_before_the_value_is_judged`, `test_the_seed_judge_is_registration`, `test_registration_has_no_model_level_validator`); `services/auth/tests/test_seed_superadmin_login.py` (`test_a_seeded_value_signs_in_at_local_login`, `test_a_seeded_value_signs_in_at_the_break_glass_login`, `test_the_untrimmed_value_is_not_the_password`)
- **IAM-BOOT-4.** At startup the "Not Grouped" group is created when no group of that
  name exists, tolerating a concurrent creator. \
  Enforced in: `services/auth/app/main.py` (`_seed_not_grouped`) \
  Pinned by: `services/auth/tests/test_main.py` (`test_seed_not_grouped_creates_default_group`, `test_seed_not_grouped_skips_when_exists`, `test_seed_not_grouped_handles_integrity_error`)
- **IAM-BOOT-5.** The seed runs in LDAP mode too; the account it creates is local and so
  cannot log in while `AUTH_METHOD=ldap` (IAM-LDAP-1). By decision; see the bootstrap
  note in [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md). \
  Enforced in: `services/auth/app/main.py` (`_seed_superadmin`) \
  Pinned by: none
- **IAM-BOOT-6.** The startup seeds' existence checks (a superadmin exists, the
  configured email is registered, "Not Grouped" exists) select the id column only, so on
  a schema stamped at the previous release, before `make migrate` runs, a column a later
  release added to `users` or `user_groups` is never named and auth still boots
  (issue #1261). \
  Enforced in: `services/auth/app/services/auth_service.py` (`superadmin_exists`, `email_registered`); `services/auth/app/services/group_service.py` (`group_name_exists`); `services/auth/app/main.py` (`_seed_superadmin`, `_seed_not_grouped`) \
  Pinned by: `services/auth/tests/test_startup_seed_schema.py` (`test_superadmin_existence_check_selects_the_id_only`, `test_startup_seeds_on_an_existing_stack_select_ids_only`, `test_seed_email_check_selects_the_id_only`, `test_seed_email_check_of_both_forms_is_one_id_only_select`, `test_seed_completes_on_a_users_table_without_the_profile_columns`, `test_seed_email_check_completes_on_a_users_table_without_the_profile_columns`)
- **IAM-BOOT-7.** The trimmed `SUPERADMIN_EMAIL` is held to registration's email rule
  (issue #1400, owner decision 2026-11-29), with one narrow fallback (owner option C,
  the same day), so the seed creates an account only with an email `POST /register`
  would accept or one of the fallback's shape. It is judged by `RegisterRequest`'s own
  email field, run through that model's validator on that one field
  (`registration_email_verdict`, called by `superadmin_seed_email_verdict`): `EmailStr`
  normalizes the value first (a "Name <address>" form reduced to the address, the domain
  lower-cased and IDNA-processed, so a punycode `xn--` domain is decoded to Unicode and
  a fullwidth letter or fullwidth or ideographic full stop is mapped to ASCII, the part
  before the `@` NFC-normalized and a role mailbox name such as `Postmaster`
  lower-cased), and then `email_is_ascii` judges the normalized address, as in
  IAM-REG-2. An accepted value is stored in that normalized form, the form registration
  would store. The fallback: a value the field refuses as `not_an_email` is accepted
  after all exactly when it is ASCII (`email_is_ascii` on the value as configured), holds
  no white space and exactly one `@`, the part before the `@` is one the same field
  accepts with `example.com` after it (`SEED_STAND_IN_DOMAIN`; so that part is at most
  242 characters, and a quoted or empty part, a leading, trailing, or doubled dot, or a
  character outside ASCII is refused even where registration would fold it to ASCII),
  the domain is made of ASCII host-name labels and is a special-use name or has no
  full stop, and the address stored is at most 254 characters (email-validator's
  `EMAIL_MAX_LENGTH`, registration's bound). The label rule: labels separated by single
  full stops (no empty label, no leading or trailing dot); each label 1 to 63
  characters of ASCII letters, digits, and hyphens, neither starting nor ending with a
  hyphen, and not with hyphens in both its third and fourth places, so a punycode
  `xn--` label is refused; the domain's last character an ASCII letter
  (email-validator's own top-level rule, `DOMAIN_NAME_REGEX`, which registration applies
  too, so the fallback covers only a value registration refuses for being reserved or
  dotless alone: `admin@server01` and `admin@a1` stay refused, `admin@h` and
  `admin@herd` are accepted). Special-use means the domain,
  in lower case, is one of email-validator's `SPECIAL_USE_DOMAIN_NAMES` (`arpa`,
  `invalid`, `local`, `localhost`, `onion`, `test`) or ends with a full stop and one of
  them, so `admin@corp.local`, `admin@lab.test`, and `admin@localhost` are accepted.
  The fallback stores the part before the `@` as the field produced it beside
  `example.com` (unchanged but for a role mailbox name, lower-cased as registration
  does) and the domain in lower case, so `Admin@CORP.Local` is stored as
  `Admin@corp.local`, and a later boot with the same value computes the same address.
  Every value the fallback accepts is one OIDC first login accepts too
  (`_first_login_refusal`); an IP literal, a dotted IPv4 address, a display name, or
  an internationalized domain in either form stays refused. When the stored form
  differs from the configured value the seed logs one WARNING, `SUPERADMIN_EMAIL was
  stored as registration stores it, which differs from the configured value (the
  domain in lower case and IDNA-mapped, the part before the @ NFC-normalized and a role
  name such as Postmaster in lower case, a display name dropped). Sign in with that
  form, and set SUPERADMIN_EMAIL to it for the tools that read the setting.`, since
  login compares emails exactly (IAM-LOGIN-1) and the configured spelling is then an
  unknown email. A refused value creates no account and logs exactly one ERROR,
  `SUPERADMIN_EMAIL breaks a registration email rule: <rule>. The superadmin account
  was not created; set a value that registration accepts and recreate auth.`, with the
  fixed reason code as the line's `reason` and `setting` `SUPERADMIN_EMAIL`; neither
  carries the value. `<rule>` is `Email must be a valid email address` (code
  `not_an_email`: anything `EmailStr` refuses that the fallback does not take, such as
  a value without one `@`, a reserved domain with a trailing dot or a punycode label,
  a quoted part before the `@`, an IP literal, a NUL, a lone surrogate, or a control or
  invisible character) or `Email must contain only ASCII characters` (code
  `not_ascii`); the fallback `Email must be one registration accepts` (code `other`)
  appears only if the email field gains a rule this list does not know. Startup
  continues, by decision (the supervisor's on 2026-11-29, in the one function
  `_refuse_seed_email`), as for a refused password. The email is judged before the
  existence check of IAM-BOOT-2, as registration judges before its collision
  pre-check, so a refused value is never sent in a query and is the ERROR even when an
  account holds it; the password is then judged too, so a boot with both values
  refused logs the email's ERROR and then the password's. Only while no superadmin
  exists: an existing superadmin, whatever its email (one seeded with a non-ASCII email
  before the rule included), is never judged, changed, or logged about, and signs in
  as before. \
  Enforced in: `services/auth/app/main.py` (`_seed_superadmin`, `_refuse_seed_email`, `SEED_EMAIL_REFUSED_LOG`, `SEED_EMAIL_RULE_TEXT`, `SEED_EMAIL_STORED_NORMALIZED_LOG`); `services/auth/app/schemas/auth.py` (`superadmin_seed_email_verdict`, `_seed_fallback_address`, `_seed_fallback_domain`, `SEED_STAND_IN_DOMAIN`, `registration_email_verdict`, `REGISTRATION_EMAIL_REFUSAL_CODES`, `RegisterRequest`); `services/auth/app/services/auth_service.py` (`email_is_ascii`) \
  Pinned by: `services/auth/tests/test_seed_superadmin_email.py` (`test_the_email_refusal_log_text_is_pinned`, `test_every_email_refusal_code_has_its_text`, `test_the_seed_email_judge_is_registration`, `test_the_verdict_names_the_rule_each_refused_value_breaks`, `test_the_verdict_answers_the_stored_form_of_each_accepted_value`, `test_the_verdict_consults_the_shared_predicate_at_call_time`, `test_a_refusal_the_judge_does_not_know_is_other`, `test_an_unset_or_blank_email_skips_the_seed_silently`, `test_a_value_registration_refuses_creates_nothing_and_logs_one_error`, `test_the_error_carries_no_run_of_the_value`, `test_a_refused_email_and_a_refused_password_log_one_error_each`, `test_a_refused_password_with_a_good_email_still_logs_only_the_password`, `test_an_accepted_value_is_seeded_in_the_form_registration_stores`, `test_surrounding_white_space_is_trimmed_without_a_warning`, `test_the_seeded_superadmin_signs_in_with_the_stored_form`, `test_an_existing_non_ascii_superadmin_is_untouched_and_signs_in`, `test_a_refused_value_held_by_an_account_is_the_error_and_the_account_is_untouched`, `test_a_value_no_database_can_hold_never_reaches_a_query`, `test_auth_starts_with_a_refused_email_and_creates_no_superadmin`, `test_auth_starts_and_seeds_a_folded_email_in_its_stored_form`, `test_the_seed_judge_is_registration_but_for_the_reserved_domain_fallback`); `services/auth/tests/test_seed_superadmin_email_fallback.py` (`test_the_seed_accepts_exactly_registration_or_the_narrow_shape`, `test_the_table_reaches_every_outcome`, `test_the_special_use_names_are_the_ones_this_rule_was_written_against`, `test_a_string_outside_the_narrow_shape_stays_refused`, `test_the_fallback_length_bounds`, `test_hyphens_are_refused_only_at_an_end_or_in_both_third_and_fourth_places`, `test_the_fallback_is_a_subset_of_first_login_over_a_generated_space`, `test_a_reserved_or_dotless_domain_seeds_the_superadmin`, `test_a_reserved_domain_value_outside_the_shape_is_the_seed_error`, `test_surrounding_white_space_is_trimmed_before_the_fallback`, `test_a_restart_with_the_same_value_seeds_no_second_user`, `test_the_seeded_superadmin_signs_in_with_the_stored_form`)

**Out of scope.** The config service's own sign-in and the first-run settings page are
in `operations-and-observability.md`. The login form is disabled while the config
service reports the system unconfigured (IAM-UI-9); while that status is still loading,
or when the config service cannot be reached, the form stays enabled and a sign-in goes
to auth as usual.

### 8.17 Sign-in in the browser

**What it does.** The web app keeps the user signed in, renews tokens behind the scenes,
sends signed-out visitors to the login page, and keeps admin pages away from non-admins.

**Surfaces.** `frontend/src/stores/authStore.ts`, `frontend/src/api/client.ts`,
`frontend/src/api/auth.ts`, `frontend/src/components/guards.tsx`,
`frontend/src/routes.tsx`, `frontend/src/lib/roles.ts`, `frontend/src/lib/login.ts`,
`frontend/src/pages/LoginPage.tsx`, `frontend/src/queryClient.ts`,
`frontend/src/components/layout/AppLayout.tsx`, `frontend/src/lib/adminNav.ts`. The single sign-on parts of the login
page and the `/login/sso` page are in section 8.19.

**Rules.**

- **IAM-UI-1.** The access and refresh tokens live in `localStorage`, so every tab of
  one browser profile shares them; the app counts as signed in whenever an access token
  is stored. \
  Enforced in: `frontend/src/stores/authStore.ts` (`useAuthStore`) \
  Pinned by: `frontend/src/test/stores/authStore.test.ts` (`setTokens persists to localStorage and updates state`, `reads tokens from localStorage on initialization`, `initializes with null tokens when localStorage is empty`, `is not authenticated from a stored refresh token alone`, `clearAuth removes tokens and resets state`)
- **IAM-UI-2.** A 401 on any call other than login, refresh, logout, the login-options
  read, and the single sign-on handoff exchange (IAM-OIDC-24) is decided on
  the tokens storage holds at that moment, not on the tab's memory: when storage holds an
  access token of the same account other than the one the request carried, the request
  is retried with it and no refresh is sent; otherwise the tab refreshes with the stored
  refresh token. One refresh at a time runs per tab: every 401 that arrives while it is
  in flight waits for it, then is retried with its access token or rejected with its
  error. Each request is retried at most once, and the refresh request times out after
  15 s (`REFRESH_TIMEOUT_MS`). When storage cannot be used (IAM-UI-11), the tab uses its
  own memory.
  A request, its retry, and its answer belong to the account they were sent for. The
  request carries the access token of the account signed in at the call. A retry carries
  a token of that account or is not sent: when storage holds a token of another account,
  the tab is signed out (IAM-UI-16) and the request is dropped, as it is when another
  account is signed in in the tab by the end of the refresh, the refresh's own answer
  included. An answer, a failure included, reaches the code that waits for it only while
  the account is signed in in the tab; after a sign-out or a change of account it is
  dropped. One failure is passed on with nobody signed in: that of a request whose 401
  arrived while the account was signed in, when no account's session is left after it
  (IAM-UI-3). Dropped means that nothing that waited runs, neither for a success nor for
  a failure, so nothing is stored, shown, said, or sent next for it. New tokens of the
  same account change nothing. A request sent with nobody signed in is never retried: its
  401 is rejected, or dropped when an account is signed in by then, and any other answer
  to it is passed on. The five routes named above judge what the request holds and not
  who sent it, so their answers are always passed on to the code that sent them. The
  assistant's stream (AI-UI-20), which does not go through `apiClient`, follows the same
  rule, frame by frame. \
  Enforced in: `frontend/src/api/client.ts` (`apiClient`, `freshAccessToken`, `freshTokenOfSameAccount`, `answersItsAccount`, `refreshOnce`, `adoptStored`, `REFRESH_TIMEOUT_MS`, `skipsRefresh`); `frontend/src/lib/signedInAccount.ts` (`sameAccount`, `isSignedInAs`, `dropped`); `frontend/src/api/ai.ts` (`streamReservationAssistant`) \
  Pinned by: `frontend/src/test/api/client.test.ts` (`refreshes token and retries original request on 401`, `queues concurrent 401s behind a single refresh and retries all of them`, `does not loop refresh when the refresh endpoint itself returns 401`, `does not attempt refresh for non-401 errors`); `frontend/src/test/api/clientMultiTab.test.ts` (`A refreshes, then B's request with the rotated-away token 401s: B retries with A's token and never posts R1`, `storage that throws: the tab refreshes from its own memory and still signs out on a refusal`, `a request is retried at most once: a retry that answers 500 is not retried again`, `a request is retried at most once: a retry that answers 401 again is rejected without another refresh`, `a 401 while storage holds another account's token signs this tab out and never sends that token`); `frontend/src/test/api/requestBelongsToItsAccount.test.ts` (`is dropped when it is %s`, `answered before it, keeps its answer, and the next request is the new account's`, `keeps its answer when the same account signs in again first`, `a request that is %s reaches its caller, once`, `a request answered 401 is sent again with the new token, and answered`, `also when the account changes in the same task`, `a request sent with nobody signed in is never sent again with a token, and a 401 to it is dropped after a sign-in`, `a request sent with nobody signed in gets its 401 while nobody is, with no refresh`, `a request sent with nobody signed in keeps any other answer after a sign-in`, `is dropped when the refresh %s`, `%s passes its answer on whoever is signed in by then`, `a flow of several requests stops with the account that began it`); `frontend/src/test/api/answersBelongToTheirAccount.test.tsx` (`a %s writes nothing, says nothing, and is not sent again`, `is written when the same account has new tokens by then`); `frontend/src/test/pages/answersOnThePage.test.tsx` (`that is %s is not applied, and a later save holds what the form shows`, `a save is shown when the same account has new tokens by then`); `frontend/src/test/lint/requestSenders.test.ts` (`only the listed files send a request by other means than apiClient`); `tests/e2e/test_multi_tab_session_playwright.py` (`test_a_save_belongs_to_the_account_it_was_sent_for`)
- **IAM-UI-3.** Only a 401 from the refresh route ends the session (auth refuses a used
  refresh token with no grace window and no other effect, IAM-SESSION-2). A refused tab
  first polls storage for up to 2 s (`REFUSAL_GRACE_MS`), with or without Web Locks,
  because a lock grant and another tab's storage write are not ordered across processes;
  then it clears the shared tokens only when storage still holds the refused refresh
  token, or none, and otherwise adopts what is stored and retries with it. A genuinely
  revoked session therefore signs out up to 2 s after the refusal. A 401 when no refresh
  token is stored clears them at once. Either way every waiting request is rejected. A
  refresh that fails any other way (no answer, a timeout, a 5xx) rejects the waiting
  requests and keeps the tokens, so an auth outage does not sign anyone out. \
  Enforced in: `frontend/src/api/client.ts` (`refreshOnce`, `onRefreshRefused`, `REFUSAL_GRACE_MS`) \
  Pinned by: `frontend/src/test/api/client.test.ts` (`clears auth when 401 received with no refresh token`, `clears auth when refresh request itself fails`, `rejects queued requests when the shared refresh fails`); `frontend/src/test/api/clientMultiTab.test.ts` (`B's refresh is in flight when A's completes: B's late refusal adopts what A stored, and storage is never cleared`, `a genuinely revoked session signs out every tab`, `with Web Locks, a lock holder that still reads the refused token waits for the other tab's write and adopts it`, `a refresh that fails without a 401 keeps the shared tokens, and a later request refreshes normally`)
- **IAM-UI-4.** Logout waits for the tab's refresh in flight, then, holding the refresh
  lock of IAM-UI-12 when Web Locks exist, revokes the refresh token storage holds at
  that moment (memory when storage cannot be used) and clears the stored tokens and
  cached data, even when the server call fails. It ends the session of the account that
  asked for it and no other: when the tokens held are another account's, it revokes the
  refresh token the tab held at the click and the tab follows storage, and when they
  become another account's before the call answers, they, their cached data, and the
  page shown stay. \
  Enforced in: `frontend/src/api/auth.ts` (`useLogout`); `frontend/src/api/client.ts` (`logoutUnderRefreshLock`); `frontend/src/components/layout/AppLayout.tsx` (`handleLogout`) \
  Pinned by: `frontend/src/test/api/auth.test.tsx` (`useLogout clears auth even when the server errors`); `frontend/src/test/api/clientMultiTab.test.ts` (`logout waits for another tab's refresh holding the lock and revokes the token that refresh stored, not this tab's stale one`, `a logout answered after another account's session was stored leaves that session as it is`, `a logout that finds another account's session stored revokes the token this tab held, and follows storage`, `a logout revokes the newest token of its own account`); `frontend/src/test/pages/answersOnThePage.test.tsx` (`Logout answered after another tab signed in leaves that account on its page`, `Logout goes to the login page`); `tests/e2e/test_register_and_roles.py` (`test_logout_returns_to_login_and_clears_tokens`)
- **IAM-UI-5.** `AuthGuard` sends a signed-out visitor to `/login`, recording the path,
  query, and hash they asked for and the account last signed in in the tab (IAM-UI-13);
  `GuestGuard` sends a signed-in visitor away from `/login`, `/login/sso`, and
  `/register` to that recorded path when IAM-UI-13 honors it, else to `/topology`. \
  Enforced in: `frontend/src/components/guards.tsx` (`AuthGuard`, `GuestGuard`) \
  Pinned by: `frontend/src/test/components/guards.test.tsx` (`redirects an unauthenticated user to /login`, `redirects an authenticated user to /topology`, `renders children for an authenticated user`, `renders children for an unauthenticated user`, `AuthGuard records the path, query, and hash it was asked for`, `AuthGuard records the account that was last signed in with the path`, `GuestGuard sends a signed-in visitor to the safe recorded path`, `GuestGuard ignores an unsafe recorded path`, `GuestGuard returns the same account to its recorded page`, `GuestGuard sends another account to /topology`); `frontend/src/test/routes.test.tsx` (`the GuestGuard paths are exactly /login, /login/sso, and /register`)
- **IAM-UI-6.** `AdminGuard` renders nothing until the account is loaded, then sends a
  non-admin to `/topology`. It is a convenience: the backend gates every admin route on
  its own. Its pages load lazily (issue #1340), so a refused visitor, like a signed-out
  one at `AuthGuard`, never fetches the page's chunk. \
  Enforced in: `frontend/src/components/guards.tsx` (`AdminGuard`) \
  Pinned by: `frontend/src/test/components/AdminGuard.test.tsx` (`redirects a non-admin user to /topology and renders nothing`, `renders children for an admin user`, `renders children for a superadmin user`, `renders nothing without crashing while unauthenticated`); `frontend/src/test/lazyRoutes.test.tsx` (`a lazy route in the real route table (issue #1340)`)
- **IAM-UI-7.** Exactly eighteen paths sit behind `AdminGuard` (the seventeen `/admin/*`
  paths and `/reporting`), all inside `AuthGuard`. \
  Enforced in: `frontend/src/routes.tsx` (`appRouteElements`) \
  Pinned by: `frontend/src/test/routes.test.tsx` (`the set of AdminGuard-guarded paths equals the expected list exactly`, `every AdminGuard-guarded path also sits under AuthGuard`, `the only unguarded /admin-prefixed path is the bare /admin redirect`); `tests/e2e/test_admin_guard_redirect_playwright.py` (`test_non_admin_redirected_from_remaining_admin_guarded_paths`)
- **IAM-UI-8.** `isAdminRole` is true only for the exact strings `admin` and
  `superadmin`, and is read from the stored role `GET /me` reports (IAM-ROLE-8). \
  Enforced in: `frontend/src/lib/roles.ts` (`isAdminRole`); `frontend/src/components/layout/AppLayout.tsx` (`AppLayout`) \
  Pinned by: `frontend/src/test/lib/roles.test.ts` (`returns true for admin`, `returns true for superadmin`, `returns false for user`, `is case-sensitive: Admin does not count`); `tests/e2e/test_register_and_roles.py` (`test_non_admin_has_no_administration_menu`)
- **IAM-UI-9.** The login form is disabled and refuses to submit while the config
  service reports the system unconfigured. A login failure is named by its cause and
  never shows server text: only a 401 shows `Invalid credentials. Check your email or
  login name and your password.`; no answer (a network error, or no answer within the
  15 s client timeout `LOGIN_TIMEOUT_MS`), a 404 (the gateway's answer while auth is
  down), and any 5xx (LDAP mode's 503 for a directory that cannot be asked, IAM-LDAP-12,
  included) show `Could not reach HERD. Try again in a moment.`; a 422 names the
  length limits of IAM-LOGIN-3 and IAM-LOGIN-6, both password bounds, since the page
  cannot tell which mode judged it; a 429 shows `Too many sign-in attempts.` with the
  `Retry-After` wait when it is a whole number of seconds; any other status shows
  `Sign-in failed with an unexpected answer. Try again in a moment.` Auth answers a
  login 429 for its per-source attempt limit (IAM-LOGIN-7) and never a 403; its 503 for
  password checking at capacity (IAM-HASH-7) is a 5xx like the directory's. An answer
  that arrives after the login page unmounted (for example after another tab's sign-in
  made `GuestGuard` send the tab away) causes no navigation, no token adoption, and no
  message, as on `/login/sso` (IAM-OIDC-27). \
  Enforced in: `frontend/src/pages/LoginPage.tsx` (`LoginPage`); `frontend/src/lib/login.ts` (`loginErrorText`); `frontend/src/api/auth.ts` (`useLogin`); `frontend/src/api/client.ts` (`LOGIN_TIMEOUT_MS`, `withClientTimeout`) \
  Pinned by: `frontend/src/test/pages/LoginPage.test.tsx` (`shows the unconfigured banner and disables fields when configured=false`, `toasts an error when login is rejected`, `a network error says HERD is unreachable`, `a login that never answers is given up after 15 seconds and says HERD is unreachable`, `a 422 names the length limits instead of the credentials`, `a 429 says to wait, with the Retry-After seconds`, `a 403 gets the unexpected-answer wording, never the server's text`, `%s answered after the page is gone stores nothing, navigates nowhere, and says nothing`, `an accepted sign-in answered while the page is there signs the tab in, under StrictMode too`); `frontend/src/test/pages/preferencesOneAccount.test.tsx` (`a sign-in answered after its page is gone leaves the signed-in account as it is`); `frontend/src/test/lib/login.test.ts` (`calls only a 401 a credential refusal`, `names both password bounds on a 422, since the page cannot tell which mode judged it`, `gives a 429 the rate-limit wording, with the wait when Retry-After is whole seconds`)
- **IAM-UI-10.** Registration success sends the user to `/login`; a failure shows the
  server's detail. \
  Enforced in: `frontend/src/pages/RegisterPage.tsx` (`RegisterPage`) \
  Pinned by: `frontend/src/test/pages/RegisterPage.test.tsx` (`navigates to /login and toasts on success`, `toasts the backend detail on failure`)
- **IAM-UI-11.** Each tab mirrors the other tabs' writes: on a `storage` event for
  `access_token` or `refresh_token`, or for a whole-storage clear, it re-reads both keys
  and takes them as its own state without writing storage. A login, refresh, or logout
  in one tab therefore reaches every other tab, and a logout in one tab signs every tab
  out. The refresh token is written before the access token and the access token is
  removed first, so a tab that reads a new access token finds its refresh token already
  stored; every write changes the access token, so the `refresh_token` event is
  redundant with the `access_token` one and costs a re-read that changes nothing. A tab
  that cannot read storage, or whose own write to it failed once (a full quota), stops
  using storage for the rest of its life: it works from its own memory, never adopts a
  stored pair, and ignores storage events. \
  Enforced in: `frontend/src/stores/authStore.ts` (`useAuthStore`, `startStorageSync`, `readStoredTokens`) \
  Pinned by: `frontend/src/test/stores/authStore.test.ts` (`adopts tokens another tab stored when the storage event arrives`, `signs this tab out when another tab removes the tokens`, `signs this tab out when another tab clears the whole storage (key null)`, `ignores a storage event for an unrelated key`, `writes the refresh token before the access token and removes the access token first`, `keeps working from memory when storage throws`, `after a write fails the tab stops reading storage, so it never adopts the older stored pair`, `starts signed out instead of throwing when getItem throws`); `frontend/src/test/api/clientMultiTab.test.ts` (`storage that fails a write: the tab keeps its new pair in memory and never adopts the older stored one`)
- **IAM-UI-12.** Where the browser offers Web Locks (`navigator.locks`, which exists only
  in a secure context such as HTTPS), a refresh and a logout each hold the exclusive
  lock `herd-auth-refresh`, so they run one at a time across all tabs, and a tab that
  gets the lock after another tab refreshed adopts that result (IAM-UI-2) instead of
  refreshing. A tab waits for the lock at most 20 s (`LOCK_WAIT_TIMEOUT_MS`, the refresh
  timeout plus 5 s) and then goes on without it, so a frozen or hung holder cannot block
  the others. Without Web Locks there is no cross-tab exclusion: two tabs can send the
  same refresh token, and auth admits one (IAM-SESSION-2); the loser's refusal is
  handled by IAM-UI-3. A refreshed pair is stored only when storage still holds the
  refresh token that was sent; when it does not (another tab logged out or logged in
  meanwhile), the pair is revoked with `POST /logout` and the tab follows storage. A tab
  that cannot use storage judges the same by the refresh token it holds in memory, for a
  refused refresh too (IAM-UI-3). What
  this guarantees: within one tab, and across tabs when Web Locks exist and the logout
  holds the lock, a refresh in flight never undoes a logout, because the logout runs
  before or after the whole refresh. What it does not: without Web Locks (or after a
  lock wait timed out), the check and the write are two storage operations on two keys,
  so a logout in another tab that lands between them can be overwritten by the new pair.
  The race left after the grace of IAM-UI-3: when another tab's new pair reaches this
  tab's view of storage more than 2 s after this tab's refusal, this tab clears storage,
  the other tab then revokes its pair instead of storing it, and every tab ends signed
  out. \
  Enforced in: `frontend/src/api/client.ts` (`freshAccessToken`, `underRefreshLock`, `REFRESH_LOCK_NAME`, `LOCK_WAIT_TIMEOUT_MS`, `onRefreshRefused`, `commitRefreshed`, `logoutUnderRefreshLock`) \
  Pinned by: `frontend/src/test/api/clientMultiTab.test.ts` (`both tabs 401 at the same moment with Web Locks: one refresh serves both`, `both tabs 401 at the same moment without Web Locks: the refused tab waits for the winner's write and adopts it`, `without Web Locks, a winner whose write lands after the grace leaves every tab consistently signed out and revokes its new pair`, `A logs out while B's request is in flight: B's 401 sends no refresh and signs B out`, `A logs out while B's refresh is in flight: the logout wins and B's new pair is revoked, not stored`, `a tab whose lock wait times out goes on without the lock instead of waiting forever`, `logout waits for another tab's refresh holding the lock and revokes the token that refresh stored, not this tab's stale one`); `tests/e2e/test_multi_tab_session_playwright.py` (`test_refresh_in_one_tab_keeps_the_other_tab_signed_in`)
- **IAM-UI-13.** A recorded return path is honored only when it is a string that starts
  with exactly one `/`, holds no backslash and no control character (C0, DEL, or C1),
  resolves against the page's origin to that origin, and is not `/login`, `/login/sso`,
  or `/register`,
  and only when it was recorded for the account now signing in: `AuthGuard` records the
  `sub` of the last access token the tab held (`lastSubject`, kept across a sign-out), and
  a path recorded with no account (a first visit) is honored for any account. Anything
  else goes to `/topology`. After a successful sign-in the login page goes to the honored
  path, replacing the login entry in history. A session that ends under the 401 handling
  (IAM-UI-3) reaches `/login` through `AuthGuard`, so it records the page the same way. \
  Enforced in: `frontend/src/lib/login.ts` (`safeReturnPath`, `returnPathFromState`, `DEFAULT_AFTER_LOGIN`); `frontend/src/components/guards.tsx` (`AuthGuard`, `GuestGuard`); `frontend/src/pages/LoginPage.tsx` (`LoginPage`); `frontend/src/stores/authStore.ts` (`tokenSubject`) \
  Pinned by: `frontend/src/test/pages/LoginReturnFlow.test.tsx` (`a signed-out deep link returns to that page after sign-in`, `a session that expires mid-page (refresh refused) returns to that page after sign-in`, `a recorded //evil.example never leaves the app`); `frontend/src/test/pages/LoginPage.test.tsx` (`returns to the recorded page, query and hash included`, `returns the same account to the page recorded for it`, `sends another account to /topology, never to the page recorded for the previous one`); `frontend/src/test/lib/login.test.ts` (`returns a safe recorded path`, `honors a path recorded for the account now signed in`, `honors a path recorded when no account was signed in (a first visit)`, `treats a non-string recorded account as a mismatch`)
- **IAM-UI-14.** The login identifier field (`id` `login-email`) is a plain text input
  labeled `Email`, with placeholder `you@example.com`, `autocomplete` `username`, and
  `inputmode` `email`, described (`aria-describedby`) by the line `Directory accounts:
  enter your directory login name.`, and with no client-side email validation, because
  in LDAP mode the identifier is the directory login name (IAM-LDAP-2), which need not
  contain an `@`. The field is the same in every mode, wherever the page shows it
  (IAM-OIDC-24); the request body keeps the field name `email`. The password input has
  `autocomplete` `current-password`, and the icon-only configuration link is named
  `System configuration`. \
  Enforced in: `frontend/src/pages/LoginPage.tsx` (`LoginPage`) \
  Pinned by: `frontend/src/test/pages/LoginPage.test.tsx` (`is a text field with username autocomplete and an email keyboard, never type=email`, `submits a plain directory login name with no @ in the email field`, `names the icon-only configuration link`)
- **IAM-UI-15.** Every sign-out, whatever caused it (a logout in this tab, a logout or a
  whole-storage clear in another tab, a refused refresh, a switch to another account),
  empties the TanStack query cache and resets the preferences store, through one
  subscription to the true-to-false edge of `isAuthenticated` beside the app's query
  client, so the next account to sign in in the tab never sees the previous account's
  data. The same subscription does so when the signed-in account changes while
  `isAuthenticated` stays true (new tokens of another account, issue #2253): the
  preferences store is cleared and read again, and the query cache is cleared, the
  queries in use being asked again. The open page, the notifications bell, and the
  preferences strip then start anew. Both times the reservation locks are released, and
  when an account signs in that is not the one last signed in in the tab, the messages
  on screen are taken down. \
  Enforced in: `frontend/src/queryClient.ts` (`resetOnSignOut`, `queryClient`); `frontend/src/hooks/useReservationLocks.ts` (`releaseReservationLocks`); `frontend/src/components/layout/AppLayout.tsx` (`AppLayout`) \
  Pinned by: `frontend/src/test/sessionReset.test.tsx` (`deliberate logout`, `another tab's logout arriving as a storage event`, `a refused refresh`, `another tab clearing the whole storage`, `a switch to another account processed late (storage already holds bob's session)`, `the preferences store is cleared, and a change not yet sent is dropped`, `the query cache is cleared: a query in use is asked again, one out is not accepted`, `new tokens of the same account clear neither`); `frontend/src/test/pages/preferencesOneAccount.test.tsx` (`starts anew with the new account's stored filters`); `frontend/src/test/api/answersBelongToTheirAccount.test.tsx` (`a reservation lock is released on %s`, `a reservation lock holds when the same account has new tokens`, `the messages on screen go with the account they were for`, `they stay for new tokens, a sign-out, and a sign-in of the same account`, `a message drawn by the real toaster is taken down`); `frontend/src/test/pages/answersOnThePage.test.tsx` (`the page stays, with its text, when the account's profile answers`, `the page and the open bell stay for new tokens of the same account`, `the bell starts closed, with no message, for another account`, `the preferences strip offers Retry at once to another account`)
- **IAM-UI-16.** When storage holds an access token whose `sub` differs from the one in
  memory (a token whose `sub` cannot be read counts as different), the tab does not
  adopt it directly: it first takes the signed-out state (no tokens, no user), so every
  sign-out subscriber runs (IAM-UI-15), and adopts what storage then holds on the next
  task. A tab that processes "logout, then login as someone else" late therefore passes
  through exactly one sign-out. A same-account adoption passes through none. \
  Enforced in: `frontend/src/stores/authStore.ts` (`useAuthStore`, `tokenSubject`) \
  Pinned by: `frontend/src/test/stores/authStore.test.ts` (`a late-processed logout then login as another account passes through exactly one sign-out edge and ends as that account`, `a same-account token adoption emits no sign-out edge`, `a token whose account cannot be read counts as another account`)
- **IAM-UI-17.** The header links to an `AdminGuard` page only for a role `isAdminRole`
  accepts, the same predicate the guard applies: an admin and the superadmin see
  Reporting as the last main navigation link and the Administration menu; a plain
  user, an account whose role is any other value or missing, and an account not yet
  loaded or that failed to load see neither, and no element for them is in the page.
  Each main navigation and Administration menu entry is declared once with the role it
  requires, and an entry requires admin exactly when its route sits behind `AdminGuard`
  (issue #1402). An account that could not be read (`GET /me` failed twice, as every read
  is tried twice, or its answer holds no id or no role as text) is said under the header on
  every page: `Could not load your account.` with the reason, `Your name and any
  administration pages and buttons stay hidden until it loads.`, and Retry, which brings
  the name, the menu, and the admin buttons of the open page without a reload. The strip
  stays, with the focus of its Retry, while a new attempt runs. A refresh that fails keeps
  the account already read and says `Could not refresh your account.` (issue #2400).
  Opening `/reporting` directly as a non-admin still lands on
  `/topology` with no message (IAM-UI-6); the report routes refuse a non-admin on their
  own (OPS-REPORT-1 in `operations-and-observability.md`). \
  Enforced in: `frontend/src/lib/adminNav.ts` (`MAIN_NAV`, `ADMIN_NAV`, `visibleMainNav`, `visibleAdminNav`); `frontend/src/components/layout/AppLayout.tsx` (`AppLayout`); `frontend/src/api/auth.ts` (`useCurrentUser`); `frontend/src/hooks/useSignedInAccount.ts` (`useSignedInAccount`, `isAccount`); `frontend/src/components/layout/AccountNotice.tsx` (`AccountNotice`) \
  Pinned by: `frontend/src/test/routes.test.tsx` (`header links require exactly what their route's guard requires (issue #1402)`, `visibleMainNav and visibleAdminNav over the role space (issue #1402)`, `MAIN_NAV lists the five main pages in display order, Reporting last and admin only`); `frontend/src/test/components/AppLayout.test.tsx` (`AppLayout main navigation by role (issue #1402)`, `omits Reporting while the account is still loading, and shows it once an admin loads`, `Tab walks a plain user's main navigation without a Reporting stop`, `Tab walks an admin's main navigation through Reporting to the Administration button`); `frontend/src/test/components/AdminGuard.test.tsx` (`guards the /reporting route and redirects a non-admin to /topology`); `tests/e2e/test_register_and_roles.py` (`test_non_admin_has_no_administration_menu`, `test_non_admin_redirected_from_reporting`); `tests/e2e/test_reporting_page.py` (`test_admin_main_navigation_links_to_reporting`); `frontend/src/test/components/failedReadTable.test.tsx` (`%s: said with its reason, never as absent, and Retry brings it`, `the signed-in account (issue #2400)`); `frontend/src/test/components/AppLayout.test.tsx` (`an answer whose role %s is an account that could not be read: no admin entry, and it is said`); `tests/e2e/test_failed_reads_playwright.py` (`test_an_admin_gets_the_menu_back_with_retry`)
- **IAM-UI-18.** A removal on an admin page of this area shows its outcome and then
  what is stored (issue #1782): the Groups page's delete, the group page's removal of
  members, the LDAP Directory Sync page's mapping delete, and the Grants page's delete. Each
  route answers its 4xx before it removes anything, has no 503 of its own, and removes
  in one commit (the removal route table, `frontend/src/test/removal/removalRoutes.ts`),
  so a refusal (a 4xx, a 503) shows the server's text in a toast, or `Failed to delete
  group`, `Failed to remove members`, `Failed to delete mapping`, or `Failed to delete
  grant` when it has none; a removal with no usable answer (no answer, an unreadable
  one, a 500, a gateway 502, 503, or 504) says, in a toast that stays until dismissed, `No
  usable answer came back, so the group may have been deleted. Check the list before
  trying again.` (`the members may have been removed from the group`, `the mapping`,
  `the grant`). Whatever the outcome the list is read again, and no message waits for
  that read. After a removal the server took, nothing on the page acts again on the old
  view, and before a success, or after the read after it, no read holds anything
  (`useReadAfterAction`, issue #1799): every row's Delete on the Groups, LDAP Directory
  Sync, and Grants pages is held (`aria-disabled`, its click ignored, focus kept) from
  that success until the list read after it (the one it started, or the next one when
  the page was left before the answer) has landed or failed, whenever the rows shown
  were stored before that success, the page left and opened again meanwhile included,
  and after a move the server took, either way, the group page's transfer panes show
  `Loading...` in place of their items and arrows until the group read after it has
  landed or failed, by the same rule; a window-focus refetch of the group leaves the
  panes, a typed search, and the checked items as they are. \
  Enforced in: `frontend/src/pages/admin/GroupsPage.tsx` (`handleDelete`, `DELETE_ANSWER_LOST_TEXT`); `frontend/src/pages/admin/GroupDetailPage.tsx` (`handleUnassign`, `REMOVE_MEMBERS_ANSWER_LOST_TEXT`); `frontend/src/pages/admin/LdapSyncPage.tsx` (`handleDeleteMapping`); `frontend/src/pages/admin/GrantsPage.tsx` (`handleDelete`); `frontend/src/api/groups.ts` (`useDeleteGroup`, `useBulkRemoveMembers`); `frontend/src/api/ldapSync.ts` (`useDeleteMapping`); `frontend/src/api/acl.ts` (`useDeleteGrant`); `frontend/src/lib/removalOutcome.ts` (`toastWriteFailure`); `frontend/src/pages/admin/GroupsPage.tsx` (`listRead`); `frontend/src/pages/admin/GroupDetailPage.tsx` (`groupQuery`) \
  Pinned by: `frontend/src/test/removal/removalPages.test.tsx` (`a removal the server takes shows no error and reads the list again`, `%s shows its text while the read it starts is held, then the list is read again`); `frontend/src/test/removal/removalScan.test.ts` (`every call of a removal hook outside src/api has a row, and every row is such a call`); `frontend/src/test/removal/removalPages.test.tsx` (`after a success, the same clicks send nothing while the read it starts is held, and the read then shows what is stored`); `frontend/src/test/removal/transferLists.test.tsx` (`shows Loading while the group is read again, sends the moved item nowhere, then shows it moved`); `frontend/src/test/removal/transferLists.test.tsx` (`a window-focus refetch of the group leaves the panes as they are: the typed search and the checked item survive`); `frontend/src/test/hooks/useReadAfterAction.test.tsx` (`an unmount and remount while the read is out still holds the old rows, until the read lands`, `the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands`, `a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing`, `the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing`, `before any success, a read (a refetch, another component's invalidation) holds nothing`)
- **IAM-UI-19.** A write held back for later is sent only while the account that made it
  is signed in in the tab, and dropped otherwise: the live-edit draft, by its timer, by
  its flush, and by the flush when the editor closes (TOPO-UIFORK-4), the preferences
  (OPS-PREF-12), and a change made while the browser was offline, which waits for the
  network. A wait that can end without an answer to one request follows IAM-UI-2 the
  same way: reading a canvas's devices, which has a time limit of its own, and each wait
  on a read through the query cache. So do the time limits of a fork
  restore and of the availability read, and the live editor's wait before it reads its
  fork (TOPO-UIFORK-6, TOPO-UIFORK-16). New tokens of the same account change nothing. \
  Enforced in: `frontend/src/hooks/useForkAutosave.ts` (`useForkAutosave`); `frontend/src/queryClient.ts` (`resetOnSignOut`); `frontend/src/lib/signedInAccount.ts` (`forTheAccountSignedIn`); `frontend/src/api/client.ts` (`rejectOnAbort`); `frontend/src/api/inventory.ts` (`hydrateCanvasNodes`); `frontend/src/api/reservations.ts` (`readReservationDeviceIds`, `readAdminReservationsByIds`, `useReservationForkToEdit`); `frontend/src/pages/TopologyEditorPage.tsx` (`recheckLostRestore`, `handleConflictReload`); `frontend/src/components/topology-editor/RoutingPanel.tsx` (`handleImportClick`) \
  Pinned by: `frontend/src/test/api/answersBelongToTheirAccount.test.tsx` (`a change waiting for the network is dropped on %s`, `a change waiting for the network is sent when the same account has new tokens by then`, `is not sent by %s`, `an unsent draft is not sent by the editor's end while nobody is signed in`, `an unsent draft is sent, once, when the same account has new tokens by then`, `a canvas waiting for its devices is not handed on, also once its time limit has passed`, `%s, whose read is cancelled by the change, does not go on`); `frontend/src/test/pages/TopologyEditorVersionViewWrites.test.tsx` (`%s still out is not waited for by the editor opened next, and nothing follows its answer`, `%s unanswered: the bound says and holds nothing once the account changed`, `%s unanswered: the bound ends the restore for new tokens of the same account`, `the editor's wait for earlier writes goes on to its read by account: %s`); `frontend/src/test/api/requestBelongsToItsAccount.test.ts` (`then with %s`); `frontend/src/test/lint/requestSenders.test.ts` (`every wait on a read through the query cache belongs to the account that began it`); `frontend/src/test/sessionReset.test.tsx` (`the preferences store is cleared, and a change not yet sent is dropped`)

**Out of scope.** Theming and preferences (`operations-and-observability.md`). How the
login page adapts to the authentication mode, including hiding the Register link in
LDAP mode, is section 8.19 (IAM-OIDC-24).

### 8.18 User profile

**What it does.** Every account carries a display name, and may carry a contact email
(where email notifications go instead of the sign-in email) and a phone number (stored
and shown only; nothing calls or texts it). The account edits its own profile on
Settings; an admin or the superadmin edits any account's profile from the Users page.
The sign-in email and the username are not part of the profile and no route here
changes them.

**Surfaces.** User interface `frontend/src/pages/SettingsPage.tsx` (Profile section),
`frontend/src/components/admin/UserManagementTable.tsx` with
`frontend/src/components/admin/EditProfileDialog.tsx` (Users page), both built on
`frontend/src/components/profile/ProfileForm.tsx`, and the Name field of
`frontend/src/pages/RegisterPage.tsx`; routes `PATCH /me/profile` and
`PATCH /users/{id}/profile` (body `ProfileUpdateRequest` in
`services/auth/app/schemas/auth.py`), with the fields on `UserResponse`; migration
`services/auth/migrations/versions/0009_user_profile.py`.

**Rules.**

- **IAM-PROFILE-1.** On `PATCH /users/{id}/profile` a caller whose effective role is
  `user` may name only their own id; any other id, existing or not, active or not,
  answers 404 `User not found` byte-identical to an unknown id. The refusal is decided
  before any read of the named account (only the caller's own row has been read, by
  `get_current_user`), so neither the answer nor the work done depends on whether the
  account exists. The route does not use `require_role`, which would answer 403. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_profile_by_id`, `PROFILE_EDIT_ANY_ROLES`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_user_naming_another_id_gets_404_byte_identical_to_an_unknown_id`, `test_user_naming_another_inactive_id_gets_the_same_404`, `test_user_naming_own_id_on_the_id_route_edits_own_profile`, `test_user_refusal_on_another_id_makes_no_lookup`, `test_user_refusal_over_http_reads_no_users_row_after_the_caller`); `tests/integration/test_user_profile_flow.py` (`test_user_naming_another_id_gets_the_unknown_id_404`)
- **IAM-PROFILE-2.** A caller whose effective role is `admin` or `superadmin` may edit
  any account's profile, active or inactive, the superadmin's included; an unknown id
  answers 404 `User not found`. The decision uses the effective role (IAM-ROLE-2), so
  an admin account holding a token whose claim is `user` is judged as a user, and so is
  a demoted account holding an older admin token. \
  Enforced in: `services/auth/app/routers/admin.py` (`update_user_profile_by_id`); `services/auth/app/dependencies/auth.py` (`get_effective_role`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_admin_edits_another_users_profile_and_is_recorded_as_modifier`, `test_admin_edits_an_inactive_users_profile`, `test_superadmin_edits_an_admins_profile`, `test_admin_edits_the_superadmins_profile`, `test_admin_naming_an_unknown_id_gets_404`, `test_admin_account_holding_a_user_claim_token_is_judged_as_user`, `test_demoted_account_holding_an_admin_claim_token_is_judged_as_user`); `tests/integration/test_user_profile_flow.py` (`test_admin_edits_a_users_profile_and_reads_it_back_from_the_user_list`); `tests/e2e/test_user_profile_playwright.py` (`test_admin_edits_another_users_profile_on_the_users_page`)
- **IAM-PROFILE-3.** Both profile routes accept only `full_name`, `contact_email`, and
  `phone`. Any other key (`role`, `email`, `username`, `is_active`,
  `deactivated_by_sync`, `auth_source`, `hashed_password`) is a 422 of type
  `extra_forbidden` and nothing is written; role and activation keep their own routes.
  The service function refuses any other column name as a second line. \
  Enforced in: `services/auth/app/schemas/auth.py` (`ProfileUpdateRequest`); `services/auth/app/services/auth_service.py` (`update_user_profile`, `PROFILE_FIELDS`) \
  Pinned by: `services/auth/tests/test_profile_schema.py` (`test_non_profile_key_refused_as_extra`); `services/auth/tests/test_user_profile_routes.py` (`test_non_profile_key_is_a_422_and_the_account_is_unchanged`, `test_id_route_refuses_a_non_profile_key_even_for_an_admin`, `test_update_user_profile_refuses_a_non_profile_column_and_writes_nothing`)
- **IAM-PROFILE-4.** PATCH semantics: an omitted key is unchanged; `null` on
  `contact_email` or `phone` clears it, and an empty or all-white-space string is read
  as `null`; `null` on `full_name` is a 422 `Value error, full_name may not be null`
  and an empty one a 422 `String should have at least 1 character`, each located at
  `["body", "full_name"]`. \
  Enforced in: `services/auth/app/schemas/auth.py` (`ProfileUpdateRequest`, `FULL_NAME_NULL_MESSAGE`, `_blank_to_none`) \
  Pinned by: `services/auth/tests/test_profile_schema.py` (`test_full_name_null_refused_naming_the_field`, `test_contact_email_blank_reads_as_null`, `test_contact_email_null_clears`, `test_phone_blank_reads_as_null`, `test_omitted_keys_are_not_in_changes`); `services/auth/tests/test_user_profile_routes.py` (`test_omitted_keys_are_left_unchanged`, `test_empty_string_and_null_clear_contact_email_and_phone`, `test_null_full_name_is_a_422_naming_the_field_and_writes_nothing`, `test_empty_full_name_is_a_422_naming_the_field`)
- **IAM-PROFILE-5.** `full_name` is stripped of leading and trailing white space and
  must then be 1 to 200 characters; it is not unique. `contact_email` is a valid email
  address (pydantic `EmailStr`), not unique, and never a login identity. `phone` holds
  only digits, spaces, `+`, `-`, `(`, and `)`, at least one digit, at most 32
  characters; there is no E.164 check. \
  Enforced in: `services/auth/app/schemas/auth.py` (`FullName`, `Phone`, `PHONE_PATTERN`, `ProfileUpdateRequest`) \
  Pinned by: `services/auth/tests/test_profile_schema.py` (`test_full_name_at_200_characters_accepted`, `test_full_name_at_201_characters_refused_with_exact_message`, `test_full_name_empty_after_strip_refused_with_exact_message`, `test_full_name_is_stripped`, `test_contact_email_invalid_address_refused_with_exact_message`, `test_phone_with_every_allowed_character_accepted`, `test_phone_at_32_characters_accepted`, `test_phone_at_33_characters_refused_with_exact_message`, `test_phone_with_a_disallowed_character_refused_with_exact_message`, `test_phone_without_a_digit_refused_with_exact_message`)
- **IAM-PROFILE-6.** Every accepted profile write sets `modified_by` to the caller, a
  self edit included. (Activation still does not record it; IAM-USER-7 covers roles.) \
  Enforced in: `services/auth/app/services/auth_service.py` (`update_user_profile`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_self_edit_writes_all_three_fields_and_sets_modified_by`, `test_admin_edits_another_users_profile_and_is_recorded_as_modifier`, `test_admin_direct_call_writes_with_the_caller_as_modifier`); `tests/integration/test_user_profile_flow.py` (`test_self_profile_edit_reads_back_through_me`)
- **IAM-PROFILE-7.** An LDAP account edits its profile by the same rules. Phase 1 reads
  no directory display-name or telephone attribute: provisioning (login or sync) sets
  `full_name` to the username and leaves the other two empty, and sync never writes a
  profile field. The directory still owns `username` and the login email. So when sync
  repairs an account's username (IAM-SYNC-12), a `full_name` that was still the
  provisioned or backfilled username keeps the OLD username until someone edits it. The
  explicit `full_name=username` in `create_ldap_user` sets it; the model's insert
  default `_default_full_name` is the second line. \
  Enforced in: `services/auth/app/services/auth_service.py` (`create_ldap_user`); `services/auth/app/models/user.py` (`_default_full_name`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_ldap_account_may_edit_its_profile`); `services/auth/tests/test_auth_ldap.py` (`test_ldap_login_jit_provision_sets_full_name_to_username`)
- **IAM-PROFILE-8.** Each write logs one INFO line with action `user_profile_updated`,
  `user_id`, and `changed_fields`, the sorted names of the fields whose stored value
  changed; never a value, since the contact email and phone are personal data. \
  Enforced in: `services/auth/app/services/auth_service.py` (`update_user_profile`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_profile_write_logs_one_line_with_changed_field_names_and_no_values`)
- **IAM-PROFILE-9.** Every account has a `full_name`. `RegisterRequest.full_name` is
  optional with IAM-PROFILE-5's bounds, and omitted or `null` stores the username; the
  startup seed and LDAP provisioning store the username. The creation functions pass
  the name explicitly, and the column's insert-time default copying the row's username
  (`_default_full_name`) is the second line, so the tests here cannot tell which of the
  two stored it; the column is NOT NULL; migration 0009 adds the three
  columns, backfills `full_name` from `username` on existing rows, then makes it NOT
  NULL. \
  Enforced in: `services/auth/app/schemas/auth.py` (`RegisterRequest`); `services/auth/app/services/auth_service.py` (`create_user`, `create_ldap_user`); `services/auth/app/models/user.py` (`_default_full_name`); `services/auth/migrations/versions/0009_user_profile.py` (`upgrade`, `downgrade`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_register_without_full_name_stores_the_username`, `test_register_with_full_name_stores_it_stripped`, `test_create_user_without_a_name_defaults_to_the_username`); `services/auth/tests/test_profile_schema.py` (`test_register_full_name_is_optional`, `test_register_full_name_at_201_characters_refused`, `test_register_full_name_blank_refused`); `services/auth/tests/test_user_profile_migration.py` (`test_upgrade_backfills_full_name_from_username_on_existing_rows`, `test_upgrade_leaves_full_name_not_null_and_the_other_two_nullable`, `test_downgrade_drops_the_three_columns_and_keeps_the_rows`, `test_fresh_schema_declares_the_same_columns_as_the_migration`)
- **IAM-PROFILE-10.** `UserResponse` carries `full_name`, `contact_email`, and `phone`,
  so `GET /me`, `GET /users`, register, and both profile routes report them with no
  second fetch. \
  Enforced in: `services/auth/app/schemas/auth.py` (`UserResponse`) \
  Pinned by: `services/auth/tests/test_user_profile_routes.py` (`test_me_reports_the_profile_fields_after_a_self_edit`); `tests/e2e/test_user_profile_playwright.py` (`test_self_profile_edit_on_settings_reads_back_through_me`)
- **IAM-PROFILE-11.** The Settings Profile section and the Users page Edit profile
  dialog show the sign-in email and username read-only, require a name, send only the
  fields that changed (a blank optional field as `null`), and report a 422 per field as
  `<Label>: <message>`, except that a phone breaking the character rule reads
  `Phone may contain only digits, spaces, +, -, (, and ), with at least one digit`
  instead of the regular expression. The Users page Name column, like the header, shows
  `full_name` and falls back to the username. A successful self edit, or an admin's edit of their own row,
  replaces the cached current user, so the header shows the new name at once. The
  header shows `full_name`, falling back to the username. Register prefills Name from
  the username until the name is edited, and omits it when blank. A save on either page, and
  a sign-up, ends within 15 s of the click, a wait on a token refresh or on its lock
  included (`SETTINGS_SAVE_LIMIT_MS`, issue #2487); a save made while the browser is offline
  fails at once. With no usable answer the page says, in a toast that stays until dismissed,
  that the profile may have been saved, or the account created, and to check first; a save's
  account is read again, so the form shows what is stored. A save of the dialog that ends
  after it was closed changes no dialog opened since. \
  Enforced in: `frontend/src/components/profile/ProfileForm.tsx` (`ProfileForm`); `frontend/src/lib/profileEdit.ts` (`profileEditPayload`, `displayName`); `frontend/src/lib/errors.ts` (`profileSaveErrorText`); `frontend/src/api/auth.ts` (`useUpdateMyProfile`); `frontend/src/api/admin.ts` (`useUpdateUserProfile`); `frontend/src/pages/RegisterPage.tsx` (`RegisterPage`) \
  Pinned by: `frontend/src/test/pages/profileLostSave.test.tsx` (`a save that is never answered ends at 15 seconds: the message, the stored values, and a second save that is stored`, `a late success for one account closes no dialog opened for another, %s`, `after %s says what is known`); `tests/e2e/test_lost_write_answers_playwright.py` (`test_a_profile_save_that_is_never_answered_ends_and_can_be_repeated`); `frontend/src/test/pages/SettingsPage.test.tsx` (`prefills the editable fields and shows the login identity read-only`, `disables Save profile until a field changes and while the name is blank`, `PATCHes only the changed fields and refreshes the cached current user`, `toasts a 422 per field through profileSaveErrorText`); `frontend/src/test/components/UserManagementTable.test.tsx` (`shows a Name column and an Edit profile control on every row, superadmin included`, `PATCHes only the changed fields of the chosen account and refetches the list`, `an admin editing their own row also refreshes the cached current user`, `shows the username in the Name column when the payload has no full name`); `frontend/src/test/lib/errors.test.ts` (`words the phone character rule instead of showing the regex`); `frontend/src/test/components/AppLayout.test.tsx` (`shows the full name in the header (issue #1252)`, `falls back to the username when the full name is empty (issue #1252)`); `frontend/src/test/pages/RegisterPage.test.tsx` (`prefills Name from the username until the name is edited`, `omits full_name when the name is cleared, so the API stores the username`); `frontend/src/test/lib/profileEdit.test.ts` (`sends only the changed name, trimmed`, `sends a cleared contact email and phone as null`)

**Out of scope.** SMS or any call to the phone number; a `department` field (the
obvious next column, same rules); avatars; mapping a directory attribute onto a profile
field; changing the login email or username; notification cache invalidation on a
profile write; refreshing a name that still equals an old username after a directory
sync renames the account (IAM-PROFILE-7).

### 8.19 Single sign-on (OpenID Connect)

**What it does.** On a deployment set to `AUTH_METHOD=oidc`, the login page offers a
"Sign in with" button that sends the browser to the identity provider; the provider
sends it back, auth signs the person in (creating their account on the first visit),
and the page trades a one-time cookie for the usual HERD tokens. An operator chooses
the mode on the config page (the `oidc` option of `AUTH_METHOD` and the OIDC group,
ADR 0016 phase 6, IAM-OIDC-41) or in `.env`, and the administrator handbook walks
through registering HERD at the provider. Auth reads `AUTH_METHOD` from its
environment, or from `config.json` once a save through the config service has made
that file outrank the environment (OPS-SET-1). The config service refuses a save that
auth would refuse (OPS-CONFIG-35): a value auth's settings cannot load, in any mode,
and in OIDC mode an OIDC setting that would leave single sign-on unavailable. After that
first save, the saved values outrank `.env`: an `OIDC_*` value changed in `.env` later
takes effect only for a setting saved blank (OPS-CONFIG-35). The gate's
OIDC stack phase refuses to run where a UI-saved
`config.json` exists, whatever it names. On every deployment whose `AUTH_METHOD` is not
`oidc`, the three single sign-on routes answer 404, and the only
visible effects are `GET /login-options` and, driven by it, the login page dropping its
Register link in LDAP mode (IAM-OIDC-24); a local-mode login page is unchanged once
the answer arrives, and shows the pending state of IAM-OIDC-28 until then. The flow
store and provisioning rules are IAM-OIDC-1 to IAM-OIDC-14 in section 4; the design is
[ADR 0016](../design/0016-oidc-single-sign-on.md).

When a person's sign-in is refused because their provider now names them differently,
a superadmin repairs the link through the API, with no UI page (issue #1399, decided by
the owner on 2026-11-18): after a planned `OIDC_ISSUER` change, one call moves every
identity under the old issuer to the new one; after the provider reissued one person's
subject, one call relinks that person's account to the new subject. Either way the
person's next sign-in lands in the account they already have, with its groups, grants,
and reservations, because the account id never changes. Neither route ever matches by
email (ADR 0016 D4 as built). The runbook is `docs/OPERATIONS.md`.

**Surfaces.** Routes `GET /login-options` (`services/auth/app/routers/auth.py`) and
`GET /oidc/login`, `GET /oidc/callback`, `POST /oidc/exchange`
(`services/auth/app/routers/oidc.py`); `POST /login` in OIDC mode. In the browser:
`frontend/src/pages/LoginPage.tsx`, `frontend/src/pages/OidcCompletePage.tsx` (route
`/login/sso`), `frontend/src/lib/sso.ts`, `frontend/src/api/auth.ts`
(`useLoginOptions`, `exchangeOidcHandoff`), `frontend/src/api/client.ts` (the refresh
skip list). Recovery: `POST /admin/federated-identities/rewrite-issuer` and
`PUT /users/{id}/federated-identity` (`services/auth/app/routers/federated_identities.py`,
`services/auth/app/services/federated_identity_service.py`,
`services/auth/app/schemas/federated_identity.py`).

**Rules.**

- **IAM-OIDC-15.** Outside OIDC mode, `GET /oidc/login`, `GET /oidc/callback`, and
  `POST /oidc/exchange` each answer 404 `Single sign-on is not enabled` with
  `Cache-Control: no-store`, before any query parameter, cookie, or body is read (a
  malformed body gets the 404, not a 422), with no database session opened and no
  cookie set. \
  Enforced in: `services/auth/app/routers/oidc.py` (`_SingleSignOnRoute`, `NOT_ENABLED_DETAIL`) \
  Pinned by: `services/auth/tests/test_oidc_routes.py` (`test_every_route_answers_404_outside_oidc_mode_before_reading_input`)
- **IAM-OIDC-16.** `GET /login-options` answers in every mode, unauthenticated, with
  `Cache-Control: no-store` and no database read: local mode `registration_open` true,
  `password_login` true, `sso` null; LDAP mode `registration_open` false,
  `password_login` true, `sso` null; OIDC mode `registration_open` false,
  `password_login` equal to `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN`, `sso` holding
  `provider_name` (`OIDC_PROVIDER_NAME`), also when the OIDC settings are incomplete.
  The break-glass setting changes nothing outside OIDC mode. \
  Enforced in: `services/auth/app/routers/auth.py` (`login_options`); `services/auth/app/schemas/auth.py` (`LoginOptionsResponse`, `SsoOptions`) \
  Pinned by: `services/auth/tests/test_login_options.py` (`test_login_options_per_mode`, `test_sso_is_offered_in_oidc_mode_even_with_incomplete_settings`, `test_login_options_is_public_and_ignores_a_bad_bearer`)
- **IAM-OIDC-17.** `GET /oidc/login` answers 302 to the provider's authorization URL
  (the parameters of ADR 0016, IdP-facing requests; `redirect_uri` is always
  `OIDC_REDIRECT_URI`, never derived from a request header), stores a `pending` flow
  row whose return path is the raw `next` as the flow store sanitizes it (IAM-OIDC-2),
  and sets `herd_oidc_flow` to a 43-character secret with HttpOnly, Secure,
  SameSite=Lax, Max-Age 600, no Domain, and the Path that is `OIDC_REDIRECT_URI`'s path
  minus `/callback`. That path may hold only RFC 3986 unreserved characters, `/`, and
  `%`; any other character makes `OIDC_REDIRECT_URI` invalid, since the Path attribute
  is written unquoted. With incomplete settings, a discovery failure, a `ValueError`
  from the flow store, or any other exception (logged once by class name, with no
  traceback or message), it answers 302 `/login?sso_error=unavailable` and sets no
  cookie. Every answer carries `Cache-Control: no-store`. \
  Enforced in: `services/auth/app/routers/oidc.py` (`oidc_login`, `_set_cookie`, `_log_unexpected`); `services/auth/app/config.py` (`oidc_cookie_path`, `oidc_configuration_problems`, `_REDIRECT_PATH_CHARACTERS`) \
  Pinned by: `services/auth/tests/test_oidc_routes.py` (`test_begin_redirects_to_the_provider_and_sets_the_flow_cookie`, `test_both_cookies_take_their_path_from_the_redirect_uri`, `test_begin_passes_the_raw_next_to_the_flow_store`, `test_begin_with_incomplete_settings_answers_unavailable`, `test_begin_when_discovery_fails_answers_unavailable`, `test_begin_maps_a_flow_store_value_error_to_unavailable`, `test_begin_catch_all_answers_unavailable_and_logs_the_class_only`, `test_begin_prunes_rows_expired_more_than_an_hour`, `test_no_url_is_derived_from_request_headers`); `services/auth/tests/test_oidc_settings.py` (`test_the_allowed_redirect_path_characters_are_exactly_the_set`, `test_each_refused_redirect_path_character_yields_no_cookie_path`, `test_a_semicolon_alone_is_refused_in_the_redirect_path`)
- **IAM-OIDC-18.** `GET /oidc/callback` always answers 302 with `Cache-Control:
  no-store` and a `Set-Cookie` clearing `herd_oidc_flow`, its `Location` the first
  matching row: a missing or empty `state`, a missing `herd_oidc_flow`, or a claim that
  fails (unknown state, expired row, wrong binding) gives `failed` and leaves the row
  as it was; after a claim, an `error` parameter gives `cancelled` when it is
  `access_denied` and `failed` otherwise; no `code` gives `failed`; an `iss` parameter
  that is present (empty included) and not exactly `OIDC_ISSUER` gives `failed`; the
  provider unavailable (`OidcUnavailableError`) gives `unavailable`; the provider's
  answer refused (`OidcRejectedError`) gives `failed`; provisioning refused or an
  inactive account gives `failed`; `complete_flow` answering False gives `failed`;
  success gives `/login/sso` and sets `herd_oidc_handoff` to a 43-character secret
  with HttpOnly, Secure, SameSite=Strict, Max-Age 60, and the same Path. The code is
  redeemed with the claimed row's verifier and nonce. Every failure after the claim
  moves the row to `failed`. Any other exception gives `unavailable`, fails a claimed
  row, and is logged once by class name only. The user id is read before
  `complete_flow`, which can expire the account's ORM instance. \
  Enforced in: `services/auth/app/routers/oidc.py` (`oidc_callback`, `_finish_claimed`, `_fail`) \
  Pinned by: `services/auth/tests/test_oidc_routes.py` (`test_full_sign_in_reaches_me_and_refresh`, `test_a_returning_login_reuses_the_account`, `test_the_claimed_flows_nonce_and_verifier_reach_redeem_code`, `test_callback_before_the_claim_answers_failed`, `test_a_second_begin_replaces_the_cookie_and_the_first_tab_fails`, `test_login_csrf_with_the_attackers_state_fails_in_the_victims_browser`, `test_a_replayed_callback_fails_and_never_redeems_the_code_twice`, `test_callback_error_and_code_rows`, `test_the_rfc_9207_iss_parameter_must_equal_the_issuer`, `test_provider_unavailable_after_the_claim_answers_unavailable`, `test_token_endpoint_refusals_answer_failed`, `test_every_id_token_refusal_answers_failed`, `test_at_hash_is_not_checked_by_decision`, `test_provisioning_refusals_answer_failed_and_link_nothing`, `test_an_inactive_linked_account_is_refused_at_the_callback`, `test_complete_flow_false_fails_the_row_and_answers_failed`, `test_the_user_id_is_read_before_complete_flow_can_expire_it`, `test_callback_catch_all_answers_unavailable_and_logs_the_class_only`)
- **IAM-OIDC-19.** A new `oidc` account's username follows the owner's option C: the
  configured username claim when it matches `^[A-Za-z0-9][A-Za-z0-9._@+-]{0,99}$` in
  full (ASCII only, a letter or digit first, 1 to 100 characters, no trailing
  newline), else the email when it does, else none. A first login with none is refused
  as `username_invalid` when a candidate was present (the claim or the email held as a
  string; the callback sets `username_unusable`), and as `username_missing` only when
  neither was, a case the email checks, which run first, always refuse earlier as
  `email_missing`. A returning login never reads it. The `name` claim cut to 200
  characters, or the username, is the full name passed to provisioning. \
  Enforced in: `services/auth/app/routers/oidc.py` (`federated_login_from_token`); `services/auth/app/services/auth_service.py` (`oidc_username`, `OIDC_USERNAME_PATTERN`, `_first_login_refusal`, `username_unusable`) \
  Pinned by: `services/auth/tests/test_oidc_provisioning.py` (`test_option_c_picks_the_claim_then_the_email_then_nothing`, `test_option_c_pattern_is_the_owners_allowlist`, `test_a_returning_login_ignores_the_username`, `test_username_unusable_selects_the_refusal_reason`, `test_username_unusable_is_ignored_when_the_username_fits`); `services/auth/tests/test_oidc_routes.py` (`test_option_c_username_over_http`, `test_federated_login_from_token_maps_every_field`, `test_option_c_mapping_table`, `test_provisioning_refusals_answer_failed_and_link_nothing`)
- **IAM-OIDC-20.** `POST /oidc/exchange` takes exactly `{}` sent with a JSON
  Content-Type (anything else is a 422, which consumes nothing) and consumes
  the `herd_oidc_handoff` cookie once, answering 200 with `access_token`,
  `refresh_token`, `token_type` `bearer`, and `next` (the stored, sanitized return
  path). It answers 401 `Single sign-on session expired; sign in again` when the cookie
  is missing, unknown, already exchanged, or expired, or its account is inactive, the
  last checked in the exchange's own conditional update and again on the reloaded
  account just before tokens are issued. Any other exception after the body is
  validated, before or after the handoff row is consumed, is logged once by class
  name only (no traceback, no message) and answers the same 401, with no token
  issued. The 200 and every 401 carry `Cache-Control: no-store` and clear the cookie;
  the 404 outside OIDC mode and a 422 come before the route's code and leave it. The
  tokens are an ordinary session: `GET /me` and `POST /refresh` accept them. \
  Enforced in: `services/auth/app/routers/oidc.py` (`oidc_exchange`, `_exchange_refused`); `services/auth/app/schemas/auth.py` (`OidcExchangeRequest`, `OidcExchangeResponse`) \
  Pinned by: `services/auth/tests/test_oidc_routes.py` (`test_full_sign_in_reaches_me_and_refresh`, `test_exchange_without_a_cookie_answers_401_and_clears_it`, `test_exchange_refusals_answer_401`, `test_exchange_refused_for_a_user_deactivated_after_the_callback`, `test_exchange_rechecks_the_user_after_the_handoff_is_consumed`, `test_exchange_catch_all_answers_401_and_logs_the_class_only`, `test_exchange_body_must_be_an_empty_json_object`, `test_exchange_accepts_a_charset_parameter`, `test_exchange_never_answers_a_next_outside_the_origin`)
- **IAM-OIDC-21.** In OIDC mode `POST /login` answers 401 `Invalid credentials` with
  `WWW-Authenticate: Bearer` for every account while `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN`
  is false, after one bcrypt against the dummy hash and with no database read. While
  it is true, it admits exactly an account found by exact email that is local, role
  superadmin, active, holds a password hash, and whose password verifies, and logs the
  admission at WARNING (`oidc_break_glass_login`); every other account gets the same
  401 after one bcrypt against the dummy hash, its own hash never checked, and a wrong
  password on the eligible account gets it after the one bcrypt against that account's
  own hash. So each answer costs exactly one bcrypt. Refresh and API-token exchange do
  not check the mode. \
  Enforced in: `services/auth/app/services/auth_service.py` (`authenticate_user`, `_authenticate_oidc_mode`, `_DUMMY_HASH`); `services/auth/app/routers/auth.py` (`login`) \
  Pinned by: `services/auth/tests/test_oidc_break_glass.py` (`test_switch_off_refuses_the_local_superadmin_without_reading_the_database`, `test_switch_on_admits_an_active_local_superadmin`, `test_switch_on_refuses_every_other_account_after_the_dummy_hash`, `test_switch_on_refuses_a_wrong_password_after_one_bcrypt_on_its_own_hash`, `test_switch_is_inert_in_local_mode`, `test_refresh_keeps_working_in_oidc_mode`)
- **IAM-OIDC-22.** At startup the lifespan logs, in OIDC mode only, one WARNING each for
  incomplete OIDC settings (naming the variables, never their values),
  `OIDC_REQUIRE_HTTPS=false`, and `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN=true`. \
  Enforced in: `services/auth/app/main.py` (`lifespan`); `services/auth/app/config.py` (`log_oidc_startup_warnings`) \
  Pinned by: `services/auth/tests/test_oidc_break_glass.py` (`test_lifespan_warns_about_break_glass_only_when_on_in_oidc_mode`); `services/auth/tests/test_oidc_settings.py` (`test_no_oidc_warning_fires_outside_oidc_mode`, `test_incomplete_settings_fire_one_warning_naming_the_variables_not_their_values`, `test_https_not_required_fires_its_warning`, `test_break_glass_on_fires_its_warning`)
- **IAM-OIDC-23.** No single sign-on route logs a secret or provider text: not the
  binding or handoff secret, `state`, `code`, `nonce`, the verifier, the authorization
  URL, an ID token or a `VerifiedIdToken`, the provider's or HERD's tokens, the
  `error`, `error_description`, or `iss` parameters, or a claim value. Refusals log a
  fixed `reason` and the flow id; the three catch-alls log an exception's class name
  only. \
  Enforced in: `services/auth/app/routers/oidc.py` (`_log_refusal`, `_log_unexpected`) \
  Pinned by: `services/auth/tests/test_oidc_routes.py` (`test_no_route_logs_the_authorization_url_or_a_verified_token`, `test_full_sign_in_reaches_me_and_refresh`)

- **IAM-OIDC-24.** The login page renders from the `GET /api/auth/login-options`
  answer alone: a `Sign in with {provider_name}` button exactly when `sso` is an object
  (`single sign-on` stands in for a `provider_name` that is not a non-blank string), the
  password form exactly when `password_login` is true, behind a collapsed
  `Administrator sign-in` disclosure (a button with `aria-expanded` and `aria-controls`)
  when `sso` is present too, and the Register link exactly when `registration_open` is
  true, so LDAP mode shows no Register link. On any failure with no answer confirmed
  before it (no answer within the client timeout of IAM-OIDC-28, a 404 from a backend
  without the route, a 5xx, a body that is not JSON, and a body that is not an object
  with boolean `password_login` and `registration_open`, an `sso` that is null, absent,
  or a non-array object, and at least one way to sign in), the page is exactly today's
  (ADR 0016 D10): the password form and the Register link, under the failure notice of
  IAM-OIDC-28. A confirmed answer stays up when a later background refetch fails. The
  local-mode answer renders exactly that fallback's markup without the notice. Behind
  the toggle the form's
  submit is a secondary button, so the page has one primary action; everywhere else it
  stays primary. `auth_method` is not read for rendering. The login-options read is not
  retried and never refetched in place (not on window focus, not on a network
  reconnect), so D10's fallback form stays put under a user filling it in, and a 401
  from it or from the handoff exchange never starts a token refresh: the refresh
  interceptor's skip list matches the request path's end against `/auth/refresh`,
  `/auth/login`, `/auth/logout`, `/auth/login-options`, and `/auth/oidc/exchange`, each
  on its own. \
  Enforced in: `frontend/src/lib/sso.ts` (`parseLoginOptions`, `loginPageView`, `settledLoginPageView`, `LEGACY_LOGIN_VIEW`, `DEFAULT_SSO_PROVIDER_NAME`); `frontend/src/pages/LoginPage.tsx` (`LoginPage`); `frontend/src/api/auth.ts` (`useLoginOptions`, `getLoginOptions`, `LOGIN_OPTIONS_PATH`); `frontend/src/api/client.ts` (`REFRESH_SKIP_PATHS`, `skipsRefresh`) \
  Pinned by: `frontend/src/test/lib/sso.test.ts` (`parseLoginOptions and loginPageView: the full input space`, `the backend's %s answer`, `refuses %s as an answer, so the page is today's`, `local mode renders exactly today's page`, `a failure with no confirmed answer is today's page (ADR 0016 D10)`, `a confirmed %s answer renders what it states, whether or not a later refetch failed`); `frontend/src/test/pages/LoginPageSso.test.tsx` (`keeps one primary action: the form's submit is secondary behind the toggle`, `leaves the submit primary wherever the form is not behind the toggle`, `local mode: today's form and the Register link, no single sign-on`, `LDAP mode: today's form with no Register link (registration answers 409 there)`, `OIDC mode, break-glass off: only the Sign in with button`, `OIDC mode, break-glass on: the button, and the password form behind a collapsed toggle`, `sso present %s, password_login %s, registration_open %s`, `on %s renders the failure notice above byte-for-byte today's page`, `today's page is the password form and the Register link, with no single sign-on`, `local mode's answer renders byte-for-byte today's page, without the failure notice`, `LDAP mode's answer differs from today's page by the Register line alone`, `today's page stays put under a user filling it in: no refetch on focus or on a network reconnect`, `a confirmed answer stays up when a background refetch fails`, `is a collapsed disclosure that reveals the password form it controls`, `opens and closes from the keyboard, keeps focus on itself, and the form follows it in tab order`, `the form behind it signs in exactly like today's form`); `frontend/src/test/api/sso.test.tsx` (`errors on %s, and is not retried`, `is not refetched when the window regains focus`, `is not refetched when the network reconnects`, `a 401 from it never triggers a token refresh`, `a 401 from it never triggers a token refresh, even with a stored session`); `frontend/src/test/api/client.test.ts` (`is exactly the sign-in, refresh, logout, login-options, and handoff exchange routes`, `a 401 from %s is passed through with no refresh`, `skipsRefresh(%s) is %s`, `a 401 from a route not on the list still refreshes and retries`)
- **IAM-OIDC-25.** The `Sign in with` button starts single sign-on with one top-level
  navigation (`window.location.assign`, never a request from the page) to exactly
  `/api/auth/oidc/login`, with no query: no `next` in v1, so the backend's `/topology`
  applies, and nothing from the page's URL or state is passed. The frontend never builds
  the provider's URL. The button is disabled while the config service reports the
  system unconfigured, like the form (IAM-UI-9), and the provider name renders as text. \
  Enforced in: `frontend/src/lib/sso.ts` (`SSO_LOGIN_URL`); `frontend/src/lib/topLevelNavigation.ts` (`navigateTopLevel`); `frontend/src/pages/LoginPage.tsx` (`LoginPage`) \
  Pinned by: `frontend/src/test/pages/LoginPageSso.test.tsx` (`starts the flow with one top-level navigation to the fixed begin route, never an XHR`, `is keyboard operable`, `is disabled while the system is unconfigured, like the form`, `renders the provider name as text, never as markup`)
- **IAM-OIDC-26.** When the login page's URL carries `sso_error`, it shows one toast
  with a fixed message and never the raw value: `cancelled` gives `Sign-in was
  cancelled.` (a neutral toast), `unavailable` gives `Single sign-on is unavailable right
  now. Try again later.`, and `failed` or any other value, empty included, gives `Single
  sign-on failed. If this continues, contact an administrator.` (error toasts). It then
  removes that parameter alone with a replace navigation, keeping the rest of the query,
  the hash, and the location state (the return path of IAM-UI-13), so Back and a reload
  do not show it again. The toast shows once per location even when React runs the
  effect twice, and whatever the login-options answer. \
  Enforced in: `frontend/src/lib/sso.ts` (`ssoErrorMessage`, `SSO_ERROR_PARAM`, `SSO_ERROR_CANCELLED`, `SSO_ERROR_UNAVAILABLE`, `SSO_ERROR_FAILED`); `frontend/src/pages/LoginPage.tsx` (`LoginPage`, `SSO_ERROR_TOAST_ID`) \
  Pinned by: `frontend/src/test/lib/sso.test.ts` (`are exactly the ADR's wording`, `maps %s to its own message`, `maps any other value, %j included, to the failed message and never echoes it`); `frontend/src/test/pages/LoginPageSso.test.tsx` (`%s shows its fixed message once`, `any other value (%j) shows the failed message and is never reflected into the page`, `removes only that parameter, with a replace, keeping the rest of the URL and the return-path state`, `does nothing without the parameter: no toast, no navigation`, `toasts once under StrictMode's double effect`, `shows the message even when /login-options fails`)
- **IAM-OIDC-27.** `/login/sso`, outside the app layout and under `GuestGuard`, posts
  exactly `{}` as JSON, with credentials, to `/api/auth/oidc/exchange` once per mount
  (a ref holds across React StrictMode's second effect and every re-render), with the
  15 s client timeout of `LOGIN_TIMEOUT_MS`. The server may already have consumed the
  handoff when that timeout fires; the user then sees the failed message and signs in
  again. A 200 whose body holds a non-empty `access_token` and `refresh_token` is a
  success; its `next` is kept only when IAM-UI-13's checks honor it, else `/topology`.
  On success the page records that path as its location's return path (state
  `{from: next, sub}`, a replace, where `sub` is the subject of the exchanged access
  token, never null, so `GuestGuard` honors the path only for that account), and once
  that has committed adopts the pair through the one function a password login uses
  (`setTokens`, then a refetch of the signed-in user), so `GuestGuard` replaces the page
  with the path. On any other outcome (a 401, any other status, no answer, a timeout, a
  body without the pair, an access token whose subject cannot be read) nothing is stored
  and the page replaces itself with `/login?sso_error=failed`. Either replace leaves the
  entry before `/login/sso` one Back away, and Back never posts again. An answer that
  arrives after the page unmounted (for example after another tab's sign-in made
  `GuestGuard` send the tab away) causes no navigation, no token adoption, and no
  message. No token or server text is written to a URL, the console, or the page. \
  Enforced in: `frontend/src/pages/OidcCompletePage.tsx` (`OidcCompletePage`); `frontend/src/api/auth.ts` (`exchangeOidcHandoff`, `adoptSignInTokens`, `OIDC_EXCHANGE_PATH`); `frontend/src/lib/sso.ts` (`parseOidcExchange`, `SSO_COMPLETE_PATH`, `SSO_EXCHANGE_FAILED_PATH`); `frontend/src/lib/login.ts` (`safeReturnPath`); `frontend/src/routes.tsx` (`appRouteElements`) \
  Pinned by: `frontend/src/test/pages/OidcCompletePage.test.tsx` (`shows a status line while the exchange runs`, `posts {} once with credentials, stores the pair like a password login, and replaces itself with next`, `refetches the signed-in user, as a password login does`, `spends the handoff exactly once under StrictMode's double effect and on re-render`, `navigates only within the app: next %j lands on /topology`, `on %s stores nothing and shows the failed message on the login page`, `an exchange that never answers is given up after 15 seconds as a failure`, `writes no token to a URL or the console, on success or failure`, `a visitor already signed in is sent on by GuestGuard and spends no handoff`, `records the return path bound to the exchanged token's account, never to any account`, `an access token whose account cannot be read is a failure that stores nothing`, `the review's race: another tab signs in while the exchange is in flight; its late %s changes nothing`, `after the page unmounts, a late %s causes no navigation, no token adoption, and no toast`, `a return path the flow recorded for one account is not honored for another`, `on %s the page replaces itself: Back lands on the page before it and never re-posts`); `frontend/src/test/lib/sso.test.ts` (`replaces %s with /topology`, `refuses an answer with %s`, `the completion page is never a return path (it sits under GuestGuard)`); `frontend/src/test/api/sso.test.tsx` (`posts exactly {} as JSON, with credentials, and returns the tokens and a safe next`, `rejects on %s with no server text in the error`, `stores the pair in shared storage, signs the tab in, and refetches the current user`); `frontend/src/test/routes.test.tsx` (`renders OidcCompletePage inside GuestGuard, outside AuthGuard and AppLayout`); `frontend/src/test/pages/pageScrollContainer.test.tsx` (`the outside-layout allowlist is exactly the pages the route table renders outside AppLayout`)
- **IAM-OIDC-28.** Until the `GET /api/auth/login-options` request settles, the login
  page renders no sign-in method (issue #1420): no password form, no `Sign in with`
  button, no `Administrator sign-in` toggle, and no Register link. It shows the card's
  header and version, the configuration link, and the unconfigured banner when the
  config service reports the system unconfigured (IAM-UI-9), with placeholder bars (the
  `Skeleton` component, hidden from assistive technology) in the form's place inside a
  `role="status"` `aria-live="polite"` region whose text is `Loading sign-in
  options...`; the bars take the local-mode form's height and Register line. The
  request is aborted after `LOGIN_OPTIONS_TIMEOUT_MS` (5 s), which ends in IAM-OIDC-24's
  fallback, today's page; it is sent even while the browser reports itself offline, so
  the page never waits on a query paused with no request. The answer replaces the
  pending state without moving focus. A second visit in the same page load renders an
  answer the query already holds at once, with no pending state; a second visit after a
  failure asks again and is pending until the answer. A signed-in visitor is sent on by
  `GuestGuard` before the page mounts, so the request is never sent. A timeout counts as
  a failure. When the page shows IAM-OIDC-24's fallback because the request failed
  (never for a confirmed answer, local mode's included), a `role="alert"` notice above
  the unchanged form says `Sign-in options could not be loaded.` and holds a `Try again`
  button, which refetches: the page shows the pending state again, then the answer or
  the fallback with the notice. Each attempt has the same 5 s limit, and repeated clicks
  send one request. Text typed into the fallback form survives a retry that fails again
  and one that confirms local or LDAP mode; a retry that confirms single sign-on keeps
  the email and drops the password, so it does not reappear behind the toggle. \
  Enforced in: `frontend/src/lib/sso.ts` (`settledLoginPageView`, `loginOptionsFailed`, `LOGIN_OPTIONS_FAILED_MESSAGE`); `frontend/src/pages/LoginPage.tsx` (`LoginPage`); `frontend/src/api/auth.ts` (`getLoginOptions`, `useLoginOptions`, `LOGIN_OPTIONS_TIMEOUT_MS`); `frontend/src/components/guards.tsx` (`GuestGuard`) \
  Pinned by: `frontend/src/test/lib/sso.test.ts` (`settledLoginPageView: pending, answered, and failed`, `no answer and no failure yet is the pending state, null: no sign-in method at all`, `loginOptionsFailed: the notice shows only for a failure with no confirmed answer`, `is the exact wording`, `%s: notice shown is %s`); `frontend/src/test/pages/LoginPageSso.test.tsx` (`LoginPage while /login-options is pending (issue #1420)`, `renders no sign-in method while the answer is pending`, `announces the pending state as a polite status, with the placeholder bars hidden from assistive technology`, `keeps the header, the version, and the configuration link while pending`, `shows the unconfigured banner while pending: it depends on the config service, not on the method`, `%s: nothing before the answer, then exactly what it states`, `OIDC mode, %s: the password form and the Register link are never in the document, from first render to the answer`, `does not move focus when the answer arrives: a focused configuration link keeps it`, `a request that never answers ends in the failure notice and today's page at the client timeout, not before`, `a signed-in visitor is sent on by GuestGuard before the page asks which method is active`, `a second visit in the same page load renders the cached answer at once, with no pending state`, `a second visit after a failure asks again, pending until the answer`, `the failure notice and Try again (issue #1420 review)`, `%s shows the notice and a Try again button above today's form`, `a browser offline at load still sends the request; its failure shows the notice`, `Try again goes back to pending, then renders the confirmed OIDC answer: form and Register gone, the button present`, `Try again that fails again returns to today's page with the notice`, `repeated clicks on Try again send one request`, `each retry gets the same client limit: a retry that never answers ends in the notice again`, `text typed into today's form survives a retry that fails again`, `a retry that confirms local mode keeps the email and the password`, `a retry that confirms single sign-on keeps the email but drops the password behind the toggle`); `frontend/src/test/api/sso.test.tsx` (`gives up after LOGIN_OPTIONS_TIMEOUT_MS, 5 seconds, so a hung request reaches the fallback`, `is sent even while the browser reports itself offline, so the page never waits on a paused query`); `tests/e2e/test_login_pending_playwright.py` (`test_no_sign_in_method_renders_until_login_options_answers`, `test_an_oidc_answer_never_lets_the_password_form_render`, `test_a_login_options_request_that_never_answers_falls_back_to_the_password_form`); `tests/e2e/test_oidc_login_playwright.py` (`test_sign_in_with_dex_lands_signed_in_and_logout_returns_to_the_button`)

- **IAM-OIDC-29.** The three recovery routes,
  `POST /admin/federated-identities/rewrite-issuer`, `PUT /users/{id}/federated-identity`,
  and `GET /users/{id}/federated-identity/candidates`, admit only a superadmin effective
  role (IAM-ROLE-5): 401 with no token, a bad token, or an inactive account; 403 for a
  user, an admin, and an admin claim on a superadmin account; decided before any account
  is read and before the body is validated, so a lower role gets the 403 whatever JSON
  it sends. Two exceptions, both by the order in which a route reads its body before its
  dependencies run (OPS-VALID-6 in `operations-and-observability.md`): a body that is
  not JSON answers 422 `json_invalid`, and a body holding a lone surrogate anywhere
  answers the shared 422, one `string_unicode` item at `["body"]`, each to any
  caller, with or without a token and whatever its role, the same body for any id,
  which says nothing about an account. All three answer in every
  `AUTH_METHOD`, so in OIDC mode the seeded local superadmin reaches them through the
  break-glass login (IAM-OIDC-21) or a superadmin API token exchanged at
  `POST /tokens/exchange`. \
  Enforced in: `services/auth/app/routers/federated_identities.py` (`_superadmin_only`, `rewrite_federated_issuer`, `relink_federated_identity`, `list_federated_relink_candidates`); `services/auth/app/dependencies/auth.py` (`require_role`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_only_a_superadmin_effective_role_may_call_either_route`, `test_the_role_gate_runs_before_the_body_is_validated_and_before_any_lookup`, `test_only_a_superadmin_may_read_candidates_and_the_gate_runs_before_the_lookup`, `test_a_body_that_is_not_json_is_a_422_before_the_role_gate`, `test_a_lone_surrogate_in_a_subject_is_the_shared_422_before_the_role_gate`, `test_both_routes_answer_in_every_auth_mode`, `test_a_break_glass_local_superadmin_can_sign_in_and_recover_in_oidc_mode`, `test_a_superadmin_api_token_minted_before_the_switch_can_recover_in_oidc_mode`)
- **IAM-OIDC-30.** The issuer rewrite takes exactly `old_issuer`, `new_issuer`, and
  `dry_run` (a JSON boolean, required). It answers 400 `The new issuer equals the old
  issuer` when the two strings are equal. Otherwise it counts the identities whose issuer
  is exactly `old_issuer` (`matched`; no trailing-slash, case, or whitespace
  normalization) and those whose subject already has an identity under `new_issuer`
  (`conflicts`), and lists the colliding subjects as account id pairs `{old_issuer_account_id,
  new_issuer_account_id}` (the holder under each issuer; ids only, no claim), at most 50,
  ordered by the two ids, with `collisions_truncated` true when there were more (owner
  decision B, 2026-11-18). A dry run answers 200 `{dry_run, matched, conflicts,
  rewritten: 0, collisions, collisions_truncated}` and writes nothing. A real run with
  any conflict answers 409 with `detail` the string `Rewrite refused: N federated
  identities would collide with an identity already under the new issuer; nothing was
  changed` (`identity` when N is 1) beside `conflicts`, `collisions`, and
  `collisions_truncated`, and writes nothing; otherwise one UPDATE gives every
  matched identity `new_issuer`, keeping its subject, account, row id, `created_at`, and
  `last_login_at`, and it answers 200 with `rewritten` the rows changed (0 when nothing
  matched). No other identity changes. \
  Enforced in: `services/auth/app/routers/federated_identities.py` (`rewrite_federated_issuer`, `ISSUER_UNCHANGED_DETAIL`, `rewrite_conflict_detail`); `services/auth/app/services/federated_identity_service.py` (`rewrite_issuer`, `_count_matched`, `_count_conflicts`, `_list_collisions`, `COLLISIONS_LIST_CAP`); `services/auth/app/schemas/federated_identity.py` (`IssuerRewriteRequest`, `IssuerRewriteResponse`, `IssuerRewriteConflictResponse`, `CollisionPair`) \
  Pinned by: `services/auth/tests/test_federated_identity_service.py` (`test_rewrite_moves_exactly_the_old_issuers_rows_and_keeps_everything_else`, `test_rewrite_compares_the_exact_string_with_no_trailing_slash_normalization`, `test_dry_run_counts_and_writes_nothing`, `test_a_conflict_refuses_the_whole_rewrite_with_its_count`, `test_a_subject_under_a_third_issuer_is_not_a_conflict`, `test_rewrite_of_nothing_answers_zero`); `services/auth/tests/test_federated_identity_routes.py` (`test_rewrite_dry_run_then_write_answer_the_counts`, `test_rewrite_with_a_conflict_is_refused_409_with_the_count_and_changes_nothing`, `test_rewrite_to_the_same_issuer_is_refused_400`, `test_rewrite_body_refusals_are_422_with_the_auth_shape`, `test_the_collision_list_is_capped_with_a_flag_and_the_total`); `services/auth/tests/test_federated_identity_live_pg.py` (`test_rewrite_on_a_used_ledger_moves_only_its_own_exact_issuer`)
- **IAM-OIDC-31.** The relink takes either `issuer` and `subject`, or the `candidate_id`
  of one of the named account's live relink candidates (IAM-OIDC-36), exactly one of the
  two forms, and makes that pair the one identity of the account. It answers 404 `User
  not found` for an unknown id, 404 `Relink candidate not found for this account` for a
  candidate id that is unknown, expired, or another account's,
  409 `Only a single sign-on account can be linked to an identity` for an account whose
  `auth_source` is not `oidc` (a local or LDAP account, the superadmin included, is never
  linked), and 409 `This identity is already linked to another account` when another
  account holds the pair; each writes nothing. When the account already holds exactly
  that pair it answers 200 and writes nothing. Otherwise it replaces the account's
  identity (a new row id, a new `created_at`, no `last_login_at`) in one transaction and
  answers 200 `{user_id, issuer, subject, created_at, last_login_at}`; the same
  transaction deletes every relink candidate of the account, the one used included,
  whichever form named the pair. The account's id,
  email, username, role, and every other row are unchanged, so no other service sees
  the change. It never reads an email or a claim: the superadmin names the account and
  the pair. \
  Enforced in: `services/auth/app/routers/federated_identities.py` (`relink_federated_identity`, `USER_NOT_FOUND_DETAIL`, `NOT_OIDC_DETAIL`, `IDENTITY_TAKEN_DETAIL`, `CANDIDATE_NOT_FOUND_DETAIL`); `services/auth/app/services/federated_identity_service.py` (`relink_identity`, `_holder_of`, `RelinkRefused`, `IdentityView`); `services/auth/app/schemas/federated_identity.py` (`FederatedIdentityLinkRequest`, `FederatedIdentityResponse`) \
  Pinned by: `services/auth/tests/test_federated_identity_service.py` (`test_relink_replaces_the_identity_and_keeps_the_account_id`, `test_relink_reports_which_half_changed`, `test_relink_to_the_pair_already_held_writes_nothing`, `test_relink_gives_an_oidc_account_without_an_identity_one`, `test_relink_refuses_every_account_that_is_not_oidc`, `test_relink_refuses_the_local_superadmin`, `test_relink_refuses_an_unknown_account`, `test_relink_refuses_a_pair_another_account_holds`, `test_relink_takes_exactly_one_form_of_target`); `services/auth/tests/test_federated_identity_routes.py` (`test_relink_answers_the_new_identity_and_keeps_the_account`, `test_relink_refusals`, `test_relink_body_refusals_are_422`, `test_a_candidate_of_another_account_is_refused_and_changes_nothing`, `test_a_candidate_expires_after_24_hours`, `test_story_relink_by_candidate_then_the_next_login_succeeds`, `test_a_typed_relink_also_discards_the_accounts_candidates`); `services/auth/tests/test_federated_identity_live_pg.py` (`test_a_relink_refused_as_taken_on_postgres_keeps_the_old_identity`)
- **IAM-OIDC-32.** Every issuer and subject either route takes passes exactly the
  predicate a login's identity key passes (IAM-OIDC-13): a string that is not blank, at
  most 255 characters, with no Cc or Cs character; nothing is trimmed or normalized, so
  a value with edge spaces is stored as sent. Any other value, an unknown key, and a
  `dry_run` that is not a JSON boolean are a 422 in the auth shape (`{type, loc, msg}`),
  the predicate's refusal with the fixed message `must be a non-blank string of at most
  255 characters with no control character`. A lone surrogate (a Cs character) sent as
  a JSON escape never reaches the predicate: the shared body check refuses the body
  first, with one `string_unicode` item at `["body"]` (OPS-VALID-6); the predicate still refuses
  one that reaches the schema another way. A relink body with both forms, neither, or half
  a pair is a 422 `relink_target` at `["body"]` with the message `send either issuer and
  subject, or candidate_id, and not both`; a null counts as absent. \
  Enforced in: `services/auth/app/services/auth_service.py` (`identity_key_part_ok`, `_identity_key_refusal`, `ISSUER_MAX_LENGTH`); `services/auth/app/schemas/federated_identity.py` (`IDENTITY_KEY_MESSAGE`, `RELINK_TARGET_MESSAGE`, `Issuer`, `Subject`, `FederatedIdentityLinkRequest`) \
  Pinned by: `services/auth/tests/test_federated_identity_service.py` (`test_the_routes_accept_exactly_the_identity_keys_a_login_accepts`, `test_identity_key_bounds_are_the_column_widths`, `test_the_predicate_itself_still_refuses_a_lone_surrogate`); `services/auth/tests/test_federated_identity_routes.py` (`test_rewrite_body_refusals_are_422_with_the_auth_shape`, `test_relink_body_refusals_are_422`, `test_relink_accepts_a_subject_at_the_column_width_with_inner_spaces`, `test_the_relink_takes_exactly_one_of_the_pair_and_a_candidate_id`, `test_a_lone_surrogate_in_a_subject_is_the_shared_422_before_the_role_gate`)
- **IAM-OIDC-33.** Every call to a recovery route that passes the role check writes one
  log line from `app.routers.federated_identities` with `action` (`oidc_issuer_rewrite`,
  `oidc_identity_relink`, or `oidc_relink_candidates_read`), `outcome`, and `caller_id`,
  plus: for a rewrite the counts and `old_issuer_fingerprint` and
  `new_issuer_fingerprint`; for a relink the target `user_id`, `via` (`pair` or
  `candidate`), the `candidate_id`, whether the issuer and the subject changed,
  `old_fingerprint` and `new_fingerprint` (IAM-OIDC-38) of the pairs before and after,
  and `candidates_discarded`; for a read the target, the live count, and
  `captured_total`. Writes and every relink or rewrite refusal but the 400 log at
  WARNING; a dry run, an unchanged relink, the 400, and every read at INFO. No line holds
  an issuer, a subject, an email, or a token. A
  database error answers 500 `Federated identity change failed` and is logged once at
  ERROR with the exception's class name only, no message or traceback. \
  Enforced in: `services/auth/app/routers/federated_identities.py` (`_audit`, `_store_failed`, `REWRITE_ACTION`, `RELINK_ACTION`, `CANDIDATES_READ_ACTION`, `STORE_FAILED_DETAIL`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_rewrite_dry_run_then_write_answer_the_counts`, `test_rewrite_with_a_conflict_is_refused_409_with_the_count_and_changes_nothing`, `test_relink_answers_the_new_identity_and_keeps_the_account`, `test_relink_refusals`, `test_a_database_error_answers_a_fixed_500_logged_by_class_name_only`, `test_the_route_constants_are_the_specified_wording`, `test_audit_lines_carry_fingerprints_and_never_the_pairs`)
- **IAM-OIDC-34.** After any interleaving of the recovery routes with each other and with
  sign-ins, each account has at most one identity and no two accounts share an (issuer,
  subject): the unique constraints judge. A rewrite whose UPDATE meets an identity a
  first login committed after the count is rolled back whole and answers the 409 of
  IAM-OIDC-30 with a recount; a relink whose insert loses the pair to another writer is
  rolled back whole (the account keeps its old identity) and answers the
  `already linked` 409. On Postgres the relink locks the account's row `FOR UPDATE`
  before it reads, so relinks of one account apply one after another and the last
  wins; on SQLite the lock is a no-op. \
  Enforced in: `services/auth/app/services/federated_identity_service.py` (`rewrite_issuer`, `relink_identity`, `IssuerRewriteConflict`); `services/auth/app/models/federated_identity.py` (`FederatedIdentity`) \
  Pinned by: `services/auth/tests/test_federated_identity_service.py` (`test_rewrite_that_loses_to_an_insert_after_its_count_is_refused_and_writes_nothing`, `test_relink_that_loses_to_an_insert_after_its_check_is_refused_as_taken`); `services/auth/tests/test_federated_identity_live_pg.py` (`test_rewrite_after_a_first_login_committed_a_colliding_pair_writes_nothing`, `test_a_rewrite_and_a_colliding_first_login_released_together_keep_the_invariant`, `test_concurrent_relinks_of_many_accounts_to_one_pair_have_exactly_one_winner`, `test_concurrent_relinks_of_one_account_apply_in_turn`)
- **IAM-OIDC-35.** A sign-in refused after an `OIDC_ISSUER` change (its issuer unknown,
  its email held by the person's own account) signs in to that same account once the
  rewrite has moved the identity; a sign-in refused because the provider reissued the
  person's subject signs in to that same account once the relink names the new
  subject, and the old subject is refused from then on. A provider account that holds
  the person's email under any other subject is refused before and after either
  route, also when its refused attempt left a candidate, until a superadmin relink names
  that candidate; a relink by the person's own candidate makes their next sign-in land
  in the account. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`); `services/auth/app/services/federated_identity_service.py` (`rewrite_issuer`, `relink_identity`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_story_an_issuer_change_is_refused_then_recovered_by_the_rewrite`, `test_story_a_reissued_subject_is_refused_then_recovered_by_the_relink`, `test_story_a_provider_account_with_the_victims_email_never_gets_the_account`, `test_story_the_rewrite_is_refused_when_a_returning_user_was_provisioned_twice`, `test_story_relink_by_candidate_then_the_next_login_succeeds`, `test_story_a_planted_candidate_never_links_without_the_superadmin`); `services/auth/tests/test_oidc_service_live.py` (`test_an_issuer_change_is_refused_by_dex_sign_in_then_recovered_by_the_rewrite`, `test_a_reissued_subject_is_refused_by_dex_sign_in_then_recovered_by_the_relink`, `test_a_refused_dex_sign_in_leaves_a_candidate_and_a_relink_by_it_recovers_the_account`); `tests/integration/test_oidc_auth.py` (`test_an_issuer_change_is_refused_then_recovered_by_the_rewrite`, `test_a_reissued_subject_is_refused_then_recovered_by_the_relink`, `test_a_refused_sign_in_leaves_a_candidate_and_a_relink_by_it_recovers`)
- **IAM-OIDC-36.** When a first login is refused as `email_taken` and exactly one account
  holds that email (compared with the database's `lower()`) and it is an `oidc` account
  whose role is not superadmin, the refused (issuer, subject) is kept as a relink
  candidate against that account (owner decision A, 2026-11-18); no other refusal, no
  username-only collision, no local, LDAP, or superadmin holder, and no successful login
  leaves one. A new pair gets `created_at` now, an expiry 24 hours later
  (`CANDIDATE_TTL`), `attempts` 1, and adds one to the account's `captured_total`, which
  never goes down; a pair the account already has bumps only `attempts` and
  `last_seen_at`. Each capture first deletes expired candidates, then keeps the newest 5
  of the account (`CANDIDATES_PER_ACCOUNT`) and the newest 1000 in the table
  (`CANDIDATES_GLOBAL_CAP`), the oldest deleted. Captures run under one
  transaction-scoped advisory lock, so the caps and the counts hold between concurrent
  refusals on Postgres. The capture runs after the refusal is decided and logged, in its
  own transaction: the login answers exactly the refusal it would have, and a capture
  failure is rolled back and logged once at WARNING (`oidc_relink_candidate_capture_failed`)
  with the exception's class name only. Nothing links from a candidate. Limits, by
  decision (ADR 0016 D4 as built): the refusal answers the same redirect but not in the
  same time (second review, PostgreSQL 16 medians: 2.8 ms for a local holder, about
  5.1 ms for an `oidc` holder and a repeated pair, 7.2 ms for a new pair), so a refused
  caller, already authenticated at the provider with that email, can infer that it
  belongs to an ordinary `oidc` account and whether a candidate was newly stored; the
  global cap evicts the oldest rows of the whole table, so someone able to assert the
  emails of 200 or more `oidc` accounts can flush other accounts' candidates (denial of
  recovery only, visible in `captured_total`); expired rows are deleted only when a
  later capture runs, bounded meanwhile by the caps; a token with no `email_verified`
  claim is captured like a verified one. \
  Enforced in: `services/auth/app/services/auth_service.py` (`resolve_federated_user`, `_capture_relink_candidate`); `services/auth/app/services/federated_identity_service.py` (`capture_relink_candidate`, `_oidc_holder_of_email`, `_evict_beyond`, `_CAPTURE_LOCK_KEY`); `services/auth/app/models/federated_relink_candidate.py` (`CANDIDATE_TTL`, `CANDIDATES_PER_ACCOUNT`, `CANDIDATES_GLOBAL_CAP`, `FederatedRelinkCandidate`, `FederatedRelinkCaptureTotal`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_a_refusal_on_an_oidc_accounts_email_captures_a_candidate`, `test_no_candidate_when_the_email_holder_is_not_an_ordinary_oidc_account`, `test_no_candidate_for_a_username_only_collision_or_any_other_refusal`, `test_no_candidate_when_the_login_succeeds`, `test_a_repeated_pair_is_one_candidate_with_more_attempts`, `test_a_candidate_expires_after_24_hours`, `test_the_per_account_cap_keeps_the_newest_five_and_the_total_keeps_counting`, `test_the_global_cap_drops_the_oldest_candidates_in_the_table`, `test_a_capture_failure_never_changes_the_refusal`, `test_story_a_planted_candidate_never_links_without_the_superadmin`); `services/auth/tests/test_federated_identity_live_pg.py` (`test_concurrent_captures_of_distinct_pairs_keep_the_cap_and_count_every_pair`, `test_concurrent_captures_of_one_pair_are_one_candidate`)
- **IAM-OIDC-37.** `GET /users/{id}/federated-identity/candidates` answers 200
  `{user_id, captured_total, candidates}`, the account's unexpired candidates newest
  first, each `{id, issuer, fingerprint, created_at, last_seen_at, expires_at,
  attempts}`, where `fingerprint` is the pair's fingerprint (IAM-OIDC-38) and the subject
  itself is never returned; 404 `User not found` for an unknown id and 409 `Only a single
  sign-on account can be linked to an identity` for a local or LDAP account. It writes
  nothing. \
  Enforced in: `services/auth/app/routers/federated_identities.py` (`list_federated_relink_candidates`); `services/auth/app/services/federated_identity_service.py` (`list_relink_candidates`, `CandidateView`, `CandidateList`); `services/auth/app/schemas/federated_identity.py` (`RelinkCandidateResponse`, `RelinkCandidateListResponse`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_a_refusal_on_an_oidc_accounts_email_captures_a_candidate`, `test_no_candidate_when_the_login_succeeds`, `test_only_a_superadmin_may_read_candidates_and_the_gate_runs_before_the_lookup`, `test_a_candidate_expires_after_24_hours`)
- **IAM-OIDC-38.** A fingerprint is the first 16 hex characters of HMAC-SHA256 over the
  JSON list of its values (`[issuer]` for an issuer, `[issuer, subject]` for a pair),
  keyed by HMAC-SHA256 of the fixed context `herd-auth/oidc-identity-fingerprint/v1`
  under `AUTH_SECRET_KEY` (owner decision C, 2026-11-18). The derived key is never the
  JWT signing key itself; a different `AUTH_SECRET_KEY` gives different fingerprints. \
  Enforced in: `services/auth/app/services/federated_identity_service.py` (`identity_fingerprint`, `FINGERPRINT_CONTEXT`, `FINGERPRINT_HEX_LENGTH`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_the_fingerprint_is_a_truncated_hmac_under_a_key_derived_from_the_jwt_secret`, `test_audit_lines_carry_fingerprints_and_never_the_pairs`)
- **IAM-OIDC-39.** A returning login writes `last_login_at` with one conditional update
  naming the identity row as the login read it (its id, account, issuer, and subject);
  when that matches no row, because a relink or an issuer rewrite committed in between,
  the login is refused as `identity_changed` and nothing is issued (review finding 5 of
  issue #1399). Neither route revokes a session: tokens issued before it live out their
  lifetimes. \
  Enforced in: `services/auth/app/services/auth_service.py` (`_returning_federated_login`) \
  Pinned by: `services/auth/tests/test_federated_identity_routes.py` (`test_a_login_in_flight_when_a_relink_commits_is_refused`, `test_reactivating_an_account_restores_its_refresh_tokens`); `services/auth/tests/test_federated_identity_service.py` (`test_a_login_in_flight_when_a_rewrite_commits_is_refused`); `services/auth/tests/test_federated_identity_live_pg.py` (`test_a_login_in_flight_when_a_relink_commits_is_refused_on_postgres`)
- **IAM-OIDC-40.** Every provider body auth reads is bounded in bytes as well as in time
  (issue #1396): discovery and the token endpoint's answer at 1 MiB
  (`DISCOVERY_MAX_BYTES`, `TOKEN_RESPONSE_MAX_BYTES`), the JWKS at 256 KiB
  (`JWKS_MAX_BYTES`), fixed constants like the timeouts (ADR 0016 D8). Each request asks
  for `Accept-Encoding: identity` and its body is read as a stream of raw bytes, never
  decoded: a `Content-Encoding` other than identity refuses as `<prefix>_encoded`; a
  `Content-Length` that is a decimal count over the ceiling refuses as
  `<prefix>_too_large` before any byte is read; and more bytes than the ceiling refuse as
  `<prefix>_too_large` whatever the header says (absent, smaller, not a count), so at
  most the ceiling of body bytes, plus the one transport read in hand, is held. The
  prefixes are `discovery`, `jwks`, and `token`; each is `OidcUnavailableError`
  (`sso_error=unavailable`), logged with the ceiling as `max_bytes`, and never cached.
  Only a 200 body is read, and for the token endpoint also a 4xx body, which the status
  alone refuses as `token_refused`: one it cannot read is logged with the error code
  `other`. A JWKS whose `keys` list holds more than 100 entries (`JWKS_MAX_KEYS`)
  refuses as `jwks_too_many_keys` before any key is constructed. \
  Enforced in: `services/auth/app/services/oidc_service.py` (`_read_body`, `_declares_more_than`, `_get_json`, `_fetch_jwks`, `_exchange_code`, `_oauth_error_code`, `DISCOVERY_MAX_BYTES`, `TOKEN_RESPONSE_MAX_BYTES`, `JWKS_MAX_BYTES`, `JWKS_MAX_KEYS`) \
  Pinned by: `services/auth/tests/test_oidc_service.py` (`test_the_response_bounds_are_the_issue_values`, `test_a_body_at_the_ceiling_is_read_and_one_byte_over_is_refused`, `test_a_body_read_at_the_ceiling_is_held_once`, `test_a_body_over_the_ceiling_is_refused_whatever_its_length_header_says`, `test_a_body_at_the_ceiling_is_read_whatever_its_length_header_says`, `test_a_declared_length_over_the_ceiling_is_refused_before_the_body_is_read`, `test_a_compressed_body_is_refused_and_never_decoded`, `test_an_identity_content_encoding_is_read`, `test_every_provider_request_asks_for_an_unencoded_body`, `test_a_token_refusal_whose_body_is_refused_is_still_token_refused`, `test_a_token_refusal_at_the_ceiling_still_reports_its_code`, `test_a_non_200_body_is_never_read`, `test_a_jwks_of_exactly_the_key_bound_is_accepted`, `test_a_jwks_over_the_key_bound_is_refused_before_any_key_is_built`); `services/auth/tests/test_oidc_routes.py` (`test_begin_when_discovery_fails_answers_unavailable`, `test_provider_unavailable_after_the_claim_answers_unavailable`)
- **IAM-OIDC-41.** The config page offers the mode and every setting auth reads for it
  (ADR 0016 phase 6): `AUTH_METHOD`'s options are exactly auth's `AuthMethod` values,
  `local`, `ldap`, and `oidc`, and the OIDC group holds exactly one field for each
  `oidc_*` field of auth's Settings, twelve, with auth's default, a dropdown of auth's
  values for `OIDC_ID_TOKEN_ALGORITHM` and of `true` and `false` for the two booleans,
  and `OIDC_CLIENT_SECRET` as the group's one secret (a password input, answered as
  `********`, OPS-CONFIG-10 and OPS-CONFIG-11). A setting added to either side alone
  fails the comparison, which runs auth's own Settings in a subprocess. Compose passes
  every schema key to the config service through an explicit line: `${KEY:-default}`
  with the schema's default where the schema has one, and `${KEY}` or `${KEY:-}` (both
  pass an empty value) where it has none. In every compose file of the repository that
  sets `AUTH_METHOD` or an `OIDC_*` key for the config service or auth, the config
  service's line for each of those keys equals auth's. So the first-boot copy and the
  editor see the values `.env` sets, and OPS-CONFIG-35 judges the values auth runs with;
  `.env.example` and `docs/ENV_VARS.md` carry each OIDC key with the schema's default. \
  Enforced in: `services/config/app/config_schema.py` (`CONFIG_SCHEMA`); `docker-compose.yml` (`OIDC_ISSUER`, `OIDC_CLIENT_SECRET`, `OIDC_BREAK_GLASS_LOCAL_SUPERADMIN`) \
  Pinned by: `services/config/tests/test_oidc_settings.py` (`test_the_schema_oidc_keys_are_exactly_auths_oidc_settings`, `test_auth_method_offers_exactly_auths_methods`, `test_each_oidc_field_has_auths_type_default_and_secret_marking`, `test_the_client_secret_is_the_one_secret_oidc_field`, `test_compose_passes_every_schema_key_to_the_config_service`, `test_the_compose_default_check_refuses_each_wrong_shape`, `test_the_compose_scan_finds_the_base_file`, `test_compose_passes_the_config_service_auths_line_for_each_judged_key`, `test_the_sharing_check_refuses_a_line_that_differs_from_auths`, `test_env_example_and_env_vars_document_each_oidc_key_with_its_default`); `services/config/tests/test_oidc_settings_routes.py` (`test_the_schema_offers_oidc_and_the_oidc_group`, `test_every_secret_field_reads_back_masked`); `frontend/src/test/pages/ConfigPageOidc.test.tsx` (`offers oidc as a method and renders the OIDC group after LDAP's`, `renders the client secret as a password input that shows the mask, never a value`, `submits the chosen method, every OIDC value, the defaults, and the untouched mask`); `tests/e2e/test_config_playwright.py` (`test_config_oidc_group_saves_inert_values_and_refuses_an_incomplete_oidc_choice`)

**Out of scope.** The live and stack-level tests (phase 5a's live service suite against
the Dex lab; phase 5b's integration, load, and browser tests against a stack whose auth
the gate recreates in OIDC mode) are described in `docs/specs/TESTING.md`, not here;
the config page's own rules for these settings (`operations-and-observability.md`,
OPS-CONFIG-35). Login CSRF by an attacker who can write a cookie for
HERD's host, such as a sibling subdomain, is not closed (ADR 0016 D11).

### 8.20 Password hashing

**What it does.** A local account's password is stored as a bcrypt hash, written at
registration and by the first-startup seed and checked at login (local mode and the
OIDC break-glass). Until issue #1355 this went through passlib 1.7.4's
`CryptContext(schemes=["bcrypt"], deprecated="auto")`; it now calls bcrypt directly,
and every rule below is what passlib did, kept so that every stored hash keeps exactly
the passwords it accepted. A table of 802 decisions passlib made, recorded by running
it on the pre-#1355 commit, is replayed by the tests
(`services/auth/tests/data/passlib_1_7_4_fixtures.json` and its generator).

**Surfaces.** `services/auth/app/services/passwords.py` (`hash_password`,
`verify_password`), called through `get_password_hash` and `verify_password` in
`services/auth/app/services/auth_service.py`.

**Rules.**

- **IAM-HASH-1.** `verify_password` accepts exactly the (password, stored hash) pairs
  passlib accepted and answers False for every other pair, including every pair on
  which passlib raised; it never raises. One departure, by decision (issue #1425): a
  hash above the cost ceiling of IAM-HASH-4, which passlib checked, is refused. No
  hash HERD or passlib wrote and no recorded passlib decision is above the ceiling. \
  Enforced in: `services/auth/app/services/passwords.py` (`verify_password`, `_usable_hash`, `_password_bytes`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_every_legacy_passlib_decision_is_kept`, `test_the_legacy_table_came_from_the_production_passlib_configuration`, `test_login_with_a_hash_passlib_stored_decides_as_passlib_did`, `test_every_cost_above_the_ceiling_is_refused_after_one_dummy_check`)
- **IAM-HASH-2.** The password is encoded as UTF-8 and only its first 72 bytes reach
  bcrypt, on hashing and on checking: two passwords match exactly when their first 72
  UTF-8 bytes are equal, also when the cut falls inside a multi-byte character. So a
  password of up to 72 characters can be longer than 72 bytes and is hashed and checked
  on its first 72 (30 four-byte characters sign in with their first 18). This is
  passlib's silent truncation made explicit (bcrypt 5 raises on longer input); whether
  registration should instead refuse a password over 72 bytes is open for the owner
  (issue #1355). \
  Enforced in: `services/auth/app/services/passwords.py` (`_password_bytes`, `BCRYPT_MAX_BYTES`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_two_passwords_match_exactly_when_their_first_72_utf8_bytes_match`, `test_bcrypt_never_receives_more_than_the_first_72_bytes`, `test_a_30_character_password_over_72_bytes_registers_and_signs_in_on_its_first_72_bytes`)
- **IAM-HASH-3.** A password holding a NUL character (anywhere, also past byte 72),
  longer than 4096 UTF-8 bytes, or not encodable as UTF-8 is refused, as passlib refused
  it: `hash_password` raises ValueError and `verify_password` answers False. The rule
  is defined once, as `validate_password`, whose ValueError messages are fixed and hold
  no part of the password (issue #1426). Registration applies it before hashing, so a
  refused password there is a 422 (IAM-REG-2); the seed applies registration's rules
  and logs the refusal without creating an account (IAM-BOOT-3). A login with a NUL is the 401 `Invalid credentials` (under passlib it was
  a 500); a login with a lone surrogate never reaches the check (IAM-LOGIN-5), and no
  password a request sends to hashing reaches 4096 bytes: registration, local login,
  and the break-glass login take at most 72 characters (IAM-REG-2, IAM-LOGIN-6). \
  Enforced in: `services/auth/app/services/passwords.py` (`validate_password`, `_encoded_password`, `_password_bytes`, `MAX_PASSWORD_BYTES`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_a_refused_password_never_hashes`, `test_a_refused_password_is_false_after_one_dummy_check`, `test_a_refused_password_against_a_good_hash_logs_nothing`, `test_4096_bytes_is_still_accepted`, `test_a_password_passlib_refused_to_hash_is_still_refused`, `test_a_login_with_a_nul_password_is_401_not_500`); `services/auth/tests/test_password_input_validation.py` (`test_validate_password_refuses_a_nul_anywhere_with_the_pinned_message`, `test_validate_password_refuses_the_rest_with_a_message_that_holds_no_input`, `test_validate_password_returns_an_honest_password_unchanged`); `services/auth/tests/test_main.py` (`test_seed_superadmin_refuses_a_value_registration_refuses`)
- **IAM-HASH-4.** A stored hash is usable when it reads `$<ident>$<cost>$` followed by a
  22-character salt and a 31-character checksum in bcrypt's alphabet, with ident `2`,
  `2a`, `2b`, or `2y` and a two-digit cost from 04 to 14, the ceiling `MAX_VERIFY_COST`
  (issue #1425: each cost step doubles the work, and passlib's top of 31 held the event
  loop about 31 hours per login). `$2x$`, a well-formed hash at cost 15 to 31, and every
  other value (NULL, empty, garbage, truncated, another scheme) are unusable: bcrypt
  never runs on such a hash, and the answer is False
  after one check against the dummy hash, with one WARNING `Stored password hash is not
  a usable bcrypt hash` that holds neither the hash nor the password. A login against an
  unusable hash is the 401 `Invalid credentials` (under passlib it was a 500). A `$2$`
  hash is checked as passlib emulated it, with the password repeated to 72 bytes: the
  new code checks it under `$2a$`, where passlib on bcrypt 4.0.1 used its fallback
  ident `$2b$`, and the result is the same because `$2a$` and `$2b$` differ only for
  inputs over 72 bytes, which never reach bcrypt here (IAM-HASH-2). The unused low bits
  of the final salt and checksum characters are cleared before the check, as passlib
  did. \
  Enforced in: `services/auth/app/services/passwords.py` (`_usable_hash`, `_STORED_HASH`, `MAX_VERIFY_COST`, `_clear_low_bits`, `UNUSABLE_HASH_MESSAGE`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_an_unusable_stored_hash_is_false_after_one_dummy_check`, `test_a_bcrypt_error_on_an_admitted_hash_is_false_after_one_dummy_check`, `test_a_login_against_an_unusable_stored_hash_is_401_not_500`, `test_every_legacy_passlib_decision_is_kept`, `test_the_cost_ceiling_is_14_and_admits_every_hash_herd_writes`, `test_every_cost_above_the_ceiling_is_refused_after_one_dummy_check`, `test_a_hash_at_the_ceiling_is_checked_unchanged_at_its_own_cost`, `test_a_login_against_a_hash_above_the_cost_ceiling_is_the_wrong_password_401`); `services/auth/tests/test_oidc_break_glass.py` (`test_switch_on_refuses_a_superadmin_hash_above_the_cost_ceiling_at_dummy_cost`)
- **IAM-HASH-5.** Every `verify_password` call runs exactly one bcrypt computation:
  against the stored hash, at that hash's own cost, when it is usable and the password is
  acceptable, else against `DUMMY_HASH`. The dummy hash is made by `hash_password`, so it
  has the ident and cost of every new hash. \
  Enforced in: `services/auth/app/services/passwords.py` (`verify_password`, `_refuse_after_dummy_check`, `DUMMY_HASH`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_the_dummy_hash_has_the_ident_and_cost_of_every_new_hash`, `test_a_usable_hash_is_checked_once_at_its_own_cost_and_never_rehashed`, `test_every_local_login_answer_costs_one_bcrypt_at_the_configured_cost`)
- **IAM-HASH-6.** New hashes are `$2b$` at cost 12, passlib's defaults. A stored hash at
  another usable cost (04 to 14, IAM-HASH-4) still verifies at its own cost, and
  nothing rehashes or rewrites a stored hash on login (passlib's `needs_update` was
  never called). \
  Enforced in: `services/auth/app/services/passwords.py` (`hash_password`, `BCRYPT_ROUNDS`, `BCRYPT_IDENT`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_the_dummy_hash_has_the_ident_and_cost_of_every_new_hash`, `test_a_usable_hash_is_checked_once_at_its_own_cost_and_never_rehashed`, `test_a_login_at_another_cost_succeeds_and_leaves_the_stored_hash_alone`, `test_a_hash_at_the_ceiling_is_checked_unchanged_at_its_own_cost`, `test_the_answer_at_the_ceiling_is_what_bcrypt_says`)
- **IAM-HASH-7.** No request hashes or checks a password on the event loop. `POST
  /login` in local and OIDC mode and `POST /register` enter a hashing slot before their
  first query, except that a registration carrying a bearer token that verifies has
  already read one account to judge the exemption of IAM-LOGIN-7, a read released before
  the slot wait; every bcrypt computation (the check of a stored hash, the dummy
  check, the break-glass check, the new hash at registration) runs on a worker thread
  of auth's own pool of `AUTH_PASSWORD_HASH_THREADS` threads (default 0: half the CPUs
  the auth process can use, at least 1 and at most 4; the CPUs are the affinity mask
  lowered to a readable cgroup v2 or v1 CPU quota rounded up, and a set value above them
  is lowered to them with one WARNING `password_hash_threads_lowered`), never on anyio's shared
  default pool, so at most that many run at once and every other route keeps
  answering. A request waits at most 5 seconds for a slot, and at most 25 requests per
  thread wait at once; past either bound it is the 503 `Too many password checks in
  progress; try again shortly` with `Retry-After: 5`, before any query or check (bar
  that one read), for every account alike, and never the 401. A login or registration
  waiting for a slot holds no database connection. LDAP mode takes no slot (its directory calls use anyio's default pool, as
  before). The startup seed hashes on the same threads without a slot. The work of each
  answer is unchanged (IAM-LOGIN-2, IAM-HASH-5). \
  Enforced in: `services/auth/app/services/passwords.py` (`HashingPool`, `hashing_slot`, `run_hashing`, `HashingBusyError`, `effective_hash_threads`, `auto_hash_threads`, `available_cpus`, `cgroup_cpu_limit`, `HASH_WAIT_SECONDS`, `HASH_RETRY_AFTER_SECONDS`, `HASH_MAX_WAITING_PER_THREAD`); `services/auth/app/services/auth_service.py` (`authenticate_user`, `_check_password`, `create_user`); `services/auth/app/routers/auth.py` (`login`, `register`, `_hashing_busy`, `HASHING_BUSY_DETAIL`); `services/auth/app/config.py` (`auth_password_hash_threads`) \
  Pinned by: `services/auth/tests/test_password_hashing_off_loop.py` (`test_the_automatic_thread_count_is_half_the_cpus_between_1_and_4`, `test_a_configured_thread_count_wins_up_to_the_available_cpus`, `test_the_cgroup_v2_quota_is_read_rounded_up`, `test_no_cgroup_files_means_no_quota`, `test_the_processes_own_cgroup_is_read_first`, `test_the_cgroup_v1_quota_is_read`, `test_available_cpus_is_the_affinity_lowered_to_the_quota`, `test_a_quota_lowers_the_automatic_and_a_configured_count`, `test_the_pool_is_built_from_the_setting`, `test_at_most_threads_computations_run_at_once_never_on_the_default_pool`, `test_the_worker_limiter_binds_without_a_slot`, `test_a_slot_that_does_not_come_free_in_time_is_busy`, `test_past_the_waiting_bound_a_request_is_busy_at_once`, `test_concurrent_logins_never_block_the_event_loop`, `test_a_registration_never_blocks_the_event_loop`, `test_the_break_glass_login_never_blocks_the_event_loop`, `test_real_bcrypt_releases_the_event_loop`, `test_every_check_of_a_stored_account_runs_off_the_loop`, `test_the_startup_seed_hashes_off_the_loop`, `test_another_route_answers_while_every_slot_is_taken`, `test_a_login_with_no_free_slot_is_503_with_retry_after_and_checks_nothing`, `test_a_registration_with_no_free_slot_is_503_and_creates_nothing`, `test_ldap_mode_takes_no_hashing_slot`, `test_a_login_waits_for_a_slot_within_the_bound_and_then_signs_in`); `tests/integration/test_login_limits_flow.py` (`test_other_auth_routes_answer_while_logins_are_hashing`)
- **IAM-HASH-8.** The auth service depends on bcrypt alone for hashing, with no upper
  bound, and passlib is not installed; importing and first use raise no warning. \
  Enforced in: `services/auth/pyproject.toml` (`"bcrypt>=`) \
  Pinned by: `services/auth/tests/test_password_hashing.py` (`test_passlib_is_not_installed`, `test_import_and_first_use_raise_no_warning`)
- **IAM-HASH-9.** No 422 the auth service answers carries pydantic's `input` or
  `ctx` (issue #1426): each validation error is rendered as exactly `{type, loc,
  msg}`, the shape auth's OpenAPI document advertises, and any lone surrogate in
  `loc` or `msg` is replaced with U+FFFD, so the body always encodes and the 422 never
  becomes a 500. So no 422 holds a submitted password, for every way a registration or
  login password can fail: each error a password field raises has fixed text. It is
  not a promise that no submitted text appears: `msg` is the validator's own text and
  can quote part of another field's value (an email's invalid character or its
  IP-literal domain, the character at fault in a UUID), and `loc` names the keys the
  caller sent, an unknown key on an `extra="forbid"` body included. Since issue #1455
  the handler is the shared one every service installs, the acl service included
  (OPS-VALID-1 to OPS-VALID-5 in `operations-and-observability.md`). \
  Enforced in: `services/common/herd_common/validation_errors.py` (`validation_error_handler`, `render_validation_errors`, `install_validation_errors`, `restrict_validation_error_schema`, `RENDERED_KEYS`); `services/auth/app/main.py` (`install_validation_errors`) \
  Pinned by: `services/auth/tests/test_validation_errors.py` (`test_the_handler_is_installed_for_request_validation_errors`, `test_the_openapi_document_advertises_exactly_the_rendered_keys`, `test_every_rendered_error_has_exactly_the_advertised_keys`); `services/common/tests/test_validation_errors.py` (`test_the_handler_keeps_type_loc_msg_and_drops_input_ctx_and_everything_else`, `test_the_handler_replaces_a_lone_surrogate_in_loc_and_msg_and_keeps_integers`, `test_the_handler_keeps_honest_non_ascii_text_unchanged`); `services/auth/tests/test_password_input_validation.py` (`test_a_422_never_echoes_the_submitted_password`, `test_msg_and_loc_can_still_quote_submitted_text`, `test_a_surrogate_dict_key_is_422_not_500`, `test_a_surrogate_in_another_register_field_is_422_not_500`); `services/acl/tests/test_validation_errors.py` (`test_a_refused_body_never_echoes_the_submitted_value`)

**Out of scope.** The config service's own password is in
`operations-and-observability.md` (OPS-CONFIG-6); the cost ceiling of IAM-HASH-4 is
auth's only, and the config service's check has none (issue #1425). LDAP mode never hashes: the password
goes to the directory (IAM-LDAP-1), with a login bound of 1024 characters (IAM-LOGIN-6).

## 9. Errors

FastAPI validation errors (422) carry `detail` as a list; in the auth and acl
services each item is exactly `{type, loc, msg}`, with no `input` or `ctx` and so no
submitted password, though `msg` and `loc` can quote part of an email, a UUID, or a key
name (IAM-HASH-9). Every other error carries
`detail` as a string. A 401 from a bearer check also sends
`WWW-Authenticate: Bearer`.

| Status | Error key or detail | When | Rule |
|---|---|---|---|
| 400 | `Cannot assign the superadmin role via the API` | role change to superadmin | IAM-USER-3 |
| 400 | `Cannot change your own role` | role change on oneself | IAM-USER-4 |
| 400 | `Cannot change the superadmin's role` | role change on a superadmin | IAM-USER-5 |
| 400 | `Cannot deactivate the superadmin` | deactivate a superadmin | IAM-ACCT-1 |
| 400 | `The new issuer equals the old issuer` | issuer rewrite naming one issuer twice | IAM-OIDC-30 |
| 400 | `Token role cannot exceed the principal's role` | token role above its principal | IAM-APITOK-3 |
| 401 | `Not authenticated` (FastAPI) | no Authorization header on a JWT-guarded route, auth or acl | IAM-JWT-3, IAM-CLAIM-1 |
| 401 | `Could not validate credentials` | bad, expired, or subjectless token; in auth also an unknown or inactive account | IAM-JWT-3, IAM-ACCT-5, IAM-CLAIM-1 |
| 401 | `Invalid credentials` | any login refusal, local, LDAP, or OIDC mode | IAM-LOGIN-1, IAM-LDAP-5, IAM-LDAP-9, IAM-LDAP-10, IAM-LDAP-11, IAM-LDAP-13, IAM-LDAP-14, IAM-LDAP-15, IAM-LDAP-16, IAM-OIDC-21 |
| 401 | `Single sign-on session expired; sign in again` | handoff exchange refused | IAM-OIDC-20 |
| 401 | `Invalid or expired refresh token` | refresh refused | IAM-SESSION-2 |
| 401 | `Invalid or expired token` | API token exchange refused | IAM-APITOK-8 |
| 401 | `Invalid subject in token` | another service's `caller_id` on a non-UUID `sub` | IAM-CLAIM-3 |
| 403 | `You do not have permission to perform this action` | an auth role gate | IAM-ROLE-5 |
| 403 | `Cannot mint a token whose role or principal exceeds your own role` | token rank check | IAM-APITOK-2 |
| 403 | `Admin or superadmin role required` | an acl grant route as a non-admin claim | IAM-ACL-4, IAM-CLAIM-2 |
| 403 | `Cannot query permissions for another user` | acl check, batch, or resources about someone else | IAM-ACL-8 |
| 403 | `Invalid internal token` | an internal route with a wrong token | IAM-INTERNAL-2 |
| 404 | `Single sign-on is not enabled` | any single sign-on route outside OIDC mode | IAM-OIDC-15 |
| 404 | `User not found` | role change, activate, deactivate, add member, profile edit, identity relink, candidate read, or an internal lookup on an unknown account; internal groups on an inactive one; a user's profile edit naming any account but their own | IAM-USER-5, IAM-ACCT-1, IAM-ACCT-2, IAM-GROUP-6, IAM-INTERNAL-4, IAM-INTERNAL-5, IAM-PROFILE-1, IAM-OIDC-31, IAM-OIDC-37 |
| 404 | `Relink candidate not found for this account` | identity relink naming a candidate id that is unknown, expired, or another account's | IAM-OIDC-31 |
| 404 | `Principal user not found` | token create for an unknown principal | IAM-APITOK-1 |
| 404 | `Group not found` | any group route on an unknown group (admin caller) | IAM-GROUP-6, IAM-GROUP-7, IAM-GROUP-8, IAM-GROUP-9 |
| 404 | `Member not found` | remove a non-member | IAM-GROUP-7 |
| 404 | `HERD group not found` | mapping create for an unknown or vanished group | IAM-MAP-1, IAM-MAP-6 |
| 404 | `Mapping not found` | delete an unknown mapping | IAM-MAP-8 |
| 404 | `Sync run not found` | read an unknown run | IAM-LOOP-8 |
| 404 | `Grant not found` | read or delete an unknown grant | IAM-ACL-4 |
| 404 | `Users not found: <ids>` | bulk add naming an id with no account | IAM-GROUP-13 |
| 409 | `Local registration is disabled; this deployment uses LDAP authentication.` | register in LDAP mode | IAM-REG-1 |
| 409 | `Local registration is disabled; this deployment uses single sign-on.` | register in OIDC mode | IAM-REG-1 |
| 409 | `Email or username already exists` | register collision | IAM-REG-3 |
| 409 | `Cannot deactivate your own account` | deactivate oneself | IAM-ACCT-1 |
| 409 | `A group with this name already exists` | group create or rename collision | IAM-GROUP-3 |
| 409 | `User is already a member of this group` | add an existing member | IAM-GROUP-6 |
| 409 | `Directory mappings require auth_method=ldap` | mapping create outside LDAP mode | IAM-MAP-1 |
| 409 | `A mapping for this group_dn already exists`, `This HERD group already has a directory mapping`, `Mapping conflicts with concurrent changes; retry` | mapping conflicts | IAM-MAP-2, IAM-MAP-6 |
| 409 | `Directory sync requires auth_method=ldap` | sync-now outside LDAP mode | IAM-SERIAL-2 |
| 409 | `A sync run is already in progress`, `A sync run is already in progress on another replica` | sync-now while a run holds the slot | IAM-SERIAL-1 |
| 409 | `This grant already exists` | duplicate grant | IAM-ACL-2 |
| 409 | `Rewrite refused: N federated identities would collide with an identity already under the new issuer; nothing was changed` (`identity` when N is 1), beside `conflicts`, `collisions`, and `collisions_truncated` | issuer rewrite whose subjects already have identities under the new issuer | IAM-OIDC-30, IAM-OIDC-34 |
| 409 | `Only a single sign-on account can be linked to an identity` | identity relink or candidate read on a local or LDAP account | IAM-OIDC-31, IAM-OIDC-37 |
| 409 | `This identity is already linked to another account` | identity relink to a pair another account holds | IAM-OIDC-31, IAM-OIDC-34 |
| 422 | validation list | registration, login, profile, group, bulk, mapping, token, grant, check, issuer rewrite, or identity relink body out of bounds; a registration password holding a NUL or a lone surrogate, or a login password holding a lone surrogate; a profile body with a key other than the three profile fields, or a null or empty `full_name`; a group update with a null `name`; unknown resource type or permission, in a grant or check body, a resource-list query, or the grant list's type filter; missing internal-token header; any body holding a lone surrogate (`string_unicode`, before the route's own checks: the shared body check in `operations-and-observability.md`) | IAM-REG-2, IAM-PROFILE-3, IAM-PROFILE-4, IAM-PROFILE-5, IAM-LOGIN-3, IAM-LOGIN-5, IAM-LOGIN-6, IAM-HASH-9, IAM-GROUP-3, IAM-GROUP-4, IAM-GROUP-8, IAM-GROUP-9, IAM-APITOK-5, IAM-ACL-1, IAM-ACL-6, IAM-ACL-10, IAM-ACL-11, IAM-INTERNAL-2, IAM-OIDC-32 |
| 422 | validation list whose message is `expires_at must be in the future` | API token create whose `expires_at` is at or before now | IAM-APITOK-5 |
| 422 | validation list whose message is `expires_at must fall between 0001-01-01T00:00:00Z and 9999-12-31T23:59:59.999999Z once converted to UTC` | API token create whose `expires_at` has no UTC equivalent | IAM-APITOK-5 |
| 422 | `group_dn does not resolve in the directory` | mapping DN proven absent | IAM-MAP-3 |
| 429 | `Too many attempts; try again later`, with `Retry-After` | a login, or a registration without an admin's token, from a source with no attempt left | IAM-LOGIN-7 |
| 500 | `Federated identity change failed` | a database error in an issuer rewrite, identity relink, or candidate read | IAM-OIDC-33 |
| 503 | `Directory unavailable, credentials not checked` | LDAP-mode login while the directory cannot be asked, an unusable `LDAP_USER_FILTER` included | IAM-LDAP-12, IAM-LDAP-14 |
| 503 | `Too many password checks in progress; try again shortly`, with `Retry-After: 5` | a local- or OIDC-mode login, or a registration, that got no hashing slot within 5 seconds | IAM-HASH-7 |
| 503 | `Directory unavailable, mapping not validated` | mapping create while the directory cannot be asked | IAM-MAP-3 |
| 503 | `Internal API token not configured` | an internal route with no token configured | IAM-INTERNAL-2 |
| 503 | `Could not read the user's groups, so the permission was not checked. Retry the request.` | an acl check, batch check, resource list, or internal check while auth does not answer | IAM-ACL-9, IAM-ACL-12 |

Codes that are success but do nothing: logout with an unknown refresh token answers
204 (IAM-SESSION-3); revoking an unknown API token answers 204 (IAM-APITOK-7); setting
the current role answers 200 (IAM-USER-6); activating an active account answers 200
(IAM-ACCT-2).

## 10. Interactions with other services

Calls into this area are in section 7 and the forwarded-JWT group routes noted under it.

| Direction | Peer | Call | Purpose | On failure |
|---|---|---|---|---|
| Out (auth) | LDAP directory | search and bind at login | password check, identity | Fail closed: 401 when the directory refuses the login (IAM-LDAP-5), 503 when it cannot be asked (IAM-LDAP-12) |
| Out (auth) | LDAP directory | base search of the group DN | mapping validation | Fail closed: 503 when it cannot be asked, 422 when it proves absence (IAM-MAP-3) |
| Out (auth) | LDAP directory | group fetch, member resolution, paged email enumeration | sync and sweep | Fail closed per group (IAM-SYNC-2) and for the whole sweep (IAM-SWEEP-5); the run ends `partial` |
| Out (acl) | auth | `GET /groups/user/{user_id}` (caller's JWT, `AUTH_TIMEOUT_SECONDS`, 10 s by default) | group set for a check | 503, never a yes, an unusable 200 included; a 401 from auth is no groups (IAM-ACL-9) |
| Out (acl) | auth | `GET /internal/users/{user_id}/groups` (internal token, `AUTH_TIMEOUT_SECONDS`, 10 s by default) | group set for the internal check | 503, never a yes, an unusable 200 included; a 404 from auth is no groups (IAM-ACL-12) |
| Out (`herd_common`) | acl | `POST /check` (caller's JWT, 5 s) | explicit grant | Fail closed: false (IAM-HELPER-1) |
| Out (`herd_common`) | auth | `GET /internal/users/{user_id}/groups` (internal token, 5 s) | whether an absent user's account is active | Not known: raised to the caller (IAM-HELPER-4) |
| Out (`herd_common`) | acl | `POST /internal/check` (internal token, 5 s) | explicit grant without a user token | Not known: raised to the caller unless reservations says yes (IAM-HELPER-4) |
| Out (`herd_common`) | reservations | `GET /internal/active` (internal token, 5 s) | reservation-owner pass | Fail closed: false (IAM-HELPER-3); in the no-user variant not known (IAM-HELPER-4) |

## 11. Configuration

[ENV_VARS.md](../ENV_VARS.md) has the full list. Names are the compose variables.

| Setting | Default | Effect |
|---|---|---|
| `AUTH_SECRET_KEY` | none (required) | JWT signing key, shared by every JWT-checking service; unset, blank, placeholder, or not usable as an HMAC key refuses startup (IAM-JWT-4) |
| `AUTH_ALGORITHM` | `HS256` | JWT algorithm: HS256, HS384, or HS512 (IAM-JWT-4) |
| `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | Access token lifetime, also the exchange's `expires_in` |
| `AUTH_REFRESH_TOKEN_EXPIRE_DAYS` | `7` | Refresh token lifetime |
| `AUTH_LOGIN_MAX_ATTEMPTS`, `AUTH_LOGIN_WINDOW_SECONDS` | `60`, `60` | Per-source password attempts at once, and the seconds over which they refill (IAM-LOGIN-7) |
| `AUTH_PASSWORD_HASH_THREADS` | `0` (half the CPUs, 1 to 4) | bcrypt worker threads (IAM-HASH-7) |
| `INTERNAL_API_TOKEN` | empty | Shared service secret; empty makes auth's and acl's internal routes answer 503 and the shared helpers answer false |
| `AUTH_TIMEOUT_SECONDS` (acl) | `10` | Timeout of each phase of acl's group lookups at auth; above zero and finite or acl refuses to start (IAM-ACL-9, IAM-ACL-12) |
| `SUPERADMIN_EMAIL`, `SUPERADMIN_USERNAME`, `SUPERADMIN_PASSWORD` | empty | First-startup superadmin; any empty skips the seed, and an email IAM-BOOT-7 refuses (registration's rule, but for a reserved or dotless domain) or a password registration would refuse skips it with one ERROR each (IAM-BOOT-7, IAM-BOOT-3) |
| `AUTH_METHOD` | `local` | `local`, `ldap`, or `oidc` (section 8.19); one backend for every login; any other value stops auth at startup, and the config page refuses it (OPS-CONFIG-35) |
| `OIDC_*` (twelve settings) | see `docs/ENV_VARS.md` | Single sign-on (section 8.19), consulted only in OIDC mode; offered by the config page's OIDC group (IAM-OIDC-41) |
| `LDAP_SERVER_URL`, `LDAP_BIND_DN`, `LDAP_BIND_PASSWORD`, `LDAP_USER_BASE_DN` | empty | Directory location and service account |
| `LDAP_USER_FILTER` | `(sAMAccountName={username})` | Login search filter; `{username}` is its only placeholder and `{{` and `}}` are literal braces (IAM-LDAP-14) |
| `LDAP_EMAIL_ATTRIBUTE`, `LDAP_USERNAME_ATTRIBUTE` | `mail`, `sAMAccountName` | Identity attributes |
| `LDAP_USE_TLS`, `LDAP_TLS_VALIDATE`, `LDAP_CA_CERT` | `true`, `true`, empty | TLS and certificate checking |
| `LDAP_GROUP_MEMBER_ATTRIBUTE`, `LDAP_GROUP_NAME_ATTRIBUTE` | `member`, `cn` | Group entry attributes |
| `LDAP_GROUP_SYNC_ENABLED` | `false` | Starts the interval loop (LDAP mode only) |
| `LDAP_SYNC_INTERVAL_SECONDS` | `3600` | Loop interval; raised to 60 when lower |
| `LDAP_SYNC_RUNS_RETENTION_DAYS` | `90` | Run-row retention, pruned by the loop only |
| `LDAP_SYNC_RUN_STALE_SECONDS` | `7200` | Reaper threshold, floored per IAM-REAP-2 |
| `LDAP_SYNC_DEACTIVATION_ENABLED` | `false` | Turns the sweep on |
| `LDAP_DISABLED_FILTER` | empty | Disabled-account filter; empty means absence only |
| `LDAP_SYNC_DEACTIVATION_MAX_PERCENT`, `LDAP_SYNC_DEACTIVATION_MIN_COUNT` | `20`, `3` | Breaker terms |

Fixed in code: relink candidates live 24 hours, at most 5 per account and 1000 in all
(IAM-OIDC-36); a rewrite lists at most 50 colliding pairs (IAM-OIDC-30). LDAP connect timeout 10 s and receive timeout 30 s on the service
connection and on the login user bind (IAM-LDAP-12); the hashing wait of 5 s, its
`Retry-After` of 5, and 25 waiting requests per hashing thread (IAM-HASH-7); 10,000
tracked sources and the IPv6 /64 key (IAM-LOGIN-7); paged search size 500, at most 2,000 pages (IAM-SWEEP-2); at most 1,000 searches
per group member read (IAM-LDAP-18); detail
cap 20 per category; prune cadence 24 hours; bulk and batch caps 500.

## 12. Test coverage map

| Level | Where | Notes |
|---|---|---|
| Unit | `services/auth/tests/` (in-memory SQLite, `test_profile_schema.py`, `test_user_profile_migration.py`, `test_effective_role_unit.py`, `test_api_tokens.py`, `test_ldap_service.py`, `test_ldap_sync_service.py`, `test_ldap_sync_service_scaling.py`, `test_ldap_sync_stale_run_reaper.py`, `test_ldap_sync_loop.py`, `test_ldap_sync_slot_lock.py`, `test_oidc_flow_service.py`, `test_oidc_provisioning.py`, `test_oidc_sso_migration.py`, `test_relink_candidates_migration.py`, `test_federated_identity_service.py`, `test_password_hashing.py` (the 802 recorded passlib decisions), `test_validation_errors.py`); `services/acl/tests/test_grant_service_unit.py`, `test_auth_client.py`, `test_schema_validators.py`; `services/common/tests/test_auth.py`, `test_auth_settings.py`, `test_internal_auth.py`, `test_acl.py`; `services/notifications/tests/test_router.py` (its token decode); `tests/unit/test_jwt_settings_wiring.py`; `services/config/tests/test_oidc_settings.py` (the config page's OIDC group and its rules against auth's own Settings, IAM-OIDC-41, OPS-CONFIG-35); `frontend/src/test/` (`api/client.test.ts`, `stores/authStore.test.ts`, `lib/roles.test.ts`, `components/guards.test.tsx`, `components/AdminGuard.test.tsx`, `routes.test.tsx`, the admin page tests; single sign-on in the browser: `lib/sso.test.ts`, `api/sso.test.tsx`, `pages/LoginPageSso.test.tsx`, `pages/OidcCompletePage.test.tsx`, msw standing in for auth) | SQLite has no advisory locks, so only the in-process half of the run slot is exercised here |
| Functional (through the service API) | `services/auth/tests/test_auth.py`, `test_user_profile_routes.py`, `test_groups.py`, `test_internal.py`, `test_ldap_sync.py`, `test_effective_role_http.py`, `test_auth_ldap.py`, `test_ldap_login_ambiguous.py` (LDAP logins through a real ldap3 `MOCK_SYNC` directory), `test_ldap_referrals.py` (the real ldap3 client, its referral handling included, over an in-memory wire, `services/auth/tests/_wire_directory.py`), `test_ldap_member_ranges.py` (the group member read in ranges, on the same wire), `test_oidc_routes.py` (the single sign-on routes against a fake identity provider), `test_federated_identity_routes.py` (the recovery routes with real tokens, and the recovery stories through the single sign-on routes), `test_login_options.py`, `test_oidc_break_glass.py`, `services/config/tests/test_oidc_settings_routes.py` (the OIDC group through the config service's routes), `test_password_hashing.py` (logins against stored legacy hashes), `test_password_input_validation.py` (the password rule and the 422 body at the real routes), `test_login_limits.py` (the per-source attempt limit, its bucket and source key as units, and its 429 at the real routes), `test_password_hashing_off_loop.py` (the hashing pool, the event loop kept free under concurrent logins, and the 503 at capacity); `services/acl/tests/test_grants.py`, `test_internal.py`, `test_grant_query_predicates.py` (each grant query against rows that differ from the request in one of the columns its answer depends on, through the service and the routes), `test_grants_route_contract.py`, `test_grant_columns.py`, `test_schema_start_as_deployed.py` and `test_service_wiring_as_deployed.py` (the app's lifespan, logging, CORS, and pool as compose wires them, each in a subprocess of its own); the live suites `services/auth/tests/test_ldap_service_live.py` (real directory) and the real-Postgres suites `services/auth/tests/test_ldap_sync_service_live_pg.py` and `services/auth/tests/test_oidc_flow_service_live_pg.py` (the OIDC flow store and provisioning races) and `services/auth/tests/test_federated_identity_live_pg.py` (the recovery routes' races) | The live-LDAP suite runs in the gates' live-LDAP phase; the Postgres suites in `_gate-pg-live-tests`. The single sign-on routes have unit and functional (fake provider, in-memory SQLite) tests only; the flow store and provisioning beneath them have Postgres-live tests, but no route is driven against a real Postgres yet, a gap open until ADR 0016 phases 5a and 5b add the live-provider, integration (running stack), load, and browser levels |
| Integration (running stack) | `tests/integration/test_auth_flow.py`, `test_user_profile_flow.py`, `test_acl_flow.py`, `test_ldap_auth.py`, `test_ldap_sync_admin.py`, `test_login_limits_flow.py` | The LDAP ones run only in the gates' LDAP-mode phase. `test_login_limits_flow.py` spends the test host's whole attempt allowance and then waits one whole `AUTH_LOGIN_WINDOW_SECONDS` plus 3 s (63 s by default) for it to refill, since every suite signs in from that one address |
| Stress and load | `tests/load/locustfile.py` (every user logs in, waiting out a 429 from the attempt limit; `LoginLimitProbe` floods the login from the same host until the limit answers 429 and fails the run on any other answer; `ACLChecker` exercises the check route; `NotificationUser` edits its own profile name) | No load test covers refresh, the token exchange, or a sync run; nor a flood from many addresses, which one load host cannot produce through the gateway |
| Browser end-to-end | `tests/e2e/test_login.py`, `test_register_and_roles.py`, `test_roles_playwright.py`, `test_user_profile_playwright.py`, `test_admin_guard_redirect_playwright.py`, `test_user_groups_playwright.py`, `test_acl_grants_playwright.py`, `test_ldap_sync_admin_playwright.py`, `test_ldap_login.py`, `test_login_pending_playwright.py`, `test_oidc_login_playwright.py` | Runs nightly and in the gates; the LDAP login tests are exempt skips on the local-mode gate stack, and `test_oidc_login_playwright.py` runs only in the gates' and nightly's OIDC stack phase (ADR 0016 phase 5b). `test_login.py` pins the local-mode page, which `GET /login-options` drives; `test_login_pending_playwright.py` holds that request in the browser to pin the pending state (IAM-OIDC-28) |

Not run for this document: only the drift guard and the repository-root unit suite were
run. The auth, acl, and common service suites, the live-LDAP and live-Postgres suites,
the integration suite, the frontend tests, and the browser suite were read, not run.

## 13. Known limits and gaps

### Open defects

- Issue #1400, the part IAM-OIDC-9 and IAM-REG-2 do not fix: a first single sign-on
  login whose email is ASCII is provisioned as a second account beside an account that
  already holds a non-ASCII look-alike of that email, since the collision check
  compares with `lower()` only (IAM-OIDC-10). Such accounts come from LDAP, which has
  no ASCII rule by the owner's decision of 2026-11-28 (the directory is trusted the way
  the provider is), and from local and `oidc` accounts created before their paths got
  the rule. One case needs no deliberate look-alike: local registration's `EmailStr`
  decoded a punycode domain to Unicode before storing, so an account registered before
  IAM-REG-2's ASCII rule as `admin@xn--bcher-kva.example` holds the domain written `b`,
  u with diaeresis (U+00FC), `cher.example`, and a first single sign-on login sending
  `admin@xn--bcher-kva.example` does not collide with it and is provisioned as a second
  account for the same mailbox. Registration now refuses such a domain in either form,
  so no new account of this kind is created. No follow-up is filed.

(#1400 is resolved in part by IAM-OIDC-9 and IAM-REG-2, see the entry above; #1396 by IAM-OIDC-40; #1420 by IAM-OIDC-28, #1399 by IAM-OIDC-29 to
IAM-OIDC-39, #1403 by IAM-LDAP-12 and IAM-LDAP-13, #1404 by IAM-LOGIN-6, and #1447 by
IAM-LDAP-16.)

### Limits by decision

- A lock lost inside one step of a sync run is noticed only at the next check
  (IAM-SERIAL-5): the rest of a mapping (its directory reads and all its account and
  membership writes), or the sweep's flips once their check passed, still runs, and for
  that span a run on another replica can work beside it. A run
  with nothing left to write after the loss (the loss came in its last mapping with the
  sweep off, or in a sweep with nothing to flip) does not ask again and keeps its own
  outcome. Owner
  decision on issue #2193, option A, 2026-12-22. Pinned as it is by
  `services/auth/tests/test_ldap_sync_service_live_pg.py`
  (`test_a_lock_lost_in_the_last_mapping_lets_the_run_finish_and_the_slot_go`).
- A first single sign-on login's email must be ASCII (IAM-OIDC-9, owner option (a) on
  issue #1400, 2026-11-25), so an internationalized mailbox cannot be provisioned.
  Option (a) was chosen over a Unicode TR39 confusable skeleton, so an all-ASCII
  look-alike (`rn` for `m`, `1` or `I` for `l`) and a domain in its punycode (`xn--`)
  form are accepted and compare as written (IAM-OIDC-10). Recorded in ADR 0016 D4.
- A registered account's email must be ASCII once `EmailStr` has normalized it
  (IAM-REG-2, owner decision on issue #1400, 2026-11-28), so an internationalized
  mailbox or domain cannot register; unlike a first single sign-on login, which judges
  the claim as sent and accepts an `xn--` domain, registration judges the decoded
  domain and refuses it. The startup superadmin seed judges `SUPERADMIN_EMAIL` the way
  registration judges its email (IAM-BOOT-7, owner decision on issue #1400,
  2026-11-29), so a value registration refuses, such as an internationalized mailbox or
  domain, seeds no superadmin; the one exception (owner option C, the same day) is an
  ASCII address on a reserved or dotless domain such as `corp.local` or `localhost`,
  which registration refuses and the seed accepts when the part before the `@` passes
  registration's field and the domain is made of ASCII host-name labels, because an
  Active Directory site commonly uses `corp.local` and on a fresh LDAP or single
  sign-on stack the seed is the only source of a superadmin. LDAP provisioning and the
  profile's `contact_email` (not a login identity) have no ASCII rule. Recorded in
  issue #1400 and ADR 0016 D4.
- The login body has no NUL check, so a login password holding a NUL is not a 422: in
  local mode it is the 401 `Invalid credentials`, and in LDAP mode the same 401 before
  any directory call (IAM-LOGIN-5, IAM-HASH-3, IAM-LDAP-13). Recorded in issue #1426 (Expected and Suggested fix).
- The attempt limit is per source address and per auth process (IAM-LOGIN-7): users
  behind one address share one allowance, a restart clears every count, and with
  several workers or replicas each counts separately. A proxy placed in front of
  Traefik makes every client share that proxy's address. A flood from many addresses
  is bounded by the hashing pool instead, whose 503s reach every password login while
  it lasts (IAM-HASH-7). An admin's registrations are not counted, for the seed.
  Recorded in the module docstring of `services/auth/app/services/login_limits.py`.
- An admin may mint an API token for any principal of equal or lower rank, including
  another admin, and then act as that account (IAM-APITOK-2). Recorded in issue #312 and
  the comment in `create_token`; [SECURITY.md](../../SECURITY.md) treats admins as
  trusted.
- Other services trust the role claim until the token expires, so a demotion or a
  deactivation binds there only after at most `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES`
  (IAM-CLAIM-2, IAM-ACCT-5). Recorded in [SECURITY.md](../../SECURITY.md) (Threat model,
  JWT), [ROLES.md](../ROLES.md), and ADR 0011 (Deactivation sweep: login and refresh are
  the only enforcement points).
- Any signed-in account may read any user's group memberships (IAM-GROUP-10). Recorded
  in the API Reference by Role table of [ROLES.md](../ROLES.md).
- Internal routes are reachable through the gateway by anyone who holds the internal
  token. Recorded in [SECURITY.md](../../SECURITY.md) (Threat model).
- An unusable `LDAP_USER_FILTER` logs its ERROR at every LDAP login, not once
  (IAM-LDAP-14), the same as an incomplete configuration (IAM-LDAP-12). Recorded in the
  issue #1446 review.
- A value of `LDAP_USERNAME_ATTRIBUTE` with an emoji joiner sequence, a direction
  mark or override, or a soft hyphen is not text (IAM-LDAP-15), so if the setting
  names a display attribute such a member is skipped as `missing_username` on every
  sync (and holds back that group's removals). Recorded in `docs/ENV_VARS.md`: name an
  account-name attribute.
- A person who can write both their own email and username attributes can make both
  unreadable and hold back every unproven deactivation (IAM-SWEEP-10). Recorded in
  that rule; visible as an ERROR and in `held_passes`.
- A filter that matches more than the named entry (a substring, approximate, or
  ordering assertion on `{username}`) is allowed: a name it matches to one entry signs
  in as that entry with that entry's password, and a name it matches to more than one
  is refused (IAM-LDAP-14, IAM-LDAP-16). Recorded in `docs/ENV_VARS.md` as discouraged.
- The login search does not follow search result references, so a second match in
  another server's part of the tree is not seen, and a directory that cuts the answer
  to one entry while reporting success would hide a second match (IAM-LDAP-16).
  Recorded in that rule and the docstring of `_search_user`.
- In LDAP mode the response time of a refused login can tell a login name that
  matches one directory entry from one that matches none or several: the first costs a
  second connection and the user bind (IAM-LDAP-5). Recorded in issue #1449 (owner
  decision, 2026-11-18: no dummy bind and no time floor). The per-source attempt limit
  (IAM-LOGIN-7) slows one address only; an operator can rate-limit at a proxy.
- LDAP login refuses a username collision while sync recovers it (IAM-LDAP-10,
  IAM-SYNC-7). Recorded in the comments of `_authenticate_ldap` and `_ensure_ldap_user`.
- The seeded superadmin is local and cannot log in under `AUTH_METHOD=ldap`
  (IAM-BOOT-5). Recorded in [ADMIN_HANDBOOK.md](../ADMIN_HANDBOOK.md) (bootstrap note).
- A mapping whose directory group is renamed or moved dangles until re-created
  (IAM-SYNC-2). Recorded in ADR 0011 (Mapping store).
- Sync-now never prunes run rows (IAM-LOOP-6). Recorded in the docstring of
  `ldap_sync_loop.py` and ADR 0011 (Audit).
- The superadmin can be activated by any admin, with no carve-out (IAM-ACCT-2).
  Recorded in the docstring of `deactivate_user` and [ROLES.md](../ROLES.md).
- A profile edit reaches notifications' email address within the contact cache TTL,
  not at once, and a user's profile edit naming another id answers the unknown-id
  404 rather than 403 (IAM-INTERNAL-4, IAM-PROFILE-1). Recorded in issue #1252 (owner
  decisions, 2026-11-02).
- The deactivation breaker's denominator is every LDAP account, inactive ones included
  (IAM-SWEEP-7). Recorded in ADR 0011 (as amended 2026-08-12: one pass over all LDAP
  users).
- A single sign-on refusal whose email belongs to an ordinary `oidc` account takes
  measurably longer than one whose email belongs to a local, LDAP, or superadmin account
  (the relink candidate capture, IAM-OIDC-36), so the refused caller, who is already
  authenticated at the provider with that email, can tell the two apart; before the
  capture the paths were identical. Recorded in ADR 0016 D4 as built (document, do not
  pad; second review of issue #1399).
- Any one provider account carrying an `oidc` account's email can keep a second relink
  candidate live by re-planting every 24 hours, which blocks the candidate path of
  recovery; the typed-pair relink stays available (IAM-OIDC-31, IAM-OIDC-36). Recorded
  in ADR 0016 D4 as built.
- Issue #1010 corrected three documents that disagreed with the rules here: the
  handbook's superadmin promotion (IAM-USER-3), the FEATURES.md statement that superadmin
  accounts remain local (IAM-LDAP-1, IAM-USER-9), and the SECURITY.md statement that
  rotating the secret invalidates every live session (IAM-JWT-1, IAM-SESSION-1).

### Rules with no test

- IAM-SESSION-1: refresh token storage as a hash and its lifetime.
- IAM-LOGIN-3: the login identifier bound.
- IAM-JWT-1: the claim set and lifetime of a login access token.
- IAM-JWT-2: a refresh reissuing the current database role.
- IAM-ROLE-8: `GET /me` reporting the stored role.
- IAM-GROUP-5: membership and mapping removal on group delete (the test checks only that the group is gone).
- IAM-GROUP-11: "Not Grouped" found by name.
- IAM-SYNC-3: the display-name refresh during a sync.
- IAM-SYNC-18: sync never changes a role.
- IAM-LOOP-6: sync-now never prunes.
- IAM-BOOT-5: the seed in LDAP mode.
- IAM-USER-9: a superadmin session in LDAP mode only from an earlier refresh token or an API token.
