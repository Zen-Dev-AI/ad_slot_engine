from collections import Counter
from itertools import pairwise
from typing import Any
from uuid import uuid4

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
            for path in ("", "/how-it-works", "/shared.js", f"/events/{uuid4()}"):
                assert (await http.get(f"/demo{path}")).status_code == 404
            assert (await http.post("/demo/rush")).status_code == 404


def assert_one_at_a_time(answers: list[dict[str, Any]]) -> None:
    """The timings the page draws: in order, and the lock has one owner."""
    for a in answers:
        assert 0 <= a["connected_ms"] <= a["locked_ms"] <= a["unlocked_ms"] <= a["ms"]
    # An owner's end is measured after the database freed the lock, so the next
    # one can seem to start a little early. Their starts can't be that close.
    owners = sorted(answers, key=lambda a: a["locked_ms"])
    overlap = sum(
        max(0, first["unlocked_ms"] - second["locked_ms"])
        for first, second in pairwise(owners)
    )
    held = sum(a["unlocked_ms"] - a["locked_ms"] for a in answers)
    assert overlap < held / 2


async def test_the_path_of_a_bumped_spot(world: World) -> None:
    _, spot = await world.bumped()
    await world.bumped()  # another one, which must not show up
    offer = await world.offer(spot, world.new_break())
    await world.booking.accept_offer(world.caller, offer.id)
    app = create_app(world.settings.model_copy(update={"env": "dev"}))
    async with (
        LifespanManager(app),
        AsyncClient(transport=ASGITransport(app), base_url="http://test") as http,
    ):
        assert (await http.get(f"/demo/events/{spot}")).status_code == 401
        headers = {"Authorization": f"Bearer key-{world.new_caller('ae').name}"}
        answer = await http.get(f"/demo/events/{spot}", headers=headers)
    assert [e["type"] for e in answer.json()] == [
        "booking.spot.preempted.v1",
        "booking.makegood.offered.v1",
        "booking.makegood.accepted.v1",
    ]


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
        for path, type_ in {
            "": "text/html",
            "/how-it-works": "text/html",
            "/shared.js": "text/javascript",
            "/shared.css": "text/css",
        }.items():
            page = await http.get(f"/demo{path}")
            assert page.status_code == 200
            assert page.headers["content-type"].startswith(type_)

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
            assert_one_at_a_time(answer.json()["answers"])
    assert world.booked(break_id) == 120
    # Both rushes used the same 100 lines.
    assert world.sql("SELECT count(*) FROM order_lines") == [100]
    await world.assert_invariants()
