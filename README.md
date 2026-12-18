# Apache Fineract on CockroachDB

Runs [Apache Fineract](https://github.com/apache/fineract) 1.16.1, the official release with no
changes, on CockroachDB, then tests it: one customer end to end, a compatibility sweep against
PostgreSQL, concurrent load with an exact money check, and node and region failures under that load.

It needs CockroachDB **v26.4 or later**. Earlier versions stop during Fineract's schema migration
with `ALTER COLUMN TYPE requiring rewrite of on-disk data is currently not supported for columns that are part of an index`
([cockroachdb/cockroach#47636](https://github.com/cockroachdb/cockroach/issues/47636)), which is why
the [previous version of this demo](https://github.com/viragtripathi/cockroach-collections/tree/main/scripts/fineract-cockroachdb-demo)
needed a patched Fineract image. That patch is gone: no changelog edits and no post-start SQL.

The change in one statement: `ALTER TABLE t ALTER COLUMN dt TYPE TIMESTAMP` on an indexed `DATE`
column fails on v25.4 with that error and runs as an online schema change on v26.4. As a control, the
same Fineract 1.16.1 against v25.4.13 stops partway through the migration at
`db/changelog/tenant/parts/0023_use_the_proper_date_or_datetime_type.xml`.

Use v26.4.3 or a later patch release. It fixes how a sequence is looked up by name
([cockroachdb/cockroach#176213](https://github.com/cockroachdb/cockroach/issues/176213)), which
Fineract's batch jobs do on every `nextval` call.

Tested with CockroachDB v26.4.3 and Apache Fineract 1.16.1 on 2026-12-17: the schema migration, the
end-to-end test, the compatibility sweep and a node failure under load, all on the standalone
cluster. The multi-region mode last ran on v26.4.2, the region failure test on v26.4.0.

**About the Fineract image.** Apache publishes release images on Docker Hub only up to 1.12.1; newer
releases ship as a signed binary archive. `fineract-image/Dockerfile` downloads
`apache-fineract-bin-1.16.1.tar.gz` from Apache, checks its SHA-512 and runs the
`fineract-provider` jar from it on the Java runtime upstream's own image build uses. Nothing is
compiled or patched. `run-demo.sh` builds it the first time.

> The cluster runs in insecure mode and Fineract uses its default credentials. This is a demo.

## Quick start

Requirements: Docker or Podman with Compose v2, `curl`, `jq`, Python 3, and a few GB of memory for the containers.

```bash
./run-demo.sh        # 3-node CockroachDB cluster + load balancer + Fineract
./e2e-test.sh        # one customer end to end, verified in SQL
```

The first run downloads the Fineract release archive (about 470 MB) to build the image. The first
start then applies Fineract's whole schema, 2,086 Liquibase changesets, so give it a while.
`run-demo.sh` prints how many changesets have been applied as it waits. Later starts only check that
the schema is current.

| | |
|---|---|
| API | `https://localhost:8443/fineract-provider/api/v1` (`mifos` / `password`, header `Fineract-Platform-TenantId: default`) |
| Swagger UI | `https://localhost:8443/fineract-provider/swagger-ui/index.html` |
| CockroachDB console | `http://localhost:8081` |
| SQL | `docker exec -it crdb-1 cockroach sql --insecure` (or port 26258 from the host) |
| Load balancer stats | `http://localhost:8405/` |

Stop with `./cleanup-demo.sh` (add `--delete-data` to remove the cluster's volumes).

## The tests

**`./e2e-test.sh`** uses only Fineract's REST API: chart of accounts, a client, a savings account with
two deposits and a withdrawal, a 12-month loan that is approved, disbursed and repaid twice. It then
reads the same balances straight from CockroachDB and checks that every journal entry's debits equal
its credits. The figures are identical on CockroachDB and PostgreSQL.

**`./load-test.py`** opens savings accounts and posts deposits from several threads. Each deposit
carries an `Idempotency-Key`, so an ambiguous failure is retried safely. At the end it compares every
balance with what was acknowledged and checks the ledger.

**`./chaos-test.sh node crdb-2`** kills a node while that load runs and brings it back.

**`./compat-sweep.py`** calls 236 API operations (read endpoints, every built-in report, every
scheduler job, runtime DDL through data tables, the batch API, journal entries) and records the
outcome. Run it against CockroachDB and against the PostgreSQL baseline in `baseline/`, then diff:

```bash
docker compose -p fineract-baseline -f baseline/docker-compose.postgres.yml up -d
FINERACT_URL=https://localhost:8444/fineract-provider SKIP_SQL=1 ./e2e-test.sh
./compat-sweep.py run --url https://localhost:8444/fineract-provider --out results/sweep-postgres.json
./compat-sweep.py run --url https://localhost:8443/fineract-provider --out results/sweep-cockroachdb.json
./compat-sweep.py diff results/sweep-postgres.json results/sweep-cockroachdb.json
```

## Results

### Compatibility

- Schema migration: 22 tenant-store and 2,064 tenant changesets applied with no errors, including at
  least 23 column type changes. The tenant database ends up with 280 tables, 253 sequences,
  1,092 indexes and 568 foreign keys.
- Sweep of 236 operations: **171 pass on both** databases, 49 fail on both (Fineract's behaviour, or
  report parameters my sweep does not supply; either way not a database difference),
  **16 fail only on CockroachDB**, none fail only on PostgreSQL.
- The 16 are 14 reports and 2 scheduler jobs that are inactive by default. Everything on the
  transaction path behaves the same: clients, savings, loans, accounting, batch API (including atomic
  rollback), data tables that add, widen, rename and drop columns at runtime.

Running the SQL of all 87 built-in reports directly shows the causes. 17 reports use SQL that
CockroachDB v26.4 does not accept:

| Reports | SQL | CockroachDB v26.4 | Portable rewrite |
|---|---|---|---|
| 11 | `date - timestamp`, `timestamp - date` | `unsupported binary operator: <date> - <timestamp>` ([#88570](https://github.com/cockroachdb/cockroach/issues/88570)) | cast the date: `d::timestamp - ts` |
| 4 (and both jobs) | `string_agg(DISTINCT x, ', ' ORDER BY x)` | syntax error ([#43237](https://github.com/cockroachdb/cockroach/issues/43237)) | `DISTINCT` in a subquery |
| 1 | `age(date, date)` | `unknown signature` ([#176122](https://github.com/cockroachdb/cockroach/issues/176122)) | `age(a::timestamptz, b::timestamptz)` |
| 1 | `date($1)` with an untyped parameter | `could not determine data type of placeholder` ([#41558](https://github.com/cockroachdb/cockroach/issues/41558)) | `date($1::text)` |

`tools/report-sql-check.py` reproduces the first three rows. The fourth shows only through the API,
where Fineract sends the parameter as a placeholder (`GeneralLedgerReport Table` in the sweep).

### Concurrency

CockroachDB runs transactions at SERIALIZABLE unless told otherwise. Fineract asks for REPEATABLE
READ, which CockroachDB upgrades to SERIALIZABLE unless `sql.txn.repeatable_read_isolation.enabled`
is on. When two requests touch the same account one of them gets SQLSTATE 40001
(`restart transaction`). Fineract already handles that: Spring maps it to
`ConcurrencyFailureException`, and Fineract's command retry runs the command again. PostgreSQL
produces the same error under the same load.

When Fineract's retries are used up, the request comes back as HTTP 409. That happened now and then
on both databases. A 409 means the command was rolled back, so the client can send it again. The retry count and wait are set through `FINERACT_COMMAND_PROCESSING_RETRY_*` in
`docker-compose.yml`.

Under 8 concurrent workers every acknowledged deposit was in its account at the end and the ledger
balanced, in every run.

### Failures

All three runs had deposits flowing from 8 workers into 20 accounts.

| Cluster | Failure | What clients saw | Money |
|---|---|---|---|
| 3 nodes | one node killed | deposits kept flowing, with at most a pause of a few seconds | 1,880 acknowledged, all present |
| 6 nodes in 3 regions, `SURVIVE REGION FAILURE` | the node Fineract was using crashed | a pause of a few seconds, then deposits continued on the remaining nodes | 934 acknowledged, all present |
| 6 nodes in 3 regions, `SURVIVE REGION FAILURE` | the whole primary region lost | a pause of a few seconds, then deposits continued from the secondary region | 2,247 acknowledged, all present |

In every run the ledger balanced and every balance was consistent with what was acknowledged.
Between 1 and 4 deposits per run were in flight when the failure hit and ended with an unknown
outcome (see [Known issues](#known-issues)).

## Multi-region mode

This mode runs Fineract against an existing multi-region cluster on another Docker network. I used
the one from [cockroach-chaos-demo](https://github.com/viragtripathi/cockroach-chaos-demo)
(`./run.sh up`, on CockroachDB v26.4 or later): two nodes each in `us-east-1`, `us-west-2` and
`eu-west-1` on the network `crdb-chaos`, realistic latency between the regions, and a control plane
on port 8088 that `chaos-test.sh` calls to crash a node or a region. The settings in
`env/multi-region.env` and `haproxy/multi-region.cfg` match that cluster. For a different one, edit
both and give `chaos-test.sh` your own `FAIL_CMD` and `RECOVER_CMD`.

```bash
curl -X POST localhost:8088/api/cluster/latency -H 'Content-Type: application/json' -d '{"setting":"off"}'
./run-demo.sh multi-region                                # creates the two databases, starts Fineract
curl -X POST localhost:8088/api/cluster/latency -H 'Content-Type: application/json' -d '{"setting":"realistic"}'
./multi-region-setup.sh us-east-1 us-west-2 eu-west-1     # primary, secondary, other regions
./chaos-test.sh node us-east-1a-n1
./chaos-test.sh region us-east-1
```

The two `curl` calls switch the latency between the regions off for the first start and back on
afterwards. The first start is about two thousand schema changes, and each one waits on round
trips between the regions; do it without the latency. Everything after it runs with the latency on.

`multi-region-setup.sh` is ten `ALTER DATABASE` statements (primary region, regions, secondary region,
`SURVIVE REGION FAILURE`). They are online changes: Fineract keeps serving requests and does not
need a restart.

How this mode is set up, and why:

- **Fineract connects to the region that holds the leases.** Fineract issues many small SQL
  statements for each API call, so its connections belong next to its data.
  `haproxy/multi-region.cfg` sends connections to primary-region nodes and uses the secondary region
  only as a backup.
- **Failback is one deliberate step.** After a lost region returns, `./failback.sh us-east-1` waits
  for its nodes and moves the leases of Fineract's databases home in one go, so data and connections
  are in the same region again. `chaos-test.sh region` calls it.
- **Connections have a maximum lifetime.** Fineract has no setting for it on tenant pools, so they
  would stay on the backup region after a failover. `config/hikari.properties` sets it for every pool
  through `-Dhikaricp.configurationFile`; HikariCP retires a connection only when it is idle.
- **Optional: `./cache-sequences.sh`** gives the busiest ID sequences a per-node cache. IDs are then
  not strictly time-ordered across nodes, so read the note in the script first.

## Known issues

Found while testing. None of them is caused by this demo's configuration. They describe Fineract
1.16.1, the release the demo runs. "Fixed on develop" means the fix is merged for the next release.

**Fineract, on any database**

1. A commit whose acknowledgement is lost is recorded as failed. When the database connection dies
   during `COMMIT`, the transaction can be committed while Fineract sees an error. Fineract then
   overwrites the command record with `ERROR` (`persistFinalErrorResult` in
   `SynchronousCommandProcessingService`) without checking whether the transaction had marked it
   processed, and replays that failure for the same `Idempotency-Key`. A client that then sends the
   request again as new posts it twice. I reproduced this on PostgreSQL by losing the
   acknowledgement of a single `COMMIT`, and saw it in a CockroachDB node-crash run. `load-test.py`
   therefore never resends such a request and reports it as "unknown outcome".
   Reported as [FINERACT-3230](https://issues.apache.org/jira/browse/FINERACT-3230), fixed on develop.
2. A command can stay "under processing" forever when the acknowledgement of its first insert is
   lost, or when the error cannot be saved while the database is unreachable. Requests with that
   `Idempotency-Key` then get HTTP 425 indefinitely. Reported as
   [FINERACT-3231](https://issues.apache.org/jira/browse/FINERACT-3231), still open.
3. Tenant connection pools have no maximum lifetime setting (see above). Requested in
   [FINERACT-3235](https://issues.apache.org/jira/browse/FINERACT-3235), fixed on develop
   (`FINERACT_HIKARI_MAX_LIFETIME`, `FINERACT_HIKARI_KEEPALIVE_TIME`).
4. Three endpoints return HTTP 500 on PostgreSQL too: `GET /glaccounts?searchParam=...`
   ([FINERACT-2948](https://issues.apache.org/jira/browse/FINERACT-2948), fixed on develop),
   `GET /glaccounts?fetchRunningBalance=true` (`GROUP BY ... DESC`,
   [FINERACT-3232](https://issues.apache.org/jira/browse/FINERACT-3232), fixed on develop by
   [FINERACT-3041](https://issues.apache.org/jira/browse/FINERACT-3041)) and `GET /interestratecharts` without `productId`
   ([FINERACT-3233](https://issues.apache.org/jira/browse/FINERACT-3233), fixed on develop).
5. Built-in reports: 22 loan reports fail on PostgreSQL because of their currency filter, and a few
   others for their own reasons
   ([FINERACT-2976](https://issues.apache.org/jira/browse/FINERACT-2976), partly fixed on develop).
   My sweep counts those as failing on both databases.
6. 27 Liquibase changesets have an `indexExists` or `foreignKeyConstraintExists` precondition that
   does not name its table, so Liquibase reads the metadata of every table to evaluate each one.
   Reported as [FINERACT-3234](https://issues.apache.org/jira/browse/FINERACT-3234), fixed on develop
   by my pull requests [#7029](https://github.com/apache/fineract/pull/7029) and
   [#7051](https://github.com/apache/fineract/pull/7051). 1.16.1 still has all 27.

**CockroachDB v26.4**

1. The four SQL differences in the table above. All have a one-line rewrite on the Fineract side.
   For `string_agg(DISTINCT ...)` the rewrite is proposed upstream: the `DISTINCT` is not needed
   there, and [#7429](https://github.com/apache/fineract/pull/7429) removes it.
2. Liquibase identifies CockroachDB as `cockroachdb`, not `postgresql`, so the six statements that
   Fineract's changelogs mark `dbms="postgresql"` do not run. Four of them set a default and
   `NOT NULL`: on CockroachDB the column `submitted_on_date` of `m_wc_loan_period_payment_rate_change`
   and of `m_wc_loan_near_breach_action` (working capital loans) is nullable and has no default.
   The other two update existing rows: the tenant's connection parameters, which the demo sets
   itself, and a configuration value that a new installation still has at its default.
   [#7429](https://github.com/apache/fineract/pull/7429) adds the default for CockroachDB.
3. A first start that was interrupted cannot be continued. CockroachDB does not roll back the
   schema changes of a half-finished changeset the way PostgreSQL does, so that changeset fails when
   it runs again (`column ... already exists`). Start over with empty databases:
   `./cleanup-demo.sh --delete-data`, then `./run-demo.sh`.
4. A data table with a JSON column can be created but not read. In CockroachDB `JSON` is another
   name for `JSONB`, the column comes back as `jsonb`, and Fineract's data table code does not know
   that type name: `GET /datatables/{name}` answers HTTP 503. The other column types are fine.
   [#7429](https://github.com/apache/fineract/pull/7429) teaches it the name.

I reported the `string_agg` rewrite of item 1 together with items 2 and 4 as
[FINERACT-3609](https://issues.apache.org/jira/browse/FINERACT-3609); the pull request is open.

## How it is wired

```
client ──HTTPS──> Fineract ──JDBC (PostgreSQL driver)──> crdb-lb (HAProxy) ──> CockroachDB nodes
```

- `fineract-image/`: the Dockerfile that packages the official Fineract 1.16.1 binary release.
- `docker-compose.yml`: Fineract and `crdb-lb`. Fineract is configured only through environment
  variables: the PostgreSQL driver, a JDBC URL pointing at `crdb-lb`, and the retry settings.
- `docker-compose.cluster.yml`: the standalone 3-node cluster and a one-shot container that runs
  `cockroach init` and creates the databases `fineract_tenants` and `fineract_default`.
- `haproxy/`: load balancer configs. Health checks use CockroachDB's `/health?ready=1`.
- `config/hikari.properties`: connection lifetime for every pool.
- `env/`: the two modes. `lib.sh` loads the mode that `run-demo.sh` was last started with.
- `baseline/`: the same Fineract 1.16.1 image on PostgreSQL, for the compatibility comparison.
- `tools/`: `report-sql-check.py` (runs every report's SQL on both databases) and
  `timeline-summary.py` (summarises a `load-test.py --out` file).
- `results/`: where the scripts write their output. Not kept in version control.

## License

Apache License 2.0, see [LICENSE](LICENSE). Apache Fineract and CockroachDB are downloaded when you
run the demo and come under their own licenses.
