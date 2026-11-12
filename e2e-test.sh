#!/usr/bin/env bash
# End-to-end banking flow against Apache Fineract running on CockroachDB.
#
# Walks one customer through the life of a core-banking relationship using only
# Fineract's public REST API, then checks the result directly in CockroachDB:
#   chart of accounts -> client -> savings (deposit, withdrawal)
#   -> loan (apply, approve, disburse, repay) -> journal entries -> SQL checks
#
# Safe to re-run: every run creates its own uniquely named products and client.
#
# Environment: FINERACT_URL, SQL_CONTAINER (both default to the running demo), SKIP_SQL=1 for the API flow only.
# Requires: curl, jq, docker (for the SQL checks).
set -euo pipefail
. "$(dirname "$0")/lib.sh"          # FINERACT_URL, SQL_CONTAINER for the mode the demo runs in

TENANT="${TENANT:-default}"
FINERACT_USER="${FINERACT_USER:-mifos}"
FINERACT_PASSWORD="${FINERACT_PASSWORD:-password}"
SKIP_SQL="${SKIP_SQL:-}"            # set to 1 to run the API flow only
TENANT_DB="${TENANT_DB:-fineract_default}"

API="$FINERACT_URL/api/v1"
RUN="$(date +%m%d%H%M%S)"            # unique suffix for this run
SHORT="${RUN: -3}"                   # product short names are max 4 chars
LOCALE='"locale":"en","dateFormat":"dd MMMM yyyy"'

# Fineract validates dates against the tenant's business date (Asia/Kolkata).
day() { TZ=Asia/Kolkata date -v"$1" "+%d %B %Y" 2>/dev/null || TZ=Asia/Kolkata date -d "$2" "+%d %B %Y"; }
TODAY="$(TZ=Asia/Kolkata date "+%d %B %Y")"
D90="$(day -90d '90 days ago')"      # relationship starts 90 days ago
D60="$(day -60d '60 days ago')"
D30="$(day -30d '30 days ago')"

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '   \033[32mok\033[0m  %s\n' "$*"; }
fail() { printf '   \033[31mFAIL\033[0m %s\n' "$*" >&2; exit 1; }
trap 'echo "   aborted: an API call failed" >&2; exit 1' TERM   # raised by call() from inside $(...)

# call METHOD PATH [JSON] -> prints the response body, fails on HTTP >= 400
call() {
  local method="$1" path="$2" body="${3:-}" out code
  out="$(mktemp)"
  code="$(curl -sk -o "$out" -w '%{http_code}' -X "$method" "$API$path" \
    -u "$FINERACT_USER:$FINERACT_PASSWORD" \
    -H "Fineract-Platform-TenantId: $TENANT" -H 'Content-Type: application/json' \
    ${body:+-d "$body"})"
  if [ "$code" -ge 400 ]; then
    echo "   $method $path -> HTTP $code" >&2
    jq -c '{developerMessage, errors: [.errors[]?.developerMessage]}' "$out" >&2 2>/dev/null || cat "$out" >&2
    rm -f "$out"; kill -TERM $$; exit 1
  fi
  cat "$out"; rm -f "$out"
}

sql() { docker exec "$SQL_CONTAINER" cockroach sql --insecure -d "$TENANT_DB" --format=table -e "$1"; }
sqlv() { docker exec "$SQL_CONTAINER" cockroach sql --insecure -d "$TENANT_DB" --format=csv -e "$1" | tail -1; }

# ---------------------------------------------------------------------------
step "0. Fineract is healthy and the login works"
curl -sk "$FINERACT_URL/actuator/health" | jq -e '.status == "UP"' >/dev/null || fail "Fineract is not UP at $FINERACT_URL"
call POST /authentication "{\"username\":\"$FINERACT_USER\",\"password\":\"$FINERACT_PASSWORD\"}" \
  | jq -e '.authenticated == true' >/dev/null || fail "authentication failed"
ok "health UP, authenticated as $FINERACT_USER on tenant '$TENANT'"
[ -n "$SKIP_SQL" ] || ok "database: $(sqlv 'select version()' | tr -d '"' | cut -d'(' -f1)"

# ---------------------------------------------------------------------------
step "1. Chart of accounts (double-entry ledger)"
# type: 1 asset, 2 liability, 4 income, 5 expense. usage 1 = detail, manualEntriesAllowed for clarity.
gl() { # gl NAME CODE TYPE -> id (re-uses an existing account with the same glCode)
  local id
  id="$(call GET /glaccounts | jq -r --arg c "$2" '[.[] | select(.glCode == $c)][0].id // empty')"
  if [ -z "$id" ]; then
    id="$(call POST /glaccounts "{\"name\":\"$1\",\"glCode\":\"$2\",\"type\":$3,\"usage\":1,\"manualEntriesAllowed\":true,\"description\":\"CockroachDB demo\"}" | jq -r .resourceId)"
  fi
  echo "$id"
}
GL_CASH="$(gl 'Cash and Bank' 'CRDB-1000' 1)"
GL_LOANS="$(gl 'Loan Portfolio' 'CRDB-1100' 1)"
GL_LOAN_SUSPENSE="$(gl 'Loan Transfers in Suspense' 'CRDB-1200' 1)"
GL_SAVINGS="$(gl 'Savings Deposits' 'CRDB-2000' 2)"
GL_OVERPAY="$(gl 'Loan Overpayments' 'CRDB-2100' 2)"
GL_SAVINGS_SUSPENSE="$(gl 'Savings Transfers in Suspense' 'CRDB-2200' 2)"
GL_INCOME="$(gl 'Interest and Fee Income' 'CRDB-4000' 4)"
GL_EXPENSE="$(gl 'Interest Expense and Write-offs' 'CRDB-5000' 5)"
ok "GL accounts: cash=$GL_CASH loans=$GL_LOANS savings=$GL_SAVINGS income=$GL_INCOME expense=$GL_EXPENSE"

PAYMENT_TYPE_ID="$(call GET /paymenttypes | jq -r '[.[] | select(.name == "Bank Transfer")][0].id // empty')"
[ -n "$PAYMENT_TYPE_ID" ] || PAYMENT_TYPE_ID="$(call POST /paymenttypes '{"name":"Bank Transfer","description":"CockroachDB demo","isCashPayment":false,"position":1}' | jq -r .resourceId)"
ok "payment type: Bank Transfer ($PAYMENT_TYPE_ID)"

# ---------------------------------------------------------------------------
step "2. Onboard a client"
CLIENT_ID="$(call POST /clients "{\"officeId\":1,\"legalFormId\":1,\"firstname\":\"Ada\",\"lastname\":\"Roach-$RUN\",\"externalId\":\"crdb-demo-$RUN\",\"active\":true,\"activationDate\":\"$D90\",$LOCALE}" | jq -r .clientId)"
ok "client $CLIENT_ID: $(call GET "/clients/$CLIENT_ID" | jq -r '"\(.displayName), status=\(.status.value), account=\(.accountNo)"')"

# ---------------------------------------------------------------------------
step "3. Savings: product -> account -> approve -> activate -> deposit -> withdraw"
SAVINGS_PRODUCT_ID="$(call POST /savingsproducts "{
  \"name\":\"CRDB Savings $RUN\",\"shortName\":\"S$SHORT\",\"description\":\"Demo savings on CockroachDB\",
  \"currencyCode\":\"USD\",\"digitsAfterDecimal\":2,\"inMultiplesOf\":0,
  \"nominalAnnualInterestRate\":4.5,\"interestCompoundingPeriodType\":1,\"interestPostingPeriodType\":4,
  \"interestCalculationType\":1,\"interestCalculationDaysInYearType\":365,
  \"accountingRule\":2,
  \"savingsReferenceAccountId\":$GL_CASH,\"overdraftPortfolioControlId\":$GL_LOANS,
  \"savingsControlAccountId\":$GL_SAVINGS,\"transfersInSuspenseAccountId\":$GL_SAVINGS_SUSPENSE,
  \"interestOnSavingsAccountId\":$GL_EXPENSE,\"writeOffAccountId\":$GL_EXPENSE,
  \"incomeFromFeeAccountId\":$GL_INCOME,\"incomeFromPenaltyAccountId\":$GL_INCOME,\"incomeFromInterestId\":$GL_INCOME,
  \"locale\":\"en\"}" | jq -r .resourceId)"
ok "savings product $SAVINGS_PRODUCT_ID (cash-based accounting)"

SAVINGS_ID="$(call POST /savingsaccounts "{\"clientId\":$CLIENT_ID,\"productId\":$SAVINGS_PRODUCT_ID,\"submittedOnDate\":\"$D90\",$LOCALE}" | jq -r .savingsId)"
call POST "/savingsaccounts/$SAVINGS_ID?command=approve"  "{\"approvedOnDate\":\"$D90\",$LOCALE}"  >/dev/null
call POST "/savingsaccounts/$SAVINGS_ID?command=activate" "{\"activatedOnDate\":\"$D90\",$LOCALE}" >/dev/null
ok "savings account $SAVINGS_ID approved and activated"

call POST "/savingsaccounts/$SAVINGS_ID/transactions?command=deposit"    "{\"transactionDate\":\"$D90\",\"transactionAmount\":5000,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
call POST "/savingsaccounts/$SAVINGS_ID/transactions?command=deposit"    "{\"transactionDate\":\"$D60\",\"transactionAmount\":1250.50,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
call POST "/savingsaccounts/$SAVINGS_ID/transactions?command=withdrawal" "{\"transactionDate\":\"$D30\",\"transactionAmount\":750.25,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
SAVINGS_BALANCE="$(call GET "/savingsaccounts/$SAVINGS_ID" | jq -r .summary.accountBalance)"
ok "deposited 5000.00 + 1250.50, withdrew 750.25 -> balance $SAVINGS_BALANCE (includes posted interest, if any)"

# ---------------------------------------------------------------------------
step "4. Loan: product -> application -> approve -> disburse -> repay"
LOAN_TERMS="\"principal\":10000,\"numberOfRepayments\":12,\"repaymentEvery\":1,\"repaymentFrequencyType\":2,
  \"interestRatePerPeriod\":1,\"amortizationType\":1,\"interestType\":0,\"interestCalculationPeriodType\":1,
  \"transactionProcessingStrategyCode\":\"mifos-standard-strategy\""
LOAN_PRODUCT_ID="$(call POST /loanproducts "{
  \"name\":\"CRDB Loan $RUN\",\"shortName\":\"L$SHORT\",\"description\":\"Demo loan on CockroachDB\",
  \"currencyCode\":\"USD\",\"digitsAfterDecimal\":2,\"inMultiplesOf\":0,
  $LOAN_TERMS,\"interestRateFrequencyType\":2,
  \"daysInYearType\":1,\"daysInMonthType\":1,\"isInterestRecalculationEnabled\":false,
  \"accountingRule\":2,
  \"fundSourceAccountId\":$GL_CASH,\"loanPortfolioAccountId\":$GL_LOANS,\"transfersInSuspenseAccountId\":$GL_LOAN_SUSPENSE,
  \"interestOnLoanAccountId\":$GL_INCOME,\"incomeFromFeeAccountId\":$GL_INCOME,\"incomeFromPenaltyAccountId\":$GL_INCOME,
  \"incomeFromRecoveryAccountId\":$GL_INCOME,\"writeOffAccountId\":$GL_EXPENSE,\"overpaymentLiabilityAccountId\":$GL_OVERPAY,
  $LOCALE}" | jq -r .resourceId)"
ok "loan product $LOAN_PRODUCT_ID (12 x monthly, 1% per month declining balance)"

LOAN_ID="$(call POST /loans "{
  \"clientId\":$CLIENT_ID,\"productId\":$LOAN_PRODUCT_ID,\"loanType\":\"individual\",
  $LOAN_TERMS,\"loanTermFrequency\":12,\"loanTermFrequencyType\":2,
  \"submittedOnDate\":\"$D90\",\"expectedDisbursementDate\":\"$D90\",$LOCALE}" | jq -r .loanId)"
call POST "/loans/$LOAN_ID?command=approve"  "{\"approvedOnDate\":\"$D90\",\"expectedDisbursementDate\":\"$D90\",\"approvedLoanAmount\":10000,$LOCALE}" >/dev/null
call POST "/loans/$LOAN_ID?command=disburse" "{\"actualDisbursementDate\":\"$D90\",\"transactionAmount\":10000,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
ok "loan $LOAN_ID approved and disbursed (10,000.00 USD, 90 days ago)"

INSTALLMENT="$(call GET "/loans/$LOAN_ID?associations=repaymentSchedule" | jq -r '[.repaymentSchedule.periods[] | select(.period == 1)][0].totalDueForPeriod')"
call POST "/loans/$LOAN_ID/transactions?command=repayment" "{\"transactionDate\":\"$D60\",\"transactionAmount\":$INSTALLMENT,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
call POST "/loans/$LOAN_ID/transactions?command=repayment" "{\"transactionDate\":\"$D30\",\"transactionAmount\":$INSTALLMENT,\"paymentTypeId\":$PAYMENT_TYPE_ID,$LOCALE}" >/dev/null
LOAN_OUTSTANDING="$(call GET "/loans/$LOAN_ID" | jq -r .summary.principalOutstanding)"
ok "two repayments of $INSTALLMENT posted -> $(call GET "/loans/$LOAN_ID" | jq -r '"status=\(.status.value), principal outstanding=\(.summary.principalOutstanding), interest paid=\(.summary.interestPaid)"')"

if [ -n "$SKIP_SQL" ]; then
  step "PASSED (API flow only, SQL checks skipped)"
  echo "   client=$CLIENT_ID savings=$SAVINGS_ID loan=$LOAN_ID (run $RUN)"
  exit 0
fi

# ---------------------------------------------------------------------------
step "5. The same facts, read straight from CockroachDB"
sql "
SELECT c.id AS client_id, c.display_name, c.external_id,
       sa.account_no AS savings_acct, sa.account_balance_derived AS savings_balance,
       l.account_no  AS loan_acct,    l.principal_outstanding_derived AS loan_outstanding
FROM m_client c
JOIN m_savings_account sa ON sa.client_id = c.id
JOIN m_loan l             ON l.client_id  = c.id
WHERE c.id = $CLIENT_ID;"

DB_SAVINGS="$(sqlv "SELECT account_balance_derived FROM m_savings_account WHERE id = $SAVINGS_ID")"
DB_LOAN="$(sqlv "SELECT principal_outstanding_derived FROM m_loan WHERE id = $LOAN_ID")"
same() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a + 0 == b + 0) }'; }
same "$DB_SAVINGS" "$SAVINGS_BALANCE"  && ok "savings balance matches API ($DB_SAVINGS)"   || fail "savings: API $SAVINGS_BALANCE vs DB $DB_SAVINGS"
same "$DB_LOAN" "$LOAN_OUTSTANDING"    && ok "loan outstanding matches API ($DB_LOAN)"     || fail "loan: API $LOAN_OUTSTANDING vs DB $DB_LOAN"

# ---------------------------------------------------------------------------
step "6. The books balance (debits = credits)"
sql "
SELECT g.gl_code, g.name,
       sum(CASE WHEN j.type_enum = 2 THEN j.amount ELSE 0 END) AS debits,
       sum(CASE WHEN j.type_enum = 1 THEN j.amount ELSE 0 END) AS credits
FROM acc_gl_journal_entry j JOIN acc_gl_account g ON g.id = j.account_id
WHERE g.gl_code LIKE 'CRDB-%'
GROUP BY g.gl_code, g.name ORDER BY g.gl_code;"
IMBALANCE="$(sqlv "SELECT COALESCE(sum(CASE WHEN type_enum = 2 THEN amount ELSE -amount END), 0) FROM acc_gl_journal_entry")"
ENTRIES="$(sqlv "SELECT count(*) FROM acc_gl_journal_entry")"
same "$IMBALANCE" 0 && ok "$ENTRIES journal entries, debits - credits = $IMBALANCE" || fail "ledger out of balance by $IMBALANCE"

step "PASSED"
echo "   client=$CLIENT_ID savings=$SAVINGS_ID loan=$LOAN_ID (run $RUN)"
