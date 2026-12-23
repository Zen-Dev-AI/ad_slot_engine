-- Run after every load test. One row per rule; anything but 0 fails the run.
WITH live AS (
    SELECT break_id, sum(length_seconds) AS seconds FROM booking.spots
    WHERE status IN ('held', 'confirmed') GROUP BY break_id
)
SELECT 'breaks over capacity' AS rule, count(*) AS violations
FROM booking.breaks b LEFT JOIN live l ON l.break_id = b.id
WHERE greatest(b.booked_seconds, coalesce(l.seconds, 0)) > b.capacity_seconds
UNION ALL
SELECT 'counter differs from the spots', count(*)
FROM booking.breaks b LEFT JOIN live l ON l.break_id = b.id
WHERE b.booked_seconds <> coalesce(l.seconds, 0)
UNION ALL
SELECT 'competitors in one break', count(*) FROM (
    SELECT FROM booking.spots WHERE status IN ('held', 'confirmed')
    GROUP BY break_id, product_category_id
    HAVING count(DISTINCT advertiser_id) > 1) x
UNION ALL
-- Against the bumping spot itself, not the copy the CHECK sees.
SELECT 'illegal preemptions', count(*)
FROM booking.spots v LEFT JOIN booking.spots b ON b.id = v.preempted_by_spot_id
WHERE v.preempted_at IS NOT NULL AND (
    b.id IS NULL OR b.break_id <> v.break_id
    OR (b.class_rank, b.rate_cents) <= (v.class_rank, v.rate_cents)
    OR v.class_kind = 'fixed'
    OR (v.class_kind = 'with_notice' AND v.preempted_at > v.airs_at - v.notice)
    OR NOT EXISTS (SELECT FROM booking.spot_history h
                   WHERE h.spot_id = b.id AND h.to_status = 'confirmed'))
UNION ALL
SELECT 'spots that disagree with their hold', count(*)
FROM booking.spots s JOIN booking.holds h ON h.id = s.hold_id
WHERE (s.status = 'held' AND h.status NOT IN ('active', 'expired'))
   OR (s.status = 'confirmed' AND h.status <> 'confirmed')
UNION ALL
SELECT 'lines over their weekly spots', count(*) FROM (
    SELECT FROM booking.spots s
    JOIN booking.order_lines l ON l.id = s.order_line_id
    JOIN booking.breaks b ON b.id = s.break_id
    LEFT JOIN booking.holds h ON h.id = s.hold_id
    WHERE s.status IN ('held', 'confirmed', 'preempted', 'made_good')
      AND h.purpose IS DISTINCT FROM 'makegood'
    GROUP BY l.id, date_trunc('week', b.broadcast_date)
    HAVING count(*) > l.spots_per_week) x
UNION ALL
SELECT 'spots with two accepted makegoods', count(*) FROM (
    SELECT FROM booking.makegood_offers WHERE status = 'accepted'
    GROUP BY preempted_spot_id HAVING count(*) > 1) x
UNION ALL
SELECT 'preemptions without exactly one event', count(*) FROM (
    SELECT FROM booking.spots v
    LEFT JOIN booking.outbox o ON o.type = 'booking.spot.preempted.v1'
        AND (o.event #>> '{data,spot_id}')::uuid = v.id
    WHERE v.preempted_at IS NOT NULL
    GROUP BY v.id HAVING count(o.id) <> 1) x
UNION ALL
SELECT 'events still unpublished', count(*) FROM booking.outbox
WHERE published_at IS NULL
UNION ALL
SELECT 'preemptions the planner never handled', count(*)
FROM booking.outbox o
WHERE o.type = 'booking.spot.preempted.v1' AND NOT EXISTS (
    SELECT FROM booking.inbox i
    WHERE i.message_id = o.id AND i.consumer = 'makegood_planner')
