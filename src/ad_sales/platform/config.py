"""Settings, read once from ``ADS_*`` environment variables (and ``.env``).

Related values are validated together: a process refuses to start when they
disagree, instead of failing later under load.
"""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ADS_", env_file=".env", extra="ignore", frozen=True
    )

    env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # Postgres. The psycopg driver serves both the async app and sync Alembic.
    # 127.0.0.1, not localhost: on Windows that tries IPv6 first, and each new
    # connection waits 2 s for it to fail.
    database_url: SecretStr = SecretStr(
        "postgresql+psycopg://ads:ads@127.0.0.1:5435/ads"
    )
    # Processes switch to this role, so its grants apply, not the owner's.
    db_role: str = Field(default="ads_app", pattern=r"^[a-z_]+$")
    db_connect_timeout_s: int = Field(default=2, ge=2)  # libpq's own minimum
    db_pool_timeout_s: float = Field(default=2.0, gt=0)

    # Timeouts, shortest first: waiting for a lock, one statement, one request.
    lock_timeout_ms: int = Field(default=2_000, gt=0)
    statement_timeout_ms: int = Field(default=5_000, gt=0)
    idle_in_transaction_timeout_ms: int = Field(default=10_000, gt=0)
    request_timeout_s: float = Field(default=15.0, gt=0)

    # The connection budget: every process that can hold connections.
    api_processes: int = Field(default=4, ge=1)
    # No overflow: those connections are closed after each use, so a busy API
    # would spend its time connecting.
    api_pool_size: int = Field(default=12, ge=1)
    api_max_overflow: int = Field(default=0, ge=0)
    worker_processes: int = Field(default=2, ge=1)
    worker_pool_size: int = Field(default=5, ge=1)
    db_max_connections: int = Field(default=100, ge=1)
    db_reserved_connections: int = Field(default=3, ge=0)
    db_connection_headroom: int = Field(default=10, ge=0)

    # At most a quarter of the shortest hold (60 s), so expired seconds don't
    # stay blocked for long compared to the hold itself.
    hold_sweeper_interval_s: float = Field(default=5.0, gt=0, le=15)
    invariant_check_interval_s: float = Field(default=60.0, gt=0)
    purge_interval_s: float = Field(default=3_600.0, gt=0)
    metrics_interval_s: float = Field(default=10.0, gt=0)

    # The queue. SQS-compatible; locally ElasticMQ, which takes any credentials.
    queue_endpoint_url: str | None = "http://127.0.0.1:9334"  # None: AWS itself
    queue_region: str = "elasticmq"
    queue_access_key: SecretStr = SecretStr("local")
    queue_secret_key: SecretStr = SecretStr("local")
    queue_name: str = "ads-makegood-planner"  # its dead-letter queue adds "-dlq"
    queue_wait_s: int = Field(default=3, ge=0, le=20)
    queue_visibility_timeout_s: int = Field(default=30, gt=0)
    queue_retention_days: int = Field(default=14, gt=0)  # SQS's maximum, for the DLQ
    consumer_time_limit_s: float = Field(default=10.0, gt=0)

    outbox_relay_interval_s: float = Field(default=0.2, gt=0)
    outbox_retention_days: int = Field(default=7, gt=0)
    inbox_retention_days: int = Field(default=14, gt=0)

    max_body_bytes: int = Field(default=256 * 1024, gt=0)

    # OpenTelemetry, exported over OTLP/HTTP.
    otel_enabled: bool = False
    # The share of requests that are traced. A trace has a span per SQL statement,
    # which costs about a third of the request's CPU time.
    otel_trace_ratio: float = Field(default=1.0, ge=0, le=1)
    otel_endpoint: str = "http://127.0.0.1:4328"

    @property
    def max_connections_used(self) -> int:
        """The most Postgres connections all processes can open together."""
        api = self.api_processes * (self.api_pool_size + self.api_max_overflow)
        # Each worker also keeps one session outside the pool for loop locks.
        worker = self.worker_processes * (self.worker_pool_size + 1)
        migrate = 1
        return api + worker + migrate

    @model_validator(mode="after")
    def _connection_budget_fits(self) -> Self:
        available = (
            self.db_max_connections
            - self.db_reserved_connections
            - self.db_connection_headroom
        )
        if self.max_connections_used > available:
            raise ValueError(
                f"connection budget: processes can open {self.max_connections_used} "
                f"connections, but only {available} are available "
                f"({self.db_max_connections} max - {self.db_reserved_connections} "
                f"reserved - {self.db_connection_headroom} headroom)"
            )
        return self

    @model_validator(mode="after")
    def _timeouts_are_ordered(self) -> Self:
        # Otherwise the outer timeout always fires first and hides which one
        # was the cause: a lock wait would be reported as a slow statement.
        if not (
            self.lock_timeout_ms
            < self.statement_timeout_ms
            < self.request_timeout_s * 1000
        ):
            raise ValueError(
                "timeouts must satisfy lock_timeout < statement_timeout < "
                f"request_timeout, got {self.lock_timeout_ms} ms, "
                f"{self.statement_timeout_ms} ms, {self.request_timeout_s} s"
            )
        return self

    @model_validator(mode="after")
    def _messages_are_handled_once(self) -> Self:
        if self.consumer_time_limit_s >= self.queue_visibility_timeout_s:
            raise ValueError(
                "consumer_time_limit must be shorter than queue_visibility_timeout, "
                "or a second consumer gets a message that is still being handled"
            )
        if self.inbox_retention_days < self.queue_retention_days:
            raise ValueError(
                "inbox_retention must be at least queue_retention, or an old "
                "message could take effect a second time"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
