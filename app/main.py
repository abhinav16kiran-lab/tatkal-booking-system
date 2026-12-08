"""
Tatkal booking API.

Stage 1 was written the way a first version often gets written: it works fine
with 1 user and falls apart with 5,000. Comments tagged [NAIVE] mark the spots
that are still weak; comments tagged [STAGE 2] mark the double-booking fixes:
  1. seat locking   (SELECT ... FOR UPDATE SKIP LOCKED inside a transaction)
  2. a unique index  (the DB refuses a second CONFIRMED booking for a seat)
  3. seat holds      (HELD for 5 min, released on payment failure or expiry)
[STAGE 3] marks the connection fixes:
  4. a connection pool  (borrow a ready connection, give it back; never > 100 total)
  5. short transactions (no DB connection is held while we wait for the bank)
  6. confirm retries    (a successful payment ends in a confirmed seat)
[STAGE 4] marks the seat-availability cache:
  7. searches read "seats left" from Redis, not Postgres (cache-aside, 5 s TTL)
  8. every change to a seat updates the cached count AFTER the DB commits
Everything else (no queue, no rate limits) is still deliberately naive.
"""
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel

DATABASE_URL = os.environ["DATABASE_URL"]
PAYMENT_URL = os.environ.get("PAYMENT_URL", "http://payment:9000")
# How long we wait for the bank before giving up.
PAYMENT_TIMEOUT_SECONDS = float(os.environ.get("PAYMENT_TIMEOUT_SECONDS", "5"))
# [STAGE 2] How long a booked-but-unpaid seat is reserved for you.
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "300"))
SWEEP_EVERY_SECONDS = 15
# [STAGE 3] Pool size PER WORKER PROCESS. 4 workers x 20 = 80 connections, plus
# 10 for the bank (2 workers x 5) = 90. That leaves room under Postgres' limit of
# 100 for psql, report.py and the monitoring script. The app can NEVER cause "too many clients".
DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "20"))
# [STAGE 3] If all pooled connections are busy, wait this long for one to come back,
# then give up with a polite "503 busy, try again" instead of crashing.
DB_POOL_TIMEOUT_SECONDS = float(os.environ.get("DB_POOL_TIMEOUT_SECONDS", "2"))
# [STAGE 3] How many times we retry writing the payment result to the DB.
CONFIRM_ATTEMPTS = 5
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
# [STAGE 4] Safety net: a cached count is thrown away after this many seconds, even if
# we forgot to update it somewhere. Limits how long a wrong number can be shown.
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "5"))

app = FastAPI(title="Tatkal Booking - Stage 4 (Redis cache for seat availability)")

# ---------------------------------------------------------------- [STAGE 3] connection pool
# Opening a Postgres connection takes several ms and a new server process. Before,
# we did that for every request. Now each worker opens DB_POOL_SIZE connections once,
# at startup, and requests BORROW one (`with pool.connection() as db:`) and give it
# back as soon as their DB work is done. Like a library lending books: 20 books
# can serve thousands of readers, as long as nobody takes one home for an hour.
pool = ConnectionPool(
    DATABASE_URL,
    min_size=DB_POOL_SIZE,
    max_size=DB_POOL_SIZE,
    timeout=DB_POOL_TIMEOUT_SECONDS,
    kwargs={"autocommit": True},
    open=False,
)


@app.exception_handler(PoolTimeout)
def pool_busy(request: Request, exc: PoolTimeout):
    # [STAGE 3] All connections busy for 2 s: tell the client to retry. This is a
    # clean, expected "too busy" answer, not a crash. Nothing was written.
    return JSONResponse({"detail": "server busy, please retry"}, status_code=503,
                        headers={"Retry-After": "1"})


# ---------------------------------------------------------------- [STAGE 4] availability cache
# Redis is an in-memory key-value store: reading a key takes ~0.1 ms and needs no
# Postgres connection at all. We keep two keys per train:
#   train:<id>:info       name, seats, fare, opening time (changes only on reset)
#   train:<id>:available  how many seats are free right now (changes all the time)
#
# Postgres is still the SOURCE OF TRUTH. Booking still locks seat rows in Postgres.
# The cache only answers "how many seats are left?" for people who are browsing. If
# it's briefly wrong, the worst case is that someone is told "1 left" and then gets
# "sold out" when they try to book. It can never cause a double booking.
cache = redis.Redis.from_url(REDIS_URL, socket_timeout=0.5, socket_connect_timeout=0.5,
                             decode_responses=True)

# Add or subtract from the counter ONLY IF it is currently cached. If the key isn't
# there (expired), creating it with INCRBY would start from 0 and store a nonsense
# number like -1. A Lua script runs inside Redis in one go, so nothing can happen
# between the EXISTS check and the INCRBY.
_adjust_if_cached = cache.register_script(
    "if redis.call('EXISTS', KEYS[1]) == 1 then"
    "  return redis.call('INCRBY', KEYS[1], ARGV[1]) end"
    " return nil"
)


def info_key(train_id: int) -> str:
    return f"train:{train_id}:info"


def avail_key(train_id: int) -> str:
    return f"train:{train_id}:available"


def cache_seats_changed(train_id: int, delta: int):
    """Call AFTER the DB transaction commits: seats left changed by `delta`.

    Why after? If we updated Redis first and the DB transaction then rolled back,
    the cache would show a change that never happened.
    Why not just delete the key? At 10:00 seats change dozens of times a second.
    Deleting on every change would mean almost every search misses the cache and
    goes to Postgres anyway (the exact load we're trying to remove).
    """
    try:
        _adjust_if_cached(keys=[avail_key(train_id)], args=[delta])
    except redis.RedisError as e:
        # A cache problem must never break a booking. The 5 s TTL fixes the count soon.
        print(f"cache: adjust failed: {e.__class__.__name__}", flush=True)


def cache_forget(train_id: int):
    """Drop the cached count; the next search reloads it from Postgres."""
    try:
        cache.delete(avail_key(train_id))
    except redis.RedisError as e:
        print(f"cache: delete failed: {e.__class__.__name__}", flush=True)


# ---------------------------------------------------------------- [STAGE 2] hold sweeper
def release_expired_holds():
    """Mark expired holds EXPIRED and give their seats back to the pool.

    The booking code can already re-use a seat whose hold has expired, but this
    sweeper also cleans up the *booking* rows, so nothing sits in HELD forever,
    and the availability count is accurate.
    """
    # [STAGE 3] Borrow from the pool like everything else (no private connection).
    with pool.connection() as conn, conn.transaction():
        # Lock order: bookings first, then seats (same order as /pay, so no deadlock).
        cur = conn.execute(
            """WITH expired AS (
                   UPDATE bookings SET status = 'EXPIRED', updated_at = now()
                   WHERE status = 'HELD' AND hold_expires_at < now()
                   RETURNING id
               )
               UPDATE seats SET status = 'AVAILABLE', held_by_booking = NULL, held_until = NULL
               WHERE status = 'HELD' AND held_by_booking IN (SELECT id FROM expired)
               RETURNING train_id"""
        )
        trains = {row[0] for row in cur.fetchall()}
    # [STAGE 4] Seats came back. Here we DELETE the cached count instead of adding to it:
    # search already counts an expired hold as "available" before the sweeper runs, so
    # +1 here could count the same seat twice. Reloading from Postgres is always right,
    # and this happens rarely (not in the 10:00 rush), so the extra DB query is fine.
    for train_id in trains:
        cache_forget(train_id)


def sweeper_loop():
    while True:
        time.sleep(SWEEP_EVERY_SECONDS)
        try:
            release_expired_holds()
        except Exception as e:  # e.g. "too many clients" during the rush: try again later
            print(f"sweeper: {e.__class__.__name__}", flush=True)


@app.on_event("startup")
def start_sweeper():
    pool.open(wait=True)  # [STAGE 3] open all pooled connections before taking traffic
    # Each of the 4 workers runs one. Harmless: the UPDATE is safe to run twice.
    threading.Thread(target=sweeper_loop, daemon=True).start()


# ---------------------------------------------------------------- database
# [STAGE 3] Gone: get_db(), which opened a brand-new connection per request and
# held it until the response was sent (including the 1-3 s bank call in /pay).
# Every endpoint now borrows from `pool` with `with pool.connection() as db:`,
# only around the lines that actually talk to the database.


# ---------------------------------------------------------------- fake auth
def current_user(authorization: str = Header(...)) -> int:
    token = authorization.removeprefix("Bearer ").strip()
    # [NAIVE] One DB query on every request just to check who you are.
    # [STAGE 3] Borrow a connection just for this one query, then give it back.
    with pool.connection() as db:
        row = db.execute("SELECT user_id FROM sessions WHERE token = %s", (token,)).fetchone()
    if not row:
        raise HTTPException(401, "invalid token")
    return row[0]


class LoginIn(BaseModel):
    username: str


@app.post("/login")
def login(body: LoginIn):
    # Fake auth: any username works, no password. Creates the user if needed.
    token = secrets.token_hex(16)
    with pool.connection() as db:  # [STAGE 3]
        user_id = db.execute(
            """INSERT INTO users (username) VALUES (%s)
               ON CONFLICT (username) DO UPDATE SET username = EXCLUDED.username
               RETURNING id""",
            (body.username,),
        ).fetchone()[0]
        db.execute("INSERT INTO sessions (token, user_id) VALUES (%s, %s)", (token, user_id))
    return {"token": token, "user_id": user_id}


# ---------------------------------------------------------------- search
def load_availability_from_db(train_id: int):
    """The Stage 3 search: train details + COUNT(*) from Postgres."""
    with pool.connection() as db:  # [STAGE 3]
        train = db.execute(
            "SELECT name, tatkal_seats, fare, booking_opens_at FROM trains WHERE id = %s",
            (train_id,),
        ).fetchone()
        if not train:
            raise HTTPException(404, "no such train")
        # [STAGE 2] Seats whose hold has expired count as available again.
        available = db.execute(
            """SELECT count(*) FROM seats WHERE train_id = %s
               AND (status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now()))""",
            (train_id,),
        ).fetchone()[0]
    info = {"name": train[0], "tatkal_seats": train[1], "fare": train[2],
            "opens_at": train[3].timestamp()}
    return info, available


@app.get("/trains/{train_id}/availability")
def availability(train_id: int):
    # [STAGE 4] CACHE-ASIDE: look in Redis first; only on a miss ask Postgres, then
    # put the answer in Redis for the next people. During the rush, one DB query
    # every 5 s answers thousands of searches.
    info, available, source = None, None, "db"
    try:
        info, available = cache.pipeline().hgetall(info_key(train_id)).get(avail_key(train_id)).execute()
        info = info or None
        source = "cache"
    except redis.RedisError as e:
        # Redis down? Searches still work, just slower (straight from Postgres).
        print(f"cache: read failed: {e.__class__.__name__}", flush=True)

    if not info or available is None:
        source = "db"
        db_info, db_available = load_availability_from_db(train_id)
        try:
            # SET ... NX: only if nobody else filled it in meanwhile. If a booking has
            # already adjusted a fresher value, we don't overwrite it with our older count.
            # The TTL means even a wrong value disappears within 5 s.
            pipe = cache.pipeline()
            pipe.hset(info_key(train_id), mapping=db_info).expire(info_key(train_id), 60)
            pipe.set(avail_key(train_id), db_available, nx=True, ex=CACHE_TTL_SECONDS)
            pipe.execute()
        except redis.RedisError:
            pass
        info, available = db_info, db_available

    try:  # hit/miss counters, read by report.py
        cache.incr("stats:cache_hit" if source == "cache" else "stats:cache_miss")
    except redis.RedisError:
        pass

    opens_at = datetime.fromtimestamp(float(info["opens_at"]), timezone.utc)
    return {
        "train_id": train_id,
        "name": info["name"],
        "tatkal_seats": int(info["tatkal_seats"]),
        "fare": int(info["fare"]),
        # A counter adjusted by +1/-1 can be briefly off; never show a negative number.
        "available": max(0, int(available)),
        "booking_opens_at": opens_at.isoformat(),
        "booking_opens_at_epoch": opens_at.timestamp(),
        "is_open": datetime.now(timezone.utc) >= opens_at,
        "source": source,  # [STAGE 4] "cache" or "db", to see the cache working
    }


# ---------------------------------------------------------------- book
class BookIn(BaseModel):
    train_id: int


@app.post("/bookings")
def create_booking(body: BookIn, user_id: int = Depends(current_user)):
    # [STAGE 3] One borrowed connection, held only for these few milliseconds.
    with pool.connection() as db:
        opens_at = db.execute(
            "SELECT booking_opens_at FROM trains WHERE id = %s", (body.train_id,)
        ).fetchone()[0]
        if datetime.now(timezone.utc) < opens_at:
            raise HTTPException(403, "Tatkal booking window is not open yet")

        # [STAGE 2] SEAT LOCKING. Everything below runs in ONE transaction.
        #
        # FOR UPDATE  -> "lock this seat row; nobody else can take it until I commit".
        # SKIP LOCKED -> "if someone else is locking a row right now, don't wait for
        #                them, just skip to the next free seat".
        # So 500 people arriving together get 500 DIFFERENT seats, each in a few ms,
        # instead of all queuing behind (or all grabbing) seat 1.
        #
        # A seat is up for grabs if it is AVAILABLE, or if someone's hold on it has
        # expired (they didn't pay in time).
        with db.transaction():
            row = db.execute(
                """SELECT seat_no FROM seats
                   WHERE train_id = %s
                     AND (status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now()))
                   ORDER BY seat_no
                   LIMIT 1
                   FOR UPDATE SKIP LOCKED""",
                (body.train_id,),
            ).fetchone()
            if not row:
                raise HTTPException(409, "sold out")
            seat_no = row[0]

            # [STAGE 2] SEAT HOLD. The seat is yours for HOLD_SECONDS (5 min). Pay in time
            # and it becomes BOOKED; otherwise it goes back to the pool automatically.
            booking_id, expires = db.execute(
                """INSERT INTO bookings (user_id, train_id, seat_no, status, hold_expires_at)
                   VALUES (%s, %s, %s, 'HELD', now() + make_interval(secs => %s))
                   RETURNING id, hold_expires_at""",
                (user_id, body.train_id, seat_no, HOLD_SECONDS),
            ).fetchone()
            db.execute(
                """UPDATE seats SET status = 'HELD', held_by_booking = %s, held_until = %s
                   WHERE train_id = %s AND seat_no = %s""",
                (booking_id, expires, body.train_id, seat_no),
            )
        # Commit happens here: the lock is released, and the seat is now HELD, so
        # other people's SELECT above will no longer match it.
    # [STAGE 4] One fewer seat left. Updated only now, after the commit succeeded.
    cache_seats_changed(body.train_id, -1)
    return {"booking_id": booking_id, "seat_no": seat_no, "status": "HELD",
            "hold_expires_at": expires.isoformat()}


# ---------------------------------------------------------------- pay
def record_payment_result(booking_id: int, train_id: int, seat_no: int, paid: bool) -> str:
    """Write the bank's answer to our DB. Returns CONFIRMED, PAYMENT_FAILED or HOLD_LOST.

    [STAGE 3] Safe to run more than once: it locks the booking first and does
    nothing if the booking is no longer PAYING (e.g. an earlier attempt that
    looked like it failed actually committed).
    """
    # [STAGE 3] A fresh, short borrow of a connection, AFTER the bank call.
    with pool.connection() as db, db.transaction():
        # [STAGE 2] Lock booking row, then seat row (same order as the sweeper: no deadlock).
        status = db.execute(
            "SELECT status FROM bookings WHERE id = %s FOR UPDATE", (booking_id,)
        ).fetchone()[0]
        if status != "PAYING":  # [STAGE 3] already recorded by an earlier attempt
            return {"CONFIRMED": "CONFIRMED", "PAYMENT_FAILED": "PAYMENT_FAILED"}.get(
                status, "HOLD_LOST")
        seat = db.execute(
            """SELECT status, held_by_booking FROM seats
               WHERE train_id = %s AND seat_no = %s FOR UPDATE""",
            (train_id, seat_no),
        ).fetchone()
        still_mine = seat[0] == "HELD" and seat[1] == booking_id

        if not paid:
            # [STAGE 2] Payment failed: release the seat right away so someone else
            # can take it.
            db.execute(
                "UPDATE bookings SET status = 'PAYMENT_FAILED', updated_at = now() WHERE id = %s",
                (booking_id,),
            )
            if still_mine:
                db.execute(
                    """UPDATE seats SET status = 'AVAILABLE', held_by_booking = NULL, held_until = NULL
                       WHERE train_id = %s AND seat_no = %s""",
                    (train_id, seat_no),
                )
                return "PAYMENT_FAILED_SEAT_RELEASED"  # [STAGE 4] the caller updates the cache
            return "PAYMENT_FAILED"

        if not still_mine:
            # [STAGE 2] Paid, but the hold ran out during payment and someone else
            # took the seat. Very rare with a 5-minute hold. We do NOT confirm (that
            # would be a double booking); the user needs a refund (Stage 6).
            db.execute(
                "UPDATE bookings SET status = 'EXPIRED', updated_at = now() WHERE id = %s",
                (booking_id,),
            )
            return "HOLD_LOST"

        db.execute(
            """UPDATE seats SET status = 'BOOKED', held_by_booking = %s, held_until = NULL
               WHERE train_id = %s AND seat_no = %s""",
            (booking_id, train_id, seat_no),
        )
        # [STAGE 2] If, despite everything, another CONFIRMED booking for this seat
        # exists, the unique index makes this UPDATE fail and the whole transaction
        # rolls back. The safety net turns a silent double booking into a loud error.
        db.execute(
            "UPDATE bookings SET status = 'CONFIRMED', updated_at = now() WHERE id = %s",
            (booking_id,),
        )
        return "CONFIRMED"


@app.post("/bookings/{booking_id}/pay")
def pay(booking_id: int, user_id: int = Depends(current_user)):
    # [STAGE 3] Paying is now THREE separate steps. Only steps 1 and 3 touch the
    # database, each for a few milliseconds. During step 2 (the slow bank) this
    # request holds NO database connection, so other users can use it.
    #
    # Before (Stage 2), one connection was held for the whole 1-3 s bank call.
    # 80 people paying at once = 80 connections doing nothing but waiting.

    # ---- Step 1: check the hold and mark the booking PAYING (short transaction).
    with pool.connection() as db, db.transaction():
        b = db.execute(
            """SELECT b.train_id, b.seat_no, b.status, t.fare, b.hold_expires_at
               FROM bookings b JOIN trains t ON t.id = b.train_id
               WHERE b.id = %s AND b.user_id = %s
               FOR UPDATE OF b""",
            (booking_id, user_id),
        ).fetchone()
        if not b:
            raise HTTPException(404, "booking not found")
        train_id, seat_no, status, fare, hold_expires_at = b
        # [STAGE 2] You can only pay for a seat you are still holding.
        # [STAGE 3] A second Pay click while the first is in progress sees PAYING
        # here and is refused, so it can't start a second charge.
        if status != "HELD":
            raise HTTPException(409, f"booking is {status}")
        if hold_expires_at < datetime.now(timezone.utc):
            raise HTTPException(409, "your seat hold expired")
        db.execute(
            "UPDATE bookings SET status = 'PAYING', updated_at = now() WHERE id = %s",
            (booking_id,),
        )
    # <- commit, and the connection goes back to the pool here.

    # ---- Step 2: call the bank. NO database connection is held while we wait.
    # [NAIVE] Still a 5 s timeout that can leave someone charged without a ticket
    # if the bank is slower than that. Fixed in Stage 6 (idempotency + reconciliation).
    try:
        r = httpx.post(
            f"{PAYMENT_URL}/charge",
            json={"booking_id": booking_id, "user_id": user_id, "amount": fare},
            timeout=PAYMENT_TIMEOUT_SECONDS,
        )
        paid = r.status_code == 200 and r.json().get("status") == "SUCCESS"
    except httpx.HTTPError:
        paid = False

    # ---- Step 3: record the result (short transaction), RETRYING if the DB is busy.
    # The bank has already taken the money (or not). That fact can't be undone, so
    # we try hard to write it down: up to 5 attempts, waiting a bit longer each time
    # (0.2 s, 0.4 s, 0.8 s, 1.6 s). Giving up after the first "busy" error is what
    # turns "the DB was busy for a second" into "paid but no ticket".
    outcome = None
    for attempt in range(CONFIRM_ATTEMPTS):
        try:
            outcome = record_payment_result(booking_id, train_id, seat_no, paid)
            break
        except (PoolTimeout, psycopg.OperationalError) as e:
            print(f"pay {booking_id}: record attempt {attempt + 1} failed: "
                  f"{e.__class__.__name__}", flush=True)
            if attempt < CONFIRM_ATTEMPTS - 1:
                time.sleep(0.2 * 2 ** attempt)
    if outcome is None:
        # Every retry failed (the DB was down for ~10 s). The booking stays PAYING,
        # and its seat stays HELD for this booking, so nobody else can take it.
        # Stage 6's reconciliation job will match it with the bank and fix it.
        print(f"pay {booking_id}: COULD NOT RECORD RESULT (paid={paid})", flush=True)
        raise HTTPException(503, "payment result is being processed; check your booking later")

    # [STAGE 4] Cache updates, after the commit:
    #  - payment failed and we released the seat -> one more seat left (+1)
    #  - CONFIRMED: the seat goes HELD -> BOOKED. It was already not available, so
    #    "seats left" doesn't change and there is nothing to update.
    if outcome == "PAYMENT_FAILED_SEAT_RELEASED":
        cache_seats_changed(train_id, +1)
        outcome = "PAYMENT_FAILED"
    if outcome == "PAYMENT_FAILED":
        raise HTTPException(402, "payment failed")
    if outcome == "HOLD_LOST":
        raise HTTPException(409, "your seat hold expired during payment; refund pending")
    return {"booking_id": booking_id, "seat_no": seat_no, "status": "CONFIRMED"}


# ---------------------------------------------------------------- view
@app.get("/bookings/{booking_id}")
def view_booking(booking_id: int, user_id: int = Depends(current_user)):
    with pool.connection() as db:  # [STAGE 3]
        b = db.execute(
            """SELECT id, train_id, seat_no, status, created_at FROM bookings
               WHERE id = %s AND user_id = %s""",
            (booking_id, user_id),
        ).fetchone()
    if not b:
        raise HTTPException(404, "booking not found")
    return {"booking_id": b[0], "train_id": b[1], "seat_no": b[2], "status": b[3],
            "created_at": b[4].isoformat()}


# ---------------------------------------------------------------- admin / test helpers
class ResetIn(BaseModel):
    opens_in_seconds: int = 60


@app.post("/admin/reset")
def reset(body: ResetIn):
    """Wipe all bookings and payments, free every seat, and schedule the window."""
    opens_at = datetime.now(timezone.utc) + timedelta(seconds=body.opens_in_seconds)
    with pool.connection() as db:  # [STAGE 3]
        db.execute("TRUNCATE bookings, payment_ledger, sessions, users RESTART IDENTITY CASCADE")
        db.execute("UPDATE seats SET status = 'AVAILABLE', held_by_booking = NULL, held_until = NULL")
        db.execute("UPDATE trains SET booking_opens_at = %s", (opens_at,))
    # [STAGE 4] Every seat changed, and so did the opening time: wipe the cache.
    cache.flushdb()
    return {"booking_opens_at": opens_at.isoformat()}


@app.get("/health")
def health():
    return {"ok": True}
