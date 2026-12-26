-- The canonical demo seed uses current-relative timestamps. Normalize these
-- timestamp columns so a newly initialized target has a repeatable baseline.
UPDATE bookstore.users
SET created_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((id - 1) * INTERVAL '1 day');

UPDATE bookstore.addresses
SET created_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((id - 1) * INTERVAL '1 day');

UPDATE bookstore.orders
SET placed_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' - (id * INTERVAL '1 day');

UPDATE bookstore.payments
SET recorded_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((id - 1) * INTERVAL '1 day');

UPDATE bookstore.reviews
SET created_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((id - 1) * INTERVAL '1 day');

UPDATE bookstore.inventory_movements
SET recorded_at = TIMESTAMPTZ '2026-01-01 00:00:00+00' + ((id - 1) * INTERVAL '1 day');
