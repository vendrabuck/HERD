"""A model reply that met its token limit, through the gateway, on the AI mock stack (issue
#2634, AI-PROV-23).

The directive `herd-ai-mock:cut` makes the mock answer a part of its call under the stop reason
of a reply that was cut. Each route then says in its own sentence that the answer was cut, and
makes nothing of the part.

Recipe authoring is off on the AI mock stack (`test_recipe_authoring_gate.py` holds that), so the
refinement skips there; `services/ai-orchestrator/tests/test_ai_mock_round_trip.py` runs its
in-process twin in every suite. To run it, set `AI_RECIPE_AUTHORING_ENABLED` to `"true"` for
ai-orchestrator in a further compose file and recreate the service.
"""

import uuid

import pytest
from _ai_helpers import require_ai_mock

pytestmark = pytest.mark.asyncio

CUT = "herd-ai-mock:cut"
WAS_CUT = "The AI's answer was too long and was cut off, so "


@pytest.fixture(autouse=True)
def _on_the_mock():
    require_ai_mock()


async def test_a_topology_that_is_cut_is_not_answered(admin_client, fresh_device):
    resp = await admin_client.post("/ai/generate", data={"prompt": f"one device {CUT}"})
    assert resp.status_code == 502, resp.text
    assert resp.json() == {
        "detail": WAS_CUT + "no topology was generated. Ask for a smaller topology."
    }
    resp = await admin_client.post("/ai/generate", data={"prompt": "one device"})
    assert resp.status_code == 200, resp.text


async def test_an_identity_that_is_cut_is_not_suggested(admin_client):
    body = {"name": "EX4300", "description": CUT}
    resp = await admin_client.post("/ai/templates/suggest-identity", json=body)
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"].startswith(WAS_CUT + "nothing was suggested.")


async def test_a_template_that_is_cut_is_not_proposed(admin_client):
    body = {"text": f"field: IP address\n{CUT}"}
    resp = await admin_client.post("/ai/admin/plans/template/proposal", json=body)
    assert resp.status_code == 502, resp.text
    assert resp.json()["detail"]["code"] == "answer_cut"


async def test_a_refinement_that_is_cut_leaves_the_draft_as_it_was(admin_client):
    if not (await admin_client.get("/ai/status")).json()["recipe_authoring"]:
        pytest.skip("AI recipe authoring is off on this stack (AI_RECIPE_AUTHORING_ENABLED)")
    prompt = f"clone a vm {uuid.uuid4().hex}"
    drafted = await admin_client.post("/ai/recipes/draft", json={"prompt": prompt}, timeout=120)
    assert drafted.status_code == 200, drafted.text
    draft = drafted.json()
    assert draft["valid"] is True, draft["validation"]
    url = f"/ai/recipes/draft/{draft['draft_id']}"
    refused = await admin_client.post(
        f"{url}/refine", json={"feedback": f"add TLS {CUT}"}, timeout=120
    )
    assert refused.status_code == 502, refused.text
    assert refused.json()["detail"].startswith(WAS_CUT + "the draft was not changed.")
    kept = (await admin_client.get(url)).json()
    # The package is a zip, whose entries carry the time it was built.
    assert {**kept, "package_b64": ""} == {**draft, "package_b64": ""}
