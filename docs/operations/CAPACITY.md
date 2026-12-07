# Capacity and sizing

These figures are measurements, not guarantees. Size from your own record rate:
it depends on how many sessions each device opens and what the FortiGate logs.

## What limits accounting

The accounting service processes received forward-traffic records in one writer.
Its Compose limits are half a CPU core and 512 MiB of memory (192 MiB before
this release; see [Accounting memory](#accounting-memory)).

| Measurement | Result |
|---|---|
| Sustained processing, earlier limits (0.5 CPU, 192 MiB) | about 1,600 records per second |
| Same with a 1.0 CPU limit | about 2,700 records per second |
| Peak memory per 30,000-record read | under 192 MiB |
| Raw ledger size | about 730 bytes per record (compact storage) |
| Report for 2,000 devices | 0.03 s; Applications 0.13 s |

Measured with `tests/support/benchmark_scale.py --devices 2000 --sessions 3 --locals 3`
(half Internet records, half local or UTM records, like a real site) on an 8-core
Ubuntu VM, inside a container with the limits in the table. Summary rows are
updated in memory and written once per batch; `tests/support/compare_engines.py`
confirmed the stored results are identical to the earlier per-record writes on
510,000 real and 144,000 synthetic records (231,371 ledger facts and every
summary table).

Each read from Loki is bounded to 30,000 records. When a busy site logs more than
that in the normal 120-second window, the window halves until a read fits and
grows back when traffic drops. Earlier versions stopped processing at a full window
instead; at 120 + 30 seconds that ceiling was about 200 records per second.

## Estimating your rate

Health and the Data quality page show received record counts. As a reference,
one office site with about 110 endpoint identities received 2.8–3.9 million
records a day: an average of 33–45 records per second, about 0.35 per device,
with a measured busiest hour of 74 records per second (2.2 times the daily
average, 2 PM local time).

| Devices (0.35 records/s each, peak 2.2x) | Average | Busiest hour | At 0.5 CPU (about 1,600/s) |
|---|---|---|---|
| 100 | 35/s | ~75/s | Comfortable |
| 500 | 175/s | ~385/s | Comfortable |
| 1,000 | 350/s | ~770/s | Comfortable at peak |
| 2,000 | 700/s | ~1,540/s | Fits, with almost no headroom in the busiest hour |
| 3,000 | 1,050/s | ~2,300/s | Needs a 1.0 CPU limit (about 2,700/s) |

Processing that falls behind shows as processing lag in Health. Recorded
totals are still exact once processing catches up; they are later, not lost,
while the records remain in Loki.

For more than about 1,500 devices, choose **Settings → Storage → Accounting
Processing CPU → 1 core** and Apply (or 2 cores to keep reports responsive while
processing catches up; one writer uses about one core), then confirm with your
own record rate before relying on near-real-time reports.

## Accounting memory

The benchmark above starts from an empty database. A site's raw ledger holds
every record of the last `accounting_ledger_days` (3 by default), and the
writer looks up each new record's identity and session in the ledger's
indexes. Those keys are random, so the pages it needs are spread across the
whole ledger. Their size grows with the record rate times the ledger days, not
with summary retention; summaries stay small. SQLite keeps only 2 MiB of pages
itself, so the rest of the memory limit is the kernel's page cache. When the
pages no longer fit, SQLite reads them from disk again and again.

On one office site at 110,000–145,000 records an hour, the writer at 192 MiB
hit its memory limit about 15,000 times a minute and spent about a quarter of
its time waiting for the disk. Its processing lag grew from the usual 15–60
seconds to one hour during working hours and nearly three hours by evening. At
512 MiB, on the same database, disk waiting fell to about 5% within minutes.

The limit is 512 MiB since this release. An installation whose limit is still
the earlier 192 MiB gets 512 MiB at its next Apply in the console. A limit you
set yourself is kept: a different `mem_limit`, a `memswap_limit`, or
`deploy.resources.limits.memory`. Raising `accounting_ledger_days` raises the
memory the writer needs.

To check a running writer, read its cgroup's `memory.events`: a `max` count
that climbs by thousands a minute, with `io.pressure` above about 10%, means
the limit is too small for the database. Raise `mem_limit` in the
installation's `compose.yaml` and recreate the service, or Apply from the
console if the limit is still the earlier default.

## Long-lived sessions

A connection that stays open, such as a push-notification channel, logs an
interim record every few minutes for hours, and each record's bytes depend on
the session's earlier records. Until this release, a batch that added a record
to a session derived every retained record of that session again. So the
writer's work grew with the age of the site's long-lived connections, not with
its record rate, and its lag could keep growing at a steady record rate. Now a
session with at least 16 retained records whose new records sort after its old
ones has only the new records derived, from a footprint kept in memory; results
are unchanged ([details](../architecture/ACCOUNTING_ENGINE.md#long-lived-sessions)).

Measured with `tests/support/benchmark_long_sessions.py --long-sessions 200
--short-sessions 600 --windows 6` and `--age-events` 100 to 900, inside a
container with the service's limits (0.5 CPU, 512 MiB): about 1,000 new records
in each 120-second batch.

| Records per long session | Median batch, earlier release | Median batch, this release |
|---|---|---|
| 100 | 3.2 s | 0.62 s |
| 200 | 5.5 s | 0.72 s |
| 400 | 10.6 s | 0.70 s |
| 700 | 20.0 s | 0.93 s |
| 900 | 26.0 s | 0.84 s |

Stored facts read again per new record fell from 17–150 to about 0.01. At the
size of a busy site (`--long-sessions 780 --age-events 100,200,400,700,900
--short-sessions 2300 --websites`: about 3,900 new records a batch), a batch
took a median 3.7 s under the same limits, and the 780 footprints held 4.4 MiB.
Footprints are limited to 8,192 sessions and 32 MiB.

`tests/support/compare_engines.py` compared every table and ingest result with
the earlier release after every batch, in 14 scenarios with pruning, reopening,
websites, both storage formats, evicted or oversized footprints and the new
path turned off: all identical, with up to 4,747 sessions derived the new way
in one run.

On a test installation about 40 hours behind its logs (accounting service at
2 CPUs and 512 MiB), from the second batch after the upgrade 700 to 850
sessions a batch took the new path, and the backlog shrank from 2,440 to 1,553
minutes of logs in 34 minutes: 10 to 50 minutes of logs a minute, depending on
how many records those minutes held. Over five minutes the writer stored about
830 received records a second. Deriving sessions then took about 30% of the
writer's time; parsing records and writing them to the ledger took most of the
rest. 2,630 footprints held 14 MiB.

The footprints exist only in memory. After a restart the first batch derives
each of its sessions in full once more: 5,654 sessions on that installation, at
a point of the backlog with about 9,400 records a batch. The service prunes
before that batch ([Hourly pruning](#hourly-pruning)), and the batch was stored
21 minutes after the restart. Most of that was most likely the prune: it
removed about as much as the hourly prune two hours later, which kept the
writer from storing a batch for 21 minutes without a restart. The batch's own
time was not measured. Since then the prune runs in short steps, so it no
longer holds back the first batch. `last_batch.derive` in the service state
shows how many sessions each batch derived each way.

Once that installation had caught up, its processing lag between prunes, after
the first batch that followed each, stayed under 40 seconds (a mean of
22 seconds over two hours of live traffic, sampled every 20 seconds).

## Hourly pruning

Every hour, and before the first batch after a restart, the accounting service
removes the records that have left the ledger retention: those older than the
processing checkpoint less the ledger retention, as much log time as it
processed since the previous pass, about an hour in normal operation. A pass
runs in steps of at most 20,000 rows or about 10 seconds, each its own
transaction, and the service stores a batch after each step
([pruning](../architecture/ACCOUNTING_ENGINE.md#pruning)). The time is checked
between pieces of work, so a step can run slightly over. Processing lag
therefore grows by one step at most, not by the whole pass, and the first batch
after a restart waits for one step only.

On the test installation above, three hourly passes in the evening each
removed one hour of old records: about 46,000 ledger records of 19,000
sessions, 70,000 deliveries, 24,000 skipped records and 7,500 website links,
more than 160,000 rows. Each ran in 9 steps and spent 28 to 37 seconds pruning in
all; the longest step took 6 to 8 seconds, and about 30 to 40 seconds after it
began the pass was done. A batch was stored after every step, 3 to 6 seconds
apart, with 13 to 280 new records each. Processing lag peaked at 35 to
41 seconds in those hours, the level of the 30-second poll interval: the
first step can add its few seconds to a lag that is already near its
30-second peak. The prunes in the hours before, still one transaction, had
raised it to 1.6 to 2.4 minutes.

On a busy working day on the same installation, with busy ingest while the
passes removed the busiest hours of an earlier working day, the hourly maxima
were 85 to 103 seconds of pruning per pass and 6 to 10.7 seconds for the
longest step; the hourly lag peak stayed at 0.62 to 0.75 minutes
([record](../history/VALIDATION_RECORDS.md#hourly-prune-on-a-busy-working-day-2026-12-06)).

`fortilens_accounting_prune_seconds` and
`fortilens_accounting_prune_longest_step_seconds` give the last pass's total
and longest step, and `fortilens_accounting_prune_pending` is 1 while a pass is
under way.

Before passes ran in steps, a prune was one transaction and the writer stored
no batch until it ended. On the same installation, the hourly prunes of about
one hour of old records raised the lag to 1.6 to 2.4 minutes; one measured in
detail took about 3 minutes, with no batch stored for about 3.5. While the
service caught up on a backlog, prunes that removed about 4.6 to 15.5 hours of
old records kept the writer from storing a batch for 14 to 22 minutes (for the
longer ones, including the first batch after the prune). In the 14-minute
prune, py-spy samples put about 5 minutes in old session records, 3 in old
deliveries, 2 in skipped records, 1 in website links and 2 in the remaining
deletes and the commit. A backlog pass now takes more steps, not longer ones;
the total time of such a pass in steps was not measured.

## Loki memory

Loki may use up to 2 GiB of memory (Compose `mem_limit`). Its Go runtime starts
collecting garbage harder at 1600 MiB (`GOMEMLIMIT`), and after a restart it
replays at most 1 GB of unflushed logs from its write-ahead log before it
flushes them to storage (`ingester.wal.replay_memory_ceiling`, otherwise 4 GB).
On the reference site above Loki used about 380 MiB of memory, and its peak,
including file cache, was 632 MiB over four hours of normal use.

Without a limit, one very heavy query (for example many days of raw lines, or
splitting every line into its own series) can take the memory that Grafana,
Prometheus and the accounting service need, until the kernel stops whichever
process it chooses. With the limit, such a query can only stop Loki, which restarts
within seconds and recovers the logs it had not yet written from its write-ahead
log. Heavy queries still fail; keep ad-hoc queries in Grafana Explore to short
ranges and aggregates.

Loki also keeps several result caches of up to 100 MB each. On a much busier
site, watch Loki's memory with `docker stats` and raise the limit in
`compose.yaml` (with `GOMEMLIMIT` at about 80% of it) if it stays near 2 GiB;
FortiLens keeps a limit and Go target it did not write.

## Storage

Raw records are kept for the ledger retention (3 days by default); daily and
monthly totals have their own longer retention and are small.

| Records per day | 3-day raw ledger | 1-day raw ledger |
|---|---|---|
| 3 million (about 100 devices) | ~7 GB | ~2 GB |
| 30 million (about 1,000 devices) | ~65 GB | ~22 GB |
| 60 million (about 2,000 devices) | ~130 GB | ~45 GB |

At the configured database limit the service drops the oldest raw days instead
of stopping. Whole-day, weekly, monthly and yearly reports keep working from the
summaries; custom ranges that start or end inside an expired day are refused
rather than shown as zero. Loki keeps its own copy of the raw logs and needs its
own disk budget.

## Live usage

Live usage asks the FortiGate for two FortiView pages (by source and by
application, sorted by bandwidth, at most 500 rows each) and one interface
counter read, at most once every 5 seconds however many browsers are open.
Totals come from interface counters and include every session. On very large
session tables, check the FortiGate's CPU while the page is open.
