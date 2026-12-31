"""Structural guard: ai-orchestrator waits for nothing with a transaction open (issue #2557,
AI-POOL-1).

A session holds a pooled connection from its first statement until its transaction ends. A
function that then asks the model, or another service, holds the connection for as long as
the answer takes, and fifteen of them hold every connection of a process.

Pure AST, no service import. It reads every function under `services/ai-orchestrator/app`
that has a session and follows its statements, asking at each wait whether the transaction
may still be open. The four terms:

- A SESSION is a parameter annotated `AsyncSession`, defaulting to `Depends(get_db)`, or
  named `db` or `session`; what `AsyncSessionLocal()` is bound to; and an attribute named
  like a field annotated `AsyncSession` or an attribute assigned from a session
  (`turn.db`). An object of a class with such a field, as a parameter or as the result of a
  function annotated to return it, gives its session to whatever it is given to. A function
  defined inside another has the sessions of the outer one that it names.
- A WAIT is everything a function awaits that is not given the session: an awaited call or
  name, an `async for`, an `async with`. Nothing needs to be listed for a new wait to be
  seen; what is no wait is listed, in `NOT_A_WAIT`.
- OPEN is what a call given the session leaves behind, unless it is an END; what is left
  out is `SENDS_NOTHING` and, not awaited, the service's own plain functions and classes. A
  function starts open too, also when it has read nothing: its caller, or another
  dependency of its route, may have. One that is given no session, and only opens its own,
  starts closed.
- An END is `commit`, `rollback`, or `close` of the session, `end_read_transaction`, and
  every function of the service that the same reading shows to end the transaction on each
  way it returns. So is the end of `async with db.begin()`, and never that of a savepoint.

Branches, loops, `try`, `return`, and `raise` are followed; an `except` or `finally` is
taken to begin with whatever its `try` could have left open, the middle of a call given the
session included.

Its limits. Functions are told apart by name alone, so one of two with the same name is an
END only when both are, and one named as in `NOT_A_WAIT` is never a wait. One state stands
for all the sessions of a function, so the end of one hides that another is open. It does
not see: a session under any other name, kept in a container, or bound by a helper's
`async with` or `async for`; a wait inside a function of another package, or in what a
function without `async` returns, that is given the session; a wait in a dependency FastAPI
resolves after another dependency has read; a `yield`; a call that blocks without `await`; a
connection taken from the engine. The suite of the service watches the
calls its tests make, under whatever name (`services/ai-orchestrator/tests/conftest.py`).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "services" / "ai-orchestrator" / "app"

NOT_A_WAIT = {
    # `async with` on these enters a scope or builds a client; what is awaited inside is
    # judged itself.
    "timeout",
    "AsyncClient",
    "aclosing",
    "new_dispatcher",
    # Carries a task to its end; the task's work is judged where the task is made.
    "uncancellable",
}
ENDS_OF_A_SESSION = {"commit", "rollback", "close"}
# Session methods that send no statement and are not awaited.
SENDS_NOTHING = {"add", "add_all", "expunge", "expunge_all", "expire_all"}
SENDS_NOTHING |= {"in_transaction", "get_bind"}
# What runs the calls it is given.
RUNS_ITS_ARGUMENTS = {"gather", "wait_for", "shield", "create_task", "ensure_future"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _name(node: ast.AST | None) -> str:
    """The last name of a call, an attribute, or a name; empty for anything else."""
    if isinstance(node, ast.Call):
        return _name(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _names_in(annotation: ast.AST | None) -> set[str]:
    if annotation is None:
        return set()
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        annotation = ast.parse(annotation.value, mode="eval")
    return {_name(node) for node in ast.walk(annotation)} - {""}


def _parameters(fn: ast.AST) -> list[tuple[ast.arg, ast.expr | None]]:
    positional = [*fn.args.posonlyargs, *fn.args.args]
    padded = [None] * (len(positional) - len(fn.args.defaults)) + fn.args.defaults
    return [*zip(positional, padded), *zip(fn.args.kwonlyargs, fn.args.kw_defaults)]


def _made_by(node: ast.Assign) -> str:
    """The function whose result is assigned, awaited or not."""
    value = node.value.value if isinstance(node.value, ast.Await) else node.value
    return _name(value) if isinstance(value, ast.Call) else ""


class _Service:
    """The functions of every module, and the attributes and classes that hold a session."""

    def __init__(self, sources: dict[str, str]) -> None:
        self.functions: list[tuple[str, ast.AST, ast.AST | None]] = []
        self.fields: set[str] = set()
        self.holders: set[str] = set()
        self.classes: set[str] = set()
        self.returns: dict[str, set[str]] = {}
        trees = {name: ast.parse(source, filename=name) for name, source in sources.items()}
        for module, tree in trees.items():
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    self.classes.add(node.name)
                    self._read_class(node)
            self._collect(module, tree, None)
        for _, fn, _ in self.functions:
            self.returns.setdefault(fn.name, set()).update(_names_in(fn.returns))
        self.ends: set[str] = {"end_read_transaction"}

    def _read_class(self, node: ast.ClassDef) -> None:
        fields = {
            _name(item.target)
            for item in node.body
            if isinstance(item, ast.AnnAssign) and "AsyncSession" in _names_in(item.annotation)
        }
        for fn in (n for n in ast.walk(node) if isinstance(n, FUNCTIONS[:2])):
            given = {a.arg for a, default in _parameters(fn) if self._is_session(a, default)}
            for item in (n for n in ast.walk(fn) if isinstance(n, ast.Assign)):
                if _name(item.value) in given:
                    fields |= {t.attr for t in item.targets if isinstance(t, ast.Attribute)}
        if fields:
            self.fields |= fields
            self.holders.add(node.name)

    def _collect(self, module: str, node: ast.AST, outer: ast.AST | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FUNCTIONS[:2]):
                self.functions.append((module, child, outer))
                self._collect(module, child, child)
            else:
                self._collect(module, child, outer)

    def _is_session(self, arg: ast.arg, default: ast.expr | None) -> bool:
        from_get_db = _name(default) == "Depends" and "get_db" in map(_name, default.args)
        named = _names_in(arg.annotation)
        return arg.arg in ("db", "session") or from_get_db or "AsyncSession" in named

    def holders_of(self, fn: ast.AST, outer: ast.AST | None) -> set[str]:
        found = {a.arg for a, _ in _parameters(fn) if _names_in(a.annotation) & self.holders}
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and self.returns.get(_made_by(node), set()) & (
                self.holders
            ):
                found |= {_name(target) for target in node.targets}
        return found | self._from_outside(fn, outer, self.holders_of)

    def is_given_one(self, fn: ast.AST, outer: ast.AST | None) -> bool:
        """Whether a session can come from outside the function."""
        return (
            any(self._is_session(a, default) for a, default in _parameters(fn))
            or bool(self.holders_of(fn, outer) | self._from_outside(fn, outer, self.sessions_of))
            or any(isinstance(n, ast.Attribute) and n.attr in self.fields for n in ast.walk(fn))
        )

    def sessions_of(self, fn: ast.AST, outer: ast.AST | None) -> set[str]:
        found = {a.arg for a, default in _parameters(fn) if self._is_session(a, default)}
        for node in ast.walk(fn):
            if isinstance(node, ast.withitem) and _name(node.context_expr) == "AsyncSessionLocal":
                found.add(_name(node.optional_vars))
            if isinstance(node, ast.Assign) and _made_by(node) == "AsyncSessionLocal":
                found |= {_name(target) for target in node.targets}
        return (found | self._from_outside(fn, outer, self.sessions_of)) - {""}

    def _from_outside(self, fn: ast.AST, outer: ast.AST | None, names_of) -> set[str]:
        if outer is None:
            return set()
        theirs = next(o for _, f, o in self.functions if f is outer)
        return names_of(outer, theirs) & {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}

    def read(self) -> list[tuple[str, str, str]]:
        """(module, function, wait) of each wait that may be in a transaction."""
        readers = []
        for module, fn, outer in self.functions:
            names = self.sessions_of(fn, outer), self.holders_of(fn, outer)
            if any(names) or any(
                isinstance(n, ast.Attribute) and n.attr in self.fields for n in ast.walk(fn)
            ):
                readers.append((module, fn, (*names, self.is_given_one(fn, outer))))
        self.judged = {fn.name for _, fn, _ in readers if isinstance(fn, ast.AsyncFunctionDef)}
        plain = {f.name for _, f, _ in self.functions if isinstance(f, ast.FunctionDef)}
        coroutines = {f.name for _, f, _ in self.functions if isinstance(f, ast.AsyncFunctionDef)}
        self.not_async = (plain | self.classes) - coroutines
        while True:
            found, closes = [], {}
            for module, fn, names in readers:
                reading = _Reading(self, *names)
                ended = reading.run(fn)
                found += [(module, fn.name, wait) for wait in reading.waits]
                closes.setdefault(fn.name, []).append(ended)
            ends = {"end_read_transaction"} | {n for n, ways in closes.items() if all(ways)}
            if ends == self.ends:
                return sorted(set(found))
            self.ends = ends


class _Reading:
    """One function followed from its first statement. `state` is whether the transaction
    may be open, or None where the function cannot be."""

    def __init__(self, service: _Service, sessions: set[str], holders: set[str], given: bool):
        self.service, self.sessions, self.holders = service, sessions, holders
        self.given = given
        self.state: bool | None = given
        self.waits: list[str] = []
        self.exits: list[bool] = []
        self.was: list[bool | None] = [given]
        self.loops: list[tuple[list, list]] = []

    def run(self, fn: ast.AST) -> bool:
        self.block(fn.body)
        self.exits += [self.state] if self.state is not None else []
        return isinstance(fn, ast.AsyncFunctionDef) and self.given and not any(self.exits)

    # --- statements ---

    def set(self, state: bool | None) -> None:
        self.state = state
        self.was.append(state)

    def block(self, body: list[ast.stmt]) -> None:
        for statement in body:
            if self.state is None:
                return
            self.statement(statement)

    def branches(self, *bodies: list[ast.stmt]) -> None:
        before, after = self.state, []
        for body in bodies:
            self.set(before)
            self.block(body)
            after.append(self.state)
        self.set(_either(after))

    def statement(self, node: ast.stmt) -> None:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef() | ast.ClassDef():
                return
            case ast.Return():
                self.expression(node.value)
                self.exits.append(self.state)
                self.set(None)
            case ast.Raise():
                self.expression(node.exc)
                self.set(None)
            case ast.Break() | ast.Continue():
                self.loops[-1][isinstance(node, ast.Continue)].append(self.state)
                self.set(None)
            case ast.If():
                self.expression(node.test)
                self.branches(node.body, node.orelse)
            case ast.Match():
                self.expression(node.subject)
                self.branches(*(case.body for case in node.cases), [])
            case ast.While() | ast.For() | ast.AsyncFor():
                self.loop(node)
            case ast.With() | ast.AsyncWith():
                self.scope(node)
            case ast.Try() | ast.TryStar():
                self.attempt(node)
            case _:
                for child in ast.iter_child_nodes(node):
                    self.expression(child)

    def loop(self, node) -> None:
        if isinstance(node, ast.For):
            self.expression(node.iter)
        broken, again = [], []
        self.loops.append((broken, again))
        for _ in range(2):  # the second round begins with what the first left
            if isinstance(node, ast.While):
                self.expression(node.test)
            elif isinstance(node, ast.AsyncFor):
                self.awaited(node.iter)
            ended = self.state
            self.block(node.body)
            self.set(_either([ended, self.state, *again]))
        self.loops.pop()
        self.block(node.orelse)
        self.set(_either([self.state, *broken]))

    def scope(self, node) -> None:
        before, own, transaction = self.state, False, False
        for item in node.items:
            call = item.context_expr
            if _name(call) == "AsyncSessionLocal":
                own = True
                # What another session of the function has open stays open beside it.
                others = (self.sessions - {_name(item.optional_vars)}) | self.holders
                self.set(bool(before and others))
            elif isinstance(node, ast.AsyncWith):
                # A savepoint's end leaves the transaction around it open.
                held_by = getattr(getattr(call, "func", None), "value", None)
                transaction |= _name(call) == "begin" and self.is_session(held_by)
                self.awaited(call)
            else:
                self.expression(call)
        began = len(self.was) - 1
        self.block(node.body)
        if any(_name(item.context_expr) == "suppress" for item in node.items):
            self.set(_either([self.state, any(self.was[began:])]))
        if own and self.state is not None:
            self.set(before)
        elif transaction and self.state is not None:
            self.set(False)

    def attempt(self, node) -> None:
        began = len(self.was) - 1
        self.block(node.body)
        failed = any(self.was[began:])
        self.block(node.orelse)
        after = [self.state]
        for handler in node.handlers:
            self.set(failed)
            self.block(handler.body)
            after.append(self.state)
        ended = _either(after)
        if node.finalbody:
            self.set(any(self.was[began:]))
            self.block(node.finalbody)
            if ended is not None and not ended:
                # The way that went well: read again from what it left.
                self.set(ended)
                self.block(node.finalbody)
            ended = self.state if ended is not None else None
        self.set(ended)

    # --- expressions ---

    def is_session(self, node: ast.AST | None) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr in self.service.fields
        return isinstance(node, ast.Name) and node.id in self.sessions

    def gives_a_session(self, node: ast.AST) -> bool:
        return self.is_session(node) or (isinstance(node, ast.Name) and node.id in self.holders)

    def expression(self, node: ast.AST | None) -> None:
        if node is None or isinstance(node, FUNCTIONS):
            return
        if isinstance(node, ast.Await):
            self.awaited(node.value)
        elif isinstance(node, ast.Call):
            self.call(node, awaited=False)
        elif isinstance(node, ast.IfExp | ast.BoolOp):
            self.may_be_skipped(node)
        elif isinstance(node, ast.comprehension):
            (self.awaited if node.is_async else self.expression)(node.iter)
            for test in node.ifs:
                self.expression(test)
        elif isinstance(node, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp):
            before = self.state
            for _ in range(2):
                for child in reversed(list(ast.iter_child_nodes(node))):
                    self.expression(child)
            self.set(_either([before, self.state]))
        else:
            for child in ast.iter_child_nodes(node):
                self.expression(child)

    def may_be_skipped(self, node: ast.IfExp | ast.BoolOp) -> None:
        first, *rest = (
            [node.test, node.body, node.orelse] if isinstance(node, ast.IfExp) else node.values
        )
        self.expression(first)
        after = [self.state] if isinstance(node, ast.BoolOp) else []
        before = self.state
        for part in rest:
            self.set(before)
            self.expression(part)
            after.append(self.state)
        self.set(_either(after))

    def awaited(self, node: ast.AST) -> None:
        if isinstance(node, ast.Call):
            self.call(node, awaited=True)
        else:
            self.expression(node)
            self.wait(ast.unparse(node))

    def call(self, node: ast.Call, *, awaited: bool) -> None:
        name = _name(node)
        given = [*node.args, *(keyword.value for keyword in node.keywords)]
        given = [arg.value if isinstance(arg, ast.Starred) else arg for arg in given]
        on_session = isinstance(node.func, ast.Attribute) and self.is_session(node.func.value)
        self.expression(node.func)
        if name in RUNS_ITS_ARGUMENTS and any(isinstance(arg, ast.Call) for arg in given):
            for arg in given * 2:  # they run together: each may meet what another opened
                self.awaited(arg) if isinstance(arg, ast.Call) else self.expression(arg)
            return
        for arg in given:
            self.expression(arg)
        if on_session or any(self.gives_a_session(arg) for arg in given):
            if name in (SENDS_NOTHING if on_session else self.service.not_async) and not awaited:
                return
            self.set(True)
            if awaited and name in (ENDS_OF_A_SESSION if on_session else self.service.ends):
                self.set(False)
        elif awaited and name not in NOT_A_WAIT:
            self.wait(name or ast.unparse(node.func))

    def wait(self, what: str) -> None:
        if self.state:
            self.waits.append(what)


def _either(states: list[bool | None]) -> bool | None:
    known = [state for state in states if state is not None]
    return any(known) if known else None


def _app_sources() -> dict[str, str]:
    return {str(path.relative_to(APP)): path.read_text() for path in sorted(APP.rglob("*.py"))}


def test_no_function_of_the_service_waits_with_a_transaction_open():
    service = _Service(_app_sources())
    assert service.read() == []


def test_every_function_that_has_a_session_is_judged():
    """A scan that lost sight of the sessions would find nothing. Every parameter and
    `AsyncSessionLocal()` that the text names is in a function the scan judged."""
    sources = _app_sources()
    service = _Service(sources)
    service.read()
    texts = {"AsyncSession", "get_db", "AsyncSessionLocal"}
    for module, source in sources.items():
        if module == "database.py":
            continue
        for fn in ast.walk(ast.parse(source)):
            if isinstance(fn, ast.AsyncFunctionDef) and texts & {_name(n) for n in ast.walk(fn)}:
                assert fn.name in service.judged, (module, fn.name)
    assert {"suggest_identity", "author_recipe", "_run_turn", "expire_idle"} <= service.judged
    assert "db" in service.fields and "_Turn" in service.holders


def _waits(body: str, before: str = "", signature: str = "db: AsyncSession, ai") -> list[str]:
    lines = "\n    ".join(body.splitlines())
    source = f"{before}\nasync def judged({signature}):\n    {lines}\n"
    return [wait for _, fn, wait in _Service({"m.py": source}).read() if fn == "judged"]


READER = "async def read(db: AsyncSession):\n    return await db.scalar(q)\n"
ENDER = (
    "async def look(db: AsyncSession, x):\n    if x:\n        await db.rollback()\n"
    "        return None\n    await db.commit()\n    return 1\n"
)
HALF_ENDER = "async def look(db, x):\n    if x:\n        return None\n    await db.commit()\n"
HOLDER = (
    "class Turn:\n    db: AsyncSession\n    async def ask(self): ...\n"
    "async def begin(db) -> Turn:\n    await db.commit()\n    return Turn(db)\n"
)
END = "await end_read_transaction(db)\n"

BROKEN = {
    "a wait first thing": ("await ai.ask()", ""),
    "after a read": (f"{END}await db.execute(q)\nawait ai.ask()", ""),
    "after a function that reads": (f"{END}await read(db)\nawait ai.ask()", READER),
    "after one given it by name": (f"{END}await read(session=db)\nawait ai.ask()", READER),
    "under any name": (f"{END}await db.get(M, 1)\nawait whatever(1)", ""),
    "of a task": (f"{END}t = f()\nawait db.get(M, 1)\nawait t", ""),
    "in an argument": (f"{END}await db.get(M, 1)\nuse(await ai.ask())", ""),
    "in one branch": (f"if x:\n    {END}await ai.ask()", ""),
    "after a read in one branch": (f"{END}if x:\n    await db.get(M, 1)\nawait ai.ask()", ""),
    "after a read in a condition": (f"{END}if await db.scalar(q): pass\nawait ai.ask()", ""),
    "after a read that may be skipped": (f"{END}x = y and await db.scalar(q)\nawait z()", ""),
    "in the next round": (f"{END}for x in y:\n    await ai.ask()\n    await db.get(M, 1)", ""),
    "after a continue": (
        f"{END}while x:\n    await ai.ask()\n    if y:\n        await db.get(M, 1)\n"
        "        continue",
        "",
    ),
    "in an except": (
        f"{END}try:\n    await db.get(M, 1)\n    await db.commit()\nexcept E:\n    await ai.ask()",
        "",
    ),
    "after an except": (
        f"try:\n    {END}except E:\n    log()\nawait ai.ask()",
        "",
    ),
    "after what is suppressed": (f"with suppress(E):\n    {END}await ai.ask()", ""),
    "in a finally": (
        f"{END}try:\n    await db.get(M, 1)\n    await db.commit()\nfinally:\n    await f()",
        "",
    ),
    "of a stream": (f"{END}await db.get(M, 1)\nasync for x in ai.stream(): pass", ""),
    "of a client's request": (
        f"{END}await db.get(M, 1)\nasync with httpx.AsyncClient() as c:\n    await c.get(u)",
        "",
    ),
    "beside a read": (f"{END}await asyncio.gather(ai.ask(), db.get(M, 1))", ""),
    "in a bounded wait": (f"{END}await db.get(M, 1)\nawait asyncio.wait_for(ai.ask(), 5)", ""),
    "in a session of its own": (
        "async with AsyncSessionLocal() as mine:\n    await mine.get(M, 1)\n    await ai.ask()",
        "",
    ),
    "in a session of its own beside an open one": (
        "async with AsyncSessionLocal() as mine:\n    await ai.ask()",
        "",
    ),
    "after a savepoint": (
        f"{END}async with db.begin_nested():\n    await db.execute(q)\nawait ai.ask()",
        "",
    ),
    "after a commit that opens again": (
        "await db.commit()\nawait db.refresh(row)\nawait ai.ask()",
        "",
    ),
    "after one that ends it on one way only": ("await look(db, 1)\nawait ai.ask()", HALF_ENDER),
    "after one of two of that name": (
        "await look(db, 1)\nawait ai.ask()",
        ENDER + HALF_ENDER,
    ),
    "after an end that may be skipped": ("x and await db.commit()\nawait ai.ask()", ""),
    "after an end in a comprehension": ("[await db.commit() for x in y]\nawait ai.ask()", ""),
    "of a holder's session": ("await t.db.get(M, 1)\nawait ai.ask()", HOLDER),
    "after a holder is handed on": (
        "t = await begin(db)\nawait other(t)\nawait ai.ask()",
        HOLDER,
    ),
    "in a comprehension": (f"{END}await db.get(M, 1)\nx = [await f(y) for y in z]", ""),
}
HONEST = {
    "after an end": (f"await db.get(M, 1)\n{END}await ai.ask()", ""),
    "after a write's commit": ("db.add(row)\nawait db.commit()\nawait ai.ask()", ""),
    "after a rollback": ("await db.rollback()\nawait ai.ask()", ""),
    "after one that ends it on every way": ("await look(db, 1)\nawait ai.ask()", ENDER),
    "a read after the wait": (f"{END}await ai.ask()\nawait db.get(M, 1)", ""),
    "nothing but reads": ("await db.get(M, 1)\nreturn await db.scalar(q)", ""),
    "a way out after a read": (
        f"if not await db.scalar(q):\n    raise E\n{END}await ai.ask()",
        "",
    ),
    "a branch that returns open": (
        f"if x:\n    return await db.scalar(q)\n{END}await ai.ask()",
        "",
    ),
    "every round ends it": (
        f"for x in y:\n    await db.get(M, 1)\n    {END}    await ai.ask()",
        "",
    ),
    "an except that raises": (
        f"{END}try:\n    await db.get(M, 1)\n    await db.commit()\nexcept E:\n    raise\n"
        "await ai.ask()",
        "",
    ),
    "both branches end it": (
        f"if x:\n    await db.commit()\nelse:\n    {END}await ai.ask()",
        "",
    ),
    "a session of its own that is closed": (
        f"{END}async with AsyncSessionLocal() as mine:\n    await mine.get(M, 1)\nawait ai.ask()",
        "",
    ),
    "its own transaction": (
        f"{END}async with db.begin():\n    await db.execute(q)\nawait ai.ask()",
        "",
    ),
    "a session of its own beside one that has ended": (
        f"{END}async with AsyncSessionLocal() as mine:\n    await ai.ask()",
        "",
    ),
    "rows expired after the end": ("await db.commit()\ndb.expire_all()\nawait ai.ask()", ""),
    "a client and a deadline": (
        f"{END}async with asyncio.timeout(5), httpx.AsyncClient() as c:\n    await c.get(u)",
        "",
    ),
    "a holder made after the end": ("t = await begin(db)\nawait ai.ask(t.name)", HOLDER),
    "a function without a session": ("await ai.ask()", ""),
}


@pytest.mark.parametrize("case", BROKEN)
def test_the_scan_refuses_a_wait_that_may_be_in_a_transaction(case):
    body, before = BROKEN[case]
    signature = "db: AsyncSession, ai, t: Turn = None" if before == HOLDER else "db, ai"
    assert _waits(body, before, signature) != []


@pytest.mark.parametrize("case", HONEST)
def test_the_scan_accepts_a_wait_after_the_transaction_has_ended(case):
    body, before = HONEST[case]
    signature = "ai" if case == "a function without a session" else "db: AsyncSession, ai"
    assert _waits(body, before, signature) == []


@pytest.mark.parametrize(
    "signature",
    ["db", "session", "s: AsyncSession", "s: 'AsyncSession | None'", "s=Depends(get_db)"]
    + ["*, s: AsyncSession = Depends(get_db)", "t: Turn"],
)
def test_a_session_is_known_by_its_name_its_annotation_or_its_dependency(signature):
    assert _waits("await ask()", HOLDER, signature) == ["ask"]


def test_a_function_defined_inside_has_the_sessions_it_names():
    inner = "async def inner():\n    await db.get(M, 1)\n    await ask()\nreturn inner"
    source = f"async def outer(db):\n    {inner}".replace("\nreturn", "\n    return")
    source = source.replace("\n    await", "\n        await")
    assert _Service({"m.py": source}).read() == [("m.py", "inner", "ask")]


def test_a_function_given_no_session_starts_with_no_transaction():
    """As the service's start does: what it awaits before and after its own session."""
    own = "async with AsyncSessionLocal() as db:\n    await db.get(M, 1)\n"
    assert _waits(f"await ask()\n{own}await ask()", signature="app") == []
    assert _waits(f"await ask()\n{own}    await ask()", signature="app") == ["ask"]
    assert _waits(f"await ask()\n{own}", signature="app, db") == ["ask"]
