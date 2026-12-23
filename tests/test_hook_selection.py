from tests.conftest import register
from tests.test_engine import idea_seed
from tests.test_pipeline import IDEA


async def test_select_hook_updates_script_preserves_options_versions_and_locks(harness):
    client, factory, _ = harness
    headers, _ = await register(client)
    idea = await idea_seed(factory)
    path = f"/api/v1/content-ideas/{idea}/hook-selection"
    request_headers = {**headers, "Idempotency-Key": "select-hook-smoke"}
    body = {"expected_version": 1, "option": 1}
    result = await client.post(path, headers=request_headers, json=body)
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["version"] == 2
    assert data["content"]["hook"] == IDEA["alternative_hooks"][0]
    assert data["content"]["script"][0]["text"] == data["content"]["hook"]
    assert {data["content"]["hook"], *data["content"]["alternative_hooks"]} == {
        IDEA["hook"],
        *IDEA["alternative_hooks"],
    }
    assert set(data["locks"]) == {"hook", "alternative_hooks", "script"}
    chips = (
        await client.get(
            "/api/v1/steering-chips", headers=headers, params={"element": "hook", "idea_id": idea}
        )
    ).json()
    assert chips["chips"] == []
    assert chips["unavailable_reason"] == "explicit_unlock_required"
    assert chips["version"] == 2
    repeated = await client.post(path, headers=request_headers, json=body)
    assert repeated.json() == data
    locked = await client.post(
        path,
        headers={**headers, "Idempotency-Key": "select-hook-again"},
        json={"expected_version": 2, "option": 1},
    )
    assert locked.status_code == 409
    history = (await client.get(f"/api/v1/content-ideas/{idea}/versions", headers=headers)).json()
    assert history["versions"][0]["content"] == IDEA
    assert history["remaining_regenerations"] == 3
    other, _ = await register(client, "other")
    forbidden = await client.post(
        path, headers={**other, "Idempotency-Key": "other-hook-select"}, json=body
    )
    assert forbidden.status_code == 404
    forbidden_chips = await client.get(
        "/api/v1/steering-chips", headers=other, params={"element": "hook", "idea_id": idea}
    )
    assert forbidden_chips.status_code == 404
