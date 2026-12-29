"""The OIDC sign-in load judges the flow table the same at any end of the run.

`tests/load/locustfile.py`'s `OidcLoginUser` run is ended by a time limit, so a begin can be
out when its user is stopped, and auth may or may not have written that begin's row.
`flow_table_problems` holds the rows between the begins answered and the begins sent. The
table below puts the end of the run at each side of both counts and plants each defect the
check is for; the other tests stop a user at each step of a begin and drive the listener
that reads the counts. Importing locust patches the standard library with gevent, so the
locustfile is loaded in a child interpreter, as `test_load_slow_driver_calls.py` does.
Limits: nothing is sent, Postgres is a fake that answers each query by its text, and what
a stack's auth writes is not checked here.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LOAD_DIR = REPO / "tests" / "load"
EXPIRED = 1000

_CHILD = textwrap.dedent(
    """
    import importlib.util, json, sys, types

    sys.path.insert(0, sys.argv[1])
    import gevent
    import locust  # patches the standard library before the locustfile imports ssl
    module_spec = importlib.util.spec_from_file_location("locustfile", sys.argv[2])
    locustfile = importlib.util.module_from_spec(module_spec)
    sys.modules["locustfile"] = locustfile
    module_spec.loader.exec_module(locustfile)
    run = locustfile._oidc_run

    class Answer:
        def __init__(self, status, location):
            self.status_code, self.headers = status, {"location": location}
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def success(self):
            pass
        failure = lambda self, why: None

    class Client:
        def __init__(self, begin):
            self.begin = begin
        def request(self, method, url, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return self.begin() if url.endswith("/oidc/login") else gevent.sleep(60)

    timeouts = []
    ISSUER = locustfile.OIDC_ISSUER + "/auth?redirect_uri=https%3A%2F%2Fherd%2Fcallback"

    def stopped(begin):
        run.update(sent=0, answered=0)
        user = gevent.spawn(locustfile._oidc_sign_in, Client(begin), "alice@oidc.example.com")
        gevent.sleep(0.05)
        user.kill()
        return [run["sent"], run["answered"]]

    def listened(case):
        run.update(sent=case["sent"], answered=case["answered"], started_at="t",
                   rows_before=case["rows_before"], problem=None)
        def psql(sql):
            if sql.startswith("DELETE"):
                return ""
            if "LIKE" in sql:
                return str(case["expired_left"])
            return str(case["created"] if "created_at >=" in sql else case["total"])
        locustfile._psql = psql
        logged = []
        locustfile.logger = types.SimpleNamespace(info=lambda *line: None, error=logged.append)
        environment = types.SimpleNamespace(process_exit_code=None)
        locustfile._oidc_quitting(environment)
        return [environment.process_exit_code, logged]

    cases = json.loads(sys.stdin.read())
    print(json.dumps({
        "expired": locustfile.EXPIRED_FLOW_ROWS,
        "problems": [locustfile.flow_table_problems(**case) for case in cases],
        "listened": [listened(case) for case in cases],
        "before_the_answer": stopped(lambda: gevent.sleep(60)),
        "after_the_answer": stopped(lambda: Answer(302, ISSUER)),
        "refused": stopped(lambda: Answer(302, "/login?sso_error=unavailable")),
        "timeouts": timeouts,
    }))
    """
)


def _case(sent=134, answered=134, created=134, rows_before=5, total=None, expired_left=0):
    if total is None:
        total = rows_before + created + expired_left
    return {
        "sent": sent,
        "answered": answered,
        "created": created,
        "rows_before": rows_before,
        "total": total,
        "expired_left": expired_left,
    }


def _held(total, sent, before=5):
    return f"the flow table holds {total} rows, more than {before} before plus {sent} begins sent"


# name: (counts, the problems the check must report)
CASES = {
    "no begin was out": (_case(), []),
    "one was out and its row was written": (_case(sent=135, created=135), []),
    "one was out and its row was not written": (_case(sent=135), []),
    "all five were out and three rows were written": (_case(sent=139, created=137), []),
    "old rows were pruned beside the planted ones": (_case(total=136), []),
    "an answered begin has no row": (
        _case(created=133),
        ["133 flow rows were created for 134 answered begins"],
    ),
    "an answered begin has no row while one is out": (
        _case(sent=135, created=133),
        ["133 flow rows were created for 134 answered begins"],
    ),
    "one begin wrote two rows": (
        _case(created=135),
        ["135 flow rows were created for 134 begins sent", _held(140, 134)],
    ),
    "every begin writes two rows while all five are out": (
        _case(sent=139, created=278),
        ["278 flow rows were created for 139 begins sent", _held(283, 139)],
    ),
    "one expired row is left": (
        _case(expired_left=1),
        ["1 of 1000 expired flow rows were not pruned", _held(140, 134)],
    ),
    "one older row is there that no begin wrote": (_case(total=140), [_held(140, 134)]),
}


@pytest.fixture(scope="module")
def answers():
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(LOAD_DIR), str(LOAD_DIR / "locustfile.py")],
        input=json.dumps([counts for counts, _ in CASES.values()]),
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HERD_LOAD_OIDC": "1"},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.parametrize("name", CASES)
def test_the_flow_table_is_judged_by_the_begins_sent_and_answered(answers, name):
    at = list(CASES).index(name)
    expected = CASES[name][1]
    assert answers["expired"] == EXPIRED
    assert answers["problems"][at] == expected
    assert answers["listened"][at] == [1 if expected else None, expected]


def test_a_begin_is_counted_sent_before_its_request_and_answered_after_it(answers):
    assert answers["before_the_answer"] == [1, 0]
    assert answers["after_the_answer"] == [1, 1]


def test_a_begin_answered_without_the_issuer_is_sent_and_not_answered(answers):
    assert answers["refused"] == [1, 0]


def test_a_request_with_no_answer_is_given_up_well_before_the_run_ends(answers):
    # Without a bound, a begin that hangs after its commit ends the run unreported,
    # and its row passes as that of a begin merely out.
    assert answers["timeouts"] == [10] * 4
