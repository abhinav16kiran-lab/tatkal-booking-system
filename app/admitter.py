"""
[STAGE 5] The waiting room's "doorman": a separate small process.

Every 0.25 s it:
  1. refreshes the seat summary (free / on hold) from Postgres: 1 small query
  2. lets the next people in line into booking, up to QUEUE_ADMIT_LIMIT

Why not a thread inside the web app? We tried (see README, "first tries"). During
the 10:00 spike each web worker is juggling 40 request threads, and a background
thread only gets a turn now and then (Python runs one thread at a time per
process, the "GIL"). Admissions stalled for seconds exactly when they mattered.
A dedicated process is never busy serving requests, so it ticks on time.
"""
import os
import time

os.environ.setdefault("DB_POOL_SIZE", "1")  # one DB connection is plenty for this job

import main  # noqa: E402  (reuses the Lua scripts and helpers from the web app)

TICK_SECONDS = 0.25

main.pool.open(wait=True)
print(f"admitter: started, limit {main.QUEUE_ADMIT_LIMIT}, tick {TICK_SECONDS}s", flush=True)
while True:
    time.sleep(TICK_SECONDS)
    try:
        for train_id in main.cache.smembers("q:trains"):
            main.refresh_seat_summary(int(train_id))
            main.admit_next(int(train_id))
    except Exception as e:  # never let the doorman die
        print(f"admitter: {e.__class__.__name__}: {e}", flush=True)
