-- Option C, database part only: one guarded statement, its own transaction.
UPDATE pgbench_breaks SET booked_seconds = booked_seconds + 30
WHERE id = '00000000-0000-0000-0000-000000000001'
  AND booked_seconds + 30 <= capacity_seconds;
