"""
Post-test audit. Reads the database directly and answers:
  1. Did any seat get booked twice?
  2. Did anyone pay but not get a seat?
  3. [STAGE 2] Are any bookings stuck, or seats left empty?
Run:  docker compose exec app python report.py
"""
import os

import psycopg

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
stuck = q("""SELECT count(*) FROM bookings
             WHERE status = 'PENDING_PAYMENT'
                OR (status = 'HELD' AND hold_expires_at < now() - interval '30 seconds')""")[0][0]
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
