# Roadmap: Tatkal Booking System, Stages 3–12

This file is the plan for the rest of the project. Each stage fixes **one**
problem and measures the result with the same 5,000-user Tatkal rush. You can
follow it on your own: every stage has a ready-made prompt you can paste into
an AI coding tool.

Done so far:

| Stage | What it fixed | Tag |
|---|---|---|
| 1 | Naive version, built to break | `stage-1` |
| 2 | Double booking: `FOR UPDATE SKIP LOCKED`, unique constraint, 5-minute seat holds | `stage-2` (created by the Stage 3 prompt) |

---

## The rules (same for every stage)

These are the rules Stages 1 and 2 followed. They make each stage a fair
experiment: if you change one thing and the numbers move, that one thing moved them.

1. **Tag the previous stage first.** `git tag stage-(N-1) && git push origin stage-(N-1)`,
   so you can always `git checkout stage-2` and see the old behaviour.
2. **Change one thing.** Fix only this stage's problem. Leave every other known
   weakness alone, even if it's tempting to fix it, so the numbers can be compared.
3. **Run the 5,000-user test twice** with `STAGE=stageN ./run_loadtest.sh`
   (rename the second run's output so the first isn't overwritten, e.g. `STAGE=stageN_run2`).
   Recreate the DB before each run if the schema changed: `docker compose down -v && docker compose up -d --build`.
4. **Compare against every previous stage** in one table: double bookings,
   tickets confirmed, paid-but-no-seat, stuck bookings, error %, search and book
   latency (median / p95 / max), DB "too many clients" errors, plus the new
   metric this stage introduces.
5. **Add a README section** "Stage N: …" with: what changed, why, the
   comparison table, what each fix did in simple words, and "what this stage
   revealed / still broken". Update the stage table at the top of the README.
6. **Mark changed code** with `[STAGE N]` comments explaining *why*.
7. **Commit "Stage N: …" and push** (including the tag from step 1).

### Baseline numbers to beat (from Stage 2)

| Metric | Stage 1 | Stage 2 |
|---|---|---|
| Double bookings | up to 77 owners per seat | 0 |
| Seats actually paid for (of 100) | 655–726 tickets (oversold) | 39–44 |
| Paid but no seat | 0 (≈700 paid for a shared seat) | 0 |
| Error % | 48–50% | 26–27% |
| DB "too many clients" errors | ~9,300 | ~2,900 |
| Search median / max | 2.3–3.5 s / 30–38 s | 5.6–6.1 s / 18–20 s |
| All requests p95 | 22–25 s | 14–16 s |

### Order and dependencies

```
3 pool ─► 4 cache ─► 5 waiting room ─► 6 payment safety ─► 7 scale out
                                                              │
              12 chaos ◄─ 11 DB scaling ◄─ 10 observability ◄─ 9 async ◄─ 8 bots
```

Stage 4 adds Redis, which Stages 5, 7 and 8 reuse. Stage 7 needs the app to be
stateless, which is easier after 4–6 have moved state into Redis/Postgres.
Stage 10 (observability) could be done earlier if you want graphs sooner; it
changes no behaviour, so moving it doesn't break the "one change" rule.

---

## Stage 3: Connection pool + short transactions

**The problem (simple words).** Every request opens a brand-new database
connection and keeps it the whole time, *including the 1–3 seconds we wait for
the bank*. Postgres only allows 100 connections. The app wants ~160. So people
get 500 errors, and in Stage 2, 56–61 held seats were lost because the *pay*
request crashed. Also: if the bank charges you but our confirm step fails, you
paid and got nothing.

**The fix.**
- A **connection pool** (e.g. `psycopg_pool.ConnectionPool`, size ~20 per worker,
  total well under 100). Requests borrow a connection and give it back. If the
  pool is empty, wait a short time, then return a clean `503 Try again`, not a crash.
- **Short transactions:** split `pay` into three steps:
  1. short transaction: check the hold is still valid, mark booking `PAYING`, commit, **release the connection**;
  2. call the bank with **no DB connection held**;
  3. short transaction: confirm (or release the seat on failure).
- **Retry the confirm step** (a few times with backoff) so a bank SUCCESS
  almost always ends as a CONFIRMED booking. If it truly can't confirm, record
  the booking as `PAID_NOT_CONFIRMED` (Stage 6 will refund these automatically).

**What to measure.**
- DB "too many clients" errors (target: 0)
- Error % and how many of the 100 seats are actually **paid for** (target: much closer to 100)
- Peak number of open Postgres connections (`SELECT count(*) FROM pg_stat_activity`)
- Pool wait time / number of 503s
- Paid-but-no-seat (must stay 0)

**Concept it teaches.** Connections are a scarce, expensive resource; pooling;
"never hold a lock or connection across a network call"; keeping transactions
short; retries with backoff; partial failure between two systems.

**Prompt to paste:**

```
We're on Stage 3 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-2 and push the tag.
2. Change ONE thing: database connection handling in the app. Do not add caching,
   queues, Redis or anything else.
   - Replace connection-per-request with a connection pool (psycopg_pool). Size it so
     4 workers x pool size stays well under Postgres max_connections=100 (leave room
     for the payment service and psql). When the pool is exhausted, wait up to ~2 s
     then return HTTP 503 with a clear message, never a 500.
   - Make transactions short. In pay(): (a) short transaction to verify the hold and
     mark the booking PAYING, commit and return the connection to the pool; (b) call the
     bank with NO DB connection held; (c) a new short transaction to confirm the booking
     or release the seat.
   - Retry the confirm step up to 3 times with backoff so a successful bank charge ends
     up CONFIRMED. If it still fails, mark it PAID_NOT_CONFIRMED (no refund yet; that's Stage 6).
   - Update report.py to count PAYING and PAID_NOT_CONFIRMED bookings and peak DB connections.
3. Run the 5,000-user load test twice (STAGE=stage3 and STAGE=stage3_run2).
4. Add a comparison table: Stage 1 vs Stage 2 vs Stage 3 (double bookings, seats paid for,
   paid-but-no-seat, stuck bookings, error %, DB "too many clients" errors, search/book
   median/p95/max, peak DB connections, 503 count).
5. Add a "Stage 3" README section in simple words: the problem, the fix, the table,
   what each change did, what this stage revealed, what's still broken. Update the stage
   table at the top.
6. Mark every changed line/block with [STAGE 3] comments explaining why.
7. Commit "Stage 3: connection pool + short transactions" and push (with the tag).
```

---

## Stage 4: Redis cache for seat availability

**The problem.** Every search runs `COUNT(*)` on Postgres. At 10:00, thousands
of people refresh search over and over, and those reads compete with the
bookings that actually matter. Search was the slowest endpoint in both stages.

**The fix.**
- Add **Redis**. Store seats-left per train in a Redis key.
- Search reads **only from Redis**. On a miss, load from Postgres once and set it.
- Keep the cache correct when seats change: after a booking hold, a payment
  failure, a hold expiry or a reset, update the counter (`DECR`/`INCR`) **after the
  DB commit**, or simply delete the key so the next read reloads it.
- A short TTL (e.g. 5 s) as a safety net, so a missed update can't stay wrong for long.
- The **database stays the source of truth**: booking still uses `FOR UPDATE SKIP LOCKED`.
  A stale cache can only make search *look* wrong for a moment; it can never cause a double booking.

**What to measure.**
- Search median / p95 / max latency (target: milliseconds)
- Cache hit ratio
- DB queries per second during the rush
- **Cache drift:** after the test, compare Redis seats-left vs real `COUNT(*)` (target: equal)
- All correctness numbers must stay the same (0 double bookings)

**Concept it teaches.** Caching, cache-aside pattern, cache invalidation ("one
of the two hard problems"), source of truth vs derived data, stale reads, TTLs,
read-heavy vs write-heavy load.

**Prompt to paste:**

```
We're on Stage 4 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-3 and push the tag.
2. Change ONE thing: add a Redis cache for seat availability. Don't add queues, rate
   limits or anything else.
   - Add a redis service to docker-compose.yml (public.ecr.aws/docker/library/redis image).
   - GET /trains/{id}/availability reads seats-left from Redis only. On a miss, load from
     Postgres and set it with a 5 s TTL (cache-aside).
   - Keep the cache correct: every place seats change (hold created, payment failed,
     hold expired by the sweeper, admin reset) must update or delete the key AFTER the DB
     transaction commits. Explain the choice (update vs delete) in comments.
   - Postgres stays the source of truth; booking logic is unchanged.
   - Extend report.py to print Redis seats-left vs real DB count (cache drift) and
     the cache hit ratio.
3. Run the 5,000-user load test twice (STAGE=stage4 and STAGE=stage4_run2).
4. Comparison table: Stages 1, 2, 3, 4 (all previous metrics + search latency, cache
   hit ratio, cache drift, DB queries/sec if you can measure it).
5. Add a "Stage 4" README section in simple words (problem, fix, table, what each change
   did, what it revealed, still broken). Update the stage table at the top.
6. Mark every change with [STAGE 4] comments explaining why.
7. Commit "Stage 4: Redis cache for seat availability" and push (with the tag).
```

---

## Stage 5: Virtual waiting room / queue

**The problem.** At 10:00:00, all 5,000 users hit booking in the same second.
Even with a pool and a cache, the system is doing work for people who will
never get a seat, and it's random who wins (whoever's request lands first).

**The fix.**
- At 10:00, every user calls `POST /queue/join` and gets a **token + position**
  (Redis `INCR` gives a fair, ordered number; store it in a sorted set).
- The client polls `GET /queue/status` to see "You are #1,234 in line".
- Only **N users** (e.g. 200) are "admitted" at once. An admitted token is
  allowed to call `/bookings` and `/pay` for a few minutes, then expires.
- As admitted users finish (book, fail or time out), the next people are let in.
- `/bookings` rejects requests without an admitted token (`403 Not your turn`).
- When seats run out, tell everyone still in the queue "sold out" immediately,
  instead of letting them wait.

**What to measure.**
- Error % and p95 latency of `/bookings` and `/pay` (target: low and flat)
- Queue wait time (median / max)
- **Fairness:** correlation between queue position and getting a ticket (earlier = should win)
- Seats paid for (should reach ~100)
- How fast "sold out" reaches the people at the back of the queue

**Concept it teaches.** Load shedding, admission control, back-pressure,
fairness (FIFO), protecting the core system by limiting concurrency rather than
making it infinitely fast. This is how IRCTC, concert ticketing and sneaker drops work.

**Prompt to paste:**

```
We're on Stage 5 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-4 and push the tag.
2. Change ONE thing: add a virtual waiting room in front of booking. Don't change the
   booking/payment logic itself.
   - POST /queue/join (after the window opens): returns a queue token and position,
     using Redis (INCR for the number, sorted set for the line).
   - GET /queue/status: returns position, and "admitted" once it's your turn.
   - Admit at most N users at a time (env var QUEUE_ADMIT_LIMIT, default 200). An
     admitted token is valid for a few minutes. When admitted users finish or their
     token expires, admit the next ones in order.
   - /bookings and /pay require an admitted token, else 403.
   - When the train is sold out, /queue/status tells everyone "sold out" right away.
   - Update loadtest/locustfile.py: users join the queue at 10:00, poll status every
     1-2 s, then search/book/pay once admitted. Record their queue position and outcome.
   - Extend report.py with queue stats and a fairness check (did earlier positions win?).
3. Run the 5,000-user load test twice (STAGE=stage5 and STAGE=stage5_run2).
4. Comparison table: Stages 1-5 (all previous metrics + queue wait median/max, seats
   paid for, fairness, time for "sold out" to reach the last user).
5. Add a "Stage 5" README section in simple words. Update the stage table at the top.
6. Mark every change with [STAGE 5] comments explaining why.
7. Commit "Stage 5: virtual waiting room" and push (with the tag).
```

---

## Stage 6: Payment safety: idempotency keys + reconciliation

**The problem.** Two ways to lose money:
1. The user clicks **Pay twice** (or the client retries after a timeout). The bank
   may charge twice.
2. The bank says SUCCESS but our booking isn't confirmed (timeout, crash, lost
   hold). Nobody notices; the user just lost ₹3,500.

**The fix.**
- **Idempotency keys:** the client sends `Idempotency-Key: <uuid>` on `/pay`.
  The app stores (key → result) and the bank does too. The same key twice returns
  the **first** result and never charges again. Use the booking id as part of the key.
- **Reconciliation job:** every N seconds, compare the bank ledger with our bookings:
  - bank SUCCESS + booking CONFIRMED → fine
  - bank SUCCESS + booking not confirmed → **auto-refund** (call bank `/refund`, mark `REFUNDED`)
  - booking CONFIRMED + no bank SUCCESS → alert (should never happen)
  - two charges for one booking → refund the extra one
- Add a `/refund` endpoint to the fake bank and a "double click" mode to the load test.

**What to measure.**
- Double charges (target: 0, even with double-clicking users turned on)
- Paid-but-no-seat **after** reconciliation (target: 0)
- Number of refunds issued and time from charge to refund
- Turn on a slow bank (e.g. 10% of charges take 8 s, past our 5 s timeout) to *force*
  the "paid but no ticket" case, and show reconciliation fixing it.

**Concept it teaches.** Idempotency, exactly-once *effects* over at-least-once
delivery, reconciliation (how real banks and payment companies stay correct),
eventual consistency, compensating actions.

**Prompt to paste:**

```
We're on Stage 6 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-5 and push the tag.
2. Change ONE thing: payment safety. Don't change the queue, cache or pool.
   - Idempotency keys: /pay accepts an Idempotency-Key header; store key -> result in
     Postgres (unique constraint). Pass the key to the bank; the fake bank also stores
     it and never charges the same key twice. Repeat requests return the original result.
   - Add POST /refund to the fake payment service (recorded in the ledger).
   - Reconciliation job (background thread or separate container) every 15 s: match the
     bank ledger against bookings. Bank SUCCESS + booking not CONFIRMED -> refund and mark
     REFUNDED. Duplicate charges -> refund extras. CONFIRMED without a bank SUCCESS ->
     log an alert.
   - Add a test mode to the fake bank (env var) where ~10% of charges take 8 s (past our
     5 s timeout) so "paid but no ticket" actually happens.
   - Update locustfile.py: ~10% of users double-click Pay (send /pay twice quickly with
     the same key) and retry pay after timeouts.
   - Extend report.py: double charges, paid-but-no-seat before and after reconciliation,
     refunds issued, time-to-refund.
3. Run the 5,000-user load test twice (STAGE=stage6 and STAGE=stage6_run2), with the
   slow-bank mode on. Also show one run of Stage 5 code with the same slow bank, to prove
   the problem existed.
4. Comparison table: Stages 1-6 (all previous metrics + double charges, paid-but-no-seat
   before/after reconciliation, refunds, time-to-refund).
5. Add a "Stage 6" README section in simple words. Update the stage table at the top.
6. Mark every change with [STAGE 6] comments explaining why.
7. Commit "Stage 6: idempotency keys + reconciliation" and push (with the tag).
```

---

## Stage 7: Horizontal scaling behind Nginx

**The problem.** One app container is one machine's worth of CPU. To handle
more users you add more machines, but that only works if any request can go to
any machine. If the app keeps anything in its own memory (sessions, the
sweeper, queue state, counters), different copies disagree.

**The fix.**
- Run **3+ app containers** (`docker compose up --scale app=3`) behind **Nginx** as a load balancer.
- Make the app **stateless**: sessions/tokens in Redis or Postgres, nothing important in process memory.
- **Background jobs** (hold sweeper, reconciliation, queue admitter) must run safely
  with 3 copies: use a leader lock (Postgres advisory lock or Redis `SET NX` with expiry)
  so exactly one copy runs each job at a time, or make the jobs safe to run concurrently.
- Health check endpoint; Nginx stops sending traffic to a dead container.
- Size the DB pool per container so 3 × pool still fits under 100 connections.

**What to measure.**
- Throughput (requests/sec) and p95 latency with 1 vs 3 containers (same test, same laptop)
- Requests per container (is load spread evenly?)
- Correctness still holds (0 double bookings, 0 double charges, 0 paid-but-no-seat)
- Total DB connections (must stay under 100)
- Optional: 10,000 users, since there is more capacity now

**Concept it teaches.** Horizontal vs vertical scaling, statelessness, load
balancing (round-robin, least connections), leader election / distributed locks,
the database as the shared bottleneck that scaling the app doesn't fix.

**Prompt to paste:**

```
We're on Stage 7 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-6 and push the tag.
2. Change ONE thing: run the app as 3+ stateless containers behind Nginx.
   - Add an nginx service (public.ecr.aws mirror image) on port 8000 that load-balances
     to the app containers; the app itself no longer publishes a port. Add /health.
   - Find and remove all in-process state: anything that would break if two requests
     from the same user hit different containers. Move it to Redis/Postgres.
   - Background jobs (sweeper, reconciliation, queue admitter) must run once, not 3 times:
     use a Postgres advisory lock or a Redis lock with expiry for leader election.
     Explain the choice in comments.
   - Set pool size per container so (containers x workers x pool) + payment + spare < 100.
   - Add a response header (e.g. X-Served-By) so we can count requests per container.
3. Run the 5,000-user load test twice with 3 containers (STAGE=stage7, stage7_run2). Also
   run once with 1 container on this same code for a fair 1-vs-3 comparison.
4. Comparison table: Stages 1-7 (all previous metrics + requests/sec, requests per
   container, total DB connections, 1 vs 3 containers).
5. Add a "Stage 7" README section in simple words. Update the stage table and the
   architecture diagram at the top.
6. Mark every change with [STAGE 7] comments explaining why.
7. Commit "Stage 7: horizontal scaling behind Nginx" and push (with the tag).
```

---

## Stage 8: Bot protection

**The problem.** Real Tatkal is full of bots: scripts that fire hundreds of
requests per second, join the queue many times, and grab seats before humans
can click. A human retries every few seconds; a bot retries every 10 ms. Without
limits, bots win almost every seat.

**The fix.**
- **First, show the problem:** add bot users to the load test (e.g. 50 bots
  among 5,000 humans, no wait time, many queue joins, instant book+pay). Run it on
  Stage 7 code and count how many seats bots got.
- **Rate limiting** with a **Redis token bucket** per user *and* per IP
  (e.g. 5 requests/sec, burst 10). Over the limit → `429 Too Many Requests` with `Retry-After`.
  Do it in one atomic Lua script so 3 app containers share the same bucket.
- **One queue token per user** (joining again returns the same position).
- **CAPTCHA placeholder:** `/queue/join` requires a `captcha_token`; a fake
  verifier accepts tokens from "humans" in the load test. Explain where a real CAPTCHA would plug in.

**What to measure.**
- **Seats won by bots vs humans**, before (Stage 7 code) and after
- Number of 429s, split by bots vs humans (humans should almost never see one)
- Load on the system from bots (requests/sec)
- Everything else still correct

**Concept it teaches.** Rate limiting algorithms (token bucket, leaky bucket,
fixed/sliding window), atomic operations in Redis (Lua), abuse prevention,
fairness, defence in depth.

**Prompt to paste:**

```
We're on Stage 8 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-7 and push the tag.
2. Change ONE thing: bot protection.
   - FIRST, show the problem: add a BotUser class to locustfile.py (e.g. 50 bots among
     5,000 users): no wait time, many parallel queue joins, retries every ~10 ms, instant
     book + pay. Tag their usernames (bot_*) so report.py can split results. Run this on
     the current (Stage 7) code before changing anything, and save the results as stage8_before.
   - Rate limiting: a Redis token bucket implemented as an atomic Lua script, applied per
     user AND per IP (configurable, e.g. 5 req/s, burst 10). Return 429 with Retry-After.
     It must work across all app containers.
   - One queue position per user (rejoining returns the same position).
   - CAPTCHA placeholder: /queue/join requires captcha_token, checked by a fake verifier;
     humans in the load test pass it, bots fail it most of the time. Comment where a real
     CAPTCHA provider would plug in.
   - Extend report.py: seats won by bots vs humans, 429s for bots vs humans.
3. Run the 5,000-user (with bots) test twice after the fix (STAGE=stage8, stage8_run2).
4. Comparison table: Stages 1-8 (all previous metrics + bot seats before/after, 429s by
   bots vs humans). Highlight the before/after bot numbers.
5. Add a "Stage 8" README section in simple words, including "how bots had an unfair
   advantage before". Update the stage table at the top.
6. Mark every change with [STAGE 8] comments explaining why.
7. Commit "Stage 8: bot protection with rate limiting" and push (with the tag).
```

---

## Stage 9: Async work with a message queue

**The problem.** Some work doesn't need to happen while the user waits: sending
the ticket by SMS/email, issuing refunds. If we do it inside the request, the
user waits longer, and if the SMS provider is down, booking fails or the message
is lost forever.

**The fix.**
- Add **RabbitMQ** (simpler to start with; Kafka is the alternative, explain the trade-off).
- After a booking is CONFIRMED, publish a `ticket.confirmed` event, in the same DB
  transaction via an **outbox table** (so we never confirm without sending, or send
  without confirming). A relay moves outbox rows to RabbitMQ.
- A **notifier worker** consumes events and calls a fake SMS/email service
  (slow, sometimes failing). Retries with backoff; after N failures → **dead-letter queue**.
- Refunds from reconciliation (Stage 6) also go through the queue to a **refund worker**.
- Workers must be **idempotent** (a message may be delivered twice → send only one SMS).

**What to measure.**
- `/pay` latency before vs after (SMS no longer inside the request)
- Messages published vs delivered vs dead-lettered (target: every confirmed ticket gets exactly one SMS)
- Duplicate SMS count (target: 0)
- Queue depth over time and time from confirm → SMS sent
- Kill the notifier mid-run: no messages lost, backlog drains when it's back

**Concept it teaches.** Async processing, message queues, producers/consumers,
at-least-once delivery, the transactional outbox pattern, dead-letter queues,
idempotent consumers, decoupling.

**Prompt to paste:**

```
We're on Stage 9 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-8 and push the tag.
2. Change ONE thing: move slow side work to a message queue.
   - FIRST add a fake notification service (slow: 0.5-2 s, 10% failures) and send the
     ticket SMS/email synchronously inside pay(), to measure the "before" cost. Save that
     run as stage9_before.
   - Add RabbitMQ to docker-compose (explain in the README why RabbitMQ and not Kafka here).
   - Transactional outbox: when a booking is confirmed, insert an outbox row in the same
     transaction. A relay publishes outbox rows to RabbitMQ and marks them sent.
   - Notifier worker container: consumes ticket.confirmed, calls the fake SMS/email
     service, retries with backoff, sends to a dead-letter queue after 5 failures, and is
     idempotent (never two SMS for one booking).
   - Refunds from the reconciliation job are published to a refunds queue and handled by
     a refund worker (also idempotent).
   - Extend report.py: confirmed tickets vs notifications sent, duplicates, dead-lettered,
     outbox backlog, confirm-to-SMS delay.
3. Run the 5,000-user load test twice (STAGE=stage9, stage9_run2). In run 2, stop the
   notifier for 30 s mid-rush and show nothing is lost.
4. Comparison table: Stages 1-9 (all previous metrics + pay latency, notifications
   sent/duplicate/dead-lettered, confirm-to-SMS delay).
5. Add a "Stage 9" README section in simple words. Update the stage table and diagram.
6. Mark every change with [STAGE 9] comments explaining why.
7. Commit "Stage 9: async work with RabbitMQ" and push (with the tag).
```

---

## Stage 10: Observability

**The problem.** So far we only learn what happened *after* a run, by reading
Locust reports and running `report.py`. In production you need to see, live,
what's going on, and find out *why* something is slow from logs, without guessing.

**The fix.**
- **Prometheus metrics** from every service (`prometheus-fastapi-instrumentator` or
  `prometheus_client`): requests/sec, latency histograms, errors by endpoint, DB pool
  in-use/waiting, cache hit ratio, queue length, admitted users, 429s, RabbitMQ depth,
  and **seats left** per train.
- **Grafana** with a provisioned dashboard (JSON in the repo, so it appears on `docker compose up`).
- **Structured JSON logs** with a request id that flows app → bank → worker, so one
  booking can be traced end to end.
- A couple of **alert rules** (error rate > 5%, p95 > 2 s, paid-but-no-seat > 0).

**What to measure.**
- Screenshot the dashboard during the rush; describe what each panel shows at 10:00:00
- Overhead: compare p95 and requests/sec with metrics on vs Stage 9 (should be tiny)
- Use the dashboard + logs to explain one slow request end to end

**Concept it teaches.** The three pillars (metrics, logs, traces), RED method
(Rate, Errors, Duration), USE method, percentiles vs averages, histograms,
correlation ids, alerting on symptoms.

**Prompt to paste:**

```
We're on Stage 10 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-9 and push the tag.
2. Change ONE thing: observability. No behaviour changes to booking.
   - Expose /metrics (Prometheus) on the app, payment service and workers: request rate,
     latency histograms and errors per endpoint, DB pool in use/waiting, cache hit ratio,
     queue length and admitted users, 429 count, RabbitMQ depth, seats left per train,
     bookings by status.
   - Add Prometheus and Grafana to docker-compose, with config and a provisioned dashboard
     JSON committed to the repo so it loads automatically. Panels: requests/sec, p50/p95/p99
     latency, error %, seats left, DB pool, queue, cache hit ratio.
   - Structured JSON logs everywhere with a request_id passed app -> bank -> workers.
   - Prometheus alert rules: error rate > 5%, p95 > 2 s, paid-but-no-seat > 0.
3. Run the 5,000-user load test twice (STAGE=stage10, stage10_run2). Save dashboard
   screenshots (or exported panel data) to docs/ and reference them in the README.
4. Comparison table: Stages 1-10 (all previous metrics + overhead of metrics). Then a
   walkthrough: "what the dashboard showed at 10:00:00" and trace one slow booking through logs.
5. Add a "Stage 10" README section in simple words. Update the stage table at the top.
6. Mark every change with [STAGE 10] comments explaining why.
7. Commit "Stage 10: Prometheus, Grafana and structured logs" and push (with the tag).
```

---

## Stage 11: Database scaling: read replica + sharding discussion

**The problem.** Everything — searches, bookings, reports, the reconciliation
job — goes to one Postgres. Writes (bookings) must go there, but many reads
don't need to. And one database can only hold so many trains before it's the
bottleneck for the whole country.

**The fix.**
- Add a **streaming read replica** of Postgres.
- Send **read-only** queries (search on cache miss, "view my booking" lists, reports)
  to the replica; keep **all writes and the booking transaction** on the primary.
- Handle **replication lag**: right after you book, "view my booking" must show it
  (read-your-own-writes: read from the primary for a few seconds after a write, or for
  your own bookings).
- **Sharding (design only, written up):** shard by `train_id`, so all seats for one
  train live in one shard and booking stays a single-shard transaction. Discuss hot
  trains (one popular train = one hot shard), routing, and why cross-shard queries
  ("all my bookings") get harder. Optionally demo 2 shards with a simple router.

**What to measure.**
- Load on primary vs replica (queries/sec, CPU) during the rush
- Replication lag (seconds) during the rush
- Stale reads seen (with and without read-your-own-writes)
- Booking latency on the primary before vs after offloading reads

**Concept it teaches.** Replication (primary/replica, async vs sync), read/write
splitting, replication lag and consistency (read-your-writes), sharding and
partition keys, hot partitions.

**Prompt to paste:**

```
We're on Stage 11 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-10 and push the tag.
2. Change ONE thing: database read scaling.
   - Add a Postgres streaming read replica in docker-compose (same public.ecr.aws image,
     configured for streaming replication from the primary).
   - Add a second connection pool for the replica. Route read-only queries (availability on
     cache miss, listing a user's bookings, report-style queries) to it. All writes and
     the booking/pay transactions stay on the primary.
   - Read-your-own-writes: a user's own booking reads go to the primary for a few seconds
     after they write (explain the approach in comments).
   - Add metrics: queries/sec per database, replication lag (add to the Grafana dashboard).
   - Write docs/sharding.md: how to shard by train_id, why that key, routing, hot trains,
     cross-shard queries, resharding. Code for sharding is optional.
3. Run the 5,000-user load test twice (STAGE=stage11, stage11_run2).
4. Comparison table: Stages 1-11 (all previous metrics + primary vs replica load,
   replication lag, stale reads, booking latency).
5. Add a "Stage 11" README section in simple words, linking docs/sharding.md. Update the
   stage table and diagram.
6. Mark every change with [STAGE 11] comments explaining why.
7. Commit "Stage 11: read replica + sharding design" and push (with the tag).
```

---

## Stage 12: Chaos testing

**The problem.** Everything so far assumed the parts stay up. In real life the
database restarts, a container dies, the bank hangs, the network drops packets
— often exactly at 10:00. The question is not "does it stay fast?" but "does it
stay **correct**, and does it recover by itself?"

**The fix (really: the test).**
- A `chaos.sh` script that, **in the middle of the rush**, runs experiments:
  1. kill one app container (`docker kill`);
  2. restart Postgres primary (or pause it for 10 s with `docker pause`);
  3. make the bank hang (pause the payment container, or add latency with Toxiproxy);
  4. kill Redis (the cache and queue state disappear);
  5. kill the RabbitMQ consumer.
- For each, write down what *should* happen, run it, and audit.
- Fix only what the experiments break (e.g. missing retries, a job that doesn't
  restart, Redis state that can't be rebuilt), each fix marked `[STAGE 12]`.

**What to measure (per experiment).**
- **Correctness invariants** (must hold after every experiment):
  0 double bookings, 0 double charges, 0 paid-but-no-seat after reconciliation,
  every confirmed ticket notified exactly once, Redis seats-left = DB after recovery
- Recovery time (from failure to error rate back to normal)
- Errors during the failure and which users were affected
- Dashboard screenshots during each failure

**Concept it teaches.** Chaos engineering, failure modes, fault tolerance,
graceful degradation, self-healing, invariants, why all the earlier stages
(idempotency, outbox, reconciliation, holds, statelessness) matter.

**Prompt to paste:**

```
We're on Stage 12 of my Tatkal booking system (read README.md and ROADMAP.md first).
Follow the same rules as previous stages:
1. Tag the current commit as stage-11 and push the tag.
2. Change ONE thing: add chaos testing, and fix only what it breaks.
   - Write chaos.sh that starts the 5,000-user load test and, at chosen times during the
     rush, runs one experiment: kill one app container; restart/pause the Postgres primary
     for 10 s; pause the payment service (bank hangs) for 15 s; kill Redis; stop the
     notifier worker. One experiment per run, selected by an argument.
   - Write a check_invariants step (extend report.py) that fails loudly if: any double
     booking, any double charge, any paid-but-no-seat after reconciliation finishes, any
     confirmed ticket without exactly one notification, or Redis seats-left != DB.
   - Before each experiment, write down the expected behaviour in the README. Run it,
     then compare expected vs actual.
   - For anything that breaks an invariant or doesn't recover on its own, make the
     smallest fix, marked [STAGE 12], and re-run that experiment.
3. Run every experiment at least twice (STAGE=stage12_<experiment>, ..._run2).
4. Tables: (a) per experiment: expected vs actual, invariants held?, recovery time, errors
   during failure; (b) the usual comparison of Stages 1-12 using a no-chaos run.
5. Add a "Stage 12" README section in simple words, plus a final "What I learned across
   all 12 stages" summary. Update the stage table at the top.
6. Mark every change with [STAGE 12] comments explaining why.
7. Commit "Stage 12: chaos testing" and push (with the tag), then tag stage-12 and push it.
```

---

## Tips for working through this alone

- **If a stage's numbers don't improve, that's a result too.** Write down why;
  often it means the bottleneck moved somewhere else (Stage 2 showed this).
- **Laptop noise:** close heavy apps during runs; that's why every stage runs twice.
- **If the AI tool fixes more than one thing**, ask it to undo the extra changes.
  The one-change rule is what makes the comparison table meaningful.
- **Check its work:** read every `[STAGE N]` comment, then run the audit yourself
  (`docker compose exec app python report.py`) before you commit.
- **Stuck?** `git diff stage-(N-1)` shows exactly what a stage changed.
