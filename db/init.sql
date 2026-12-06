-- Runs once, the first time the Postgres container starts with an empty volume.
-- Stage 1 schema: deliberately simple, deliberately missing protections.
-- [STAGE 2] Seat holds + a unique constraint against double booking.
-- Schema changes need a fresh volume:  docker compose down -v && docker compose up -d --build

CREATE TABLE trains (
    id               INT PRIMARY KEY,
    name             TEXT NOT NULL,
    tatkal_seats     INT  NOT NULL,
    fare             INT  NOT NULL,           -- rupees
    booking_opens_at TIMESTAMPTZ NOT NULL
);

-- One row per physical seat.
CREATE TABLE seats (
    train_id INT  NOT NULL REFERENCES trains(id),
    seat_no  INT  NOT NULL,
    status   TEXT NOT NULL DEFAULT 'AVAILABLE',   -- AVAILABLE | HELD | BOOKED
    -- [STAGE 2] Who is holding this seat, and until when.
    held_by_booking INT,
    held_until      TIMESTAMPTZ,
    PRIMARY KEY (train_id, seat_no)
);

CREATE TABLE users (
    id       SERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL
);

-- Fake auth: a random token per login, looked up on every request.
CREATE TABLE sessions (
    token   TEXT PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(id)
);

CREATE TABLE bookings (
    id         SERIAL PRIMARY KEY,
    user_id    INT  NOT NULL REFERENCES users(id),
    train_id   INT  NOT NULL REFERENCES trains(id),
    seat_no    INT  NOT NULL,
    -- [STAGE 2] HELD | CONFIRMED | PAYMENT_FAILED | EXPIRED   (PENDING_PAYMENT is gone)
    status     TEXT NOT NULL,
    hold_expires_at TIMESTAMPTZ,  -- [STAGE 2] seat is ours until this time, then released
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- [STAGE 2] SAFETY NET: at most ONE confirmed booking per seat, enforced by the
-- database itself. It's a "partial" unique index: it only covers CONFIRMED rows,
-- so a seat can still have many old FAILED/EXPIRED bookings in its history.
-- Even if the app code has a bug, Postgres rejects the second confirmation.
CREATE UNIQUE INDEX one_confirmed_booking_per_seat
    ON bookings (train_id, seat_no) WHERE status = 'CONFIRMED';

-- [STAGE 2] Helps the sweeper find expired holds quickly.
CREATE INDEX bookings_held_expiry ON bookings (hold_expires_at) WHERE status = 'HELD';

-- The "bank's" ledger. Written ONLY by the payment service.
-- It is the source of truth for "was this person's money taken?".
CREATE TABLE payment_ledger (
    id         SERIAL PRIMARY KEY,
    booking_id INT  NOT NULL,
    user_id    INT  NOT NULL,
    amount     INT  NOT NULL,
    status     TEXT NOT NULL,    -- SUCCESS | FAILED
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Seed: 1 train, 100 Tatkal seats. Window opens far in the future until /admin/reset is called.
INSERT INTO trains (id, name, tatkal_seats, fare, booking_opens_at)
VALUES (12951, 'Mumbai Rajdhani', 100, 3500, now() + interval '1 day');

INSERT INTO seats (train_id, seat_no)
SELECT 12951, g FROM generate_series(1, 100) AS g;
