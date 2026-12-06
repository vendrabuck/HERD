"""The Webhooks page's register form against this service's schema (issue #1330, INTEG-UI-7).

`frontend/src/test/fixtures/webhookFormCases.json` lists forms as an admin types
them, the body the page sends for each, and whether the server accepts that body.
`frontend/src/test/lib/webhooks.test.ts` holds the page's own check to `accepted` and
its body builder to `body`; this file holds `WebhookCreate` to `accepted`, so the two
sides cannot drift apart without one of them failing: the form never refuses what the
server accepts, and never sends what the server refuses, except for the cases marked
`known_disagreement`, which the form sends and the server refuses: each carries the
running app's real answer in `server_answer`, and the page shows that answer's message.
Only the schema is judged here (and, for those cases, the app's answer to the body); the
destination rule (INTEG-HOOK-2) resolves DNS and stays the server's alone.
"""

import json
import uuid
from pathlib import Path

import jwt
import pytest
from app.main import app
from app.schemas.webhook import KNOWN_EVENT_TYPES, WebhookCreate
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[3]
CASES_PATH = REPO_ROOT / "frontend" / "src" / "test" / "fixtures" / "webhookFormCases.json"
CASES = json.loads(CASES_PATH.read_text(encoding="utf-8"))
DISAGREEMENTS = [c for c in CASES["cases"] if "known_disagreement" in c]
# The signing key the test settings give the app (tests/test_validation_errors.py).
SECRET_KEY = "3fcbb4bf16b0e162be24d2eb59065316c1e84194669ebf9270203280b18e18f7"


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


def test_the_only_known_disagreements_are_a_nul_and_a_lone_surrogate():
    # The form is never stricter than the server; where it is laxer, the case says so
    # and carries the server's answer. A new disagreement is a decision, not a drift.
    assert [c["case"] for c in DISAGREEMENTS] == ["a URL containing NUL", "a lone surrogate"]
    for case in DISAGREEMENTS:
        assert case["accepted"] is False
        assert case["server_answer"]["status"] == 422


@pytest.mark.parametrize("case", DISAGREEMENTS, ids=[c["case"] for c in DISAGREEMENTS])
async def test_the_running_app_answers_a_known_disagreement_as_the_table_says(case):
    token = jwt.encode(
        {"sub": str(uuid.uuid4()), "role": "admin", "username": "probe"},
        SECRET_KEY,
        algorithm="HS256",
    )
    headers = {"Authorization": f"Bearer {token}", "content-type": "application/json"}
    # Sent as the browser sends it: every non-ASCII code point escaped.
    raw = json.dumps(case["body"], ensure_ascii=True).encode("ascii")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/webhooks", content=raw, headers=headers)
    assert resp.status_code == case["server_answer"]["status"]
    assert resp.json() == case["server_answer"]["body"]
