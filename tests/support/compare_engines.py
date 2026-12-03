"""Feed identical records to two accounting implementations and compare every table.

For reviewing changes that must not change results. Both engines get the same
batches in the same order, each in its own new database. Then every table is
compared, read directly with SQL: the summary tables (daily, app_daily,
site_daily, person_daily, quality, device_profile, app_catalog, session_site),
the durable state, the whole ledger and each ingest() result. Ledger rows are
keyed by event uid, without surrogate ids; facts of every classification are
included (BASELINE_ANCHOR and non-Internet ones too), compact facts as
{event uid: (classification, details)}. Never point --output at an installation.

Input is one of:
  --long-sessions N  long sessions with cumulative counters and short-session
                     noise (benchmark_long_sessions.py), pre-aged by --age-events
  --synthetic D:S:L:M  D devices with S sessions each that close after --lifetime
                     minutes and L local records each, for M minutes (benchmark_scale.py)
  --records FILE     JSON lines {"timestamp_ns": ..., "line": ...} exported from Loki,
                     in timestamp order

Batches are overlapping time windows, as the service polls Loki: each reads the
records received in [checkpoint - overlap, checkpoint + window) and the checkpoint
then advances by the window (--window-seconds 120, --overlap-seconds 30). With
--window-seconds 0, --records and --synthetic are fed --batch records at a time.
--prune-every N prunes after every N batches with the checkpoint as now, as the
service does hourly, and --reopen-every N closes and reopens both stores.
--old-set/--new-set NAME=PYTHON_LITERAL change one engine's module setting.

An engine with Store.prune_step prunes a pass in steps of PRUNE_STEP_ROWS rows,
all at once unless --prune-between: then a prune takes one step, and one more
follows each later batch until the pass is done, as the service runs them. An
engine without prune_step prunes at once, so compare two engines that both have
it there; --new-set PRUNE_STEP_ROWS=37 alone checks small steps against the
single-transaction prune of an older engine.

Every table is also compared after every --check-every batches (default 1; 0
compares only at the end), because deriving a session again in full later can
repair a wrong fact an earlier batch wrote.

A difference prints table names and hashes of the differing keys (and the first
batch after which a table differed), never rows, and exits 1. Base against a
branch, with and without its new path:

    git worktree add ../fortilens-base <base commit>
    python tests/support/compare_engines.py --old ../fortilens-base/portable \\
        --new portable --output /tmp/compare-1 --long-sessions 24 \\
        --age-events 320,350 --interval-seconds 300 --short-sessions 40 \\
        --windows 100 --close-every 40 --websites --prune-every 30 --ledger-days 1 \\
        --reopen-every 25 --new-set TAIL_MIN_EVENTS=None

The history of --age-events 320 at --interval-seconds 300 reaches 27 hours back,
so --ledger-days 1 cuts through the long sessions and pruning anchors them. The
last prune leaves 10 batches in which they log again. coverage.derivations
counts warm appends: sessions the open store already derived, with no prune or
reopen since, that gain only later records. Only those can take a path that
derives just the new records, so keep them well above 0 (and after_a_prune
too): prune and reopen far less often than each long session logs. Pruning or
reopening every 10 or 7 batches with a 900-second interval leaves none after
the first few batches.
"""

import argparse
import functools
import hashlib
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))
import benchmark_long_sessions as synthetic  # noqa: E402
from test_accounting import CONFIG, INVENTORY  # noqa: E402

NS = synthetic.NS
# Records a session must already hold before a store may derive only its new
# ones, as the planned incremental path does (TAIL_MIN_EVENTS).
TAIL_EVENTS = 16
VOLATILE_STATE = {"contract", "delivery_max_ns", "storage_format"}
# Ledger rows by event uid. Surrogate ids are not results: deriving a session
# again gives its facts new ids.
BY_EVENT_UID = {
    "compact_events": "SELECT uid,session,stamp,delivery_uid,record_ns,strong_time,details "
    "FROM compact_events",
    "compact_facts": "SELECT e.uid,f.classification,f.details FROM compact_facts f "
    "JOIN compact_events e ON e.id=f.event_id",
}


def short_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def plain(value):
    return value.hex() if isinstance(value, bytes) else value


def snapshot(store, results):
    """Every table as {key: hash of the rest of the row}, keys being primary keys."""
    db = store.db
    tables = {"ingest_results": {str(i): short_hash(r) for i, r in enumerate(results)}}
    names = [
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
    ]
    for name in names:
        if name in BY_EVENT_UID:
            query, width = BY_EVENT_UID[name], 1
        else:
            columns = list(db.execute('PRAGMA table_info("' + name + '")'))
            key = [c[1] for c in sorted(columns, key=lambda c: c[5]) if c[5]]
            rest = [c[1] for c in columns if c[1] not in key]
            query = "SELECT " + ",".join('"' + c + '"' for c in key + rest) + ' FROM "' + name + '"'
            width = len(key) or len(columns)
        rows = {}
        for row in db.execute(query):
            values = [plain(value) for value in row]
            if name == "state" and values[0] in VOLATILE_STATE:
                continue
            key = json.dumps(values[:width])
            while key in rows:  # Only a table without a primary key repeats a key.
                key += "+"
            rows[key] = hashlib.sha256(json.dumps(values[width:]).encode()).hexdigest()[:32]
        tables[name] = rows
    return tables


def coverage(store):
    """Counts that show what the input exercised (anchors, pruning); never rows."""
    if store.storage_format == "compact":
        rows = store.db.execute("SELECT classification,count(*) FROM compact_facts GROUP BY 1")
        classes = {json.loads(name): count for name, count in rows}
    else:
        rows = store.db.execute(
            "SELECT json_extract(payload,'$.classification'),count(*) FROM facts GROUP BY 1"
        )
        classes = {name: count for name, count in rows}
    return {
        "fact_classifications": dict(sorted(classes.items())),
        "ledger_floor_ns": store.state("ledger_floor_ns"),
        "sites_linked": store.db.execute("SELECT count(*) FROM session_site").fetchone()[0],
    }


# How a writer that reports it derived sessions, summed over batches.
DERIVE_COUNTS = ("tail", "full", "fallback", "footprints_built")


def add_counts(total, counts):
    """Add nested counts into total."""
    for name, value in counts.items():
        if isinstance(value, dict):
            add_counts(total.setdefault(name, {}), value)
        else:
            total[name] = total.get(name, 0) + value


class Appends:
    """Counts the session derivations an incremental path could take.

    Read from the ledger's own event inserts, so it is the same for every engine.
    A warm append is a session that this open store derived before, with no
    prune or reopen since, that already holds TAIL_EVENTS records and gains only
    later ones; those after a prune extend sessions that pruning may have
    anchored. A store forgets what it derived when it reopens, and pruning may
    change a session, so with no warm appends a run never exercises such a path.
    """

    def __init__(self, module):
        self.held, self.last, self.warm, self.pruned, self.inserted = {}, {}, set(), set(), []
        self.counts = dict.fromkeys(("warm_appends", "after_a_prune", "other"), 0)
        storage = module.open_ledger.__globals__
        for name in ("CompactLedger", "LegacyLedger"):
            ledger = storage[name]
            ledger.insert_event = self.watched(ledger.insert_event)

    def watched(self, insert_event):
        @functools.wraps(insert_event)
        def wrapper(ledger, event):
            new = insert_event(ledger, event)
            if new:
                self.inserted.append((event["session"], event["event_ns"]))
            return new

        return wrapper

    def settle(self):
        """Count the sessions the batch just ingested added records to."""
        added = defaultdict(list)
        for session, stamp in self.inserted:
            added[session].append(stamp)
        self.inserted.clear()
        for session, stamps in added.items():
            held = self.held.get(session, 0)
            if session in self.warm and held >= TAIL_EVENTS and min(stamps) > self.last[session]:
                self.counts["warm_appends"] += 1
                self.counts["after_a_prune"] += session in self.pruned
            else:
                self.counts["other"] += 1
            self.held[session] = held + len(stamps)
            self.last[session] = max(self.last.get(session, stamps[0]), *stamps)
            self.warm.add(session)

    def cool(self, pruned=False):
        """The store reopened or pruned: no session counts as derived before."""
        self.warm.clear()
        if pruned:
            self.pruned.update(self.held)


def compare(old, new, limit=5):
    """Per table: rows, a content hash and, when different, hashes of differing keys."""
    report, identical = {}, True
    for table in sorted(set(old) | set(new)):
        a, b = old.get(table, {}), new.get(table, {})
        entry = {
            "rows": len(b),
            "identical": a == b,
            "sha256": short_hash("\n".join(k + "\t" + v for k, v in sorted(b.items()))),
        }
        if a != b:
            identical = False
            groups = {
                "only_old": sorted(a.keys() - b.keys()),
                "only_new": sorted(b.keys() - a.keys()),
                "changed": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
            }
            entry["old_rows"] = len(a)
            for group, keys in groups.items():
                entry[group] = len(keys)
                entry[group + "_key_hashes"] = [short_hash(k) for k in keys[:limit]]
        report[table] = entry
    return report, identical


def capped(records, checkpoint, size):
    for offset in range(0, len(records), size):
        yield records[offset : offset + size], checkpoint


def time_windows(records, window, overlap, size):
    """(batch, checkpoint) per poll over records in timestamp order; empty polls skipped."""
    pending, checkpoint, last = [], None, None
    for record in records:
        stamp = int(record["timestamp_ns"])
        if last is not None and stamp < last:
            raise SystemExit("Records are not in timestamp order; use --window-seconds 0")
        last = stamp
        if checkpoint is None:
            checkpoint = stamp
        while stamp >= checkpoint + window:
            yield from capped(pending, checkpoint + window, size)
            checkpoint += window
            pending = [r for r in pending if int(r["timestamp_ns"]) >= checkpoint - overlap]
            if not pending:
                checkpoint += (stamp - checkpoint) // window * window
        pending.append(record)
    if pending:
        yield from capped(pending, checkpoint + window, size)


def count_batches(records, size):
    pending = []
    for record in records:
        pending.append(record)
        if len(pending) == size:
            yield pending, pending[-1]["timestamp_ns"]
            pending = []
    if pending:
        yield pending, pending[-1]["timestamp_ns"]


def feed(module, folder, inventory, args, setup, batches):
    """Ingest everything into a new store; prune and reopen as asked. Returns the
    snapshot, records and batches fed, seconds spent in ingest and prune, coverage
    counts and a hash of every table after every --check-every batches. Coverage
    also gives how the writer derived sessions, where it reports that."""
    path = Path(folder) / "usage.sqlite"
    appends = Appends(module)

    def opened():
        return synthetic.open_store(module, path, inventory, args.websites, args.storage_format)

    store = opened()
    results, checks, spent, count, number = [], [], 0.0, 0, 0
    derive = {}
    # A pass under way between batches (--prune-between), and the steps taken.
    pruning, steps = False, 0
    days = (args.ledger_days, args.summary_days)

    def step(now=0):
        nonlocal steps
        steps += 1
        return not store.prune_step(now, *days)

    try:
        for batch in setup():
            # Pre-aged history: fed first, untimed.
            results.append(json.dumps(store.ingest(batch), sort_keys=True))
            appends.settle()
        for batch, checkpoint in batches():
            started = time.perf_counter()
            results.append(json.dumps(store.ingest(batch, checkpoint=checkpoint), sort_keys=True))
            spent += time.perf_counter() - started
            appends.settle()
            done = getattr(store, "last_derive", None) or {}
            add_counts(derive, {k: v for k, v in done.items() if k in DERIVE_COUNTS})
            count, number = count + len(batch), number + 1
            if pruning:
                started = time.perf_counter()
                pruning = step()
                spent += time.perf_counter() - started
                appends.cool(pruned=True)
            if args.prune_every and number % args.prune_every == 0:
                started = time.perf_counter()
                if args.prune_between and hasattr(store, "prune_step"):
                    while pruning:
                        pruning = step()
                    pruning = step(int(checkpoint))
                else:
                    store.prune(int(checkpoint), *days)
                spent += time.perf_counter() - started
                appends.cool(pruned=True)
            if args.reopen_every and number % args.reopen_every == 0:
                store.close()
                store = opened()
                appends.cool()
            if args.check_every and number % args.check_every == 0:
                # Untimed. A later full derivation can repair an earlier wrong
                # fact, so the end state alone would not show it.
                checks.append(short_hash(json.dumps(snapshot(store, ()), sort_keys=True)))
        while pruning:
            # The last pass ends before the final comparison.
            pruning = step()
        found = {**coverage(store), "derivations": appends.counts}
        if derive:
            found["derive"] = derive
        if steps:
            found["prune_steps"] = steps
        return snapshot(store, results), count, number, spent, found, checks
    finally:
        store.close()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--old", required=True, help="portable/ directory of the reference implementation"
    )
    parser.add_argument(
        "--new", required=True, help="portable/ directory of the changed implementation"
    )
    parser.add_argument("--output", required=True, help="Empty directory for the two databases")
    parser.add_argument("--synthetic", help="DEVICES:SESSIONS:LOCALS:MINUTES")
    parser.add_argument(
        "--lifetime", type=int, default=5, help="Minutes a --synthetic session stays open"
    )
    parser.add_argument("--records", help="JSON lines exported from Loki, in timestamp order")
    synthetic.add_traffic_arguments(parser, long_sessions=0, short_sessions=40, windows=30)
    parser.add_argument(
        "--batch",
        type=int,
        default=30000,
        help="Most records per ingest call (the service reads at most 30,000 per poll)",
    )
    parser.add_argument("--storage-format", choices=("compact", "legacy"), default="compact")
    parser.add_argument(
        "--websites",
        action="store_true",
        help="Count websites from the first record on (websites_since_ns=0)",
    )
    parser.add_argument(
        "--prune-every",
        type=int,
        default=0,
        metavar="N",
        help="Prune after every N batches, with the batch's checkpoint as now",
    )
    parser.add_argument(
        "--prune-between",
        action="store_true",
        help="Prune in steps, one after each batch, where the engine has Store.prune_step",
    )
    parser.add_argument("--ledger-days", type=int, default=3, help="Ledger days kept by prune")
    parser.add_argument("--summary-days", type=int, default=400, help="Summary days kept by prune")
    parser.add_argument(
        "--reopen-every",
        type=int,
        default=0,
        metavar="N",
        help="Close and reopen both stores after every N batches",
    )
    parser.add_argument(
        "--check-every",
        type=int,
        default=1,
        metavar="N",
        help="Also compare every table after every N batches (default 1; 0: only at the end)",
    )
    for name in ("old", "new"):
        parser.add_argument(
            "--" + name + "-set",
            action="append",
            type=synthetic.setting,
            default=[],
            metavar="NAME=LITERAL",
            help="Set a module setting of the " + name + " engine; repeatable",
        )
    parser.add_argument("--inventory", help="Interface inventory JSON for real records")
    parser.add_argument(
        "--config", help="Accounting config JSON for real records (timezone, WAN, source)"
    )
    args = parser.parse_args()
    synthetic.check_traffic_arguments(parser, args)
    if sum((bool(args.long_sessions), bool(args.synthetic), bool(args.records))) != 1:
        parser.error("Give exactly one of --long-sessions, --synthetic and --records")
    if args.long_sessions and args.window_seconds < 1:
        parser.error("--long-sessions needs --window-seconds of at least 1")
    if not 1 <= args.batch <= 30000 or args.lifetime < 1:
        parser.error("--batch must be within 1..30000 and --lifetime at least 1")
    if min(args.prune_every, args.reopen_every, args.check_every) < 0:
        parser.error("--prune-every, --reopen-every and --check-every must not be negative")
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("--output must be empty")
    inventory = json.loads(Path(args.inventory).read_text()) if args.inventory else INVENTORY
    if args.config:
        CONFIG.update(json.loads(Path(args.config).read_text()))

    if args.long_sessions:
        model = synthetic.Traffic.from_args(args)

        def setup():
            return model.history(args.batch)

        def batches():
            for number in range(args.windows):
                yield from capped(*model.poll(number), args.batch)

    else:

        def setup():
            return ()

        if args.synthetic:
            import benchmark_scale

            devices, sessions, locals_per_device, minutes = (
                int(x) for x in args.synthetic.split(":")
            )

            def records():
                for tick in range(minutes):
                    rows = benchmark_scale.minute(
                        devices, sessions, args.lifetime, tick, locals_per_device
                    )
                    yield from sorted(rows, key=lambda row: row["timestamp_ns"])

        else:

            def records():
                with open(args.records, encoding="utf-8") as stream:
                    for line in stream:
                        if line.strip():
                            yield json.loads(line)

        def batches():
            if args.window_seconds:
                window, overlap = args.window_seconds * NS, args.overlap_seconds * NS
                return time_windows(records(), window, overlap, args.batch)
            return count_batches(records(), args.batch)

    results = {}
    for name in ("old", "new"):
        module = synthetic.load_engine(getattr(args, name), "accounting_" + name)
        option = "--" + name + "-set"
        synthetic.apply_settings(module, getattr(args, name + "_set"), parser.error, option)
        (output / name).mkdir()
        results[name] = feed(module, output / name, inventory, args, setup, batches)
    old, new = results["old"], results["new"]
    tables, identical = compare(old[0], new[0])
    # Batches after which some table differed, though the end state may agree.
    pairs = zip(old[5], new[5])
    differed = [(i + 1) * args.check_every for i, (a, b) in enumerate(pairs) if a != b]
    identical = identical and not differed and len(old[5]) == len(new[5])
    report = {
        "records": new[1],
        "batches": new[2],
        "old_seconds": round(old[3], 2),
        "new_seconds": round(new[3], 2),
        "speedup": round(old[3] / new[3], 2) if new[3] else None,
        "settings": {
            name: {key: repr(value) for key, value in getattr(args, name + "_set")}
            for name in ("old", "new")
        },
        "coverage": new[4],
        "checks": {
            "batches_checked": len(new[5]),
            "batches_different": len(differed),
            "first_different_batch": differed[0] if differed else None,
        },
        "tables": tables,
        "identical": identical,
    }
    print(json.dumps(report, indent=2))
    sys.exit(0 if identical else 1)


if __name__ == "__main__":
    main()
