"""A fork prune as reservations sends it: with the number of the device set its devices were
judged against (TOPO-PRUNE-5)."""


async def prune_fork(client, reservation_id, device_ids, headers, number=0):
    return await client.post(
        f"/internal/forks/{reservation_id}/prune-devices",
        json={
            "device_ids": [str(device_id) for device_id in device_ids],
            "device_set_number": number,
        },
        headers=headers,
    )
