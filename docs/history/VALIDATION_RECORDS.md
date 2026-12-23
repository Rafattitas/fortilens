# Validation records

Dated test runs, measurements and review notes moved out of the current guides so
that those guides describe how FortiLens works today. Each record describes the
source revision it tested. Its counts and results are not a claim about the
current source: use the actual head, its CI run and the
[local checks](../../CONTRIBUTING.md#local-checks) for that.

Records are grouped by the guide they came from, oldest guide sections first.

## From `development/QA.md`

### Presentation refresh, 2026-11-05

The refresh captured the seventeen-image set twice with matching PNG hashes and
reviewed it in desktop/light/degraded/mobile states. It passed twelve release tests
and six repository-check tests locally, including extracted-artifact link checks
and reproducible payload checks. Grammar, Markdown links/anchors, workflow YAML,
Ruff lint/style and frontend/capture-script syntax checks passed. A local
candidate full archive contained 169 files and its portable archive retained
27 files. Runtime source, installer inputs and Docker allowlists were unchanged;
no server deployment or live-device test was performed for this refresh.

### Record: 2026-11-19, alerts and reports, source head `0c65d1f`

On the test installation (web-managed, FortiOS 7.2.14 source), after
`install.sh --upgrade` from this head:

- The unit suite (688 tests), Ruff, the repository check, the browser
  deployment test, the demo check (28 pages in two themes) and the screenshot
  capture (19 images, no browser errors) passed on the head before deployment.
- The first upgrade attempt of the alerts work failed its image build because
  the new `notifications.py` was not copied into the deployed service; it rolled
  back automatically. Upgrades now add such a file; the second upgrade passed.
- The accounting service returned healthy, its alert thread saved
  `alerts.json` every minute and logged no `alert_step_failed` or
  `report_failed`. `/api/alerts` listed 13 rules and nothing open.
- Reports built from the installation's own data: daily summary in 7.2 s,
  weekly in 2.3 s, monthly in 0.1 s (October has no retained samples and
  reads as unknown, not as zero). The daily time exceeded the 5-second limit
  the console used before review; Preview and Send a sample now now wait up to
  50 seconds.
- An independent code review found ten problems (the daily summary leaving out
  sent alerts, non-critical alerts lost with email as the only channel, heavy-
  device alerts closing without FortiView rows, one failure stopping the whole
  step, a thread race, double-counted days, reports lost on one failed send);
  all were fixed with tests before this deployment.

Not verified: delivery to a real Telegram chat or mail server (no channel is
configured on the test installation), a scheduled report sent at its hour, and
a heavy-device alert on live traffic.

### Record: 2026-11-10, source head `772c7bf`

On the test installation (web-managed, FortiOS 7.2.14 source), after
`install.sh --upgrade` from this head:

- The unit suite (601 tests) and CI passed on the head before deployment.
- Management restarted and the accounting service and gateway returned healthy.
  Settings, secrets and data volumes were not changed.
- Today, This month and Recent 5 minutes reports answered in under a second.
  Before the fix, with the server clock about nine minutes behind the FortiGate,
  Today took 215 seconds and requests queued behind it.
- `clock_offset` reported PASS after the server clock was corrected.
- The saved Grafana dashboard lost the seven retired raw-log panels and kept its
  other 24, its folder and its permissions. The previous dashboard was saved
  privately first.
- Read-only comparison for 2026-11-09, 08:00 to 22:00 local: download bytes in
  the received traffic logs were 84% to 107% of the WAN interface counters in
  every 30-minute window. In four readings the FortiGate's realtime per-device
  estimates explained 19% to 42% of the link total.

Not verified: entry and reload of the live console in a browser (the test host
uses a self-signed certificate), and totals against an independently known
transfer.

### Record: 2026-11-10, release `v0.6.0` from `bf99856`

- CI on `bf99856` failed once in the Docker step of `Web management / Python
  3.12` during a GitHub incident (the commit changed only CHANGELOG and README).
  The re-run passed; the other checks passed on the first run.
- The tag was created on `bf99856` and the release published. The release
  workflow rebuilt both archives from the tag, ran the packaged-source checks and
  attached them. Downloaded assets matched `SHA256SUMS.txt`; README download links
  returned 200.
- The ZIP matched the candidate built on the test server byte for byte. The full
  archive differs only in `RELEASE-MANIFEST.json`, which records the Git revision
  when built from a checkout.
- Found afterwards: the full archive left out 11 test modules and
  `tools/render_icons.cjs`, so the packaged-source check ran 30 of 41 test
  modules. Runtime and installer files were complete. Fixed for the next release;
  published assets are not replaced.

### Record: 2026-11-11, refactor stage 1: Prepare's file patching

- The characterization test `tests/test_configuration_patch.py` was committed
  before the code change (`4c83ad5`). Its 56 scenarios were recorded twice with
  identical results and reach 241 of the 243 statements of the old `_patch`.
- On the split code it passed unchanged, together with the management,
  native-host, repair, CA and runtime-error suites (88 tests).
- From a Git checkout in `python:3.12-slim` on the test server: ruff, the
  repository checks and 607 tests passed; `management/configuration.py`
  coverage rose from 85% to 91.7%. Both archives built and verified, and the
  extracted full archive ran the same 607 tests.

Not verified: an Apply on the test installation. Prepare's output is
byte-identical, so the installed files would not change.

## From `development/ERROR_HANDLING.md`

### Validation record — 2026-11-02

Baseline: repository-engineering branch `3fc21b37535e3e91e3c4b938e077f2e2c0765210`;
implementation branch: `codex/production-error-handling`. No installation was
updated. The runtime layout and existing dependency/schema/deployment contracts
remain; failure paths and internal recovery boundaries changed. No files moved
or were removed.

Executed on Windows with Python 3.12.14 and the pinned development environment:

| Check | Observed result |
|---|---|
| Complete unit suite with branch coverage | 260 source tests passed before the packaging follow-up; all 261 passed from the corrected, actually extracted Full archive, with no skips and combined line/branch coverage 73.58%. |
| Dependency-free portable environment | 197 tests, 6 explicit optional-dependency skips; passed before the final test-only cleanup synchronization correction. |
| Failure regressions | 82 new tests across management, deployment/configuration, services/storage, CLI/tools and browser transport. |
| Ruff correctness/imports and scoped formatting | Passed. Existing runtime-wide formatting remains separate. |
| Repository checker | Python grammar, local Markdown links/anchors, source filename hygiene and pinned workflow YAML passed. |
| Shipped frontend syntax | All three scripts passed Node compilation. |
| Workflow actionlint | Both workflows passed, with external shellcheck/pyflakes integrations disabled. |
| Dependency advisory audit | `pip_audit --strict -r requirements-dev.txt` reported no known vulnerabilities at execution time. |
| Candidate archive build/verify | Both distributions and SHA256 verified: 122 Full files and the existing 23 Portable files. |
| Real extraction and portable rebuild | Passed, including the added packaging regression; validated source payload tree `22dee490ac4825174514eb1ac85a4b257e295c2e`. |

Regression evidence includes auth/error headers, secret-bearing synthetic
exceptions, disconnects, worker checkpoint preservation, secondary storage/log
failures, partial-write recovery, lock release, committed-state preservation,
malformed upstream data, browser deadlines/session rejection and control cleanup.
A rejected historical APPLIED plan must not restore a previous configuration
unless this operation actually attempted installation. Threaded HTTP cleanup
tests synchronize on completion rather than assume response receipt means that
the server's `finally` block already ran.

The release tests exercise manifest completeness, byte reproducibility,
checksums and extracted CLI/accounting behavior. Actual extraction exposed a
pre-1980 ZIP timestamp failure that byte-only extraction had missed. Full archive
member times now use 1980-01-02 UTC; the unchanged portable bundle selector works
from the extracted source, and all 261 tests pass there. No tag or release was
published. Packaged Ubuntu/systemd installation still requires the separate
disposable acceptance procedure in [RELEASING.md](../development/RELEASING.md).

Docker, Unix peer/socket permissions and real Ubuntu/systemd installation cannot
run on this Windows host without a disposable Linux environment. Use the exact
branch head's [GitHub Actions runs](https://github.com/Rafattitas/fortilens/actions)
for that evidence; an earlier passing source revision does not validate this one.
Actual browser rendering/navigation/reload, live upgrades, real FortiOS traffic
completeness, production capacity and sustained fault/load testing remain
unverified here. Unit coverage is not a zero-regression guarantee.

### Review summary

Operational and malformed-input failures previously could escape HTTP/CLI
boundaries, leave queued operations locked, obscure partial configuration writes
or expose raw upstream error content. This change keeps the existing architecture
and successful interfaces while making those failure results safe and recoverable.
It adds no automatic mutation retries, deployment operations or runtime packages.

Review management/configuration recovery separately from portable transport and
browser handling. Preserve existing accounting/WAN fixtures and the real isolated
integration gates. Follow-up work includes sustained fault/load tests, actual
browser acceptance and separately authorized live-install upgrade validation;
none is implied by passing the local suite.

### Pre-merge replay review — 2026-11-02

An additional review of candidate `ae886eef6abf650c2caf2c8fb5b766670b64a843`
found that replaying an already-started plan at the same saved revision could
mistake its existing recovery marker for a partial write from the new request.
Deployment now requires the plan to remain PREPARED under the configuration lock
before entering the installation/recovery boundary. The existing `stale_plan`
rejection is retained; explicit rollback remains a separate confirmed operation.

A regression replays APPLIED, APPLYING and FAILED markers at the unchanged
revision and verifies no automatic restore, revision/file changes or service
start. Existing partial-write recovery remains covered. All 14 runtime failure
tests and the complete 262-test suite passed locally on Python 3.12.14, with
combined line/branch coverage of 73.58%. Ruff, scoped formatting, repository
grammar/links/YAML checks and actionlint also passed. PR acceptance must validate
the final candidate's packaged Linux/Docker/Ubuntu paths before the authorized
merge; source merging does not authorize a production rollout or release.

## From `architecture/COMPACT_ACCOUNTING.md`

### Version 2 validation record (2026-11-06)

A consistent snapshot of a production compact version 1 database (14.7 GB,
9,223,741 received records over about 2.6 days, 3.1 million a day) was tested in
disposable containers on the test host. The running installation was not changed.

| Check | Result |
|---|---|
| `--slim` copy | 14.7 GB to 5.2 GB; 4,914,661 unsupported records (53.3%) became markers; deliveries, daily, quality, state, 4,309,080 events and facts, and 16 reports (3 whole days, 12 six-hour unaligned windows, whole span) matched by SHA-256 |
| Full re-ingestion, old vs new code | Same records replayed from an empty file: 15.0 GB vs 5.8 GB (61% smaller), 10,473 s vs 9,045 s |
| Reports, old vs new code | 16 of 16 reports with identical totals and classification counts; 1,305 device rows with identical bytes, pending bytes, records, flag counts and identities; 136 of 136 device histories identical |

142 of 153 compared report lines were byte-identical. The remaining lines differed
only in fields copied from the first fact that opened a daily row (`uid`,
`generation_seed`, `flags`, `wan`): version 2 processes affected sessions in sorted
order, while the earlier set order varied between processes. These fields are not
aggregated usage values and the report page does not display them.

### Validation record (2026-11-05)

Runtime and regression changes through `6c5fbd6` were checked with:

- Windows/Python 3.14: 482 unit/regression tests, one Windows symlink skip.
  The same migration case passed in the Linux/Python 3.12 runtime container:
  64 compact tests and 14 migration tests, no skips. Linux checks ran nonroot
  with no network or writable source mount.
- Both extracted-artifact Docker scenarios, `integration_stack.py` and
  `integration_management.py`, passed. The stack scenario includes explicit
  legacy-to-compact copying, replay, restart and restoration of its original
  synthetic database. The full/portable payloads contain 147/27 files.
- All six logical table streams matched on a private corpus with 6,134,904
  events, facts and deliveries each. Eight pinned report selections, 40 device
  histories and diagnostics matched the original representation. Final streamed
  day/week/month results also matched under 0.5 CPU and 192 MiB limits.
- The indexed compact file measured 9,534,877,696 bytes versus a legacy main
  file of 20,435,488,768 bytes plus 1,040,061,072 bytes of WAL. These are one
  corpus's physical measurements, not a promised compression ratio.
- A private 40,000-record sample in legacy/compact/compact/legacy order under
  the same limits retained exact report digests. Compact files were about half
  the size; aggregate ingestion time and CPU improved in those trials. This
  sample does not establish sustained throughput at the final database size.
- Measured statement/branch coverage: accounting 87.70%, storage 87.88%,
  migration 84.77%, usage service 67.78% (81.26% across those four modules).
  Ruff, portable/management grammar, documentation links, workflow YAML/pinning,
  source hygiene and artifact allowlists passed.
- A manually authorized test deployment resumed from the preserved checkpoint,
  retained the original event cohort and continued committing new records.
  A controlled accounting-worker restart preserved committed progress and the
  source contract. The seven other running collectors/gateway containers and
  protected configuration, secrets and TLS files remained unchanged. Existing
  authenticated current week/month API requests completed in under 0.3 seconds
  in the observed samples, while unauthenticated requests remained rejected.
  Recovery main/WAL archives were verified both on and off the test server.

The bounded reader fixes a reproduced partial-day out-of-memory failure, but
does not eliminate scanning cost: the three large partial-day selections took
approximately 42–93 seconds in the capped lab while other checks used the disk.
Such requests can exceed the console bridge timeout. Further selective-query
work and sustained ingestion/catch-up testing remain separate acceptance items;
the deployment observations above do not claim that its backlog was cleared.
Unit/integration success is not proof of complete firewall traffic, billing
accuracy, universal FortiOS compatibility or absence of every regression.

No new GitHub CI run, authenticated live-browser session or disposable root-level
Ubuntu installer run was available for these changes. No release was published.

### Further storage review before publication

A follow-up compared the deployed format with additional physical layouts and
version-isolated prototypes. The application runtime, registered installation,
retention, authentication and source contract were not changed by this review.
Tests used a private 40,000-record fixture in disposable containers with 0.5 CPU,
192 MiB memory and networking disabled. Offline SQLite temporary files used the
private fixture filesystem; these maintenance tests do not certify execution in
the worker's 16 MiB temporary mount. No timing threshold was added to CI.

| Alternative | Observed storage result | Decision |
|---|---|---|
| 8/16/32 KiB SQLite pages | Approximately 1.9/3.2/3.6% smaller before compaction than the 4 KiB control | Keep 4 KiB: selected report reads were slower in the paired trials. |
| Offline compaction at 4 KiB | 67,514,368 to 63,750,144 bytes (5.6%) in the layout fixture | Optional maintenance of a separate copy, not an automatic writer operation. |
| Shared frozen-evidence dictionary | Approximately 13.4% smaller in an experimental layout | Defer: mean ingestion time/CPU increased about 2.6/2.8%; this small sample does not establish absence of a regression. A versioned migration and full compatibility testing would also be required. |
| Order-preserving nested metadata vectors | Approximately 7.3% smaller in an experimental layout | Defer: mean ingestion time/CPU increased about 6.9/7.0%, with slower selected report reads. |

Eight asserted-page-size trials checked all six logical table streams, report
digests, pruning, SQLite integrity and foreign keys. Four shared-evidence and
four order-preserving vector trials also passed the unchanged six-table/report
equality gate. Earlier unordered vector prototypes failed that strict gate and
were discarded; the verification requirement was not relaxed. All experimental
formats remained private and were not deployed or added to the runtime.

Two further control/copy comparisons verified compaction before and after 2,000
new fixture writes each. All logical streams and reports matched. Those short
write batches took approximately 4–17% longer on the compacted copies. Savings
and performance vary with fragmentation and workload; neither the 5.6% sample
saving nor a cost-free write rate should be assumed for a running installation.

`VACUUM INTO` can build a separate compacted copy while retaining the source;
follow [SQLite's documented behavior](https://www.sqlite.org/lang_vacuum.html).
Activation still requires a stopped writer, verified logical streams, integrity,
adequate temporary space and a matched recovery pair. Do not vacuum the active
writer as an implicit settings or report operation. `WITHOUT ROWID` is also not
a drop-in change here: the current delivery fingerprint depends on insertion
order through `rowid`, and event/fact ordinals must remain stable. SQLite itself
documents workload-dependent tradeoffs in its [layout guidance](https://www.sqlite.org/withoutrowid.html).

Archived recovery files should be measured separately from the active ledger.
Lossless archive compression is another capacity option, provided decompressed
content is verified against the original SHA256, source stability is checked,
recovery instructions retain the original filenames and SQLite sidecar pairing,
and restoration is tested before any original copy is retired. No recovery
snapshot was removed or reformatted during this review.

The follow-up added an offline-compaction regression preserving table streams,
report ordering, restart readability, replay and later arrivals. The complete
Windows/Python 3.14 suite ran 483 tests with the previously documented Windows
symlink skip; all 65 compact tests passed in the nonroot Linux/Python 3.12 runtime.
These results justify retaining format 1 for this change, not a claim that no
further optimization is possible. Full-corpus sustained measurements remain
necessary before adopting another format.

A final read-only observation of the authorized test deployment found catch-up
complete to approximately ten seconds behind server time, with successful polls,
no current processing error and recorded current-day results. Current day/week/
month API samples completed in approximately 0.013/0.018/0.075 seconds. The original
event cohort remained present while new records accumulated, and protected files
and the seven other running containers retained their previous identities.
These are observed samples, not a latency SLA or proof of complete source traffic.

## From `development/MANAGEMENT_VERIFICATION.md`

### Management suite, 2026-11-01

154 tests passed on Windows/Python 3.12 with the management dependencies
installed: the existing 131 tests plus 23 management tests. The earlier 153-test
suite also passed on Ubuntu.

## From `development/VERIFICATION.md`

### Portable verification

The earlier portable verification record covered 118 cases.

## From `operations/SYSLOG_NATIVE_UDP.md`

### Legacy validation record

An isolated check on 2026-11-02 used installed rsyslog **8.2512.0** and the pinned
Alloy **1.19.2** image. The example configuration was used with test-address
substitutions, and the Alloy container ran with Docker `--network none`. A
dedicated transient systemd unit used the `syslog` user/group and the example's
capability and sandbox restrictions while AppArmor remained enforced.

The check established that the nonroot process could bind test UDP port 514,
wrap a synthetic native message, and deliver it to the isolated Alloy parser
without a parsing error. The parsed body retained the tested `date`, `eventtime`
and UTF-8 content. A separate disallowed loopback sender did not forward.

This validates the tested adapter/parser path and restricted service startup. It
does not establish live sender delivery, all message-size/escaping cases, queue
overload or crash durability, independent byte totals, traffic completeness, or
compatibility with every Ubuntu/FortiOS version. Repeat acceptance on the intended
host; production validation is a separate, private deployment record.

## Refactor and documentation stack, 2026-11-12

Eleven stacked pull requests on `bc110f0` (#50 to #60): two report page fixes,
documentation corrections and records, one report cache helper, one request-order
helper, the report page's script and style formatting, and characterization tests
followed by restructuring for the installer, Diagnostics and the accounting store.

- Each restructuring was preceded by a test committed alone and run on the old
  code: Prepare candidates (56 scenarios), the installer flow (41), Diagnostics
  (7), the report cache (5 behaviors across 3 report kinds) and the accounting
  store (6 ingestion cases in 2 storage formats, with schema and table digests).
  Every one passed unchanged after its restructuring.
- The two report page fixes have tests that fail on the old functions with the
  reported symptoms (a lost period choice, a reading drawn after Pause).
- The formatting change was checked mechanically: markup byte-identical, the
  script identical after esbuild minification and the stylesheet identical
  through Lightning CSS.
- From a Git checkout of the top branch in `python:3.12-slim` with Node 20:
  624 tests passed, line and branch coverage 83.31% (81.14% before), both
  archives built and verified, and the extracted full archive ran 624 tests.
- GitHub CI passed all required checks on every pull request, including the
  real Ubuntu installer, the packaged-source jobs, Windows and Python 3.10 to
  3.13, the demo build and the real-browser test. CI first caught two problems,
  both fixed at their source pull request: single quotes in the stylesheet broke
  the demo build, and the installer test needed Python 3.11.
- A simulation of squash-merging the eleven pull requests in order on `main`
  gave, at each step, exactly that branch's tree; the changelog conflicts it
  meets are resolved by keeping the branch's side.

Not verified: an Apply or install on the test installation, and the console in a
browser against a live FortiGate.

## Test installation upgrade to `675df54`, 2026-11-12

`sudo ./install.sh --upgrade` from a `git archive` of `main` at `675df54` on the
web-managed test installation, previously at `772c7bf`.

- The upgrade completed with its backup and replaced the management source and
  the accounting and syslog service code. Management, the worker and the portal
  were healthy afterwards; the served report page was the new one.
- The accounting database kept its tables and format (`user_version` 2), and
  its row counts kept rising after the upgrade (`compact_deliveries` from
  11,346,509 before to 11,357,524 a few minutes after).
- The upgrade started the native syslog receiver container. It is defined but
  disabled on this installation, which receives syslog through the host
  receiver on UDP 514. It published no port and was stopped again with
  `docker stop`; collection was unaffected. The upgrade fix below prevents this.

Not verified: an Apply on the upgraded installation.

## Upgrade keeps stopped services stopped

Four tests in `tests/test_upgrade_host.py` failed on the previous
`management/upgrade.py` (the stopped receiver was rebuilt and started on upgrade
and on rollback) and pass on the fix. `docker compose ps --services --status
running --status restarting` on the test installation listed every running
service and left out the stopped receiver.

## Test installation upgrade to `aaf256a`, 2026-11-14

`sudo ./install.sh --upgrade` from a `git archive` of `main` at `aaf256a` on the
web-managed test installation, previously at `675df54`. The native syslog
receiver was stopped and disabled before the upgrade.

- The upgrade completed with its backup and reported `refreshed services:
  none`: the changes since `675df54` touch only the management source, tests
  and documentation, so no service was rebuilt or restarted.
- The journal recorded the eight running services and left out the stopped
  syslog receiver, which stayed stopped.
- Management and the helper were active and the web management health check
  answered 200. The worker and the portal stayed healthy.
- Accounting kept growing: the newest `compact_deliveries` row id went from
  30,332,024 before the upgrade to 30,334,640 two minutes after.

Not verified: an upgrade that changes a stopped service's code on this
installation, and an Apply on the upgraded installation.

## Internet links diagnosis on the test installation, 2026-11-17

`sudo ./install.sh --upgrade` from a `git archive` of `bc52dee` on the
web-managed test installation, previously at v0.6.1. The upgrade refreshed the
usage and portal containers and left the disabled syslog receiver stopped.
Management, the worker and the portal were healthy, `/console/api/wan/insights`
refused an unauthenticated request with 401, and accounting caught up after the
restart.

`/api/wan/insights` over the real 7 days of four SD-WAN lines took 0.3 s and
returned 63 KiB (24 hours: 0.2 s, 32 KiB). Its findings matched a manual
Prometheus analysis of the same week: the busiest line carried 80% of sessions
and its loss rose with load (0.24% below 500 sessions, 1.7% above); another
line lost 5% or more for 18.7 hours; those two lines overlapped in 12
incidents; one line's health checks disagreed for 82 hours (one check called it
dead while another saw it alive, not counted as down); and one line was outside
the configured health check and was judged by another. The page was reviewed
by the operator on the real installation.

Not verified: incident detail for devices and SD-WAN rules (not part of this
change), and browsers other than the operator's.

## Rules, affected devices, line speeds and session counts on the test installation, 2026-11-17

`sudo ./install.sh --upgrade` from a `git archive` of `41a064e` on the
web-managed test installation. Management, the worker and the portal were
healthy; `/console/api/wan/insights` and `/console/api/wan/incident` refused
unauthenticated requests with 401; the disabled syslog receiver stayed stopped.

- SD-WAN rules were read read-only from `cmdb/system/sdwan` on the real
  FortiGate (FortiOS 7.2.14). The reader named the catch-all manual rule that
  pinned all remaining users to the busiest line, a load-balance rule below it
  that never matched, and six sources listed in two rules, which matched a
  manual review of the same configuration. After the operator changed the
  rules (a guest rule added, the never-matching rule removed), the page showed
  the new order.
- Device detail for three real incidents of 46 to 88 minutes read the raw
  ledger in 5.6 to 13.8 s and listed 12 to 32 devices; one device accounted
  for 3.2 GB of an 88-minute incident.
- Per-line session counts matched the FortiGate's own counter at the same
  minute. The diagnosis over 24 hours took 0.6 s.
- Line speeds were not set on this installation, so its site file is unchanged.

Checks for `41a064e`: ruff, formatting and repository checks passed; 650 unit
tests passed; the 15 tests that need Node.js or Git were run separately and
passed. Building the release archives was not run on the test server (its
package mirror was unreachable at usable speed); no release file list changed.
The page was reviewed by the operator on the real installation.

## Long-lived sessions on the test installation, 2026-12-03

Release candidates built from `codex/incremental-derive` and installed with
`sudo ./install.sh --upgrade` on the web-managed test installation, which runs
the accounting service with a 2-CPU and 512 MiB limit. Before the upgrade its
writer was about 40 hours (2,420 minutes of logs) behind.

- `3e88f1e`, the tail path alone: the first batch after the restart derived
  2,035 sessions in full and built 871 footprints. The hourly cleanup failed
  with `SQLITE_FULL` (its statement journal outgrew the 16 MiB `/tmp`) and was
  tried again before every batch, so no further batch completed before the
  next release candidate. The cleanup fix (`70f6a09`) deletes website
  links a page at a time and waits 10 minutes after a failure.
- `70f6a09`: the first batch was stored about 9 minutes after the restart.
  From the second batch on, 700 to 850 sessions a batch took the tail path,
  and every full derivation was a session without a footprint; no other
  fallback occurred. The lag fell from 2,440 to 1,553 minutes in 34 minutes:
  30 to 50 minutes of logs a minute while batches held 2,000 to 3,000 records,
  10 to 20 while they held 6,000 to 10,000. The writer stored about 830
  received records a second and used about one CPU core; derivation took about
  30% of its time (py-spy, 2 minutes). Footprints held grew to 2,630 in
  14 MiB. Memory stayed at its limit, mostly page cache, with about 6,000 to
  8,000 limit hits a minute.
- `17b9ae8`, the final code with this documentation's first part: the first
  batch after the restart derived 5,654 sessions in full and built 1,054
  footprints, at a point of the backlog with about 9,400 records a batch and
  while benchmarks shared the disk; it was stored about 21 minutes after the
  restart. Then about 1,100 sessions a batch took the tail path, again with no
  fallback but sessions without a footprint, and over seven minutes the writer
  stored about 980 received records a second, about 12 minutes of logs a
  minute at 10,000 records a batch. No error or failed cleanup was logged.

The service prunes the ledger before its first batch and then hourly, on the
same thread, so it stores no batch while a prune runs. Most of the 21 minutes
before `17b9ae8`'s first batch was most likely its prune: until about 12:21 UTC
the container showed the low CPU, shrinking process memory and frequent
memory-limit hits of the hourly prunes at 13:05 and 14:05, which without a
restart kept the writer from storing a batch for 22 and 21 minutes (including
the first batch after each). They removed about 9 and 15.5 hours of old
records, and the restart prune about 15.5 hours, like the 14:05 one. The same
signs cover about 6 of `70f6a09`'s 9 minutes. These earlier prunes were
inferred from the stored `last_batch` and the container's counters only; the
first batch's own time was not measured.

The backlog was cleared between 14:37 and 14:50 UTC (about 14:45 at the
preceding rate). From 14:50 to 16:40, py-spy samples of the writer and the
stored `ledger_floor_ns` showed when each prune ran and committed. Outside
prunes and the minute after each, the lag averaged 22 seconds and never
exceeded 39 (277 samples, 20 seconds apart), while traffic fell from about
2,000 to 3,000 new records a batch to about 500 to 750. The 15:05 prune
removed 4.6 hours of old records (30 November 10:27 to 15:04 UTC), as much log
time as the writer had processed since the 14:05 prune, and ran for about
14 minutes (lag peak 14.3 minutes): about 5 minutes in old session records, 3
in old deliveries, 2 in skipped records, 1 in website links and 2 in the
remaining deletes and the commit, about 1.5 of them after the new floor was
already visible to other connections. The 16:05 prune removed one hour and ran
for about 3 minutes; no batch was stored for about 3.5 minutes, the lag peaked
at 3.6 minutes and was 17 seconds at the next sample.

Checks on the final code (`a29bbdc`) and on this documentation: Ruff,
formatting and the repository check passed, 855 unit tests passed (32 skipped
that need Node.js or Git), line and branch coverage 86.24%.
`tests/support/compare_engines.py` compared every table with `804cc1a` after
every batch in 14 scenarios (both storage formats, pruning, reopening, websites,
evicted and oversized footprints, the session event limit and the tail path
turned off): all identical, with up to 4,747 sessions derived on the tail path
in one run.

Writer SQLite cache, measured and left at 2 MiB: on the busy-site benchmark
under the service's limits (0.5 CPU, 512 MiB), three alternating runs each gave
a median batch of 3.34 to 3.42 s at 2 MiB and 3.05 to 3.13 s at 64 MiB, with
read system calls per batch falling from about 78,000 to 12,500. The 64 MiB
cache raised peak memory from about 174 to 239 MiB and roughly doubled the
memory-limit hits (about 1,000 to 1,900 a run), and one run at 32 MiB was no
faster than 2 MiB. On an installation whose accounting memory is already at its
limit, that page cache matters more than a 9% shorter batch, so the cache is
unchanged; a live comparison would be needed first.

Not verified: the writer at the site's busiest hours (the samples above were
14:50 to 16:40 UTC); how long the first batch after a restart takes on its own;
a FortiGate offset change on live traffic; and a live site with footprints near
their 8,192-session or 32 MiB limit.

## Hourly prune in steps on the test installation, 2026-12-03

`1a27c77` on `codex/incremental-derive` runs the hourly prune in steps of at
most 20,000 rows or 10 seconds, with a batch after each. It was installed as a
release candidate at 20:30 UTC with `sudo ./install.sh --upgrade` on the same
test installation, which by then had caught up with its logs.

Checks on `1a27c77`: Ruff, formatting and the repository check passed, 864
unit tests passed (32 skipped that need Node.js or Git), line and branch
coverage 86.42%. `tests/test_accounting_prune.py` keeps the earlier
single-transaction prune as an oracle and compares every table after a pass in
steps (12 random seeds, steps of a few rows, late deliveries, restarts and
failures between steps, summary rows paged over more than 50 steps). With
`tests/support/compare_engines.py --prune-between`, which runs one step after
each batch and finishes the pass at the end, 8 scenarios against `c819eb3`
(with `PRUNE_STEP_ROWS=37`) and 6 against the tail path turned off, up to 476
steps a run, were all identical. Query plans read from a sidecar with the test
database opened read-only showed every prune query searching an index (old sessions through
`compact_events_stamp`, deliveries, skipped records and website links through
their stamp indexes), with no table scan. An independent review found the
summary deletes unbounded in one step and the pass bookkeeping wrong after a
storage cleanup or a failed step; both were fixed with tests before the commit.

The prune at 20:05 UTC, the last with the previous release candidate, removed
53,827 ledger records of 23,970 sessions, 80,374 deliveries, 26,551 skipped
records and 9,803 website links. The passes in steps removed:

| Pass (UTC) | Ledger records | Sessions | Deliveries | Skipped | Links | Steps | Prune time | Longest step | Lag peak that hour |
|---|---|---|---|---|---|---|---|---|---|
| 21:30 | not counted | | | | | 9 | 36.7 s | 8.2 s | 0.59 min |
| 22:30 | 46,227 | 18,918 | 71,094 | 24,869 | 7,362 | 9 | 28.5 s | 6.9 s | 0.59 min |
| 23:30 | 45,634 | 18,682 | 69,445 | 23,818 | 7,828 | 9 | 30.2 s | 6.2 s | 0.69 min |

The lag peaks are the hourly maximum of `fortilens_accounting_processing_lag_seconds`
in Prometheus. With the previous release candidate the hours with a prune had
peaked at 2.38, 1.78, 1.80 and 1.65 minutes (17:00 to 20:00 UTC). A read-only
sidecar polled the stored pass, floor and last batch every 3 seconds: during
each pass a batch was stored after every step, 3 to 6 seconds apart, with 13 to
280 new records. The highest lag it read was at the first step of the 21:30
and 23:30 passes (40 and 42 seconds): a pass starts when a poll is due and the
lag is already near its 30-second peak. Otherwise the lag stayed at 7 to
19 seconds during the passes. The
batch right after each pass had a lag of 8 or 9 seconds. Between passes the
lag peaked at about 35 seconds. No error or failed prune was logged, and the
stored pass was cleared at the end of each.

Not verified: a pass at the site's busiest hours (these removed evening hours
of 30 November); a pass over a backlog of several hours; a step that fails on
live traffic; and the legacy ledger, which still prunes in one transaction, on
a live site.

## Review fixes on the test installation, 2026-12-04

The prune in steps (`1a27c77`) ran through the working hours of 4 December, a
Friday with light ingest at the site: eight passes from 07:34 to 14:36 UTC took
67 to 129 seconds each, the longest step 6.2 to 8.4 seconds, and the hourly
peak of `fortilens_accounting_processing_lag_seconds` stayed at 0.59 to 0.66
minutes. No error or failed prune was logged.

`fcb0a9b`, the fixes of a full review of the branch, was then installed as
release candidate rc.8 at 17:01 UTC, and `02d1e53`, the fixes a second review
of those fixes found, as rc.9 at 22:18 UTC, both with
`sudo ./install.sh --upgrade` on the same test installation. Both upgrades
finished without error. After rc.9 every container was up and the portal and
accounting containers healthy; the health endpoint, People and Websites for
today and the week, a chosen person and a chosen website, and Live usage all
answered (the week's Websites in 1.4 seconds, the rest in under 0.3 seconds);
the console answered on its HTTPS address and refused its API and login page
without a password (401); its certificate is valid until November 2027; and
the services logged no error in the first minutes. The processing lag was
13 seconds, with a peak of 20 seconds over the 15 minutes after the upgrade.

Checks on `02d1e53`: Ruff, formatting, the repository check and the frontend
script check passed. Of 898 unit tests, with Node.js for the report page
tests, only `test_installer_flow_matches_the_recorded_results` failed, in its
11 scenarios: it fails the same way on `main` on a host that has a FortiLens
helper key of its own, as this test server does. `tools/release.py build` and
`verify` passed for v0.7.4-rc.9 (243 files in the full archive, 28 in the
portable one). 35 mutations of the mail password binding were each caught by
at least one test. Eight review rounds of the mail password changes, each by
three independent reviewers, converged on recording which mail server the
stored password was entered for, instead of inferring it; the last round
found nothing. A separate review of the other changes found that in Recent
5 minutes the Websites and People titles kept the previous selection and Clear
did nothing; this predated the branch and was fixed with tests.

Not verified: a pass in steps with busy ingest and heavy deletion on a
working day; the demo browser check, left to CI; and rolling back an older
plan than the latest from the history, which can still leave a later plan's
mail password for the accounting service to send to the restored mail server
(it predates the branch and is not changed here).

## Hourly prune on a busy working day, 2026-12-06

Sunday 6 December was a working day with busy ingest, and the passes removed
the busiest hours of the Thursday before (ledger retention is three days
there), so this covers the busy ingest and heavy deletion that the records
above left unverified. Read afterwards from the hourly maxima of the prune and
lag metrics in Prometheus on the same test installation, still running
`02d1e53` (rc.9). Prune time is the time the last pass spent in its steps,
without the batches stored between them, so an hour's row can show the pass of
the hour before.

| Hours (UTC) | Prune time | Longest step | Lag peak per hour |
|---|---|---|---|
| 21:00 (5 Dec) to 07:00 | 24 to 35 s | 3.8 to 6.3 s | 0.59 to 0.61 min |
| 07:00 to 17:00 | 85 to 103 s | 6.0 to 10.7 s | 0.62 to 0.75 min |
| 17:00 to 21:00 | 11 to 40 s | 3.8 to 5.8 s | 0.60 to 0.66 min |

The longest step reached 10.7 s, slightly over the 10-second budget: the budget
is checked between pieces of work, and a step's time also counts the wait for
the engine lock and, for the last step, handing freed space back. The service
logged no failed prune that day. It logged one failed poll,
`accounting_poll_failed code=accounting_storage_unavailable`, at 11:27 UTC
(and one more since rc.9, at 00:18 UTC on 5 December); the lag peak of that
hour was 0.69 min, so the next polls went on.

Not verified: what made those two polls fail; a pass over a backlog of several
hours; and a step that fails on live traffic.

## What made the accounting polls fail, 2026-12-22

The two failed polls recorded above were part of a pattern: 27 on the same test
installation from 5 to 17 December. A build that also logs the SQLite result ran
there from 17 December, 22:52 UTC. All ten failures it logged by 22 December
read `phase=metadata detail=SQLITE_MISUSE/InterfaceError`.

The accounting worker read one state value without the engine lock while the
alert thread used the same connection. In an isolated container (Python 3.12.16,
SQLite 3.46.1), two threads reading that table over one connection, one of them
without the lock, gave in 8 seconds 4,022 such errors and 50,579 reads that
returned the other thread's row without any error. With both under the lock,
325,623 reads were all correct. `tests/test_store_lock.py` fails on the earlier
code, with the same log line, and passes with the fix.

Not verified: whether a wrong value was ever read on the installation. It would
leave no trace in the log.
