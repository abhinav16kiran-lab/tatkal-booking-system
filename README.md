# Tatkal Booking System: learning system design by breaking it

At 10:00 am, lakhs of people hit IRCTC at the same second to grab a few hundred
Tatkal seats. This project rebuilds that problem in stages:

| Stage | Goal |
|---|---|
| 1 (tag `stage-1`) | A naive version that *will* break, so we can measure exactly how |
| **2 (current)** | Fix double booking: seat locking, a unique constraint, 5-minute seat holds |
| 3+ | Fix the remaining problems one at a time |

To see an older stage: `git checkout stage-1` (then `docker compose down -v && docker compose up -d --build`).

## What's in the box

```
app/          FastAPI booking API (login, search, book, pay, view) + report.py audit
payment/      Fake bank: each charge takes 1-3 s, 10% fail, every charge recorded in a ledger
db/init.sql   Postgres schema + seed (1 train, 100 Tatkal seats)
loadtest/     Locust script: 5,000 users all booking the instant the window opens
run_loadtest.sh   One command: reset -> rush -> audit
results/      Created by each run (CSV stats, HTML report, audit); git-ignored
```

```
 5,000 users ──► app (FastAPI, 4 workers) ──► Postgres (max 100 connections)
                        │
                        └──► payment (fake bank, 2 workers) ──► payment_ledger table
```

## How to run

Requirements: Docker + Docker Compose. Nothing else is installed on your machine.

```bash
# 1. Build and start Postgres, the app and the fake bank
docker compose up -d --build

# 2. Try it by hand
curl -X POST localhost:8000/admin/reset -H 'content-type: application/json' -d '{"opens_in_seconds": 5}'
curl -X POST localhost:8000/login -H 'content-type: application/json' -d '{"username":"me"}'   # -> token
curl localhost:8000/trains/12951/availability
curl -X POST localhost:8000/bookings -H "Authorization: Bearer <token>" -H 'content-type: application/json' -d '{"train_id":12951}'
curl -X POST localhost:8000/bookings/<id>/pay -H "Authorization: Bearer <token>"
curl localhost:8000/bookings/<id> -H "Authorization: Bearer <token>"
# Interactive API docs: http://localhost:8000/docs

# 3. Run the 5,000-user Tatkal rush (about 2 minutes)
./run_loadtest.sh

# Smaller or bigger runs:
USERS=500 SPAWN_RATE=100 ./run_loadtest.sh
# Output files are named by STAGE (default stage2): results/stage2.html, results/stage2_audit.txt
STAGE=my-experiment ./run_loadtest.sh

# 4. Audit the database at any time
docker compose exec app python report.py

# 5. Stop everything (add -v to also delete the database volume)
docker compose down

# After a schema change (e.g. moving between stages), recreate the database:
docker compose down -v && docker compose up -d --build
```

The script resets the DB and schedules the booking window 45 s in the future.
Locust spawns all 5,000 users during that time; they log in and wait. When the
clock hits the opening time, they all fire at once. After the run, open
`results/stage2.html` in a browser for graphs.

Postgres is exposed on **localhost:5433** (5432 was taken by a local Postgres).
Base images come from `public.ecr.aws/docker/library/...`, an official mirror of
Docker Hub, because pulls from Docker Hub hung on the machine this was built on.

### What each simulated user does (`loadtest/locustfile.py`)

1. Logs in early (like people do at 9:55) and reads the window opening time.
2. Waits until 10:00:00.
3. Search → book → pay → view ticket.
4. On a server error or timeout, retries search/book up to 3 times, like a frustrated human. Gives up after 30 s without a response.
5. Never pays twice. Stops when it gets a ticket, gets "sold out", or gets "payment declined".

## Stage 1 design decisions (and why they're naive)

Decisions 2–4 are fixed in Stage 2 (see below); the rest are still naive.
Every one of these is a deliberate Stage 1 choice, marked `[NAIVE]` in `app/main.py`.

1. **A new DB connection per request, held for the whole request.** Opening a
   connection is slow, and Postgres allows only 100 at a time. 4 app workers ×
   40 threads each = up to 160 connections wanted. Do the math.
2. **Check-then-act seat selection.** `SELECT first free seat` and "mark it
   booked" are separate steps with no lock and no transaction. Anyone who runs
   step 1 before someone finishes step 2 sees the same "free" seat.
3. **The seat is marked BOOKED only after payment.** Payment takes 1–3 s.
   That's a 1–3 s window where the seat still looks free to everyone.
4. **No unique constraint** on (train, seat) for confirmed bookings, so the
   database itself doesn't object to a double booking.
5. **Synchronous payment call with a 5 s timeout, holding the DB connection.**
   If the bank is slower than 5 s, we mark the booking failed, but the bank may
   still charge the user.
6. **Search runs `COUNT(*)` on Postgres every time, and auth hits the DB on every request.** No cache.
7. **The fake bank is a separate service with its own ledger.** This is how
   we can later *prove* whether money was taken. The bank uses a small
   pre-opened connection pool, so it's the "well-behaved" system in the picture.

## Stage 1 results

Two runs of 5,000 users, 100 seats, on a 12-core / 16 GB laptop.

| | Run 1 | Run 2 |
|---|---|---|
| **Confirmed tickets issued** (for 100 seats) | **655** | **726** |
| Distinct seats actually used | 17 | 18 |
| Most-sold single seat | seat 1 sold **66×** | seat 18 sold **77×** |
| Seats still empty at the end | 83 | 82 |
| Passengers holding a seat someone else also holds | 638 | 708 |
| Paid but booking not confirmed (bank ledger vs bookings) | 0 | 0 |
| Users who never got past search/book | 3,466 | 3,277 |
| Requests that failed | 50% | 48% |
| Median search time | 2.3 s | 2.9 s |
| Slowest search (users giving up) | ~30 s | ~38 s |
| p95 latency, all requests | 22 s | 25 s |
| App errors: `FATAL: sorry, too many clients already` | 9,435 | ~9,250 |

### 1. Did any seat get booked twice? **Yes, massively.**

Seat 1 was sold to 66 different people, and all of them have a CONFIRMED ticket
and paid for it. In total ~700 tickets were sold for 100 seats.

Why: at 10:00:00 hundreds of requests asked "what's the first free seat?" at
the same moment. All of them got the answer "seat 1", because seat 1 only
gets marked BOOKED after payment finishes, 1–3 seconds later. Then everyone
paid, and the code stamped seat 1 as BOOKED again and again without checking.

The strange part: **the train was oversold AND undersold at the same time.**
82–83 seats were never sold, because everyone piled onto the same few "lowest
free" seats.

### 2. Did anyone pay but not get a seat? **Strictly no (0), but in practice ~700 people did.**

- By the strict check (bank says SUCCESS, our booking isn't CONFIRMED) the
  count was **0** in both runs. The bank never took longer than our 5 s timeout
  (slowest pay was 4.6 s). The 800–900 pay requests that crashed failed when
  opening a DB connection, *before* the bank was called, so no money was taken.
  Those bookings are stuck forever in `PENDING_PAYMENT`.
- **But** the ~700 double-booked passengers each paid ₹3,500 for a seat that
  someone else also holds. On the train, only one of them gets to sit. The rest
  paid and effectively have no seat.
- The "money taken, booking failed" bug (decision 5) is still in the code. It
  stayed hidden only because the database collapsed first and kept the bank
  from being overloaded. When later stages fix the database, more traffic will
  reach the bank, and this bug will probably appear.

### 3. How slow did it get / did it crash?

- **The database ran out of connections.** Postgres allows 100. The app
  wanted ~160 at once. Result: 9,435 `sorry, too many clients already` errors,
  which users saw as `500 Internal Server Error`. Even my own monitoring
  `psql` was refused during the spike.
- **Half of all requests failed.** 3,466 of 5,000 users never even managed to
  create a booking: their searches either errored or hung until they gave up
  (~30 s).
- **Search was the slowest.** Median 2–3 s, p90 23–26 s, max ~30–38 s,
  against a few milliseconds with one user.
- The processes didn't die: the app recovered as soon as the crowd left.
  For the user, though, 500 errors and 30-second hangs feel the same as a
  site that's down.

### Summary: what broke, to fix in later stages

1. Race condition → double booking (the worst bug: wrong data, not just slowness)
2. DB connection exhaustion → 500 errors
3. Every search hits the DB → slow under load
4. Seat held only after payment → huge race window, and seats left unsold
5. Payment timeout path can charge users without a ticket (hidden for now)
6. Bookings stuck in `PENDING_PAYMENT` forever, with nothing cleaning them up

## Stage 2: fix double booking

**Only the double-booking problem was fixed.** Connection-per-request, no cache,
and the synchronous bank call are unchanged, so any difference in the numbers
comes from these three fixes. Changed code is marked `[STAGE 2]` in
`app/main.py`, `db/init.sql` and `app/report.py`.

### The three fixes

**1. Seat locking with `SELECT ... FOR UPDATE SKIP LOCKED`** (`create_booking` in `app/main.py`)

Picking a seat and claiming it now happen inside **one transaction**:

```sql
SELECT seat_no FROM seats
WHERE status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now())
ORDER BY seat_no LIMIT 1
FOR UPDATE SKIP LOCKED;   -- lock it; skip seats someone else is locking right now
-- then: INSERT booking (HELD), UPDATE seat -> HELD, COMMIT
```

- `FOR UPDATE` puts a lock on the seat row. Until we commit, nobody else can
  lock that same row, so two people can never claim the same seat.
- `SKIP LOCKED` says "if seat 1 is locked, don't wait in line, take seat 2".
  Without it, all 5,000 requests would queue behind seat 1's lock, one at a time.
  With it, 500 simultaneous requests get 500 different seats in parallel.
- The seat is marked `HELD` *before* payment, not after. Stage 1's 1–3 second
  "seat looks free during payment" window is gone.

**2. A unique constraint as a safety net** (`db/init.sql`)

```sql
CREATE UNIQUE INDEX one_confirmed_booking_per_seat
    ON bookings (train_id, seat_no) WHERE status = 'CONFIRMED';
```

The database itself now refuses a second CONFIRMED booking for the same seat,
even if the code has a bug. It's a *partial* index: old FAILED/EXPIRED bookings
for a seat don't count. Tested by hand: forcing a second confirmation in raw SQL
fails with `duplicate key value violates unique constraint`.

**3. Seat holds, 5 minutes** (`create_booking`, `pay`, `release_expired_holds`)

```
AVAILABLE ──book──► HELD (5 min) ──pay OK──► BOOKED / CONFIRMED
                      │
                      ├──pay failed──► seat back to AVAILABLE immediately
                      └──5 min passed──► EXPIRED; seat back to AVAILABLE (sweeper)
```

- A **sweeper** thread in the app runs every 15 s. It marks expired holds
  `EXPIRED` and frees their seats. Seats with expired holds can also be grabbed
  by new bookings straight away, without waiting for the sweeper.
- `pay` re-checks, with the booking and seat rows locked, that you *still* hold the
  seat before confirming. All the "after payment" writes are one transaction:
  all or nothing.
- Stage 1's `PENDING_PAYMENT` status (stuck forever) no longer exists.

### Stage 2 results: compared with Stage 1

Same test: 5,000 users, 100 seats, same laptop. Stage 1 = 3 runs, Stage 2 = 2 runs.

| | Stage 1 | Stage 2 |
|---|---|---|
| **Double bookings** (seats with >1 confirmed owner) | 17–20 seats, up to **77 owners** for one seat | **0** |
| Confirmed tickets issued | 655–726 (for 100 seats!) | 39–44 (all real, 1 per seat) |
| Passengers holding a seat someone else also holds | 638–708 | **0** |
| **Empty seats** at end of test | 80–83 (sellable but ignored) | 0 at end of test (56–61 on hold); those 56–61 were free again 5 min later |
| **Paid but no seat** (bank SUCCESS, booking not confirmed) | 0 (but ~700 paid for a shared seat) | **0** |
| **Stuck bookings** (can never finish) | 813–906 `PENDING_PAYMENT`, forever | **0** (unpaid holds auto-expire) |
| **Errors** (failed requests) | 48–50% | 26–27% |
| DB "too many clients" errors | ~9,300 | ~2,900 |
| Book: median / max | 0.3 s / 1.2 s | 0.5 s / 1.1 s |
| Search: median / max | 2.3–3.5 s / 30–38 s | 5.6–6.1 s / 18–20 s |
| All requests: p95 | 22–25 s | 14–16 s |

### What each fix did, in simple words

- **Locking → no more double booking.** It's like a ticket counter where you
  physically pick up the seat card. While you hold it, nobody else can take it.
  `SKIP LOCKED` means the next person in line picks up the next card instead of
  waiting for yours.
- **Unique constraint → a guarantee, not a hope.** The locking code *should*
  prevent double booking. The constraint makes sure that even if it doesn't, the
  database refuses. Cheap insurance.
- **Seat holds → nothing stuck, and seats come back.** In Stage 1 a crashed
  payment left a booking in limbo forever. Now every unpaid seat has an expiry
  time. In run 1, 56 seats were on hold at the end; at 15:34:33 the sweeper
  released all of them (`results/stage2_audit_after_holds_expired.txt`).

### Why errors went down (even though we didn't fix them)

All 100 seats were *claimed* within about 2.6 seconds of the window opening (measured in run 2). After that, search correctly says
"0 available", users go home, and fewer people pile up on retries. The load
dropped because the system started giving correct answers, not because it got
faster.

### What Stage 2 revealed: the next bottleneck

Only **39–44 of the 100 seats were actually paid for**. The other 56–61 were held
by people whose **pay request crashed** with a 500 error, because the database had
run out of connections. In this test those users give up, so their seats sat
on hold for 5 minutes and then came back after the crowd had left.

So correctness is fixed, but the system still can't keep up. **Connection
exhaustion now directly costs us ticket sales.** That makes it the obvious next
thing to fix.

### Still broken (for later stages)

1. DB connection exhaustion → 500 errors, failed payments, wasted holds
2. Every search hits the DB (`COUNT(*)`) → slow under load
3. The bank call is synchronous with a 5 s timeout → can still charge someone
   without confirming (and "hold lost during payment" has no refund yet)
4. No limit on how many users hit the system at once (no queue / rate limiting)
