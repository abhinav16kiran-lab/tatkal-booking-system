# Tatkal Booking System: learning system design by breaking it

At 10:00 am, lakhs of people hit IRCTC at the same second to grab a few hundred
Tatkal seats. This project rebuilds that problem in stages:

| Stage | Goal |
|---|---|
| 1 (tag `stage-1`) | A naive version that *will* break, so we can measure exactly how |
| 2 (tag `stage-2`) | Fix double booking: seat locking, a unique constraint, 5-minute seat holds |
| 3 (tag `stage-3`) | Fix database connection exhaustion: a connection pool + short transactions |
| **4 (current)** | Take searches off the database: Redis cache for seat availability |
| 5+ | Fix the remaining problems one at a time (plan: [ROADMAP.md](ROADMAP.md)) |

To see an older stage: `git checkout stage-3` (or `stage-2`, `stage-1`) (then `docker compose down -v && docker compose up -d --build`).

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
 5,000 users ──► app (FastAPI, 4 workers, 20 pooled DB connections each) ──► Postgres (max 100 connections)
                        ├──► Redis (cached "seats left", 5 s TTL)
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
# Output files are named by STAGE (default stage4): results/stage4.html, results/stage4_audit.txt,
# results/stage4_server.txt (peak DB connections, DB errors, dropped connections),
# results/stage4_cache_drift.txt (Redis vs Postgres seats-left, every 0.5 s)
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
`results/stage4.html` in a browser for graphs.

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

Decisions 2–4 are fixed in Stage 2 and decision 1 in Stage 3 (see below); the rest are still naive.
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

## Stage 3: connection pool + short transactions

**Only database connection handling changed.** Seat locking and holds (Stage 2)
are untouched, there's still no cache, and the load test is the same. Changed
code is marked `[STAGE 3]` in `app/main.py`, `app/report.py` and `run_loadtest.sh`.

### The problem, in simple words

Postgres lets at most **100** programs talk to it at once (100 "connections").
Until now, every request opened a **brand-new** connection and kept it until the
request was completely finished. The worst case was `/pay`: it kept its
connection the whole time it waited 1–3 seconds for the bank, doing nothing with
it. With 4 workers × 40 threads, the app wanted up to 160 connections. Postgres
said `sorry, too many clients already` thousands of times, and users got 500 errors.

In Stage 2 this cost us real sales: **56–61 people held a seat, but their
payment request crashed**, so those seats went unsold.

### The three fixes

**1. A connection pool.** Each of the 4 app workers opens **20 connections once,
at startup**, and keeps them. A request *borrows* one, uses it for a few
milliseconds, and gives it back:

```python
with pool.connection() as db:      # borrow
    db.execute(...)
# <- returned to the pool here, ready for the next request
```

Think of a library. Instead of printing a new book for every reader (slow) and
running out of paper (Postgres' 100 limit), it owns 20 copies and lends them
out. 20 copies serve thousands of readers, as long as nobody takes one home.

4 workers × 20 = 80 connections, plus 10 for the bank (2 workers × 5) = 90. **The app can no
longer go over 100, whatever the crowd does.** If all 20 of a worker's connections
are busy, a request waits up to 2 seconds for one to come back, and then gets a
polite `503 Server busy, retry` instead of a crash. (In both test runs, nobody ever waited that long.)

**2. Short transactions: never hold a connection while waiting for the bank.**
`/pay` is now three steps, and only steps 1 and 3 borrow a connection:

```
Step 1  [DB, ~5 ms]   check you still hold the seat, mark booking PAYING, commit, give connection back
Step 2  [no DB]       call the bank, wait 1-3 s
Step 3  [DB, ~5 ms]   borrow again: CONFIRMED (seat BOOKED) or PAYMENT_FAILED (seat freed)
```

Before, 80 people paying at once kept 80 connections busy for seconds, doing
nothing. Now a connection is busy for ~10 ms per payment. The other 99% of the
time it can serve someone else. The same rule applies everywhere: the login check
(`current_user`) borrows a connection for one query and returns it immediately,
instead of keeping it for the rest of the request.

A bonus: because step 1 marks the booking `PAYING`, a second click on Pay while
the first payment is still running gets `409 booking is PAYING`, so it can't
start a second charge. (Tested by hand.)

**3. Retry the confirm step.** Once the bank has said "SUCCESS", the money is
gone, and that can't be undone. So step 3 must not give up just because the
database was busy for a moment. It tries **up to 5 times**, waiting a bit
longer each time (0.2 s, 0.4 s, 0.8 s, 1.6 s). The step is safe to repeat: it
locks the booking and does nothing if an earlier attempt already saved the
result. If all 5 attempts fail (the DB is down for ~10 s), the booking stays
`PAYING` and the seat stays reserved for that person. `report.py` flags it as
stuck, and Stage 6's reconciliation job will fix it.

*Honest note:* in both test runs the pool never ran dry, so the retry never
actually fired (`record attempt ... failed` appears 0 times in the logs). It's a
safety net for when the DB really fails. Stage 12 (chaos testing) will trip it
on purpose.

### Stage 3 results: compared with Stages 1 and 2

Same test: 5,000 users, 100 seats, same laptop, two runs.

| | Stage 1 | Stage 2 | **Stage 3** |
|---|---|---|---|
| **Seats sold** (paid + confirmed, of 100) | 655–726 tickets, but only 17–18 real seats (oversold) | 39–44 | **100 / 100** (both runs) |
| Time from window opening to last ticket confirmed | – | – | **9.8–10.0 s** |
| **Double bookings** (seats with >1 confirmed owner) | 17–20 seats | 0 | **0** |
| **Paid but no seat** (bank SUCCESS, booking not confirmed) | 0 (but ~700 paid for a shared seat) | 0 | **0** |
| Stuck bookings | 813–906 | 0 | **0** |
| **Failed requests** | 48–50% | 26–27% | **19–20%** (all of them front-door drops, see below) |
| **DB errors** ("too many clients") | ~9,300 | ~2,900 | **0** |
| Peak Postgres connections | 100 (limit hit, ~160 wanted) | 100 (limit hit) | **91** (80 app + 10 bank + 1 monitor) |
| 500 errors from the app | thousands | thousands | **0** |
| Failed book / pay requests | 1,851 / 889 | 238 / 61 | **0 / 0** |
| **Search time**: median / max | 2.3–3.5 s / 30–38 s | 5.6–6.1 s / 18–20 s | **2.8–3.5 s / 6.8–7.6 s** |
| **Booking time**: median / max | 0.3 s / 1.2 s | 0.5 s / 1.1 s | **0.15–0.16 s / 0.67–0.94 s** |
| Pay time: median | 0.4 s | 0.7 s | 3.0–3.1 s (see below) |
| **Slowest 5%** (p95, all requests) | 22–25 s | 14–16 s | **5.2–5.7 s** |

Raw files: `results/stage3*` (`_audit.txt`, `_server.txt`, `_dbconns.txt`, `.html`).

### What each fix did, in simple words

- **The pool → zero database errors.** The number of connections now has a hard
  ceiling (91 at peak) instead of spiking past 100. Not a single `too many
  clients`, not a single 500. Every book and pay request succeeded.
- **Short transactions → every held seat got paid for.** In Stage 2, payments
  crashed because they couldn't get a connection. Now all ~110 payments reached
  the bank, 100 succeeded, the ~10 declined seats were released and re-sold
  immediately, and **the train sold out completely in about 10 seconds.**
- **Why "pay" looks slower (0.7 s → 3 s):** it isn't. In Stage 2 most pay
  requests failed in under a second with a 500 error *before* reaching the bank.
  Now they all reach the bank, which takes 1–3 s by design. Slower, but correct.
- **The whole system got faster** (p95 from 14–16 s down to ~5.5 s), because
  requests no longer wait around for connections that are being wasted on the bank.

### What Stage 3 revealed: the next bottlenecks

**1. The front door is now the weakest part.** All 3,800–3,900 failed requests
are searches with status `0`: the connection was dropped before the app even saw
it. The app container's kernel counter agrees: **3,862 connections dropped because the
listen queue was full** (`results/stage3_run2_server.txt`). Why: users logged in
~45 s before 10:00, and the server closes idle connections after 5 s. So at
10:00:00, 5,000 users all open a **brand-new** connection in the same instant.
The kernel keeps a waiting line of up to 4,096 not-yet-accepted connections; the overflow
is dropped. Stage 2 had the same hidden problem (its 2,664 `search 0` errors).
Nothing reached the database, so this isn't a Stage 3 problem; it's what the
**waiting room (Stage 5)** is for: don't let 5,000 people through the door at once.

**2. Search is still the slowest thing** (median ~3 s, against milliseconds when
idle). Every search runs `COUNT(*)` on Postgres and now has to wait its turn for
a pooled connection, competing with the bookings that actually matter. After the
train sells out (10 s), thousands of people keep searching just to be told "0
seats". → **Stage 4: cache availability in Redis.**

### Still broken (for later stages)

1. Every search hits the DB → slow, and competes with bookings (Stage 4)
2. All 5,000 users hit the system in the same second → front-door drops (Stage 5)
3. The 5 s bank timeout can still charge someone without a ticket; no refunds (Stage 6)
4. No limit on how often one user or bot can call us (Stage 8)

## Stage 4: Redis cache for seat availability

**Only the search path changed.** Searches now read "seats left" from Redis
instead of running `COUNT(*)` on Postgres. Booking and payment still lock seats
in Postgres exactly as in Stages 2–3. Changed code is marked `[STAGE 4]` in
`app/main.py`, `app/report.py`, `app/cache_drift.py`, `docker-compose.yml` and `run_loadtest.sh`.

### The problem, in simple words

Every search asked Postgres to count the free seats. At 10:00, thousands of
people search again and again, and each search borrowed one of the precious
pooled connections. Those same connections are needed by the people actually
booking and paying. **Browsers were competing with buyers.** And the answer
was almost always the same number as a moment ago.

### The fix

**1. A cache: "seats left" lives in Redis.** Redis is a small in-memory
database: reading a key takes about 0.1 ms and needs no Postgres connection.

```
search ──► Redis has train:12951:available?  ── yes ──► answer (no Postgres at all)
                     │ no (first search, or the 5 s timer ran out)
                     └──► ask Postgres COUNT(*) once ──► store it in Redis for 5 s ──► answer
```

This pattern is called **cache-aside**: the app looks in the cache first, and
only on a miss goes to the real database and fills the cache for the next people.

**2. Keep the number right when seats change.** A cache that's never updated
lies. Every place a seat changes now updates Redis, **after** the Postgres
transaction has committed:

| Event | Seats left | What we do to the cache |
|---|---|---|
| Someone books (seat AVAILABLE → HELD) | −1 | `DECR` the count |
| Payment fails, seat released (HELD → AVAILABLE) | +1 | `INCR` the count |
| Payment succeeds (HELD → BOOKED) | no change (a held seat already wasn't "left") | nothing |
| Sweeper releases expired holds | +N | **delete** the key; next search reloads from Postgres |
| Admin reset | everything | wipe the cache |

Why **after** the commit? If we changed Redis first and the database transaction
then failed, the cache would show a booking that never happened.

Why update (`DECR`) rather than delete on every booking? At 10:00 a seat is
taken every few milliseconds. Deleting the key each time would make almost every
search miss and go to Postgres anyway, the exact load we're removing. (For the
sweeper we *do* delete: it's rare, and adding +1 could double-count a seat
whose hold had already expired.)

The `INCR`/`DECR` only happens **if the key exists** (a 3-line Lua script, run
atomically inside Redis). Otherwise, decrementing a missing key would create a
nonsense value of −1.

**3. Postgres is still the boss.** The cache only answers "how many seats are
left?" for people browsing. Booking still locks the seat row in Postgres
(Stage 2). So a wrong cache can, at worst, show "1 left" to someone who then
gets "sold out". It **cannot** cause a double booking.

If Redis goes down, search simply falls back to Postgres (slower, still correct).

### Cache staleness, explained

"Stale" means the cache shows an old value. It can happen here in three ways:

1. **The tiny gap after a commit.** A booking commits in Postgres, then updates
   Redis a fraction of a millisecond later. Anyone reading in between sees one
   seat too many.
2. **A race when refilling.** Search A reads `COUNT(*) = 50` from Postgres. Before A
   writes 50 to Redis, a booking commits, and its `DECR` is skipped because the
   key doesn't exist yet. A then stores 50, though the truth is 49. We
   reduce this by writing with `SET ... NX` (don't overwrite a value someone else
   already put there), but it can't be fully ruled out.
3. **A bug or a crash** between the commit and the Redis update.

The safety net for all three is the **5-second TTL**: every cached count is
thrown away after 5 s and reloaded from Postgres. **A wrong number can never live
longer than 5 seconds.** That's the trade: searches may be up to 5 s out of date,
in exchange for not hitting the database.

**Measured:** `cache_drift.py` compared Redis with Postgres every 0.5 s during each run.

| | Run 1 | Run 2 |
|---|---|---|
| Samples where cache ≠ DB | 1 | 1 |
| Size of that difference | +5 seats | +2 seats |
| When | in the first second of the rush, while ~50 seats/s were being taken | same |

Both mismatches are type 1: in the busiest second, the cache was a few
milliseconds behind Postgres, so it showed a few seats too many. A second later
they matched again, and they matched in every other sample. (The two reads aren't
taken at the exact same instant, so part of that gap may just be the measurement.)

### Stage 4 results: compared with all previous stages

Same test: 5,000 users, 100 seats, same laptop, two runs per stage.

| | Stage 1 | Stage 2 | Stage 3 | **Stage 4** |
|---|---|---|---|---|
| **Seats sold** (of 100) | 655–726 tickets, but only 17–18 real seats (oversold) | 39–44 | 100 | **99–100** (see below) |
| Window opening → last ticket confirmed | – | – | 9.8–10.0 s | **8.7–9.6 s** |
| **Double bookings** | 17–20 seats | 0 | 0 | **0** |
| **Paid but no seat** | 0 (but ~700 paid for a shared seat) | 0 | 0 | **0** |
| **Failed requests** | 48–50% | 26–27% | 19–20% | **19–20%** (all front-door drops) |
| **DB errors** ("too many clients") | ~9,300 | ~2,900 | 0 | **0** |
| **Searches that reached Postgres** | all (~13,000) | all (~8,000) | all (~8,900) | **35–48** (99.5–99.7% served by Redis) |
| **Search time**: median / max | 2.3–3.5 s / 30–38 s | 5.6–6.1 s / 18–20 s | 2.8–3.5 s / 6.8–7.6 s | **2.7–2.9 s / 6.4–7.1 s** |
| **Booking time**: median / max | 0.3 s / 1.2 s | 0.5 s / 1.1 s | 0.15–0.16 s / 0.67–0.94 s | **0.14–0.15 s / 0.65–0.75 s** |
| **Slowest 5%** (p95, all requests) | 22–25 s | 14–16 s | 5.2–5.7 s | **4.7–5.1 s** |
| Peak Postgres connections | 100 (limit hit) | 100 (limit hit) | 91 | 92 |

Raw files: `results/stage4*`. A third run (`results/stage4_cpu_sampled*`) was
done while sampling container CPU with `docker stats`. That sampling itself
slowed the laptop down (even login got 10× slower), so it's left out of the table.

### What the cache did, in simple words

- **Postgres stopped answering searches.** ~8,900 `COUNT(*)` queries per rush
  became ~45, one every 5 seconds or so, when the cached value expires. 99.6% of
  searches never touched the database. That's the point of a cache: the
  database's time is saved for the bookings that actually matter.
- **But search didn't get much faster for users.** Median 2.8–3.5 s → 2.7–2.9 s.
  That's an important result: it proves **the database was not what searchers
  were waiting for**. During the CPU-sampled run, the app used about 1 core
  out of 4, Postgres ~10% and Redis ~7%. Nothing was busy. Searchers were waiting
  at the **front door**: the app's TCP listen queue overflowed again (3,139 and
  4,031 dropped connections, matching the 3,720 and 3,930 failed searches). A
  dropped connection is retried by the client after 1 s, then 3 s, then 7 s,
  and those retries are what the 3–7 s search times are made of.

### Why one seat went unsold in 2 of 3 runs

In two runs, the train ended with 99 seats sold and 1 empty. The cache wasn't
lying: `cache_drift.py` shows Redis and Postgres both saying "1 left" from the
moment the seat came back. What happened (run 2): 9.0 s after opening, someone's
**payment was declined**, and seat 33 was released. But the last booking attempt
had been made 2.2 s earlier. Every simulated user had already seen "0 seats
left" (true at the time, since all seats were held) and gone home. Nobody was
left to buy it. (A seat released at 5 s, while people were still around, was re-sold within a second.)

In Stage 3 this didn't happen, probably by luck of timing: the last declines came
while people were still searching. It points to a real design gap: **"0 seats left right now" is not
the same as "sold out"**. While seats are on hold, some will come back. The
waiting room in Stage 5 handles this: people stay in line until the seats are
truly gone (all BOOKED), not just held.

### What Stage 4 revealed: the next bottleneck

The database is now calm. What breaks is the **arrival itself**: 5,000 people
open a brand-new connection in the same instant, the front door can only queue
a few thousand, and the rest are dropped or delayed. Every request that does get
in is handled quickly. → **Stage 5: a virtual waiting room**: let everyone
in line, but only a fixed number into booking at a time.

### Still broken (for later stages)

1. All 5,000 users hit the system in the same second → front-door drops, slow first response (Stage 5)
2. "0 left right now" makes people leave even though held seats may come back (Stage 5)
3. The 5 s bank timeout can still charge someone without a ticket; no refunds (Stage 6)
4. No limit on how often one user or bot can call us (Stage 8)
