#!/usr/bin/env bash
# Break CockroachDB underneath Fineract while deposits are flowing, then check the money.
#
#   standalone:    ./chaos-test.sh node crdb-2            # kill one of the three nodes, bring it back
#   multi-region:  ./chaos-test.sh node us-east-1a-n1     # crash one node, bring it back
#                  ./chaos-test.sh region us-east-1       # take the primary region down, bring it back
#
# Timeline: DURATION seconds of traffic, failure at FAIL_AT, recovery at RECOVER_AT.
# In multi-region mode failures go through the demo cluster's chaos control plane (CHAOS_URL), and
# recovering a region is followed by ./failback.sh. Set FAIL_CMD / RECOVER_CMD to use your own.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

KIND="${1:?usage: chaos-test.sh node|region <name>}"
TARGET="${2:?usage: chaos-test.sh node|region <name>}"
DURATION="${DURATION:-150}"
FAIL_AT="${FAIL_AT:-30}"
RECOVER_AT="${RECOVER_AT:-90}"
WORKERS="${WORKERS:-8}"
ACCOUNTS="${ACCOUNTS:-20}"
CHAOS_URL="${CHAOS_URL:-http://localhost:8088}"
OUT="${OUT:-results/chaos-$KIND-$TARGET.json}"

if [ "$MODE" = standalone ]; then
  [ "$KIND" = node ] || { echo "the standalone cluster has one region; use: chaos-test.sh node crdb-2" >&2; exit 1; }
  FAIL_CMD="${FAIL_CMD:-docker kill $TARGET}"
  RECOVER_CMD="${RECOVER_CMD:-docker start $TARGET}"
  CHECK_CONTAINER="$(for n in crdb-1 crdb-2 crdb-3; do [ "$n" != "$TARGET" ] && echo "$n" && break; done)"
else
  post() { echo "curl -s -m 60 -X POST $CHAOS_URL/api/chaos -H 'content-type: application/json' -d '$1'"; }
  if [ "$KIND" = region ]; then
    FAIL_CMD="${FAIL_CMD:-$(post "{\"action\":\"outage\",\"kind\":\"region\",\"value\":\"$TARGET\",\"confirm\":true}")}"
    RECOVER_CMD="${RECOVER_CMD:-$(post '{"action":"recover","kind":"all","value":""}') >/dev/null; ./failback.sh $TARGET}"
  else
    FAIL_CMD="${FAIL_CMD:-$(post "{\"action\":\"crash\",\"kind\":\"node\",\"value\":\"$TARGET\",\"confirm\":true}")}"
    RECOVER_CMD="${RECOVER_CMD:-$(post '{"action":"recover","kind":"all","value":""}')}"
  fi
  CHECK_CONTAINER="$SURVIVOR_CONTAINER"
fi

mkdir -p "$(dirname "$OUT")"
exec ./load-test.py --url "$FINERACT_URL" --accounts "$ACCOUNTS" --workers "$WORKERS" --duration "$DURATION" \
  --event "$FAIL_AT:FAIL $KIND $TARGET:$FAIL_CMD" \
  --event "$RECOVER_AT:RECOVER:$RECOVER_CMD" \
  --sql-container "$CHECK_CONTAINER" --out "$OUT"
