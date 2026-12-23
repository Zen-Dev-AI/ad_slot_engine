import asyncio
from collections.abc import AsyncIterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from ad_sales.platform.http import RequestContextMiddleware

pytestmark = pytest.mark.anyio


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware, timeout_s=0.05)

    @app.get("/fast")
    async def fast() -> str:
        return "ok"

    @app.get("/slow")
    async def slow() -> None:
        await asyncio.sleep(5)

    @app.get("/own-timeout")
    async def own_timeout() -> None:
        raise TimeoutError

    transport = ASGITransport(app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_a_request_id_is_echoed_and_the_request_logged(
    client: AsyncClient,
) -> None:
    with capture_logs() as logs:
        response = await client.get("/fast", headers={"X-Request-Id": "abc-1"})

    assert response.headers["x-request-id"] == "abc-1"
    (line,) = logs
    assert (line["event"], line["path"], line["status"]) == ("request", "/fast", 200)


async def test_an_unsafe_request_id_is_replaced(client: AsyncClient) -> None:
    response = await client.get("/fast", headers={"X-Request-Id": 'x" injected'})
    assert len(response.headers["x-request-id"]) == 32


async def test_a_request_over_the_limit_gets_a_retryable_503(
    client: AsyncClient,
) -> None:
    response = await client.get("/slow")
    assert response.status_code == 503
    assert response.json()["code"] == "request_timeout"
    assert response.json()["retryable"] is True
    assert response.headers["retry-after"] == "1"


async def test_an_unrelated_timeout_error_is_still_a_500(client: AsyncClient) -> None:
    response = await client.get("/own-timeout")
    assert response.status_code == 500
