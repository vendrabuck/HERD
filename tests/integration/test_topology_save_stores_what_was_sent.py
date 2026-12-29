"""What cabling answers for a saved canvas is the canvas that was sent (issue #1865).

The editor judges a Save whose answer was lost by reading the topology again and
comparing the stored canvas with the one it sent, as JSON values (TOPO-UI-42): one field
cabling added, dropped, or rewrote on the way in would make a stored Save read as "not
stored". So a canvas holding every kind of item the editor sends, with values that a
database or a JSON library could change, is saved through the gateway and must come back
the same, from the PUT and from a later GET, the revision moved by one; also when it is
saved a second time unchanged. The one thing cabling takes out, the keys of `data.device`
outside its allowlist (TOPO-STRIP-1), the editor never sends (TOPO-STRIP-6).

Requires a running HERD stack. Self-seeds through the session's conftest clients.
"""

import copy
import json
import uuid

import pytest

from ._topology_teardown import delete_topology_checked

pytestmark = pytest.mark.asyncio

# Written as a browser writes it: JavaScript prints 1.0 as 1, a large number with an
# exponent, and half an astral character never.
CANVAS_TEXT = r"""
{
  "nodes": [
    {
      "id": "n-a", "type": "deviceNode",
      "position": {"x": 0.30000000000000004, "y": -1234.567890123456},
      "data": {
        "device": {
          "id": "7d0f3c52-4c3e-4a52-9a43-2f2a6a3a8a10",
          "name": "sw \u2068a\u2069 \ud83d\ude80 \u00e9",
          "topology_type": "PHYSICAL", "connection_type": "Layer 3 Switch", "status": "AVAILABLE",
          "template_name": "Leaf", "template_icon": null
        },
        "label": "sw", "topologyType": "PHYSICAL",
        "l3": {"routes": [{"destination": "10.0.0.0/24", "next_hop": "10.0.1.1", "metric": 1}]}
      }
    },
    {
      "id": "n-e", "type": "networkElementNode", "position": {"x": 1e21, "y": 5e-324},
      "data": {"element": {"kind": "vlan", "label": "  Mgmt\tVLAN\n"}, "label": ""}
    },
    {
      "id": "n-b", "type": "deviceNode", "position": {"x": 12345678901234567000, "y": 0},
      "data": {
        "device": {"id": "7d0f3c52-4c3e-4a52-9a43-2f2a6a3a8a11", "name": ""},
        "label": "", "isProposal": false
      },
      "extra": {"__proto__": {"a": [1, [2, [3, {}]], []]}, "constructor": null}
    }
  ],
  "edges": [
    {
      "id": "e-1", "source": "n-a", "target": "n-b", "sourceHandle": "right", "targetHandle": null,
      "type": "layerEdge",
      "data": {"layer": "L1", "source_port_name": "Eth1/1", "pathValid": true, "pathHopCount": 0}
    }
  ],
  "selectedEdgeLayer": "L2"
}
"""


async def test_a_saved_canvas_reads_back_as_it_was_sent(user_client):
    sent = json.loads(CANVAS_TEXT)
    created = await user_client.post(
        "/cabling/topologies", json={"name": f"int-as-sent-{uuid.uuid4().hex[:8]}"}
    )
    assert created.status_code == 201, created.text
    topology = f"/cabling/topologies/{created.json()['id']}"
    try:
        revision = created.json()["revision"]
        for _ in range(2):
            body = f'{{"canvas_data": {CANVAS_TEXT}, "expected_revision": {revision}}}'
            saved = await user_client.put(
                topology, content=body, headers={"Content-Type": "application/json"}
            )
            assert saved.status_code == 200, saved.text
            read = await user_client.get(topology)
            assert read.status_code == 200, read.text
            for answer in (saved.json(), read.json()):
                assert answer["canvas_data"] == sent
                assert answer["revision"] == revision + 1
            revision += 1

        # What would not come back: a device key outside the allowlist.
        wider = copy.deepcopy(sent)
        wider["nodes"][0]["data"]["device"]["field_data"] = {"username": "x"}
        saved = await user_client.put(
            topology, json={"canvas_data": wider, "expected_revision": revision}
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["canvas_data"] == sent
    finally:
        await delete_topology_checked(user_client, created.json()["id"])
