-- One hot break in a table shaped like booking.breaks, away from the real data.
-- The capacity never runs out: this measures the lock, not refusals.
DROP TABLE IF EXISTS pgbench_breaks;
CREATE TABLE pgbench_breaks (
    id uuid PRIMARY KEY,
    airs_at timestamptz NOT NULL,
    capacity_seconds bigint NOT NULL,
    booked_seconds bigint NOT NULL DEFAULT 0,
    CHECK (booked_seconds BETWEEN 0 AND capacity_seconds)
) WITH (fillfactor = 90);
INSERT INTO pgbench_breaks (id, airs_at, capacity_seconds)
SELECT CASE i WHEN 1 THEN '00000000-0000-0000-0000-000000000001'::uuid ELSE uuidv7() END,
       now() + i * interval '10 min', 1000000000000
FROM generate_series(1, 10000) i;
VACUUM ANALYZE pgbench_breaks;
