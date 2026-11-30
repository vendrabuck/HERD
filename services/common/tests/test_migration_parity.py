"""The migration parity suite's own rules, without a database (issue #1348).

`test_migration_model_parity_live_pg.py` needs Postgres and runs only where a gate
names one. What can be pinned without it is pinned here, in every unit run:

- coverage: every service directory that shows any sign of owning tables (an
  `alembic.ini`, a `migrations/` directory, `create_all_and_stamp` or
  `make_database(` in its `app/`) is one `discover_chains` finds, and the live suite
  is parametrized over exactly that list, so a new service with a chain cannot be
  left out and a hand-written list cannot replace the discovery;
- every chain has one head and walks linearly to its base over every file in its
  `versions/` directory;
- the allowlist and the replay list name only discovered services, known kinds,
  revisions that exist, and give a reason; an allowlist entry waives a difference
  only when the detail matches too;
- the comparison functions, fed both a difference and its absence for each kind.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Enum, Index, Integer, MetaData, Table, UniqueConstraint

from tests import _migration_parity as parity
from tests import _migration_parity_child as child
from tests import test_migration_model_parity_live_pg as live_suite

# -- coverage ----------------------------------------------------------------------------


def test_discovery_finds_the_eleven_chains():
    """A guard over an empty or shrunken list proves nothing: the tree holds these."""
    assert parity.discover_chains() == [
        "acl",
        "ai-orchestrator",
        "auth",
        "cabling",
        "execution",
        "integration",
        "inventory",
        "notifications",
        "reservations",
        "secrets",
        "user-profile",
    ]


def test_every_service_that_owns_tables_is_discovered():
    signals = parity.chain_signals()
    missed = {name: why for name, why in signals.items() if name not in parity.discover_chains()}
    assert not missed, (
        "these services show signs of owning database tables but have no "
        f"migrations/env.py, so the migration parity suite does not cover them: {missed}"
    )


def test_a_service_with_a_chain_laid_out_another_way_is_reported(tmp_path):
    (tmp_path / "standard" / "migrations").mkdir(parents=True)
    (tmp_path / "standard" / "migrations" / "env.py").write_text("")
    (tmp_path / "odd").mkdir()
    (tmp_path / "odd" / "alembic.ini").write_text("")
    (tmp_path / "tables" / "app").mkdir(parents=True)
    (tmp_path / "tables" / "app" / "main.py").write_text("await create_all_and_stamp(e)\n")
    (tmp_path / "none" / "app").mkdir(parents=True)
    (tmp_path / "none" / "app" / "main.py").write_text("print('no database')\n")

    assert parity.discover_chains(tmp_path) == ["standard"]
    assert parity.chain_signals(tmp_path) == {
        "odd": ["alembic.ini"],
        "standard": ["migrations/"],
        "tables": ["create_all_and_stamp"],
    }


def test_the_live_suite_is_parametrized_over_the_discovery():
    marks = live_suite.test_migration_chain_builds_the_model_schema.pytestmark
    (parametrize,) = [mark for mark in marks if mark.name == "parametrize"]
    assert parametrize.args == ("service", parity.discover_chains())


# -- the chains --------------------------------------------------------------------------


def _script_directory(service: str) -> ScriptDirectory:
    service_dir = parity.SERVICES_DIR / service
    config = Config(str(service_dir / "alembic.ini"))
    config.set_main_option("script_location", str(service_dir / "migrations"))
    # Without it Alembic warns about the legacy separator, which the root
    # filterwarnings setting turns into a failure.
    config.set_main_option("path_separator", "os")
    return ScriptDirectory.from_config(config)


@pytest.mark.parametrize("service", parity.discover_chains())
def test_chain_has_one_head_and_walks_every_file_to_its_base(service):
    script = _script_directory(service)
    heads = script.get_heads()
    assert len(heads) == 1, f"{service}: expected one head, got {heads}"
    walked = list(script.walk_revisions())
    on_disk = sorted(
        p.stem
        for p in (parity.SERVICES_DIR / service / "migrations" / "versions").glob("*.py")
        if p.stem != "__init__"
    )
    assert sorted(Path(r.path).stem for r in walked) == on_disk
    assert [r for r in walked if r.down_revision is None] == [walked[-1]]


# -- the allowlist and the replay list ----------------------------------------------------


def test_every_allowlist_entry_is_exact_and_explained():
    chains = set(parity.discover_chains())
    for (service, kind, obj), value in parity.ALLOWED_DIFFERENCES.items():
        key = (service, kind, obj)
        assert service in chains, f"{service!r} has no migration chain"
        assert kind in parity.KINDS, f"{kind!r} is not a kind the comparison reports"
        assert obj and obj == obj.strip(), f"{key!r} names no object"
        assert isinstance(value, tuple) and len(value) == 2, (
            f"{key!r}: the value is (expected detail, reason), got {value!r}"
        )
        detail, reason = value
        assert isinstance(detail, str) and detail and detail == detail.strip(), (
            f"{key!r} needs the exact detail of the difference it waives"
        )
        if kind == "downgrade-leftover":
            assert detail == "still present", f"{key!r}: a leftover's detail is 'still present'"
        assert isinstance(reason, str) and len(reason) >= 40, (
            f"{key!r} needs a reason that says why the difference is kept"
        )


def test_the_enum_order_entry_names_both_label_orders():
    """The one entry with a real detail waives exactly the order it explains."""
    detail, _ = parity.ALLOWED_DIFFERENCES[("reservations", "type-definition", "reservationstatus")]
    assert detail == (
        "chain enum (PENDING, ACTIVE, COMPLETED, CANCELLED, PENDING_PROVISION, FAILED), "
        "model enum (PENDING, PENDING_PROVISION, ACTIVE, COMPLETED, CANCELLED, FAILED)"
    )


@pytest.mark.parametrize("service,revision", sorted(parity.REPLAY_REVISIONS.items()))
def test_every_replay_revision_exists_in_its_chain(service, revision):
    assert service in parity.discover_chains()
    assert _script_directory(service).get_revision(revision) is not None


def test_child_environment_carries_nothing_but_what_it_names(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_SCHEMA", "elsewhere")
    monkeypatch.setenv("AUTH_METHOD", "ldap")
    env = parity.child_environment("chain-url", "fresh-url", tmp_path, "0007")
    assert set(env) == {
        "PATH",
        "HOME",
        "DATABASE_URL",
        parity.FRESH_URL_VARIABLE,
        parity.REPLAY_REVISION_VARIABLE,
        "SECRET_KEY",
        "INTERNAL_API_TOKEN",
        "SECRETS_KEK",
        "HERD_CONFIG_FILE",
    }
    assert env["DATABASE_URL"] == "chain-url"
    assert env[parity.FRESH_URL_VARIABLE] == "fresh-url"
    assert env[parity.REPLAY_REVISION_VARIABLE] == "0007"
    assert not Path(env["HERD_CONFIG_FILE"]).exists()
    assert parity.REPLAY_REVISION_VARIABLE not in parity.child_environment("c", "f", tmp_path)
    assert parity.FRESH_URL_VARIABLE == child.FRESH_URL_VARIABLE
    assert parity.REPLAY_REVISION_VARIABLE == child.REPLAY_REVISION_VARIABLE


# -- evaluate ------------------------------------------------------------------------------

_REASON = "a reason long enough to say why this one is kept"
_ALLOWED = {
    ("svc", "index", "t.ix_a"): ("x", _REASON),
    ("svc", "column-default", "t.c"): ("y", _REASON),
    ("other", "index", "t.ix_a"): ("x", _REASON),
}


def test_evaluate_passes_when_every_difference_is_named_and_every_entry_used():
    found = [("index", "t.ix_a", "x"), ("column-default", "t.c", "y")]
    assert parity.evaluate("svc", found, _ALLOWED) == ([], [])


def test_evaluate_reports_a_difference_the_allowlist_does_not_name():
    found = [("index", "t.ix_a", "x"), ("column-default", "t.c", "y"), ("index", "t.ix_b", "z")]
    assert parity.evaluate("svc", found, _ALLOWED) == ([("index", "t.ix_b", "z")], [])


def test_evaluate_reports_an_entry_that_matched_nothing():
    found = [("index", "t.ix_a", "x")]
    assert parity.evaluate("svc", found, _ALLOWED) == ([], [("svc", "column-default", "t.c")])


def test_an_entry_of_another_service_neither_waives_nor_goes_stale():
    assert parity.evaluate(
        "svc",
        [("index", "t.ix_z", "x")],
        {("other", "index", "t.ix_z"): ("x", _REASON)},
    ) == ([("index", "t.ix_z", "x")], [])


def test_an_entry_whose_detail_differs_waives_nothing_and_is_unused():
    """Same key, another detail: the same object drifted another way. It fails twice
    over, as an unexpected difference and as an entry that matched nothing."""
    found = [("index", "t.ix_a", "x but different"), ("column-default", "t.c", "y")]
    assert parity.evaluate("svc", found, _ALLOWED) == (
        [("index", "t.ix_a", "x but different")],
        [("svc", "index", "t.ix_a")],
    )
    text = parity.failure_report(
        "svc", [("index", "t.ix_a", "x but different")], [("svc", "index", "t.ix_a")], _ALLOWED
    )
    assert "('svc', 'index', 't.ix_a'): x but different" in text
    assert "('svc', 'index', 't.ix_a'): expected x" in text


def test_failure_report_names_service_key_and_detail():
    text = parity.failure_report(
        "svc",
        [("index", "t.ix_b", "only after the chain")],
        [("svc", "index", "t.ix_c")],
        {("svc", "index", "t.ix_c"): ("only in the model", _REASON)},
    )
    assert "('svc', 'index', 't.ix_b'): only after the chain" in text
    assert "('svc', 'index', 't.ix_c'): expected only in the model" in text
    assert "remove the entry" in text


# -- the catalog comparison -------------------------------------------------------------


def _column(type_="integer", not_null=False, default=None):
    return {
        "type": type_,
        "not_null": not_null,
        "default": default,
        "identity": None,
        "generated": None,
        "collation": None,
        "comment": None,
    }


def _index(definition, comment=None):
    return {"definition": definition, "comment": comment}


def _enum(*labels):
    return {
        "kind": "enum",
        "labels": list(labels),
        "base": None,
        "not_null": False,
        "default": None,
        "constraints": [],
    }


def _catalog():
    return {
        "schemas": ["public", "svc"],
        "tables": {
            "svc.t": {
                "comment": None,
                "persistence": "p",
                "columns": {"id": _column(not_null=True), "c": _column()},
                "constraints": {
                    "t_pkey": {"type": "p", "definition": "PRIMARY KEY (id)", "comment": None},
                    "ck_c": {"type": "c", "definition": "CHECK ((c > 0))", "comment": None},
                },
                "indexes": {
                    "t_pkey": _index("CREATE UNIQUE INDEX t_pkey ON svc.t USING btree (id)"),
                    "ix_c": _index("CREATE INDEX ix_c ON svc.t USING btree (c) WHERE (c > 1)"),
                },
            },
            "svc.alembic_version": {
                "comment": None,
                "persistence": "p",
                "columns": {"version_num": _column("character varying(32)", True)},
                "constraints": {},
                "indexes": {},
            },
        },
        "types": {
            "svc.e": _enum("A", "B"),
            "svc.d": {
                "kind": "domain",
                "labels": [],
                "base": "integer",
                "not_null": False,
                "default": None,
                "constraints": ["CONSTRAINT d_check CHECK ((VALUE > 0))"],
            },
        },
        "sequences": {
            "svc.s": {
                "type": "bigint",
                "start": 1,
                "increment": 1,
                "min": 1,
                "max": 9223372036854775807,
                "cache": 1,
                "cycle": False,
            }
        },
        "views": {},
        "functions": {},
        "triggers": {},
    }


def test_identical_catalogs_differ_in_nothing():
    assert parity.diff_catalogs(_catalog(), _catalog(), "svc") == []


@pytest.mark.parametrize(
    "change,expected",
    [
        pytest.param(
            lambda c: c["tables"].pop("svc.t"),
            [("table", "t", "only in the model")],
            id="table-only-in-model",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["columns"].pop("c"),
            [("column", "t.c", "only in the model: integer")],
            id="column-only-in-model",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["columns"]["c"].update(type="bigint"),
            [("column-type", "t.c", "chain 'bigint', model 'integer'")],
            id="column-type",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["columns"]["c"].update(not_null=True),
            [("column-nullable", "t.c", "chain 'NOT NULL', model 'nullable'")],
            id="column-nullable",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["columns"]["c"].update(default="0"),
            [("column-default", "t.c", "chain '0', model None")],
            id="column-default",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["constraints"]["ck_c"].update(
                definition="CHECK ((c >= 0))"
            ),
            [
                (
                    "constraint-definition",
                    "t.ck_c",
                    "chain c CHECK ((c >= 0)), model c CHECK ((c > 0))",
                )
            ],
            id="check-constraint-definition",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["indexes"].update(
                ix_c=_index("CREATE INDEX ix_c ON svc.t USING btree (c)")
            ),
            [
                (
                    "index-definition",
                    "t.ix_c",
                    "chain CREATE INDEX ix_c ON svc.t USING btree (c), "
                    "model CREATE INDEX ix_c ON svc.t USING btree (c) WHERE (c > 1)",
                )
            ],
            id="partial-index-predicate",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["indexes"].update(
                ix_d=_index("CREATE INDEX ix_d ON svc.t USING btree (c)")
            ),
            [
                (
                    "index",
                    "t.ix_d",
                    "only after the chain: CREATE INDEX ix_d ON svc.t USING btree (c)",
                )
            ],
            id="index-only-after-chain",
        ),
        pytest.param(
            lambda c: c["types"]["svc.e"].update(labels=["B", "A"]),
            [("type-definition", "e", "chain enum (B, A), model enum (A, B)")],
            id="enum-label-order",
        ),
        pytest.param(
            lambda c: c["types"].update({"public.e": _enum("A")}),
            [("type", "public.e", "only after the chain: enum (A)")],
            id="type-in-another-schema-keeps-its-schema",
        ),
        pytest.param(
            lambda c: c["schemas"].append("stray"),
            [("schema", "stray", "only after the chain")],
            id="schema",
        ),
        pytest.param(
            lambda c: c["triggers"].update({"svc.t.tg": "CREATE TRIGGER tg ..."}),
            [("trigger", "t.tg", "only after the chain: CREATE TRIGGER tg ...")],
            id="trigger",
        ),
        pytest.param(
            lambda c: c["functions"].update({"svc.f()": "CREATE FUNCTION ..."}),
            [("function", "f()", "only after the chain: CREATE FUNCTION ...")],
            id="function",
        ),
        pytest.param(
            lambda c: c["views"].update({"svc.v": "SELECT 1"}),
            [("view", "v", "only after the chain: SELECT 1")],
            id="view",
        ),
        pytest.param(
            lambda c: c["sequences"].update(
                {"svc.s2": {**c["sequences"]["svc.s"], "type": "integer", "max": 2147483647}}
            ),
            [
                (
                    "sequence",
                    "s2",
                    "only after the chain: integer start 1 increment 1 min 1 max 2147483647 "
                    "cache 1 no cycle",
                )
            ],
            id="sequence",
        ),
        pytest.param(
            lambda c: c["sequences"]["svc.s"].update(increment=2),
            [
                (
                    "sequence-definition",
                    "s",
                    "chain bigint start 1 increment 2 min 1 max 9223372036854775807 cache 1 "
                    "no cycle, model bigint start 1 increment 1 min 1 max 9223372036854775807 "
                    "cache 1 no cycle",
                )
            ],
            id="sequence-increment",
        ),
        pytest.param(
            lambda c: c["sequences"]["svc.s"].update(cycle=True),
            [
                (
                    "sequence-definition",
                    "s",
                    "chain bigint start 1 increment 1 min 1 max 9223372036854775807 cache 1 "
                    "cycle, model bigint start 1 increment 1 min 1 max 9223372036854775807 "
                    "cache 1 no cycle",
                )
            ],
            id="sequence-cycle",
        ),
        pytest.param(
            lambda c: c["types"]["svc.d"].update(constraints=[]),
            [
                (
                    "type-definition",
                    "d",
                    "chain domain over integer, "
                    "model domain over integer CONSTRAINT d_check CHECK ((VALUE > 0))",
                )
            ],
            id="domain-check",
        ),
        pytest.param(
            lambda c: c["types"]["svc.d"].update(not_null=True, default="0"),
            [
                (
                    "type-definition",
                    "d",
                    "chain domain over integer NOT NULL DEFAULT 0 "
                    "CONSTRAINT d_check CHECK ((VALUE > 0)), "
                    "model domain over integer CONSTRAINT d_check CHECK ((VALUE > 0))",
                )
            ],
            id="domain-not-null-and-default",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"].update(persistence="u"),
            [("table-persistence", "t", "chain 'unlogged', model 'permanent'")],
            id="table-persistence",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["indexes"]["ix_c"].update(comment="chain only"),
            [("index-comment", "t.ix_c", "chain 'chain only', model None")],
            id="index-comment",
        ),
        pytest.param(
            lambda c: c["tables"]["svc.t"]["constraints"]["ck_c"].update(comment="chain only"),
            [("constraint-comment", "t.ck_c", "chain 'chain only', model None")],
            id="constraint-comment",
        ),
    ],
)
def test_each_kind_of_catalog_difference_is_reported(change, expected):
    chain = _catalog()
    change(chain)
    assert parity.diff_catalogs(chain, _catalog(), "svc") == expected


def test_a_change_on_the_model_side_reads_the_other_way():
    fresh = _catalog()
    fresh["tables"]["svc.t"]["indexes"]["ix_d"] = _index(
        "CREATE INDEX ix_d ON svc.t USING btree (c)"
    )
    assert parity.diff_catalogs(_catalog(), fresh, "svc") == [
        ("index", "t.ix_d", "only in the model: CREATE INDEX ix_d ON svc.t USING btree (c)")
    ]


def test_downgrade_leftovers_ignore_only_the_version_table():
    left = _catalog()
    assert parity.downgrade_leftovers(left, "svc") == [
        ("downgrade-leftover", "table t", "still present"),
        ("downgrade-leftover", "type d", "still present"),
        ("downgrade-leftover", "type e", "still present"),
        ("downgrade-leftover", "sequence s", "still present"),
    ]
    left["tables"].pop("svc.t")
    left["types"].clear()
    left["sequences"].clear()
    assert parity.downgrade_leftovers(left, "svc") == []


def test_differences_of_merges_one_drift_reported_by_two_comparisons():
    chain = _catalog()
    chain["tables"]["svc.t"]["columns"]["c"]["not_null"] = True
    down = _catalog()
    down["tables"].pop("svc.t")
    down["types"].clear()
    down["sequences"].clear()
    result = {
        "schema": "svc",
        "metadata_differences": [["column-nullable", "t.c", "chain NOT NULL, model nullable"]],
        "chain_catalog": chain,
        "fresh_catalog": _catalog(),
        "downgraded_catalog": down,
    }
    assert parity.differences_of(result) == [
        (
            "column-nullable",
            "t.c",
            "chain NOT NULL, model nullable; chain 'NOT NULL', model 'nullable'",
        )
    ]


# -- the child's rendering of compare_metadata -------------------------------------------


def _table():
    metadata = MetaData()
    return Table(
        "t",
        metadata,
        Column("a", Integer),
        Column("b", Integer),
        UniqueConstraint("a", "b"),
        schema="svc",
    )


def test_render_add_and_remove_index():
    table = _table()
    index = Index("ix_t_a", table.c.a, unique=True)
    assert child.render_metadata_diff(("add_index", index)) == [
        ["index", "t.ix_t_a", "only in the model: unique on (t.a)"]
    ]
    assert child.render_metadata_diff(("remove_index", index)) == [
        ["index", "t.ix_t_a", "only after the chain: unique on (t.a)"]
    ]


def test_render_unnamed_constraint_by_its_columns():
    table = _table()
    (constraint,) = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
    assert child.render_metadata_diff(("add_constraint", constraint)) == [
        ["constraint", "t.(a, b)", "only in the model: UniqueConstraint"]
    ]


def test_render_a_grouped_column_change_as_one_triple_each():
    diff = [
        ("modify_nullable", "svc", "t", "a", {}, True, False),
        ("modify_default", "svc", "t", "a", {}, None, None),
    ]
    assert child.render_metadata_diff(diff) == [
        ["column-nullable", "t.a", "chain nullable, model NOT NULL"],
        ["column-default", "t.a", "chain None, model None"],
    ]


def test_render_an_unknown_verb_as_unrecognized_so_it_cannot_pass():
    assert child.render_metadata_diff(("add_table_whatever", "x")) == [
        ["unrecognized", "add_table_whatever", "('add_table_whatever', 'x')"]
    ]
    assert "unrecognized" in parity.KINDS
    assert not any(kind == "unrecognized" for _, kind, _ in parity.ALLOWED_DIFFERENCES)


def test_enum_type_comparison_is_by_name_and_label_set():
    a_b = Enum("A", "B", name="e")
    assert (
        child._compare_type(None, None, None, a_b, Enum("B", "A", name="e", schema="svc")) is False
    )
    assert child._compare_type(None, None, None, a_b, Enum("A", "C", name="e")) is True
    assert child._compare_type(None, None, None, a_b, Enum("A", "B", name="f")) is True
    assert child._compare_type(None, None, None, Integer(), Integer()) is None
