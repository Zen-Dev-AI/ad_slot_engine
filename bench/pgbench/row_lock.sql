-- Option A, database part only: lock, look, update.
BEGIN;
SELECT capacity_seconds, booked_seconds FROM pgbench_breaks
WHERE id = '00000000-0000-0000-0000-000000000001' FOR UPDATE;
UPDATE pgbench_breaks SET booked_seconds = booked_seconds + 30
WHERE id = '00000000-0000-0000-0000-000000000001'
  AND booked_seconds + 30 <= capacity_seconds;
COMMIT;
