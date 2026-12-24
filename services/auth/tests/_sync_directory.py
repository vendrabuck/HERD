"""A small fake directory and the rows beside it, for the tests of a sync run that
loses its lock (issue #2193, IAM-SERIAL-5): test_ldap_sync_slot_lock.py on SQLite and
test_ldap_sync_service_live_pg.py on Postgres.

`seed(n)` writes n mapped groups, each with one directory member that is not in it yet,
so mapping i, when it runs, adds `member{i}` to `group{i}` and nothing else. The
deactivation sweep is on, with one account to deactivate (`gone`) and one to reactivate
(`back`). The rest is not the sync's to change: a local account and its membership
(`local`), and an account an admin deactivated (`admin-off`), which the directory lists.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.models.group import GroupMember, UserGroup
from app.models.ldap_group_mapping import LdapGroupMapping
from app.models.user import User
from app.services import ldap_service
from sqlalchemy import select

BEFORE = {
    "gone": True,
    "back": False,
    "admin-off": False,
    "local": True,
}
AFTER_THE_SWEEP = BEFORE | {"gone": False, "back": True}


def _dn(name: str) -> str:
    return f"cn={name},dc=company,dc=local"


class SyncDirectory:
    """`calls` is every directory call in order: "group0", "group1", ..., "listing".
    `during`, when set, is awaited inside each with its name. `listed` is the emails the
    listing answers with."""

    def __init__(self, monkeypatch, sessions) -> None:
        self._sessions = sessions
        self._mapped = 0
        self.calls: list[str] = []
        self.during: Callable[[str], Awaitable[None]] | None = None
        self.listed = {"back@company.local", "admin-off@company.local"}
        monkeypatch.setattr(settings, "ldap_sync_deactivation_enabled", True)
        monkeypatch.setattr(settings, "ldap_disabled_filter", "")
        monkeypatch.setattr(ldap_service, "fetch_group", self._fetch_group)
        monkeypatch.setattr(ldap_service, "resolve_members", self._resolve_members)
        monkeypatch.setattr(ldap_service, "present_emails", self._present_emails)

    async def _called(self, name: str) -> None:
        self.calls.append(name)
        if self.during is not None:
            await self.during(name)

    async def _fetch_group(self, group_dn, *, run_holder=None):
        name = group_dn.split(",")[0].removeprefix("cn=")
        await self._called(name)
        member = _dn(name.replace("group", "member"))
        return ldap_service.LdapGroupEntry(dn=group_dn, name=name, member_dns=(member,))

    async def _resolve_members(self, member_dns, *, run_holder=None):
        names = [dn.split(",")[0].removeprefix("cn=") for dn in member_dns]
        return [
            ldap_service.LdapMemberResolution(
                ldap_service.LdapIdentity(
                    username=name, email=f"{name}@company.local", dn=_dn(name)
                )
            )
            for name in names
        ]

    async def _present_emails(self, *, run_holder=None):
        await self._called("listing")
        return ldap_service.PresentEmails(set(self.listed))

    async def seed(self, mapped_groups: int) -> None:
        self._mapped = mapped_groups
        first = datetime.now(timezone.utc) - timedelta(days=1)
        async with self._sessions() as db:

            def user(name: str, **columns) -> uuid.UUID:
                columns = {"auth_source": "ldap", "is_active": True} | columns
                row = User(id=uuid.uuid4(), email=f"{name}@company.local", username=name, **columns)
                db.add(row)
                return row.id

            def group(name: str) -> uuid.UUID:
                row = UserGroup(id=uuid.uuid4(), name=name)
                db.add(row)
                return row.id

            for i in range(mapped_groups):
                user(f"member{i}")
                group_id = group(f"group{i}")
                await db.flush()
                db.add(
                    LdapGroupMapping(
                        group_dn=_dn(f"group{i}"),
                        directory_name=f"group{i}",
                        herd_group_id=group_id,
                        created_at=first + timedelta(minutes=i),
                    )
                )
            user("gone")
            user("back", is_active=False, deactivated_by_sync=True)
            user("admin-off", is_active=False)
            local_id = user("local", auth_source="local", hashed_password="fake")
            foreign_id = group("foreign")
            await db.flush()
            db.add(GroupMember(group_id=foreign_id, user_id=local_id))
            await db.commit()

    async def members(self) -> dict[str, set[str]]:
        """The usernames in each group that has any."""
        found: dict[str, set[str]] = {}
        async with self._sessions() as db:
            rows = await db.execute(
                select(UserGroup.name, User.username)
                .join(GroupMember, GroupMember.group_id == UserGroup.id)
                .join(User, User.id == GroupMember.user_id)
            )
            for group_name, username in rows:
                found.setdefault(group_name, set()).add(username)
        return found

    async def assert_rows(self, *, synced: int, swept: bool) -> None:
        """The first `synced` mapped groups have their member and the others none, the
        sweep's two accounts are flipped or not, and every other row is as seeded."""
        expected = {f"group{i}": {f"member{i}"} for i in range(synced)}
        assert await self.members() == expected | {"foreign": {"local"}}
        async with self._sessions() as db:
            active = {
                name: is_active
                for name, is_active in await db.execute(select(User.username, User.is_active))
            }
        members = {f"member{i}": True for i in range(self._mapped)}
        assert active == (AFTER_THE_SWEEP if swept else BEFORE) | members
