"""
Post-test audit. Reads the database directly and answers:
  1. Did any seat get booked twice?
  2. Did anyone pay but not get a seat?
  3. [STAGE 2] Are any bookings stuck, or seats left empty?
  [STAGE 3] Also counts bookings stuck in PAYING (bank answered, result never saved).
  [STAGE 4] Cache hit ratio, and whether the cached seat count matches the DB.
  [STAGE 5] Waiting room: how many joined, how long they waited, was it first-come-first-served?
Run:  docker compose exec app python report.py
"""
import os

import psycopg
import redis

conn = psycopg.connect(os.environ["DATABASE_URL"])
q = lambda sql: conn.execute(sql).fetchall()  # noqa: E731

seats_total = q("SELECT count(*) FROM seats")[0][0]
seats_booked = q("SELECT count(*) FROM seats WHERE status = 'BOOKED'")[0][0]
seats_by_status = q("SELECT status, count(*) FROM seats GROUP BY status ORDER BY status")
# [STAGE 2] A seat that is neither BOOKED nor validly HELD is empty (sellable).
seats_empty = q("""SELECT count(*) FROM seats
                   WHERE status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now())""")[0][0]
seats_held_live = q("SELECT count(*) FROM seats WHERE status = 'HELD' AND held_until >= now()")[0][0]
next_release = q("SELECT min(held_until) FROM seats WHERE status = 'HELD' AND held_until >= now()")[0][0]
# Stuck = a booking that is still waiting but can never finish:
#   Stage 1's PENDING_PAYMENT (no expiry), or a HELD booking past its expiry
#   that the sweeper hasn't cleaned yet (should drop to 0 within ~15 s).
# [STAGE 3] ...or a PAYING booking older than a minute: the bank call takes at most
#   5 s, so it means we never managed to save the bank's answer.
stuck = q("""SELECT count(*) FROM bookings
             WHERE status = 'PENDING_PAYMENT'
                OR (status = 'HELD' AND hold_expires_at < now() - interval '30 seconds')
                OR (status = 'PAYING' AND updated_at < now() - interval '1 minute')""")[0][0]
users = q("SELECT count(*) FROM users")[0][0]
by_status = q("SELECT status, count(*) FROM bookings GROUP BY status ORDER BY status")
confirmed = q("SELECT count(*) FROM bookings WHERE status = 'CONFIRMED'")[0][0]

doubles = q("""
    SELECT seat_no, count(*) AS owners FROM bookings
    WHERE status = 'CONFIRMED'
    GROUP BY seat_no HAVING count(*) > 1
    ORDER BY owners DESC, seat_no
""")

ledger = dict(q("SELECT status, count(*) FROM payment_ledger GROUP BY status"))

# Money taken by the bank, but our booking is NOT confirmed.
paid_no_seat = q("""
    SELECT b.status, count(*) FROM payment_ledger p
    JOIN bookings b ON b.id = p.booking_id
    WHERE p.status = 'SUCCESS' AND b.status <> 'CONFIRMED'
    GROUP BY b.status
""")
paid_no_seat_total = sum(n for _, n in paid_no_seat)

# Booking says CONFIRMED but there is no successful payment in the bank's ledger.
confirmed_unpaid = q("""
    SELECT count(*) FROM bookings b
    WHERE b.status = 'CONFIRMED' AND NOT EXISTS (
        SELECT 1 FROM payment_ledger p WHERE p.booking_id = b.id AND p.status = 'SUCCESS')
""")[0][0]

# [STAGE 3] How fast did the train sell out? Seconds from window opening to the last
# seat being held / the last ticket being confirmed.
timing = q("""SELECT extract(epoch FROM max(b.created_at) - t.booking_opens_at),
                     extract(epoch FROM max(b.updated_at) FILTER (WHERE b.status = 'CONFIRMED')
                                     - t.booking_opens_at)
              FROM bookings b JOIN trains t ON t.id = b.train_id
              GROUP BY t.booking_opens_at""")
fmt = lambda x: "-" if x is None else f"{float(x):.1f} s"  # noqa: E731

# [STAGE 4] Cache statistics (counters kept by the search endpoint).
r = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"), decode_responses=True)
hits = int(r.get("stats:cache_hit") or 0)
misses = int(r.get("stats:cache_miss") or 0)
cached_now = r.get("train:12951:available")
db_now = q("""SELECT count(*) FROM seats WHERE train_id = 12951
              AND (status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now()))""")[0][0]

# [STAGE 5] Waiting room stats (from Redis).
T = 12951
positions = {int(u): int(p) for u, p in r.hgetall(f"q:{T}:pos").items()}
joined_at = {int(u): int(v) for u, v in r.hgetall(f"q:{T}:joined_at").items()}
admitted_at = {int(u): int(v) for u, v in r.hgetall(f"q:{T}:admitted_at").items()}
sold_out_at = r.get(f"q:{T}:sold_out_at")
opens_at_ms = q("SELECT extract(epoch FROM booking_opens_at) * 1000 FROM trains WHERE id = 12951")[0][0]
winners = [u for (u,) in q("SELECT user_id FROM bookings WHERE status = 'CONFIRMED'")]
waits = sorted((admitted_at[u] - joined_at[u]) / 1000 for u in admitted_at if u in joined_at)


def pct(xs, p):
    return xs[min(len(xs) - 1, int(p / 100 * len(xs)))] if xs else None


line = "-" * 60
print(line)
print("BOOKING AUDIT")
print(line)
print(f"Tatkal seats on train          : {seats_total}")
print(f"Seats marked BOOKED            : {seats_booked}")
print("Seats by status                : " + ", ".join(f"{s}={n}" for s, n in seats_by_status))
print(f"Users who logged in            : {users}")
print("Bookings by status             :")
for s, n in by_status:
    print(f"    {s:<26} {n}")
print(f"Bank ledger                    : {ledger}")
print(line)
print(f"Q1. CONFIRMED tickets issued   : {confirmed}   (only {seats_total} seats exist)")
print(f"    Seats with >1 confirmed owner: {len(doubles)}")
if doubles:
    worst = ", ".join(f"seat {s} x{n}" for s, n in doubles[:5])
    print(f"    Worst offenders            : {worst}")
    extra = sum(n - 1 for _, n in doubles)
    print(f"    Passengers with no real seat: {extra}")
print(line)
print(f"Q2. Paid but NOT confirmed     : {paid_no_seat_total}")
for s, n in paid_no_seat:
    print(f"    booking left as {s:<16} {n}")
print(f"    Confirmed but never paid   : {confirmed_unpaid}")
print(line)
print(f"Q3. Empty seats (sellable now) : {seats_empty}")
print(f"    Seats on a live 5-min hold : {seats_held_live}"
      + (f"  (next one released at {next_release:%H:%M:%S} UTC)" if next_release else ""))
print(f"    Stuck bookings             : {stuck}")
print(line)
total = hits + misses
print(f"Searches answered from cache   : {hits} of {total}"
      + (f"  ({100 * hits / total:.1f}% hit ratio)" if total else ""))
print(f"Searches that went to Postgres : {misses}")
print(f"Seats left: cache={cached_now if cached_now is not None else '(expired)'}  DB={db_now}")
print(line)
if positions:
    win_pos = sorted(positions[u] for u in winners if u in positions)
    last_win = win_pos[-1] if win_pos else 0
    # Users who were AHEAD of the last winner in line, but got nothing. Why? See below.
    passed_over = [u for u, p in positions.items() if p < last_win and u not in set(winners)]
    pf = {u for (u,) in q("SELECT DISTINCT user_id FROM bookings WHERE status = 'PAYMENT_FAILED'")}
    print(f"Joined the waiting room        : {len(positions)}")
    print(f"Let into booking (admitted)    : {len(admitted_at)}")
    print(f"Wait in line (median/p95/max)  : {pct(waits, 50):.1f} s / {pct(waits, 95):.1f} s / {waits[-1]:.1f} s"
          if waits else "Wait in line                   : -")
    print(f"Positions of ticket winners    : best {win_pos[0] if win_pos else '-'}, "
          f"median {pct(win_pos, 50) if win_pos else '-'}, worst {last_win}")
    print(f"Ahead of the last winner but no ticket: {len(passed_over)} "
          f"({len(set(passed_over) & pf)} had their payment declined)")
    if sold_out_at:
        print(f"'Sold out' announced           : {(int(sold_out_at) - float(opens_at_ms)) / 1000:.1f} s after opening")
    print(line)
if timing:
    print(f"Window open -> last booking    : {fmt(timing[0][0])}")
    print(f"Window open -> last CONFIRMED  : {fmt(timing[0][1])}")
    print(line)
