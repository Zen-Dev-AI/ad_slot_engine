import asyncio
import signal
from collections.abc import Iterator

import pytest

from ad_sales.entrypoints.worker import stop_on_signals


@pytest.fixture
def restore_handlers() -> Iterator[None]:
    signals = (signal.SIGINT, signal.SIGTERM)
    before = [signal.getsignal(signum) for signum in signals]
    yield
    for signum, handler in zip(signals, before, strict=True):
        signal.signal(signum, handler)


@pytest.mark.anyio
@pytest.mark.usefixtures("restore_handlers")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
async def test_a_stop_signal_sets_the_event(signum: signal.Signals) -> None:
    stop = asyncio.Event()
    stop_on_signals(stop)
    signal.raise_signal(signum)
    await asyncio.wait_for(stop.wait(), 5)
