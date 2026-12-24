import pytest
from pydantic import ValidationError

from ad_sales.platform.config import Settings


def test_defaults_match_the_budget_in_the_design() -> None:
    assert Settings().max_connections_used == 61


def test_reads_prefixed_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADS_API_PROCESSES", "2")
    assert Settings().api_processes == 2


def test_connection_budget_fits_exactly() -> None:
    # 61 used + 3 reserved + 10 headroom
    assert Settings(db_max_connections=74)


@pytest.mark.parametrize(
    "overrides",
    [
        {"db_max_connections": 73},
        {"api_processes": 8},
        {"api_max_overflow": 20},
        {"worker_processes": 20},
        {"db_connection_headroom": 50},
    ],
)
def test_refuses_a_connection_budget_that_does_not_fit(
    overrides: dict[str, int],
) -> None:
    with pytest.raises(ValidationError, match="connection budget"):
        Settings.model_validate(overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"lock_timeout_ms": 5_000},  # equal to the statement timeout
        {"lock_timeout_ms": 6_000},
        {"statement_timeout_ms": 15_000},  # equal to the request timeout
        {"request_timeout_s": 4},
    ],
)
def test_refuses_timeouts_out_of_order(overrides: dict[str, int]) -> None:
    with pytest.raises(ValidationError, match="timeouts must satisfy"):
        Settings.model_validate(overrides)


def test_database_password_stays_out_of_repr() -> None:
    settings = Settings.model_validate(
        {"database_url": "postgresql+psycopg://ads:hunter2@db/ads"}
    )
    assert "hunter2" not in repr(settings)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"consumer_time_limit_s": 30}, "consumer_time_limit"),
        ({"inbox_retention_days": 13}, "inbox_retention"),
    ],
)
def test_refuses_queue_settings_that_could_repeat_a_message(
    overrides: dict[str, int], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings.model_validate(overrides)
