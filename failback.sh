#!/usr/bin/env bash
# Bring Fineract's data home after its primary region has recovered.
#
# Fineract works best when its connections and the leases of its data are in the same region.
# After a lost primary region returns, this script waits for the region's nodes to be live and then
# relocates the leases of the Fineract databases to them in one step.
#
#   ./failback.sh us-east-1
set -euo pipefail
DEMO_MODE="${DEMO_MODE:-multi-region}"
. "$(dirname "$0")/lib.sh"

REGION="${1:?usage: failback.sh <primary-region>}"
SQL_CONTAINER="$SURVIVOR_CONTAINER"                      # a node outside the recovering region
DATABASES="${DATABASES:-fineract_tenants fineract_default}"
WAIT="${WAIT:-120}"

sql() { docker exec "$SQL_CONTAINER" cockroach sql --insecure --format=csv -e "$1" 2>/dev/null | tail -n +2; }

# node ids (= store ids on single-store nodes) of the region, once all of them are live
deadline=$(( $(date +%s) + WAIT ))
while :; do
  status="$(docker exec "$SQL_CONTAINER" cockroach node status --insecure --format=csv 2>/dev/null | tail -n +2 | grep "region=$REGION" || true)"
  total="$(printf '%s\n' "$status" | grep -c . || true)"
  live="$(printf '%s\n' "$status" | awk -F, '$(NF-1) == "true" && $NF == "true"' | grep -c . || true)"
  [ "$total" -gt 0 ] && [ "$live" = "$total" ] && break
  [ "$(date +%s)" -ge "$deadline" ] && { echo "failback: nodes in $REGION not live after ${WAIT}s" >&2; exit 1; }
  sleep 1
done
STORES=($(printf '%s\n' "$status" | cut -d, -f1))
echo "failback: $REGION is live (nodes ${STORES[*]}), relocating leases"

i=0
for db in $DATABASES; do
  for range_id in $(sql "SELECT range_id FROM [SHOW RANGES FROM DATABASE $db WITH DETAILS] WHERE lease_holder_locality NOT LIKE '%region=$REGION%'"); do
    store="${STORES[$(( i % ${#STORES[@]} ))]}"; i=$(( i + 1 ))
    sql "ALTER RANGE $range_id RELOCATE LEASE TO $store" >/dev/null || echo "failback: range $range_id not moved (will follow on its own)"
  done
done
for db in $DATABASES; do
  echo "failback: $db leases -> $(sql "SELECT lease_holder_locality || ' x' || count(*)::string FROM [SHOW RANGES FROM DATABASE $db WITH DETAILS] GROUP BY lease_holder_locality" | tr '\n' ' ')"
done
