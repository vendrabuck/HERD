"""Unit tests for device_group_service.py - direct service layer calls."""

import uuid
from unittest.mock import patch

import pytest
from app.database import Base
from app.models.device import Device, TopologyType
from app.models.device_group import DeviceGroupDevice, DeviceGroupPermission
from app.models.driver_package import DriverPackage
from app.models.template import DeviceTemplate
from app.schemas.device_group import DeviceGroupUpdate
from app.services.device_group_service import (
    add_device_to_no_pool,
    bulk_add_devices,
    bulk_add_user_groups,
    bulk_remove_devices,
    bulk_remove_user_groups,
    create_device_group,
    delete_device_group,
    get_device_group,
    get_device_groups_for_device,
    get_no_pool_group,
    get_permitted_device_group_ids,
    get_visible_device_ids,
    list_device_groups,
    update_device_group,
)
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
engine = create_async_engine(TEST_DATABASE_URL, echo=False)
TestSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


async def _make_device(db, name="Dev1") -> Device:
    """Create a minimal device for testing (driver, template, device)."""
    driver = DriverPackage(
        name=f"Driver-{name}",
        connection_type="Management",
        filename="test.zip",
        storage_key=f"test/{name}.zip",
        size_bytes=100,
        sha256="abc123",
        uploaded_by="admin",
    )
    db.add(driver)
    await db.commit()
    await db.refresh(driver)

    template = DeviceTemplate(
        name=f"Tmpl-{name}",
        template_type="device",
        driver_id=driver.id,
        sections=[{"name": "S", "fields": []}],
    )
    db.add(template)
    await db.commit()
    await db.refresh(template)

    device = Device(
        name=name,
        template_id=template.id,
        topology_type=TopologyType.PHYSICAL,
        field_data={},
    )
    db.add(device)
    await db.commit()
    await db.refresh(device)
    return device


# --- create_device_group ---


@pytest.mark.asyncio
async def test_create_device_group_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "Test lab", uuid.uuid4())
        assert group.name == "Lab1"
        assert group.description == "Test lab"


@pytest.mark.asyncio
async def test_create_device_group_duplicate():
    async with TestSessionLocal() as db:
        await create_device_group(db, "Lab1", "desc")
        with pytest.raises(HTTPException) as exc:
            await create_device_group(db, "Lab1", "desc2")
        assert exc.value.status_code == 409


# --- list_device_groups ---


@pytest.mark.asyncio
async def test_list_device_groups_empty():
    async with TestSessionLocal() as db:
        groups, total = await list_device_groups(db)
        assert groups == []
        assert total == 0


@pytest.mark.asyncio
async def test_list_device_groups_pagination():
    async with TestSessionLocal() as db:
        for i in range(5):
            await create_device_group(db, f"Group{i}", None)
        groups, total = await list_device_groups(db, skip=1, limit=2)
        assert total == 5
        assert len(groups) == 2


# --- get_device_group ---


@pytest.mark.asyncio
async def test_get_device_group_found():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "desc")
        fetched = await get_device_group(db, group.id)
        assert fetched is not None
        assert fetched.name == "Lab1"


@pytest.mark.asyncio
async def test_get_device_group_not_found():
    async with TestSessionLocal() as db:
        fetched = await get_device_group(db, uuid.uuid4())
        assert fetched is None


# --- update_device_group ---


@pytest.mark.asyncio
async def test_update_device_group_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "desc")
        updated = await update_device_group(
            db,
            group,
            DeviceGroupUpdate(name="Lab1-Updated", description="new desc"),
            modified_by=uuid.uuid4(),
        )
        assert updated.name == "Lab1-Updated"
        assert updated.description == "new desc"


@pytest.mark.asyncio
async def test_update_device_group_duplicate_name():
    async with TestSessionLocal() as db:
        await create_device_group(db, "Lab1", "desc")
        group2 = await create_device_group(db, "Lab2", "desc")
        with pytest.raises(HTTPException) as exc:
            await update_device_group(db, group2, DeviceGroupUpdate(name="Lab1"))
        assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_update_device_group_refusal_without_a_name_names_the_current_group():
    """issue #1654: a name clash at commit (a unique violation, the only refusal
    answered as one, issue #1829) for a body that does not name the group names the
    group's current name, read before the commit (never 'None', and never a read of
    the row the rollback expired)."""
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "orig")
        refusal = IntegrityError("UPDATE device_groups SET ...", {}, _UniqueViolation("refused"))
        with patch.object(db, "commit", side_effect=refusal):
            with pytest.raises(HTTPException) as exc:
                await update_device_group(db, group, DeviceGroupUpdate(description="new"))
    assert exc.value.status_code == 409
    assert exc.value.detail == "Device group 'Lab1' already exists"


@pytest.mark.asyncio
async def test_update_device_group_partial():
    """Update only name or only description (partial update)."""
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "orig")
        # Update only name
        updated = await update_device_group(db, group, DeviceGroupUpdate(name="Lab1-New"))
        assert updated.name == "Lab1-New"
        assert updated.description == "orig"
        # Update only description
        updated = await update_device_group(db, updated, DeviceGroupUpdate(description="new-desc"))
        assert updated.name == "Lab1-New"
        assert updated.description == "new-desc"


@pytest.mark.asyncio
async def test_update_device_group_explicit_null_description_clears_it():
    """issue #1654: the edit form sends null for a blank description; an omitted
    description is kept, an explicit null clears it."""
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "orig")
        kept = await update_device_group(db, group, DeviceGroupUpdate(name="Lab1"))
        assert kept.description == "orig"
        cleared = await update_device_group(db, kept, DeviceGroupUpdate(description=None))
        assert cleared.name == "Lab1"
        assert cleared.description is None


# --- delete_device_group ---


@pytest.mark.asyncio
async def test_delete_device_group_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", "desc")
        await delete_device_group(db, group)
        fetched = await get_device_group(db, group.id)
        assert fetched is None


# --- bulk_add_devices ---


@pytest.mark.asyncio
async def test_bulk_add_devices_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        dev2 = await _make_device(db, "Dev2")
        added, skipped = await bulk_add_devices(db, group.id, [dev1.id, dev2.id])
        assert added == 2
        assert skipped == 0


@pytest.mark.asyncio
async def test_bulk_add_devices_skip_duplicates():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        await bulk_add_devices(db, group.id, [dev1.id])
        added, skipped = await bulk_add_devices(db, group.id, [dev1.id])
        assert added == 0
        assert skipped == 1


@pytest.mark.asyncio
async def test_bulk_add_devices_removes_from_no_pool():
    """Adding devices to another group removes them from 'No Pool'."""
    async with TestSessionLocal() as db:
        no_pool = await create_device_group(db, "No Pool", "Default")
        other_group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")

        # Add to No Pool
        await bulk_add_devices(db, no_pool.id, [dev1.id])

        # Add to another group: should auto-remove from No Pool
        await bulk_add_devices(db, other_group.id, [dev1.id])

        # Verify removed from No Pool
        reloaded = await get_device_group(db, no_pool.id)
        device_ids = [d.device_id for d in reloaded.devices]
        assert dev1.id not in device_ids


class _UniqueViolation(Exception):
    """An asyncpg-shaped unique violation: bulk_add_devices tells a duplicate from
    other refusals by this SQLSTATE alone (issue #1829)."""

    sqlstate = "23505"


async def _commit_raising_integrity_error_once(db):
    """Return a side_effect coroutine that raises IntegrityError on first commit.

    Simulates a concurrent duplicate insert tripping the unique constraint at
    commit time. Subsequent commits (there are none in these paths) fall through
    to the real commit so the session stays usable.
    """
    real_commit = db.commit
    state = {"fired": False}

    async def side_effect():
        if not state["fired"]:
            state["fired"] = True
            raise IntegrityError("INSERT ...", {}, _UniqueViolation("refused"))
        await real_commit()

    return side_effect


@pytest.mark.asyncio
async def test_bulk_add_devices_concurrent_duplicate_skips_gracefully():
    """A unique-constraint trip on commit must be absorbed, not raised as 500.

    Simulates the TOCTOU race where a concurrent writer inserts the same
    (group, device) row between our existence check and our commit. The fix
    catches IntegrityError, rolls back, and recounts actually-present rows so
    the call returns a graceful (added, skipped) tuple instead of letting the
    IntegrityError surface as an unhandled 500.
    """
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        group_id = group.id
        device_id = dev1.id

        side_effect = await _commit_raising_integrity_error_once(db)
        with patch.object(db, "commit", side_effect=side_effect):
            # Must NOT raise IntegrityError; must return a clean tuple.
            added, skipped = await bulk_add_devices(db, group_id, [device_id])

    # The conflicting commit was rolled back; recount sees nothing committed, so
    # the device is reported skipped rather than crashing the request.
    assert added + skipped == 1
    assert skipped == 1
    assert added == 0


@pytest.mark.asyncio
async def test_bulk_add_user_groups_concurrent_duplicate_skips_gracefully():
    """Same TOCTOU race as devices, for the user-group permission path.

    A unique-constraint trip on commit must be caught, rolled back, and
    recounted so the call returns gracefully rather than raising IntegrityError
    (500).
    """
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        group_id = group.id
        ug_id = uuid.uuid4()

        side_effect = await _commit_raising_integrity_error_once(db)
        with patch.object(db, "commit", side_effect=side_effect):
            added, skipped = await bulk_add_user_groups(db, group_id, [ug_id])

    assert added + skipped == 1
    assert skipped == 1
    assert added == 0


# --- bulk_remove_devices ---


@pytest.mark.asyncio
async def test_bulk_remove_devices_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        await bulk_add_devices(db, group.id, [dev1.id])
        removed, not_found = await bulk_remove_devices(db, group.id, [dev1.id])
        assert removed == 1
        assert not_found == 0


@pytest.mark.asyncio
async def test_bulk_remove_devices_not_found():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        removed, not_found = await bulk_remove_devices(db, group.id, [uuid.uuid4()])
        assert removed == 0
        assert not_found == 1


# --- bulk_add_user_groups ---


@pytest.mark.asyncio
async def test_bulk_add_user_groups_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        ug1 = uuid.uuid4()
        ug2 = uuid.uuid4()
        added, skipped = await bulk_add_user_groups(
            db, group.id, [ug1, ug2], assigned_by=uuid.uuid4()
        )
        assert added == 2
        assert skipped == 0


@pytest.mark.asyncio
async def test_bulk_add_user_groups_skip_duplicates():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        ug1 = uuid.uuid4()
        await bulk_add_user_groups(db, group.id, [ug1])
        added, skipped = await bulk_add_user_groups(db, group.id, [ug1])
        assert added == 0
        assert skipped == 1


# --- bulk_remove_user_groups ---


@pytest.mark.asyncio
async def test_bulk_remove_user_groups_success():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        ug1 = uuid.uuid4()
        await bulk_add_user_groups(db, group.id, [ug1])
        removed, not_found = await bulk_remove_user_groups(db, group.id, [ug1])
        assert removed == 1
        assert not_found == 0


@pytest.mark.asyncio
async def test_bulk_remove_user_groups_not_found():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        removed, not_found = await bulk_remove_user_groups(db, group.id, [uuid.uuid4()])
        assert removed == 0
        assert not_found == 1


# --- get_visible_device_ids ---


@pytest.mark.asyncio
async def test_get_visible_device_ids_empty():
    async with TestSessionLocal() as db:
        visible = await get_visible_device_ids(db, [])
        assert visible == set()


@pytest.mark.asyncio
async def test_get_visible_device_ids_with_permissions():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        dev2 = await _make_device(db, "Dev2")
        await bulk_add_devices(db, group.id, [dev1.id, dev2.id])
        ug_id = uuid.uuid4()
        await bulk_add_user_groups(db, group.id, [ug_id])

        visible = await get_visible_device_ids(db, [ug_id])
        assert dev1.id in visible
        assert dev2.id in visible


@pytest.mark.asyncio
async def test_get_visible_device_ids_no_permissions():
    async with TestSessionLocal() as db:
        group = await create_device_group(db, "Lab1", None)
        dev1 = await _make_device(db, "Dev1")
        await bulk_add_devices(db, group.id, [dev1.id])
        # No permissions added
        visible = await get_visible_device_ids(db, [uuid.uuid4()])
        assert visible == set()


# --- get_no_pool_group ---


@pytest.mark.asyncio
async def test_get_no_pool_group_exists():
    async with TestSessionLocal() as db:
        await create_device_group(db, "No Pool", "Default")
        no_pool = await get_no_pool_group(db)
        assert no_pool is not None
        assert no_pool.name == "No Pool"


@pytest.mark.asyncio
async def test_get_no_pool_group_not_exists():
    """With other groups present but none named `No Pool`, the lookup answers None:
    the default group is found by its name, never by being the only or first group."""
    async with TestSessionLocal() as db:
        await create_device_group(db, "Lab1", None)
        await create_device_group(db, "No Pool 2", None)
        no_pool = await get_no_pool_group(db)
        assert no_pool is None


# --- add_device_to_no_pool ---


@pytest.mark.asyncio
async def test_add_device_to_no_pool_success():
    """The device joins the group named "No Pool" and no other, however like its name;
    the memberships that are there, its own and another device's, are neither changed nor
    taken for this one."""
    async with TestSessionLocal() as db:
        for name in ("No Pool 2", "no pool"):
            await create_device_group(db, name, None)
        lab = await create_device_group(db, "Lab", None)
        no_pool = await create_device_group(db, "No Pool", "Default")
        dev = await _make_device(db, "NPDev")
        other = await _make_device(db, "Other")
        there = {(lab.id, dev.id), (no_pool.id, other.id)}
        await _seed_memberships(db, there)
        await add_device_to_no_pool(db, dev.id)

        assert await _memberships(db) == there | {(no_pool.id, dev.id)}


@pytest.mark.asyncio
async def test_add_device_to_no_pool_commits_nothing():
    """The membership belongs to the caller's transaction: a rollback takes it back."""
    async with TestSessionLocal() as db:
        await create_device_group(db, "No Pool", "Default")
        dev_id = (await _make_device(db, "NPDev")).id
        await add_device_to_no_pool(db, dev_id)
        await db.rollback()
        assert await _memberships(db) == set()


@pytest.mark.asyncio
async def test_add_device_to_no_pool_no_group():
    """If No Pool group does not exist, add_device_to_no_pool is a no-op."""
    async with TestSessionLocal() as db:
        await create_device_group(db, "Lab", None)
        dev = await _make_device(db, "NPDev")
        # Should not raise
        await add_device_to_no_pool(db, dev.id)
        assert await _memberships(db) == set()


@pytest.mark.asyncio
async def test_add_device_to_no_pool_duplicate():
    """A device already in No Pool stays in it once, and nothing is raised."""
    async with TestSessionLocal() as db:
        no_pool = await create_device_group(db, "No Pool", "Default")
        dev = await _make_device(db, "NPDev")
        await add_device_to_no_pool(db, dev.id)
        await db.commit()
        await add_device_to_no_pool(db, dev.id)
        assert await _memberships(db) == {(no_pool.id, dev.id)}


# --- scoping: every query keyed by a group, a device, or a user group leaves the
# rows of every other group, device, and user group unread and unchanged. Each test
# seeds the foreign rows first and compares the whole ledger afterwards. ---


async def _memberships(db) -> set[tuple[uuid.UUID, uuid.UUID]]:
    rows = await db.execute(select(DeviceGroupDevice.device_group_id, DeviceGroupDevice.device_id))
    return {(g, d) for g, d in rows.all()}


async def _grants(db) -> set[tuple[uuid.UUID, uuid.UUID]]:
    rows = await db.execute(
        select(DeviceGroupPermission.device_group_id, DeviceGroupPermission.user_group_id)
    )
    return {(g, u) for g, u in rows.all()}


async def _seed_memberships(db, pairs) -> None:
    for group_id, device_id in pairs:
        db.add(DeviceGroupDevice(device_group_id=group_id, device_id=device_id))
    await db.commit()


async def _seed_grants(db, pairs) -> None:
    for group_id, user_group_id in pairs:
        db.add(DeviceGroupPermission(device_group_id=group_id, user_group_id=user_group_id))
    await db.commit()


async def _devices(db, count: int) -> list[uuid.UUID]:
    return [(await _make_device(db, f"Dev{i}")).id for i in range(1, count + 1)]


@pytest.mark.asyncio
async def test_visibility_reads_only_the_grants_of_the_named_user_groups():
    """INV-VIS-1: a device is visible through a grant held by one of the caller's own
    user groups. Two user groups each hold a grant on their own group and a third
    group has no grant: each answer is exactly the named user groups' devices, and
    the permitted groups are exactly the named user groups' grants."""
    async with TestSessionLocal() as db:
        g1 = (await create_device_group(db, "G1", None)).id
        g2 = (await create_device_group(db, "G2", None)).id
        g3 = (await create_device_group(db, "G3", None)).id
        d1, d2, d3, d4 = await _devices(db, 4)
        ug1, ug2 = uuid.uuid4(), uuid.uuid4()
        await _seed_memberships(db, [(g1, d1), (g1, d2), (g2, d3), (g3, d4)])
        await _seed_grants(db, [(g1, ug1), (g2, ug2)])

        assert await get_visible_device_ids(db, [ug1]) == {d1, d2}
        assert await get_visible_device_ids(db, [ug2]) == {d3}
        assert await get_visible_device_ids(db, [ug1, ug2]) == {d1, d2, d3}
        assert await get_visible_device_ids(db, [uuid.uuid4()]) == set()

        assert await get_permitted_device_group_ids(db, [ug1]) == {g1}
        assert await get_permitted_device_group_ids(db, [ug2]) == {g2}
        assert await get_permitted_device_group_ids(db, [ug1, ug2]) == {g1, g2}
        assert await get_permitted_device_group_ids(db, [uuid.uuid4()]) == set()
        assert await get_permitted_device_group_ids(db, []) == set()


@pytest.mark.asyncio
async def test_groups_for_a_device_are_only_the_groups_holding_it():
    """INV-GRP-11: the by-device lookup lists the groups the device is in, and never
    a group that holds only other devices."""
    async with TestSessionLocal() as db:
        g_b = (await create_device_group(db, "B-Lab", None)).id
        g_a = (await create_device_group(db, "A-Lab", None)).id
        g_other = (await create_device_group(db, "C-Other", None)).id
        d1, d2 = await _devices(db, 2)
        await _seed_memberships(db, [(g_b, d1), (g_a, d1), (g_other, d2)])

        groups = await get_device_groups_for_device(db, d1)
        assert sorted(g.name for g in groups) == ["A-Lab", "B-Lab"]
        assert [g.name for g in await get_device_groups_for_device(db, d2)] == ["C-Other"]
        assert await get_device_groups_for_device(db, uuid.uuid4()) == []


@pytest.mark.asyncio
async def test_bulk_add_takes_only_the_added_devices_out_of_no_pool():
    """INV-GRP-5: adding a device to another group removes that device, and only
    that device, from `No Pool`."""
    async with TestSessionLocal() as db:
        no_pool = (await create_device_group(db, "No Pool", "Default")).id
        lab = (await create_device_group(db, "Lab1", None)).id
        d1, d2, d3 = await _devices(db, 3)
        await _seed_memberships(db, [(no_pool, d1), (no_pool, d2), (no_pool, d3)])

        assert await bulk_add_devices(db, lab, [d1, d3]) == (2, 0)
        assert await _memberships(db) == {(no_pool, d2), (lab, d1), (lab, d3)}


@pytest.mark.asyncio
async def test_bulk_add_into_no_pool_keeps_the_new_memberships():
    """INV-GRP-5, the other half: adding devices to `No Pool` itself removes nothing
    from it. The new rows stay and are reported added, and a device's membership of
    another group stays too."""
    async with TestSessionLocal() as db:
        no_pool = (await create_device_group(db, "No Pool", "Default")).id
        lab = (await create_device_group(db, "Lab1", None)).id
        d1, d2, d3 = await _devices(db, 3)
        await _seed_memberships(db, [(lab, d1), (no_pool, d3)])

        assert await bulk_add_devices(db, no_pool, [d1, d2]) == (2, 0)
        assert await _memberships(db) == {(lab, d1), (no_pool, d1), (no_pool, d2), (no_pool, d3)}


@pytest.mark.asyncio
async def test_bulk_add_skips_only_a_membership_of_this_group():
    """INV-GRP-4 and INV-GRP-9: the already-a-member check reads this group's rows
    only, so a device or user group that belongs to another group is still added
    here, and the other group's row stays."""
    async with TestSessionLocal() as db:
        g = (await create_device_group(db, "G", None)).id
        other = (await create_device_group(db, "Other", None)).id
        d1, d2 = await _devices(db, 2)
        ug1, ug2 = uuid.uuid4(), uuid.uuid4()
        await _seed_memberships(db, [(other, d1), (g, d2)])
        await _seed_grants(db, [(other, ug1), (g, ug2)])

        assert await bulk_add_devices(db, g, [d1, d2]) == (1, 1)
        assert await _memberships(db) == {(other, d1), (g, d1), (g, d2)}
        assert await bulk_add_user_groups(db, g, [ug1, ug2]) == (1, 1)
        assert await _grants(db) == {(other, ug1), (g, ug1), (g, ug2)}


def _commit_as_a_concurrent_writer(db, rows):
    """A commit stand-in for the INV-GRP-6 race: our pending rows are discarded,
    another writer's `rows` are committed (one of them a row we were adding), and
    our commit then fails on the unique constraint."""
    real_commit = db.commit
    state = {"fired": False}

    async def side_effect():
        if state["fired"]:
            await real_commit()
            return
        state["fired"] = True
        await db.rollback()
        for row in rows:
            db.add(row)
        await real_commit()
        raise IntegrityError("INSERT ...", {}, _UniqueViolation("refused"))

    return side_effect


@pytest.mark.asyncio
async def test_bulk_add_devices_recount_reads_only_this_group_and_the_requested_ids():
    """INV-GRP-6: after the conflict the answer is recounted from this group's rows
    for the requested ids. Another group holds two of the requested devices and this
    group holds two devices nobody requested; neither may enter the count."""
    async with TestSessionLocal() as db:
        g = (await create_device_group(db, "G", None)).id
        other = (await create_device_group(db, "Other", None)).id
        d1, d2, d3, d4, d5 = await _devices(db, 5)
        await _seed_memberships(db, [(g, d3), (g, d5), (other, d2), (other, d4)])

        raced = DeviceGroupDevice(device_group_id=g, device_id=d1)
        side_effect = _commit_as_a_concurrent_writer(db, [raced])
        with patch.object(db, "commit", side_effect=side_effect):
            assert await bulk_add_devices(db, g, [d1, d2, d4]) == (1, 2)

        assert await _memberships(db) == {(g, d1), (g, d3), (g, d5), (other, d2), (other, d4)}


@pytest.mark.asyncio
async def test_bulk_add_user_groups_recount_reads_only_this_group_and_the_requested_ids():
    """INV-GRP-6 for a grant: after the conflict the answer is recounted from this
    group's grants for the requested user groups only."""
    async with TestSessionLocal() as db:
        g = (await create_device_group(db, "G", None)).id
        other = (await create_device_group(db, "Other", None)).id
        ug1, ug2, ug3, ug4, ug5 = (uuid.uuid4() for _ in range(5))
        await _seed_grants(db, [(g, ug3), (g, ug5), (other, ug2), (other, ug4)])

        raced = DeviceGroupPermission(device_group_id=g, user_group_id=ug1)
        side_effect = _commit_as_a_concurrent_writer(db, [raced])
        with patch.object(db, "commit", side_effect=side_effect):
            assert await bulk_add_user_groups(db, g, [ug1, ug2, ug4]) == (1, 2)

        assert await _grants(db) == {(g, ug1), (g, ug3), (g, ug5), (other, ug2), (other, ug4)}


@pytest.mark.asyncio
async def test_bulk_remove_devices_deletes_only_this_groups_row_for_each_id():
    """INV-GRP-8: a device in this group and another is removed from this group only;
    an id that is a member only elsewhere counts as not found and stays there."""
    async with TestSessionLocal() as db:
        g = (await create_device_group(db, "G", None)).id
        other = (await create_device_group(db, "Other", None)).id
        d1, d2, d3 = await _devices(db, 3)
        await _seed_memberships(db, [(g, d1), (g, d2), (other, d1), (other, d3)])

        assert await bulk_remove_devices(db, g, [d1, d3]) == (1, 1)
        assert await _memberships(db) == {(g, d2), (other, d1), (other, d3)}


@pytest.mark.asyncio
async def test_bulk_remove_user_groups_deletes_only_this_groups_grant_for_each_id():
    """INV-GRP-9: a grant is removed from this group only; a user group granted only
    elsewhere counts as not found and keeps that grant."""
    async with TestSessionLocal() as db:
        g = (await create_device_group(db, "G", None)).id
        other = (await create_device_group(db, "Other", None)).id
        ug1, ug2, ug3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await _seed_grants(db, [(g, ug1), (g, ug2), (other, ug1), (other, ug3)])

        assert await bulk_remove_user_groups(db, g, [ug1, ug3]) == (1, 1)
        assert await _grants(db) == {(g, ug2), (other, ug1), (other, ug3)}
