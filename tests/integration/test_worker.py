"""The whole worker process against a real database."""

import os
import signal
import subprocess
import sys
import threading

import pytest

from ad_sales.entrypoints import worker
from ad_sales.platform.config import Settings
from tests.integration.world import World


@pytest.mark.anyio
async def test_expired_holds_are_swept_until_the_worker_is_stopped(
    world: World,
) -> None:
    hold = await world.hold(world.new_line(), world.new_break())
    world.expire(hold.id)
    settings = world.settings.model_copy(update={"hold_sweeper_interval_s": 0.05})
    environment = {
        **os.environ,
        "ADS_DATABASE_URL": settings.database_url.get_secret_value(),
        "ADS_QUEUE_ENDPOINT_URL": str(settings.queue_endpoint_url),
        "PYTHONUNBUFFERED": "1",
    }
    process = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-m", "ad_sales.entrypoints.cli", "worker"],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    watchdog = threading.Timer(20, process.kill)
    watchdog.start()
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if "holds_swept" in line:
                break
        assert world.statuses("holds", hold.id) == ["expired"]
        if sys.platform == "win32":
            return  # no way to send it a stop signal
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        assert process.returncode == 0, output
        assert "worker_stopped" in output
        assert "SIGTERM" in output
    finally:
        watchdog.cancel()
        process.kill()
        process.communicate()


def test_the_worker_starts_and_stops_in_process(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also covers Windows, and startup without a sweep to do."""
    monkeypatch.setattr(worker, "stop_on_signals", lambda stop: stop.set())
    worker.main(settings)
