-- Runs once, the first time the Postgres container starts with an empty volume.
-- Stage 1 schema: deliberately simple, deliberately missing protections.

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
    status   TEXT NOT NULL DEFAULT 'AVAILABLE',   -- AVAILABLE | BOOKED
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
    status     TEXT NOT NULL,    -- PENDING_PAYMENT | CONFIRMED | PAYMENT_FAILED
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    -- NOTE: no UNIQUE (train_id, seat_no) for confirmed bookings.
    -- Nothing at the database level stops two people owning the same seat.
);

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
