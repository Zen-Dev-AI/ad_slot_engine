import json
import logging
from collections.abc import Iterator

import pytest
import structlog

from ad_sales.platform.logs import FlattenStructlogRecords, configure_logging


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers, root.level = handlers, level


def lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_our_logs_and_library_logs_share_one_json_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging()
    with structlog.contextvars.bound_contextvars(request_id="r1"):
        structlog.stdlib.get_logger("ours").info("hold_placed", hold_id=7)
        logging.getLogger("library").warning("slow by %d ms", 5)

    ours, library = lines(capsys)
    assert ours["event"] == "hold_placed"
    assert ours["hold_id"] == 7
    assert library["event"] == "slow by 5 ms"
    assert ours["request_id"] == library["request_id"] == "r1"
    assert ours.keys() - {"hold_id"} == library.keys()


def test_an_exception_is_one_line_with_its_traceback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging()
    try:
        int("boom")
    except ValueError:
        structlog.stdlib.get_logger("ours").exception("failed")

    (line,) = lines(capsys)
    assert "ValueError: invalid literal" in str(line["exception"])


def test_opentelemetry_gets_a_plain_record() -> None:
    record = logging.makeLogRecord(
        {
            "name": "ours",
            "msg": {"event": "failed", "module": "x", "ids": [1], "level": "error"},
            "_logger": object(),
        }
    )
    flat = FlattenStructlogRecords().filter(record)

    assert isinstance(flat, logging.LogRecord)
    assert flat.getMessage() == "failed"
    assert vars(flat)["module_"] == "x"  # didn't overwrite the record's own
    assert vars(flat)["ids"] == "[1]"
    assert "_logger" not in vars(flat)
    assert isinstance(record.msg, dict)  # other handlers still get the original
