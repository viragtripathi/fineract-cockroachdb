# 🚀 Apache Fineract on CockroachDB, No Workarounds This Time: Architecture, Tests and a Region Failure

*The official Fineract 1.16.1 release on CockroachDB v26.4: how it is wired, what I tested, and what happened when I took a region away.*

![Core banking on distributed SQL: Apache Fineract 1.16.1 on CockroachDB v26.4](images/cover.png)

In June 2025 I wrote about [running Apache Fineract on CockroachDB with Docker](https://medium.com/@virag.tripathi/how-to-run-apache-fineract-with-cockroachdb-using-docker-a-modern-core-banking-stack-d246760afe0e). It worked, but it needed two workarounds: a patched Fineract image with one Liquibase changelog commented out, and a script that fixed the tenant connection after startup.

Both are gone.

CockroachDB v26.4 can change the type of an indexed column as an online schema change, and that was the one thing Fineract's schema migration was waiting for. So this time I took the official Fineract 1.16.1 release, changed nothing in it, and asked more of it than "does it start?".

Does a core banking system keep its books straight on a distributed database while nodes, and then a whole region, go away?

Below is how it is wired, what I tested, what did not work, and what I ended up sending upstream to Apache Fineract.

## 🌐 Why CockroachDB for Core Banking

[Apache Fineract](https://fineract.apache.org/) is the open-source core banking platform behind Mifos: clients, savings, loans and a double-entry general ledger behind a REST API. It runs on MariaDB, MySQL or PostgreSQL, which means one primary database server plus whatever replication and failover you build around it.

CockroachDB takes that part over:

- **PostgreSQL wire protocol** — Fineract connects with the standard PostgreSQL JDBC driver, with no CockroachDB-specific code
- **Replication built in** — a write goes to a majority of replicas before it is acknowledged
- **SERIALIZABLE by default** — the strictest isolation level, on every transaction
- **Multi-region in SQL** — where the data lives and which failure it survives are `ALTER DATABASE` statements
- **Online schema changes** — column types, indexes and constraints change while the database keeps serving requests

## 🔓 What Changed in v26.4

Fineract builds its schema with Liquibase. One of its changelogs changes the type of date columns, and some of those columns are part of an index. Reduced to three statements:

```sql
CREATE TABLE t (id INT8 PRIMARY KEY, dt DATE);
CREATE INDEX ON t (dt);
ALTER TABLE t ALTER COLUMN dt TYPE TIMESTAMP;
```

On v25.4 the last line fails with `ALTER COLUMN TYPE requiring rewrite of on-disk data is currently not supported for columns that are part of an index` ([cockroachdb/cockroach#47636](https://github.com/cockroachdb/cockroach/issues/47636)). On v26.4 it runs as an online schema change.

To be sure the version makes the difference, I ran the same Fineract 1.16.1 against v25.4.13. It stops partway through the migration at `0023_use_the_proper_date_or_datetime_type.xml`, the changelog my 2025 image had commented out.

What that removes from the demo:

- **No patched image** — the official Fineract 1.16.1 release runs as is
- **No commented-out changelog** — `0023_use_the_proper_date_or_datetime_type.xml` applies on its own
- **No post-start script** — the tenant connection comes from environment variables

## 🏗️ The Architecture

![Standalone demo: client, Apache Fineract, HAProxy and a three-node CockroachDB cluster](images/architecture-standalone.gif)

*A write goes from the client through Fineract and HAProxy to one node, and commits when a majority of the three replicas has it.*

The standalone mode is three pieces on one Docker network, and a PostgreSQL baseline that I start next to it when I want to compare:

- **Apache Fineract 1.16.1** — one instance that serves the REST API over HTTPS on port 8443
- **HAProxy** — the one address Fineract's JDBC URL points to
- **CockroachDB v26.4.3** — three nodes; every range has three replicas, and a write needs two of them
- **PostgreSQL baseline** — the same Fineract image on PostgreSQL 17

**The Fineract image.** Apache publishes release images on Docker Hub only up to 1.12.1; newer releases ship as a signed binary archive. The demo's Dockerfile downloads `apache-fineract-bin-1.16.1.tar.gz` from Apache, checks its SHA-512 and runs the `fineract-provider` jar from it on the Java runtime that Fineract's own image build uses. Nothing is compiled and nothing is patched.

**Configuration.** Fineract is configured only through environment variables. These are the ones that matter for CockroachDB:

```yaml
environment:
  FINERACT_HIKARI_DRIVER_SOURCE_CLASS_NAME: org.postgresql.Driver
  FINERACT_HIKARI_JDBC_URL: jdbc:postgresql://crdb-lb:26257/fineract_tenants?sslmode=disable&connectTimeout=3&tcpKeepAlive=true&ApplicationName=fineract
  FINERACT_HIKARI_USERNAME: root
  FINERACT_DEFAULT_TENANTDB_HOSTNAME: crdb-lb
  FINERACT_DEFAULT_TENANTDB_PORT: "26257"
  FINERACT_DEFAULT_TENANTDB_NAME: fineract_default
  FINERACT_COMMAND_PROCESSING_RETRY_MAX_ATTEMPTS: "8"
  FINERACT_COMMAND_PROCESSING_RETRY_WAIT_DURATION: 50ms
```

**Two databases.** `fineract_tenants` is the tenant registry: which tenants exist and how to reach their data. `fineract_default` holds the data of the tenant `default`. On the first start Fineract applies its whole schema to both: 2,086 Liquibase changesets, at least 23 of them column type changes, with no errors. The tenant database ends up with 280 tables, 253 sequences, 1,092 indexes and 568 foreign keys.

**The load balancer.** HAProxy checks each node through CockroachDB's own readiness endpoint, `/health?ready=1`. A node that is draining for maintenance reports "not ready", so it stops getting new connections before it goes down.

## 🐳 Try the Demo

You need Docker or Podman with Compose v2, `curl`, `jq` and Python 3.

```bash
git clone https://github.com/viragtripathi/fineract-cockroachdb.git
cd fineract-cockroachdb
./run-demo.sh
./e2e-test.sh
```

The first run downloads the Fineract release archive and builds the image. The first start then applies the whole schema, so give it a while. The script prints how many changesets are done.

What you get:

- **Fineract API** — `https://localhost:8443/fineract-provider/api/v1` (user `mifos`, password `password`, header `Fineract-Platform-TenantId: default`)
- **Swagger UI** — `https://localhost:8443/fineract-provider/swagger-ui/index.html`
- **CockroachDB console** — `http://localhost:8081`
- **SQL shell** — `docker exec -it crdb-1 cockroach sql --insecure`

Details and instructions:
👉 GitHub: [viragtripathi/fineract-cockroachdb](https://github.com/viragtripathi/fineract-cockroachdb)

## ✅ Sample API Calls

### Authenticate

```bash
curl -k -X POST https://localhost:8443/fineract-provider/api/v1/authentication \
  -H "Content-Type: application/json" \
  -H "Fineract-Platform-TenantId: default" \
  -d '{
    "username": "mifos",
    "password": "password"
  }'
```

### Create a Client

```bash
TODAY="$(date '+%d %B %Y')"
curl -k -X POST https://localhost:8443/fineract-provider/api/v1/clients \
  -H "Content-Type: application/json" \
  -H "Fineract-Platform-TenantId: default" \
  -H "Authorization: Basic bWlmb3M6cGFzc3dvcmQ=" \
  -d "{
    \"officeId\": 1,
    \"firstname\": \"Grace\",
    \"lastname\": \"Hopper\",
    \"legalFormId\": 1,
    \"active\": true,
    \"activationDate\": \"$TODAY\",
    \"dateFormat\": \"dd MMMM yyyy\",
    \"locale\": \"en\"
  }"
```

### Deposit With an Idempotency Key

`e2e-test.sh` leaves a savings account with id 1. This deposit carries an `Idempotency-Key`:

```bash
TODAY="$(date '+%d %B %Y')"
curl -k -i -X POST "https://localhost:8443/fineract-provider/api/v1/savingsaccounts/1/transactions?command=deposit" \
  -H "Content-Type: application/json" \
  -H "Fineract-Platform-TenantId: default" \
  -H "Authorization: Basic bWlmb3M6cGFzc3dvcmQ=" \
  -H "Idempotency-Key: deposit-0001" \
  -d "{
    \"transactionDate\": \"$TODAY\",
    \"transactionAmount\": 250,
    \"paymentTypeId\": 1,
    \"dateFormat\": \"dd MMMM yyyy\",
    \"locale\": \"en\"
  }"
```

Send it a second time with the same key. Fineract answers with the stored result of the first call and adds the header `x-served-from-cache: true`, and the balance moves once. A client can therefore retry after a timeout without posting the money twice, and the failure tests further down depend on that.

## 📒 One Customer, End to End

`e2e-test.sh` uses only the REST API: a chart of accounts, a client, a savings account with two deposits and a withdrawal, and a 12-month loan that is approved, disbursed and repaid twice. Then it reads the same balances straight from CockroachDB and checks that the debits of every journal entry equal its credits. The end of its output:

```
== 5. The same facts, read straight from CockroachDB
   ok  savings balance matches API (5500.250000)
   ok  loan outstanding matches API (8415.140000)

== 6. The books balance (debits = credits)
   gl_code  |          name           |    debits    |   credits
------------+-------------------------+--------------+---------------
  CRDB-1000 | Cash and Bank           |  8027.480000 | 10750.250000
  CRDB-1100 | Loan Portfolio          | 10000.000000 |  1584.860000
  CRDB-2000 | Savings Deposits        |   750.250000 |  6250.500000
  CRDB-4000 | Interest and Fee Income |            0 |   192.120000
(4 rows)
   ok  14 journal entries, debits - credits = 0.000000

== PASSED
```

The same script against the same Fineract image on PostgreSQL gives the same figures.

## 🧪 236 Operations, Compared With PostgreSQL

One customer does not say much about compatibility. So I ran the same Fineract image on PostgreSQL next to it and sent both the same 236 API operations: read endpoints, every built-in report, every scheduler job, the batch API, journal entries, and data tables that add, widen, rename and drop columns at runtime.

- **171** — pass on both
- **49** — fail on both, so not a database difference
- **16** — fail only on CockroachDB: 14 reports and 2 scheduler jobs that are inactive by default
- **0** — fail only on PostgreSQL

Everything on the transaction path behaves the same: clients, savings, loans, accounting, and the batch API including its atomic rollback.

The 16 come down to four pieces of SQL that CockroachDB v26.4 does not accept yet. Running the SQL of all 87 built-in reports directly shows 17 reports that use one of them:

- **`date - timestamp`** — 11 reports; casting the date (`d::timestamp - ts`) works on both databases ([#88570](https://github.com/cockroachdb/cockroach/issues/88570))
- **`string_agg(DISTINCT x, ', ' ORDER BY x)`** — 4 reports and both jobs; the `DISTINCT` is not needed there ([#43237](https://github.com/cockroachdb/cockroach/issues/43237))
- **`age(date, date)`** — 1 report; `age(a::timestamptz, b::timestamptz)` works on both ([#176122](https://github.com/cockroachdb/cockroach/issues/176122))
- **`date($1)` with an untyped parameter** — 1 report; `date($1::text)` works on both ([#41558](https://github.com/cockroachdb/cockroach/issues/41558))

## 🔁 When Two Requests Touch the Same Account

CockroachDB runs every transaction at SERIALIZABLE. Fineract asks for REPEATABLE READ, and CockroachDB upgrades that to SERIALIZABLE. When two requests change the same account at the same moment, one of them gets SQLSTATE 40001, `restart transaction`.

Fineract already handles that:

- **Spring maps it** — 40001 becomes a `ConcurrencyFailureException`
- **Fineract retries** — its command retry runs the whole command again
- **The client can retry too** — when the retries are used up the request comes back as HTTP 409, which means it was rolled back and is safe to send again

PostgreSQL produces the same error under the same load, so none of this is new to Fineract. All the demo does is tune the retry (more attempts, a shorter wait) through the two `FINERACT_COMMAND_PROCESSING_RETRY_*` variables shown above.

`load-test.py` checks it with money. Eight threads open savings accounts and post deposits, each with its own `Idempotency-Key`. At the end it compares every balance with what Fineract acknowledged and checks the ledger. In every run each acknowledged deposit was in its account and the ledger balanced.

## 🌍 The Multi-Region Architecture

![Multi-region mode: Fineract and a region-aware HAProxy in front of six nodes in three regions](images/architecture-multi-region.png)

*Fineract's connections go to the primary region. The secondary region is the backup, and the third region keeps a majority alive when either of the others is lost.*

For the multi-region mode I pointed the same Fineract at a six-node cluster in three regions, `us-east-1`, `us-west-2` and `eu-west-1`, with realistic network latency between them. The cluster comes from my [cockroach-chaos-demo](https://github.com/viragtripathi/cockroach-chaos-demo), which can also crash a node or a region on request.

Turning Fineract's databases into multi-region databases is SQL, run while Fineract is serving requests:

```sql
ALTER DATABASE fineract_default SET PRIMARY REGION "us-east-1";
ALTER DATABASE fineract_default ADD REGION "us-west-2";
ALTER DATABASE fineract_default ADD REGION "eu-west-1";
ALTER DATABASE fineract_default SET SECONDARY REGION "us-west-2";
ALTER DATABASE fineract_default SURVIVE REGION FAILURE;
```

The same five statements go to `fineract_tenants`. Fineract does not restart and nothing in the application changes.

How this mode is set up, and why:

- **Fineract connects to the region that holds the leases** — Fineract issues many small SQL statements for each API call, so its connections belong next to its data. HAProxy sends every connection to the primary region and keeps the secondary region as a backup
- **Connections have a maximum lifetime** — otherwise the pool would stay on the backup region long after the primary region is back. HikariCP retires a connection only when it is idle, never in the middle of a transaction
- **Failback is one deliberate step** — after a lost region returns, `./failback.sh us-east-1` waits for its nodes and moves the leases of Fineract's databases home, so data and connections are in the same region again

The region-aware part of the HAProxy configuration, shortened:

```
listen cockroachdb
  bind *:26257
  option httpchk GET /health?ready=1
  option allbackups
  default-server check port 8080 fall 2 rise 3 on-marked-down shutdown-sessions
  server us-east-1a-n1 us-east-1a-n1:26257
  server us-east-1b-n2 us-east-1b-n2:26257
  server us-west-2a-n1 us-west-2a-n1:26257 backup
  server us-west-2b-n2 us-west-2b-n2:26257 backup
```

## 💥 Breaking It on Purpose

![Region failure and failback: the leases and Fineract's connections move to the secondary region and back](images/region-failover.gif)

*The primary region goes away, the leases and the connections move to the secondary region, and failback brings both home.*

I ran three experiments, each with deposits flowing from eight workers into 20 accounts:

- **One node of three killed** — deposits kept flowing, with at most a short pause
- **The node Fineract was using crashed** — a short pause, then deposits continued on the remaining nodes
- **The whole primary region lost** — a short pause, then deposits continued from the secondary region

I changed no configuration during any of them. CockroachDB moved the leases to surviving replicas, HAProxy's health checks took the dead nodes out, and Fineract's pool opened new connections.

Then the money check. In every run:

- **Every acknowledged deposit was there** — each balance was consistent with what Fineract had acknowledged
- **The ledger balanced** — debits equalled credits across all journal entries

One thing did not come out clean. Between one and four deposits per run were in flight at the instant of the failure and ended with an outcome the client could not determine. The cause is in Fineract's command handling, on any database: when a connection dies during `COMMIT`, the transaction can be committed while Fineract records the command as failed. I reproduced it on PostgreSQL by dropping the acknowledgement of a single `COMMIT` and reported it as [FINERACT-3230](https://issues.apache.org/jira/browse/FINERACT-3230). It is fixed for the next Fineract release.

## 🤝 What Went Upstream

Testing like this turned up problems in Fineract itself, most of them on any database. I did not want to hide them behind workarounds in a demo, so I reported them in Apache's JIRA and sent pull requests where I could.

Fixed for the next release:

- **[FINERACT-3230](https://issues.apache.org/jira/browse/FINERACT-3230)** — a commit whose acknowledgement was lost was recorded as failed
- **[FINERACT-3234](https://issues.apache.org/jira/browse/FINERACT-3234)** — 27 Liquibase preconditions did not name their table, so each one read the metadata of every table; fixed by my pull requests [#7029](https://github.com/apache/fineract/pull/7029) and [#7051](https://github.com/apache/fineract/pull/7051)
- **[FINERACT-3235](https://issues.apache.org/jira/browse/FINERACT-3235)** — tenant connection pools had no maximum lifetime setting
- **[FINERACT-3232](https://issues.apache.org/jira/browse/FINERACT-3232) and [FINERACT-3233](https://issues.apache.org/jira/browse/FINERACT-3233)** — two endpoints that returned HTTP 500 on PostgreSQL as well

Open, with my pull requests in review:

- **[FINERACT-3231](https://issues.apache.org/jira/browse/FINERACT-3231)** — a command can stay "under processing" forever after a lost acknowledgement ([#7411](https://github.com/apache/fineract/pull/7411))
- **[FINERACT-3600](https://issues.apache.org/jira/browse/FINERACT-3600)** — a migration step added after 1.16.1 uses a PL/pgSQL block that CockroachDB does not accept; the pull request adds a CockroachDB variant ([#7405](https://github.com/apache/fineract/pull/7405))
- **[FINERACT-3609](https://issues.apache.org/jira/browse/FINERACT-3609)** — the remaining CockroachDB differences: the `DISTINCT` that is not needed, two column defaults, and the `jsonb` type name in data tables ([#7429](https://github.com/apache/fineract/pull/7429))

With the two CockroachDB changes applied to Fineract's development branch, I ran Fineract's own integration test suite against CockroachDB: 3,646 tests passed, 12 were skipped and 7 failed. Six of the seven are report tests that hit the SQL differences listed above. The seventh depends on test order and fails on PostgreSQL too.

Fineract's cucumber end-to-end suite passed as well: all 20 shards, 5,133 scenarios, with no failed scenario. Fourteen of the shards ran on v26.4.3 and the other six on v26.4.2.

## ⚙️ Good to Know

- **CockroachDB version** — use v26.4.3 or a later patch release. It fixes how a sequence is looked up by name, which Fineract's batch jobs do on every `nextval` call ([cockroachdb/cockroach#176213](https://github.com/cockroachdb/cockroach/issues/176213))
- **Fineract version** — stay on 1.16.1 for now. The next release needs FINERACT-3600 before it starts on CockroachDB
- **Reports** — 17 of the 87 built-in reports need the one-line rewrites listed above
- **Skipped statements** — Liquibase identifies CockroachDB as `cockroachdb`, so the six statements that Fineract marks `dbms="postgresql"` do not run. Two columns of the working capital loan tables end up without their default; FINERACT-3609 covers it
- **Interrupted first start** — a half-applied changeset cannot be continued, so start over with empty databases: `./cleanup-demo.sh --delete-data`, then `./run-demo.sh`
- **Security** — the demo cluster runs in insecure mode and Fineract uses its default credentials. It is a demo
- **What ran on which version** — the migration, the end-to-end test, the comparison with PostgreSQL and the node failure ran on v26.4.3. The multi-region mode last ran on v26.4.2 and the region failure on v26.4.0

## 🧩 Conclusion

Apache Fineract on CockroachDB no longer needs a workaround. With v26.4 you get:

- An official core banking release on distributed SQL, unchanged
- The same results as PostgreSQL across the transaction path
- Node and region failures without losing an acknowledged transaction

Try it now:
👉 https://github.com/viragtripathi/fineract-cockroachdb

*Tags: Cockroachdb, Apache Fineract, Banking As A Service, Fintech, Cockroachlabs*
