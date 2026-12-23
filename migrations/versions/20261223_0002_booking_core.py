"""Booking core: inventory, orders, holds, spots and their history.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-23
"""

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | None = None
depends_on: str | None = None

TABLES = """
CREATE TABLE stations (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    call_sign text NOT NULL UNIQUE,
    time_zone text NOT NULL,
    broadcast_day_start time NOT NULL
);
CREATE TABLE dayparts (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    station_id uuid NOT NULL REFERENCES stations,
    code text NOT NULL,
    UNIQUE (station_id, code)
);
CREATE TABLE classes_of_time (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    station_id uuid NOT NULL REFERENCES stations,
    code text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('fixed', 'with_notice', 'immediate')),
    rank int NOT NULL,
    notice interval NOT NULL DEFAULT '0',
    UNIQUE (station_id, code),
    CHECK ((kind = 'with_notice') = (notice > interval '0'))
);
CREATE TABLE product_categories (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    name text NOT NULL UNIQUE
);
CREATE TABLE advertisers (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    name text NOT NULL UNIQUE
);
CREATE TABLE breaks (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    station_id uuid NOT NULL REFERENCES stations,
    daypart_id uuid NOT NULL REFERENCES dayparts,
    program text NOT NULL,
    airs_at timestamptz NOT NULL,
    broadcast_date date NOT NULL,
    capacity_seconds int NOT NULL,
    booked_seconds int NOT NULL DEFAULT 0,
    UNIQUE (station_id, airs_at),
    CONSTRAINT breaks_capacity CHECK (booked_seconds BETWEEN 0 AND capacity_seconds)
) WITH (fillfactor = 90); -- room on each page for HOT updates of booked_seconds
CREATE INDEX breaks_avails ON breaks (daypart_id, airs_at);

CREATE TABLE orders (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    advertiser_id uuid NOT NULL REFERENCES advertisers,
    product_category_id uuid NOT NULL REFERENCES product_categories,
    agency text,
    estimate_number text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE order_lines (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    order_id uuid NOT NULL REFERENCES orders,
    daypart_id uuid NOT NULL REFERENCES dayparts,
    class_id uuid NOT NULL REFERENCES classes_of_time,
    flight daterange NOT NULL CHECK (NOT isempty(flight)),
    length_seconds int NOT NULL CHECK (length_seconds IN (15, 30, 60)),
    spots_per_week int NOT NULL CHECK (spots_per_week > 0),
    rate_cents bigint NOT NULL CHECK (rate_cents >= 0)
);
CREATE INDEX order_lines_order ON order_lines (order_id);

CREATE TABLE holds (
    id uuid PRIMARY KEY,
    order_line_id uuid NOT NULL REFERENCES order_lines,
    purpose text NOT NULL CHECK (purpose IN ('sale', 'makegood')),
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'confirmed', 'released', 'expired')),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE spots (
    id uuid PRIMARY KEY,
    order_line_id uuid NOT NULL REFERENCES order_lines,
    break_id uuid NOT NULL REFERENCES breaks,
    hold_id uuid REFERENCES holds,
    status text NOT NULL CHECK (status IN ('held', 'confirmed', 'preempted',
        'cancelled', 'released', 'expired', 'made_good')),
    position text NOT NULL DEFAULT 'any' CHECK (position IN ('any', 'first', 'last')),
    created_at timestamptz NOT NULL DEFAULT now(),
    -- Copied from the order, line and break, so the rules below are checks on
    -- one row. The sources have no update path.
    length_seconds int NOT NULL,
    advertiser_id uuid NOT NULL REFERENCES advertisers,
    product_category_id uuid NOT NULL REFERENCES product_categories,
    airs_at timestamptz NOT NULL,
    rate_cents bigint NOT NULL,
    class_rank int NOT NULL,
    class_kind text NOT NULL,
    notice interval NOT NULL,
    hold_expires_at timestamptz,
    -- Facts about the preemption, true at that moment.
    preempted_at timestamptz,
    preempted_by_spot_id uuid REFERENCES spots,
    preempted_by_class_rank int,
    preempted_by_rate_cents bigint,

    CONSTRAINT spots_held_expire
        CHECK ((status = 'held') = (hold_expires_at IS NOT NULL)),
    CONSTRAINT spots_held_has_hold CHECK (status <> 'held' OR hold_id IS NOT NULL),
    CONSTRAINT spots_hold_before_airing CHECK (hold_expires_at <= airs_at),
    CONSTRAINT spots_preempted_before_airing CHECK (preempted_at < airs_at),
    CONSTRAINT spots_preempted_has_time CHECK (
        (status IN ('preempted', 'made_good')) = (preempted_at IS NOT NULL)),
    CONSTRAINT spots_preemption_order CHECK (preempted_at IS NULL OR (
        preempted_by_spot_id IS NOT NULL
        AND preempted_by_class_rank IS NOT NULL
        AND preempted_by_rate_cents IS NOT NULL
        AND (preempted_by_class_rank, preempted_by_rate_cents)
            > (class_rank, rate_cents))),
    CONSTRAINT spots_fixed CHECK (preempted_at IS NULL OR class_kind <> 'fixed'),
    CONSTRAINT spots_notice CHECK (preempted_at IS NULL
        OR class_kind <> 'with_notice' OR preempted_at <= airs_at - notice),
    -- Deferrable: a bumping spot must exist before its victims can point to it.
    CONSTRAINT spots_separation EXCLUDE USING gist (
        break_id WITH =, product_category_id WITH =, advertiser_id WITH <>
    ) WHERE (status IN ('held', 'confirmed')) DEFERRABLE INITIALLY IMMEDIATE
);
CREATE UNIQUE INDEX spots_bookend ON spots (break_id, position)
    WHERE position IN ('first', 'last') AND status IN ('held', 'confirmed');
CREATE INDEX spots_live ON spots (break_id) WHERE status IN ('held', 'confirmed');
CREATE INDEX spots_expiring ON spots (break_id, hold_expires_at)
    WHERE status = 'held';
CREATE INDEX spots_hold ON spots (hold_id);
CREATE INDEX spots_line ON spots (order_line_id);

CREATE TABLE spot_history (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    spot_id uuid NOT NULL REFERENCES spots,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    from_status text,
    to_status text NOT NULL,
    actor text NOT NULL,
    reason text,
    trace_id text
);
CREATE INDEX spot_history_spot ON spot_history (spot_id, id);

CREATE TABLE api_clients (
    id uuid PRIMARY KEY DEFAULT uuidv7(),
    name text NOT NULL UNIQUE,
    key_hash bytea NOT NULL UNIQUE,
    role text NOT NULL CHECK (role IN ('ae', 'traffic', 'agent'))
);
CREATE TABLE idempotency_keys (
    client_id uuid NOT NULL REFERENCES api_clients,
    key text NOT NULL,
    request_hash bytea NOT NULL,
    response jsonb,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (client_id, key)
);
CREATE INDEX idempotency_keys_expiry ON idempotency_keys (expires_at);
CREATE TABLE worker_loops (
    name text PRIMARY KEY,
    last_success_at timestamptz NOT NULL
);
"""

# SECURITY DEFINER: the app role can't write history itself, only cause it.
# Postgres doesn't allow transition tables on a combined INSERT OR UPDATE
# trigger, hence two.
HISTORY = """
CREATE FUNCTION record_spot_insert() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = booking, pg_temp AS $$
BEGIN
    INSERT INTO spot_history (spot_id, from_status, to_status, actor, reason, trace_id)
    SELECT id, NULL, status,
           coalesce(nullif(current_setting('ads.actor', true), ''), session_user),
           nullif(current_setting('ads.reason', true), ''),
           nullif(current_setting('ads.trace_id', true), '')
    FROM new_rows;
    RETURN NULL;
END $$;
CREATE FUNCTION record_spot_update() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = booking, pg_temp AS $$
BEGIN
    INSERT INTO spot_history (spot_id, from_status, to_status, actor, reason, trace_id)
    SELECT n.id, o.status, n.status,
           coalesce(nullif(current_setting('ads.actor', true), ''), session_user),
           nullif(current_setting('ads.reason', true), ''),
           nullif(current_setting('ads.trace_id', true), '')
    FROM new_rows n JOIN old_rows o USING (id)
    WHERE n.status <> o.status;
    RETURN NULL;
END $$;
CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$;

CREATE TRIGGER spots_insert_history AFTER INSERT ON spots
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION record_spot_insert();
CREATE TRIGGER spots_update_history AFTER UPDATE ON spots
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION record_spot_update();
CREATE TRIGGER spot_history_append_only BEFORE UPDATE OR DELETE ON spot_history
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_change();
"""

# Processes run as this role (ADS_DB_ROLE); migrations and the seed as the owner.
GRANTS = """
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ads_app') THEN
        CREATE ROLE ads_app NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA booking TO ads_app;
GRANT SELECT ON ALL TABLES IN SCHEMA booking TO ads_app;
GRANT INSERT ON orders, order_lines, holds, spots TO ads_app;
GRANT UPDATE (booked_seconds) ON breaks TO ads_app;
-- FOR UPDATE needs an UPDATE privilege on some column; the terms stay read-only.
GRANT UPDATE (id) ON order_lines TO ads_app;
GRANT UPDATE (status) ON holds TO ads_app;
GRANT UPDATE (status, hold_expires_at, preempted_at, preempted_by_spot_id,
    preempted_by_class_rank, preempted_by_rate_cents) ON spots TO ads_app;
GRANT INSERT, UPDATE, DELETE ON idempotency_keys TO ads_app;
GRANT INSERT, UPDATE ON worker_loops TO ads_app;
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute("SET LOCAL search_path = booking, public")
    for block in (TABLES, HISTORY, GRANTS):
        op.execute(block)


def downgrade() -> None:
    # The role stays: it belongs to the whole cluster, not to this database.
    op.execute("""
        DROP TABLE booking.worker_loops, booking.idempotency_keys,
            booking.api_clients, booking.spot_history, booking.spots, booking.holds,
            booking.order_lines, booking.orders, booking.breaks,
            booking.advertisers, booking.product_categories,
            booking.classes_of_time, booking.dayparts, booking.stations
    """)
    op.execute("""
        DROP FUNCTION booking.record_spot_insert, booking.record_spot_update,
            booking.refuse_change
    """)
    op.execute("REVOKE USAGE ON SCHEMA booking FROM ads_app")
