"""Cabling's side of the number of a device set, for tests that stand in for
`_cabling_fork_call` (TOPO-ORDER-3, RES-FORK-28)."""

import uuid

import httpx
from app.services.upstream_failure import UpstreamUnavailable
from herd_common.fork_device_set import FORK_DEVICE_SET_CHANGED_ERROR


class _Numbers:
    """The highest number told for each fork, as cabling keeps it."""

    def __init__(self):
        self._told: dict[str, int] = {}

    def refusal(self, fork: str, number: int) -> httpx.Response | None:
        """Cabling's answer to a number lower than the highest, else None and it is kept."""
        told = self._told.get(fork, 0)
        if number >= told:
            self._told[fork] = number
            return None
        detail = {"error": FORK_DEVICE_SET_CHANGED_ERROR, "message": "m", "number": told}
        return httpx.Response(409, json={"detail": detail})


class TakingNumbers:
    """Takes the number of every edit itself and hands every other call to `prune`, a mock
    of the prune route, which then sees only what is pruned. A prune that carries a number
    lower than the highest is refused here. Everything else asked of it is asked of `prune`,
    so `await_count` counts prunes, not edits."""

    def __init__(self, prune):
        self._prune = prune
        self._numbers = _Numbers()

    def __getattr__(self, name):
        return getattr(self._prune, name)

    async def __call__(self, method, path, json_body=None, **_kwargs):
        fork, _, step = path.rpartition("/")
        if step == "device-set":
            assert method == "PUT"
            refused = self._numbers.refusal(fork, json_body["device_set_number"])
            return refused or httpx.Response(204)
        if step == "prune-devices":
            json_body = dict(json_body)
            refused = self._numbers.refusal(fork, json_body.pop("device_set_number"))
            if refused is not None:
                return refused
        return await self._prune(method, path, json_body=json_body)


class StandInFork:
    """Cabling with one fork, for tests that drive the real edit and the real sweep.

    `drawn` is what the fork holds; a prune takes its devices out of it. Like cabling
    (TOPO-ORDER-3) it keeps the highest number it was told and carries out no prune with a
    lower one. `how` says what becomes of the next calls:

    - "ok": carried out and answered;
    - "refused": a prune is answered 503, nothing changed;
    - "lost": a prune is carried out, and its answer never arrives;
    - "late": the caller of a prune gives up waiting, and `land()` carries it out, or not,
      later;
    - "told_lost": the number of an edit is taken, and the answer never arrives;
    - "down": cabling answers nothing;
    - "no_fork": the fork does not exist yet; a number is taken all the same.

    `asked` lists the devices each prune named, `released` those each one took out of the
    fork, `refused_as_older` counts the prunes a higher number refused, and
    `before_a_prune`, when set, runs once between a prune's arrival and its judgment.
    """

    def __init__(self, drawn):
        self.drawn = {str(d) for d in drawn}
        self.how = "ok"
        self.asked: list[list[str]] = []
        self.released: list[set[str]] = []
        self.refused_as_older = 0
        self.before_a_prune = None
        self._numbers = _Numbers()
        self._late: list[tuple] = []

    def _carry_out(self, fork, body) -> httpx.Response:
        refused = self._numbers.refusal(fork, body["device_set_number"])
        if refused is not None:
            self.refused_as_older += 1
            return refused
        released = self.drawn & set(body["device_ids"])
        if released:
            self.drawn -= released
            self.released.append(released)
        answer = {"fork_id": str(uuid.uuid4()), "version_number": 2, "changed": bool(released)}
        return httpx.Response(200, json={**answer, "released": []})

    def draw(self, *device_ids) -> None:
        """A stored draft or a Commit that draws the devices."""
        self.drawn |= {str(d) for d in device_ids}

    def land(self) -> None:
        late, self._late = self._late, []
        for fork, body in late:
            self._carry_out(fork, body)

    async def __call__(self, method, path, json_body=None, **_kwargs):
        if self.how == "down":
            raise UpstreamUnavailable("cabling is down")
        fork, _, step = path.rpartition("/")
        if step == "device-set":
            refused = self._numbers.refusal(fork, json_body["device_set_number"])
            if self.how == "told_lost":
                raise UpstreamUnavailable("the answer was lost")
            return refused or httpx.Response(204)
        if self.how == "no_fork":
            return httpx.Response(404, json={"detail": "Fork not found"})
        assert step == "prune-devices", path
        self.asked.append(sorted(json_body["device_ids"]))
        if self.before_a_prune is not None:
            hook, self.before_a_prune = self.before_a_prune, None
            await hook()
        if self.how == "refused":
            return httpx.Response(503, json={"detail": "x"})
        if self.how == "late":
            self._late.append((fork, json_body))
            raise UpstreamUnavailable("no answer in time")
        answer = self._carry_out(fork, json_body)
        if self.how == "lost":
            raise UpstreamUnavailable("the answer was lost")
        return answer
