#!/usr/bin/env python3
"""Run the SQL of every built-in Fineract report directly on CockroachDB and PostgreSQL.

Fineract's API hides the database error behind "data integrity issue", so this takes each report's
SQL from the API, fills in its parameters the way Fineract does, and runs it with each database's
own client. Reports that fail on one database only are printed grouped by error message.

Needs Fineract running on both databases (see README, "The tests") with ./e2e-test.sh run on each.

    tools/report-sql-check.py --crdb-container crdb-1
    tools/report-sql-check.py --crdb-container us-east-1a-n1 --out results/report-sql-results.json
"""
import argparse
import collections
import importlib.util
import json
import os
import pathlib
import re
import subprocess
from datetime import timedelta

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("sweep", ROOT / "compat-sweep.py")
sweep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sweep)


def run_sql(cmd, sql):
    """Returns None on success, otherwise the first line of the database's error."""
    p = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=120)
    out = p.stderr + p.stdout
    m = re.search(r"ERROR:\s*(.*)", out)
    if p.returncode == 0 and not m:
        return None
    return m.group(1).strip() if m else out.strip()[:200]


def check(url, cmd):
    f = sweep.Fineract(url, "default", "mifos", "password")
    s = sweep.Sweep(f)
    s.fixtures()
    year_ago = (sweep.TODAY - timedelta(days=365)).strftime("%Y-%m-%d")
    today = sweep.TODAY.strftime("%Y-%m-%d")
    values = {
        "officeId": 1, "loanOfficerId": -1, "currencyId": -1, "fundId": -1, "loanProductId": -1, "loanPurposeId": -1,
        "loanType": -1, "parType": 1, "obligDateType": 1, "startDate": year_ago, "endDate": today, "asOn": today,
        "GLAccountNO": s.gl.get("CRDB-1000", 1), "accountNo": "000000001", "centerId": -1, "clientId": s.client_id,
        "groupId": -1, "loanId": s.loan_id, "savingsId": s.savings_id, "savingsProductId": -1, "savingsTransactionId": -1,
        "cycleX": 1, "cycleY": 2, "fromX": 1, "toY": 100, "overdueX": 1, "overdueY": 100, "subStatus": 100, "transactionId": 1,
    }
    results = {}
    _, reports, _ = f.call("GET", "/reports")
    for r in reports:
        if r.get("reportType") == "Pentaho":
            continue
        _, r, _ = f.call("GET", f"/reports/{r['id']}")
        sql = r.get("reportSql")
        if not sql:
            continue
        sql = sql.replace("${currentUserHierarchy}", ".").replace("${currentUserId}", "1").replace("${isSelfServiceUser}", "0")
        for rp in r.get("reportParameters") or []:
            var = rp.get("reportParameterName") or sweep.Sweep.REPORT_PARAMS.get(rp.get("parameterName"))
            if var:
                sql = sql.replace("${%s}" % var, str(values.get(var, -1)))
        results[r["reportName"]] = run_sql(cmd, "select x.* from (" + sql + ") x;\n")
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--crdb-url", default="https://localhost:8443/fineract-provider")
    p.add_argument("--crdb-container", required=True, help="a CockroachDB node container, e.g. crdb-1")
    p.add_argument("--pg-url", default="https://localhost:8444/fineract-provider")
    p.add_argument("--pg-container", default="fineract-baseline-pg")
    p.add_argument("--tenant-db", default="fineract_default")
    p.add_argument("--out", default="")
    a = p.parse_args()

    crdb = check(a.crdb_url, ["docker", "exec", "-i", a.crdb_container, "cockroach", "sql", "--insecure", "-d", a.tenant_db])
    pg = check(a.pg_url, ["docker", "exec", "-i", a.pg_container, "psql", "-U", "root", "-d", a.tenant_db,
                          "-v", "ON_ERROR_STOP=1", "-q", "-o", "/dev/null"])
    res = {name: {"crdb": crdb.get(name), "pg": pg.get(name)} for name in sorted(set(crdb) | set(pg))}
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        with open(a.out, "w") as fh:
            json.dump(res, fh, indent=1)

    def norm(e):
        return re.sub(r'"[A-Za-z_0-9. ]+"', '"…"', re.sub(r"\s+", " ", e))[:170]

    groups = {
        "fail only on CockroachDB": ({n: v for n, v in res.items() if v["crdb"] and not v["pg"]}, "crdb"),
        "fail only on PostgreSQL": ({n: v for n, v in res.items() if v["pg"] and not v["crdb"]}, "pg"),
        "fail on both (PostgreSQL message)": ({n: v for n, v in res.items() if v["pg"] and v["crdb"]}, "pg"),
    }
    ok = sum(1 for v in res.values() if not v["crdb"] and not v["pg"])
    print(f"reports: {len(res)}   run on both: {ok}   " + "   ".join(f"{t}: {len(g)}" for t, (g, _) in groups.items()))
    for title, (group, key) in groups.items():
        by_error = collections.defaultdict(list)
        for name, v in group.items():
            by_error[norm(v[key])].append(name)
        if by_error:
            print(f"\n== {title}")
        for err, names in sorted(by_error.items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(names):3d}  {err}\n        {', '.join(names[:6])}{' …' if len(names) > 6 else ''}")


if __name__ == "__main__":
    main()
