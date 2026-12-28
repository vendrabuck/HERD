"""Cabling's side of a prune permit for tests that stand in for `_cabling_fork_call`
(TOPO-PRUNE-5, RES-FORK-27)."""

import uuid

import httpx
from app.services.upstream_failure import UpstreamUnavailable


class GivingPermits:
    """Gives permits itself and hands every other call to `prune`, a mock of the prune
    route, which then sees only what is pruned. A prune that does not name the newest
    permit of its fork fails the test. Everything else asked of it is asked of `prune`,
    so `await_count` counts prunes, not permits."""

    def __init__(self, prune):
        self._prune = prune
        self._newest: dict[str, str] = {}

    def __getattr__(self, name):
        return getattr(self._prune, name)

    async def __call__(self, method, path, json_body=None, **_kwargs):
        fork, _, step = path.rpartition("/")
        if step == "prune-permit":
            assert (method, json_body) == ("POST", None)
            self._newest[fork] = f"permit-{uuid.uuid4()}"
            return httpx.Response(
                200, json={"fork_id": str(uuid.uuid4()), "permit": self._newest[fork]}
            )
        if step == "prune-devices":
            json_body = dict(json_body)
            assert json_body.pop("permit") == self._newest[fork]
        return await self._prune(method, path, json_body=json_body)


class StandInFork:
    """Cabling with one fork, for tests that drive the real edit and the real sweep.

    `drawn` is what the fork holds; a prune takes its devices out of it. Like cabling
    (TOPO-PRUNE-5) it carries out only a prune that names the newest permit, and one that
    released something voids it. `how` says what becomes of the next prune:

    - "ok": carried out and answered;
    - "refused": answered 503, nothing changed;
    - "lost": carried out, and the answer never arrives;
    - "late": the caller gives up waiting, and `land()` carries it out, or not, later;
    - "down": cabling answers nothing, a permit included;
    - "no_fork": the fork does not exist yet, a permit included.

    `asked` lists the devices each prune named, `released` those each one took out of the
    fork, and `before_a_prune`, when set, runs once between a prune's arrival and its
    judgment.
    """

    def __init__(self, drawn):
        self.drawn = {str(d) for d in drawn}
        self.how = "ok"
        self.asked: list[list[str]] = []
        self.released: list[set[str]] = []
        self.refused_as_void = 0
        self.before_a_prune = None
        self._permit = "none given"
        self._late: list[dict] = []

    def _carry_out(self, body) -> httpx.Response:
        if body["permit"] != self._permit:
            self.refused_as_void += 1
            return httpx.Response(412, json={"detail": "The prune permit is void"})
        released = self.drawn & set(body["device_ids"])
        if released:
            self._permit = "void"
            self.drawn -= released
            self.released.append(released)
        answer = {"fork_id": str(uuid.uuid4()), "version_number": 2, "changed": bool(released)}
        return httpx.Response(200, json={**answer, "released": []})

    def draw(self, *device_ids) -> None:
        """A stored draft or a Commit that draws the devices, which voids the permit."""
        self._permit = "void"
        self.drawn |= {str(d) for d in device_ids}

    def land(self) -> None:
        late, self._late = self._late, []
        for body in late:
            self._carry_out(body)

    async def __call__(self, method, path, json_body=None, **_kwargs):
        if self.how == "down":
            raise UpstreamUnavailable("cabling is down")
        if self.how == "no_fork":
            return httpx.Response(404, json={"detail": "Fork not found"})
        if path.endswith("/prune-permit"):
            self._permit = f"permit-{uuid.uuid4()}"
            return httpx.Response(200, json={"permit": self._permit})
        assert path.endswith("/prune-devices"), path
        self.asked.append(sorted(json_body["device_ids"]))
        if self.before_a_prune is not None:
            hook, self.before_a_prune = self.before_a_prune, None
            await hook()
        if self.how == "refused":
            return httpx.Response(503, json={"detail": "x"})
        if self.how == "late":
            self._late.append(json_body)
            raise UpstreamUnavailable("no answer in time")
        answer = self._carry_out(json_body)
        if self.how == "lost":
            raise UpstreamUnavailable("the answer was lost")
        return answer
