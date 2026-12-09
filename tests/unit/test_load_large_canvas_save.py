"""The load test's large canvas save names the revision cabling last answered (#1813).

`tests/load/locustfile.py`'s `LargeCanvasSaver.save_large_canvas` sends the same body
on every save with a fixed-width `expected_revision` field (TOPO-EDIT-7), so the body
keeps its size. It names the revision a 200 answered, and, after a 409
`topology_changed` (a save cabling stored whose answer was lost), the 409's
`current_revision`, while still recording that request as a failure; any other answer
leaves the revision as it was. Importing locust patches the standard library with
gevent, so the locustfile is loaded in a child interpreter, as
`test_load_p95_budgets.py` does, and the task runs against a scripted client in place
of the stack. Limits: nothing is sent over the network, and the stack's own answers
are not checked here.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOAD_DIR = REPO / "tests" / "load"

_CHILD = textwrap.dedent(
    """
    import contextlib, importlib.util, json, sys, types

    load_dir, locustfile_path = sys.argv[1], sys.argv[2]
    sys.path.insert(0, load_dir)
    import locust  # patches the standard library before the locustfile imports ssl
    module_spec = importlib.util.spec_from_file_location("locustfile", locustfile_path)
    locustfile = importlib.util.module_from_spec(module_spec)
    sys.modules["locustfile"] = locustfile
    module_spec.loader.exec_module(locustfile)

    body = locustfile.LargeCanvasSaver._body
    named = {
        str(r): [len(locustfile._naming_revision(body, r)),
                 json.loads(locustfile._naming_revision(body, r))["expected_revision"]]
        for r in (0, 7, 2147483647)
    }

    answers = json.loads(sys.stdin.read())
    outcomes, sent = [], []

    class Answer:
        def __init__(self, status, payload):
            self.status_code, self._payload = status, payload

        def json(self):
            if self._payload is None:
                raise ValueError("not JSON")
            return self._payload

        def success(self):
            outcomes.append("success")

        def failure(self, message):
            outcomes.append("failure")

    class Client:
        @contextlib.contextmanager
        def put(self, url, data, **kwargs):
            sent.append([len(data), json.loads(data)["expected_revision"]])
            status, payload = answers.pop(0)
            yield Answer(status, payload)

    user = types.SimpleNamespace(
        _topology_id="t1", _revision=0, _body=body, headers={}, client=Client()
    )
    for _ in range(len(answers)):
        locustfile.LargeCanvasSaver.save_large_canvas(user)
    print(json.dumps({
        "size": len(body),
        "expected_size": locustfile.LARGE_CANVAS_BYTES,
        "named": named,
        "sent": sent,
        "outcomes": outcomes,
    }))
    """
)


def _changed(revision) -> dict:
    return {"detail": {"error": "topology_changed", "message": "m", "current_revision": revision}}


# (status, JSON body or None for a body that is not JSON), in the order answered.
ANSWERS = [
    (200, {"revision": 1}),
    # A save cabling stored whose answer was lost: the next one is refused.
    (409, _changed(3)),
    (200, {"revision": 4}),
    # The edit lock's 409 carries no error key; it names no revision to take.
    (409, {"detail": {"message": "in use", "reservations": []}}),
    (409, {"detail": "Stored canvas cannot be read", "current_revision": 9}),
    (409, {"detail": {"error": "something_else", "current_revision": 9}}),
    (502, None),
    (409, None),
    # A revision that does not fit the field, or is not a whole number, is not taken.
    (409, _changed(10**10)),
    (409, _changed(-1)),
    (409, _changed(True)),
    (409, _changed(5.0)),
    (409, _changed("5")),
    (200, {"revision": 5}),
]


def _run() -> dict:
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(LOAD_DIR), str(LOAD_DIR / "locustfile.py")],
        input=json.dumps(ANSWERS),
        capture_output=True,
        text=True,
        cwd=REPO,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_a_lost_save_answer_fails_one_request_and_the_next_save_names_the_409s_revision():
    result = _run()
    size = result["size"]
    assert size == result["expected_size"]
    # The field holds any revision cabling can store without changing the size.
    assert result["named"] == {r: [size, int(r)] for r in ("0", "7", "2147483647")}
    assert [length for length, _ in result["sent"]] == [size] * len(ANSWERS)
    assert [revision for _, revision in result["sent"]] == [0, 1, 3] + [4] * 11
    assert result["outcomes"] == ["success", "failure", "success"] + ["failure"] * 10 + ["success"]
