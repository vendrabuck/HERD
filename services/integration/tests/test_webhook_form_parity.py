"""The Webhooks page's register form against this service's schema (issue #1330, INTEG-UI-7).

`frontend/src/test/fixtures/webhookFormCases.json` lists forms as an admin types
them, the body the page sends for each, and whether the server accepts that body.
`frontend/src/test/lib/webhooks.test.ts` holds the page's own check to `accepted` and
its body builder to `body`; this file holds `WebhookCreate` to `accepted`, so the two
sides cannot drift apart without one of them failing: the form never refuses what the
server accepts, and never sends what the server refuses. Only the schema is judged
here; the destination rule (INTEG-HOOK-2) resolves DNS and stays the server's alone.
"""

import json
from pathlib import Path

import pytest
from app.schemas.webhook import KNOWN_EVENT_TYPES, WebhookCreate
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[3]
CASES_PATH = REPO_ROOT / "frontend" / "src" / "test" / "fixtures" / "webhookFormCases.json"
CASES = json.loads(CASES_PATH.read_text(encoding="utf-8"))


def test_the_form_offers_exactly_the_known_event_types():
    assert len(CASES["event_types"]) == len(set(CASES["event_types"]))
    assert set(CASES["event_types"]) == KNOWN_EVENT_TYPES


def test_the_cases_cover_both_outcomes_on_every_field():
    # A table of one outcome could not catch a check that is too strict or too lax.
    by_outcome = {True: set(), False: set()}
    for case in CASES["cases"]:
        form = case["form"]
        fields = set()
        if form["target_url"] != "https://example.com/hook":
            fields.add("target_url")
        if form["event_types"] != ["reservation.created"]:
            fields.add("event_types")
        if form["description"] != "":
            fields.add("description")
        by_outcome[case["accepted"]] |= fields
    assert by_outcome[True] == by_outcome[False] == {"target_url", "event_types", "description"}


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["case"] for c in CASES["cases"]])
def test_the_server_schema_accepts_the_sent_body_exactly_when_the_table_says(case):
    try:
        WebhookCreate.model_validate(case["body"])
        accepted = True
    except ValidationError:
        accepted = False
    assert accepted is case["accepted"]
