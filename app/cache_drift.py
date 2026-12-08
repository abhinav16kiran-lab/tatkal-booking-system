"""
[STAGE 4] Cache staleness monitor. Runs during the load test.

Every 0.5 s it reads "seats left" from Redis (what searchers are told) and from
Postgres (the truth), and records the difference. At the end it prints a summary.

Run:  docker compose exec app python cache_drift.py <seconds>

The two reads are not taken at the exact same instant, so a difference of 1 for a
single sample can just be a booking that happened between the two reads.
"""
import os
import sys
import time

import psycopg
import redis

SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 60
TRAIN_ID = 12951
r = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://redis:6379/0"), decode_responses=True)
db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)

samples, cached_samples, wrong, worst = 0, 0, 0, 0
end = time.time() + SECONDS
while time.time() < end:
    t0 = time.time()
    cached = r.get(f"train:{TRAIN_ID}:available")
    t1 = time.time()
    truth = db.execute(
        """SELECT count(*) FROM seats WHERE train_id = %s
           AND (status = 'AVAILABLE' OR (status = 'HELD' AND held_until < now()))""",
        (TRAIN_ID,),
    ).fetchone()[0]
    t2 = time.time()
    if t2 - t0 > 1:  # this monitor itself was slowed down: say where
        print(f"{time.strftime('%H:%M:%S')}  (slow sample: redis {t1 - t0:.1f} s, db {t2 - t1:.1f} s)", flush=True)
    t2 = time.time()
    if t2 - t0 > 1:  # this monitor itself was slowed down: say where
        print(f"{time.strftime('%H:%M:%S')}  (slow sample: redis {t1 - t0:.1f} s, db {t2 - t1:.1f} s)", flush=True)
    samples += 1
    if cached is not None:
        cached_samples += 1
        diff = max(0, int(cached)) - truth
        if diff:
            wrong += 1
            worst = max(worst, abs(diff), key=abs)
        print(f"{time.strftime('%H:%M:%S')}  cache={cached:>4}  db={truth:>4}  diff={diff:+d}", flush=True)
    else:
        print(f"{time.strftime('%H:%M:%S')}  cache=   -  db={truth:>4}  (not cached)", flush=True)
    time.sleep(0.5)

print("-" * 60)
print(f"Samples taken                 : {samples}  ({cached_samples} with a cached value)")
print(f"Samples where cache != DB     : {wrong}")
print(f"Largest difference (seats)    : {worst}")
