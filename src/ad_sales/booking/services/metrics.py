"""Booking metrics. Names are Prometheus names, as listed in design section 12."""

from opentelemetry import metrics

meter = metrics.get_meter("ad_sales.booking")

requests = meter.create_counter(
    "booking_requests_total", description="Writes by operation and outcome"
)
lock_wait = meter.create_histogram(
    "booking_lock_wait_seconds",
    unit="s",
    description="Time to lock a request's breaks",
    explicit_bucket_boundaries_advisory=[
        0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2,
    ],
)  # fmt: skip
capacity_violations = meter.create_gauge("booking_capacity_violations")
counter_drift = meter.create_gauge("booking_counter_drift_breaks")
separation_violations = meter.create_gauge("booking_separation_violations")
hold_expiry_lag = meter.create_gauge(
    "hold_expiry_lag_seconds",
    unit="s",
    description="Age of the oldest expired hold still taking up seconds",
)
makegood_backlog = meter.create_gauge(
    "makegood_backlog",
    description="Preempted spots with no open, accepted or rejected offer",
)
outbox_lag = meter.create_gauge(
    "outbox_lag_seconds",
    unit="s",
    description="Age of the oldest event not yet published",
)
dlq_depth = meter.create_gauge(
    "dlq_depth", description="Messages in the dead-letter queues"
)
loop_age = meter.create_gauge(
    "worker_loop_last_success_age_seconds",
    unit="s",
    description="Time since each worker loop last succeeded",
)

# Set from one query by ``loops.gauges``, keyed by its column names.
DATABASE_GAUGES = {
    "hold_expiry_lag": hold_expiry_lag,
    "makegood_backlog": makegood_backlog,
    "outbox_lag": outbox_lag,
}
