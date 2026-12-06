"""
A fake bank / payment gateway.

- Each charge takes a random 1-3 seconds (real gateways are slow).
- 10% of charges fail (insufficient funds, OTP timeout, ...).
- Every charge, success or failure, is written to `payment_ledger`. That table is
  the bank's record of whose money was actually taken.

Important: the bank does NOT care if the caller has stopped waiting. If our app
times out after 5s but the bank finishes at 6s, the money is still taken.
That is how "money deducted, ticket not booked" happens in real life.

Capacity: 2 worker processes x 40 threads = about 80 charges in progress at a
time. That is a real limit; gateways throttle merchants.
"""
import os
import random
import time

from fastapi import FastAPI
from psycopg_pool import ConnectionPool
from pydantic import BaseModel

# The bank is a well-run system: it keeps a small pool of DB connections that it
# opens at startup, so it never fights our app for new ones.
pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=5, max_size=5,
                      kwargs={"autocommit": True})

app = FastAPI(title="Fake Payment Gateway")


class ChargeIn(BaseModel):
    booking_id: int
    user_id: int
    amount: int


@app.post("/charge")
def charge(body: ChargeIn):
    time.sleep(random.uniform(1.0, 3.0))          # slow bank
    status = "FAILED" if random.random() < 0.10 else "SUCCESS"
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO payment_ledger (booking_id, user_id, amount, status) VALUES (%s, %s, %s, %s)",
            (body.booking_id, body.user_id, body.amount, status),
        )
    return {"status": status}


@app.get("/health")
def health():
    return {"ok": True}
