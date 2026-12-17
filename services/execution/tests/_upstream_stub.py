"""The one stand-in for execution's upstream services in tests (issue #1341 step 1b).

`StubUpstreamReader` is a real `UpstreamReader` whose `read_*` methods, the one place
the reader sends a request, answer from tables the test gives instead. Everything
above that seam is the real class: `get_device`, `get_latest_config`, and
`get_template` memoize an answered read for the reader's life exactly as in
production, a read that raises is not remembered, and an entry point that is handed
the stub opens each of its passes on `stub.fresh()`, as it opens a new reader per
pass by default. A test passes the stub to the function it calls (an entry point's
`reader=` keyword, or a layer's reader argument), so no test names the module a read
is written in, and moving a layer to another module changes no test.

One keyword per kind of read, each a table (`protected_ports` is keyed by one device
id although a read names many, see `read_protected_ports`):

- a mapping from the key the code passes (a device, template, hypervisor, or secret
  id, or a reservation id for `fork_intents`) to the answer; a key the mapping does
  not hold raises `UnstubbedRead`, never a silent None;
- a callable taking the key, plain or async, whose return value is the answer: a
  function of the key, `always(answer)` for the same answer to every key, or an
  `AsyncMock` for a test that counts or inspects the reads;
- None (the default): the kind is not stubbed, and the real read runs over `client`
  (with no client, each read opens its own, as the production fetchers do).

An answer that is an exception instance is raised instead of returned, so a table
tells the reader to fail with any error class (`TransientUpstreamError`,
`PermanentEventError`, or another). Every read through the seam, stubbed or not, is
appended to `reads` as `(kind, key)` before it is answered, and the list is shared
with every reader `fresh()` makes from this one; `reads_of(kind)` lists the keys of
one kind. `client` is what the reader's `client` property returns, for the writes the
dynamic-instance layer sends on the event's client.

The hold read (`read_recipe_hold`, issues #2004 and #2005) is keyed by the pair
`(template_id, hypervisor_id)` in a `recipe_holds` table. With no such table and a
`templates` table, the stub answers it as inventory would if nothing changed since the
reader's last answers: from the last answer this reader (or one `fresh()` made from it)
gave to a read of that template (None when it was None) and of that hypervisor (found
unless that answer was None; found when the hypervisor was never read). No table is
consulted again, so a table with side effects runs once per read as before. A test that
models a change between the create's reads and its hold read stubs `recipe_holds`.
With neither table the real read runs over `client`.
"""

import inspect
from collections.abc import Mapping

from app.services.wiring.upstream import UpstreamReader

_KEEP = object()


class UnstubbedRead(AssertionError):
    """A read of a key that the stub's mapping for that kind does not hold."""


def always(answer):
    """A table that gives `answer` for every key (raised when it is an exception)."""
    return lambda _key: answer


class StubUpstreamReader(UpstreamReader):
    def __init__(
        self,
        *,
        devices=None,
        templates=None,
        latest_configs=None,
        hypervisors=None,
        secrets=None,
        fork_intents=None,
        recipe_holds=None,
        protected_ports=None,
        client=None,
    ):
        super().__init__(client)
        self._tables = {
            "device": devices,
            "template": templates,
            "latest_config": latest_configs,
            "hypervisor": hypervisors,
            "secret_value": secrets,
            "fork_intent": fork_intents,
            "recipe_hold": recipe_holds,
            "protected_ports": protected_ports,
        }
        self.reads: list[tuple[str, str]] = []
        # The last answer given per (kind, key), shared with every fresh() copy.
        self.last_answers: dict[tuple[str, str], object] = {}

    def replace(self, *, client=_KEEP, **tables) -> "StubUpstreamReader":
        """A new stub with this one's tables and client, the keywords given replacing
        theirs (`fork_intents=...`, `client=...`), and an empty record of reads."""
        current = {
            "devices": self._tables["device"],
            "templates": self._tables["template"],
            "latest_configs": self._tables["latest_config"],
            "hypervisors": self._tables["hypervisor"],
            "secrets": self._tables["secret_value"],
            "fork_intents": self._tables["fork_intent"],
            "recipe_holds": self._tables["recipe_hold"],
            "protected_ports": self._tables["protected_ports"],
        }
        unknown = set(tables) - set(current)
        if unknown:
            raise TypeError(f"no such table: {sorted(unknown)}")
        return StubUpstreamReader(
            **{**current, **tables}, client=self.client if client is _KEEP else client
        )

    def reads_of(self, kind: str) -> list[str]:
        """The keys read through the seam for one kind, in order."""
        return [key for read_kind, key in self.reads if read_kind == kind]

    async def _lookup(self, kind: str, key):
        """The answer `kind`'s table gives for `key`, raised when it is an exception."""
        table = self._tables[kind]
        if isinstance(table, Mapping):
            if key not in table:
                raise UnstubbedRead(f"no {kind} {key!r} in the stub's table")
            answer = table[key]
        else:
            answer = table(key)
            if inspect.isawaitable(answer):
                answer = await answer
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def _answer(self, kind: str, key: str, real):
        self.reads.append((kind, key))
        if self._tables[kind] is None:
            answer = await real(key)
        else:
            answer = await self._lookup(kind, key)
        self.last_answers[(kind, key)] = answer
        return answer

    async def _derived_hold(self, template_id: str, hypervisor_id: str) -> dict | None:
        """The hold read answered from the reader's last template and hypervisor answers."""
        if ("template", template_id) in self.last_answers:
            template = self.last_answers[("template", template_id)]
        else:
            template = await self._lookup("template", template_id)
        if template is None:
            return None
        found = self.last_answers.get(("hypervisor", hypervisor_id), True) is not None
        driver_id = template.get("driver_id")
        template_hypervisor = template.get("hypervisor_id")
        return {
            "driver_id": None if driver_id is None else str(driver_id),
            "hypervisor_id": None if template_hypervisor is None else str(template_hypervisor),
            "hypervisor_found": found,
        }

    async def read_device(self, device_id: str) -> dict | None:
        return await self._answer("device", device_id, super().read_device)

    async def read_template(self, template_id: str) -> dict | None:
        return await self._answer("template", template_id, super().read_template)

    async def read_recipe_hold(self, template_id: str, hypervisor_id: str) -> dict | None:
        key = (template_id, hypervisor_id)
        self.reads.append(("recipe_hold", key))
        if self._tables["recipe_hold"] is not None:
            return await self._lookup("recipe_hold", key)
        if self._tables["template"] is not None:
            return await self._derived_hold(template_id, hypervisor_id)
        return await super().read_recipe_hold(template_id, hypervisor_id)

    async def read_latest_config(self, device_id: str) -> dict | None:
        return await self._answer("latest_config", device_id, super().read_latest_config)

    async def read_hypervisor(self, hypervisor_id: str) -> dict | None:
        return await self._answer("hypervisor", hypervisor_id, super().read_hypervisor)

    async def read_secret_value(self, secret_id: str) -> dict | None:
        return await self._answer("secret_value", secret_id, super().read_secret_value)

    async def read_fork_intent(self, reservation_id: str):
        return await self._answer("fork_intent", reservation_id, super().read_fork_intent)

    async def read_protected_ports(self, device_ids: list[str]) -> dict[str, frozenset[str]]:
        """One protected-port read of `device_ids`, recorded as one read whose key is
        the tuple of ids. The `protected_ports` table answers PER DEVICE: a mapping or
        callable from one device id to its protected port names (or an exception, which
        fails the whole read), so a key the mapping does not hold raises
        `UnstubbedRead`. With no table the real read runs, which the suite's autouse
        `_cabling_protects_no_port` answers with nothing protected."""
        key = tuple(device_ids)
        self.reads.append(("protected_ports", key))
        if self._tables["protected_ports"] is None:
            return await super().read_protected_ports(device_ids)
        answer = {}
        for device_id in device_ids:
            answer[device_id] = frozenset(await self._lookup("protected_ports", device_id))
        self.last_answers[("protected_ports", key)] = answer
        return answer
