#!/usr/bin/env bash
# Runs the full Stage 1 experiment:
#   reset the DB -> open the window in 45s -> 5,000 users pile in -> audit the DB.
set -euo pipefail
cd "$(dirname "$0")"

USERS="${USERS:-5000}"
SPAWN_RATE="${SPAWN_RATE:-250}"     # users/sec; 5000 users take 20s to spawn
OPENS_IN="${OPENS_IN:-45}"          # window opens after everyone has spawned and logged in
RUN_TIME="${RUN_TIME:-3m}"
STAGE="${STAGE:-stage2}"            # names the output files in results/

mkdir -p results   # load test output folder (git-ignored)
echo ">> Resetting DB; Tatkal window opens in ${OPENS_IN}s"
curl -sf -X POST localhost:8000/admin/reset \
  -H 'content-type: application/json' -d "{\"opens_in_seconds\": ${OPENS_IN}}"
echo

echo ">> Starting ${USERS} users (spawn rate ${SPAWN_RATE}/s) for ${RUN_TIME}"
docker compose --profile loadtest run --rm locust \
  -f locustfile.py --host http://app:8000 \
  --headless -u "$USERS" -r "$SPAWN_RATE" --run-time "$RUN_TIME" \
  --processes 4 \
  --csv /mnt/results/${STAGE} --html /mnt/results/${STAGE}.html \
  --only-summary || true   # locust exits 1 when any request failed; we expect that

echo ">> Auditing the database"
docker compose exec -T app python report.py | tee results/${STAGE}_audit.txt
