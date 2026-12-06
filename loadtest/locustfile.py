"""
Tatkal rush simulation.

Each simulated user:
  1. logs in early (while the window is still closed), like real people do at 9:55
  2. waits, staring at the clock, until the window opens
  3. the instant it opens: search -> book -> pay -> view booking
  4. if something errors (500, timeout), retries a few times, like a frustrated human
  5. stops after one ticket (or giving up)

All 5,000 users are spawned BEFORE the window opens, so they all fire at the
same moment. That spike is the whole problem.
"""
import time
import uuid

import gevent
from locust import HttpUser, constant, task
from locust.exception import StopUser

TRAIN_ID = 12951
MAX_ATTEMPTS = 3


class TatkalUser(HttpUser):
    wait_time = constant(0)
    # A human gives up on a page after about 30 seconds.
    network_timeout = 30.0
    connection_timeout = 30.0

    def on_start(self):
        self.username = f"user-{uuid.uuid4().hex[:12]}"
        self.token = None
        self.opens_at = None
        for _ in range(10):  # keep trying to log in until it works
            with self.client.post("/login", json={"username": self.username},
                                  name="1 login", catch_response=True) as r:
                if r.status_code == 200:
                    self.token = r.json()["token"]
                    break
                r.failure(f"login {r.status_code}")
            gevent.sleep(1)
        for _ in range(10):  # learn when the window opens
            r = self.client.get(f"/trains/{TRAIN_ID}/availability", name="0 get window time")
            if r.status_code == 200:
                self.opens_at = r.json()["booking_opens_at_epoch"]
                break
            gevent.sleep(1)
        if not self.token or not self.opens_at:
            raise StopUser()

    @property
    def auth(self):
        return {"Authorization": f"Bearer {self.token}"}

    @task
    def tatkal_rush(self):
        # Wait for 10:00:00. Everyone wakes up within the same ~50 ms.
        while time.time() < self.opens_at:
            gevent.sleep(0.05)

        for _attempt in range(MAX_ATTEMPTS):
            # --- search
            with self.client.get(f"/trains/{TRAIN_ID}/availability",
                                 name="2 search", catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"search {r.status_code}")
                    continue
                if r.json()["available"] == 0:
                    r.success()
                    raise StopUser()  # sold out, go home

            # --- book
            with self.client.post("/bookings", json={"train_id": TRAIN_ID}, headers=self.auth,
                                  name="3 book", catch_response=True) as r:
                if r.status_code == 409:      # sold out: a correct answer, not an error
                    r.success()
                    raise StopUser()
                if r.status_code != 200:
                    r.failure(f"book {r.status_code}")
                    continue
                booking_id = r.json()["booking_id"]

            # --- pay (only once: a human won't knowingly pay twice)
            with self.client.post(f"/bookings/{booking_id}/pay", headers=self.auth,
                                  name="4 pay", catch_response=True) as r:
                if r.status_code == 402:
                    r.success()               # bank declined: a correct answer
                    raise StopUser()
                if r.status_code != 200:
                    r.failure(f"pay {r.status_code}")
                    raise StopUser()

            # --- view ticket
            self.client.get(f"/bookings/{booking_id}", headers=self.auth, name="5 view booking")
            raise StopUser()

        raise StopUser()  # gave up after MAX_ATTEMPTS
