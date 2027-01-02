# Driver Developer Guide

This document defines the contract between user-authored driver packages and the HERD
execution service. Drivers are Python packages that the execution service calls at
specific events (a reservation's wiring, a configuration apply, a device health poll, a
manual run) to interact with infrastructure devices.

## Connection types and their driver contracts

Each device template in HERD references a driver package and declares a connection type.
The connection type determines which methods the execution service will call on the
driver.

| Connection type | Purpose | Required methods |
|---|---|---|
| Layer 1 Switch | Physical port cross-connect | login, logout, connect_ports, disconnect_ports, status |
| Layer 2 Switch | VLAN management | login, logout, create_vlan, add_to_vlan, remove_from_vlan, delete_vlan, status |
| Layer 3 Switch | Static route provisioning | login, logout, configure_route, remove_route, status |
| Management | DUT session management | login, logout, configure, backup, status |
| Hypervisor | Dynamic-resource service recipe (materialize/destroy an instance) | login, logout, create_instance, destroy_instance, status |

The execution service calls the three switch contracts (Layer 1, 2, and 3 Switch) to
apply and remove a reservation's wiring. It calls a Management driver for a configuration
apply, never because a reservation starts or ends. All four also answer health polls and
manual runs. The fifth, Hypervisor,
is the service-recipe contract for dynamic resources (ADR 0004, issue #32): it rides a
dynamic template's `driver_id` instead of a device's, and it is invoked by a dedicated
create/teardown flow rather than the L1/L2/L3 reservation lifecycle. See the dedicated
section below.

### Apply versus config versions: which contract runs configure (issues #839, #870)

A device-config APPLY (`POST /devices/{id}/config-versions/{vid}/apply`, `.../schedule`,
and the AI assistant's `schedule_config_apply` tool) only ever runs against a driver
whose connection type's contract includes `configure`. Looking at the table above, that
is Management alone today. Inventory judges this by the device's driver CONNECTION TYPE,
not by whether the driver class happens to define a `configure` method: a Layer 2 or
Layer 3 Switch driver that implements `configure` (as the `mock_l3` test driver does) is
still refused, with a structured 409 `driver_cannot_configure` detail naming the
connection type and driver.

This gate has two independent layers. Inventory's `_assert_driver_can_configure`
(`services/inventory/app/services/manage_guard.py`) checks it first, before any call reaches execution or a job
row is created. Execution carries its own copy of the same check (`_assert_action_permitted`
in `services/execution/app/services/execution_service.py`, issue #870): both
`POST /execute` and `POST /execute/internal` refuse a `configure` action against a
connection type outside `herd_common.device_config.CONFIGURE_CONNECTION_TYPES` with the
same 409 `driver_cannot_configure` shape, before any run row is created or the driver is
loaded. This matters because the AI commit path (`committer.py` in the ai-orchestrator,
applying proposal configs after a topology commit) posts `configure` straight to
`/execute` rather than going through inventory's apply endpoints, so execution's own
gate is what stops it; inventory's gate alone did not cover that path. The assistant's
`schedule_config_apply` tool goes through inventory's schedule endpoint and meets
inventory's gate first. Execution's gate also refuses ANY action, not only `configure`,
against a device with no resolvable driver (`driver_id` missing or null), with a
structured 409 `device_has_no_driver`, since there is nothing to load.

Creating, listing, reading, and restoring config VERSIONS is unaffected on every
connection type. On a Layer 2 or Layer 3 Switch, a config version is how VLAN and
routing intent is stored (ADR 0014); nothing ever applies it through this generic path,
because execution derives the actual VLAN/route provisioning from resolved topology
hops, not from a pushed config blob. Only the APPLY step is gated.

If a physical box needs both layer-specific provisioning (VLANs, routes) and a generic
config push (e.g. a full running-config change), pair two driver packages against the
same device family: one with the Layer 2 or Layer 3 Switch connection type for the
provisioning contract, and a separate one with the Management connection type for
`configure`. `drivers/frr_l3` (routes) and `drivers/frr_mgmt` (configure, via vtysh
commands) are the checked-in worked example of this pairing for the same underlying FRR
router.

---

## Package structure

Driver packages are uploaded as `.zip` or `.tar.gz` archives (max 10 MB). Extracted,
an archive may hold at most 10,000 entries and declare at most 100 MiB uncompressed in
total; the execution service checks both before it writes anything and refuses a package
past either as a permanent load failure (`driver load failed: PackageLimitError`;
issue #1115). A `.tar.gz` whose pax extended header or GNU long name is over 1 MiB is
refused the same way at its header block, before the header is read into memory
(issues #1179, #1279). That bound lives in `herd_common.bounded_tar` and applies at upload too: inventory refuses
such a `.tar.gz` with 422, and refuses a `driver_metadata.json` larger than 1 MiB
(declared or read) with 422 `driver_metadata.json is larger than 1048576 bytes; nothing
was stored`, storing nothing (issue #1180). Both services also read a `.tar.gz` under
the same fixed ceilings (issue #1649): at most 10,000 entries, at most 100 MiB
(104,857,600 bytes) of decompressed tar stream with every header and padding byte
counted (a backward seek counts every byte from the start of the stream to its
target), at most 1 MiB of pax extended headers and GNU long names in front of one
member, at most 4 KiB of pax global headers in the archive, no pax global header that
sets `size`, and no sparse members. Inventory refuses a package past one at upload
with 422 `Driver package has <the ceiling>; nothing was stored`; execution refuses it
at load as a permanent failure (`driver load failed: PackageLimitError`). Archives
made by `tar`, `git archive`, or Python's `tarfile` from a few files are far under all
of them; do not pass `-S`/`--sparse` to GNU tar; a sparse member is refused. When an
archive holds `driver_metadata.json` more than once, the last one counts, at upload
and at load; at upload only a regular file is read, so a link of that name reads as
no metadata there; at load execution reads the extracted file, so it reads a link's
target, and the two can disagree. The archive must contain the following at its root:

```
driver.py             # REQUIRED: must contain a class named Driver
driver_metadata.json  # OPTIONAL: capability declarations (see "Dry-run support" below)
_deps/                # OPTIONAL: vendored third-party packages (see "Dependencies" below)
requirements.txt      # OPTIONAL: installed only when the operator sets ALLOW_DRIVER_PIP_INSTALL=true
lib/                  # OPTIONAL: supporting Python modules, imported as lib.<module>
```

The execution service extracts the archive and checks `driver.py` by parsing it, never
by importing it (issue #1114): package code runs only inside the driver sandbox. The
check, shared with the generated-recipe validator, requires:

- a `driver.py` that parses. Any parse failure, including the parser running out of
  stack or memory on a very long or deeply nested expression, is a permanent load
  failure (`driver load failed: DriverPackageError`; issue #1178);
- a plain top-level `class Driver` statement. A `Driver` bound any other way (an
  assignment such as `Driver = make_driver()`, an import such as `from impl import
  Driver`, or a class statement nested in an `if`, `try`, or function) is refused with
  `driver.py must define Driver with a plain top-level class statement`;
- every method the connection type requires, provided by a binding that could be
  callable (issue #1179): in the class body a `def`, an `async def`, a nested class, an
  import, or an assignment whose value is not a literal (a lambda, a name, an
  attribute, a call); an assignment of such a value onto `Driver` at module level
  (`Driver.status = _status`); or a base class that is itself a top-level class
  statement in `driver.py` and provides it the same way (followed through its own
  bases). An annotation with no value (`status: object`) and an assignment of a literal
  (`status = None`, a string, a number, a container) do not provide a method. The class
  body and the module-level statements after the class run in order, so a later `del`
  or literal assignment there removes a method bound earlier;
- when a method could come from code the parser cannot read (a base class imported
  from another module, a class decorator, a metaclass, `setattr(Driver, ...)` anywhere
  in the file), the check does not refuse the package, and a missing method fails the
  first sandboxed call that needs it. A binding inside an `if`, `try`, `while`, `with`,
  or `match` block, a `for` or `with` target, and a `Driver.<name>` assignment inside a
  function count whether or not that code ever runs.

This differs from the import-based check it replaced in both directions. It refuses a
required method that exists only because it was assigned onto a base class
(`_Base.status = f`) or added by rebinding the class (`Driver = add(Driver)`). It
accepts a method assigned only inside a function that is never called or bound only
under a false condition, a class with a decorator, a class keyword, or a `setattr` call
whose methods are really missing, and a `driver.py` that parses but does not compile
(an assignment expression in a comprehension in a class body); each of those then
fails its first sandboxed call.

Because the load no longer imports `driver.py`, top-level code that raises (a missing
dependency, for example) fails the first sandboxed call rather than the load. For a
dynamic-resource recipe that call is `login`, so its `provision_requested` event is
retried like any failed login and dead-lettered at the fifth delivery, not on the first
as a package that fails the load is (issue #279). When `ALLOW_DRIVER_PIP_INSTALL` is
`true` (it is off by default), the service installs the dependencies `requirements.txt`
names before the first call. Each call loads `driver.py` in the sandbox and instantiates
the `Driver` class. The
package root is put on the child's `sys.path` by the runner after the resource limits are
applied (a vendored `_deps/` directory, when present, is added as the next entry); `lib/`
itself is never added as its own path entry, so its contents are importable only as the subpackage
`lib.<module>` (`import lib.foo` or `from lib import foo`), not as a top-level module.

---

## Dry-run support

Apply jobs and direct execute requests may set `dry_run=true`. When set, the driver
is expected to record the commands it WOULD have sent via the per-command transcript
helper but skip the actual wire I/O. The captured transcript is what a user reviews
before confirming a real apply through the AI assistant flow.

To opt in, ship `driver_metadata.json` at the package root:

```json
{
  "supports_dry_run": true,
  "version": "1.0",
  "vendor": "ExampleVendor",
  "notes": "All mutating methods honor context['dry_run']."
}
```

Drivers without this file (or with `supports_dry_run: false`) cannot be scheduled
in dry-run mode: the inventory schedule endpoint rejects the request with HTTP 422,
and the execution sandbox refuses to spawn the subprocess as a second-line defense.

The file carries every capability declaration a driver makes. All of them are
opt-in and closed by default: a missing file, unreadable JSON, or a silent field
means the driver declares nothing. A file over 1 MiB is not read as nothing: the upload
refuses it with 422 (see the package limits above).

| Field | Type | Default | Meaning |
|---|---|---|---|
| `supports_dry_run` | bool | false | Every mutating method honors `context["dry_run"]` and records its commands without touching the wire. |
| `supports_vrf` | bool | false | Layer 3 only (ADR 0014 addendum X-G, issue #755): `configure_route` and `remove_route` accept a `virtual_router` keyword. Execution passes that keyword ONLY to a declaring driver, because every Layer 3 signature in this repo ends in `**_` and a non-declaring driver would swallow it in silence, install the route in the default table, and report success. A switch whose driver does not declare it has its VRF-naming routes refused with `l3_vrf_unsupported` and no driver call at all. |

Inventory parses both on upload and stores them on the driver package, so neither
is re-read from the archive at drive time.

In your `Driver` class, read the flag from the context dict and gate every mutating
method on it (`context.get("dry_run", False)`):

```python
from driver_transcript import record_command


class Driver:
    def __init__(self, context):
        self.context = context
        self.dry_run = bool(context.get("dry_run", False))

    def configure(self, **cfg):
        for key, value in cfg.items():
            command = f"set {key} {value}"
            if self.dry_run:
                record_command(command, response="(simulated)", exit_status="simulated")
            else:
                response = self._transport.send(command)
                record_command(command, response=response)
        return {"success": True, "simulated": self.dry_run}
```

The `supports_dry_run` claim is binding: a driver that advertises support but still
hits the wire on a dry-run request will silently push configuration changes that a
user thought they were only simulating. Treat the flag with the same care as any
other safety contract. Failing to record commands when dry-run is requested is also
a problem, because the user-facing confirmation modal will appear empty and a real
apply may follow against unverified intent.

---

## One process and one instance per action

The execution service runs each action (`login`, `add_to_vlan`, `logout`, and every other
call, each attempt of a retried one included) in a process of its own. That process loads
`driver.py`, makes one `Driver(context)`, calls the one method, and ends. So nothing kept
on the instance, on the class, or in a module survives to the next call: not a session,
not a cached read, not a list of what an earlier call did.

- Open the session inside the call that uses it. It ends with that call: close it before
  you return, or it is cut when the process ends. The checked-in SSH drivers do this
  through one helper that connects when the instance has no connection yet.
- `login` proves that the device answers and accepts the credentials. The session it opens
  is not there for the calls that follow.
- `logout` finds no session to close, since its instance is new, and must still succeed.

The tables below give the order of the calls. Where they show several calls between one
`login()` and one `logout()`, those are separate actions in separate processes.

When HERD wires a reservation, an action that fails is tried again at once, three
attempts in all, 0.2 and then 0.4 seconds apart, `login` and `logout` included; a later
retry of the wiring starts over with `login`. So every method must be safe to repeat
after an attempt that failed, timed out, or landed without HERD learning of it. When
`login` fails all three times, none of the calls that were to follow it is made, `logout`
included. A health poll, a configuration apply, a manual run, and a recipe step make one
attempt.

---

## A driver must report a device rejection as a failure

Every driver method that mutates the device (`configure`, `configure_route`,
`remove_route`, `create_vlan`, `add_to_vlan`, `remove_from_vlan`, `delete_vlan`,
`backup`, and any connection-type-specific equivalent) MUST return
`{"success": False}` when the device rejected the operation. This is binding,
not a style preference: the execution service keys driver-call success on the
returned PAYLOAD, never on transport health, via the `driver_result_failed`
helper in `services/execution/app/services/execution_service.py` (a present
`success` key that is falsy means failure; an absent key stays success, see
the "Return values" section for each connection type). The one deliberate
exception is the Hypervisor recipe pair `create_instance`/`destroy_instance`,
judged by `recipe_reported_success` in
`services/execution/app/services/recipe_result.py`: those require a POSITIVE
`{"success": True}`, so a missing key is a failure there, because a dynamic
instance that cannot be proven created must not be recorded in the ledger as
if it were. A driver that returns
`{"success": True}` after the device rejected the command makes HERD record
the operation as applied, in its wiring ledger or whatever state the call was
provisioning, even though nothing actually changed on the device. The ledger
then silently diverges from reality with nothing downstream told to
reconcile it: a silent provisioning failure, the exact failure mode issue
#771 is named for.

**Do not raise for an ordinary device rejection.** A rejection is not an
exceptional condition from the driver's point of view, it is exactly the
outcome `{"success": False}` exists to report, and it is what the execution
service's failure handling reads. Reserve raising (`DriverError`, or letting
a transport exception propagate) for things a caller cannot recover from by
retrying the same call against the same device state, such as missing
connection parameters (`HERD_ip`/`HERD_login` absent) or a broken transport. The run and
the log name only the class of what you raise (CFG-SBX-13), so give each such failure a
class whose name says what is wrong (`MissingLoginParameters`).

**Surface the offending device text, and surface the right slice of it.** The
value you put in `error` is what HERD stores in a wiring assignment's
`last_error` column and shows an operator, so it should be the offending LINE
the device printed (e.g. `% Unknown command: ip route 999.999.999.0/24
172.17.0.1`), not the whole session transcript. If you also have the fuller
output, include it alongside under a separate key such as `output`, not in
place of the single-line `error`. Both reference drivers below do exactly
this.

**Error detection is best-effort; say so, do not paper over it.** A device
can reject an operation silently, with no error text to detect at all.
Verified live against the checked-in NOS test lab (`docs/NOS_LAB.md`): a
syntactically invalid next hop (`ip route 203.0.113.8/30 999.1.1.1` against
the FRR node) produces NO output at all and installs nothing, yet there is no
line to scan for. So a driver's `{"success": True}` means "the device did not
report a failure", never "the configuration is confirmed present". Document
this limitation in your own driver's docstring rather than implying a
stronger guarantee than you can deliver.

**Do not self-verify.** A driver must NOT try to close the gap above by
reading the device back through its own connection and reporting on that: a
driver verifying its own work through its own read path only proves internal
consistency, that the session agrees with itself, not that the device is
actually in the state the caller wanted. Independent verification is what the
live suites under `tests/nos_lab/` exist to do: a separate `docker exec` or a
fresh connection outside the driver, never the driver's own session.

Two reads are allowed, and neither is self-verification. A Layer 2 driver may
read which VLANs a port is in, and how (its access VLAN, its mode, its native
VLAN), BEFORE `remove_from_vlan` changes anything, to leave the port's other
VLANs alone ("A removal touches only the VLAN it names", issue #2202). And it
may read the switch BEFORE `create_vlan` changes anything, to answer `created`
(whether the VLAN was already there, issue #1769). Each read reports the state
the call found, not the call's own result; reading back after the change to
confirm it is still the self-verification this rule forbids. A driver whose
device answers the change itself differently for "created" and "already there"
needs no read for `created`. When that read fails or is ambiguous, leave
`created` out: HERD then never deletes the VLAN.

**Judge success by desired end state, not by whether the device complained.**
Re-applying an already-configured route, re-creating an already-defined VLAN,
or removing something already absent should all report `{"success": True}`
when the operation's goal already holds, even if the device's own response to
that one command reads like a rejection. HERD relies on this: NATS event
redelivery and the retry channels re-drive calls whose effect may already be
in place, and a driver that reported failure for such a no-op would make
those channels retry forever against a route or VLAN that already matches
intent.

**Which complaints are benign is vendor-specific: work it out, do not
inherit it.** Whether a device complains about a no-op at all differs by
vendor: some stay silent, some emit a warning, and the exact wording is never
the same across devices or even across commands on the same device. This
means classifying a device's complaints into benign and genuine is a
per-driver, per-device responsibility that cannot be copied from another
driver's benign list or guessed at, only verified against the device you are
actually writing for. See the worked example below for what that looks like
for one concrete device and command; it is an example of the rule, not a
reusable rule of its own.

**Classify ALL of a device's complaints before deciding, never stop at the
first.** A method whose single call can emit multiple lines of device
output, whether because it batches several commands per call or because one
command's own response spans several lines, must scan every line and
partition all of them into benign and genuine, then report failure if ANY
genuine complaint is present (surfacing the first genuine one, not the first
complaint of any kind, as `error`). Stopping at the first line is a real bug,
not an acceptable simplification: a benign warning that happens to come
first would otherwise hide a genuine failure that arrives after it in the
same response.

**None of this proves the configuration is present.** A `{"success": True}`
reached this way still only means "the device reported nothing genuinely
wrong", the same best-effort limitation stated above; only an independent
read confirms the end state actually holds.

FRR's response to removing an already-absent route, `% Refusing to remove a
non-existent route`, is the worked EXAMPLE of this rule, not the rule itself:
`drivers/frr_l3/driver.py`'s single-line `remove_route` and
`drivers/frr_mgmt/driver.py`'s multi-command `configure` both treat this
exact line as benign, for the same reason (the route is already gone, which
is the desired end state), each verified independently against the live NOS
test lab. Both drivers scan and classify EVERY line of the response rather
than stopping at the first, `frr_mgmt` because it batches many commands per
call and `frr_l3` because even a single command's response can span several
lines (issue #779); neither one gets to assume its response is one line long.

Anchor a benign marker at the START of the rendered line, never as a
substring of it. FRR quotes the offending command back inside its own
rejection, so the config line `ip route Refusing to remove a non-existent
route` comes back as `% Unknown command: ip route Refusing to remove a
non-existent route` (verified live 2026-09-12). An unanchored `marker in
line` test called that genuine rejection benign and reported success, with
nothing upstream filtering the phrase out, which is issue #779's first item.

Two reference implementations exist and should be read before writing a new
driver against real gear: `drivers/frr_l3/driver.py`
(`_find_error_lines`/`_classify_error_lines`, used by
`configure_route`/`remove_route`) and `drivers/srl_l2/driver.py`
(`_rejection_error`, used by `_apply`); `drivers/frr_mgmt/driver.py`
(the same two helper names plus `_save_failure_line`, used by
`configure`/`backup`) is a third, and the one issue #771 fixed: it originally
shipped without any output inspection at all and always reported success
regardless of what the device did.

**A write that has to be persisted is not done until the persist step is
classified too.** `frr_mgmt`'s `configure()` ends with a `write memory`, and
vtysh reports a FAILED save with no `%` line at all and exit status 0
(verified live: `Building Configuration...` followed by `Can't open
configuration file /etc/frr/zebra.conf.XXXXXX.` per daemon), so the rejection
scan above cannot see it. It therefore requires POSITIVE evidence of a save,
a `configuration saved to ...` line, and reports `{"success": False}` with
the offending save line otherwise. If your device has a save step, classify
its output the same way rather than assuming silence means success.

---

## The `status` contract (every connection type)

Every driver, whatever its connection type, Management included, answers `status()`
with a dict that carries a top-level `reachable` key: `True` when the device answered
the check, `False` when it did not. Add any diagnostic keys you need (`error`,
`version`, `simulated`). A Management driver may also carry its usual `success`,
`output`, and `error` keys beside `reachable`. Return `{"reachable": False, ...}` when
the check fails rather than raising; `reachable` should be a real `bool`.

```python
def status(self) -> dict:
    try:
        version = self._show_version()
    except Exception as e:
        return {"reachable": False, "error": type(e).__name__}
    return {"reachable": "MyOS" in version, "version": version}
```

What the execution service does with the answer:

- The run. A `status` answer with no `success` key is bare data to the run-level rule
  (see "A driver must report a device rejection as a failure" above), so the run is
  `SUCCESS` whenever the driver answered without raising, whatever `reachable` says. A
  present falsy `success` key, or a raise, fails the run as it does for any method. A
  manual `status` run through `POST /api/execution/execute` reports the run as it is:
  `SUCCESS`, with your `{"reachable": false, ...}` as its output. The internal device
  check (`POST /device-check`, which runs `login`, `status`, and `logout` on demand for a
  caller holding the internal token; no HERD service or page calls it today)
  reads your answer the way the health poll below does and answers `status` `FAILED`
  with the error `device reported unreachable`, while its `status` run stays `SUCCESS`.
- The health poll. The scheduled health poll (`login`, `status`, `logout`, which sets the
  device's health badge) reads the stored answer after a `SUCCESS` run. When the answer
  is a dict whose `reachable` key is present and falsy (`False`, `0`, an empty string,
  `None`, an empty list or dict), the device is marked `DEGRADED` and the poll counts as
  failed, so the failure backoff and the health notification behave as for any failed
  `status`. The poller reads `reachable` in one more place: inside a dict under the key
  `output`, so a Management driver that answers
  `{"success": True, "output": {"reachable": False}}` is judged the same way. An answer
  with neither key, or one that is not a dict, is judged by the run alone: `HEALTHY`
  when the run is `SUCCESS`. A string such as `"false"` is not falsy, so it reads as
  reachable.

What happens to text your driver prints: the sandbox points the driver child's stdout at
its stderr before your driver loads, so a `print`, a logging handler bound to
`sys.stdout`, a library that prints, a thread, or a process your driver starts all write
to stderr, and the value your method returns reaches the service exactly (CFG-SBX-6,
CFG-SBX-7). That stderr is never stored on a run, and the service log holds its length, not
its text (CFG-SBX-13); the one place it is shown is a package
validation report, after the error of a step that failed without raising (CFG-VAL-8).
Anything a user should see goes in your return value or through `record_command`. A
driver that ends its own process with status 0 (`sys.exit(0)`, `os._exit(0)`) before its
method returns has no answer, and the run fails with
`driver process exited 0 without an answer`.

How the service stores what your driver produces (CFG-EXEC-15): the `error` you return
with a falsy `success`, and each value of a `record_command` row, are stored as text: a
string as it is, any other value as its JSON text (`{"code": 7}`), and a NUL character
or a lone surrogate as its six-character JSON escape (`\u0000`, `\ud800`); a missing or
falsy `error` is stored as `driver reported failure`, and an `exit_status` longer than
20 characters is cut after the last whole character or escape that fits in 20. `duration_ms` is stored as a whole number of milliseconds within a 32-bit
signed integer (a float is rounded); any other value is stored as empty. A transcript
line that is not one JSON object is skipped, and a row the database still refuses is
the only row lost (CFG-EXEC-12). Return `error` as a string and pass `record_command`
strings and an integer `duration_ms` to have them stored exactly.

When your method returns or raises, the child winds down and then ends at once
(CFG-SBX-6). It does not wait for a thread you started yourself: one still running when
your method returns or raises is cut off where it is, so its `record_command` rows, file
writes, and device commands never happen. Join your threads, and shut down your
executors (a `with` block does it), before you return. An executor you leave open is shut down for you: its queued
tasks still run to the end, and its workers, threads or processes, are joined, so a task
that never finishes holds the run until its timeout. Then your `atexit` handlers run once
(and so your `weakref.finalize` and `TemporaryDirectory` cleanups), then one garbage
collection, which frees your driver module's own objects and runs their cleanups (a
module-level `NamedTemporaryFile` is removed, a `__del__` runs). An object held by a
module you import (a helper module of your package, a library) or by a thread still
running is not freed, so a cleanup that runs only in its `__del__` never runs. Text C
code left in its own stdio buffer is lost. A handler, executor task, or `__del__` that
never returns holds the run until its timeout, and one that ends the process itself
decides the run's status.

---

## Golden-transcript regression tests

A small mock-Cisco-IOS fixture driver lives at
`services/execution/tests/fixtures/drivers/mock_ios/`. It implements the L2
Switch contract against an in-process recorder rather than a real socket, so
its `record_command` output captures realistic CLI strings without needing
hardware. Each `(driver, action, kwargs, dry_run)` tuple is pinned in a JSON
fixture under `services/execution/tests/golden_transcripts/`, and the
parametrized `test_golden_transcripts.py` suite asserts the captured
transcript matches its fixture exactly.

If the mock driver's CLI translation drifts, the suite fails with a diff
naming the regenerator command. If the change is intentional (e.g. you
updated the driver to emit a new syntax for some reason), regenerate:

```bash
cd services/execution
uv run python tests/regenerate_golden_transcripts.py
```

The script overwrites the JSON fixtures in place; review the diff in your
VCS before committing. Running blindly will mask real regressions.

Adding a new case is one entry in the `CASES` list at the top of
`regenerate_golden_transcripts.py`; the fixture filename derives from the
`id` field. Add a new fixture driver under `tests/fixtures/drivers/` if you
need to cover a different vendor or connection type.

This is the "tested without hardware" story for iter 3: golden fixtures
prove driver CLI output is stable, not that it works against a real device.
A driver that ships with green goldens AND green real-hardware acceptance
testing (done separately, outside this suite) is fully covered.

Between golden fixtures and real hardware sits `docs/NOS_LAB.md`: a
checked-in, license-free lab of two real network operating systems (Nokia
SR Linux, FRRouting) that a driver can be run against over real SSH, with
no mock in the loop and no external lab host. It is opt-in (`make nos-up`)
and not part of any default test run.

---

## Layer 1 Switch driver contract

Layer 1 switches make physical (electrical or optical) connections between two ports
within their chassis. The execution service calls L1 drivers when a reservation becomes
active, when its wiring is changed while it is active, and when it ends, connecting or
disconnecting the switch ports that link DUT devices.

### Class definition

```python
class Driver:
    """Layer 1 Switch driver.

    The execution service makes one instance of this class per action, in a
    process of its own, and passes all device parameters and execution metadata
    in the context dict. See "One process and one instance per action" above.
    """

    def __init__(self, context: dict):
        """Store context for use in subsequent method calls.

        Args:
            context: flat dict containing all HERD-injected parameters
                     (prefixed with HERD_) and any user-defined variables.
                     See "Context reference" below for the full key list.
        """
        self.context = context

    def login(self) -> dict:
        """Establish a session with the switch.

        Called before connect_ports, disconnect_ports, or status, which each run
        in a process of their own and open their own session. Use the
        HERD_ip_address, HERD_username, HERD_password (or whichever fields
        were defined in the device template) to authenticate.

        Returns:
            dict with at minimum {"success": bool}. On failure, put the
            device's own complaint in "error": that key alone becomes the
            error HERD stores on the run, and on the wiring row after
            "driver login failed: ".
        """
        ...

    def logout(self) -> dict:
        """Tear down the session with the switch.

        Called last, after every connect_ports, disconnect_ports, or status call,
        on a new instance: there is no session left to close, and it must succeed.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def connect_ports(self, port_a: str, port_b: str) -> dict:
        """Make a physical connection between two ports on the switch.

        On a port that is already in another connection it replaces that connection,
        or fails; it never adds a second one.

        Args:
            port_a: name of the first switch port (e.g. "1/1/1")
            port_b: name of the second switch port (e.g. "1/1/2")

        Returns:
            dict with at minimum {"success": bool}. On failure, put the
            device's own complaint in "error": that key alone becomes the
            error HERD stores on the run and on the wiring row.
        """
        ...

    def disconnect_ports(self, port_a: str, port_b: str) -> dict:
        """Remove a physical connection between two ports on the switch.

        Args:
            port_a: name of the first switch port (e.g. "1/1/1")
            port_b: name of the second switch port (e.g. "1/1/2")

        Returns:
            dict with at minimum {"success": bool}. On failure, put the
            device's own complaint in "error": that key alone becomes the
            error HERD stores on the run and on the wiring row.
        """
        ...

    def status(self) -> dict:
        """Health check: verify the switch is reachable and operational.

        Called by the scheduled health poll of a device that has a poll
        interval, and by an admin's manual run. No ports are involved.

        Returns:
            dict with at minimum {"reachable": bool}. Include additional
            diagnostic info as needed (firmware version, uptime, etc.).
        """
        ...
```

### When methods are called

| Event | Sequence |
|---|---|
| Wiring applied (activation, a saved wiring change of an active reservation, a retry) | login(), disconnect_ports(a, b) for each pair that left the wiring, connect_ports(a, b) for each pair of the wiring that is not connected yet, one whose earlier connect_ports failed included until its attempts reach `WIRING_RETRY_MAX_ATTEMPTS` (10 by default; from then on only a manual retry drives it), logout(); at activation there are only connects |
| Reservation cancelled, completed, or failed | login(), disconnect_ports(a, b) for each pair whose connect_ports succeeded, and for each pair whose connect_ports failed with a retryable reason (a call that timed out may still have landed, issue #1501), logout(); a switch with neither is not contacted. A disconnect_ports of a pair that is not connected must succeed |
| Scheduled health poll of a device that has a poll interval (its own or its template's) | login(), status(), logout(); a failed login() ends the poll |

When multiple port pairs go through the same L1 switch in a single reservation, the
execution service groups them: one login() call, every disconnect_ports call, every
connect_ports call, then one logout() call. Each is an action of its own, so they share
no session (see "One process and one instance per action" above).

HERD takes a port of a Layer 1 switch to carry one cross-connect, and a successful
connect_ports to have replaced whatever its two ports were connected to. So a pair gets no
disconnect_ports call while another reservation holds a connection it has made since on
one of the pair's ports on that switch: HERD records the pair as released. When that
later connection has already been released by the time the pair's own release is due,
the disconnect_ports call is made.

### Port identity

The port_a and port_b arguments are the L1 switch's own port names (as defined in the
HERD inventory), not the DUT port names. The cabling topology in HERD maps DUT ports to
switch ports; the execution service resolves this mapping and passes only the switch-side
port names to the driver.

---

## Context reference

The execution service builds a flat `dict` and passes it to `Driver.__init__()`. All
HERD-injected keys are prefixed with `HERD_` to distinguish them from user-defined
variables in the driver code.

### Device field data

Every value stored on the device is included, its field's key prefixed with `HERD_`. A
field left without a value on the device may have no key at all, so read an optional one
with `context.get`. For example, if the device template defines fields `ip_address`,
`username`, and `password`, the context will contain:

```python
{
    "HERD_ip_address": "10.0.1.50",
    "HERD_username": "admin",
    "HERD_password": "secretpass123",
    ...
}
```

Field values match the types defined in the template: strings for string/password/dropdown
fields, numbers for number fields, booleans for boolean fields.

### Execution metadata

These keys are always present in the context of a call on a device, regardless of its
template (a recipe's create and destroy calls get the keys listed under "Hypervisor
driver contract" instead):

| Key | Type | Description |
|---|---|---|
| HERD_device_id | str (UUID) | The infrastructure device being driven |
| HERD_device_name | str | Name of the infrastructure device |
| HERD_connection_type | str | "Layer 1 Switch", "Layer 2 Switch", "Layer 3 Switch", or "Management"; "Hypervisor" for a call on an instance a recipe created |
| HERD_reservation_id | str (UUID) or None | The reservation that triggered execution; None for status checks |
| HERD_user_id | str (UUID) | The user who started a manual run or a configuration apply; the all-zero UUID for wiring and for the scheduled health poll, which no user starts |

These keys are written after the template fields. The child's environment carries
every context key upper-cased, except an entry whose key matches, in any case, the key of
a password-typed field or of a secret (so `HERD_password`, `HERD_Password`, and
`HERD_PASSWORD` are all kept out when any of them is a password field's), an entry whose
key a device template does not define as a field, and, when the stored template does not
name its fields, every field entry (see "Credentials in returned field_data" below). The
context itself holds every one of these values, so read a field from the context, never
from the environment. The environment also carries the sandbox's own
`HERD_TRANSCRIPT_PATH` and `HERD_SANDBOX_RLIMITS`, which it sets after the context's. The password exclusion matches a field's entry in any case and never removes
a value the context builder wrote: the builder reports the keys it wrote on that call,
and those entries are always carried, after every other entry, so a variable they share
with a field holds the builder's value. A run's stored input masks the same entries.
Inventory therefore refuses a device or dynamic template that adds a
field keyed, in any case, `device_id`, `device_name`, `connection_type`,
`reservation_id`, `user_id`, `hypervisor_endpoint`, `hypervisor_type`, `request_id`,
`transcript_path`, or `sandbox_rlimits` (and, on a dynamic template, any key starting
`secret_`), with 422 `Field keys reserved for driver context: <keys>` (INV-TPL-5). The
list is the same for both template types, although some names are written only into a
device's context and others only into a recipe's (see the Hypervisor contract's context
reference below).

A template stored with such a field before that rule keeps it. What the driver then
receives, where "the builder" is the code that wrote this context (`build_context` for a
device, `_build_recipe_context` for a recipe):

- a field spelled exactly like a key the builder writes into the context (`device_id` on
  a device; in a recipe's context `request_id`, or `secret_<key>` when the hypervisor's
  secret holds that key): the context holds the builder's value, never the field's;
- any other spelling (`Device_Id`, `DEVICE_ID`), the name of a variable the sandbox sets,
  a name this builder does not write (`request_id` on a device), or `secret_<key>` with no
  such secret key: the field's value reaches the context file under the field's own
  spelling;
- the child's environment variable of one of the ten names above that the builder writes,
  or of a sandbox variable, holds the builder's or the sandbox's value whatever the
  field's spelling, and a password-typed field never removes it: only the field's own
  entry is kept out of the environment. A name the builder does not write collides with
  nothing, so its variable holds the field's value (or is absent, for a password-typed
  field). A `secret_<key>` entry is never in the environment, and neither is a field
  spelled otherwise (`SECRET_TOKEN`), whose key matches the secret entry's in another
  case; both are masked in the stored input, and the driver finds both in its context.

### Field keys that differ only in case

The child's environment names each context entry upper-cased, so two keys that differ
only in case (`ip` and `IP`) would be one variable, `HERD_IP`. Inventory therefore
refuses a device or dynamic template that adds such a pair, in one section or in two,
with 422 `Field keys that differ only in case: <keys>` (INV-TPL-32). For every template
saved under that rule, each field has a variable of its own (unless it is withheld as
password-typed), and the context file carries every field under its own spelling.

Two such keys can still meet in one driver call; the context file always holds both,
each under its own spelling, and the environment holds:

- a template stored with such a pair before the rule (the inventory service logs it at
  startup): `HERD_IP` holds the value of the key that comes later in the context. For
  a device that is the key order of its stored `field_data`, not the template's
  order; for a recipe's context it is the
  template's section and field order, since the defaults stand in for `field_data`.
  When either field of the pair is password-typed, both are withheld and there is no
  variable;
- a dynamic instance whose recipe returned a key that differs only in case from a field
  of its template (a returned key is not a template field, so inventory does not refuse
  it): the same rule over the instance's stored `field_data`, which is the recipe's
  returned `field_data` in its own order followed by the template's defaults for the
  fields it left out;
- a device whose stored `field_data` holds a key its device template does not define
  (a field renamed or re-cased after the value was written) beside a field the
  template does define: the variable holds the field's value, whichever came first,
  since the undefined key is withheld by its own key (see "Credentials in returned
  field_data").

A driver that must tell such values apart reads them from its context, never from the
environment.

### Variable naming

- The `HERD_` prefix is reserved. Do not create variables starting with `HERD_` in your
  driver code; they may collide with system-injected values.
- You are free to define any other variables in your driver code without restrictions.

---

## Security

### Password handling

Device template fields of type "password" (e.g. switch credentials) are passed to the
driver in cleartext so the driver can authenticate with the device. These values are:

- Passed to the subprocess via a temporary file on disk (not command-line arguments),
  unlinked in a `finally` block after the subprocess returns (so the file exists for the
  full duration of the driver run, not just until the driver's first read)
- Redacted as `***REDACTED***` in all execution logs and stored execution run records
- Not in any run an API answers, as long as the driver returns one only where this guide
  says, and never puts one in an `error` or passes one to `record_command`. A Hypervisor
  recipe returns a credential it made in `field_data`, under a key its dynamic template
  declares as a `password` field, and the run holds `***REDACTED***` for it (see
  "Credentials in returned field_data"); no other driver returns one. The device itself
  is another matter: inventory answers an admin the stored value and masks it for every
  other account, which gets none of the device's field values when the template does not
  name its fields

A method's keyword arguments (for `configure`, the configuration itself) reach the child
the same way, through a second temporary file whose path is the only thing on the
command line. The execution run stores them masked: a value under a credential-named key
and the rest of a command line after a keyword such as `password`, `secret`,
`community`, `key`, or `md5` read `[redacted]`. A retry of such a run reads the full
configuration back from the config version it came from.

### Execution sandbox

Driver code runs in a separate subprocess with these limits enforced:

- Timeout for each call: 10 seconds for `status` (`STATUS_CHECK_TIMEOUT_SECONDS`), 300
  seconds for a recipe's create and destroy steps, their `login` and `logout` included
  (`RECIPE_TIMEOUT_SECONDS`), and 30 seconds for every other method, `login` and `logout`
  included (`EXECUTION_TIMEOUT_SECONDS`).
- POSIX resource limits applied to the child via `setrlimit`, each individually
  configurable, with 0 meaning that limit is left unlimited:
  - Address space (`RLIMIT_AS`): 256 MB default (`DRIVER_RLIMIT_AS_BYTES`). This bounds
    virtual address space, so a library-heavy driver (numpy, pandas, BLAS) may need it
    raised or set to 0.
  - CPU time (`RLIMIT_CPU`): 60 seconds default (`DRIVER_RLIMIT_CPU_SECONDS`).
  - Open files (`RLIMIT_NOFILE`): 256 default (`DRIVER_RLIMIT_NOFILE`).
  - Processes (`RLIMIT_NPROC`): off by default (`DRIVER_RLIMIT_NPROC`, 0). The kernel
    counts it per user id across the whole host (every process and thread of the
    service's uid, in every container and host login that shares it), not for this
    child alone, so a set value fails threaded drivers (netmiko, paramiko) whenever
    other load on the host reaches it. Set it only where the next item does not
    apply, under a uid of the service's own.
- A process limit on the execution container: at most 1024 processes and threads in
  the whole container, the service and every driver child together
  (`EXECUTION_PIDS_LIMIT`, compose `pids_limit`). The kernel counts it for that
  container alone, so it stops a driver that starts processes or threads without
  bound and is blind to load elsewhere on the host. When the call ends, every process
  the driver started that stayed in its process group is killed, and the container's
  init (compose `init: true`) reaps it, which gives its slot back. While a runaway
  driver holds the container at the limit, the service cannot start threads or
  processes either, until the call ends (its timeout at the latest, 300 seconds for a
  recipe step). A driver call that reaches the sandbox then fails with `driver not
  started: the execution service could not start a thread or process
  (EXECUTION_PIDS_LIMIT)`: a call from the event consumer or the health poller, and an
  API call whose authentication finds an idle worker thread. An authenticated API request that needs
  a new worker thread fails instead (a 500): no run is recorded and that text never
  appears. `/health` keeps answering inside the container. A process the driver moves
  to a session of its own is not killed and holds its slot until the execution
  container restarts.
- A driver that raises because a limit refused it a thread or a process is recorded
  failed with `driver could not start a thread or process: a limit refused it
  (EXECUTION_PIDS_LIMIT, DRIVER_RLIMIT_NPROC, DRIVER_RLIMIT_AS_BYTES)` rather than its
  exception class, also when the driver raised another error while handling that one.
  A driver that catches the error and returns, exits, or raises without chaining it
  is recorded by its own outcome.
- Device credentials are passed to the driver via a temporary file only; password-typed
  template fields are not copied into the child's environment variables.
- No package file runs before the resource limits apply. The child is started in Python's
  isolated mode (`python -I -B`), so the package directory is not on `sys.path` while
  the interpreter starts: a `sitecustomize.py` in the package is never imported, and no
  `PYTHON*` environment variable reaches the child. The runner applies the limits, then
  puts the package directory and `_deps/` on `sys.path`, after its own directory and
  ahead of the standard library. A package module named like a standard library module
  the runner has already imported (for example `json.py`) is never imported, by the
  runner or by the driver; one named like any other standard library module still
  shadows it for the driver, under the limits. A package `sitecustomize.py` is never run
  at interpreter start, and a `driver_transcript.py` or `_rlimits.py` in a package is
  never loaded, because the runner's directory comes first. A Python subprocess the
  driver starts itself gets no `PYTHONPATH`, so a driver must pass the package and
  `_deps/` paths to it explicitly.

A driver that exceeds the wall-clock timeout is recorded with status `TIMEOUT` (not
`FAILED`) and the error `Execution timed out after <N>s`; a `TIMEOUT` run can be retried
like a `FAILED` one.
The child runs in a process group of its own, and when the call ends, for any reason,
the whole group is killed: a helper process the driver started (an `ssh` client, an
`expect` script, a vendor CLI) does not outlive the call, even after a successful one.
A helper that puts itself in a new session or process group (as a process that
daemonizes itself does) is not killed; a driver must stop such a helper itself. If such a
helper still holds the driver's stdout or stderr open when the driver exits, the call
waits for it and ends with `Execution timed out after <N>s`, even after a successful
driver method.
A driver killed by a resource limit (for example out-of-memory or CPU exhaustion) is
recorded as failed with the terminating signal.

What the sandbox does NOT provide: there is no Linux namespace, seccomp, filesystem, or
network isolation, and the child runs as the same user as the execution service. A driver
can therefore open network connections and read files the service user can read. Driver
upload is restricted to admins for this reason; treat driver packages as trusted code.
The resource limits need Python's `resource` module, so they are not applied on Windows;
a limit the operating system refuses to set is skipped, and the driver runs without it.

### Dependencies

The execution image ships `netmiko` (which pulls `paramiko`), so SSH-based drivers
can `import netmiko` / `import paramiko` directly without vendoring or a runtime
`pip install`. netmiko gives network-CLI drivers config-mode handling, prompt
detection, and per-vendor platforms; a Management or L2/L3 driver that SSHes into a
device should use it rather than shipping its own SSH client.

For anything else, vendor your driver's third-party dependencies into a `_deps/`
directory inside the package; the execution service adds `_deps/` to the driver's
`sys.path` at runtime, after the resource limits are applied.

Installing a package `requirements.txt` at execution time is off by default, because a
runtime `pip install` pulls arbitrary code from the network as the service user. An
operator can opt in by setting `ALLOW_DRIVER_PIP_INSTALL=true`, in which case a package
that ships a `requirements.txt` (and has no `_deps/` yet) is installed once and cached
alongside the driver. When the flag is off, a `requirements.txt` is skipped with a log
line and the driver runs as-is; an import of a missing dependency then fails at runtime.

---

## Return values (Layer 1)

All driver methods must return a `dict`. The execution service serializes the return
value as JSON and stores it in the execution run record for audit purposes.

The `success` key is load-bearing: a method that returns `{"success": False, ...}`
without raising is recorded as a FAILED execution run (with the returned dict
preserved as the run output), exactly as if it had raised. A returned dict with no
`success` key is treated as bare diagnostic data and does not fail the run, so a
`status` that reports reachability rather than success runs `SUCCESS`; the health
poll then reads its `reachable` key itself, and `reachable: False` marks the device
`DEGRADED` (see "The `status` contract" above).

A device that rejects `connect_ports`/`disconnect_ports` is a failure, not a
success: see "A driver must report a device rejection as a failure" above.

Minimum required keys per method:

| Method | Required keys |
|---|---|
| login | `{"success": bool}` |
| logout | `{"success": bool}` |
| connect_ports | `{"success": bool}` |
| disconnect_ports | `{"success": bool}` |
| status | `{"reachable": bool}`; `False` marks the device `DEGRADED` on a health poll (see "The `status` contract") |

You may include additional keys for diagnostics, error messages, or device-specific
data. Example:

```python
def status(self) -> dict:
    return {
        "reachable": True,
        "firmware": "4.2.1",
        "uptime_hours": 1247,
        "port_count": 48,
    }
```

---

## Example: Calient S-Series L1 driver

```python
import contextlib
import socket


class Driver:
    """Calient S-Series optical L1 switch driver.

    Every action runs in a process of its own, so each opens its own session.
    """

    def __init__(self, context: dict):
        self.host = context["HERD_ip_address"]
        self.port = int(context.get("HERD_mgmt_port", 23))
        self.username = context["HERD_username"]
        self.password = context["HERD_password"]

    def login(self) -> dict:
        try:
            with self._session():
                return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def logout(self) -> dict:
        return {"success": True}  # each call closed the session it opened

    def connect_ports(self, port_a: str, port_b: str) -> dict:
        return self._change(f"connect {port_a} {port_b}")

    def disconnect_ports(self, port_a: str, port_b: str) -> dict:
        return self._change(f"disconnect {port_a} {port_b}")

    def status(self) -> dict:
        try:
            with self._session() as sock:
                return {"reachable": True, "info": self._ask(sock, "show system")}
        except Exception as e:
            return {"reachable": False, "error": str(e)}

    def _change(self, command: str) -> dict:
        try:
            with self._session() as sock:
                response = self._ask(sock, command)
        except Exception as e:
            return {"success": False, "error": str(e)}
        if "OK" not in response:
            return {"success": False, "error": response}
        return {"success": True}

    @contextlib.contextmanager
    def _session(self):
        """An authenticated session, closed when the call that opened it is done."""
        with socket.create_connection((self.host, self.port), timeout=10) as sock:
            response = self._ask(sock, f"login {self.username} {self.password}")
            if "OK" not in response:
                raise RuntimeError(f"login refused: {response}")
            yield sock
            with contextlib.suppress(OSError):
                sock.sendall(b"logout\n")

    def _ask(self, sock, command: str) -> str:
        sock.sendall((command + "\n").encode())
        return sock.recv(4096).decode().strip()
```

---

## Layer 2 Switch driver contract

Layer 2 switches manage VLAN membership on access ports connected to DUT devices. The
execution service calls L2 drivers when a reservation becomes active, when its wiring is
changed while it is active, and when it ends, provisioning or deprovisioning VLANs that
isolate reserved devices at Layer 2.

### Class definition

```python
class Driver:
    """Layer 2 Switch driver.

    The execution service makes one instance of this class per action, in a
    process of its own, and passes all device parameters and execution metadata
    in the context dict. See "One process and one instance per action" above.
    """

    def __init__(self, context: dict):
        self.context = context

    def login(self) -> dict:
        """Establish a session with the switch.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def logout(self) -> dict:
        """Tear down the session with the switch.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def create_vlan(self, vlan_id: int) -> dict:
        """Define a VLAN on the switch.

        Called once per switch in the reservation's definition scope, before the
        first add_to_vlan on that switch (issue #442, define on allocation).

        MUST be idempotent: defining a VLAN that already exists on the switch is
        a SUCCESS, not an error. HERD relies on this to converge under event
        redelivery, retries, and VLAN-number reuse after a skipped cleanup.

        SHOULD say whether this call created the VLAN (issue #1769): "created":
        True when the VLAN was not on the switch before the call, False when it
        was already there. HERD deletes a VLAN at release only from a switch
        where this answered True (JSON true; any other value counts as False),
        so a VLAN the site configured before HERD used its number is left in
        place. A driver that cannot tell MUST NOT answer True: leave "created"
        out (or answer False), and HERD never deletes that VLAN. A driver
        written before the key existed answers neither, so it keeps working
        and its VLANs are left on the switch at release. A read before the
        change and the change itself are not atomic unless the device makes
        them so: a VLAN another actor creates between the two is answered
        True, and HERD deletes it at release, the one known way this rule
        fails toward deleting.

        Args:
            vlan_id: VLAN ID (range 2-4094)

        Returns:
            dict with at minimum {"success": bool}; on success, "created": bool
            when the driver can tell.
        """
        ...

    def add_to_vlan(self, port: str, vlan_id: int, tag: str = "tagged") -> dict:
        """Add a switch port to a VLAN.

        Called once per DUT port connected through this switch.

        Args:
            port: switch port name (e.g. "eth1")
            vlan_id: VLAN ID to assign
            tag: "tagged" or "untagged". HERD's wiring always passes "tagged";
                "untagged" reaches a driver only from a manual run that names it.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def remove_from_vlan(self, port: str, vlan_id: int) -> dict:
        """Remove a switch port from a VLAN.

        Called once per DUT port during deprovisioning, and again by a retry when
        an earlier removal failed, by which time the port may have joined another
        VLAN.

        MUST act only on the VLAN it names: the port's membership in any other
        VLAN, and the port's own settings, stay exactly as they were. MUST
        succeed, changing nothing, when the port is not in that VLAN: in another
        one, in none, or already removed. See "A removal touches only the VLAN
        it names" below (issue #2202).

        Args:
            port: switch port name
            vlan_id: VLAN ID to remove

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def delete_vlan(self, vlan_id: int) -> dict:
        """Delete a VLAN definition from the switch.

        Called once per switch where this VLAN's create_vlan answered
        "created": True, after the reservation's last port membership in that
        VLAN has been released (issue #442, undefine on last-free; issue #1769,
        never on a switch where the VLAN was already there). Deleting a VLAN that does not exist should also succeed
        (the idempotency mirror of create_vlan); a failure here is logged and
        tolerated by HERD (the definition lingers until an operator cleans it),
        never retried against a VLAN number another reservation has since taken
        in the switch's current cabling component.

        Args:
            vlan_id: VLAN ID to delete

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def status(self) -> dict:
        """Health check: verify the switch is reachable.

        Returns:
            dict with at minimum {"reachable": bool}.
        """
        ...
```

### When methods are called

All L2 wiring is fork-driven (ADR 0009): activation, fork saves, retries, and terminal
teardown all reconcile VLAN membership from the reservation's recorded wiring, and the
VLAN definition lifecycle is coupled to the per-fabric allocation (issue #442, decided
2026-08-01).

| Event | Sequence |
|---|---|
| VLAN definition (a fabric allocation's first built membership, or a scope growth) | login(), create_vlan(vlan_id), logout(), once per switch in the definition scope, before the first add_to_vlan on that switch |
| Membership reconcile (activation, fork save, heal, retry) | login(), remove_from_vlan(port, vlan_id) for each departed port, add_to_vlan(port, vlan_id, tag) for each joined port, logout() |
| Reservation ended (cancelled, completed, failed) | membership removes as above, driven strictly from the stored ledger, for each ACTIVE membership and for each join that failed with a retryable reason (a call that timed out may still have landed, issue #1501; a remove_from_vlan of a port that is not a member must succeed); then login(), delete_vlan(vlan_id), logout() per switch the VLAN was defined on whose create_vlan answered `created: true` (never on a switch where it answered anything else, issue #1769; skipped when the number was re-allocated in the switch's current cabling component, or when a row there on another allocation of the number owes its port's removal, or is ACTIVE on a RELEASED one; skipped, with the definition left in place and a `vlan_delete_unjudged` log line, when cabling cannot answer that question; and stopped for that allocation, with the definition left in place on the switches not reached and a `vlan_delete_upstream_failed` log line, when the switch or template read fails because inventory answered anything but the record or a 404 (a 5xx, a 401 or 403 during an `INTERNAL_API_TOKEN` rotation, a malformed body) or could not be reached) |
| Scheduled health poll of a device that has a poll interval (its own or its template's) | login(), status(), logout(); a failed login() ends the poll |

The definition scope is transit-inclusive: it covers every L2 switch the reservation's
recorded wiring touches, including switches crossed only by inter-switch trunk hops,
which carry the VLAN but hold no port membership in it. A create_vlan failure fails the
dependent membership builds on that switch (parked as FAILED wiring rows, retryable); a
delete_vlan failure is logged and tolerated.

A VLAN that was on the switch before HERD's create_vlan (create_vlan answered `created`
false, or nothing) is left in place at release by design: HERD removes from a switch only
what HERD put there (issue #1769). The same applies to a VLAN HERD created and left behind
before: a later reservation that gets the same number finds it present and leaves it too,
and so does HERD's own create_vlan asked again after it landed (an in-line retry after an
attempt that failed or timed out, a later apply's retry, or a crash before HERD recorded
the answer): the second answer finds the VLAN present
([provisioning-and-wiring.md](specs/provisioning-and-wiring.md), WIRE-VLAN-8).

A VLAN definition left on a switch after a failed, unjudged, or upstream-stopped
delete_vlan is a limit by decision: the allocation is released anyway and HERD never
re-drives that delete. Leaving the switch in a known-good state for your network is the
driver's responsibility; for example, a driver that defaults its ports and prunes VLANs
it finds unused when it first logs in to the switch.

Unlike L1 operations (which pair two ports), L2 membership operations are per-port: each
DUT port connected to an L2 switch yields one add_to_vlan or remove_from_vlan call.
Membership calls to the same switch run between one login() call and one logout() call;
each definition call has a login() and a logout() of its own. No call shares a session
with another (see "One process and one instance per action" above).

A driver is never asked to add a protected port to a reservation's VLAN. A protected port is an
end of a connection an admin shared between two switches (ADR 0019); wiring plans no
`add_to_vlan` for it, whatever is cabled at its far end, and a cross-connect that names one is
not driven. A manual `POST /api/execution/execute` or a run retry that names one in a
`connect_ports`, `disconnect_ports`, `add_to_vlan`, or `remove_from_vlan` is refused 409
`port_protected` before the driver is loaded; wiring still removes a membership it recorded
itself. See `docs/ROLES.md` (Manually execute a driver action).

### A removal touches only the VLAN it names

For any port P and any VLAN number N, `remove_from_vlan(P, N)` (issue #2202):

- changes nothing about P's membership in any VLAN other than N. After
  `add_to_vlan(P, N0)` has succeeded, `remove_from_vlan(P, N1)` with a different number
  N1 succeeds and leaves P in N0 exactly as it was, P's own settings (admin state, mode,
  tagging) included;
- succeeds when P is not in N, whether P is in another VLAN, in none, or was removed by
  an earlier call. A second removal is a success like the first.

HERD does make such calls. A removal the switch refused stays recorded as owed, and the
retry drives it later. In between, the port can have joined another VLAN, and HERD has
recorded that join as `ACTIVE`; no later pass drives an `ACTIVE` membership again, so a
removal that takes the port out of its new VLAN is not repaired.

**A switch model with one access VLAN per port** needs care, because its removal command
can act on the port rather than on a VLAN. On classic Cisco IOS, for example, `no
switchport access vlan` sets the port's access VLAN back to the default, and whether a
given device ignores, rejects, or applies the command when it names another VLAN than the
port's is for you to find out on that device. Do not depend on it: read the port's access
VLAN first, and change it only when it is the number named.

Unsafe, since it resets whatever VLAN the port is in:

```python
def remove_from_vlan(self, port, vlan_id):
    return self._send([f"interface {port}", f"no switchport access vlan {vlan_id}"])
```

Safe:

```python
def remove_from_vlan(self, port, vlan_id):
    try:
        current = self._read_access_vlan(port)  # an int, or None: the port is in no VLAN
    except DriverError as e:  # the read itself failed, so nothing is known
        return {"success": False, "error": str(e)}
    if current != vlan_id:
        return {"success": True}  # not in the VLAN named: nothing to remove
    return self._send([f"interface {port}", f"no switchport access vlan {vlan_id}"])
```

A failed read changes nothing and reports a failure: the driver does not know whether
the port is in the VLAN, so it can neither remove it nor say that it is gone, and HERD
keeps the removal owed. A read that worked and shows the port in no VLAN (a routed port,
for example), or that the switch has no such port, is not a failed read: answer success.
A driver that reports a failure there fails the same removal on every retry. This read
comes before the change and is not self-verification (see "Do not self-verify" above).
The read and the change are two steps unless the device makes them one, so a change
someone else makes to the port between them is not seen.

A model that keeps one membership per VLAN number, such as SR Linux, needs no read: its
removal names the membership to delete.

**Run your driver through the checks.** `drivers/layer2_contract.py` holds them as plain
functions, `REMOVAL_CHECKS`. Each takes a `Layer2Bench` (a function that makes a driver
instance, and one that reads a port's memberships from whatever plays the switch, never
through the driver) and raises `ContractViolation` when a removal touched another VLAN,
left the port in the VLAN named, or did not succeed. Let the second function report the
port's own settings with each membership, or a removal that shuts the port passes. The
checks run in one process and make a new instance for each call, so they cannot see a
driver that keeps state on its class or in a module: that state survives here and is empty
at every call in HERD. `tests/unit/test_layer2_driver_contract.py`
runs `drivers/srl_l2` through them against an in-memory switch, and
`tests/nos_lab/test_srl_l2_driver_live.py` against the lab's SR Linux node. HERD does not
run them on an uploaded package and cannot: it has no switch to try the driver on.

### VLAN ID derivation

The execution service allocates a conflict-free VLAN ID per L2 fabric: the ID derived
from the reservation UUID (`int(uuid.UUID(reservation_id).int % 4093) + 2`, range
2-4094, avoiding VLAN 1) is preferred, and the lowest free ID in the fabric is used when
the preferred one is taken. The fabric is everything reachable through the cabling at
allocation time, transit switches included: an ID held by an active reservation on any
switch the new reservation's switches can reach is never reused, and IDs repeat only
across fabrics that share no cable. If the cabling service cannot say which fabric a
switch is in, nothing is allocated and the wiring event is retried later.

### Port identity

The port argument is the L2 switch's own port name (as defined in the HERD inventory),
not the DUT port name. The cabling topology in HERD maps DUT ports to L2 switch ports;
the execution service resolves this mapping and passes only the switch-side port names
to the driver.

---

## Return values (Layer 2)

| Method | Required keys |
|---|---|
| login | `{"success": bool}` |
| logout | `{"success": bool}` |
| create_vlan | `{"success": bool}`; on success also `"created": bool` when the driver can tell (see the class definition: only `true` lets HERD delete the VLAN at release) |
| add_to_vlan | `{"success": bool}` |
| remove_from_vlan | `{"success": bool}`; `true` with no change when the port is not in the VLAN named |
| delete_vlan | `{"success": bool}` |
| status | `{"reachable": bool}`; `False` marks the device `DEGRADED` on a health poll (see "The `status` contract") |

A device that rejects any of the mutating calls above is a failure, not a
success: see "A driver must report a device rejection as a failure" above.

---

## Reference implementation: Nokia SR Linux (drivers/srl_l2)

`drivers/srl_l2/` is the first real (non-mock) Layer 2 Switch driver, driving Nokia SR
Linux over SSH via netmiko's `nokia_srl` platform. Its structural shape mirrors
`drivers/frr_mgmt/` (HERD_-prefixed connection params, dry-run gating via
`context["dry_run"]`, `record_command`, `DriverError` on missing connection params), but
SR Linux's Layer 2 model is NOT Cisco-shaped, and the mapping is worth spelling out for
anyone writing the next real L2 driver against different gear:

- There is no bare "VLAN" object a port references directly. A VLAN is a
  `network-instance <name> type mac-vrf`; this driver derives the name deterministically
  from the vlan id as `vlan<id>` (`create_vlan` / `delete_vlan`).
- Adding a port to a VLAN is two steps on the interface plus one binding: enable
  `vlan-tagging` on the port, define a bridged `subinterface <vlan_id>` on it (the
  subinterface index is the vlan id itself), give that subinterface a `vlan encap
  single-tagged vlan-id <vlan_id>` (or, for `tag="untagged"`, a bare `vlan encap
  untagged`), then bind `<port>.<vlan_id>` into the network-instance (`add_to_vlan`).
  `remove_from_vlan` deletes the subinterface and the binding, but deliberately leaves
  `vlan-tagging` set on the port: that flag is not tied to any one vlan_id, and the port
  may still carry other VLANs on other subinterfaces. So a removal touches only the VLAN
  it names, with no read first.
- Every mutating command is issued as an ABSOLUTE path, `set /...` or `delete /...`,
  never a bare relative one. This is load-bearing: SR Linux's candidate-mode CLI keeps a
  "current context" that a prior command in the same session silently changes. A
  command with no trailing scalar value, such as `network-instance vlan100 interface
  ethernet-1/1.100`, is treated as "enter that list entry", and the CLI navigates the
  session into it; one driver call sends its whole command batch down one session in one
  `send_config_set`, so the NEXT command in that batch is then parsed relative to the
  stale context instead of the root, and an otherwise-correct command fails with a
  "Parsing error: Unknown token" it would never hit issued alone. A leading `/` roots
  every command and leaves the session at the top-level context afterward regardless of
  what the command itself did. This was found empirically against the checked-in lab
  (`docs/NOS_LAB.md`), not inferred from vendor docs.
- `create_vlan` and `delete_vlan` are idempotent by construction, not by any
  special-casing in the driver: SR Linux's own candidate/commit model accepts
  redefining an existing mac-vrf network-instance (the commit answers "All changes have
  been committed." and the running config is unchanged) and treats deleting a path that
  does not exist as a no-op. Both are proven live in
  `tests/nos_lab/test_srl_l2_driver_live.py`, not merely asserted.
- `create_vlan` answers `created` (issue #1769) from a read of the running config made
  before it stages anything, `info from running /network-instance vlan<id>`: verified
  live, that read prints nothing when the instance does not exist and its configuration
  when it does, while the commit answers the same for a create and a re-create. Nothing
  printed is `created: true`; the instance printed is `created: false`; a read that
  raises or prints a rejection marker leaves `created` out. A dry run reads nothing.
  The read and the commit are separate steps and nothing holds them together, so a
  network instance another actor creates between them is answered `created: true` and
  is deleted at release.
- Config is transactional: netmiko's `nokia_srl` platform enters candidate mode
  automatically, and this driver calls `commit()` (`commit stay`) after every mutating
  batch. A candidate change that is never committed is silently never applied.
- A device rejection is reported as `{"success": False, "error": ...}`, never a raised
  exception and never a false `{"success": True}`: HERD keys provisioning success on the
  driver's returned payload (`driver_result_failed` in
  `services/execution/app/services/execution_service.py`), so a false success would make
  HERD record an ACTIVE VLAN membership the switch never actually accepted. Every
  mutating method scans both the `set` and the `commit` output for a genuine rejection
  marker (`Parsing error:`, `Invalid value`, or a line starting with `Error:`, all
  reproduced live against this exact node). This is also what disambiguates
  `create_vlan`/`delete_vlan` idempotency from a false success: SR Linux's own
  `"Nothing to commit."` is what BOTH a legitimately idempotent no-op AND a rejected
  `set` that never staged produce, and the error-marker scan, not that text, is what
  tells them apart.
- Candidate discipline (issue #778), the part most likely to be got wrong in the next
  candidate-and-commit driver. Two facts, both reproduced live against the lab node:
  netmiko keeps sending after a rejected line, so a batch whose second line is a
  `Parsing error:` still stages its first, and a commit then answers "All changes have
  been committed."; and the per-user PRIVATE CANDIDATE persists across SSH sessions, so
  lines staged by a call that died are still there for the next call's commit to pick
  up. The sandbox runs one process per action
  (`services/execution/app/services/driver_sandbox.py`), so the leak path is the DEVICE,
  not a shared session. `_apply` therefore discards at ENTRY before it stages anything,
  returns failure on a set-time rejection BEFORE it ever calls `commit()`, discards on a
  commit refusal, and discards in a `finally` on any exception path. The entry discard
  enters candidate mode first: `discard stay` issued in running mode is itself a
  `Parsing error:`. All of it is best-effort, per the module docstring's IMPORTANT
  LIMITATION note; a `{"success": True}` means the device reported no error, not that
  the configuration is proven present.

See `docs/NOS_LAB.md` for the live lab this driver is verified against, including the
`[FACTORY]` config-mode trap a factory-fresh node hits before its baseline is applied.

---

## Layer 3 Switch driver contract

Layer 3 switches provide routed forwarding between reserved segments. The execution
service calls L3 drivers when a reservation becomes active, when its wiring or routing
intent is changed while it is active, and when it ends, installing or removing the static
routes that "Route derivation" below settles.

### Class definition

```python
class Driver:
    """Layer 3 Switch driver.

    The execution service makes one instance of this class per action, in a
    process of its own, and passes all device parameters and execution metadata
    in the context dict. See "One process and one instance per action" above.
    """

    def __init__(self, context: dict):
        self.context = context

    def login(self) -> dict:
        """Establish a session with the switch.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def logout(self) -> dict:
        """Tear down the session with the switch.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def configure_route(
        self,
        destination: str,
        next_hop: str | None,
        interface: str,
        virtual_router: str | None = None,
    ) -> dict:
        """Install one static route.

        Called once per route during provisioning.

        Args:
            destination: destination prefix (e.g. "10.0.0.0/24")
            next_hop: next-hop address, or None for an interface route
            interface: the switch's own egress interface name
            virtual_router: the VRF to install into, or None for the default
                routing table. Passed ONLY to a driver whose
                driver_metadata.json declares supports_vrf, and then on EVERY
                route call, null included.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def remove_route(
        self,
        destination: str,
        next_hop: str | None,
        interface: str,
        virtual_router: str | None = None,
    ) -> dict:
        """Remove one static route.

        Called once per route during deprovisioning, with exactly the values
        the matching configure_route call received.

        Args:
            destination: destination prefix
            next_hop: next-hop address, or None for an interface route
            interface: the switch's own egress interface name
            virtual_router: the same VRF the matching configure_route received,
                or None; the removal has to name the table the route landed in

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def status(self) -> dict:
        """Health check: verify the switch is reachable.

        Returns:
            dict with at minimum {"reachable": bool}.
        """
        ...
```

### When methods are called

| Event | Sequence |
|---|---|
| Routes applied (activation, a saved change of an active reservation, a retry) | login(), remove_route(destination, next_hop, interface[, virtual_router]) for each route that left the set or that a failed attempt may have left behind, configure_route(destination, next_hop, interface[, virtual_router]) for each route to install, logout(); at most 1,000 distinct routes a switch, past which the switch is recorded FAILED `l3_too_many_routes` and nothing is called |
| Reservation cancelled or completed | login(), remove_route(destination, next_hop, interface[, virtual_router]) for each route, logout() |
| Reservation failed | same as cancelled: remove_route for each pinned route; a switch with no pinned assignment is skipped |
| Scheduled health poll of a device that has a poll interval (its own or its template's) | login(), status(), logout(); a failed login() ends the poll |

When multiple reserved devices connect through the same L3 switch, the execution service
groups them: one login() call, every per-route call for that switch, then one logout()
call. Each is an action of its own, so they share no session (see "One process and one
instance per action" above).

### Route derivation

An L3 switch participates in a reservation when a cabling connection links a reserved
device to it, the same adjacency rule L1 and L2 use (widened by ADR 0014 addendum X-B:
an inter-switch trunk hop that would otherwise be "assumed provisioned, no adjacency"
still counts when either end carries routing intent, below). Since ADR 0014 phase 3
(issue #34), the route CONTENT itself has two sources, in precedence order:

1. **Topology routing intent**, when the reservation's fork carries Layer 3 routing
   intent for the switch (a `data.l3.routes` entry on the switch's canvas node,
   resolved into cabling's `fork_l3_routes` at fork save/activation; see ADR 0014 and
   `docs/TOPOLOGY_EDITOR.md`). When present, this IS the route list driven, full stop;
   it does not merge with or fall back to the config version below.
2. **The switch's latest inventory config version** (the vendor-neutral "Layer 3
   Switch" schema; see the AI-config schema section), when the switch carries no
   routing intent. A switch with no config version, or whose latest config declares no
   routes, is skipped without error. This is the pre-phase-3 behavior, unchanged for
   every switch that never expresses topology intent. A switch whose latest version
   inventory refuses to answer (stored nested deeper than its 63-level bound) is not
   skipped: it is recorded FAILED `l3_switch_unconfigured` (WIRE-ORDER-14 in
   `docs/specs/provisioning-and-wiring.md`).

At provision time the execution service pins the exact route list (from whichever
source applied) in its `route_assignments` state, and deprovision removes exactly that
pinned set. A config version written mid-reservation therefore never changes what gets
removed for a config-derived switch: remove_route always receives the same values
configure_route received, and there is no fallback re-derivation for it. An
intent-driven switch is the deliberate exception (ADR 0014 Decision 3): a fork save
that changes the switch's routing intent drives a delta against what is currently
pinned (`remove_route` for routes that left, `configure_route` for routes that
arrived, all between one `login` and one `logout`, removes before adds), and the pin advances to
the new set on success. A failed delta records every route that may still be on the
switch (the previous routes whose removal did not confirm plus every route it tried to
add, issue #1001): the next provision of that switch removes the ones its route set no
longer names before configuring the set, and a reservation ending removes them all, so
`remove_route` may be called for a route that is not installed and must succeed then
(already absent is the desired end state). Intent
disappearing from a switch that stays wired does NOT tear down its routes (no
surprise mid-reservation teardown); it keeps whatever was last successfully applied,
recoverable only by another intent-bearing save or the reservation ending. A switch
whose intent was refused before anything was applied has no applied set to keep, so
once its intent is removed it falls back to its config version's routes like any
switch without intent (issue #1004). A stale or
missing per-route validation stamp is re-validated against the switch's CURRENT
config before any driver call (ADR 0014 addendum X-A); a route naming a
`virtual_router` is refused for drivers that do not declare `supports_vrf`
(addenda X-F and X-G, issue #755): in both cases the WHOLE switch's drive for that
pass is skipped and the row lands FAILED with the refusal reason, never a partial
drive. A switch whose driver DOES declare `supports_vrf` is driven normally, with
the VRF passed on every route call.
If no pinned assignment exists at deprovision time the switch is skipped
with a log line.

A route's `next_hop` is optional in the config schema. When omitted, the driver receives
`next_hop=None` and should install an interface route.

### Interface identity

The interface argument is the L3 switch's own interface name (as stored in the switch's
config version), not a DUT-side name, consistent with the switch-side identity rule for
L1 and L2 ports.

### configure is not part of this contract (issue #839)

`configure(**config)` is not part of the required L3 method set, and inventory's two
apply entry points (`POST /devices/{id}/config-versions/{vid}/apply` and
`.../schedule`) now refuse to invoke it against a Layer 3 Switch device at all: a
config APPLY is only ever attempted against a driver whose connection type's contract
includes `configure`, which today is Management alone (see "Apply versus config
versions: which contract runs `configure`" above). Implementing `configure` on an L3
driver, as `mock_l3` still does for test coverage, no longer makes it reachable
through either apply route; the gate is judged by connection type, not by inspecting
what the driver class happens to define.

---

## Return values (Layer 3)

| Method | Required keys |
|---|---|
| login | `{"success": bool}` |
| logout | `{"success": bool}` |
| configure_route | `{"success": bool}` |
| remove_route | `{"success": bool}` |
| status | `{"reachable": bool}`; `False` marks the device `DEGRADED` on a health poll (see "The `status` contract") |

A device that rejects `configure_route`/`remove_route` is a failure, not a
success: see "A driver must report a device rejection as a failure" above,
and the FRR reference driver note just below for the worked example.

### FRR reference driver

`drivers/frr_l3/driver.py` is the reference real implementation of the Layer 3
Switch contract: SSH to an FRR router's vtysh shell (netmiko, `cisco_ios`
platform), the same device and transport as `drivers/frr_mgmt` (see the
Management driver contract below), driving `configure_route`/`remove_route`
instead of raw config lines. It maps the contract onto vtysh as:

- `configure_route(destination, next_hop, interface, virtual_router)` sends
  `ip route <destination> <next_hop>` when `next_hop` is given, or
  `ip route <destination> <interface>` when `next_hop` is `None` (an interface
  route).
- A non-empty `virtual_router` appends ` vrf <name>` to either form, the
  one-line equivalent of FRR's `vrf <name>` configuration block (both land in
  the same place in the running config, verified live). This driver declares
  `supports_vrf: true`; a null or empty `virtual_router` renders the
  default-table line unchanged.
- `remove_route` sends the same line prefixed with `no `.
- `status()` opens a session and checks the `show version` banner, returning
  `{"reachable": bool}`, matching the table above (not `{"success": ...}`).

Error detection: this driver scans `send_config_set`'s output for vtysh
lines starting with `%` and treats them as genuine rejections,
`{"success": False, "error": <the first genuine line>}`, rather than trusting
the absence of a raised exception (netmiko does not raise for a rejected
vtysh command, so a driver that only checks for exceptions can report
`{"success": True}` for a route the device never installed; this was a real
bug caught by the live NOS-lab suite before this driver shipped).
`drivers/frr_mgmt`'s `configure()`/`backup()` do the same, since issue #771
fixed the same defect there. The one exception is `remove_route`'s benign
`% Refusing to remove a non-existent route` line (see Idempotency below),
which is deliberately still success; it is matched anchored at the start of
the line and only when EVERY `%` line in the response is that marker (issue
#779).

Persistence, deliberately absent: this driver never calls `write memory`,
unlike `drivers/frr_mgmt`'s `configure()`. The routes it installs are
reservation-scoped, installed when a reservation's wiring says so and removed
again on teardown or a fork re-save, so writing them to the startup config
would outlive the reservation that justified them and resurrect stale routes
on the next daemon restart. The running config is the intended lifetime, and
recovering after a restart is the execution service's full reconcile against
cabling's intended set, not a startup-config side effect.

Accepted but not installed is a failure (ADR 0014 addendum X-H, issue #755):
FRR answers a route it took into its configuration but could not program into
the kernel with `Static Route to <prefix> not installed currently because
dependent config not fully available`. That line carries NO `%` marker, so the
scan above cannot see it, and it is checked separately (after the `%` scan,
which wins when both appear). Under the rejection contract's judge-by-the-
desired-end-state rule an uninstalled route is not provisioned, so
`configure_route` reports `{"success": False}` with that line as `error`. The
rule applies to every route, VRF or not; verified live as the exact answer for
a route naming a VRF with no Linux VRF device behind it, where
`show ip route vrf <name>` then answers `% VRF <name> not active`. The check is
deliberately not applied to `remove_route`, where the line has no meaning.
`infra/nos-test/frr/start.sh` gives the lab node a real VRF (`blue`, table 10,
member `dummy0`) so the live suite can prove the success case too; see
`docs/NOS_LAB.md`.

LIMITATION: `%`-detection is best-effort, not proof. Verified live: a
syntactically invalid next-hop address (`ip route 203.0.113.8/30 999.1.1.1`)
is silently rejected with NO output at all, so it produces no `%` line to
detect. A `{"success": True}` return from this driver means "the device did
not report a failure", not "the route is confirmed in the RIB"; only an
independent read (e.g. `show ip route static`, as the live tests do) proves
the latter. The driver deliberately does not parse `show ip route` itself to
close this gap, since a driver verifying its own work through its own read
path defeats the purpose of independent verification.

Idempotency (verified live against the checked-in NOS test lab's FRR node,
`docs/NOS_LAB.md`, and not currently stated as a rule for L3 anywhere else in
this document): re-sending an already-configured route is a silent no-op on
real FRR (no `%` line, identical output to the first apply), so
`configure_route` needs no special handling to be idempotent. Removing an
already-removed route gets the one benign `%` line,
`% Refusing to remove a non-existent route`; this specific line is treated
as success (`{"success": True, "already_absent": True}`) since the desired
end state (the route is gone) already holds, while every OTHER `%` line from
`remove_route` is a genuine failure. Both methods are therefore idempotent
under redelivery, the same guarantee the Layer 2 contract states explicitly
for `create_vlan`, without ever reporting success for a route the device
actually rejected. `tests/nos_lab/test_frr_l3_driver_live.py` is the live
evidence for this decision (including a regression test that a rejected
route reports failure AND is independently confirmed absent);
`tests/unit/test_frr_l3_driver.py` pins it in the stack-free suite.

## Management driver contract

The Management connection type is implemented (it is the worked example in the
packaging quickstart below). It is one of three connection types with an
AI-config schema today (Management, Layer 2 Switch, and Layer 3 Switch).

```python
class Driver:
    def __init__(self, context: dict): ...
    def login(self) -> dict: ...
    def logout(self) -> dict: ...
    def configure(self, **config) -> dict: ...
    def backup(self) -> dict: ...
    def status(self) -> dict: ...
```

A device that rejects `configure` (or a `backup` read) is a failure, not a
success: see "A driver must report a device rejection as a failure" above.
`drivers/frr_mgmt/driver.py` is the worked example (issue #771).

A configuration apply (immediate, scheduled, or part of an AI commit) is one action:
`configure(**config)` alone, with no `login` before it and no `logout` after it, so
`configure` opens and closes its own session. `backup` is called only by a manual run
that names it. A health poll runs `login`, `status`, and `logout`. `status` reports a
top-level `reachable` like every other connection type's (see "The `status` contract"
above); `drivers/frr_mgmt` answers `{"reachable": bool, ...}` in every branch.

### AI-generated configs are allowlisted (B8)

When `POST /api/ai/commit` is called with `apply_configs=true`, the AI
orchestrator validates each device's `config` against a JSON Schema registry
before calling `/execution/execute`. The `Management`, `Layer 2 Switch`, and
`Layer 3 Switch` connection types each have a schema; Management accepts the
keys `vlan` (integer 1-4094), `ip` (string), `hostname` (string), `description`
(string), while L2 carries a `vlan_assignments` shape and L3 carries
`interfaces`, `virtual_routers`, and `routes`. Anything outside the schema for a
device's connection type is rejected with 422 and the commit never writes to
cabling or reservations.

An L3 `interfaces` entry requires `name` and `zone` and accepts `ip`, plus two
optional fields that describe how the interface relates to the device's physical
ports (ADR 0014 addendum X-J, issue #756):

| Field | Values | Default | Meaning |
|---|---|---|---|
| `kind` | `physical`, `logical` | `physical` | Whether the interface is a port of the device or a logical construct (a loopback, an SVI, a dummy interface enslaved to a virtual router). |
| `port` | string, 1 to 64 chars | the interface's own `name` | The HERD inventory port name a physical interface corresponds to, for a device whose OS names its interfaces differently from the ports its inventory record carries (for example the OS interface `eth0` on a device cabled through port `ge-0/0/1`). |

HERD reads both when it judges a reservation's Layer 3 routing intent: a route
out of a PHYSICAL interface is refused (`l3_interface_unwired`) unless the
topology actually wires the port that interface maps to, while a `logical`
interface is exempt. A config that declares neither field keeps its old meaning,
every interface physical with its port equal to its name, and is judged on that
basis, so a device whose interface names and port names differ needs `port` on
each physical interface. The fields are HERD's own bookkeeping: they are never
sent to a driver, which still receives the interface `name` on
`configure_route`/`remove_route`.

The registry's schemas are judged within the bounds of a published schema's judgment
(CFG-SCHEMA-15, CFG-SCHEMA-17; below). A config that needs more is refused with 422 and
`device '<name>': config holds more than one schema check covers; send one with fewer or
shorter values`; the budget holds about 11,000 routes, about 6,700 interfaces, or about
26,000 VLAN assignments.

The schema registry lives in
`services/common/herd_common/device_config.py` (the `config_validator` module
in the ai-orchestrator service is a thin re-export of it). Adding a new
connection type's allowlist is a one-file change there. Drivers can also publish
their own config schema: a `config_schema()` classmethod on the `Driver` class
returning a JSON Schema dict is extracted (without instantiating the driver) via
the execution service and used to validate device configs, falling back to this
registry when a driver omits it or ships an unusable schema (issue #23): one that is
not a valid draft 2020-12 schema, uses a non-local `$ref`, cannot be read (a `pattern`
whose repetition count is past the regex engine's limit), or that the schema library
cannot judge a config with, such as a `$ref` that points back at itself; the last is
decided per config (issue #1923). This
preference is not limited to the AI commit path: the execution service's
`configure` action validates the call's kwargs against the driver-published
schema first and only falls back to the registry on a `PublishedSchemaError`, so
a driver can accept a config vocabulary the registry would reject. Validation
runs after the driver is loaded, so the published schema is cached for the
current SHA. The checked-in `drivers/frr_mgmt/driver.py` is the worked example:
its `config_schema()` returns an object schema for `{commands, command}` (raw
vtysh config lines), which the registry's `additionalProperties: false`
Management schema would otherwise reject. A schema may nest at most 64 levels, the
schema object itself being level 1: a deeper one is not used, the load stores no
schema and logs one warning naming the driver, and the registry applies (issue #1905);
the package validation report leaves such a schema out the same way.

What a published schema may be (CFG-SCHEMA-16). A schema past any of these bounds is
not stored when your driver is loaded (one WARNING naming the driver and the bound),
the package validation report leaves it out of its schema section with the bound's
text as the error, and a schema past one is never used to judge a config: the
registry judges instead. A load reads the schema of an archive once: a refusal is kept
with the cached driver for as long as its SHA256 stays the same, across restarts and,
unless a release says otherwise, HERD upgrades. When a later HERD release accepts a
schema this one refused, replace the driver's file with an archive whose SHA256 differs
(`PUT /api/inventory/drivers/{id}/file`; the same files packed again are enough if the
SHA256 changed, the same archive sent again is not), and the driver's next load reads
its schema again.

| Bound | Limit |
|---|---|
| JSON text, as `json.dumps` writes it | at most 65,536 bytes |
| JSON objects, anywhere in the schema (data in `enum`, `const`, `default`, `examples` included), together with every `true`, `false`, or list written where a subschema goes (under `not`, `items`, `additionalProperties` and the other keywords taking one subschema, in `allOf`, `anyOf`, `oneOf`, `prefixItems`, and as a member of `$defs`, `definitions`, `properties`, `patternProperties`, `dependentSchemas`, `dependencies`, such as a list of property names under `dependencies`); a `true`, `false`, or list inside data counts as a value only, whatever its key is named | at most 200 |
| JSON values in all, data included | at most 2,000 |
| Items of every array, data included, except the value of an `enum` keyword | at most 256 |
| Items of an `enum` keyword's value, in your schema itself or in a subschema under `properties`, `items`, `$defs`, `anyOf` and the other subschema keywords (an `enum` key inside a `const`, `default`, `examples`, or `dependencies` value, a property named `enum`, and a list inside an `enum` item keep the bound above) | within the 2,000 JSON values |
| Length of every string, object keys included | at most 1,024 characters |
| Integers | at most 64 bits in magnitude |
| Floats | finite |
| Nesting of objects and arrays, the schema itself level 1 (the bound a schema is captured within, CFG-SCHEMA-14) | at most 64 levels |
| Patterns (`pattern` values and `patternProperties` keys, anywhere in the schema) | at most 64 |
| Length of each pattern | at most 256 characters |

The FRR management driver's schema is 424 bytes with 5 objects (6 counting its one
`false` subschema) and 19 values; the largest registry schema is 1,216 bytes with 23
objects (27 counting its `false` subschemas) and 79 values; the longest array in
either holds 3 items, and the deepest schema HERD ships nests 7 levels. An `enum` of
the IANA time zones (about 600 values) or of interface types (about 290) fits within
the values bound.

What a published schema may use, and what judging a config with it may cost
(CFG-SCHEMA-15):

- Judging one config with your schema is held to a fixed budget of 400,000 steps of
  the schema library's work (`PUBLISHED_SCHEMA_STEP_BUDGET`), to 32,768 steps for any
  one pattern match (`PATTERN_MATCH_STEP_CAP`), to 16,384 errors made, those the
  library drops at once included (`PUBLISHED_SCHEMA_MAX_ERRORS`), and to two seconds
  of processor time (`PUBLISHED_SCHEMA_CPU_SECONDS`). Reading your schema (cleaning
  it, compiling its patterns, checking it against the draft 2020-12 meta-schema) is
  held to one second of processor time (`PUBLISHED_SCHEMA_READ_CPU_SECONDS`); a schema
  whose read passes it is unusable for every config
  (`published schema could not be read within 1000 milliseconds of processor time`).
  That refusal is remembered like any other answer of the read, in each service
  process, which remembers the answers for the 64 schema texts it used most recently:
  the schema is read, and timed, again after the service restarts, or once 64 other
  schema texts have been used more recently than it.
  The time bounds are those two ceilings: the steps price the work, they do not time
  it. Each clock is read between pieces of work, so a judgment ends by its ceiling
  plus the longest stretch between two readings, and a read by the work before its
  first reading plus its ceiling plus the longest stretch between two readings plus
  the work after its last; as measured on the development host and stated with
  margin (CFG-SCHEMA-15), a read ends within 2 seconds, a judgment within 2.25
  seconds, and one call (reading your schema, judging, releasing the errors made, and
  writing the refusal) within 4.5 seconds. The check of your schema against the draft
  2020-12 meta-schemas runs once per read, after the cleaning and the compiles: the
  read's clock is read before it and, when it passes, after it, and inside it only after each pattern
  it compiles that the read had not compiled already; between two of those readings
  the check is not interrupted, and its work is bounded by the structural bounds in
  the table above.
  A step is roughly one subschema entered, one
  keyword evaluated, one entry of a list or object it walks, one `$ref` followed (and
  more for a long reference or one with many `/` segments), or one error it reports,
  which also costs the size of the config value and of the keyword's value it can
  show (`herd_common.device_config` has the exact count). A config whose judgment
  passes the step budget, the cap on one match, the cap on errors, or the time bound
  is judged by the registry instead, within the same bounds, with the WARNING
  `published schema could not judge the config within 400000 steps`,
  `published schema could not judge the config within 32768 steps for one pattern
  match`, `published schema could not judge the config within 16384 errors`, or
  `published schema could not judge the config within 2000 milliseconds of
  processor time`; other configs are still judged by your schema. Typical counts,
  not bounds: the FRR management driver's largest config costs under 2,200 steps;
  switch schemas of a few kilobytes judged their largest configs of about 256 KB in
  228,000 to 309,000 steps; CFG-SCHEMA-15 lists the counts of the shipped schemas on
  their largest configs.
- `pattern` values and `patternProperties` names are regular expressions in the RE2
  syntax (https://github.com/google/re2/wiki/Syntax), compiled and matched by RE2 in
  time linear in the text; Python's `re` never reads them, so a pattern only it
  refuses, such as `\p{Greek}`, is fine. Not supported: backreferences (`\1`,
  `(?P=name)`), lookahead and lookbehind (`(?=`, `(?!`, `(?<=`, `(?<!`), atomic groups
  (`(?>`), possessive quantifiers (`a++`, `a*+`), `\Z` (use `$`), comments
  (`(?#...)`), `\uXXXX` escapes (write the character itself), and a repetition count
  above 1000. A schema holding such a pattern anywhere the schema check reads one
  (also under `dependencies`) is unusable for every config
  (`published schema uses a pattern outside the supported syntax`), and so is one whose
  patterns compile to more than 20,000 RE2 instructions together, counting every
  pattern the schema is read with, wherever it sits (also under `dependencies`), each
  distinct pattern once (a counted repetition such as `.{200}` costs about 8
  instructions per count).
- Where both engines accept a pattern, RE2's meaning applies, and it is not always the
  meaning of Python's `re` or of the ECMA-262 regular expressions JSON Schema is
  written for:
  - `$` matches only at the very end of the text (not before a final newline).
  - `\d`, `\w`, and `\b` match ASCII only, as in ECMA-262 (Python's `re` takes
    Unicode digits and letters).
  - `\s` matches only tab, newline, form feed, carriage return, and space. ECMA-262's
    `\s` (and Python's) also takes the vertical tab, the no-break space (U+00A0),
    U+2028, U+3000, and the other Unicode spaces. So a negated class such as `\S` or
    `[^\s]` matches MORE text than under the other engines: a pattern meant to refuse
    a no-break space does not refuse it here. Write the characters you allow as an
    explicit set instead, such as `^[A-Za-z0-9._-]+$`.
  - `[[:alnum:]]` and the other POSIX classes are classes in RE2; in Python's `re`
    `[[:alnum:]]` is a set of the literal characters `[:alnum` followed by a literal
    `]`. Write `[A-Za-z0-9]`.
  - `{,n}` is literal text in RE2 and a repetition in Python's `re`. Write `{0,n}`.
- A match costs 4 steps plus steps in proportion to (1 + the text's length in bytes)
  times the pattern's compiled size, and one match may cost at most 32,768 steps, so bound a
  string's length with `maxLength` rather than with a counted repetition.
- Keywords are cleaned where they are keywords: a property NAMED `$id` or `$ref`, or
  `$ref` inside a `const`, `enum`, `default`, or `examples` value, is your data and is
  kept as it is. A `$ref` may point anywhere in the schema (`#/$defs/x`, or a key
  HERD does not know, such as `#/components/x`); what it points at is cleaned and
  judged as a draft 2020-12 schema, so a `$schema` or `$id` there is dropped too.

A config your schema refuses is answered (and, for a `configure` run, stored on the
run) as `device '<name>': config failed schema validation at <path>: <rule>`, for
example `at commands[0]: must be at most 512 characters long` (issue #1457). The text
never quotes the refused value, and it never quotes your schema's own free text either:
an `enum`, a `const`, or a `pattern` from a published schema is named only as
`must be one of the values the schema allows` or `must match the schema's pattern`, so
a user reads the allowed values from `GET /drivers/{id}/config-schema`. Numbers (length,
count, and range bounds), type names, and field names are shown; a field name your
schema defines (in `required` or `dependentRequired`) is shown only when it is a plain
name of at most 64 characters (a letter or `_`, then letters, digits, `_`, `-`, or `.`),
and is otherwise counted (`needs a required field`). The `format` keyword is not
enforced: HERD builds its validators without a format checker, so a value that breaks
your `format` is accepted today; check it in `configure` if it matters.

## Hypervisor driver contract (dynamic resources, ADR 0004, issue #32)

A service recipe is an ordinary driver package whose `connection_type` is `Hypervisor`.
It backs the dynamic-resources feature: a `dynamic` inventory template pairs a recipe
(via the template's `driver_id`) with a registered hypervisor (via `hypervisor_id`), and
booking that template materializes an instance per reservation instead of referencing a
pre-existing device. Reusing the ordinary driver package format means upload, storage,
SHA256 caching, and `driver_metadata.json` all apply unchanged; only the required-method
set and the invocation path differ from the four physical-device contracts above.

### Class definition

```python
class Driver:
    """Hypervisor recipe driver.

    Invoked by the execution service's reservation.provision_requested handler
    (create) and by its teardown path on reservation.completed / .cancelled /
    .failed / .updated (destroy), never by the L1/L2/L3 reservation lifecycle
    flow, and never with a HERD_device_id in context (there is no device yet at
    create time).
    """

    def __init__(self, context: dict):
        self.context = context

    def login(self) -> dict:
        """Establish a session with the hypervisor endpoint.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def logout(self) -> dict:
        """Tear down the hypervisor session.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def create_instance(self) -> dict:
        """Materialize one instance on the hypervisor.

        MUST name the instance from context["HERD_request_id"] (see Determinism
        below) and reuse an instance that already carries that name. HERD may
        kill this call at any point (the recipe timeout, a process death), so a
        partially created instance must still be findable by that name.

        Returns:
            {"success": bool, "instance_ref": str, "field_data": dict}.
            instance_ref is the hypervisor-side identity (e.g. a VM id), persisted
            immediately so a later failure can still tear the instance down. It
            is REQUIRED on success: a success with a missing or empty
            instance_ref is treated as a failed create.
            field_data carries instance attributes (management address, etc.)
            that become the materialized device's field_data; inventory fills
            any missing template field from the template's default. A dynamic
            request carries no parameters of its own, only the template.
            Keys are stored as given, including keys the template does not
            declare, and on read only keys the template declares as password
            fields are redacted (see "Credentials in returned field_data" below).
        """
        ...

    def destroy_instance(self, instance_ref: str | None = None, **_) -> dict:
        """Destroy one instance.

        HERD always passes instance_ref as a keyword. When it is None (a KEYED
        destroy: the create failed, timed out, or lost its process before it
        reported an instance_ref), the recipe MUST resolve the instance from
        context["HERD_request_id"] with the same name derivation
        create_instance uses, destroy it, and return success when no such
        instance exists. It must never raise or fail merely because
        instance_ref is None.

        MUST be idempotent: destroying an already-absent instance (a redelivered
        teardown, or one that races a manual deletion on the hypervisor) returns
        success rather than an error.

        Returns:
            dict with at minimum {"success": bool}.
        """
        ...

    def status(self) -> dict:
        """Health check: verify the hypervisor endpoint is reachable.

        Returns:
            dict with at minimum {"reachable": bool}.
        """
        ...
```

### When methods are called

| Event | Sequence |
|---|---|
| `reservation.provision_requested` (a dynamic-carrying reservation enters `PENDING_PROVISION`) | per requested instance: login(), create_instance(), logout() |
| `reservation.completed` / `.cancelled` / `.failed` | per CREATING/ACTIVE ledger row for the reservation: login(), destroy_instance(instance_ref=<ref>), logout(); a row with no recorded instance_ref gets destroy_instance(instance_ref=None), the keyed destroy |
| `reservation.updated` (devices removed from the reservation) | same as above, restricted to the ledger rows behind the removed devices |

Unlike the four physical-device contracts, a Hypervisor recipe is never invoked on
`reservation.created`: instance creation runs on the dedicated `provision_requested`
event, which only fires for a reservation that actually requested a dynamic instance.

### Context reference

There is no device row to build a create-time context from, so the Hypervisor context is
assembled differently from the other four contracts
(`services/execution/app/services/nats_consumer.py::_build_recipe_context`):

| Key | Description |
|---|---|
| `HERD_<field>` | one entry per field defined in the dynamic template's sections, valued from that field's `default` (template defaults stand in for field_data, since no device exists yet) |
| `HERD_hypervisor_endpoint` | the registered hypervisor's `endpoint` |
| `HERD_hypervisor_type` | the registered hypervisor's free-string `hypervisor_type` (e.g. `proxmox`, `vsphere`, `libvirt`) |
| `HERD_request_id` | the dynamic-instance ledger's per-request id (see Determinism below) |
| `HERD_reservation_id` | the booking reservation |
| `HERD_user_id` | the booking user |
| `HERD_secret_<key>` | one entry per key in the hypervisor's resolved secret value (fetched from the secrets service at `GET /internal/secrets/{id}/value`). Password-typed: these keys travel only in the sandbox's context temp file, never the child process environment, the same exclusion mechanism used for template password fields. |

These keys are for the calls that create and destroy an instance. A call on the device a
recipe created is a call like any other device's: a scheduled health poll, which such a
device gets when its dynamic template sets a poll interval, runs the recipe's `login`,
`status`, and `logout` with the keys of "Execution metadata" above and the instance's own
`field_data`, and with no `HERD_hypervisor_*`, `HERD_request_id`, or `HERD_secret_*` key.

Every key after the first row is written after the template fields. Inventory refuses a
dynamic template that adds a field named like one of them, and what a recipe receives for a
field stored with one before that rule is stated under "Execution metadata" above.

### Determinism contract

`HERD_request_id` is stable across NATS redelivery: it identifies one requested instance
for the lifetime of its dynamic-instance ledger row. `create_instance` MUST derive its
hypervisor-side resource name (VM name, tag, or whatever identity the hypervisor's API
uses) from `HERD_request_id`, not from a freshly generated value. The redelivery-safety
story for dynamic resources depends on it: if a create is redelivered after a NAK, the
recipe must land on the same instance the first attempt would have created, not a second
one. For the same reason, `destroy_instance` must be idempotent: a redelivered teardown,
or one whose instance is already gone, is success, not failure.

The same derivation is what lets teardown destroy an instance whose `instance_ref` HERD
never learned (issue #937). The ledger records `instance_ref` only after `create_instance`
returns it, so a create that touched the hypervisor and then failed, timed out under
`RECIPE_TIMEOUT_SECONDS`, or lost its process leaves a row with no handle. Teardown then
runs the KEYED destroy: `destroy_instance(instance_ref=None)` with `HERD_request_id` in the
context. The recipe MUST find the instance by its request-id-derived name and destroy it,
and MUST return success when no instance with that name exists. `create_instance` must
therefore be safe to kill at any point: whatever it left behind must carry the derived name.

The ledger row becomes DESTROYED only when that destroy reports success. A keyed destroy
that returns `{"success": False}` or raises leaves the row CREATING (or ACTIVE) as a
"may still exist" record, ACKs the event, and logs `dynamic_instance_keyed_destroy_failed`
(see `docs/TROUBLESHOOTING.md`). A recipe written before this rule that requires an
`instance_ref` lands there on every such teardown. Note the opposite risk too: a legacy
recipe that passes `None` straight into its hypervisor API and reads the resulting "not
found" as an already-absent success would let HERD retire a row whose instance still
exists. Upgrade such a recipe before relying on dynamic teardown.

There is no capability flag for this: the keyed destroy is part of the Hypervisor contract
for every recipe. AI-drafted recipes get a dry-run step for it,
`destroy_instance (no instance_ref)`, but understand what that step proves: under dry-run
a compliant recipe returns before any hypervisor lookup, so the step shows the recipe
accepts `instance_ref=None` without raising and answers with an explicit
`"success": true`. It cannot show that the recipe really finds the instance by its
derived name; that part is for the reviewing admin to read in the code.

### Timeout

Recipe actions (`login`, `create_instance`, `destroy_instance`, `logout`) run under
`RECIPE_TIMEOUT_SECONDS` (default 300s), not the standard `EXECUTION_TIMEOUT_SECONDS`
(default 30s) the four physical-device contracts use: a hypervisor create or destroy can
legitimately take minutes. `DRIVER_RLIMIT_CPU_SECONDS` (default 60s) is unaffected, since
waiting on a remote hypervisor API is wall-clock time, not CPU time.

### Return values

| Method | Required keys |
|---|---|
| login | `{"success": bool}` |
| logout | `{"success": bool}` |
| create_instance | `{"success": bool, "instance_ref": str, "field_data": dict}`; `success` must be present and true (a missing key is a failure here, unlike the physical contracts), and `instance_ref` must be a non-empty string, else the create counts as failed; `field_data` must be an object that can be sent as UTF-8 JSON (see "Returned field_data must be sendable" below) |
| destroy_instance | `{"success": bool}`; `success` must be present and true, as for create; with `instance_ref=None`, success means the request-id-named instance was destroyed or does not exist |
| status | `{"reachable": bool}`; `False` marks the device `DEGRADED` on a health poll (see "The `status` contract") |

### Returned field_data must be sendable

`field_data` is sent to inventory as UTF-8 JSON, so a `create_instance` whose
`field_data` is not an object, or holds, in any key or string at any depth, a surrogate
code point (a string decoded with `surrogateescape`, for example, whose byte that is
not UTF-8 becomes a low surrogate such as U+DCFF), or a number that is not finite (NaN,
Infinity, -Infinity), or nests objects and arrays more than 63 levels deep (the
`field_data` object itself is level 1; inventory refuses a deeper one, a bound well
under the 255 levels past which no answer for the device could be serialized), is a
failed create (issue #1835). The instance it reported is recorded
by its `instance_ref` before the check, so the event is dead-lettered on its first
delivery, the reservation fails with the reason `provisioning failed:
RecipeResultRefused`, and teardown destroys the instance by ref; the execution log
says whether a key or a value is wrong and what is wrong with it
(`dynamic_instance_create_field_data_refused`), and the create's run holds what the recipe
returned.
A missing `field_data` key, and a `field_data` of null, false, 0, an empty string, an
empty array, or an empty object, is sent as an empty object; a NUL or a large integer
is sent as given for inventory to judge. The package validator applies the same rule
to a drafted recipe's `create_instance`.

### Credentials in returned field_data

The `field_data` a `create_instance` call returns is passed to inventory's internal
device create as given. Inventory keeps keys the dynamic template does not declare
(unknown keys are allowed on that create), a key named like a reserved driver-context
name included: that is driver-produced data, not a template author's field, so it is
stored, and in the instance's later driver calls `build_context` writes its metadata over
it as "Execution metadata" above states. On a non-admin device read inventory masks the
keys the dynamic template declares as `password` fields, and a key that equals one of
them in another case (the same key upper-cased, the way the driver's environment names
a key, or case-folded). An update of the dynamic template that removes, renames, or
retypes one of its `password` fields is refused while an instance device of it exists,
and that update and the instance create wait for each other on the template, so a value
an instance stores under one of the template's `password` keys stays under a key the
template types as `password`. Any other
key, every key the template does not declare included, is
returned as stored to every account that can read the instance device and is copied into
the driver's environment. (On a device template the rule is the other way round: a stored key
the template does not define as a field of a known non-password type is masked and
withheld like a password field, `herd_common.field_masking`; such a key that the
template does not define at all is withheld from the environment by its own key only,
so a field the template defines under the same key in another case keeps its variable.)
Both rules need a template that names its fields: for one whose stored sections are
null, empty, or not sections of fields (INV-TPL-34), of either type, a non-admin read
answers none of the device's values (INV-RED-6) and none is copied into the driver's
environment. A recipe that produces a credential for the
instance (a generated root password, an API key, an SSH private key) must therefore
either:

- return it under a key the dynamic template declares as a `password` field, or
- store it through the secrets service and return no credential at all (at most a
  reference to the stored secret).

The run of a recipe step follows the same types: in its output, `field_data` holds
`***REDACTED***` for each value a non-admin device read masks, and for every value when the
template does not name its fields. A `field_data` that is not an object, or a returned value
that is not one, is `***REDACTED***` whole. This holds for every step and for a failed one,
and inventory is still sent what the recipe returned. Everything a step returns outside
`field_data` is stored as returned, so return no credential there.

Never return a credential under an undeclared key. No shipped recipe returns one; the
checked-in `mock_hypervisor` returns only `mgmt_address` and `image`, neither a credential
(issue #1056).

`login` is judged by the same rule as the physical contracts: a call that raises or whose
process fails, or a returned object whose `success` key is present and false, is a failed
login (a missing key counts as success). A failed login on create is a failed create (the
event is retried with the row left `CREATING`; `create_instance` does not run); on
teardown or the compensating destroy, `destroy_instance` does not run and the ledger row
stays live. `logout`'s result is recorded on its run row but changes nothing. A recipe
run row is `FAILED` whenever the call failed by this rule, so a returned
`{"success": false}` reads as `FAILED` in the run history (issue #1027).

`drivers/mock_hypervisor/` is the checked-in reference for this contract: a
hardware-free recipe that honors dry-run on every method, keys create-side
idempotency off `HERD_request_id`, derives the same name for a keyed destroy
(reporting `"keyed": true` in that result), and drives the live integration suite
(the analogue of `drivers/mock_l1`, `mock_l2`, and `mock_l3`).

## Generated recipes (AI-assisted authoring, issue #28)

When `AI_RECIPE_AUTHORING_ENABLED` is on, an admin can have the AI draft a
Hypervisor recipe package from a natural-language description (see
[AI_RECIPES.md](AI_RECIPES.md) for the flow). AI-drafted packages must satisfy
a STRICTER contract than hand-written ones, enforced by the execution
service's internal `POST /internal/validate-package` pipeline before the
draft is ever shown for review:

- `driver_metadata.json` must declare `supports_dry_run: true`, and every
  mutating method must honor `context["dry_run"]`: the validator executes the
  full lifecycle (`login`, `create_instance`, `status`, `destroy_instance`,
  the keyed `destroy_instance` with `instance_ref=None`, reported as the step
  `destroy_instance (no instance_ref)`, and `logout`) in the sandbox with
  `dry_run` set and a synthetic context, so a recipe that skips simulation, or
  raises or fails when called without an `instance_ref`, fails validation.
  `create_instance` and `destroy_instance` are judged by the execution
  consumer's own rule (the shared `app.services.recipe_result` predicates): an
  explicit `"success": true`, plus a non-empty string `instance_ref` and a
  sendable `field_data` from create, so a draft that validates green cannot fail
  every real provision on any of them. Every step must return an object (or nothing) and
  write only objects to its transcript, each nested at most 64 levels deep: a method
  that returns an array, a string, a number, or a boolean, or a transcript row that is
  not an object, fails its step, named by its JSON type, and so does an output or a
  row nested deeper, and a `config_schema()` nested deeper is left out of the report.
  An answer the service cannot read (an integer past Python's 4,300-digit limit, or
  nesting past its recursion limit) fails the step as an answer that is not JSON. The
  keyed step proves signature tolerance and result shape only, not
  that the recipe resolves the instance by name (see Determinism contract).
- Standard-library imports only: no `_deps/` vendoring, no
  `requirements.txt`. Package-local modules and the sandbox-provided
  `driver_transcript` helper are allowed (and `record_command` is
  encouraged; the transcript is what the reviewing admin reads).
- No inline credential string literals; credentials arrive only via the
  context under `password_keys`.
- Provenance: the metadata carries `generated_by` (model id), `draft_id`,
  and `generated_at`, injected by the service (not the model), so an
  uploaded recipe is auditable back to its drafting session.

Structural validation of an unapproved draft is AST-based and never imports
the package in the service process; everything that must execute the code
runs in the rlimit sandbox. The structural check is the same one the load
path (`validate_driver`) runs on every package (see Package structure); the
policy rules above apply to generated recipes only, and `_deps/` vendoring
remains available to human authors.

## Packaging quickstart

End-to-end: write a trivial `Management` driver, package it, upload it, wire it to a template, and run a method against a real device.

### 1. Project layout

```
my-driver/
  driver.py          # required, contains class Driver
  README.md          # optional
  requirements.txt   # optional; ignored unless the operator sets ALLOW_DRIVER_PIP_INSTALL=true
```

Only `driver.py` at the package root is required; the Driver class must be defined there, as a plain top-level `class Driver` statement.

### 2. Minimal `driver.py`

```python
# driver.py
class Driver:
    def __init__(self, context: dict):
        # Each template field arrives as HERD_<key>.
        self.ip = context.get("HERD_ip")
        self.login_name = context.get("HERD_login")
        self.password = context.get("HERD_password")

    def login(self) -> dict:
        # Connect and authenticate, to prove the device answers. The next call runs in a
        # new process, so configure and backup each open a session of their own.
        return {"success": True, "output": {"session": "opened"}}

    def logout(self) -> dict:
        return {"success": True, "output": {"session": "closed"}}

    def configure(self, **kwargs) -> dict:
        # kwargs are the device configuration. A driver with no config_schema() of
        # its own gets only the keys HERD's registry allows a Management device
        # (vlan, ip, hostname, description); HERD refuses any other key before
        # this method runs.
        return {"success": True, "output": {"applied": kwargs}}

    def backup(self) -> dict:
        return {"success": True, "output": {"backup_ref": "snap-1"}}

    def status(self) -> dict:
        return {"success": True, "reachable": True}
```

For a Management driver, every method other than `status` must return a dict shaped `{success: bool, output: dict | None, error: str | None}`. `status` follows the contract every connection type shares (see "The `status` contract" above): a top-level `reachable: bool`, with `success`, `output`, and `error` allowed beside it; `reachable: False` marks the device `DEGRADED` on a health poll. (Layer 1 and Layer 2 drivers follow their own return-value contracts: see the L1 and L2 return-value tables earlier in this document, where `status` returns `{reachable: bool}` and the action methods return `{success: bool}`.) A raised exception is caught by the sandbox and surfaced as `success: False` with a sanitized `error` (issue #840): only `driver raised <ExceptionClassName>`, never the raw exception text, since that text can carry hosts, paths, or credential-adjacent detail. A failure the driver itself RETURNS (rather than raises) keeps whatever message the driver put in `error`.

A Layer 2 Switch driver has one more thing to prove before you upload it: that a removal
touches only the VLAN it names (see the section of that name in the Layer 2 contract). Run
it through the checks in `drivers/layer2_contract.py`; HERD cannot check this at upload.

### 3. Package it

```bash
cd my-driver
zip -r my-driver.zip .
# or
tar czf my-driver.tar.gz .
```

Size cap: 10 MB by default (`DRIVER_MAX_SIZE_BYTES`).

### 4. Upload

In the admin UI: **Administration > Drivers > Upload Driver**. Fill in name (unique), description, connection type (`Management` for this example), and the archive file.

Or via API:

```bash
curl -sS -X POST "https://<host>/api/inventory/drivers" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -F "name=my-driver" \
  -F "description=Demo Management driver" \
  -F "connection_type=Management" \
  -F "file=@my-driver.zip"
```

### 5. Create a template pointing at the driver

**Templates > Create Template**, keep the type **Device**, fill in the vendor and model, which a device template needs, select your new driver from the **Driver** dropdown, add the field sections (`ip`, `login`, and `password` for the example above), save.

### 6. Create a device

**Administration > Add Device**, click **Add Device** to open the form, pick the template, fill in the field data, save.

### 7. Test-run a method

```bash
curl -sS -X POST "https://<host>/api/execution/execute" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "device_id": "<device-uuid>",
    "action": "status",
    "user_id": "<your-user-uuid>",
    "reservation_id": null
  }'
```

Only an admin or superadmin may run an action this way; the one exception is `configure`, which a user with a `manage` grant on the device may run too. `user_id` is a required field that this route ignores: the run is recorded under the account the token belongs to.

You should get back a run record with `status: SUCCESS` and your `{"success": true, "reachable": true}` output. Find it later via `GET /api/execution/runs/<run-id>`.

### 8. Iterate

Update `driver.py` and rebuild the archive as in step 3. The Drivers page has no control that replaces a driver's file (a row offers only **Download** and **Delete**, and the page has no edit form either); an admin replaces the file through the API route `PUT /api/inventory/drivers/{id}/file`, which keeps the driver's id, name, description, and connection type, so the templates that use it need no change. The page does not show a driver's id; read it from the list, `GET /api/inventory/drivers` (each entry in `items` carries `id` and `name`; the list is sorted by name and returns at most 50 entries unless `limit` is given, at most 500, and `skip` pages past them):

```bash
curl -sS -X PUT "https://<host>/api/inventory/drivers/<driver-id>/file" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -F "file=@my-driver.zip"
```

The only form field is `file`, a `.zip` or `.tar.gz` within the size cap of step 3. The route needs an admin or superadmin token (any other role gets 403 `Admin or superadmin role required`) and answers 200 with the driver's record, whose `filename`, `size_bytes`, and `sha256` now describe the new archive; `uploaded_by` names the replacing admin, and `supports_dry_run` and `supports_vrf` are read again from the new archive's `driver_metadata.json` (false when it is missing). A refused replace changes nothing: 422 for a file type, file name, or archive metadata the upload refuses, and 422 `File too large: max <N> bytes` for an archive over the cap (the same refusals as an upload); a request body more than `MAX_REQUEST_BODY_BYTES` (256 KiB by default) over the cap is refused first, with 413 `body_too_large`, before the token is read; 404 `Driver package not found` when the driver is gone, and 409 `Driver file was replaced by another request during this upload; this file was not applied, upload it again` when another replace committed first (upload again). The replace is INV-DRV-12 in `docs/specs/inventory.md`; its routes table lists the route's other rules.

Deleting the driver on the Drivers page and uploading the archive again is a second path only for a driver that no template references: a delete is refused with 409 `Cannot delete driver: templates still reference it` while any template uses it, and an upload creates a driver with a new id, which a template does not follow. For a driver in use, replace the file through the route above.

After a replace, the execution service sees the new SHA256 on the next call, downloads the package, and checks that the downloaded bytes hash to that SHA256 before it extracts anything; only then does the new version replace the cached one, whose directory is removed. So a cache entry is used only for the version its SHA256 names, and a run records the SHA256 of the bytes the loader extracted into the directory it ran from (issue #1821); a cache hit does not read that directory from disk again, so a change made to it by hand afterward is not detected. A load that fails, the check included, leaves the cached entry of the previous version as it was. Each load extracts into its own directory under the cache path, `<driver id>-<random hex>` (issue #1097), so two first loads of one driver at once never share or remove each other's files.

## Debugging tips

- **`TIMEOUT`**: your method took longer than `EXECUTION_TIMEOUT_SECONDS` (default 30). Raise it if the device is legitimately slow, or speed up the driver.
- **`FAILED` with `error` reading `driver load failed: DriverPackageError`**: the package failed the load's structural check, so it can never load as uploaded: no `driver.py` at the root, a `driver.py` that does not parse, no plain top-level `class Driver`, or a required method of its connection type missing (see Package structure). The execution service log line `Driver load failed on run <id>` names the reason, for example `driver.py must define a class named Driver` or `Driver class is missing required method: status`. Fix the package and replace the file through `PUT /api/inventory/drivers/{id}/file` (see step 8 of the Packaging quickstart).
- **`FAILED` with `error` reading `driver raised <ExceptionClassName>`**: the driver method raised (issue #840). The run row and any API response carry the class name only, and the execution service log (`docker compose logs execution`, or `make logs`) adds the run id, the device id, the method, and the length of the exception's message, not the message (CFG-SBX-13). To see what went wrong, have the method catch the exception and return `{"success": False, "error": <your own words>}`, which the run stores, or write the steps with `record_command`, which the run's transcript shows; or run the driver locally (below). For a recipe drafted with AI, the draft's validation report shows the message ([AI_RECIPES.md](AI_RECIPES.md); admins only, and off by default); no report is made for a package you wrote yourself. The most common cause is a credentials or network issue inside `login()`.
- **`FAILED` with `error` reading `driver load failed: <ExceptionClassName>`**: loading the driver package itself failed (bad archive, an archive past the extraction ceilings (`PackageLimitError`), a `driver.py` that does not parse, a missing `Driver` class or required method), not a method call. An import error inside the package is not a load failure: the load only parses `driver.py`, so it surfaces as `driver raised <ExceptionClassName>` on the first call. The class name is the one reading the archive or the download raised when there is one, else the load error's own. The execution service log line `Driver load failed on run <id>` names the same class. For a package that cannot be read, the line before it names the driver and holds the reader's class and the length of its message, with the line number for a `driver.py` that does not parse; for an archive past a ceiling it names the ceiling. Parse the file yourself (`python -m py_compile driver.py`) to see the message.
- **`FAILED` with `error` reading `driver load failed: DriverDigestMismatchError`**: the downloaded package did not hash to the SHA256 the device's template names, so nothing was extracted, cached, or run. The usual cause is a driver file replaced between execution's read of the device and its download; the next call reads the new SHA256 and loads. If it persists, the stored archive and the driver's recorded SHA256 disagree (storage edited by hand, a restored backup): replace the file again through `PUT /api/inventory/drivers/{id}/file` (see step 8 of the Packaging quickstart). The execution service log line names both digests. `driver load failed: DriverDigestInvalidError` means the record execution read carried no SHA256, or a value that is not 64 lowercase hexadecimal characters; the load is refused before anything is downloaded.
- **`FAILED` with `error` reading `execution failed: <ExceptionClassName>`**: something outside the driver failed while the run was in progress (for example a database error while recording the driver cache), so the run was closed as `FAILED` rather than left `PENDING` or `RUNNING`. The full text is in the execution service log line `Run <id> interrupted by <ExceptionClassName>`; retrying the run is safe.
- **A run that stays `RUNNING` or `PENDING` long after its driver call must have ended**: either the call was cut off (execution stopped, or the request was cancelled), or the driver answered and its result could not be stored for a minute (CFG-EXEC-25). In the second case the execution service log has a `run_result_not_stored` line with the run id and the status the driver's answer had. Nothing settles the row later and a retry refuses it: check the device, then start a new run.
- **`FAILED` with `error` reading `driver process exited with status N`**: the driver's child process failed without reporting a structured exception (for example it called `sys.exit(1)`, or died before the runner's handler ran). A child ended by a signal reads `driver killed by signal N (likely a resource limit)` instead, and one that ended itself with status 0 before it answered reads `driver process exited 0 without an answer`. The child's raw output is never stored either: the execution service log line for the run holds its length (CFG-SBX-13). Run the driver locally (below) to see it, or return an `error` of your own instead of ending the process.
- **Debugging locally**: run `python -c "from driver import Driver; d = Driver({...}); print(d.status())"` from the package dir, with `HERD_`-prefixed keys in the dict. Two things differ in the sandbox: `driver_transcript` is importable only there, so guard its import with a fallback `record_command` as the checked-in drivers do, and the resource limits, the timeout, and the container's network apply only there.

