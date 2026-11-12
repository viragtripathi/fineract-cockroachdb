#!/usr/bin/env bash
# Start Apache Fineract on CockroachDB.
#
#   ./run-demo.sh                 # standalone: a local 3-node CockroachDB cluster + Fineract
#   ./run-demo.sh multi-region    # Fineract against an existing multi-region cluster (env/multi-region.env)
#
# The first start applies Fineract's whole schema (about 2,100 Liquibase changesets), so it takes a
# while; progress is printed. Later starts only check that the schema is current.
set -euo pipefail
DEMO_MODE="${1:-${DEMO_MODE:-standalone}}"
. "$(dirname "$0")/lib.sh"
echo "$MODE" > .demo-mode

echo "== Fineract on CockroachDB ($MODE)"
# The Fineract image is the official Apache binary release, repackaged without changes.
FINERACT_IMAGE="${FINERACT_IMAGE:-fineract-release:1.16.1}"
if [ "$FINERACT_IMAGE" = fineract-release:1.16.1 ] && ! docker image inspect "$FINERACT_IMAGE" >/dev/null 2>&1; then
  echo "== building $FINERACT_IMAGE from the Apache Fineract 1.16.1 binary release (one-time download)"
  docker build -t "$FINERACT_IMAGE" fineract-image
fi
if [ "$MODE" != standalone ]; then
  # An existing cluster only needs Fineract's two empty databases.
  docker exec "$SQL_CONTAINER" cockroach sql --insecure \
    -e "CREATE DATABASE IF NOT EXISTS fineract_tenants; CREATE DATABASE IF NOT EXISTS fineract_default;" >/dev/null
fi
"${COMPOSE[@]}" up -d

echo "== waiting for Fineract (schema migration on first start)"
START=$(date +%s)
until curl -sk -m 3 "$FINERACT_URL/actuator/health" 2>/dev/null | grep -q '"status":"UP"'; do
  if [ "$(docker inspect fineract --format '{{.State.Status}}' 2>/dev/null)" != running ]; then
    echo "Fineract stopped. Last log lines:" >&2; docker logs fineract 2>&1 | tail -20 >&2; exit 1
  fi
  applied="$(crdb_sql "SELECT count(*) FROM fineract_default.public.databasechangelog" 2>/dev/null || true)"
  printf '   %4ss  changesets applied to fineract_default: %s\n' "$(( $(date +%s) - START ))" "${applied:-0}"
  sleep 15
done

cat <<MSG

Fineract is up (took $(( $(date +%s) - START ))s) on $(crdb_sql "SELECT split_part(version(), ' (', 1)")

  API          $FINERACT_URL/api/v1          (user mifos / password, header Fineract-Platform-TenantId: default)
  Swagger UI   $FINERACT_URL/swagger-ui/index.html
  Health       $FINERACT_URL/actuator/health
  LB stats     http://localhost:${LB_STATS_PORT:-8405}/

Next:
  ./e2e-test.sh        one customer end to end, checked in SQL
  ./load-test.py       deposit traffic with an exact money check
  ./chaos-test.sh      break the database under that traffic
MSG
