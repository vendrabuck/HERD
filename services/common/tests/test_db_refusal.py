"""`herd_common.db_refusal`: THE SQLSTATE reader (moved from inventory for issue
#1822, whose own tests, `services/inventory/tests/test_db_refusal.py`, still pin
`sqlstate_of` through its import there) and `is_data_exception`, the class-22 test
notifications dead-letters a refused delivery by (INTEG-NCONSUME-13)."""

import sqlite3

import pytest
from herd_common.db_refusal import DATA_EXCEPTION_CLASS, is_data_exception, sqlstate_of
from sqlalchemy.exc import DBAPIError, IntegrityError


class _Orig(Exception):
    pass


def _refusal(sqlstate=None, errorname=None, text="value too long") -> DBAPIError:
    orig = _Orig(text)
    if sqlstate is not None:
        orig.sqlstate = sqlstate
    if errorname is not None:
        orig.sqlite_errorname = errorname
    return DBAPIError("INSERT INTO t (v) VALUES (?)", {}, orig)


def test_the_data_exception_class_is_22():
    assert DATA_EXCEPTION_CLASS == "22"


@pytest.mark.parametrize("sqlstate", ["22001", "22003", "22021", "22P05", "22000"])
def test_every_class_22_sqlstate_is_a_data_exception(sqlstate):
    exc = _refusal(sqlstate)
    assert sqlstate_of(exc) == sqlstate
    assert is_data_exception(exc) is True


@pytest.mark.parametrize("sqlstate", ["23505", "23502", "08006", "40001", "57P01", "X2201"])
def test_another_sqlstate_is_not_a_data_exception(sqlstate):
    assert is_data_exception(_refusal(sqlstate)) is False


def test_sqlites_too_big_reads_as_22001():
    exc = _refusal(errorname="SQLITE_TOOBIG")
    assert (sqlstate_of(exc), is_data_exception(exc)) == ("22001", True)


@pytest.mark.parametrize(
    "exc",
    [
        _refusal(text="value too long for type character varying(256) 22001"),
        _refusal(sqlstate=22001),
        ValueError("22001"),
        RuntimeError("value too long for type character varying(256)"),
    ],
)
def test_no_sqlstate_from_the_driver_is_not_a_data_exception(exc):
    assert is_data_exception(exc) is False


def test_a_real_sqlite_unique_violation_is_not_a_data_exception():
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE t (n TEXT UNIQUE)")
        conn.execute("INSERT INTO t VALUES ('a')")
        with pytest.raises(sqlite3.IntegrityError) as caught:
            conn.execute("INSERT INTO t VALUES ('a')")
    finally:
        conn.close()
    exc = IntegrityError("INSERT", {}, caught.value)
    assert (sqlstate_of(exc), is_data_exception(exc)) == ("23505", False)
