#!/usr/bin/env bash
# Runs the full experiment:
#   reset the DB -> open the window in 45s -> 5,000 users pile in -> audit the DB.
# [STAGE 3] Also records peak Postgres connections and counts DB errors / 503s in the app log.
set -euo pipefail
cd "$(dirname "$0")"

USERS="${USERS:-5000}"
SPAWN_RATE="${SPAWN_RATE:-250}"     # users/sec; 5000 users take 20s to spawn
OPENS_IN="${OPENS_IN:-45}"          # window opens after everyone has spawned and logged in
RUN_TIME="${RUN_TIME:-3m}"
STAGE="${STAGE:-stage3}"            # names the output files in results/

mkdir -p results   # load test output folder (git-ignored)
echo ">> Resetting DB; Tatkal window opens in ${OPENS_IN}s"
curl -sf -X POST localhost:8000/admin/reset \
  -H 'content-type: application/json' -d "{\"opens_in_seconds\": ${OPENS_IN}}"
echo

# [STAGE 3] Sample the number of open Postgres connections every 0.5 s, over ONE
# psql connection kept open for the whole run (so we aren't locked out at the peak).
# c=420 samples = 210 s, a little longer than the 3-minute run; psql then exits by itself.
echo "SELECT now()::time(0), count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' \\watch i=0.5 c=420" \
  | docker compose exec -T db psql -U tatkal -At > "results/${STAGE}_dbconns.txt" 2>&1 &
SAMPLER=$!
LOG_SINCE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
# [STAGE 3] Connections the app's TCP "front door" (listen queue) had to drop.
listen_drops() {
  docker compose exec -T app awk '/^TcpExt:/ { if (!h) { split($0, k); h = 1 } else { for (i = 1; i <= NF; i++) if (k[i] == "ListenDrops") print $i; exit } }' /proc/net/netstat
}
DROPS_BEFORE=$(listen_drops)

echo ">> Starting ${USERS} users (spawn rate ${SPAWN_RATE}/s) for ${RUN_TIME}"
docker compose --profile loadtest run --rm locust \
  -f locustfile.py --host http://app:8000 \
  --headless -u "$USERS" -r "$SPAWN_RATE" --run-time "$RUN_TIME" \
  --processes 4 \
  --csv /mnt/results/${STAGE} --html /mnt/results/${STAGE}.html \
  --only-summary || true   # locust exits 1 when any request failed; we expect that

kill "$SAMPLER" 2>/dev/null || true
PEAK=$(cut -d'|' -f2 "results/${STAGE}_dbconns.txt" | grep -E '^[0-9]+$' | sort -n | tail -1)
{
  echo "Peak Postgres connections (incl. bank + this sampler): ${PEAK}"
  echo "App log 'too many clients' errors: $(docker compose logs app --since "$LOG_SINCE" 2>&1 | grep -c 'too many clients' || true)"
  echo "App log 503 responses:             $(docker compose logs app --since "$LOG_SINCE" 2>&1 | grep -c '" 503' || true)"
  echo "App log 500 responses:             $(docker compose logs app --since "$LOG_SINCE" 2>&1 | grep -c '" 500' || true)"
  echo "TCP connections dropped at the app's front door (listen queue full): $(( $(listen_drops) - DROPS_BEFORE ))"
} | tee "results/${STAGE}_server.txt"

echo ">> Auditing the database"
docker compose exec -T app python report.py | tee results/${STAGE}_audit.txt
