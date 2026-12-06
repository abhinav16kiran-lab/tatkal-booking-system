"""
Stage 1: the NAIVE Tatkal booking API.

This code is written the way a first version often gets written. It works fine
with 1 user and falls apart with 5,000. The comments tagged [NAIVE] mark the
exact spots that break, so later stages can fix them one by one.
"""
import os
import secrets
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

DATABASE_URL = os.environ["DATABASE_URL"]
PAYMENT_URL = os.environ.get("PAYMENT_URL", "http://payment:9000")
# How long we wait for the bank before giving up.
PAYMENT_TIMEOUT_SECONDS = float(os.environ.get("PAYMENT_TIMEOUT_SECONDS", "5"))

app = FastAPI(title="Tatkal Booking - Stage 1 (naive)")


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
    available = db.execute(
        "SELECT count(*) FROM seats WHERE train_id = %s AND status = 'AVAILABLE'",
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

    # [NAIVE] CHECK-THEN-ACT RACE.
    # Step 1: "Is there a free seat?"  Step 2: "Give it to me."
    # Between step 1 and the moment the seat is finally marked BOOKED (after
    # payment, seconds later), hundreds of other requests run step 1 too and
    # ALL see the same seat as free. No lock, no transaction, no constraint.
    row = db.execute(
        """SELECT seat_no FROM seats
           WHERE train_id = %s AND status = 'AVAILABLE'
           ORDER BY seat_no LIMIT 1""",
        (body.train_id,),
    ).fetchone()
    if not row:
        raise HTTPException(409, "sold out")
    seat_no = row[0]

    booking_id = db.execute(
        """INSERT INTO bookings (user_id, train_id, seat_no, status)
           VALUES (%s, %s, %s, 'PENDING_PAYMENT') RETURNING id""",
        (user_id, body.train_id, seat_no),
    ).fetchone()[0]
    # Note: the seat is still 'AVAILABLE' here. It only flips after payment.
    return {"booking_id": booking_id, "seat_no": seat_no, "status": "PENDING_PAYMENT"}


# ---------------------------------------------------------------- pay
@app.post("/bookings/{booking_id}/pay")
def pay(booking_id: int, user_id: int = Depends(current_user), db=Depends(get_db)):
    b = db.execute(
        """SELECT b.train_id, b.seat_no, b.status, t.fare
           FROM bookings b JOIN trains t ON t.id = b.train_id
           WHERE b.id = %s AND b.user_id = %s""",
        (booking_id, user_id),
    ).fetchone()
    if not b:
        raise HTTPException(404, "booking not found")
    train_id, seat_no, status, fare = b
    if status != "PENDING_PAYMENT":
        raise HTTPException(409, f"booking is {status}")

    # [NAIVE] Synchronous call to the bank while still holding our DB connection.
    # If the bank is slow and we hit our timeout, we mark the booking FAILED.
    # But the bank may still finish the charge a moment later. Money gone, no seat.
    try:
        r = httpx.post(
            f"{PAYMENT_URL}/charge",
            json={"booking_id": booking_id, "user_id": user_id, "amount": fare},
            timeout=PAYMENT_TIMEOUT_SECONDS,
        )
        paid = r.status_code == 200 and r.json().get("status") == "SUCCESS"
    except httpx.HTTPError:
        paid = False

    if not paid:
        db.execute(
            "UPDATE bookings SET status = 'PAYMENT_FAILED', updated_at = now() WHERE id = %s",
            (booking_id,),
        )
        raise HTTPException(402, "payment failed")

    # [NAIVE] We never re-check that the seat is still free. We just stamp it.
    # [NAIVE] Two separate statements, no transaction. If we crash in between,
    # the data is half-written.
    db.execute(
        "UPDATE seats SET status = 'BOOKED' WHERE train_id = %s AND seat_no = %s",
        (train_id, seat_no),
    )
    db.execute(
        "UPDATE bookings SET status = 'CONFIRMED', updated_at = now() WHERE id = %s",
        (booking_id,),
    )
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
    db.execute("UPDATE seats SET status = 'AVAILABLE'")
    opens_at = datetime.now(timezone.utc) + timedelta(seconds=body.opens_in_seconds)
    db.execute("UPDATE trains SET booking_opens_at = %s", (opens_at,))
    return {"booking_opens_at": opens_at.isoformat()}


@app.get("/health")
def health():
    return {"ok": True}
