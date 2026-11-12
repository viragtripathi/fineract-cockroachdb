#!/usr/bin/env bash
# Give Fineract's busiest ID sequences a per-node cache.
#
# Fineract's tables use identity columns, which CockroachDB backs with sequences. By default every
# nextval is its own replicated write. With a cache, a node takes IDs in blocks of 256 and hands
# them out from memory.
#
# Trade-off: IDs are no longer handed out in strict time order across nodes (each node works through
# its own block), and a node restart skips the rest of its block. Fineract orders transactions by
# date and creation time and uses the ID only as a tiebreaker, but treat this as a tuning step to
# test with your own workload, not a default.
#
#   ./cache-sequences.sh                      # the sequences behind deposits, withdrawals and repayments
#   ./cache-sequences.sh --all                # every sequence in the tenant database (takes a while)
#   ./cache-sequences.sh m_note m_client      # the sequences of specific tables
set -euo pipefail
. "$(dirname "$0")/lib.sh"

TENANT_DB="${TENANT_DB:-fineract_default}"
CACHE="${CACHE:-256}"
HOT="m_portfolio_command_source m_payment_detail m_savings_account_transaction acc_gl_journal_entry
     notification_generator notification_mapper m_loan_transaction m_loan_transaction_repayment_schedule_mapping
     m_loan_repayment_schedule_history m_external_event"

if [ "${1:-}" = "--all" ]; then
  SEQUENCES="$(crdb_sql -d "$TENANT_DB" "SELECT sequence_name FROM [SHOW SEQUENCES]")"
else
  SEQUENCES="$(for t in ${*:-$HOT}; do echo "${t}_id_seq"; done)"
fi
EXISTING="$(crdb_sql -d "$TENANT_DB" "SELECT sequence_name FROM [SHOW SEQUENCES]")"

for seq in $SEQUENCES; do
  if ! grep -qx "$seq" <<<"$EXISTING"; then echo "   skip  $seq (no such sequence)"; continue; fi
  docker exec "$SQL_CONTAINER" cockroach sql --insecure -d "$TENANT_DB" -e "ALTER SEQUENCE $seq PER NODE CACHE $CACHE" >/dev/null
  echo "   ok    $seq PER NODE CACHE $CACHE"
done
