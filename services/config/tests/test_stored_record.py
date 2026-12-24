"""Which stored password record a stack signs in with, and which sessions hold.

OPS-CONFIG-39: a stored record stands when a person chose its password. The
development default's stands only where the environment passes that value, a generated
one gives way to a CONFIG_ADMIN_PASSWORD other than that default, and the default itself
takes no record's place. OPS-CONFIG-40: a session belongs to the record it was opened
with and ends when that record is replaced.

`_start` is one start of the service on the same data directory: the app's own
lifespan, with the environment that start mode passes and nothing kept from the
process before it.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import app.auth as auth_module
import app.login_limits as login_limits
import jwt
import pytest
from app import config_store
from app.main import app, lifespan
from httpx import ASGITransport, AsyncClient

DEFAULT = config_store.DEVELOPMENT_DEFAULT
OWN = "operator-chosen-1"
OTHER = "operator-chosen-2"
PAGE = "chosen-on-the-page"
GENERATED = "generated-earlier-value"
FRESH = "generated-now-value"
NOT_UTF8 = "abc\udcff"
ENDED = {"detail": "This session has ended; sign in again"}
CHANGE_FIRST = {"detail": "Change the config password before modifying or applying configuration"}
VALUES = {
    "AUTH_SECRET_KEY": "a-long-random-test-secret-value-0123456789",
    "INTERNAL_API_TOKEN": "tok123",
}


@pytest.fixture(autouse=True)
def quick_and_fixed(monkeypatch):
    """Cheap hashes, a known generated value, and no login wait."""
    monkeypatch.setattr(config_store, "BCRYPT_ROUNDS", 4)
    monkeypatch.setattr(config_store.secrets, "token_urlsafe", lambda n=24: FRESH)

    class NeverWaits(login_limits.LoginLimiter):
        def retry_after(self, source):
            return None

    monkeypatch.setattr(login_limits, "LIMITER", NeverWaits())


def _write(record: object) -> None:
    Path(config_store.AUTH_FILE).write_text(json.dumps(record))


def _record(value: str, changed: object) -> dict:
    return {"password_hash": config_store._hash_password(value), "password_changed": changed}


def _set_variable(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("CONFIG_ADMIN_PASSWORD", raising=False)
    else:
        monkeypatch.setenv("CONFIG_ADMIN_PASSWORD", value)


@asynccontextmanager
async def _start(monkeypatch, variable: str | None, session_secret: str | None = None):
    _set_variable(monkeypatch, variable)
    monkeypatch.setattr(config_store, "_judged", None)
    monkeypatch.setattr(
        auth_module, "_CONFIG_SESSION_SECRET", session_secret or os.urandom(32).hex()
    )
    async with (
        lifespan(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _signs_in(client, value: str) -> bool:
    answer = await client.post("/login", json={"password": value})
    assert answer.status_code in (200, 401)
    return answer.status_code == 200


async def _session(client, value: str) -> dict:
    answer = await client.post("/login", json={"password": value})
    assert answer.status_code == 200, answer.text
    return {"Authorization": f"Bearer {answer.json()['token']}"}


def _resets(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage() in RESET_LINES.values()]


RESET_LINES = config_store.SIGN_IN_RESET_LOGS

# -- The stored record by the environment (OPS-CONFIG-39) -------------------------
#
# Production passes "" when nothing is set; development passes the default; either
# passes an operator's value. Each cell: the one value that signs in (None: nothing
# does), whether it counts as chosen, and what replaced the stored record, if anything.

RECORDS = {
    "no_file": None,
    "development_default": (DEFAULT, True),
    "development_default_unchanged": (DEFAULT, False),
    "development_default_no_flag": (DEFAULT, None),
    "generated": (GENERATED, False),
    "operators_own": (OWN, True),
    "chosen_on_the_page": (PAGE, True),
}
ENVIRONMENTS = {
    "production_unset": "",
    "absent": None,
    "development": DEFAULT,
    "own_value": OWN,
    "another_own_value": OTHER,
    "not_utf8": NOT_UTF8,
}


def _expected(record: str, environment: str):
    value = ENVIRONMENTS[environment]
    unset = not value
    stored = RECORDS[record]
    if stored is None:
        if value == NOT_UTF8:
            return None, False, None
        return (FRESH, False, None) if unset else (value, True, None)
    if record in ("operators_own", "chosen_on_the_page"):
        return stored[0], True, None
    if record == "generated" and (unset or value == DEFAULT):
        return GENERATED, False, None
    if value == DEFAULT:
        # Each record left holds the default; only the JSON true counts as chosen.
        return DEFAULT, stored[1] is True, None
    if value == NOT_UTF8:
        return None, False, None
    return (FRESH, False, "generated") if unset else (value, True, "variable")


@pytest.mark.parametrize("configured", [False, True], ids=["no_config_json", "config_json"])
@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("record", RECORDS)
async def test_the_stored_record_by_the_environment(
    record, environment, configured, monkeypatch, caplog
):
    if RECORDS[record] is not None:
        _write(_record(*RECORDS[record]))
    if configured:
        Path(config_store.CONFIG_FILE).write_text(json.dumps(VALUES))
    before = _stored_text()
    value, chosen, replaced_by = _expected(record, environment)

    async with _start(monkeypatch, ENVIRONMENTS[environment]) as client:
        status = (await client.get("/status")).json()
        for candidate in (DEFAULT, OWN, OTHER, PAGE, GENERATED, FRESH):
            assert await _signs_in(client, candidate) is (candidate == value), candidate

    assert status == {"configured": configured, "password_changed": chosen}
    assert _resets(caplog) == ([RESET_LINES[replaced_by]] if replaced_by else [])
    if value is None or (RECORDS[record] is not None and replaced_by is None):
        assert _stored_text() == before
    if configured:
        assert json.loads(Path(config_store.CONFIG_FILE).read_text()) == VALUES


def _stored_text() -> str | None:
    path = Path(config_store.AUTH_FILE)
    return path.read_text() if path.exists() else None


@pytest.mark.parametrize("variable", ["", OWN, DEFAULT], ids=["unset", "own", "default"])
@pytest.mark.parametrize(
    "content",
    [
        "{bad",
        "[1]",
        '{"password_changed": false}',
        '{"password_hash": 7, "password_changed": false}',
    ]
    + ['{"password_hash": "garbage", "password_changed": false}']
    + ['{"password_hash": "\\ud800", "password_changed": false}'],
)
async def test_a_record_with_no_usable_hash_is_left_for_the_operator(
    content, variable, monkeypatch, caplog
):
    Path(config_store.AUTH_FILE).write_text(content)
    async with _start(monkeypatch, variable) as client:
        for candidate in (DEFAULT, OWN, FRESH):
            assert not await _signs_in(client, candidate)
    assert _stored_text() == content
    assert _resets(caplog) == []


# -- Two starts over one volume, through the routes --------------------------------


async def test_starts_in_turn_over_one_volume(monkeypatch, caplog):
    async with _start(monkeypatch, DEFAULT) as client:
        assert (await client.get("/status")).json()["password_changed"] is True
        assert await _signs_in(client, DEFAULT)
    async with _start(monkeypatch, "") as client:
        # The record is settled at the start, before anything is asked of the service.
        assert _resets(caplog) == [RESET_LINES["generated"]]
        assert not await _signs_in(client, DEFAULT)
        headers = await _session(client, FRESH)
        save = await client.put("/settings", json={"values": VALUES}, headers=headers)
        assert (save.status_code, save.json()) == (403, CHANGE_FIRST)
    # The operator sets a value of their own: it takes the generated one's place.
    async with _start(monkeypatch, OWN) as client:
        assert _resets(caplog) == [RESET_LINES["generated"], RESET_LINES["variable"]]
        assert not await _signs_in(client, FRESH)
        headers = await _session(client, OWN)
        save = await client.put("/settings", json={"values": VALUES}, headers=headers)
        assert save.status_code == 200
    # Back to development: the operator's value stays theirs.
    async with _start(monkeypatch, DEFAULT) as client:
        assert await _signs_in(client, OWN)
        assert not await _signs_in(client, DEFAULT)


async def test_a_generated_password_stays_where_the_default_is_passed(monkeypatch, caplog):
    async with _start(monkeypatch, "") as client:
        assert await _signs_in(client, FRESH)
    stored = _stored_text()
    async with _start(monkeypatch, DEFAULT) as client:
        assert not await _signs_in(client, DEFAULT)
        headers = await _session(client, FRESH)
        save = await client.put("/settings", json={"values": VALUES}, headers=headers)
        assert (save.status_code, save.json()) == (403, CHANGE_FIRST)
    assert _stored_text() == stored
    assert _resets(caplog) == []
    # With the file removed, the next use stores the default this stack passes.
    async with _start(monkeypatch, DEFAULT) as client:
        os.remove(config_store.AUTH_FILE)
        assert await _signs_in(client, DEFAULT)
    # A value of the operator's own takes a generated one's place under either start.
    _write(json.loads(stored))
    async with _start(monkeypatch, OWN) as client:
        assert await _signs_in(client, OWN)
        assert _resets(caplog) == [RESET_LINES["variable"]]


@pytest.mark.parametrize(
    ("variable", "signs_in"),
    [
        (f" {DEFAULT}\t", DEFAULT),  # surrounding white space is not part of the value
        (f"{DEFAULT}x", f"{DEFAULT}x"),
        (f"x{DEFAULT}", f"x{DEFAULT}"),
        (DEFAULT.upper(), DEFAULT.upper()),
        ("  ", FRESH),
    ],
    ids=["padded", "longer", "prefixed", "upper_case", "blank"],
)
async def test_only_the_exact_default_in_the_environment_passes_it(variable, signs_in, monkeypatch):
    _write(_record(DEFAULT, True))
    async with _start(monkeypatch, variable) as client:
        for candidate in {DEFAULT, variable, variable.strip(), FRESH} - {"", "  "}:
            assert await _signs_in(client, candidate) is (candidate == signs_in), candidate


async def test_a_password_chosen_on_the_page_survives_every_later_start(monkeypatch, caplog):
    async with _start(monkeypatch, DEFAULT) as client:
        headers = await _session(client, DEFAULT)
        change = await client.post("/change-password", json={"new_password": PAGE}, headers=headers)
        assert change.status_code == 200
    for variable in ("", OWN, DEFAULT, None):
        async with _start(monkeypatch, variable) as client:
            assert await _signs_in(client, PAGE)
            assert not await _signs_in(client, DEFAULT)
    assert _resets(caplog) == []


async def test_a_record_that_does_not_stand_signs_nobody_in_on_a_read_only_directory(monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root passes every access check")
    _write(_record(DEFAULT, True))
    before = _stored_text()
    mode = stat.S_IMODE(os.stat(config_store.DATA_DIR).st_mode)
    os.chmod(config_store.DATA_DIR, 0o555)
    try:
        async with _start(monkeypatch, "") as client:
            login = await client.post("/login", json={"password": DEFAULT})
            assert (login.status_code, login.json()) == (
                503,
                {"detail": config_store.DATA_DIR_NOT_WRITABLE_DETAIL},
            )
            assert (await client.get("/status")).json()["password_changed"] is False
    finally:
        os.chmod(config_store.DATA_DIR, mode)
    assert _stored_text() == before


# -- The log line, and the cost of a read ------------------------------------------


@pytest.mark.parametrize("variable", ["", OWN], ids=["generated", "variable"])
async def test_a_replacement_is_logged_once_and_quotes_nothing(variable, monkeypatch, caplog):
    stored = _record(DEFAULT, True)
    _write(stored)
    async with _start(monkeypatch, variable) as client:
        for _ in range(3):
            await client.get("/status")
        await _signs_in(client, DEFAULT)
    [line] = _resets(caplog)
    [record] = [r for r in caplog.records if r.getMessage() == line]
    assert (record.levelno, record.args) == (logging.WARNING, ())
    fresh = json.loads(_stored_text())
    for private in (DEFAULT, OWN, FRESH, stored["password_hash"], fresh["password_hash"]):
        assert private not in line


@pytest.mark.parametrize("stored", [PAGE, DEFAULT], ids=["another", "the_default"])
@pytest.mark.parametrize("writable", [True, False], ids=["writable", "read_only"])
async def test_each_stored_hash_is_compared_with_the_default_once(stored, writable, monkeypatch):
    if os.geteuid() == 0 and not writable:
        pytest.skip("root passes every access check")
    record = _record(stored, True)
    _write(record)
    compared = []
    real = config_store.bcrypt.checkpw
    monkeypatch.setattr(
        config_store.bcrypt, "checkpw", lambda *a: compared.append(a[1].decode()) or real(*a)
    )
    mode = stat.S_IMODE(os.stat(config_store.DATA_DIR).st_mode)
    os.chmod(config_store.DATA_DIR, mode if writable else 0o555)
    try:
        async with _start(monkeypatch, "") as client:
            for _ in range(5):
                await client.get("/status")
    finally:
        os.chmod(config_store.DATA_DIR, mode)
    assert compared.count(record["password_hash"]) == 1
    assert len(compared) == len(set(compared))


def test_two_judgments_at_once_each_answer_for_their_own_hash(monkeypatch):
    chosen = config_store._hash_password(PAGE)
    default = config_store._hash_password(DEFAULT)
    assert config_store._is_development_default(chosen) is False

    class JudgedMeanwhile(str):
        """The other thread's judgment ends while this hash is looked up."""

        def __ne__(self, other):
            assert config_store._is_development_default(default) is True
            return str(self) != str(other)

        __hash__ = str.__hash__

    assert config_store._is_development_default(JudgedMeanwhile(chosen)) is False


async def test_a_record_put_there_while_the_service_runs_is_judged_on_the_next_read(monkeypatch):
    _write(_record(PAGE, True))
    async with _start(monkeypatch, "") as client:
        assert await _signs_in(client, PAGE)
        _write(_record(DEFAULT, True))
        assert not await _signs_in(client, DEFAULT)
        assert await _signs_in(client, FRESH)


# -- The development default as a new password (OPS-CONFIG-8) ----------------------


@pytest.mark.parametrize(
    ("variable", "status"), [("", 422), (OWN, 422), (DEFAULT, 200)], ids=["unset", "own", "passed"]
)
async def test_the_development_default_is_a_new_password_only_where_it_is_passed(
    variable, status, monkeypatch
):
    _write(_record(PAGE, True))
    async with _start(monkeypatch, variable) as client:
        headers = await _session(client, PAGE)
        before = _stored_text()
        answer = await client.post(
            "/change-password", json={"new_password": DEFAULT}, headers=headers
        )
        assert answer.status_code == status
        if status == 422:
            assert answer.json() == {"detail": "Password must not be the development default"}
            assert _stored_text() == before
            assert await _signs_in(client, PAGE)
        else:
            assert await _signs_in(client, DEFAULT)


# -- One writer at a time, and a stop in the middle --------------------------------


@pytest.mark.parametrize("stored", [None, (DEFAULT, True)], ids=["no_file", "default"])
def test_a_start_that_waited_for_another_takes_the_record_it_stored(stored, monkeypatch, caplog):
    """The second of two starts reads again once it holds the lock, so it generates
    nothing and logs nothing."""
    if stored:
        _write(_record(*stored))
    _set_variable(monkeypatch, "")
    first_read = threading.Event()
    real = config_store._read_auth
    answers = []

    def reading():
        auth = real()
        first_read.set()
        return auth

    monkeypatch.setattr(config_store, "_read_auth", reading)
    waiting = threading.Thread(target=lambda: answers.append(config_store.load_auth()))
    winner = _record(GENERATED, False)
    with config_store._auth_file_lock():
        waiting.start()
        assert first_read.wait(30)
        config_store._save_auth(winner)
    waiting.join(30)
    assert answers == [winner]
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_processes_starting_at_once_store_and_log_one_generated_value(tmp_config_dir):
    _write(_record(DEFAULT, True))
    code = (
        "import sys; from app import config_store as s; sys.stdin.readline(); "
        "s.settle_stored_record(); print(s.load_auth()['password_hash'])"
    )
    env = {**os.environ, "HERD_CONFIG_DATA_DIR": tmp_config_dir, "CONFIG_ADMIN_PASSWORD": ""}
    root = Path(config_store.__file__).parents[1]
    running = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=root,
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(4)
    ]
    for process in running:
        process.stdin.write("go\n")
        process.stdin.flush()
    finished = [process.communicate(timeout=120) for process in running]
    assert [process.returncode for process in running] == [0] * 4, finished
    hashes = {out.strip() for out, _ in finished}
    assert hashes == {json.loads(_stored_text())["password_hash"]}
    logged = "".join(err for _, err in finished)
    assert logged.count("generated a one-time config-page password") == 1
    assert logged.count(RESET_LINES["generated"]) == 1
    assert sorted(os.listdir(tmp_config_dir)) == ["config_auth.json"]


def test_a_new_record_is_for_the_services_user_alone_and_a_replaced_one_keeps_its_mode():
    config_store.load_auth()
    assert stat.S_IMODE(os.stat(config_store.AUTH_FILE).st_mode) == 0o600
    os.chmod(config_store.AUTH_FILE, 0o644)
    config_store.store_chosen_record(PAGE)
    assert stat.S_IMODE(os.stat(config_store.AUTH_FILE).st_mode) == 0o644


def test_a_directory_that_cannot_be_locked_still_takes_the_record(monkeypatch):
    def refuse(*_args):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(config_store.fcntl, "flock", refuse)
    _write(_record(DEFAULT, True))
    _set_variable(monkeypatch, OWN)
    assert config_store.verify_password(OWN)
    assert not config_store.verify_password(DEFAULT)


def test_the_record_is_on_disk_before_it_takes_the_files_place(monkeypatch):
    steps = []
    for name in ("fsync", "replace"):
        real = getattr(os, name)
        monkeypatch.setattr(
            config_store.os, name, lambda *a, _n=name, _r=real: steps.append(_n) or _r(*a)
        )
    config_store.load_auth()
    assert steps == ["fsync", "replace"]


async def test_a_start_stopped_before_the_record_is_replaced_leaves_the_next_one_whole(
    monkeypatch, caplog
):
    _write(_record(DEFAULT, True))
    before = _stored_text()
    os.chmod(config_store.AUTH_FILE, 0o640)

    class Stopped(BaseException):
        pass

    def stop(*_args):
        raise Stopped

    with monkeypatch.context() as patch:
        patch.setattr(config_store.os, "replace", stop)
        _set_variable(patch, "")
        with pytest.raises(Stopped):
            config_store.settle_stored_record()
    assert _stored_text() == before
    assert _resets(caplog) == []  # logged only once the new record is stored
    assert os.listdir(config_store.DATA_DIR) == ["config_auth.json"]

    async with _start(monkeypatch, "") as client:
        assert not await _signs_in(client, DEFAULT)
        assert await _signs_in(client, FRESH)
    assert stat.S_IMODE(os.stat(config_store.AUTH_FILE).st_mode) == 0o640


# -- Sessions and the record they belong to (OPS-CONFIG-40) ------------------------

PINNED = "a-pinned-session-secret-of-enough-length-0123"
SESSION_ROUTES = [
    ("GET", "/settings", None),
    ("GET", "/apply/last", None),
    ("PUT", "/settings", {"values": VALUES}),
    ("POST", "/apply", None),
    ("POST", "/change-password", {"new_password": "one-more-password"}),
]


async def _answers(client, headers) -> list[tuple[int, dict]]:
    out = []
    for method, route, body in SESSION_ROUTES:
        answer = await client.request(method, route, json=body, headers=headers)
        out.append((answer.status_code, answer.json()))
    return out


@pytest.mark.parametrize("secret", [None, PINNED], ids=["per_process_key", "pinned_key"])
async def test_a_password_change_ends_every_other_session_and_the_changer_goes_on(
    secret, monkeypatch
):
    _write(_record(GENERATED, False))
    async with _start(monkeypatch, "", secret) as client:
        other = await _session(client, GENERATED)
        changer = await _session(client, GENERATED)
        change = await client.post("/change-password", json={"new_password": PAGE}, headers=changer)
        assert (change.status_code, change.json()["message"]) == (200, "Password changed")
        goes_on = {"Authorization": f"Bearer {change.json()['token']}"}

        stored = _stored_text()
        for ended in (other, changer):
            assert await _answers(client, ended) == [(401, ENDED)] * len(SESSION_ROUTES)
        assert _stored_text() == stored
        assert not os.path.exists(config_store.CONFIG_FILE)

        save = await client.put("/settings", json={"values": VALUES}, headers=goes_on)
        assert save.status_code == 200
        later = await _session(client, PAGE)
        assert (await client.get("/settings", headers=later)).status_code == 200
        assert (await client.get("/settings", headers=goes_on)).status_code == 200

    # A restart: with a pinned key the current sessions go on and the ended ones do
    # not come back; with a key of the process's own every session has ended.
    async with _start(monkeypatch, "", secret) as client:
        expected = 200 if secret else 401
        assert (await client.get("/settings", headers=goes_on)).status_code == expected
        assert (await client.get("/settings", headers=later)).status_code == expected
        answer = await client.get("/settings", headers=other)
        assert answer.status_code == 401


async def test_a_login_answers_for_the_record_it_checked(monkeypatch):
    """A record stored between the check and the answer is another one: the answer's
    flag and token are the checked record's, so the session has ended."""
    _write(_record(GENERATED, False))
    async with _start(monkeypatch, "") as client:
        real = config_store._check_password

        def check_then_another_change(password, hashed):
            matched = real(password, hashed)
            config_store._save_auth(_record(PAGE, True))
            return matched

        monkeypatch.setattr(config_store, "_check_password", check_then_another_change)
        answer = await client.post("/login", json={"password": GENERATED})
        assert (answer.status_code, answer.json()["password_changed"]) == (200, False)
        headers = {"Authorization": f"Bearer {answer.json()['token']}"}
        answer = await client.get("/settings", headers=headers)
        assert (answer.status_code, answer.json()) == (401, ENDED)


async def test_setting_the_same_password_again_ends_the_other_sessions_too(monkeypatch):
    _write(_record(PAGE, True))
    async with _start(monkeypatch, "") as client:
        other, changer = await _session(client, PAGE), await _session(client, PAGE)
        await client.post("/change-password", json={"new_password": PAGE}, headers=changer)
        answer = await client.get("/settings", headers=other)
        assert (answer.status_code, answer.json()) == (401, ENDED)


async def test_a_replaced_or_removed_record_ends_its_sessions(monkeypatch):
    async with _start(monkeypatch, DEFAULT, PINNED) as client:
        before = await _session(client, DEFAULT)
    async with _start(monkeypatch, "", PINNED) as client:
        assert (await client.get("/settings", headers=before)).json() == ENDED
        generated = await _session(client, FRESH)
        os.remove(config_store.AUTH_FILE)
        assert (await client.get("/settings", headers=generated)).json() == ENDED


@pytest.mark.parametrize("claim", [{}, {"rec": None}, {"rec": 7}, {"rec": "é"}, {"rec": ""}])
async def test_a_token_that_names_no_record_opens_nothing(claim, monkeypatch):
    _write(_record(PAGE, True))
    async with _start(monkeypatch, "", PINNED) as client:
        token = jwt.encode({"sub": "config-admin", **claim}, PINNED, algorithm="HS256")
        answer = await client.get("/settings", headers={"Authorization": f"Bearer {token}"})
        assert (answer.status_code, answer.json()) == (401, ENDED)


async def test_a_token_that_does_not_verify_never_reaches_the_file(monkeypatch, caplog):
    async with _start(monkeypatch, "", PINNED) as client:
        Path(config_store.AUTH_FILE).write_text("{bad")
        token = jwt.encode({"sub": "config-admin"}, PINNED[::-1], algorithm="HS256")
        answer = await client.get("/settings", headers={"Authorization": f"Bearer {token}"})
        assert (answer.status_code, answer.json()) == (401, {"detail": "Invalid session token"})
    assert "Corrupt config auth file" not in caplog.text


async def test_a_record_with_no_hash_holds_no_session(monkeypatch):
    async with _start(monkeypatch, "", PINNED) as client:
        _write({"password_changed": True})
        token = auth_module.create_session_token({"password_changed": True})
        answer = await client.get("/settings", headers={"Authorization": f"Bearer {token}"})
        assert (answer.status_code, answer.json()) == (401, ENDED)


async def test_the_token_holds_nothing_of_the_stored_hash(monkeypatch):
    async with _start(monkeypatch, OWN, PINNED) as client:
        token = (await client.post("/login", json={"password": OWN})).json()["token"]
        claims = jwt.decode(token, PINNED, algorithms=["HS256"])
        assert json.loads(_stored_text())["password_hash"] not in json.dumps(claims)
        assert set(claims) == {"sub", "rec", "iat", "exp"}
        # Keyed with the session secret: the same record has another mark under another.
        monkeypatch.setattr(auth_module, "_CONFIG_SESSION_SECRET", PINNED[::-1])
        again = auth_module.create_session_token(config_store.load_auth())
        assert jwt.decode(again, options={"verify_signature": False})["rec"] != claims["rec"]


async def test_of_two_changes_the_second_session_meets_the_first_ones_record(monkeypatch):
    """The session is asked for again under the lock: a change another process stored
    after this request's session check ends the session here too."""
    _write(_record(GENERATED, False))
    async with _start(monkeypatch, "") as client:
        headers = await _session(client, GENERATED)
        real = config_store._auth_file_lock

        def lock_after_another_change():
            monkeypatch.setattr(config_store, "_auth_file_lock", real)
            config_store._save_auth(_record(PAGE, True))
            return real()

        monkeypatch.setattr(config_store, "_auth_file_lock", lock_after_another_change)
        answer = await client.post(
            "/change-password", json={"new_password": OTHER}, headers=headers
        )
        assert (answer.status_code, answer.json()) == (401, ENDED)
        assert await _signs_in(client, PAGE)
        assert not await _signs_in(client, OTHER)
