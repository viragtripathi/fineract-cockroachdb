# Shared by the demo scripts. Works out which mode the demo runs in and loads its settings.
#   mode: first of $DEMO_MODE, the mode ./run-demo.sh was last started with, "standalone"
cd "$(dirname "${BASH_SOURCE[0]}")"

MODE="${DEMO_MODE:-$(cat .demo-mode 2>/dev/null || echo standalone)}"
ENV_FILE="env/$MODE.env"
[ -f "$ENV_FILE" ] || { echo "unknown mode '$MODE' (expected one of: $(ls env | sed 's/\.env$//' | tr '\n' ' '))" >&2; exit 1; }
_sql_container_override="${SQL_CONTAINER:-}"
set -a; . "$ENV_FILE"; set +a
SQL_CONTAINER="${_sql_container_override:-$SQL_CONTAINER}"

COMPOSE=(docker compose --env-file "$ENV_FILE" -f docker-compose.yml)
[ "$MODE" = standalone ] && COMPOSE+=(-f docker-compose.cluster.yml)

FINERACT_URL="${FINERACT_URL:-https://localhost:${FINERACT_PORT:-8443}/fineract-provider}"

# crdb_sql [-d database] "statement"  -> CSV rows without the header
crdb_sql() {
  local db=()
  if [ "$1" = "-d" ]; then db=(-d "$2"); shift 2; fi
  # ${db[@]+...}: an empty array counts as unset under `set -u` in bash 3.2 (macOS)
  docker exec "$SQL_CONTAINER" cockroach sql --insecure ${db[@]+"${db[@]}"} --format=csv -e "$1" | tail -n +2
}
