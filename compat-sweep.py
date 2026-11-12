#!/usr/bin/env python3
"""Compatibility sweep for Apache Fineract on CockroachDB.

Exercises a broad slice of Fineract through its REST API (read endpoints, every
stretchy report, every scheduler job, runtime DDL through data tables, batch
API, manual journal entries) and records what each call returned. Run it
against Fineract-on-CockroachDB and Fineract-on-PostgreSQL, then diff the two
result files: anything that differs is a database compatibility difference,
anything that fails on both is Fineract's own behaviour.

    ./compat-sweep.py run  --url https://localhost:8443/fineract-provider --out results-cockroachdb.json
    ./compat-sweep.py run  --url https://localhost:8444/fineract-provider --out results-postgres.json
    ./compat-sweep.py diff results-postgres.json results-cockroachdb.json

Run ./e2e-test.sh against the same Fineract first so there is a client, a loan
and a savings account to work with. Standard library only.
"""
import argparse
import base64
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))  # tenant timezone (Asia/Kolkata)
TODAY = datetime.now(IST)
FMT = {"locale": "en", "dateFormat": "dd MMMM yyyy"}


def d(days_ago=0):
    return (TODAY - timedelta(days=days_ago)).strftime("%d %B %Y")


class Fineract:
    def __init__(self, url, tenant, user, password):
        self.api = url.rstrip("/") + "/api/v1"
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {
            "Authorization": f"Basic {auth}",
            "Fineract-Platform-TenantId": tenant,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE  # the demo uses Fineract's self-signed certificate

    def call(self, method, path, body=None, timeout=120):
        """Returns (http_status, parsed_json_or_text, seconds)."""
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.api + path, data=data, method=method, headers=self.headers)
        start = time.time()
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:  # timeouts, connection resets
            return 0, f"{type(e).__name__}: {e}", time.time() - start
        took = time.time() - start
        text = raw.decode("utf-8", "replace")
        try:
            return status, json.loads(text), took
        except ValueError:
            return status, text, took


def error_text(payload):
    """One short line describing an error payload."""
    if isinstance(payload, dict):
        errs = payload.get("errors") or []
        msgs = [e.get("developerMessage") or e.get("defaultUserMessage") or "" for e in errs if isinstance(e, dict)]
        msg = "; ".join(m for m in msgs if m) or payload.get("developerMessage") or payload.get("message") or payload.get("error") or ""
        return " ".join(str(msg).split())[:300]
    return " ".join(str(payload).split())[:300]


class Sweep:
    def __init__(self, fineract):
        self.f = fineract
        self.results = []

    def record(self, group, name, status, payload, took, ok=None):
        ok = (200 <= status < 300) if ok is None else ok
        rec = {"group": group, "name": name, "ok": ok, "status": status, "seconds": round(took, 3)}
        if not ok:
            rec["detail"] = error_text(payload)
        self.results.append(rec)
        mark = "ok  " if ok else "FAIL"
        print(f"  {mark} [{group}] {name} -> {status}" + ("" if ok else f"  {rec['detail'][:140]}"), flush=True)
        return ok

    def step(self, group, name, method, path, body=None):
        status, payload, took = self.f.call(method, path, body)
        self.record(group, name, status, payload, took)
        return payload if 200 <= status < 300 else None

    # -- fixtures -----------------------------------------------------------
    def fixtures(self):
        _, clients, _ = self.f.call("GET", "/clients?limit=200&orderBy=id&sortOrder=DESC")
        client = next((c for c in clients.get("pageItems", []) if str(c.get("externalId", "")).startswith("crdb-demo-")), None)
        if not client:
            sys.exit("No demo client found. Run ./e2e-test.sh against this Fineract first.")
        _, accounts, _ = self.f.call("GET", f"/clients/{client['id']}/accounts")
        self.client_id = client["id"]
        self.loan_id = accounts["loanAccounts"][0]["id"]
        self.savings_id = accounts["savingsAccounts"][0]["id"]
        _, gls, _ = self.f.call("GET", "/glaccounts")
        self.gl = {g["glCode"]: g["id"] for g in gls}
        print(f"fixtures: client={self.client_id} loan={self.loan_id} savings={self.savings_id}")

    # -- read endpoints -----------------------------------------------------
    def reads(self):
        c, l, s = self.client_id, self.loan_id, self.savings_id
        paths = [
            "/offices", "/offices/1", "/staff", "/roles", "/users", "/permissions", "/codes", "/currencies", "/funds",
            "/charges", "/paymenttypes", "/holidays?officeId=1", "/workingdays", "/configurations", "/jobs", "/scheduler",
            "/reports", "/datatables", "/hooks", "/accountingrules", "/glclosures", "/financialactivityaccounts",
            "/provisioningcriteria", "/taxes/component", "/taxes/group", "/fixeddepositproducts", "/recurringdepositproducts",
            "/products/share", "/tellers", "/templates", "/notifications", "/businessdate", "/delinquency/buckets",
            "/delinquency/ranges", "/externalevents/configuration", "/loanproducts", "/savingsproducts", "/floatingrates",
            "/glaccounts", "/glaccounts?type=1", "/glaccounts?searchParam=Cash", "/glaccounts?fetchRunningBalance=true",
            "/clients?limit=5&orderBy=displayName&sortOrder=ASC", "/clients?displayName=Ada&limit=5", "/clients?officeId=1&paged=true&offset=0&limit=5",
            f"/clients/{c}", f"/clients/{c}/accounts", f"/clients/{c}/charges", f"/clients/{c}/transactions", f"/clients/{c}/identifiers",
            "/clients/template", f"/search?query=Ada&resource=clients", "/search?query=0000000&resource=loans,savings", "/search/template",
            "/loans?limit=5", "/loans?limit=5&orderBy=l.id&sortOrder=DESC", f"/loans/{l}", f"/loans/{l}?associations=all",
            f"/loans/{l}/transactions/template?command=repayment", f"/loans/{l}/charges", f"/loans/template?templateType=individual&clientId={c}",
            f"/loans/{l}/delinquencytags", "/savingsaccounts?limit=5", f"/savingsaccounts/{s}", f"/savingsaccounts/{s}?associations=all",
            f"/savingsaccounts/{s}/transactions/template", f"/savingsaccounts/template?clientId={c}",
            "/journalentries?limit=5&orderBy=id&sortOrder=DESC", f"/journalentries?loanId={l}&limit=5", f"/journalentries?savingsId={s}&limit=5",
            "/journalentries?runningBalance=true&limit=5", "/audits?limit=5", "/audits?paged=true&limit=5&orderBy=id&sortOrder=DESC",
            "/audits?actionName=CREATE&entityName=CLIENT&limit=5", "/makercheckers", "/accounttransfers?limit=5",
            "/standinginstructions?limit=5", "/groups?limit=5", "/centers?limit=5", "/smscampaigns", "/adhocquery", "/surveys",
            "/interestratecharts", "/officetransactions", "/entitytoentitymapping", "/fields", "/userdetails",
        ]
        ids = {f"/clients/{c}": "/clients/{client}", f"/loans/{l}": "/loans/{loan}", f"/savingsaccounts/{s}": "/savingsaccounts/{savings}",
               f"clientId={c}": "clientId={client}", f"loanId={l}": "loanId={loan}", f"savingsId={s}": "savingsId={savings}"}
        for p in paths:
            label = p
            for raw, placeholder in ids.items():
                label = label.replace(raw, placeholder)
            self.step("read", label, "GET", p)

    # stretchy_parameter.parameter_name -> the R_<variable> a report expects
    REPORT_PARAMS = {
        "SelectGLAccountNO": "GLAccountNO", "selectAccount": "accountNo", "asOnDate": "asOn", "selectCenterId": "centerId",
        "DefaultClient": "clientId", "currencyIdSelectAll": "currencyId", "cycleXSelect": "cycleX", "cycleYSelect": "cycleY",
        "endDateSelect": "endDate", "fromXSelect": "fromX", "fundIdSelectAll": "fundId", "DefaultGroup": "groupId",
        "DefaultLoan": "loanId", "loanOfficerIdSelectAll": "loanOfficerId", "loanProductIdSelectAll": "loanProductId",
        "loanPurposeIdSelectAll": "loanPurposeId", "SelectLoanType": "loanType", "obligDateTypeSelect": "obligDateType",
        "OfficeIdSelectOne": "officeId", "overdueXSelect": "overdueX", "overdueYSelect": "overdueY", "parTypeSelect": "parType",
        "DefaultSavings": "savingsId", "savingsProductIdSelectAll": "savingsProductId",
        "DefaultSavingsTransactionId": "savingsTransactionId", "startDateSelect": "startDate",
        "SavingsAccountSubStatus": "subStatus", "toYSelect": "toY", "transactionId": "transactionId",
    }

    def reports(self):
        year_ago, today = (TODAY - timedelta(days=365)).strftime("%Y-%m-%d"), TODAY.strftime("%Y-%m-%d")
        values = {
            "officeId": 1, "loanOfficerId": -1, "currencyId": -1, "fundId": -1, "loanProductId": -1, "loanPurposeId": -1,
            "loanType": -1, "parType": 1, "obligDateType": 1, "startDate": year_ago, "endDate": today, "asOn": today,
            "GLAccountNO": self.gl.get("CRDB-1000", 1), "accountNo": "000000001", "centerId": -1, "clientId": self.client_id,
            "groupId": -1, "loanId": self.loan_id, "savingsId": self.savings_id, "savingsProductId": -1,
            "savingsTransactionId": -1, "cycleX": 1, "cycleY": 2, "fromX": 1, "toY": 100, "overdueX": 1, "overdueY": 100,
            "subStatus": 100, "transactionId": 1,
        }
        _, reports, _ = self.f.call("GET", "/reports")
        for r in sorted(reports, key=lambda r: r["reportName"]):
            if r.get("reportType") == "Pentaho":
                continue  # needs the Pentaho plugin, not a database question
            query = {"genericResultSet": "false"}
            for rp in r.get("reportParameters") or []:
                var = rp.get("reportParameterName") or self.REPORT_PARAMS.get(rp.get("parameterName"))
                if var:
                    query[f"R_{var}"] = values.get(var, -1)
            name = r["reportName"]
            status, payload, took = self.f.call("GET", f"/runreports/{urllib.parse.quote(name, safe='')}?{urllib.parse.urlencode(query)}")
            self.record("report", f"{name} ({r.get('reportType')})", status, payload, took)

    # -- scheduler jobs -----------------------------------------------------
    def jobs(self, wait=120):
        skip = {"Increase Business Date by 1 day", "Increase COB Date by 1 day"}  # would shift the business date
        _, jobs, _ = self.f.call("GET", "/jobs")
        for job in sorted(jobs, key=lambda j: j["jobId"]):
            name, jid = job["displayName"], job["jobId"]
            if name in skip:
                continue
            _, before, _ = self.f.call("GET", f"/jobs/{jid}/runhistory?limit=1")
            n_before = before.get("totalFilteredRecords", 0) if isinstance(before, dict) else 0
            start = time.time()
            status, payload, _ = self.f.call("POST", f"/jobs/{jid}?command=executeJob", {})
            if not 200 <= status < 300:
                self.record("job", name, status, payload, time.time() - start)
                continue
            outcome = None
            while time.time() - start < wait:
                time.sleep(1.5)
                _, hist, _ = self.f.call("GET", f"/jobs/{jid}/runhistory?limit=50")
                items = hist.get("pageItems", []) if isinstance(hist, dict) else []
                if isinstance(hist, dict) and hist.get("totalFilteredRecords", 0) > n_before and items:
                    outcome = max(items, key=lambda i: i.get("version", 0))
                    break
            took = time.time() - start
            if outcome is None:
                self.record("job", name, 0, f"no run history after {wait}s", took, ok=False)
            else:
                ok = outcome.get("status") == "success"
                self.record("job", name, 200 if ok else 500, outcome.get("jobRunErrorMessage") or outcome.get("status"), took, ok=ok)

    # -- runtime DDL through data tables --------------------------------------
    def datatables(self):
        name = f"dt_crdb_demo_{int(time.time()) % 100000}"
        c = self.client_id
        self.step("ddl", "create data table (CREATE TABLE + FK + unique/indexed columns)", "POST", "/datatables", {
            "datatableName": name, "apptableName": "m_client", "entitySubType": "PERSON", "multiRow": True,
            "columns": [
                {"name": "note", "type": "String", "length": 50, "mandatory": False},
                {"name": "ref_code", "type": "String", "length": 20, "mandatory": False, "unique": True, "indexed": True},
                {"name": "score", "type": "Number", "mandatory": False},
                {"name": "amount", "type": "Decimal", "mandatory": False},
                {"name": "flag", "type": "Boolean", "mandatory": False},
                {"name": "seen_on", "type": "Date", "mandatory": False},
                {"name": "seen_at", "type": "DateTime", "mandatory": False},
                {"name": "body", "type": "Text", "mandatory": False},
            ]})
        self.step("ddl", "insert data table row", "POST", f"/datatables/{name}/{c}", {
            "note": "hello", "ref_code": "R-1", "score": 7, "amount": 12.5, "flag": True, "seen_on": d(1),
            "seen_at": d(1) + " 10:15", "dateTimeFormat": "dd MMMM yyyy HH:mm", **FMT})  # body stays empty so it can be dropped
        self.step("ddl", "alter data table: widen an indexed unique column (ALTER COLUMN TYPE)", "PUT", f"/datatables/{name}", {
            "apptableName": "m_client", "entitySubType": "PERSON", "changeColumns": [{"name": "ref_code", "newName": "ref_code", "length": 60}]})
        self.step("ddl", "alter data table: rename + widen, add and drop columns", "PUT", f"/datatables/{name}", {
            "apptableName": "m_client", "entitySubType": "PERSON",
            "changeColumns": [{"name": "note", "newName": "remark", "length": 120}],
            "addColumns": [{"name": "extra", "type": "String", "length": 20, "mandatory": False}],
            "dropColumns": [{"name": "body"}]})
        rows = self.step("ddl", "read data table rows", "GET", f"/datatables/{name}/{c}?genericResultSet=true")
        if rows is not None:
            cols = [h["columnName"] for h in rows.get("columnHeaders", [])]
            ok = "remark" in cols and "extra" in cols and "body" not in cols and len(rows.get("data", [])) == 1
            self.record("ddl", "data table shape after ALTERs is correct", 200 if ok else 500, f"columns={cols}", 0, ok=ok)
        self.step("ddl", "query data table (advanced query)", "POST", f"/datatables/{name}/query", {
            "request": {"baseQuery": {"columnFilters": [{"column": "ref_code", "filters": [{"operator": "EQ", "values": ["R-1"]}]}],
                                      "resultColumns": ["ref_code", "score"]}}, "page": 0, "size": 10})
        self.step("ddl", "delete data table rows", "DELETE", f"/datatables/{name}/{c}")
        self.step("ddl", "drop data table", "DELETE", f"/datatables/{name}")

    # -- more write paths ---------------------------------------------------
    def writes(self):
        c, l, s = self.client_id, self.loan_id, self.savings_id
        tag = int(time.time()) % 100000
        self.step("write", "update client", "PUT", f"/clients/{c}", {"mobileNo": f"555{tag:07d}"})
        self.step("write", "add client note", "POST", f"/clients/{c}/notes", {"note": "Verified on CockroachDB"})
        self.step("write", "create staff", "POST", "/staff", {"officeId": 1, "firstname": "Loan", "lastname": f"Officer{tag}", "isLoanOfficer": True, "joiningDate": d(100), **FMT})
        self.step("write", "create group", "POST", "/groups", {"officeId": 1, "name": f"CRDB Group {tag}", "active": True, "activationDate": d(30), "clientMembers": [c], **FMT})
        self.step("write", "create code + value", "POST", "/codes", {"name": f"CRDB_CODE_{tag}"})
        self.step("write", "create holiday", "POST", "/holidays", {"name": f"CRDB Day {tag}", "fromDate": d(-400), "toDate": d(-400), "repaymentsRescheduledTo": d(-401), "offices": [{"officeId": 1}], "reschedulingType": 2, **FMT})
        self.step("write", "manual journal entry (2 legs)", "POST", "/journalentries", {
            "officeId": 1, "transactionDate": d(1), "currencyCode": "USD", "comments": "sweep",
            "debits": [{"glAccountId": self.gl["CRDB-1000"], "amount": 100}],
            "credits": [{"glAccountId": self.gl["CRDB-4000"], "amount": 100}], **FMT})
        status, payload, took = self.f.call("POST", "/journalentries", {
            "officeId": 1, "transactionDate": d(1), "currencyCode": "USD",
            "debits": [{"glAccountId": self.gl["CRDB-1000"], "amount": 100}],
            "credits": [{"glAccountId": self.gl["CRDB-4000"], "amount": 99}], **FMT})
        self.record("write", "unbalanced journal entry is rejected", status, payload, took, ok=400 <= status < 500)

        _, pts, _ = self.f.call("GET", "/paymenttypes")
        pt = pts[0]["id"]
        # Batch API: two deposits in one enclosing database transaction...
        dep = lambda rid, amt: {"requestId": rid, "relativeUrl": f"savingsaccounts/{s}/transactions?command=deposit", "method": "POST",
                                "headers": [{"name": "Content-Type", "value": "application/json"}],
                                "body": json.dumps({"transactionDate": d(2), "transactionAmount": amt, "paymentTypeId": pt, **FMT})}
        status, payload, took = self.f.call("POST", "/batches?enclosingTransaction=true", [dep(1, 10), dep(2, 20)])
        ok = status == 200 and isinstance(payload, list) and all(p.get("statusCode") == 200 for p in payload)
        self.record("write", "batch API: 2 deposits in one transaction", status, payload, took, ok=ok)
        # ...and an all-or-nothing rollback: second request is invalid, so the first must not persist.
        _, before, _ = self.f.call("GET", f"/savingsaccounts/{s}")
        bad = dep(2, -5)
        status, payload, took = self.f.call("POST", "/batches?enclosingTransaction=true", [dep(1, 33), bad])
        _, after, _ = self.f.call("GET", f"/savingsaccounts/{s}")
        same = before["summary"]["accountBalance"] == after["summary"]["accountBalance"]
        self.record("write", "batch API: failed batch rolls back atomically", status, f"balance {before['summary']['accountBalance']} -> {after['summary']['accountBalance']}", took, ok=same)

        self.step("write", "loan charge definition", "POST", "/charges", {
            "name": f"CRDB Fee {tag}", "chargeAppliesTo": 1, "currencyCode": "USD", "amount": 25, "chargeTimeType": 2,
            "chargeCalculationType": 1, "chargePaymentMode": 0, "active": True, "locale": "en", "monthDayFormat": "dd MMM"})
        self.step("write", "loan repayment", "POST", f"/loans/{l}/transactions?command=repayment",
                  {"transactionDate": d(1), "transactionAmount": 100, "paymentTypeId": pt, **FMT})
        self.step("write", "savings interest posting", "POST", f"/savingsaccounts/{s}?command=postInterest", {})
        self.step("write", "savings interest calculation", "POST", f"/savingsaccounts/{s}?command=calculateInterest", {})

    def run(self, groups):
        self.fixtures()
        for g in groups:
            print(f"\n== {g}")
            getattr(self, g)()
        return self.results


def summarize(results):
    out = {}
    for r in results:
        g = out.setdefault(r["group"], [0, 0])
        g[0 if r["ok"] else 1] += 1
    return out


def cmd_run(args):
    f = Fineract(args.url, args.tenant, args.user, args.password)
    status, info, _ = f.call("GET", "/offices")
    if status != 200:
        sys.exit(f"Cannot reach Fineract at {args.url}: {status} {info}")
    results = Sweep(f).run(args.groups.split(","))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w") as fh:
        json.dump({"url": args.url, "ran_at": datetime.now(timezone.utc).isoformat(), "results": results}, fh, indent=1)
    print("\nsummary (ok / failed):")
    for g, (ok, bad) in summarize(results).items():
        print(f"  {g:8s} {ok:4d} / {bad}")
    print(f"written to {args.out}")


def cmd_diff(args):
    a = {(r["group"], r["name"]): r for r in json.load(open(args.baseline))["results"]}
    b = {(r["group"], r["name"]): r for r in json.load(open(args.candidate))["results"]}
    same_ok = same_fail = 0
    only_candidate_fails, only_baseline_fails, missing = [], [], []
    for key in sorted(set(a) | set(b)):
        ra, rb = a.get(key), b.get(key)
        if ra is None or rb is None:
            missing.append((key, "baseline" if ra is None else "candidate"))
        elif ra["ok"] and rb["ok"]:
            same_ok += 1
        elif not ra["ok"] and not rb["ok"]:
            same_fail += 1
        elif ra["ok"]:
            only_candidate_fails.append((key, rb))
        else:
            only_baseline_fails.append((key, ra))
    print(f"baseline : {args.baseline}\ncandidate: {args.candidate}\n")
    print(f"  pass on both ............ {same_ok}")
    print(f"  fail on both ............ {same_fail}   (Fineract behaviour, not the database)")
    print(f"  fail only on candidate .. {len(only_candidate_fails)}")
    print(f"  fail only on baseline ... {len(only_baseline_fails)}")
    for title, rows in (("FAIL ONLY ON CANDIDATE", only_candidate_fails), ("FAIL ONLY ON BASELINE", only_baseline_fails)):
        if rows:
            print(f"\n{title}")
            for (g, n), r in rows:
                print(f"  [{g}] {n} -> {r['status']}  {r.get('detail', '')[:220]}")
    if missing:
        print("\nNOT RUN ON BOTH")
        for (g, n), where in missing:
            print(f"  [{g}] {n} (missing in {where})")
    if args.verbose:
        print("\nFAIL ON BOTH")
        for key in sorted(a):
            if key in b and not a[key]["ok"] and not b[key]["ok"]:
                print(f"  [{key[0]}] {key[1]} -> {a[key]['status']}/{b[key]['status']}  {b[key].get('detail', '')[:160]}")
    sys.exit(1 if only_candidate_fails else 0)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--url", default="https://localhost:8443/fineract-provider")
    r.add_argument("--tenant", default="default")
    r.add_argument("--user", default="mifos")
    r.add_argument("--password", default="password")
    r.add_argument("--groups", default="reads,reports,datatables,writes,jobs")
    r.add_argument("--out", required=True)
    r.set_defaults(func=cmd_run)
    c = sub.add_parser("diff")
    c.add_argument("baseline")
    c.add_argument("candidate")
    c.add_argument("-v", "--verbose", action="store_true", help="also list checks that fail on both")
    c.set_defaults(func=cmd_diff)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
