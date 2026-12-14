# Stateful received-log accounting

The new engine complements Loki; it does not replace the raw store or certify unseen traffic. It keeps an allowlisted SQLite event ledger, session baselines and transactional per-day/device/VLAN summaries. Whole-day historical reports read summaries rather than repeatedly parsing raw logs. This is an optional migration, not an automatic reset of existing Grafana/Loki data.

## Accounting contract

- Outbound internal-origin forward traffic only. Explicit log/interface roles and confirmed Internet interfaces establish direction; internal/inter-VLAN traffic is excluded. Unknown direction remains visible evidence, not guessed Internet usage. For these sessions sent bytes are upload, and received bytes are download.
- Valid directional deltas take priority, including zero. A malformed delta never falls back to a cumulative counter. A closing counter may contribute only its increase from a known baseline, or an end-only session whose supplied duration is contained within one local day. Unsafe end-only counters remain pending; they are not added to the assigned total.
- A persistent device identity requires a usable MAC. `srcmac` is available when `mastersrcmac` is absent. IP/session identities require compatible session-start evidence and remain explicitly unverified. Otherwise each observation has its own identity. IP and hostname alone never establish a persistent physical device.
- Each exact VDOM/source-interface key maps through the existing normalized interface inventory. Missing/conflicting metadata is unknown; IP subnets and interface names never imply VLAN membership. Metadata collected after a historical record cannot establish that record's historical VLAN. Evidence is frozen per event so later inventory refreshes cannot rewrite earlier mappings silently.
- Event IDs include source scope, allowlisted event fields and FortiGate event time where available. A repeated transport delivery cannot add bytes twice. Missing stable event time weakens replay evidence and is flagged. Different indistinguishable real events cannot be perfectly separated without source event identity.
- Late records inside the retained ledger recompute affected sessions and replace prior contributions transactionally. Checkpoints commit with ingestion. Older-than-ledger arrivals are explicit rejections; they cannot recount retained summaries. Retention preserves an open-session baseline without contributing its bytes again.
- Calendar days start at midnight in the accounting timezone. The default, `fortigate`, follows the FortiGate clock: every log carries its UTC offset (`tz`), the first one sets the offset, and a later change applies from the next local day, so days already counted keep their boundaries and only the day a change takes effect is shorter or longer. The offset never enters an event identity. A fixed IANA zone or UTC can be chosen instead. Engine intervals are **[start,end)**, with the exact start included and exact end excluded; the legacy Loki tables use their documented different range convention. Week means today plus the six previous whole calendar days. A fixed zone may switch to `fortigate` going forward; any other timezone or source identity change requires an explicit database rebuild, preventing mixed historical contracts.

## Long-lived sessions

A session's facts depend on its earlier records: byte counters are cumulative,
and a reset, a close or a new MAC address changes how later records count. So
when a batch adds records to a session, the writer takes the session's facts
out of the summary rows, derives every retained event of the session again in
time order and adds the facts back. For short sessions that is cheap. A
connection that stays open for a day and logs every few minutes, such as a
push-notification channel, would make that work grow with its age on every
batch.

Derivation is a left fold over the session's events in time order: only seven
values pass from one event to the next. So when every new event sorts after
every retained one, the old events derive to the same facts again, and only
the new ones need deriving. After deriving a session in full, the writer keeps
a footprint of it in memory when it has at least `TAIL_MIN_EVENTS` (16)
retained events: the fold's end state, the summary rows its facts alone make,
and the few label effects that can fire again (the newest application risk and
device profile at a tie, the catalog names it sets, the earliest labelled and
named record). At most 8,192 footprints and 32 MiB in all are kept, the least
recently used dropped first. The next batch then derives only the new events
and applies, in closed form, exactly what taking the old facts out and adding
them back would do to each summary row. Stored facts, summary rows and state are byte for byte
those of the full derivation. The one difference: old facts keep their row ids
instead of being inserted again, so facts with the very same stamp can be read
in another order in partial-day reports; no total depends on that order. In a
compact database still holding version-1 fact rows, those rows also keep their
stored encoding where the full path could rewrite them as version 2; they
decode to the same values.

A session is derived in full instead, as before, when any condition does not
hold: it has no footprint (the first batches after a restart, or fewer than 16
events), a new record does not sort after its retained ones, it was just linked
to a website, it would pass `SESSION_EVENTS_LIMIT`, its new events are not
exactly the batch's, a summary row no longer holds its counted facts or lacks
a field the full derivation reads, or its footprint would be too large.
Footprints are dropped when a batch fails, when the FortiGate's zone timeline
changes, when [pruning](#pruning) changes the session, and when another database
connection commits. `last_batch.derive` in the service state counts tail and
full derivations, why each fell back, and the footprints held and their size.
`TAIL_MIN_EVENTS = None` turns the tail path off. Any change to `_rollup`,
`_app_rollup`, `_site_rollup`, `_person_rollup` or the `_remember_*` methods
must keep `tests/test_accounting_incremental.py` passing: it compares the
closed form with the literal take-out-and-add-back for every summary table.

## Pruning

Every hour, and before the first batch after a restart, the writer prunes
what left the retention: ledger records, facts, deliveries and skipped records
older than the checkpoint less the ledger retention (the floor), and summary
rows older than theirs. An open session keeps its last record before the floor
as a baseline anchor. A pass runs in steps (`Store.prune_step`), each its own
transaction of about `PRUNE_STEP_ROWS` (20,000) rows; the service also stops a
step after about 10 seconds and stores a batch before the next one. Both limits
are checked between pieces of work (one session, or one page), so a step can
run over either. The first step raises `ledger_floor_ns` to the floor, so from
then on reports refuse ranges before it and records older than it are rejected,
as after a whole prune. Each step stores where it stopped (`prune_pass` in the
state table), and a restart continues the pass.

Sessions are pruned in the order of their first record before the floor, read
through the event-time index from the previous pass's floor: every older record
is an anchor an earlier pass kept, because records older than the floor are not
ingested. A session left without records loses its website links with them.
Then the pass deletes the remaining old links of sessions without records, the
facts that deriving a session in full gave earlier anchors, old deliveries and
skipped records, and last the summary rows, in pages of `PRUNE_PAGE` (512)
rows. Once every step has run, the database is as the earlier single-transaction
prune leaves it; `tests/test_accounting_prune.py` keeps that code as its oracle.
A batch between steps may still derive a session from records the pass has not
reached yet, as a batch before a whole prune would. A session whose records or
facts a step changes loses its footprint and is derived in full again. A
legacy-format ledger has no event-time index and prunes a pass in one step.
The metrics `fortilens_accounting_prune_pending`,
`fortilens_accounting_prune_seconds` and
`fortilens_accounting_prune_longest_step_seconds` show a pass under way, how
long the last one took in all and its longest step.

## Report reads during collection

File-backed installations use a separate read-only SQLite connection and a short
WAL snapshot for each report. Devices, VLAN aggregates, processing checkpoints
and device histories in one response come from the same committed snapshot.
Readers do not take the ingestion lock or expose unfinished transactions. The
writer retains its existing atomic ingestion/replay/late-arrival behavior.
Legacy databases keep their schema; an explicit verified offline copy can select
the [optional compact representation](COMPACT_ACCOUNTING.md). In-memory fixtures
retain their single-connection compatibility path.

Repeated identical requests can reuse up to four immutable report results of at
most 2 MiB each. Keys include the committed database version, exact period bounds,
filters and history selection; any committed database change invalidates reuse,
including pruning or metadata updates without checkpoint advancement. Runtime
failure/lag evidence is refreshed independently. Existing indexes provide separate
first/last fact lookups; unchanged diagnostics avoid repeated ledger scans.
The last-delivery timestamp is also maintained as optional derived state in the
same ingestion/pruning transaction. The writer rebuilds it from retained delivery
rows on startup, and legacy read-only snapshots fall back to the original query.
This removes a full delivery-ledger scan from first reports after each commit;
it adds no table/index and changes no byte contributions or delivery rows.

The managed console may reuse a report for up to five seconds while navigating
between Device usage and VLAN analytics. This cache lives only in its current
authenticated parent page, is bounded to two 2 MiB entries, and revalidates the
session before a hit. Refresh and filter/period changes request new data. Logout,
revocation and calendar rollover invalidate reuse; displayed bounds remain the
original report bounds. No browser storage or shared proxy cache is introduced.
These optimizations do not establish traffic completeness or eliminate the need
to size the collector for its ingestion rate.

## Application labels

Forward-traffic records keep `app`, `appcat`, `apprisk` and `dstcountry` as
descriptive labels beside the allowlisted accounting fields. Labels never enter
event, delivery or session identities, so a record re-read across an upgrade keeps
its identity and is not counted twice. Byte arithmetic is unchanged: each Internet
fact is attributed to the labels of its own record.

`app_daily` keeps day × device × VLAN × application × category totals beside
`daily`, maintained in the same transaction and recomputed with the session.
Whole days in an Applications report read `app_daily`; partial-day edges read
retained facts and labels, under the same ledger-retention rule as device reports.
Records without an `app` label are unidentified, never guessed. Facts with no
labels at all were recorded before labels were kept: they are reported apart as
`untracked`, and `tracking_started_ns` gives the first labelled event. Protocol-only
labels such as QUIC or `SSL_TLSv1.3` are marked `generic`: FortiGate saw the
protocol, not the application.

`osname`, `srchwvendor` and `devtype` are kept as the latest FortiGate device
detection per endpoint identity in `device_profile`. The profile is descriptive:
it never merges identities or changes a byte value.
The view shows which device used which application; organizations may need an
employee notice before enabling it.

`appid` is kept with the other labels, and `app_catalog` maps each Application
Control ID seen in a labelled Internet record to its latest name, category and
risk. It only names IDs; it never changes totals.

## Websites

Website usage is opt-in (`accounting_websites`). The registrable site name comes
from Application Control and Web Filter logs that share the traffic session key.
The first site seen for a session is kept, and every byte that session
contributes is also added to that site, so website totals are a subset of device
totals and never add bytes. Site rows are kept for 90 days or the summary
retention, whichever is shorter. Details and privacy notes:
[website usage](../operations/WEBSITES.md).

## Live usage

`/api/live` reads FortiGate realtime FortiView statistics by source and by
application through the allowlisted read-only API route
`/api/v2/monitor/fortiview/statistics` (fixed `realtime=true`, bounded row count,
registered VDOM). Rows are kept only when their destination interface is a
confirmed WAN interface. `tx_bandwidth` and `rx_bandwidth` are bits per second
from the source's side, so they are reported as upload and download. Devices are
named from the latest two days of `daily` rows by MAC, then by IP, segments come
from the interface inventory, and application IDs are named from `app_catalog`.
Results are cached for 5 seconds.

Both FortiView requests use `sort_by=bandwidth`: without it FortiView returns rows
in session order, so a bounded page could omit the largest consumers. Pages hold
at most 500 rows; `truncated` reports when the limit was reached. Download and
upload totals and per-link rates come from two readings of
`/api/v2/monitor/system/interface` counters on the WAN interfaces
(`totals_source: INTERFACE_COUNTERS`), so they cover every session. They also
include traffic that no LAN device owns, such as FortiGate updates, SLA probes
and VPN tunnels, so they are usually higher than `listed`, the sum of the
listed devices. A counter that goes backwards gives no rate rather than a guess.

Live figures are FortiGate's estimate of current sessions. They are never added
to recorded totals, never stored, and an unreadable response is an error, not
zero traffic.

## Evidence limits

Assigned bytes follow source event timestamps. A delta interval crossing midnight cannot be allocated to exact packet times from a single record; it is flagged. Missing/invalid contributions, source binding, counter discontinuities, pending counters, mapping uncertainty and weak identities are visible alongside totals. Pending values must never be added to assigned totals as if independently verified traffic.

No received records means unavailable evidence, not zero usage. A received explicit zero remains zero. Processed query coverage, record presence and complete source traffic are different concepts. `traffic_coverage` stays `UNKNOWN`; a successful poll does not prove all FortiGate traffic was logged and delivered.

Raw ledger retention defaults to 3 days (minimum 1). Week, month and year reports read whole days from daily summaries, so they do not depend on old raw records. Full calendar-day summaries can outlive event retention; expired partial-day custom detail is rejected instead of silently returning an incomplete zero. Summary retention is configurable separately. SQLite uses WAL, full synchronous transactions and a small page cache; storage capacity and late-arrival policy still require sizing for the site's log rate.

References: [Fortinet stats fields](https://docs.fortinet.com/document/fortigate/7.2.6/fortios-log-message-reference/20/20-log-id-traffic-stat), [Fortinet forward-session end fields](https://docs.fortinet.com/document/fortigate/7.6.4/fortios-log-message-reference/13/13-log-id-traffic-end-forward), [Fortinet long-lived session intervals](https://docs.fortinet.com/document/fortigate/7.6.6/administration-guide/285753/log-fields-for-long-live-sessions).
