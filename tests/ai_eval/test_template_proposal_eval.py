"""Opt-in measurement of the device templates a real model proposes (issue #2622).

This is a MEASUREMENT, not a gate: it asks for each description of
template_descriptions.json HERD_AI_EVAL_N times, scores what came back
(`scoring.score_template_proposal`), and prints and writes a summary. The number to watch is
`secrets_as_plain`: credential fields the model proposed as something other than a password.
HERD asks the person about every field whatever the model said, so such a field is not stored
in clear by itself; it is one the person has to recognize alone, unless its name gives it away
(`secrets_left_open` counts those left).

Needs a running stack with a real AI provider and AI_ADMIN_ASSISTANT_ENABLED=true. Skips
unless HERD_AI_EVAL=1. Stores nothing in HERD but the tokens.
"""

import json
import os
from collections import Counter
from pathlib import Path

import httpx
import pytest

from tests.ai_eval.scoring import score_template_proposal
from tests.integration.conftest import BASE_URL, SEED_EMAIL, SEED_PASSWORD, _login

if os.environ.get("HERD_AI_EVAL") != "1":
    pytest.skip(
        "opt-in live measurement against a stack with a real AI provider; set HERD_AI_EVAL=1",
        allow_module_level=True,
    )

DESCRIPTIONS = Path(__file__).parent / "template_descriptions.json"
N_RUNS = int(os.environ.get("HERD_AI_EVAL_N", "3"))
# Beside the report of the topology measurement, which has the name itself.
_OUT = Path(os.environ.get("HERD_AI_EVAL_OUT", "ai-eval-results.json"))
OUT_PATH = _OUT.with_name(f"{_OUT.stem}-templates{_OUT.suffix}")
# One model request may take 300 seconds by default (AI_STRUCTURED_CALL_TIMEOUT_S).
REQUEST_TIMEOUT = 320.0

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(3600)]


async def test_what_a_real_model_proposes():
    """Asserts only that something was measured and the report written."""
    tokens = await _login(BASE_URL, SEED_EMAIL, SEED_PASSWORD)
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    records, totals = [], Counter()
    async with httpx.AsyncClient(
        base_url=BASE_URL, verify=False, timeout=REQUEST_TIMEOUT, headers=headers
    ) as client:
        status = (await client.get("/ai/status")).json()
        if not (status.get("enabled") and status.get("admin_assistant")):
            pytest.skip("this stack has no AI provider or its administrators' assistant is off")
        for entry in json.loads(DESCRIPTIONS.read_text()):
            for run in range(N_RUNS):
                record = {"id": entry["id"], "run": run}
                try:
                    resp = await client.post(
                        "/ai/admin/plans/template/proposal", json={"text": entry["text"]}
                    )
                except httpx.HTTPError as exc:
                    record["error"] = type(exc).__name__
                else:
                    record["http_status"] = resp.status_code
                    if resp.status_code == 200:
                        record |= score_template_proposal(resp.json(), entry["secrets"])
                    else:
                        record["error"] = resp.text[:500]
                records.append(record)
                totals["answered"] += "error" not in record
                totals["asked"] += 1
                for count in ("secrets_as_plain", "secrets_left_open", "secrets_absent"):
                    totals[count] += len(record.get(count, []))
                print(json.dumps(record))
    print(f"\n=== Template proposals ===\n{json.dumps(totals, indent=2)}")
    OUT_PATH.write_text(json.dumps({"records": records, "summary": totals}, indent=2))
    assert totals["answered"] >= 1, "no proposal was answered; nothing was measured"
