"""
Tatkal booking API.

Stage 1 was written the way a first version often gets written: it works fine
with 1 user and falls apart with 5,000. Comments tagged [NAIVE] mark the spots
that are still weak; comments tagged [STAGE 2] mark the double-booking fixes:
  1. seat locking   (SELECT ... FOR UPDATE SKIP LOCKED inside a transaction)
  2. a unique index  (the DB refuses a second CONFIRMED booking for a seat)
  3. seat holds      (HELD for 5 min, released on payment failure or expiry)
Everything else (connection per request, no cache) is still deliberately naive.
"""
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

DATABASE_URL = os.environ["DATABASE_URL"]
PAYMENT_URL = os.environ.get("PAYMENT_URL", "http://payment:9000")
# How long we wait for the bank before giving up.
PAYMENT_TIMEOUT_SECONDS = float(os.environ.get("PAYMENT_TIMEOUT_SECONDS", "5"))
# [STAGE 2] How long a booked-but-unpaid seat is reserved for you.
HOLD_SECONDS = int(os.environ.get("HOLD_SECONDS", "300"))
SWEEP_EVERY_SECONDS = 15

app = FastAPI(title="Tatkal Booking - Stage 2 (seat locking + holds)")


# ---------------------------------------------------------------- [STAGE 2] hold sweeper
def release_expired_holds():
    """Mark expired holds EXPIRED and give their seats back to the pool.

    The booking code can already re-use a seat whose hold has expired, but this
    sweeper also cleans up the *booking* rows, so nothing sits in HELD forever,
    and the availability count is accurate.
    """
    with psycopg.connect(DATABASE_URL, autocommit=True) as conn, conn.transaction():
        # Lock order: bookings first, then seats (same order as /pay, so no deadlock).
        conn.execute(
            """WITH expired AS (
                   UPDATE bookings SET status = 'EXPIRED', updated_at = now()
                   WHERE status = 'HELD' AND hold_expires_at < now()
                   RETURNING id
               )
               UPDATE seats SET status = 'AVAILABLE', held_by_booking = NULL, held_until = NULL
               WHERE status = 'HELD' AND held_by_booking IN (SELECT id FROM expired)"""
        )


def sweeper_loop():
    while True:
        time.sleep(SWEEP_EVERY_SECONDS)
        try:
            release_expired_holds()
        except Exception as e:  # e.g. "too many clients" during the rush: try again later
            print(f"sweeper: {e.__class__.__name__}", flush=True)


@app.on_event("startup")
def start_sweeper():
    # Each of the 4 workers runs one. Harmless: the UPDATE is safe to run twice.
    threading.Thread(target=sweeper_loop, daemon=True).start()


# ---------------------------------------------------------------- database
def get_db():
    # [NAIVE] A brand-new Postgres connection for EVERY request, held until the
    # request finishes (including the 1-3s we spend waiting on the bank).
    # Postgres allows only 100 connections by default, so a big crowd quickly
    # hits "sorry, too many clients already".
    conn = psycopg.connect(DATABASE_URL, autocommit=True)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------- fake auth
def current_user(authorization: str = Header(...), db=Depends(get_db)) -> int:
    token = authorization.removeprefix("Bearer ").strip()
    # [NAIVE] One DB query on every request just to check who you are.
    row = db.execute("SELECT user_id FROM sessions WHERE token = %s", (token,)).fetchone()
    if not row:
        raise HTTPException(401, "invalid token")
    return row[0]


class LoginIn(BaseModel):
    username: str


@app.post("/login")
def login(body: LoginIn, db=Depends(get_db)):
    # Fake auth: any username works, no password. Creates the user if needed.
    user_id = db.execute(
        """INSERT INTO users (username) VALUES (%s)
           ON CONFLICT (username) DO UPDATE SET username = EXCLUDED.username
           RETURNING id""",
        (body.username,),
    ).fetchone()[0]
    token = secrets.token_hex(16)
    db.execute("INSERT INTO sessions (token, user_id) VALUES (%s, %s)", (token, user_id))
    return {"token": token, "user_id": user_id}


# ---------------------------------------------------------------- search
@app.get("/trains/{train_id}/availability")
def availability(train_id: int, db=Depends(get_db)):
    train = db.execute(
        "SELECT name, tatkal_seats, fare, booking_opens_at FROM trains WHERE id = %s",
        (train_id,),
    ).fetchone()
    if not train:
        raise HTTPException(404, "no such train")
    # [NAIVE] COUNT(*) straight from the main DB on every search. No caching.
    # [STAGE 2] Seats whose hold has expired count as available again.
    available = db.execute(
        """SELECT count(*) FROM seats WHERE train_id = %s
           AND (status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now()))""",
        (train_id,),
    ).fetchone()[0]
    opens_at = train[3]
    return {
        "train_id": train_id,
        "name": train[0],
        "tatkal_seats": train[1],
        "fare": train[2],
        "available": available,
        "booking_opens_at": opens_at.isoformat(),
        "booking_opens_at_epoch": opens_at.timestamp(),
        "is_open": datetime.now(timezone.utc) >= opens_at,
    }


# ---------------------------------------------------------------- book
class BookIn(BaseModel):
    train_id: int


@app.post("/bookings")
def create_booking(body: BookIn, user_id: int = Depends(current_user), db=Depends(get_db)):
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
    return {"booking_id": booking_id, "seat_no": seat_no, "status": "HELD",
            "hold_expires_at": expires.isoformat()}


# ---------------------------------------------------------------- pay
@app.post("/bookings/{booking_id}/pay")
def pay(booking_id: int, user_id: int = Depends(current_user), db=Depends(get_db)):
    b = db.execute(
        """SELECT b.train_id, b.seat_no, b.status, t.fare, b.hold_expires_at
           FROM bookings b JOIN trains t ON t.id = b.train_id
           WHERE b.id = %s AND b.user_id = %s""",
        (booking_id, user_id),
    ).fetchone()
    if not b:
        raise HTTPException(404, "booking not found")
    train_id, seat_no, status, fare, hold_expires_at = b
    # [STAGE 2] You can only pay for a seat you are still holding.
    if status != "HELD":
        raise HTTPException(409, f"booking is {status}")
    if hold_expires_at < datetime.now(timezone.utc):
        raise HTTPException(409, "your seat hold expired")

    # [NAIVE] Still a synchronous bank call while holding our DB connection, with a
    # 5s timeout that can leave someone charged without a ticket. Not fixed yet.
    try:
        r = httpx.post(
            f"{PAYMENT_URL}/charge",
            json={"booking_id": booking_id, "user_id": user_id, "amount": fare},
            timeout=PAYMENT_TIMEOUT_SECONDS,
        )
        paid = r.status_code == 200 and r.json().get("status") == "SUCCESS"
    except httpx.HTTPError:
        paid = False

    # [STAGE 2] All the "after payment" writes happen in ONE transaction, with the
    # booking row and the seat row locked (always in that order, booking then seat,
    # to avoid deadlocks with the sweeper). Either all of it happens, or none.
    with db.transaction():
        db.execute("SELECT 1 FROM bookings WHERE id = %s FOR UPDATE", (booking_id,))
        seat = db.execute(
            """SELECT status, held_by_booking FROM seats
               WHERE train_id = %s AND seat_no = %s FOR UPDATE""",
            (train_id, seat_no),
        ).fetchone()
        still_mine = seat[0] == "HELD" and seat[1] == booking_id
        # (We decide the outcome inside the transaction but raise errors only after
        # it commits: raising inside `with db.transaction()` would roll it back.)
        outcome = "CONFIRMED"

        if not paid:
            # [STAGE 2] Payment failed: release the seat right away so someone else
            # can take it. Before, it stayed in limbo forever.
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
            outcome = "PAYMENT_FAILED"

        elif not still_mine:
            # [STAGE 2] Paid, but the hold ran out during payment and someone else
            # took the seat. Very rare with a 5-minute hold. We do NOT confirm (that
            # would be a double booking); the user needs a refund (a later stage).
            db.execute(
                "UPDATE bookings SET status = 'EXPIRED', updated_at = now() WHERE id = %s",
                (booking_id,),
            )
            outcome = "HOLD_LOST"

        else:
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

    if outcome == "PAYMENT_FAILED":
        raise HTTPException(402, "payment failed")
    if outcome == "HOLD_LOST":
        raise HTTPException(409, "your seat hold expired during payment; refund pending")
    return {"booking_id": booking_id, "seat_no": seat_no, "status": "CONFIRMED"}


# ---------------------------------------------------------------- view
@app.get("/bookings/{booking_id}")
def view_booking(booking_id: int, user_id: int = Depends(current_user), db=Depends(get_db)):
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
def reset(body: ResetIn, db=Depends(get_db)):
    """Wipe all bookings and payments, free every seat, and schedule the window."""
    db.execute("TRUNCATE bookings, payment_ledger, sessions, users RESTART IDENTITY CASCADE")
    db.execute("UPDATE seats SET status = 'AVAILABLE', held_by_booking = NULL, held_until = NULL")
    opens_at = datetime.now(timezone.utc) + timedelta(seconds=body.opens_in_seconds)
    db.execute("UPDATE trains SET booking_opens_at = %s", (opens_at,))
    return {"booking_opens_at": opens_at.isoformat()}


@app.get("/health")
def health():
    return {"ok": True}
