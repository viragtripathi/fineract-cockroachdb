#!/usr/bin/env bash
# Turn Fineract's two databases into multi-region databases that survive the loss of a region.
#
#   ./multi-region-setup.sh us-east-1 us-west-2 eu-west-1
#                           primary   secondary  other region(s)
#
# Run it after Fineract's first start. These are online changes: Fineract keeps running.
# Nothing in the application changes and Fineract does not need a restart.
set -euo pipefail
DEMO_MODE="${DEMO_MODE:-multi-region}"
. "$(dirname "$0")/lib.sh"

PRIMARY="${1:?usage: multi-region-setup.sh <primary-region> <secondary-region> [other-region...]}"
SECONDARY="${2:?usage: multi-region-setup.sh <primary-region> <secondary-region> [other-region...]}"
shift 2
run() { echo "   $1"; docker exec "$SQL_CONTAINER" cockroach sql --insecure -e "$1" >/dev/null; }

for db in fineract_tenants fineract_default; do
  echo "== $db"
  run "ALTER DATABASE $db SET PRIMARY REGION \"$PRIMARY\""
  for region in "$SECONDARY" "$@"; do
    run "ALTER DATABASE $db ADD REGION IF NOT EXISTS \"$region\""
  done
  run "ALTER DATABASE $db SET SECONDARY REGION \"$SECONDARY\""
  run "ALTER DATABASE $db SURVIVE REGION FAILURE"
done
docker exec "$SQL_CONTAINER" cockroach sql --insecure --format=table \
  -e "SELECT database_name, primary_region, secondary_region, regions, survival_goal FROM [SHOW DATABASES] WHERE database_name LIKE 'fineract%'"
