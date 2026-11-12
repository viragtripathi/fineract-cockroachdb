#!/usr/bin/env bash
# Stop the demo.
#
#   ./cleanup-demo.sh                     # stop Fineract and its load balancer (and the standalone cluster)
#   ./cleanup-demo.sh --delete-data       # also delete the data:
#                                         #   standalone:   the local cluster's volumes
#                                         #   multi-region: DROP DATABASE fineract_tenants, fineract_default
set -euo pipefail
. "$(dirname "$0")/lib.sh"

if [ "${1:-}" = "--delete-data" ]; then
  if [ "$MODE" = standalone ]; then
    "${COMPOSE[@]}" down --volumes --remove-orphans
  else
    "${COMPOSE[@]}" down --remove-orphans
    echo "dropping fineract_tenants and fineract_default on the cluster ($SQL_CONTAINER)"
    docker exec "$SQL_CONTAINER" cockroach sql --insecure \
      -e "DROP DATABASE IF EXISTS fineract_default CASCADE; DROP DATABASE IF EXISTS fineract_tenants CASCADE;"
  fi
else
  "${COMPOSE[@]}" down --remove-orphans
fi
echo "done"
