#!/usr/bin/env python3
"""Deposit traffic for Apache Fineract, with an exact money check at the end.

Opens a set of savings accounts, then keeps posting small deposits from several
worker threads for a fixed time. Every deposit carries an Idempotency-Key, so a
request that fails ambiguously (timeout, connection reset, HTTP 5xx) is retried
with the same key and can never be applied twice. A deposit whose outcome stays
unknown is counted as such instead of being re-sent under a new key. When the
run ends the script reads every balance back and checks it against what was
acknowledged: each balance must equal the acknowledged deposits, plus at most
the deposits with unknown outcome.

Use it to watch what clients see while you break things underneath Fineract:

    ./load-test.py --accounts 20 --workers 8 --duration 120        # spread load
    ./load-test.py --accounts 1  --workers 8 --duration 60         # one hot account

Per-second output:  ok = acknowledged deposits, retry = extra attempts needed,
fail = deposits given up on (unknown outcome), p50/p99/max = latency of
acknowledged deposits.
Standard library only.
"""
import argparse
import base64
import http.client
import json
import os
import random
import ssl
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))  # tenant timezone (Asia/Kolkata)
TODAY = datetime.now(IST).strftime("%d %B %Y")
FMT = {"locale": "en", "dateFormat": "dd MMMM yyyy"}


class Client:
    """One keep-alive HTTPS connection to Fineract (one per thread)."""

    def __init__(self, url, tenant, user, password, timeout):
        u = urllib.parse.urlparse(url)
        self.host, self.port = u.hostname, u.port or 443
        self.base = u.path.rstrip("/") + "/api/v1"
        self.timeout = timeout
        auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}", "Fineract-Platform-TenantId": tenant,
                        "Content-Type": "application/json", "Accept": "application/json"}
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE  # the demo uses Fineract's self-signed certificate
        self.conn = None
        self.replayed = False

    def call(self, method, path, body=None, idempotency_key=None):
        """Returns (status, json). status 0 means the request never got an HTTP answer."""
        headers = dict(self.headers)
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        data = json.dumps(body) if body is not None else None
        self.replayed = False
        try:
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self.ctx)
            self.conn.request(method, self.base + path, body=data, headers=headers)
            resp = self.conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            self.replayed = resp.getheader("x-served-from-cache") == "true"   # Fineract replayed a stored result
            try:
                return resp.status, json.loads(raw) if raw else {}
            except ValueError:
                return resp.status, {"raw": raw[:300]}
        except Exception as e:  # timeout, reset, refused
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None
            return 0, {"error": f"{type(e).__name__}: {e}"}

    def must(self, method, path, body=None):
        status, payload = self.call(method, path, body)
        if not 200 <= status < 300:
            sys.exit(f"{method} {path} -> {status}: {json.dumps(payload)[:400]}")
        return payload


def setup(c, n_accounts):
    """Finds the demo savings product and payment type, opens n fresh accounts."""
    products = [p for p in c.must("GET", "/savingsproducts") if p["name"].startswith("CRDB Savings")]
    payment_types = [p for p in c.must("GET", "/paymenttypes") if p["name"] == "Bank Transfer"]
    if not products or not payment_types:
        sys.exit("Demo savings product not found. Run ./e2e-test.sh against this Fineract first.")
    product_id, payment_type_id = max(p["id"] for p in products), payment_types[0]["id"]
    run = datetime.now().strftime("%m%d%H%M%S")
    accounts = []
    for i in range(n_accounts):
        client_id = c.must("POST", "/clients", {"officeId": 1, "legalFormId": 1, "firstname": "Load", "lastname": f"Test-{run}-{i}",
                                                 "active": True, "activationDate": TODAY, **FMT})["clientId"]
        sid = c.must("POST", "/savingsaccounts", {"clientId": client_id, "productId": product_id, "submittedOnDate": TODAY, **FMT})["savingsId"]
        c.must("POST", f"/savingsaccounts/{sid}?command=approve", {"approvedOnDate": TODAY, **FMT})
        c.must("POST", f"/savingsaccounts/{sid}?command=activate", {"activatedOnDate": TODAY, **FMT})
        accounts.append(sid)
    return accounts, payment_type_id


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.acked = {}            # savings id -> number of acknowledged deposits
        self.unknown = {}          # savings id -> deposits whose outcome was never learned
        self.window = []           # (latency) of deposits acknowledged in the current second
        self.w_retry = self.w_fail = 0
        self.total_ok = self.total_retry = self.total_fail = self.total_rejected = 0
        self.latencies = []
        self.errors = {}           # short error text -> count

    def ack(self, sid, latency, retries):
        with self.lock:
            self.acked[sid] = self.acked.get(sid, 0) + 1
            self.window.append(latency)
            self.latencies.append(latency)
            self.total_ok += 1
            self.w_retry += retries
            self.total_retry += retries

    def give_up(self, sid, definite):
        with self.lock:
            self.w_fail += 1
            if definite:
                self.total_rejected += 1
            else:
                self.total_fail += 1
                self.unknown[sid] = self.unknown.get(sid, 0) + 1

    def error(self, text):
        with self.lock:
            self.errors[text] = self.errors.get(text, 0) + 1

    def tick(self):
        with self.lock:
            w, r, f = self.window, self.w_retry, self.w_fail
            self.window, self.w_retry, self.w_fail = [], 0, 0
        return w, r, f


def pct(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p))]


def short(status, payload):
    if status == 0:
        return payload.get("error", "no response").split(":")[0]
    msg = ""
    if isinstance(payload, dict):
        errs = payload.get("errors") or []
        msg = (errs[0].get("developerMessage") if errs and isinstance(errs[0], dict) else None) or payload.get("developerMessage") or payload.get("error") or ""
    return f"HTTP {status} {' '.join(str(msg).split())[:90]}".strip()


def worker(args, accounts, payment_type_id, stats, stop_at):
    c = Client(args.url, args.tenant, args.user, args.password, args.timeout)
    rnd = random.Random()
    while time.time() < stop_at:
        sid = rnd.choice(accounts)
        key = str(uuid.uuid4())
        body = {"transactionDate": TODAY, "transactionAmount": args.amount, "paymentTypeId": payment_type_id, **FMT}
        started, retries, done = time.time(), 0, False
        while not done:
            status, payload = c.call("POST", f"/savingsaccounts/{sid}/transactions?command=deposit", body, idempotency_key=key)
            if 200 <= status < 300:
                stats.ack(sid, time.time() - started, retries)
                done = True
            elif status in (400, 401, 403, 404):          # definite rejection: not applied, retrying cannot help
                stats.error(short(status, payload))
                stats.give_up(sid, definite=True)
                done = True
            else:
                stats.error(short(status, payload))
                retries += 1
                rolled_back = status == 409                      # Fineract lost a write conflict and rolled back
                stored_failure = c.replayed and status >= 500    # Fineract is replaying a failure it recorded earlier
                if stored_failure:
                    # The first attempt failed in a way Fineract could not classify (for example the database
                    # connection died during COMMIT). The deposit may or may not be in the ledger, and this key will
                    # only ever replay the failure. Sending it again under a new key could post it twice, so stop
                    # and leave it for reconciliation.
                    stats.give_up(sid, definite=False)
                    done = True
                elif retries > args.retries or time.time() >= stop_at + args.grace:
                    stats.give_up(sid, definite=rolled_back)
                    done = True
                else:
                    if rolled_back:
                        key = str(uuid.uuid4())                  # nothing was applied; the old key would replay the 409
                    # everything else (no response, 425 still processing, 429, 5xx): same key, cannot double-post
                    time.sleep(min(2.0, 0.05 * (2 ** min(retries, 5))) * (0.5 + rnd.random()))
        if args.think:
            time.sleep(args.think)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="https://localhost:8443/fineract-provider")
    p.add_argument("--tenant", default="default")
    p.add_argument("--user", default="mifos")
    p.add_argument("--password", default="password")
    p.add_argument("--accounts", type=int, default=20, help="savings accounts to open and deposit into")
    p.add_argument("--workers", type=int, default=8, help="concurrent client threads")
    p.add_argument("--duration", type=int, default=60, help="seconds of traffic")
    p.add_argument("--amount", type=float, default=1.0, help="amount of each deposit")
    p.add_argument("--retries", type=int, default=12, help="max retries per deposit (same Idempotency-Key)")
    p.add_argument("--timeout", type=float, default=15.0, help="per-request timeout in seconds")
    p.add_argument("--grace", type=float, default=30.0, help="seconds after the run to keep retrying in-flight deposits")
    p.add_argument("--think", type=float, default=0.0, help="pause between deposits per worker, seconds")
    p.add_argument("--event", action="append", default=[], metavar="SEC:LABEL:COMMAND",
                   help="run a shell command SEC seconds into the traffic (repeatable), e.g. 30:'kill node':'docker kill crdb-n2'")
    p.add_argument("--sql-container", default="", help="CockroachDB container name; enables the ledger check via `cockroach sql`")
    p.add_argument("--tenant-db", default="fineract_default")
    p.add_argument("--out", default="", help="write the per-second timeline and summary to this JSON file")
    args = p.parse_args()

    c = Client(args.url, args.tenant, args.user, args.password, args.timeout)
    print(f"opening {args.accounts} savings account(s)...", flush=True)
    accounts, payment_type_id = setup(c, args.accounts)
    before = {sid: c.must("GET", f"/savingsaccounts/{sid}")["summary"].get("accountBalance", 0) for sid in accounts}

    stats = Stats()
    started = time.time()
    stop_at = started + args.duration
    threads = [threading.Thread(target=worker, args=(args, accounts, payment_type_id, stats, stop_at), daemon=True) for _ in range(args.workers)]
    for t in threads:
        t.start()
    events = []

    def fire(after, label, command):
        time.sleep(max(0.0, started + after - time.time()))
        events.append({"sec": round(time.time() - started, 1), "label": label})
        print(f"{datetime.now().strftime('%H:%M:%S'):>8} {int(time.time() - started):>4} >>> {label}", flush=True)
        out = subprocess.run(command, shell=True, capture_output=True, text=True)
        tail = (out.stdout + out.stderr).strip().splitlines()
        if tail:
            print(f"{'':>13} >>> {tail[-1][:160]}", flush=True)

    for spec in args.event:
        after, label, command = spec.split(":", 2)
        threading.Thread(target=fire, args=(float(after), label, command), daemon=True).start()
    print(f"{args.workers} workers depositing {args.amount:g} into {args.accounts} account(s) for {args.duration}s\n")
    print(f"{'time':>8} {'sec':>4} {'ok':>5} {'retry':>5} {'fail':>4} {'p50 ms':>7} {'p99 ms':>7} {'max ms':>7}")
    timeline = []
    while any(t.is_alive() for t in threads):
        time.sleep(1.0)
        w, r, f = stats.tick()
        sec = int(time.time() - started)
        row = {"sec": sec, "clock": datetime.now().strftime("%H:%M:%S"), "ok": len(w), "retry": r, "fail": f,
               "p50_ms": round(pct(w, 0.5) * 1000), "p99_ms": round(pct(w, 0.99) * 1000), "max_ms": round(max(w) * 1000) if w else 0}
        timeline.append(row)
        flag = "  <-- no deposits acknowledged" if not w and sec <= args.duration else ""
        print(f"{row['clock']:>8} {sec:>4} {row['ok']:>5} {r:>5} {f:>4} {row['p50_ms']:>7} {row['p99_ms']:>7} {row['max_ms']:>7}{flag}", flush=True)

    # ---- verification -------------------------------------------------------
    print("\nchecking balances...")
    mismatches, total_expected, total_actual = [], 0.0, 0.0
    for sid in accounts:
        status, payload = 0, {}
        for _ in range(20):                                    # the cluster may still be recovering
            status, payload = c.call("GET", f"/savingsaccounts/{sid}")
            if status == 200:
                break
            time.sleep(1.5)
        if status != 200:
            sys.exit(f"could not read savings account {sid}: {status}")
        actual = float(payload["summary"].get("accountBalance", 0))
        low = float(before[sid]) + stats.acked.get(sid, 0) * args.amount
        high = low + stats.unknown.get(sid, 0) * args.amount
        total_expected += low
        total_actual += actual
        if not (low - 1e-6 <= actual <= high + 1e-6):
            mismatches.append((sid, low, high, actual))

    lat = stats.latencies
    summary = {
        "acknowledged": stats.total_ok, "retries": stats.total_retry, "rejected": stats.total_rejected,
        "unknown_outcome": stats.total_fail, "seconds": args.duration, "throughput_per_s": round(stats.total_ok / max(1, args.duration), 1),
        "p50_ms": round(pct(lat, 0.5) * 1000), "p95_ms": round(pct(lat, 0.95) * 1000), "p99_ms": round(pct(lat, 0.99) * 1000),
        "max_ms": round(max(lat) * 1000) if lat else 0, "mean_ms": round(statistics.mean(lat) * 1000) if lat else 0,
        "seconds_without_ack": sum(1 for r in timeline if r["ok"] == 0 and r["sec"] <= args.duration),
        "errors": stats.errors, "balance_mismatches": len(mismatches),
    }
    print(f"\ndeposits acknowledged ... {summary['acknowledged']}  ({summary['throughput_per_s']}/s)")
    print(f"extra attempts .......... {summary['retries']}")
    print(f"rejected (4xx) .......... {summary['rejected']}")
    print(f"unknown outcome ......... {summary['unknown_outcome']}")
    print(f"latency ................. p50 {summary['p50_ms']} ms, p95 {summary['p95_ms']} ms, p99 {summary['p99_ms']} ms, max {summary['max_ms']} ms")
    print(f"seconds with no ack ..... {summary['seconds_without_ack']}")
    if stats.errors:
        print("errors seen by the client:")
        for text, n in sorted(stats.errors.items(), key=lambda kv: -kv[1]):
            print(f"  {n:6d}  {text}")
    ok = not mismatches
    exact = "exactly " if stats.total_fail == 0 else "within the unknown-outcome range of "
    print(f"\nbalances: {len(accounts) - len(mismatches)}/{len(accounts)} accounts match {exact}what was acknowledged "
          f"(expected {total_expected:.2f}, found {total_actual:.2f})")
    for sid, low, high, actual in mismatches[:10]:
        print(f"  MISMATCH savings {sid}: expected {low:.2f}..{high:.2f}, found {actual:.2f}")

    if args.sql_container:
        q = "SELECT COALESCE(sum(CASE WHEN type_enum = 2 THEN amount ELSE -amount END), 0), count(*) FROM acc_gl_journal_entry"
        out = subprocess.run(["docker", "exec", args.sql_container, "cockroach", "sql", "--insecure", "-d", args.tenant_db, "--format=csv", "-e", q],
                             capture_output=True, text=True)
        try:
            diff, entries = out.stdout.strip().splitlines()[-1].split(",")
            summary["ledger_imbalance"], summary["journal_entries"] = float(diff), int(entries)
            print(f"ledger: {entries} journal entries, debits - credits = {float(diff):.2f}")
            ok = ok and abs(float(diff)) < 1e-6
        except Exception:
            print(f"ledger check failed: {out.stderr.strip() or out.stdout.strip()}")
            ok = False

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as fh:
            json.dump({"args": vars(args), "summary": summary, "events": events, "timeline": timeline}, fh, indent=1)
    print("\nPASSED" if ok else "\nFAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
