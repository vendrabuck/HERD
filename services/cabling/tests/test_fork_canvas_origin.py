"""A save releases a line only when the person could see it on the version their canvas was
made from, or was told of a newer one and named it (issue #2387, TOPO-ORDER-4).

Through the real routes on SQLite. That two saves at the same moment store exactly one is
`test_fork_canvas_origin_live_pg.py`.

The fork has four devices and a cable for each of its lines. A canvas is named by the lines
it draws: "ab" is the one from device a to device b.
"""

import uuid

import pytest
from app.models.fork import ForkVersion, ReservationFork
from app.routes import forks
from app.services import version_service
from app.services.fork_canvas_origin import FORK_VERSION_CHANGED_MESSAGE
from app.services.fork_instances import INSTANCES_NOT_DRAWN_DETAIL
from herd_common.fork_canvas_origin import MAX_FORK_VERSION
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from tests.test_fork_versions import (  # noqa: F401
    TestSessionLocal,
    _hdr,
    _internal_token,
    _make_physical,
    _make_topology_with_version,
    client,
    setup_db,
    test_engine,
)

LINES = ("ab", "ac", "bd", "cd")
ROUTE = {"destination": "10.0.0.0/24", "interface": "eth1", "next_hop": "10.1.1.1"}
OTHER_ROUTE = {**ROUTE, "destination": "10.9.0.0/24"}


class Fork:
    """An ACTIVE fork whose version 1 wires the line ab."""

    async def make(self, client, lines=("ab",), instances=()):  # noqa: F811
        self.client = client
        self.device = {name: uuid.uuid4() for name in "abcd"}
        for a, b in LINES:
            await _make_physical(self.device[a], f"to-{b}", self.device[b], f"to-{a}")
        self.rid = uuid.uuid4()
        topology, version = await _make_topology_with_version(self.canvas(*lines))
        made = await client.post(
            "/internal/forks",
            json={
                "reservation_id": str(self.rid),
                "parent_topology_id": str(topology),
                "parent_version_id": str(version),
                "member_device_ids": [*self.members(), *(i["id"] for i in instances)],
                "instances": list(instances),
            },
            headers=_hdr(),
        )
        assert made.status_code == 201, made.text
        self.id = uuid.UUID(made.json()["fork_id"])
        return self

    def members(self, without="") -> list[str]:
        return [str(id_) for name, id_ in self.device.items() if name not in without]

    def canvas(self, *lines, ports=True, routes=(), without="", x=0) -> dict:
        def data(name):
            l3 = {"l3": {"routes": list(routes)}} if name == "a" and routes else {}
            return {"device": {"id": str(self.device[name])}, **l3}

        return {
            "nodes": [
                {"id": name, "position": {"x": x, "y": 0}, "data": data(name)}
                for name in self.device
                if name not in without
            ],
            "edges": [
                {
                    "id": f"{a}{b}-{x}",
                    "source": a,
                    "target": b,
                    "data": {"source_port_name": f"to-{b}", "target_port_name": f"to-{a}"}
                    if ports
                    else {},
                }
                for a, b in lines
            ],
        }

    async def send(self, method, path, **body):
        return await self.client.request(
            method, f"/internal/forks/{self.rid}{path}", json=body, headers=_hdr()
        )

    async def save(self, *lines, made_from=None, canvas_id=None, without="", members=None, **kw):
        body = {"member_device_ids": members or self.members(without)}
        if made_from is not None:
            body["made_from"] = _origin(made_from, canvas_id)
        canvas = self.canvas(*lines, without=without, **kw)
        return await self.send("POST", "/save", canvas_data=canvas, **body)

    async def draft(self, *lines, made_from=None, canvas_id=None, **kw):
        body = {} if made_from is None else {"made_from": _origin(made_from, canvas_id)}
        return await self.send("PUT", "/canvas", canvas_data=self.canvas(*lines, **kw), **body)

    async def restore(self, number, made_from=None):
        version = next(
            v["id"] for v in (await self.read())["versions"] if v["version_number"] == number
        )
        body = {} if made_from is None else {"made_from": _origin(made_from)}
        return await self.send("POST", f"/versions/{version}/restore", **body)

    async def prune(self, *names):
        devices = [str(self.device[name]) for name in names]
        return await self.send("POST", "/prune-devices", device_ids=devices)

    async def read(self) -> dict:
        return (await self.client.get(f"/internal/forks/{self.rid}", headers=_hdr())).json()

    async def draft_from(self) -> int:
        return (await self.read())["draft_from_version"]

    async def wired(self) -> set[str]:
        """The lines that are wired, by name."""
        names = {str(id_): name for name, id_ in self.device.items()}
        ends = [(c["device_a_id"], c["device_b_id"]) for c in (await self.read())["connections"]]
        return {"".join(sorted((names[a], names[b]))) for a, b in ends}

    def named(self, lines: list[dict]) -> list[str]:
        """The lines of a refusal, by name."""
        names = {str(id_): name for name, id_ in self.device.items()}
        return sorted(
            "".join(sorted((names[line["device_a_id"]], names[line["device_b_id"]])))
            for line in lines
        )


def _origin(version, canvas_id=None) -> dict:
    return {"version": version, **({"canvas_id": str(canvas_id)} if canvas_id else {})}


def _stale(resp) -> dict | None:
    """The detail of a refusal for a newer version, or None for any other answer."""
    detail = resp.json().get("detail")
    if resp.status_code != 409 or not isinstance(detail, dict):
        return None
    return detail if detail["error"] == "fork_version_changed" else None


@pytest.fixture
async def fork(client):  # noqa: F811
    return await Fork().make(client)


@pytest.fixture
def routes_pass(monkeypatch):
    """Routes are judged against inventory elsewhere."""

    async def taken(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(forks, "gate_l3_intent", taken)


# --- which save is refused ---


@pytest.mark.parametrize(
    "second, sent, released",
    [
        # Version 1 wires ab. Somebody commits `second`, then `sent` comes from version 1.
        pytest.param(("ab", "ac"), ("ab",), ["ac"], id="it would release a line added since"),
        pytest.param(("ab", "ac"), (), ["ab", "ac"], id="it would release that and its own"),
        pytest.param(("ab", "ac"), ("ab", "ac"), [], id="it draws the line added since too"),
        pytest.param((), ("ab",), [], id="it would wire a line taken off since"),
        pytest.param(("cd",), ("ab",), ["cd"], id="one line was replaced by another"),
        pytest.param(("ab",), (), None, id="nothing else was wired since"),
        pytest.param(("ab",), ("ab", "ac"), None, id="nothing else was wired, and it adds"),
    ],
)
async def test_a_save_from_an_older_version_is_refused_when_the_wiring_changed(
    fork, second, sent, released
):
    assert (await fork.save(*second, made_from=1, x=1)).status_code == 200
    before = await fork.read()
    resp = await fork.save(*sent, made_from=1, x=2)
    if released is None:
        assert resp.status_code == 200, resp.text
        assert await fork.wired() == set(sent)
        return
    detail = _stale(resp)
    assert detail, resp.text
    assert (detail["message"], detail["current_version"]) == (FORK_VERSION_CHANGED_MESSAGE, 2)
    assert detail["current_version_id"] == before["versions"][0]["id"]
    assert fork.named(detail["released_lines"]) == released
    assert detail["released_routes"] == []
    assert await fork.read() == before, "a refused save changed something"


@pytest.mark.parametrize(
    "named, taken",
    [(2, True), (1, False), (3, False), (MAX_FORK_VERSION, False), (None, True)],
    ids=["newest", "older", "one that does not exist", "the highest number", "none"],
)
async def test_the_version_a_save_names(fork, named, taken):
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    resp = await fork.save("ab", made_from=named)
    assert (resp.status_code == 200) is taken, resp.text
    assert await fork.wired() == ({"ab"} if taken else {"ab", "ac"})


async def test_naming_the_newer_version_releases_exactly_what_the_refusal_listed(fork):
    assert (await fork.save("ab", "ac", "cd", made_from=1)).status_code == 200
    detail = _stale(await fork.save("ab", "bd", made_from=1))
    taken = await fork.save("ab", "bd", made_from=detail["current_version"])
    assert taken.status_code == 200, taken.text
    assert fork.named(taken.json()["released"]) == fork.named(detail["released_lines"])
    assert await fork.wired() == {"ab", "bd"}


async def test_a_newer_version_than_the_refusal_named_is_refused_again(fork):
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    first = _stale(await fork.save("ab", made_from=1))
    assert (await fork.save("ab", "ac", "cd", made_from=2)).status_code == 200
    again = _stale(await fork.save("ab", made_from=first["current_version"]))
    assert again["current_version"] == 3
    assert fork.named(again["released_lines"]) == ["ac", "cd"]


async def test_the_ports_of_a_released_line_are_named_and_a_free_choice_is_null(fork):
    assert (await fork.save("ac", made_from=1)).status_code == 200
    (chosen,) = _stale(await fork.save("ab", made_from=1))["released_lines"]
    assert {
        chosen["device_a_id"]: chosen["port_a"],
        chosen["device_b_id"]: chosen["port_b"],
    } == {str(fork.device["a"]): "to-c", str(fork.device["c"]): "to-a"}
    assert (await fork.save("ac", made_from=2, ports=False)).status_code == 200
    (free,) = _stale(await fork.save("ab", made_from=2))["released_lines"]
    assert (free["port_a"], free["port_b"]) == (None, None)


async def test_a_line_that_got_no_cable_is_not_a_change_of_the_wiring(fork):
    """No cable runs between a and d, so a version that draws that line wired nothing."""
    assert (await fork.save("ab", "ad", made_from=1)).status_code == 200
    # Neither when it is drawn,
    assert (await fork.save("ab", made_from=1, x=3)).status_code == 200
    # nor when a later version stops drawing it.
    assert (await fork.save("ab", "cd", made_from=2)).status_code == 200
    assert await fork.wired() == {"ab", "cd"}


async def test_a_line_wired_since_that_the_named_version_drew_without_a_cable_is_listed(fork):
    """Version 2 draws ad, which has no cable yet, so its refusal does not list it. Then the
    cable is laid and the same drawing is committed again: version 3 wires ad."""
    assert (await fork.save("ab", "ad", "ac", made_from=1)).status_code == 200
    first = _stale(await fork.save("ab", made_from=1))
    assert fork.named(first["released_lines"]) == ["ac"]
    await _make_physical(fork.device["a"], "to-d", fork.device["d"], "to-a")
    assert (await fork.save("ab", "ad", "ac", made_from=2)).status_code == 200
    again = _stale(await fork.save("ab", made_from=first["current_version"]))
    assert again["current_version"] == 3
    assert fork.named(again["released_lines"]) == ["ac", "ad"]
    # A canvas that still draws the line releases nothing of it, and is not asked.
    assert (await fork.save("ab", "ad", "ac", "cd", made_from=2)).status_code == 200


async def test_a_route_committed_since_is_listed_too(fork, routes_pass):
    """One the canvas draws too is not."""
    both = [ROUTE, OTHER_ROUTE]
    assert (await fork.save("ab", made_from=1, routes=both)).status_code == 200
    detail = _stale(await fork.save("ab", made_from=1, routes=[OTHER_ROUTE]))
    assert detail["released_lines"] == []
    assert detail["released_routes"] == [
        {"device_id": str(fork.device["a"]), "destination": ROUTE["destination"]}
    ]
    taken = await fork.save("ab", made_from=2, routes=[OTHER_ROUTE])
    assert taken.json()["l3_routes_released"] == 1


async def test_a_route_taken_off_since_refuses_and_lists_nothing(fork, routes_pass):
    """The older canvas would route it again."""
    assert (await fork.save("ab", made_from=1, routes=[ROUTE])).status_code == 200
    assert (await fork.save("ab", made_from=2)).status_code == 200
    detail = _stale(await fork.save("ab", made_from=2, routes=[ROUTE]))
    assert (detail["released_lines"], detail["released_routes"]) == ([], [])


async def test_a_route_of_a_device_given_up_refuses_no_save(fork, routes_pass):
    assert (await fork.save("cd", made_from=1, routes=[ROUTE])).status_code == 200
    assert (await fork.prune("a")).json()["changed"] is True
    assert (await fork.save("cd", "bd", made_from=2, without="a")).status_code == 200


async def test_a_route_that_stands_is_not_a_change(fork, routes_pass):
    assert (await fork.save("ab", made_from=1, routes=[ROUTE])).status_code == 200
    assert (await fork.save("ab", made_from=2, routes=[ROUTE], x=3)).status_code == 200
    assert (await fork.save("ab", "ac", made_from=2, routes=[ROUTE])).status_code == 200


@pytest.mark.parametrize("unreadable", [1, 2])
async def test_a_version_that_cannot_be_read_is_taken_for_a_change(fork, unreadable):
    assert (await fork.save("ab", made_from=1)).status_code == 200
    async with TestSessionLocal() as db:
        version = await db.scalar(
            select(ForkVersion).where(
                ForkVersion.fork_id == fork.id, ForkVersion.version_number == unreadable
            )
        )
        version.canvas_data = {"nodes": "none"}
        await db.commit()
    assert _stale(await fork.save("ab", made_from=1))


async def test_a_version_from_before_paths_were_stored_counts_each_line_it_draws(fork):
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    async with TestSessionLocal() as db:
        for version in await db.scalars(select(ForkVersion)):
            version.link_paths = None
        await db.commit()
    assert fork.named(_stale(await fork.save("ab", made_from=1))["released_lines"]) == ["ac"]


@pytest.mark.parametrize(
    "origin",
    [
        {"version": 0},
        {"version": -1},
        {"version": True},
        {"version": 1.5},
        {"version": "1"},
        {"version": MAX_FORK_VERSION + 1},
        {"canvas_id": str(uuid.uuid4())},
        {"version": 1, "canvas_id": "page"},
        1,
    ],
    ids=str,
)
@pytest.mark.parametrize("kind", ["draft", "save"])
async def test_an_origin_out_of_shape_is_422(fork, kind, origin):
    method, path = ("PUT", "/canvas") if kind == "draft" else ("POST", "/save")
    resp = await fork.send(
        method,
        path,
        canvas_data=fork.canvas("ab"),
        member_device_ids=fork.members(),
        made_from=origin,
    )
    assert resp.status_code == 422, resp.text


# --- a lone editor never meets it ---


async def test_a_lone_editor_commits_again_and_again(fork):
    version = 1
    for lines in (("ab", "ac"), ("ac",), (), ("ab", "cd"), ("ab", "cd")):
        resp = await fork.save(*lines, made_from=version, canvas_id=uuid.uuid4())
        assert resp.status_code == 200, resp.text
        version = resp.json()["version_number"]
        assert await fork.draft_from() == version


async def test_a_commit_whose_answer_was_lost_does_not_refuse_the_next_one(fork):
    """The page still names version 1, and edited on."""
    page = uuid.uuid4()
    assert (await fork.save("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("cd", made_from=1, canvas_id=page)).status_code == 200
    assert await fork.wired() == {"cd"}


async def test_two_commits_whose_answers_were_lost_do_not_refuse_the_next_one(fork):
    page = uuid.uuid4()
    assert (await fork.save("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("cd", made_from=1, canvas_id=page)).status_code == 200


async def test_the_newer_version_is_said_before_a_canvas_older_than_the_stored_one(fork):
    page = str(uuid.uuid4())

    async def send(number, *lines, made_from):
        return await fork.send(
            "POST",
            "/save",
            canvas_data=fork.canvas(*lines),
            member_device_ids=fork.members(),
            made_from=_origin(made_from),
            write_order={"session_id": page, "number": number},
        )

    assert (await send(5, "ab", "ac", made_from=1)).status_code == 200
    assert _stale(await send(4, "ab", made_from=1))
    late = await send(4, "ab", made_from=2)
    assert (late.status_code, _stale(late)) == (409, None)


@pytest.mark.parametrize("canvas_id", [None, uuid.uuid4()], ids=["no id", "another id"])
async def test_a_version_saved_from_another_canvas_is_not_the_persons_own(fork, canvas_id):
    for other in (uuid.uuid4(), None):
        number = len((await fork.read())["versions"])
        line = ("ac", "cd")[number % 2]
        saved = await fork.save(line, made_from=number, canvas_id=other)
        assert saved.status_code == 200, saved.text
        assert _stale(await fork.save("ab", made_from=number, canvas_id=canvas_id))


async def test_an_own_version_does_not_hide_a_later_one_of_somebody_else(fork):
    page = uuid.uuid4()
    assert (await fork.save("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("ab", "ac", "cd", made_from=2)).status_code == 200
    detail = _stale(await fork.save("ab", made_from=1, canvas_id=page))
    assert detail["current_version"] == 3


async def test_an_own_version_older_than_the_named_one_does_not_hide_it(fork):
    """The page committed, was told of a newer version, and chose to replace that one."""
    page = uuid.uuid4()
    assert (await fork.save("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("ab", "cd", made_from=2)).status_code == 200
    assert _stale(await fork.save("ab", "ac", made_from=2, canvas_id=page))
    assert (await fork.save("ab", "ac", made_from=3, canvas_id=page)).status_code == 200


async def test_an_own_version_of_another_fork_is_no_reason(client, fork):  # noqa: F811
    page = uuid.uuid4()
    another = await Fork().make(client)
    assert (await another.save("ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    assert _stale(await fork.save("ab", made_from=1, canvas_id=page))


async def test_a_device_given_up_with_edit_resources_refuses_no_save(fork):
    """Its release appends a version, which no person committed from a canvas."""
    assert (await fork.save("ab", "cd", made_from=1)).status_code == 200
    pruned = await fork.prune("d")
    assert (pruned.json()["changed"], pruned.json()["version_number"]) == (True, 3)
    resp = await fork.save("ab", "ac", made_from=2, without="d")
    assert resp.status_code == 200, resp.text
    assert await fork.wired() == {"ab", "ac"}


async def test_a_line_to_a_device_given_up_refuses_no_save_before_its_release_either(fork):
    """Edit Resources took d off the set, and its release has not reached the fork yet."""
    assert (await fork.save("ab", "cd", made_from=1)).status_code == 200
    resp = await fork.save("ab", made_from=1, without="d")
    assert resp.status_code == 200, resp.text


async def test_a_line_committed_before_the_device_was_given_up_still_refuses(fork):
    assert (await fork.save("ab", "ac", "cd", made_from=1)).status_code == 200
    assert (await fork.prune("d")).json()["changed"]
    detail = _stale(await fork.save("ab", made_from=1, without="d"))
    assert fork.named(detail["released_lines"]) == ["ac"]


# --- the version a draft was made from ---


async def test_a_new_fork_is_made_from_its_first_version(fork):
    assert await fork.draft_from() == 1


@pytest.mark.parametrize("made_from, kept", [(2, 2), (1, 1), (None, 1)])
async def test_a_draft_says_what_it_was_made_from_and_is_taken_all_the_same(fork, made_from, kept):
    """A draft replaces a drawing, so it is taken whatever it was made from."""
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    assert (await fork.draft("ab", made_from=made_from)).status_code == 200
    assert await fork.draft_from() == kept
    # What an editor opened now names, and what it is told.
    assert bool(_stale(await fork.save("ab", made_from=kept))) is (kept == 1)


async def test_a_draft_that_arrives_after_its_own_commit_keeps_the_new_version(fork):
    """The same canvas was sent as a draft first, from version 1, and is answered last."""
    page = uuid.uuid4()
    assert (await fork.save("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert (await fork.draft("ab", "ac", made_from=1, canvas_id=page)).status_code == 200
    assert await fork.draft_from() == 2


@pytest.mark.parametrize(
    "restored, made_from, kept",
    [
        pytest.param(1, 3, 3, id="an older one over the newest"),
        pytest.param(1, 1, 1, id="an older one by a page that saw no newer one"),
        pytest.param(3, 1, 3, id="the newest one by a page that saw it only now"),
        pytest.param(2, None, 2, id="by a caller that names none"),
    ],
)
async def test_a_restored_draft_says_the_newest_version_the_person_saw(
    fork, restored, made_from, kept
):
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    assert (await fork.save("ab", "ac", "cd", made_from=2)).status_code == 200
    assert (await fork.restore(restored, made_from)).status_code == 200
    assert await fork.draft_from() == kept
    lines = (("ab",), ("ab", "ac"), ("ab", "ac", "cd"))[restored - 1]
    assert bool(_stale(await fork.save(*lines, made_from=kept))) is (kept < 3)


async def test_a_draft_that_cannot_be_read_is_answered_as_the_newest_version(fork):
    assert (await fork.save("ab", "ac", made_from=1)).status_code == 200
    assert (await fork.draft("ab", made_from=1)).status_code == 200
    async with TestSessionLocal() as db:
        row = await db.get(ReservationFork, fork.id)
        row.canvas_data = {"nodes": "none"}
        await db.commit()
    read = await fork.read()
    assert (read["draft_from_version"], len(read["canvas_data"]["edges"])) == (2, 2)
    async with TestSessionLocal() as db:
        for version in await db.scalars(select(ForkVersion)):
            version.canvas_data = {"nodes": "none"}
        await db.commit()
    read = await fork.read()
    assert (read["draft_from_version"], read["canvas_data"]) == (1, None)


# --- with the other refusals of a save ---


async def test_the_newer_version_is_said_before_a_missing_instance(client):  # noqa: F811
    vm = {"id": str(uuid.uuid4()), "name": "vm-1"}
    fork = await Fork().make(client, instances=[vm])
    members = [*fork.members(), vm["id"]]
    node = {"id": "vm", "data": {"device": vm}}

    async def save(*lines, made_from, drawn):
        canvas = fork.canvas(*lines)
        canvas["nodes"] += [node] if drawn else []
        return await fork.send(
            "POST",
            "/save",
            canvas_data=canvas,
            member_device_ids=members,
            made_from={"version": made_from},
        )

    assert (await save("ab", "ac", made_from=1, drawn=True)).status_code == 200
    assert _stale(await save("ab", made_from=1, drawn=False))
    told = await save("ab", made_from=2, drawn=False)
    assert (told.status_code, told.json()["detail"]) == (409, INSTANCES_NOT_DRAWN_DETAIL)
    # What Reload puts on the canvas draws the instance, and a save of it is taken.
    assert (await fork.restore(2, made_from=1)).status_code == 200
    read = await fork.read()
    assert vm["id"] in {n["data"]["device"]["id"] for n in read["canvas_data"]["nodes"]}
    taken = await fork.send(
        "POST",
        "/save",
        canvas_data=read["canvas_data"],
        member_device_ids=members,
        made_from={"version": read["draft_from_version"]},
    )
    assert taken.status_code == 200, taken.text


async def test_a_save_that_tries_again_is_judged_again(fork, monkeypatch):
    """The retry of a lost version number has given up the row lock, so somebody else's
    version may be there by then."""
    real, tries = version_service.commit_in_time, []

    async def lose_the_first(db, fork_id, apply_by):
        tries.append(1)
        if len(tries) == 1:
            await db.rollback()
            async with TestSessionLocal() as other:
                other.add(
                    ForkVersion(
                        fork_id=fork.id,
                        version_number=2,
                        canvas_data=fork.canvas("ab", "ac"),
                    )
                )
                await other.commit()
            raise IntegrityError("version number taken", None, Exception())
        await real(db, fork_id, apply_by)

    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    assert _stale(await fork.save("ab", made_from=1))
    assert (len(tries), await fork.draft_from()) == (1, 1)


async def test_the_draft_keeps_the_number_the_second_try_got(fork, monkeypatch):
    real, tries = version_service.commit_in_time, []

    async def lose_the_first(db, fork_id, apply_by):
        tries.append(1)
        if len(tries) == 1:
            await db.rollback()
            async with TestSessionLocal() as other:
                same = fork.canvas("ab")
                other.add(ForkVersion(fork_id=fork.id, version_number=2, canvas_data=same))
                await other.commit()
            raise IntegrityError("version number taken", None, Exception())
        await real(db, fork_id, apply_by)

    monkeypatch.setattr(version_service, "commit_in_time", lose_the_first)
    assert (await fork.save("ab", "ac", made_from=1)).json()["version_number"] == 3
    assert await fork.draft_from() == 3


async def test_what_the_comparison_costs(fork):
    """In place of a load run: the statements a save sends. One that names no version sends
    what it sent before the rule. One that names the newest sends one more, two with the id of
    its canvas, as the page does; each is answered with one number. Only a newer version is
    read, by a third."""
    sent = []

    def note(_conn, _cursor, statement, *_rest):
        sent.append(statement)

    async def count(**kw) -> int:
        sent.clear()
        await fork.save("ab", **kw)
        return len(sent)

    await count()
    event.listen(test_engine.sync_engine, "before_cursor_execute", note)
    try:
        plain = await count()
        newest = len((await fork.read())["versions"])
        assert await count(made_from=newest) == plain + 1
        assert await count(made_from=newest + 1, canvas_id=uuid.uuid4()) == plain + 2
        assert await count(made_from=newest, canvas_id=uuid.uuid4()) == plain + 3
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", note)
