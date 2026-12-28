"""A fork prune as reservations sends it: a permit first, then the prune that names it
(TOPO-PRUNE-5)."""


async def prune_fork(client, reservation_id, device_ids, headers):
    """The prune's response, or the permit's when cabling gave none."""
    permit = await client.post(f"/internal/forks/{reservation_id}/prune-permit", headers=headers)
    if permit.status_code != 200:
        return permit
    return await client.post(
        f"/internal/forks/{reservation_id}/prune-devices",
        json={
            "device_ids": [str(device_id) for device_id in device_ids],
            "permit": permit.json()["permit"],
        },
        headers=headers,
    )
