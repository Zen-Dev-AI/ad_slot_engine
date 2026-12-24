from collections import Counter

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from ad_sales.entrypoints.api import create_app
from tests.integration.world import World

pytestmark = pytest.mark.anyio


async def test_the_demo_exists_only_in_development(world: World) -> None:
    for env in ("test", "prod"):
        app = create_app(world.settings.model_copy(update={"env": env}))
        async with AsyncClient(
            transport=ASGITransport(app), base_url="http://test"
        ) as http:
            assert (await http.get("/demo")).status_code == 404
            assert (await http.post("/demo/rush")).status_code == 404


async def test_a_rush_fills_the_break_and_no_more(world: World) -> None:
    for i in range(7):
        world.named("advertisers", f"Adv {i}")
    for i in range(5):
        world.named("product_categories", f"cat {i}")
    break_id = world.new_break(capacity=120)
    app = create_app(world.settings.model_copy(update={"env": "dev"}))
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://test") as http,
    ):
        page = await http.get("/demo")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")

        body = {
            "break_id": str(break_id),
            "daypart_id": str(world.daypart),
            "class_id": str(world.classes["IP"]),
        }
        headers = {"Idempotency-Key": "demo-test-key"}
        assert (
            await http.post("/demo/rush", json=body, headers=headers)
        ).status_code == 401

        headers["Authorization"] = f"Bearer key-{world.new_caller('ae').name}"
        for expected in (4, 0):  # the second rush finds the break full
            answer = await http.post("/demo/rush", json=body, headers=headers)
            assert answer.status_code == 200, answer.text
            outcomes = Counter(a["outcome"] for a in answer.json()["answers"])
            assert outcomes["ok"] == expected
            assert outcomes.total() == 100
            assert set(outcomes) <= {"ok", "break_full", "separation_conflict"}
    assert world.booked(break_id) == 120
    # Both rushes used the same 100 lines.
    assert world.sql("SELECT count(*) FROM order_lines") == [100]
    await world.assert_invariants()
