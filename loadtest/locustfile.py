"""
Tatkal rush simulation.

Each simulated user:
  1. logs in early (while the window is still closed), like real people do at 9:55
  2. waits, staring at the clock, until the window opens
  3. the instant it opens: search -> book -> pay -> view booking
     [STAGE 5] ...now: join the waiting room -> poll "what's my position?" every
     2-3 s -> when admitted: search -> book -> pay -> view booking
  4. if something errors (500, timeout), retries a few times, like a frustrated human
  5. stops after one ticket (or giving up)

All 5,000 users are spawned BEFORE the window opens, so they all fire at the
same moment. That spike is the whole problem.
"""
import random
import time
import uuid

import gevent
from locust import HttpUser, constant, task
from locust.exception import StopUser

TRAIN_ID = 12951
MAX_ATTEMPTS = 3
MAX_WAIT_IN_QUEUE = 300  # [STAGE 5] seconds a person is willing to sit in the waiting room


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

    def wait_in_queue(self):
        """[STAGE 5] Join the line, then poll until it's our turn. Returns the queue
        token once admitted, or stops the user (sold out / gave up)."""
        token = None
        for _ in range(MAX_ATTEMPTS):  # same patience as before: 3 tries to get in
            with self.client.post("/queue/join", json={"train_id": TRAIN_ID}, headers=self.auth,
                                  name="q join", catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"join {r.status_code}")
                    continue  # retry at once, like search did in earlier stages
                body = r.json()
                if body["state"] == "sold_out":
                    raise StopUser()
                token = body["queue_token"]
                break
        if not token:
            raise StopUser()
        self.queue_token = token

        give_up_at = time.time() + MAX_WAIT_IN_QUEUE
        poll_after = 2
        while time.time() < give_up_at:
            # The waiting page refreshes itself as often as the server suggests, with a
            # little randomness so everyone doesn't poll in the same instant.
            gevent.sleep(poll_after * random.uniform(0.8, 1.2))
            with self.client.get(f"/queue/status?token={token}", name="q status",
                                 catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"status {r.status_code}")
                    continue
                body = r.json()
                state, poll_after = body["state"], body.get("poll_after", 2)
            if state == "admitted":
                return
            if state in ("sold_out", "expired", "done"):
                raise StopUser()
        self.leave_queue()
        raise StopUser()

    def leave_queue(self):
        # [STAGE 5] Closing the page tells the server, so our slot goes to the next person.
        self.client.post(f"/queue/leave?token={self.queue_token}", name="q leave")

    @task
    def tatkal_rush(self):
        # Wait for 10:00:00. Everyone wakes up within the same ~50 ms.
        while time.time() < self.opens_at:
            gevent.sleep(0.05)

        self.wait_in_queue()  # [STAGE 5]

        for _attempt in range(MAX_ATTEMPTS):
            # --- search
            with self.client.get(f"/trains/{TRAIN_ID}/availability",
                                 name="2 search", catch_response=True) as r:
                if r.status_code != 200:
                    r.failure(f"search {r.status_code}")
                    continue
                # [STAGE 5] Admitted users don't give up on "0 available": seats on hold
                # may come back, and the book step tells us if it's really sold out.

            # --- book
            booking_id = None
            keep_trying_until = time.time() + 60  # our turn lasts 60 s
            while booking_id is None and time.time() < keep_trying_until:
                with self.client.post("/bookings", json={"train_id": TRAIN_ID}, headers=self.auth,
                                      name="3 book", catch_response=True) as r:
                    if r.status_code == 409 and r.headers.get("Retry-After"):
                        # [STAGE 5] All seats on hold: keep our turn, try again shortly.
                        r.success()
                        gevent.sleep(float(r.headers["Retry-After"]))
                        continue
                    if r.status_code == 409:  # sold out: a correct answer, not an error
                        r.success()           # (the server already freed our queue slot)
                        raise StopUser()
                    if r.status_code != 200:
                        r.failure(f"book {r.status_code}")
                        break
                    booking_id = r.json()["booking_id"]
            if booking_id is None:
                continue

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

        self.leave_queue()  # [STAGE 5]
        raise StopUser()  # gave up after MAX_ATTEMPTS
