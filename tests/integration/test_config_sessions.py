"""Config sessions through the gateway: a password change ends the ones opened before it
(OPS-CONFIG-40).

The new password is the one the stack already has, so the stack signs in as before when
the test is over: the change stores a new hash all the same, and a session belongs to
the stored record. It skips where that password is not known from the environment (a
stack whose password was generated or chosen on the page) or is one the change route
does not take (its length).
"""

import os

import httpx
import pytest

PASSWORD = os.environ.get("CONFIG_ADMIN_PASSWORD") or "admin123!"


def _bearer(answer: httpx.Response) -> dict:
    return {"Authorization": f"Bearer {answer.json()['token']}"}


@pytest.mark.asyncio
async def test_a_password_change_ends_the_other_sessions_and_answers_one_that_goes_on(base_url):
    async with httpx.AsyncClient(verify=False, timeout=30.0) as client:
        config = f"{base_url}/config"
        first = await client.post(f"{config}/login", json={"password": PASSWORD})
        if first.status_code != 200:
            pytest.skip("the config password is not the one the environment names")
        if not 8 <= len(PASSWORD) <= 32:
            pytest.skip("the config password is outside the change route's length")
        other = _bearer(first)
        changer = _bearer(await client.post(f"{config}/login", json={"password": PASSWORD}))
        for session in (other, changer):
            assert (await client.get(f"{config}/settings", headers=session)).status_code == 200

        change = await client.post(
            f"{config}/change-password", json={"new_password": PASSWORD}, headers=changer
        )
        assert change.status_code == 200, change.text
        assert change.json()["message"] == "Password changed"

        for session in (other, changer):
            for path in ("settings", "apply/last"):
                answer = await client.get(f"{config}/{path}", headers=session)
                assert (answer.status_code, answer.json()) == (
                    401,
                    {"detail": "This session has ended; sign in again"},
                )
        goes_on = await client.get(f"{config}/settings", headers=_bearer(change))
        assert goes_on.status_code == 200

        again = await client.post(f"{config}/login", json={"password": PASSWORD})
        assert (again.status_code, again.json()["password_changed"]) == (200, True)
