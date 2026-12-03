"""Measure the accounting writer on long-lived sessions with disposable synthetic data.

Never point this at an installation. It creates a new database in a temporary
directory (or --directory) and feeds FortiGate-like forward-traffic records the
way the service does. First every long session's history before measuring
starts is ingested, untimed and session by session, in batches of at most
30,000 records. Then each measured batch is one Loki poll: the records received
in [checkpoint - overlap, checkpoint + window), after which the checkpoint
advances by the window (--window-seconds 120, --overlap-seconds 30).

A long session logs an interim record every --interval-seconds (138 by default)
with cumulative sentbyte/rcvdbyte, the deltas since its previous log, duration,
durationdelta and eventtime, as FortiGate interim traffic logs do.
--age-events sets how many records each long session already has when
measuring starts; a comma-separated list is used in turn. Two long sessions
share each device, so they share daily rows, and on every other device they log
at the same second. Short sessions add noise: one or two records each, half of
them on long-session devices, some without a MAC address, some local
(unsupported) records and some Application Control records naming a website.

Each measured batch prints one JSON line: wall and CPU time, records per second,
ledger event and fact decodes per new event (CompactLedger._decode_event and
_decode_fact are counted), facts inserted and deleted, read and write system
calls and bytes written to storage (Linux only, else null), and the peak
resident memory so far. A summary line follows. Timing is informational, not a CI
threshold. The defaults run in well under a minute.

A run the size of a busy site (about 780 long sessions and 2,300 short sessions
per window: about 3,900 new records every 120 seconds, 4,900 read with the
overlap) belongs in a container with the accounting service's limits
(--cpus 0.5 --memory 512m). Before the writer derives only new records it takes
tens of minutes, and seeding alone takes minutes:

    python tests/support/benchmark_long_sessions.py --long-sessions 780 \\
        --age-events 100,200,400,700,900 --short-sessions 2300 --windows 20

For an age sweep, run it once for each of --age-events 100, 200, 400, 700 and
900. --portable selects the engine (for example a base worktree's portable/
directory) and --set NAME=LITERAL changes one of its module settings, for
example --set TAIL_MIN_EVENTS=None or --set SESSION_EVENTS_LIMIT=500.
--cache-mib sets the writer's SQLite cache (the writer uses 2 MiB).
"""

import argparse
import ast
import functools
import hashlib
import importlib.util
import json
import shutil
import statistics
import sys
import tempfile
import time
from copy import deepcopy
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parents[1]))
from test_accounting import CONFIG, INVENTORY  # noqa: E402

try:
    import resource
except ImportError:  # Windows: peak memory is not reported.
    resource = None

NS = 1000000000
BATCH_LIMIT = 30000
DEFAULT_START = "2026-10-20T23:55:00Z"
INTERIM, CLOSE, LOCAL = "0000000020", "0000000013", "0000000014"
APPS = (
    ("YouTube", "Video/Audio", "elevated", "31077"),
    ("Microsoft.Teams", "Collaboration", "elevated", "43541"),
    ("QUIC", "Network.Service", "low", "40169"),
    ("OpenAI.ChatGPT", "GenAI", "medium", "52618"),
    ("Microsoft.Outlook", "Email", "medium", "15816"),
    ("Windows.Update", "Update", "low", "16009"),
)
SITES = ("video.example.com", "mail.example.net", "www.example.org", "cdn.example.com")
# What a website record shares with its traffic session's records (see normalize).
SESSION_FIELDS = frozenset("devid vd sessionid srcintf srcip srcport dstip dstport proto".split())


def load_engine(portable, name):
    """accounting.py of a portable/ directory as module `name`, with its own storage module."""
    portable = Path(portable).resolve()
    if not (portable / "accounting.py").is_file():
        raise SystemExit("No accounting.py in " + str(portable))
    sys.path.insert(0, str(portable))
    try:
        for module in ("interfaces", "accounting_storage"):
            sys.modules.pop(module, None)
        spec = importlib.util.spec_from_file_location(name, portable / "accounting.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(portable))


def setting(text):
    """argparse type for NAME=PYTHON_LITERAL, for example TAIL_MIN_EVENTS=None."""
    name, equals, literal = text.partition("=")
    if not equals or not name.isidentifier():
        raise argparse.ArgumentTypeError("use NAME=PYTHON_LITERAL, for example LIMIT=None")
    try:
        return name, ast.literal_eval(literal)
    except (ValueError, SyntaxError):
        raise argparse.ArgumentTypeError("not a Python literal: " + literal) from None


def apply_settings(module, settings, error, option="--set"):
    """Set module attributes; an attribute the engine does not have is an error."""
    for name, value in settings:
        if not hasattr(module, name):
            error(option + " " + name + ": this accounting.py has no such setting")
        setattr(module, name, value)


def open_store(module, path, inventory, websites, storage_format="compact"):
    """A writer Store; with websites, sites count from the first record on."""
    config = {**CONFIG, "accounting_websites": websites}
    store = module.Store(path, config, deepcopy(inventory), storage_format=storage_format)
    if websites:
        # As tests/test_accounting_flow.open_store: synthetic records are older
        # than the moment websites were switched on.
        with store.db:
            if store.state("websites_since_ns") != 0:
                store.set_state("websites_since_ns", 0)
    return store


def utc_seconds(text):
    stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Use an explicit UTC offset")
    return int(stamp.timestamp())


def age_list(text):
    try:
        values = [int(part) for part in text.split(",")]
    except ValueError:
        values = []
    if not values or not all(1 <= value <= 20000 for value in values):
        raise argparse.ArgumentTypeError("use 1..20000 events, comma-separated")
    return values


def add_traffic_arguments(parser, *, long_sessions, short_sessions, windows):
    group = parser.add_argument_group("synthetic long sessions")
    group.add_argument(
        "--long-sessions", type=int, default=long_sessions, help="Long sessions, two per device"
    )
    group.add_argument(
        "--age-events",
        type=age_list,
        default=[100, 200],
        metavar="N[,N...]",
        help="Records each long session has before measuring starts, used in turn "
        "(default 100,200)",
    )
    group.add_argument(
        "--interval-seconds",
        type=int,
        default=138,
        help="Seconds between a long session's interim records",
    )
    group.add_argument(
        "--short-sessions", type=int, default=short_sessions, help="Short sessions per window"
    )
    group.add_argument(
        "--close-every",
        type=int,
        default=0,
        metavar="N",
        help="Every fourth long session closes after N records and a new one starts "
        "on its device (default 0: never)",
    )
    group.add_argument("--start", default=DEFAULT_START, help="UTC time the first window starts")
    group.add_argument("--windows", type=int, default=windows, help="Windows of new records")
    group.add_argument(
        "--window-seconds",
        type=int,
        default=120,
        help="How far the checkpoint advances per poll",
    )
    group.add_argument(
        "--overlap-seconds",
        type=int,
        default=30,
        help="How far before the checkpoint each poll reads again",
    )


def check_traffic_arguments(parser, args):
    limits = (
        ("--long-sessions", args.long_sessions, 0, 5000),
        ("--interval-seconds", args.interval_seconds, 1, 86400),
        ("--short-sessions", args.short_sessions, 0, 20000),
        ("--close-every", args.close_every, 0, 100000),
        ("--windows", args.windows, 0, 10000),
        ("--window-seconds", args.window_seconds, 0, 3600),
        ("--overlap-seconds", args.overlap_seconds, 0, args.window_seconds or 3600),
    )
    for option, value, low, high in limits:
        if not low <= value <= high:
            parser.error(option + " must be within " + str(low) + ".." + str(high))
    if args.close_every == 1:
        parser.error("--close-every must be 0 or at least 2")
    try:
        utc_seconds(args.start)
    except ValueError:
        parser.error("--start must be an ISO time with an offset, for example " + DEFAULT_START)


def forward(endpoint, **fields):
    """Fields of a forward-traffic record from a LAN device to the Internet."""
    return {
        "devid": "FG-SYNTHETIC",
        "vd": "root",
        "type": "traffic",
        "subtype": "forward",
        "logid": INTERIM,
        "proto": "6",
        "dstport": "443",
        "dstintf": "uplink-a",
        "srcintfrole": "lan",
        "dstintfrole": "wan",
        **endpoint,
        **fields,
    }


def order(record):
    fields = record["fields"]
    return (record["timestamp_ns"], fields["sessionid"], fields["type"], fields["logid"])


class Traffic:
    """Deterministic synthetic FortiGate traffic; any time range can be generated again.

    Long session slot `s` belongs to device s // 2, so two long sessions share
    each device's daily rows; on even devices both log at the same second. Log
    `n` of a slot is at start + phase + n * interval; n < 0 is the history
    before measuring starts. One log in 89 is lost on the way, so the next one's
    delta is smaller than its counters' change. Every fifth slot (1, 6, ...) is
    linked to a website two logs after measuring starts, while it is counted,
    and every fifth (3, 8, ...) at its first log. Loki receives each record
    `delay` seconds after its eventtime.

    Short sessions start evenly through each window: one or two records each,
    half of them on long-session devices, every seventh without a MAC address,
    every eleventh a local (unsupported) record, and every fifth after an
    Application Control record naming its website.
    """

    def __init__(
        self,
        *,
        start,
        long_sessions,
        ages,
        interval,
        short_sessions,
        window,
        overlap,
        close_every=0,
        delay=2,
    ):
        self.start = utc_seconds(start) if isinstance(start, str) else start
        self.long_sessions, self.ages, self.interval = long_sessions, list(ages), interval
        self.short_sessions, self.window, self.overlap = short_sessions, window, overlap
        self.close_every, self.delay = close_every, delay
        self.long_devices = (long_sessions + 1) // 2
        self.noise_devices = max(1, short_sessions // 2)

    @classmethod
    def from_args(cls, args):
        return cls(
            start=args.start,
            long_sessions=args.long_sessions,
            ages=args.age_events,
            interval=args.interval_seconds,
            short_sessions=args.short_sessions,
            window=args.window_seconds,
            overlap=args.overlap_seconds,
            close_every=args.close_every,
        )

    @staticmethod
    def endpoint(device):
        return {
            "srcip": "10.%d.%d.%d" % (1 + device // 62500, device // 250 % 250, device % 250 + 1),
            "mastersrcmac": "02:00:%02x:%02x:%02x:%02x"
            % tuple(device >> shift & 255 for shift in (24, 16, 8, 0)),
            "srcname": "laptop-%d" % device,
            "srcintf": ("staff", "guests")[device % 2],
            "osname": ("Windows", "Linux", "Android")[device % 3],
            "devtype": ("Computer", "Computer", "Phone")[device % 3],
        }

    def phase(self, slot):
        device = slot // 2
        if device % 2 == 0:
            return device * 37 % self.interval  # Both sessions log at the same second.
        return slot * 53 % self.interval

    def age(self, slot):
        return self.ages[slot % len(self.ages)]

    def link(self, fields, at, site):
        """An Application Control record naming the website of a traffic session."""
        linked = {k: v for k, v in fields.items() if k in SESSION_FIELDS or k == "mastersrcmac"}
        linked.update(
            type="utm",
            subtype="app-ctrl",
            logid="1059028704",
            hostname=site,
            app=fields.get("app", ""),
            eventtime=str(at * NS),
        )
        return {"timestamp_ns": (at + self.delay) * NS, "fields": linked}

    def long_log(self, slot, n):
        """The records of a long session slot's log `n`."""
        device, position = slot // 2, n + self.age(slot)
        generation, index = 0, position
        closing = False
        if self.close_every and slot % 4 == 3:
            generation, index = divmod(position, self.close_every)
            closing = index == self.close_every - 1
        at = self.start + self.phase(slot) + n * self.interval
        app, category, risk, appid = APPS[slot % len(APPS)]
        sent, received = 1000 + slot % 13 * 10, 30000 + slot % 7 * 100
        fields = forward(
            self.endpoint(device),
            sessionid=str((slot + 1) * 1000000 + generation),
            srcport=str(20000 + slot % 40000),
            dstip="198.51.100.%d" % (slot % 250 + 1),
            logid=CLOSE if closing else INTERIM,
            sentbyte=str(sent * (index + 1) + 3 * index * (index + 1) // 2),
            rcvdbyte=str(received * (index + 1) + 25 * index * (index + 1)),
            sentdelta=str(sent + 3 * index),
            rcvddelta=str(received + 50 * index),
            duration=str(5 + index * self.interval),
            durationdelta=str(self.interval if index else 5),
            eventtime=str(at * NS),
            app=app,
            appcat=category,
            apprisk=risk,
            appid=appid,
            dstcountry="Reserved",
        )
        if device % 3 == 0:
            fields["user"] = "user-%d" % device
        records = []
        if (slot % 5 == 1 and n == 2) or (slot % 5 == 3 and position == 0):
            records.append(self.link(fields, at - 1, SITES[slot % len(SITES)]))
        if (slot * 7 + n * 3) % 89:
            records.append({"timestamp_ns": (at + self.delay) * NS, "fields": fields})
        return records

    def short_session(self, number):
        """The records of short session `number`, which starts in window number // count."""
        window, slot = divmod(number, self.short_sessions)
        at = self.start + window * self.window + slot * self.window // self.short_sessions
        on_long = number % 2 == 0 and self.long_devices
        device = (
            number // 2 % self.long_devices
            if on_long
            else self.long_devices + number % self.noise_devices
        )
        endpoint = self.endpoint(device)
        key = {
            "sessionid": str(2000000000 + number),
            "srcport": str(30000 + number % 30000),
            "dstip": "203.0.113.%d" % (number % 250 + 1),
        }
        if number % 11 == 5:
            # Local traffic: counted as unsupported, never stored as an event.
            local = forward(endpoint, **key, subtype="local", logid=LOCAL, duration="1")
            return [{"timestamp_ns": (at + self.delay) * NS, "fields": local}]
        if number % 7 == 3:
            del endpoint["mastersrcmac"]  # An IP_SESSION identity.
        app, category, risk, appid = APPS[number % len(APPS)]
        fields = forward(endpoint, **key, app=app, appcat=category, apprisk=risk, appid=appid)
        if not on_long and number % 4 == 1:
            fields["user"] = "guest-%d" % (number % 50)
        length = 1 + number % 25
        first, second = (300 + number % 700, 2000 + number % 9000), (200 + number % 300, 900)
        records = []
        if number % 5 == 0:
            records.append(self.link(fields, at - 1, SITES[number % len(SITES)]))
        if number % 4 == 0:
            interim = dict(
                fields,
                sentbyte=str(first[0]),
                rcvdbyte=str(first[1]),
                sentdelta=str(first[0]),
                rcvddelta=str(first[1]),
                duration="1",
                eventtime=str(at * NS),
            )
            records.append({"timestamp_ns": (at + self.delay) * NS, "fields": interim})
            close = dict(
                fields,
                logid=CLOSE,
                sentbyte=str(first[0] + second[0]),
                rcvdbyte=str(first[1] + second[1]),
                sentdelta=str(second[0]),
                rcvddelta=str(second[1]),
                duration=str(1 + length),
                durationdelta=str(length),
                eventtime=str((at + length) * NS),
            )
        else:
            close = dict(
                fields,
                logid=CLOSE,
                sentbyte=str(first[0]),
                rcvdbyte=str(first[1]),
                sentdelta=str(first[0]),
                rcvddelta=str(first[1]),
                duration=str(length),
                eventtime=str((at + length) * NS),
            )
        records.append({"timestamp_ns": (at + length + self.delay) * NS, "fields": close})
        return records

    def records_between(self, low, high):
        """Every record received with low <= timestamp_ns < high, in time order."""
        first, last = low // NS - self.delay - 1, -(-high // NS) - self.delay + 1
        found = []
        for slot in range(self.long_sessions):
            base = self.start + self.phase(slot)
            begin = max(-self.age(slot), (first - base) // self.interval)
            for n in range(begin, (last - base) // self.interval + 1):
                found.extend(self.long_log(slot, n))
        if self.short_sessions:
            # A short session's records are within 30 s after its start.
            begin = max(0, (first - 30 - self.start) // self.window)
            for window in range(begin, (last - self.start) // self.window + 1):
                for slot in range(self.short_sessions):
                    found.extend(self.short_session(window * self.short_sessions + slot))
        found = [record for record in found if low <= record["timestamp_ns"] < high]
        found.sort(key=order)
        return found

    def history(self, limit=BATCH_LIMIT):
        """Every long session's records before measuring starts, session by session,
        in batches of at most `limit` records."""
        batch = []
        for slot in range(self.long_sessions):
            records = [r for n in range(-self.age(slot), 0) for r in self.long_log(slot, n)]
            if batch and len(batch) + len(records) > limit:
                yield batch
                batch = []
            while len(records) > limit:
                yield records[:limit]
                records = records[limit:]
            batch.extend(records)
        if batch:
            yield batch

    def poll(self, number):
        """The records of poll `number` and its checkpoint (the end of the window)."""
        checkpoint = (self.start + (number + 1) * self.window) * NS
        low = checkpoint - (self.window + self.overlap) * NS
        return self.records_between(low, checkpoint), checkpoint


def instrument(module):
    """Count ledger decodes, fact inserts and deleted fact rows of an engine."""
    ledger = module.open_ledger.__globals__["CompactLedger"]
    counts = dict.fromkeys(("event_decodes", "fact_decodes", "facts_inserted", "facts_deleted"), 0)

    def counted(name, key):
        original = getattr(ledger, name)

        @functools.wraps(original)
        def wrapper(self, *args, **kwargs):
            counts[key] += 1
            return original(self, *args, **kwargs)

        setattr(ledger, name, wrapper)

    counted("_decode_event", "event_decodes")
    counted("_decode_fact", "fact_decodes")
    counted("insert_fact", "facts_inserted")
    delete = ledger.delete_session_facts

    @functools.wraps(delete)
    def deleting(self, *args, **kwargs):
        before = self.db.total_changes
        try:
            return delete(self, *args, **kwargs)
        finally:
            counts["facts_deleted"] += self.db.total_changes - before

    ledger.delete_session_facts = deleting
    return counts


def peak_rss_mib():
    if resource is None:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def io_counters():
    """This process's I/O counters from Linux /proc/self/io, or None elsewhere."""
    try:
        with open("/proc/self/io", encoding="ascii") as stream:
            return {key: int(value) for key, value in (line.split(":") for line in stream)}
    except (OSError, ValueError):
        return None


def io_delta(before, after, key):
    return after[key] - before[key] if before and after else None


def ratio(count, events):
    return round(count / events, 2) if events else None


def run(module, directory, model, args, counts):
    path = Path(directory) / "usage.sqlite"
    store = open_store(module, path, INVENTORY, args.websites)
    rows = []
    try:
        if args.cache_mib:
            store.db.execute("PRAGMA cache_size=" + str(-1024 * args.cache_mib))
        started, seeded, batches = time.monotonic(), 0, 0
        for batch in model.history():
            store.ingest(batch)
            seeded, batches = seeded + len(batch), batches + 1
        seed = {
            "seed_records": seeded,
            "seed_batches": batches,
            "seed_seconds": round(time.monotonic() - started, 2),
            "peak_rss_mib": peak_rss_mib(),
        }
        print(json.dumps(seed), flush=True)
        for number in range(args.windows):
            records, checkpoint = model.poll(number)
            for offset in range(0, max(len(records), 1), BATCH_LIMIT):
                part = records[offset : offset + BATCH_LIMIT]
                counts.update(dict.fromkeys(counts, 0))
                before = io_counters()
                wall, cpu = time.perf_counter(), time.process_time()
                result = store.ingest(part, checkpoint=checkpoint)
                wall, cpu = time.perf_counter() - wall, time.process_time() - cpu
                after = io_counters()
                new = result["new_events"]
                row = {
                    "window": number,
                    "records": len(part),
                    "new_events": new,
                    "affected_sessions": result["affected_sessions"],
                    "wall_seconds": round(wall, 3),
                    "cpu_seconds": round(cpu, 3),
                    "records_per_second": round(len(part) / wall) if wall else None,
                    "event_decodes_per_new_event": ratio(counts["event_decodes"], new),
                    "fact_decodes_per_new_event": ratio(counts["fact_decodes"], new),
                    "facts_inserted": counts["facts_inserted"],
                    "facts_deleted": counts["facts_deleted"],
                    "read_syscalls": io_delta(before, after, "syscr"),
                    "write_syscalls": io_delta(before, after, "syscw"),
                    "written_bytes": io_delta(before, after, "write_bytes"),
                    "peak_rss_mib": peak_rss_mib(),
                }
                # How the writer derived the sessions, where it reports it, and
                # the memory its kept session footprints take.
                if getattr(store, "last_derive", None) is not None:
                    row["derive"] = store.last_derive
                    prints = store._footprints or {}
                    row["footprints"] = len(prints)
                    row["footprint_kib"] = round(sum(map(len, prints.values())) / 1024)
                rows.append(row)
                print(json.dumps(row), flush=True)
        store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size = sum(p.stat().st_size for p in path.parent.glob(path.name + "*"))
    finally:
        store.close()
    walls = [row["wall_seconds"] for row in rows]
    records = sum(row["records"] for row in rows)
    return {
        "summary": True,
        "synthetic_only": True,
        "accounting_sha256": hashlib.sha256(
            (Path(args.portable) / "accounting.py").read_bytes()
        ).hexdigest()[:16],
        "settings": {name: repr(value) for name, value in args.settings},
        "long_sessions": args.long_sessions,
        "age_events": args.age_events,
        "short_sessions": args.short_sessions,
        "batches": len(rows),
        "records": records,
        "median_wall_seconds": round(statistics.median(walls), 3) if walls else None,
        "max_wall_seconds": max(walls, default=None),
        "records_per_second": round(records / sum(walls)) if sum(walls) else None,
        "database_bytes": size,
        "peak_rss_mib": peak_rss_mib(),
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_traffic_arguments(parser, long_sessions=40, short_sessions=150, windows=6)
    parser.add_argument(
        "--portable",
        default=str(ROOT / "portable"),
        help="portable/ directory of the engine to measure (default: this checkout's)",
    )
    parser.add_argument(
        "--set",
        dest="settings",
        action="append",
        type=setting,
        default=[],
        metavar="NAME=LITERAL",
        help="Set an accounting module setting first; repeatable",
    )
    parser.add_argument("--websites", action="store_true", help="Count websites as well")
    parser.add_argument("--cache-mib", type=int, help="Writer SQLite cache size in MiB")
    parser.add_argument(
        "--directory", help="Empty directory to keep the database; a temporary one is removed"
    )
    args = parser.parse_args()
    check_traffic_arguments(parser, args)
    if args.window_seconds < 1:
        parser.error("--window-seconds must be at least 1")
    if args.cache_mib is not None and not 1 <= args.cache_mib <= 1024:
        parser.error("--cache-mib must be within 1..1024")
    module = load_engine(args.portable, "accounting_benchmark")
    apply_settings(module, args.settings, parser.error)
    counts = instrument(module)
    model = Traffic.from_args(args)
    if args.directory:
        target = Path(args.directory)
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            parser.error("--directory must be empty")
        print(json.dumps(run(module, target, model, args, counts)))
        return
    folder = tempfile.mkdtemp(prefix="fortilens-long-sessions-")
    try:
        print(json.dumps(run(module, folder, model, args, counts)))
    finally:
        shutil.rmtree(folder)


if __name__ == "__main__":
    main()
