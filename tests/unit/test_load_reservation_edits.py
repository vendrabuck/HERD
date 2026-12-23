"""The load run's reservation tasks leave nothing booked, and time only real edits
(issue #2230).

`tests/load/locustfile.py` has one user, `ReservationEditor`, that books three devices,
edits the booking, and releases it, and `ReservationUser` has two tasks that book and
release. These tests run those tasks on real locust objects (an `Environment`, its local
runner's stats, the user's own HTTP session) against a stub of the four routes they call,
served in the same child process, so gevent's monkey patching never touches this one.
They pin, without a stack:

- a task that ends by itself, one whose edit is refused, answered wrongly, or raises, and
  one stopped in the middle all release what they booked; a task stopped while its
  create is being answered does too, for each task that books;
- a stopped edit task ends early instead of making its other edits;
- a stopped task whose request is never answered is cut off after STOP_WAIT_SECONDS, with
  an error in the log, and the stop ends: the booking is released when the release is
  answered, and stays booked when that is not answered either;
- the editor is always exactly one user;
- the counts by row: every made edit under its own name, a refusal because the device is
  held (the 409 of a window conflict, the 400 of a device that is not available) under
  `[edit refused]` and no failure; any other status, those two statuses with another
  detail, and a 200 that does not show the edit are failures;
- the devices the editor books: free, exclusive, physical, from past the first hundred of
  the list when there are any, and never a `DeviceConfigUser`'s.

What they do NOT prove: what the real routes answer (the stub repeats the two refusals of
RES-PATCH-4 and RES-PATCH-9 as `services/reservations` words them), how many edits a real
run makes, or that a killed locust process leaves nothing (it cannot).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LOCUSTFILE = REPO / "tests" / "load" / "locustfile.py"

DEVICES = "PATCH /api/reservations/[id] [edit devices]"
END_TIME = "PATCH /api/reservations/[id] [edit end time]"
REFUSED = "PATCH /api/reservations/[id] [edit refused]"
RELEASE = "PUT /api/reservations/[id]/release"
ROUNDS = 4
# A stop that hangs fails its test after this many seconds. A stop whose request is never
# answered takes 0.5 s when the release is answered and 1 s when it is not.
STOP_ENDS_WITHIN = 30

_CHILD = textwrap.dedent(
    """
    import importlib.util, json, logging, sys

    spec = json.loads(sys.stdin.read())
    sys.path.insert(0, spec["load_dir"])
    import locust
    import gevent
    from gevent.event import Event
    from gevent.pywsgi import WSGIServer
    from locust.env import Environment

    module_spec = importlib.util.spec_from_file_location("locustfile", spec["locustfile"])
    locustfile = importlib.util.module_from_spec(module_spec)
    sys.modules["locustfile"] = locustfile
    module_spec.loader.exec_module(locustfile)

    errors = []
    log = logging.Handler(logging.ERROR)
    log.emit = lambda record: errors.append(record.getMessage())
    locustfile.logger.addHandler(log)


    class Stub:
        \"\"\"The routes the tasks call, for one case.\"\"\"

        def __init__(self, case):
            self.case, self.live, self.edits, self.booked = case, {}, 0, []
            # The request a stop case holds: `reached` when it arrives, answered once
            # `answer` is set. An `unanswered` one is held too, and `answer` is then set
            # only after the case's results are read.
            self.reached, self.answer = Event(), Event()

        def hold(self, what):
            if self.case.get("stop_during") == what:
                self.reached.set()
                self.answer.wait()
            elif what in self.case.get("unanswered", ()):
                self.answer.wait()

        def __call__(self, environ, start_response):
            length = int(environ.get("CONTENT_LENGTH") or 0)
            body = json.loads(environ["wsgi.input"].read(length) or b"null") if length else None
            status, answer = self.route(environ["REQUEST_METHOD"], environ["PATH_INFO"], body)
            data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            start_response(f"{status} X", [("Content-Type", "application/json")])
            return [data]

        def route(self, method, path, body):
            if path == "/api/auth/login":
                return 200, {"access_token": "t"}
            if path == "/api/inventory/devices":
                return 200, {"items": self.case["devices"]}
            if method == "GET":
                return 200, {"items": []}
            if method == "POST":
                # Booked before the answer leaves, as the service commits first.
                key = f"r{len(self.booked)}"
                self.booked.append(body["device_ids"])
                self.live[key] = {"device_ids": body["device_ids"], "end_time": body["end_time"]}
                self.hold("create")
                return 201, {"id": key}
            key = path.split("/")[3]
            if method == "PUT":
                self.hold("release")
                self.live.pop(key, None)
                return 200, {}
            self.edits += 1
            if self.edits == 3:
                self.hold("third edit")
                if key not in self.live:
                    return 404, {"detail": "released while this edit was held"}
            status, detail = self.case.get("answers", {}).get(str(self.edits), (200, None))
            if status != 200:
                return status, {"detail": detail}
            if detail == "not json":
                return 200, b"<html>"
            if detail != "not shown":
                self.live[key].update(body)
            return 200, self.live[key]


    results = {}
    for case in spec["cases"]:
        stub = Stub(case)
        server = WSGIServer(("127.0.0.1", 0), stub, log=None)
        server.start()
        user_class = getattr(locustfile, case["user"])
        user_class.ROUND_PAUSE_SECONDS = 0
        # Short only where the wait must run out; elsewhere no slow host may reach it.
        unanswered = case.get("unanswered", ())
        locustfile.STOP_WAIT_SECONDS = 0.5 if unanswered else 60
        errors.clear()
        stop_ended = None
        user_class.host = f"http://127.0.0.1:{server.server_port}"
        env = Environment(user_classes=[user_class])
        env.create_local_runner()
        user = user_class(env)
        user.on_start()
        task = gevent.spawn(getattr(user, case["task"]))
        if "stop_during" in case:
            assert stub.reached.wait(30), "the request to stop in never came"
            stop = gevent.spawn(task.kill)  # how locust stops a user: GreenletExit
            with gevent.Timeout(5, False):
                while not (user.stopping or task.dead):
                    gevent.sleep(0)
            if not unanswered:
                stub.answer.set()
            stop.join(spec["stop_ends_within"])
            stop_ended = stop.ready()
            if unanswered and "release" not in unanswered:
                # The release may still be on its way on a slow host.
                with gevent.Timeout(30, False):
                    while ("/api/reservations/[id]/release", "PUT") not in env.stats.entries:
                        gevent.sleep(0.01)
        else:
            task.join()
        results[case["id"]] = {
            "live": sorted(stub.live),
            "booked": stub.booked,
            "pool": getattr(user, "_pool", None),
            "edits": stub.edits,
            "fixed_count": user_class.fixed_count,
            "stop_ended": stop_ended,
            "errors": list(errors),
            "raised": type(task.exception).__name__ if task.exception else None,
            "rows": {
                f"{e.method} {e.name}": [e.num_requests, e.num_failures]
                for e in env.stats.entries.values()
            },
        }
        stub.answer.set()
        server.stop()
    print(json.dumps(results))
    """
)


def _device(n: int, **changes) -> dict:
    return {
        "id": f"d{n}",
        "name": f"device-{n}",
        "status": "AVAILABLE",
        "exclusive": True,
        "topology_type": "PHYSICAL",
        **changes,
    }


_LIST = [_device(n) for n in range(110)]
_CONFLICT = "Time conflict: devices ['d105'] already reserved in the requested window"
_NOT_AVAILABLE = "The following devices are not available: device-105"
_ODD_LIST = [
    *(_device(n) for n in range(100)),
    _device(100, status="RESERVED"),
    _device(101, exclusive=False),
    _device(102, topology_type="CLOUD"),
    _device(103, name="load-cfg-1a2b3c4d"),
    *(_device(n) for n in range(104, 108)),
]

_EDITOR = {"user": "ReservationEditor", "task": "book_edit_and_release", "devices": _LIST}
_UNANSWERED = {
    "unanswered-edit": ["third edit"],
    "unanswered-edit-and-release": ["third edit", "release"],
}
_CASES = [
    {"id": "whole", **_EDITOR},
    # Edits 1, 3, 5, 7 change the devices; 2, 4, 6, 8 the end time.
    {
        "id": "held",
        **_EDITOR,
        "answers": {"1": [409, _CONFLICT], "3": [400, _NOT_AVAILABLE], "4": [409, _CONFLICT]},
    },
    {
        "id": "unexpected",
        **_EDITOR,
        "answers": {
            "1": [409, "Reservation changed status during the update (ACTIVE to CANCELLED)"],
            "2": [400, "Cannot update a CANCELLED reservation"],
            "3": [500, "boom"],
            "4": [409, {"error": "Time conflict: devices "}],
            "5": [200, "not shown"],
            "6": [200, "not shown"],
            "7": [422, _CONFLICT],
        },
    },
    {"id": "raises", **_EDITOR, "answers": {"3": [200, "not json"]}},
    {"id": "stopped-in-an-edit", **_EDITOR, "stop_during": "third edit"},
    {"id": "stopped-in-the-create", **_EDITOR, "stop_during": "create"},
    {"id": "odd-devices", **_EDITOR, "devices": _ODD_LIST},
    {"id": "few-devices", **_EDITOR, "devices": _LIST[:6]},
    {"id": "too-few-devices", **_EDITOR, "devices": _LIST[:3]},
    *(
        {
            "id": f"{task}-stopped-in-the-create",
            "user": "ReservationUser",
            "task": task,
            "devices": _LIST,
            "stop_during": "create",
        }
        for task in ("create_and_release", "create_and_release_several")
    ),
    *(
        {"id": key, **_EDITOR, "stop_during": "third edit", "unanswered": requests}
        for key, requests in _UNANSWERED.items()
    ),
]


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    spec = {
        "load_dir": str(LOCUSTFILE.parent),
        "locustfile": str(LOCUSTFILE),
        "stop_ends_within": STOP_ENDS_WITHIN,
        "cases": _CASES,
    }
    result = subprocess.run(
        [sys.executable, "-c", _CHILD],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        timeout=180,
        cwd=tmp_path_factory.mktemp("edits"),
        env={**os.environ, "HERD_LOAD_OIDC": ""},
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


_NO_RELEASE = ("too-few-devices", "unanswered-edit-and-release")


@pytest.mark.parametrize("case", [c["id"] for c in _CASES if c["id"] not in _NO_RELEASE])
def test_every_way_out_of_a_booking_task_releases_what_it_booked(results, case):
    assert len(results[case]["booked"]) == 1
    assert results[case]["live"] == []
    assert results[case]["rows"][RELEASE] == [1, 0]


def test_a_whole_task_makes_every_round_of_edits_under_their_own_names(results):
    rows = results["whole"]["rows"]
    assert (rows[DEVICES], rows[END_TIME]) == ([ROUNDS, 0], [ROUNDS, 0])
    assert rows["GET /api/reservations/"] == [ROUNDS, 0]
    assert rows["POST /api/reservations/ [create several]"] == [1, 0]
    assert REFUSED not in rows
    assert results["whole"]["raised"] is None


def test_a_refusal_for_a_held_device_is_no_failure_and_no_edit(results):
    rows = results["held"]["rows"]
    assert rows[REFUSED] == [3, 0]
    assert (rows[DEVICES], rows[END_TIME]) == ([ROUNDS - 2, 0], [ROUNDS - 1, 0])


def test_any_other_answer_to_an_edit_is_a_failure(results):
    rows = results["unexpected"]["rows"]
    assert REFUSED not in rows
    assert (rows[DEVICES], rows[END_TIME]) == ([ROUNDS, 4], [ROUNDS, 3])


def test_an_edit_that_raises_ends_the_task_with_the_exception(results):
    assert results["raises"]["raised"] == "JSONDecodeError"
    assert results["raises"]["edits"] == 3


def test_a_stopped_edit_task_ends_after_the_round_it_is_in(results):
    stopped = results["stopped-in-an-edit"]
    assert stopped["edits"] == 4
    assert results["stopped-in-the-create"]["edits"] == 0


@pytest.mark.parametrize("case", _UNANSWERED)
def test_a_stop_ends_and_logs_an_error_when_a_request_is_never_answered(results, case):
    assert results[case]["stop_ended"] is True
    assert [e.split(" did not end")[0] for e in results[case]["errors"]] == [
        "book_edit_and_release"
    ]
    assert results[case]["edits"] == 3


def test_a_release_that_is_never_answered_leaves_the_booking(results):
    """What the stop cannot do: the booking then ends by itself after its window."""
    assert results["unanswered-edit-and-release"]["live"] == ["r0"]


def test_only_an_unanswered_request_is_logged_as_an_error(results):
    assert {case for case in results if results[case]["errors"]} == set(_UNANSWERED)


def test_the_editor_is_always_exactly_one_user(results):
    """Its steady number of edits rests on it (tests/load/p95_budgets.py)."""
    assert results["whole"]["fixed_count"] == 1


def test_the_editor_books_free_exclusive_physical_devices_past_the_first_hundred(results):
    """The pool is compared whole: which three of it a task books is random."""
    pools = {case: results[case]["pool"] for case in results}
    assert pools["whole"] == [f"d{n}" for n in range(100, 110)]
    assert pools["odd-devices"] == ["d104", "d105", "d106", "d107"]
    assert pools["few-devices"] == [f"d{n}" for n in range(6)]
    assert set(results["whole"]["booked"][0]) <= set(pools["whole"])
    assert results["too-few-devices"]["booked"] == []
