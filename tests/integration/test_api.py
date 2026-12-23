from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import TextClause

from ad_sales.booking.adapters import store
from ad_sales.entrypoints.api import create_app
from tests.integration.world import World

pytestmark = pytest.mark.anyio


class Client:
    def __init__(self, http: AsyncClient, world: World) -> None:
        self.http = http
        self.world = world
        self.keys = {role: f"key-{world.new_caller(role).name}" for role in
                     ("ae", "traffic", "agent")}  # fmt: skip

    async def get(self, path: str, **params: Any) -> Response:
        headers = {"Authorization": f"Bearer {self.keys['ae']}"}
        return await self.http.get(f"/v1/booking{path}", headers=headers, params=params)

    async def post(
        self, path: str, body: Any = None, *, role: str = "ae", key: str | None = None
    ) -> Response:
        headers = {
            "Authorization": f"Bearer {self.keys[role]}",
            "Idempotency-Key": key or uuid4().hex,
        }
        return await self.http.post(f"/v1/booking{path}", headers=headers, json=body)


@pytest.fixture
async def client(world: World) -> AsyncIterator[Client]:
    app = create_app(world.settings)
    async with (
        LifespanManager(app),
        AsyncClient(
            transport=ASGITransport(app, raise_app_exceptions=False),
            base_url="http://test",
        ) as http,
    ):
        yield Client(http, world)


async def test_from_avails_to_a_cancelled_spot(client: Client) -> None:
    world = client.world
    break_id = world.new_break()
    order = await client.post(
        "/orders",
        {
            "advertiser_id": str(world.named("advertisers", "Ace")),
            "product_category_id": str(world.named("product_categories", "cars")),
        },
    )
    assert order.status_code == 201
    order_id = order.json()["id"]
    line = await client.post(
        f"/orders/{order_id}/lines",
        {
            "daypart_id": str(world.daypart),
            "class_id": str(world.classes["IP"]),
            "flight_start": "2026-01-01",
            "flight_end": "2100-01-01",
            "length_seconds": 30,
            "spots_per_week": 5,
            "rate_cents": 10_000,
        },
    )
    assert line.status_code == 201, line.text
    line_id = line.json()["id"]
    assert line.json()["flight_end"] == "2100-01-01"

    now = datetime.now(UTC)
    avails = await client.get(
        "/avails",
        daypart_id=world.daypart,
        **{"from": now.isoformat(), "to": (now + timedelta(days=35)).isoformat()},
    )
    assert [(a["break_id"], a["fits"]) for a in avails.json()] == [
        (str(break_id), True)
    ]

    hold = await client.post(
        "/holds", {"order_line_id": line_id, "spots": [{"break_id": str(break_id)}]}
    )
    assert hold.status_code == 201, hold.text
    hold_id = hold.json()["id"]
    confirmed = await client.post(f"/holds/{hold_id}/confirm")
    assert confirmed.json()["status"] == "confirmed"
    assert (await client.get(f"/holds/{hold_id}")).json() == confirmed.json()

    spot_id = confirmed.json()["spots"][0]["id"]
    cancelled = await client.post(f"/spots/{spot_id}/cancel", role="traffic")
    assert cancelled.json()["status"] == "cancelled"
    history = (await client.get(f"/spots/{spot_id}/history")).json()
    assert [h["to_status"] for h in history] == ["held", "confirmed", "cancelled"]
    spots = (await client.get("/spots", order_line_id=line_id)).json()["items"]
    assert [s["id"] for s in spots] == [spot_id]
    assert (await client.get(f"/orders/{order_id}")).json() == order.json()
    assert (await client.get(f"/orders/{order_id}/lines")).json() == [line.json()]
    assert (await client.get(f"/order-lines/{line_id}")).json() == line.json()


async def test_problems(client: Client) -> None:
    world = client.world
    line = str(world.new_line())
    full = str(world.new_break(capacity=15))
    refused = await client.post(
        "/holds", {"order_line_id": line, "spots": [{"break_id": full}]}
    )
    assert refused.status_code == 409
    assert refused.headers["content-type"] == "application/problem+json"
    body = refused.json()
    assert (body["code"], body["retryable"]) == ("break_full", False)
    assert body["breaks"] == [{"break_id": full, "remaining_seconds": 15}]

    invalid = await client.post("/holds", {"order_line_id": line, "spots": []})
    assert (invalid.status_code, invalid.json()["code"]) == (422, "validation_failed")
    for path in ("/holds/{}", "/orders/{}", "/order-lines/{}", "/spots/{}/history"):
        missing = await client.get(path.format(uuid4()))
        assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    bad_cursor = await client.get("/orders", cursor="!")
    assert bad_cursor.status_code == 422
    unknown = await client.http.get("/nowhere")
    assert unknown.json()["code"] == "not_found"


async def test_a_lock_timeout_asks_the_client_to_retry(client: Client) -> None:
    world = client.world
    break_id, line = world.new_break(), world.new_line()
    with world.owner.transaction():
        world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", break_id)
        response = await client.post(
            "/holds",
            {"order_line_id": str(line), "spots": [{"break_id": str(break_id)}]},
        )
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert (response.json()["code"], response.json()["retryable"]) == (
        "lock_timeout",
        True,
    )


async def test_auth(client: Client) -> None:
    url = "/v1/booking/stations"
    assert (await client.http.get(url)).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert (await client.http.get(url, headers=wrong)).status_code == 401
    assert (await client.get("/stations")).json()[0]["call_sign"] == "WTST"

    hold = await client.post(f"/holds/{uuid4()}/confirm", role="traffic")
    assert (hold.status_code, hold.json()["code"]) == (403, "forbidden")

    headers = {"Authorization": f"Bearer {client.keys['ae']}"}
    no_key = await client.http.post(
        f"{url[:-9]}/holds/{uuid4()}/confirm", headers=headers
    )
    assert no_key.status_code == 422


async def test_the_same_key_books_once(client: Client) -> None:
    world = client.world
    body = {
        "order_line_id": str(world.new_line()),
        "spots": [{"break_id": str(world.new_break())}],
    }
    first = await client.post("/holds", body, key="same-key")
    second = await client.post("/holds", body, key="same-key")
    assert (first.status_code, first.json()) == (second.status_code, second.json())


async def test_reference_data_and_pages(client: Client) -> None:
    world = client.world
    for path in ("dayparts", "classes-of-time", "product-categories", "advertisers"):
        assert (await client.get(f"/{path}")).status_code == 200
    for _ in range(5):
        world.new_line()
    seen, cursor = [], None
    while True:
        params = {"cursor": cursor} if cursor else {}
        page = (await client.get("/orders", limit=2, **params)).json()
        seen += [o["id"] for o in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [str(i) for i in world.sql("SELECT id FROM orders ORDER BY id")]


async def test_avails_show_conflicts_and_what_can_be_won(client: Client) -> None:
    world = client.world
    break_id = world.new_break(capacity=120)
    await world.book(world.new_line("Ace", rate=100), break_id)
    await world.hold(world.new_line("Law", "law", rate=100), break_id)
    await world.book(world.new_line("Food", "food", cls="P1"), break_id)
    now = datetime.now(UTC)
    response = await client.get(
        "/avails",
        daypart_id=world.daypart,
        product_category_id=world.named("product_categories", "cars"),
        advertiser_id=world.named("advertisers", "Best"),
        class_id=world.classes["P2"],
        rate_cents=100,
        **{"from": now.isoformat(), "to": (now + timedelta(days=35)).isoformat()},
    )
    (avail,) = response.json()
    assert avail["remaining_seconds"] == 30
    assert (avail["separation_conflict"], avail["fits"]) == (True, False)
    assert avail["winnable_seconds"] == 30  # not the held spot, nor the P1


async def test_an_oversized_body_is_refused(client: Client) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(300):
            yield b"x" * 1024

    headers = {
        "Authorization": f"Bearer {client.keys['ae']}",
        "Idempotency-Key": "big-body",
    }
    response = await client.http.post(
        "/v1/booking/holds", headers=headers, content=chunks()
    )
    assert (response.status_code, response.json()["code"]) == (413, "request_too_large")


async def test_from_a_full_break_to_an_accepted_makegood(client: Client) -> None:
    """Avails, hold, confirm, preempt, offer, reject, offer again, accept."""
    world = client.world
    full, other = str(world.new_break(30)), str(world.new_break(30))
    ours, theirs = world.new_line("Ace"), world.new_line("Law", "law", rate=20_000)
    hold = (
        await client.post(
            "/holds", {"order_line_id": str(ours), "spots": [{"break_id": full}]}
        )
    ).json()
    assert (await client.post(f"/holds/{hold['id']}/confirm")).status_code == 200
    now = datetime.now(UTC)
    avails = await client.get(
        "/avails",
        daypart_id=world.daypart,
        class_id=world.classes["IP"],
        rate_cents=20_000,
        **{"from": now.isoformat(), "to": (now + timedelta(days=35)).isoformat()},
    )
    winnable = {a["break_id"]: a["winnable_seconds"] for a in avails.json()}
    assert winnable == {full: 30, other: 0}

    preempt = {"order_line_id": str(theirs), "break_ids": [full]}
    assert (await client.post("/preemptions", preempt, role="agent")).status_code == 403
    preempted = await client.post("/preemptions", preempt, role="traffic")
    assert preempted.status_code == 201, preempted.text
    spot_id = preempted.json()["preempted"][0]["id"]
    assert spot_id == hold["spots"][0]["id"]

    offers = f"/spots/{spot_id}/makegood-offers"
    assert (await client.post(offers, {"break_id": other})).status_code == 403
    for answer, spot_status in (("reject", "preempted"), ("accept", "made_good")):
        offer = await client.post(offers, {"break_id": other}, role="agent")
        assert offer.status_code == 201, offer.text
        path = f"/makegood-offers/{offer.json()['id']}"
        assert (await client.get("/makegood-offers")).json()["items"] == [offer.json()]
        answered = await client.post(f"{path}/{answer}")
        assert answered.json()["status"] == f"{answer}ed"
        assert (await client.get(path)).json() == answered.json()
        assert world.statuses("spots", UUID(spot_id)) == [spot_status]
    history = (await client.get(f"/spots/{spot_id}/history")).json()
    statuses = [h["to_status"] for h in history]
    assert statuses == ["held", "confirmed", "preempted", "made_good"]
    await world.assert_invariants()


async def test_without_the_guard_the_check_still_stops_an_oversell(
    client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The regression test of docs/postmortems/guard-removed.md."""
    real = store.text

    def unguarded(sql: str) -> TextClause:
        guard = "AND b.booked_seconds + r.need <= b.capacity_seconds"
        return real(sql.replace(guard, ""))

    monkeypatch.setattr(store, "text", unguarded)
    world = client.world
    line, break_id = str(world.new_line()), world.new_break(30)
    body = {"order_line_id": line, "spots": [{"break_id": str(break_id)}]}
    assert (await client.post("/holds", body)).status_code == 201
    refused = await client.post("/holds", body)
    assert refused.status_code == 500
    assert refused.headers["content-type"] == "application/problem+json"
    assert refused.json()["code"] == "internal_error"
    assert "breaks_capacity" not in refused.text  # no internals in the answer
    assert world.booked(break_id) == 30
    await world.assert_invariants()
