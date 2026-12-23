import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import Iterator

import pytest

from ad_sales.entrypoints.worker import run, stop_on_signals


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
async def test_a_stop_signal_ends_the_run(signum: signal.Signals) -> None:
    stop = asyncio.Event()
    stop_on_signals(stop)
    running = asyncio.create_task(run(stop))
    await asyncio.sleep(0)
    assert not running.done()

    signal.raise_signal(signum)

    await asyncio.wait_for(running, 5)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to send")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_the_worker_exits_cleanly_on_a_stop_signal(signum: signal.Signals) -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "ad_sales.entrypoints.cli", "worker"],
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert "worker_started" in process.stdout.readline()
        process.send_signal(signum)
        output, _ = process.communicate(timeout=10)
    finally:
        process.kill()

    assert process.returncode == 0, output
    assert signum.name in output
    assert "worker_stopped" in output
