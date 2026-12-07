"""Randomized equivalence of the accounting tail path with full re-derivation.

``Store.ingest`` derives only the new records of a session it keeps a footprint
of (the tail path) and derives every other session again in full. Here two
file-backed stores receive the same synthetic steps: a reference with
``TAIL_MIN_EVENTS = None``, which always derives in full, and a candidate with a
small ``TAIL_MIN_EVENTS``. After every step every table must be identical, with
one accepted difference: old facts keep their ``compact_facts.id`` on the tail
path, so compact facts are compared by their event's uid.

The generator covers long sessions with cumulative and delta counters, missing
counters and resets, closes and reuse, IP-only identities, same-second records,
late and replayed records, application, device and person labels, website links
before, during and after traffic, midnight in UTC, in a DST zone and in
FortiGate time with a changing offset, pruning, reopening, injected failures,
commits by another connection and writes on the store's own connection that
``PRAGMA data_version`` cannot see.

Two seeds in three prune as the service does: one ``Store.prune_step`` of a few
rows after each batch until the pass is done, in both stores. After every step
no session the step changed may keep a footprint. ``tests/test_accounting_prune``
checks the steps themselves against the earlier single-transaction prune.

``FORTILENS_TAIL_SEEDS=N`` runs N seeds instead of the default 25. Where Python
has no IANA data (Windows without the tzdata package), seeds in Cairo or Berlin
are skipped, and so are the checks that every path was taken. A failure
names only the seed, the step, the table and short hashes, never stored rows.
All devices, addresses, names and sites are synthetic.
"""

import hashlib
import json
import os
import random
import sqlite3
import sys
import tempfile
import traceback
import unittest
from collections import Counter
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "portable"))
sys.path.insert(0, str(ROOT / "tests"))
import accounting  # noqa: E402
from test_accounting import CONFIG, INVENTORY, zone_available  # noqa: E402

NS = accounting.NS
DAY = 86400 * NS
DEFAULT_SEEDS = 25
SEEDS = int(os.environ.get("FORTILENS_TAIL_SEEDS") or DEFAULT_SEEDS)
# Reproduces one reported seed: FORTILENS_TAIL_FIRST_SEED=55 FORTILENS_TAIL_SEEDS=1.
FIRST_SEED = int(os.environ.get("FORTILENS_TAIL_FIRST_SEED") or 0)
REASONS = ("no_footprint", "not_append", "site_link", "limit", "readback", "precheck")
ZONES = ("UTC", "Africa/Cairo", "Europe/Berlin", "fortigate")
# Each run starts a few hours before a local midnight. Egypt's spring-forward
# day starts at 01:00 local time; Berlin's autumn day has 25 hours.
STARTS = {
    "UTC": "2026-10-20T21:30:00Z",
    "Africa/Cairo": "2026-04-23T19:00:00Z",
    "Europe/Berlin": "2026-10-24T20:00:00Z",
    "fortigate": "2026-11-08T18:00:00Z",
}
OFFSETS = ("+0200", "+0300")
APPS = (
    {"appid": "15832", "app": "ExampleVideo", "appcat": "Video/Audio", "apprisk": "elevated"},
    # The same application ID under a new name.
    {"appid": "15832", "app": "ExampleVideo.Stream", "appcat": "Video/Audio", "apprisk": "high"},
    {"appid": "15832", "app": "ExampleVideo", "appcat": "Video/Audio", "apprisk": "medium"},
    {"appid": "41468", "app": "ExampleChat", "appcat": "Collaboration", "apprisk": "medium"},
    # The same application with another risk, and with none.
    {"appid": "41468", "app": "ExampleChat", "appcat": "Collaboration", "apprisk": "high"},
    {"appid": "41468", "app": "ExampleChat", "appcat": "Collaboration"},
    {"appid": "16354", "app": "ExampleSearch", "appcat": "General.Interest", "apprisk": "low"},
    {"app": "QUIC", "appcat": "Network.Service"},
    {},
)
PROFILES = (
    {"osname": "Windows", "devtype": "Computer", "srchwvendor": "ExampleVendor"},
    {"osname": "Android", "devtype": "Phone"},
    {"srchwvendor": "OtherVendor"},
    {},
)
PEOPLE = (
    {"user": "ann.example"},
    {"user": "Ann.Example"},
    {"unauthuser": "bo.example"},
    {"user": "cy.example", "unauthuser": "bo.example"},
    {},
)
HOSTS = (
    "www.example.com",
    "cdn.example.net",
    "video.example.org",
    "mail.example.co.uk",
    "files.example.com",
)
SUMMARY_KEYS = {
    "app_daily": ("day", "device", "vlan", "app", "category"),
    "daily": ("day", "device", "vlan"),
    "device_profile": ("device",),
    "person_daily": ("day", "device", "vlan", "person"),
    "quality": ("day", "classification"),
    "site_daily": ("day", "device", "vlan", "site"),
}
# State the label bookkeeping only ever moves earlier.
FIRST_STATE = ("applications_first_ns", "people_first_ns")
START = "2026-10-20T12:00:00Z"
# Root pages are left out: they are where a table is stored, not what it holds.
MASTER = "SELECT type,name,tbl_name,sql FROM sqlite_master"


class InjectedFault(Exception):
    """A failure the test injects into the candidate store."""


@contextmanager
def tail_setting(value):
    """TAIL_MIN_EVENTS as one store's call sees it; both stores share the module."""
    saved = accounting.TAIL_MIN_EVENTS
    accounting.TAIL_MIN_EVENTS = value
    try:
        yield
    finally:
        accounting.TAIL_MIN_EVENTS = saved


@contextmanager
def module_limits(values):
    with ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(patch.object(accounting, name, value))
        yield


@contextmanager
def injected(store, method, call):
    """Make `method` of the store (insert_fact: of its ledger) fail on its `call`-th use.

    `_flush_rollups` fails after it has written the summary rows, just before
    the commit. The yielded list is non-empty once the failure was raised.
    """
    target = store.ledger if method == "insert_fact" else store
    original = getattr(target, method)
    fired, calls = [], [0]

    def failing(*args, **kwargs):
        calls[0] += 1
        if calls[0] != call:
            return original(*args, **kwargs)
        if method == "_flush_rollups":
            original(*args, **kwargs)
        fired.append(method)
        raise InjectedFault(method)

    setattr(target, method, failing)
    try:
        yield fired
    finally:
        delattr(target, method)


def open_store(path, config, storage):
    store = accounting.Store(path, config, deepcopy(INVENTORY), storage_format=storage)
    # As tests/test_accounting_flow.open_store: websites count from the start.
    if store.state("websites_since_ns") != 0:
        with store.db:
            store.set_state("websites_since_ns", 0)
    return store


def table_digests(store):
    """A digest of every table; compact facts keyed by their event's uid, not their id."""
    db = store.db
    result = {
        "sqlite_master": hashlib.sha256(
            repr(sorted(tuple(row) for row in db.execute(MASTER))).encode()
        ).hexdigest()
    }
    names = [
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    for name in names:
        if name == "compact_facts":
            rows = [
                repr((bytes(row[0]).hex(), row[1], row[2]))
                for row in db.execute(
                    "SELECT e.uid,f.classification,f.details FROM compact_facts f "
                    "JOIN compact_events e ON e.id=f.event_id"
                )
            ]
            rows.append("rows %d" % db.execute("SELECT COUNT(*) FROM compact_facts").fetchone()[0])
        else:
            rows = [repr(tuple(row)) for row in db.execute('SELECT * FROM "' + name + '"')]
        rows.sort()
        result[name] = hashlib.sha256("\n".join(rows).encode()).hexdigest()
    return result


def short(value):
    return (value or "missing")[:12]


def tamper_spec(rng):
    return (rng.random(), rng.random(), rng.random(), rng.random())


def tamper(db, spec):
    """Change one summary row, site link or first-record state the same way in each store.

    The rows are the same in both stores when this runs, so the same row is
    picked by its position in key order.
    """
    pick_table, pick_row, pick_kind, extra = spec
    names = sorted(SUMMARY_KEYS)
    if pick_table < 0.2:
        table = "state"
    elif pick_table < 0.3:
        table = "session_site"
    else:
        table = names[int((pick_table - 0.3) / 0.7 * len(names))]
    if table == "session_site":
        links = db.execute("SELECT session,site FROM session_site ORDER BY session").fetchall()
        if not links:
            return
        session, site = tuple(links[int(pick_row * len(links))])
        if pick_kind < 0.5:
            db.execute("DELETE FROM session_site WHERE session=?", (session,))
        else:
            moved = "example.net" if site != "example.net" else "example.org"
            db.execute("UPDATE session_site SET site=? WHERE session=?", (moved, session))
        return
    if table == "state":
        # The first labelled or named record: forgotten, or later than it was.
        name = FIRST_STATE[int(pick_row * len(FIRST_STATE))]
        found = db.execute("SELECT value FROM state WHERE key=?", (name,)).fetchone()
        if found is None:
            return
        if pick_kind < 0.5:
            db.execute("DELETE FROM state WHERE key=?", (name,))
        else:
            later = json.dumps(json.loads(found[0]) + DAY)
            db.execute("UPDATE state SET value=? WHERE key=?", (later, name))
        return
    keys = SUMMARY_KEYS[table]
    columns = "records,first_stamp,last_stamp" if table == "quality" else "payload"
    order = ",".join(keys)
    rows = db.execute(
        "SELECT %s,%s FROM %s ORDER BY %s" % (order, columns, table, order)
    ).fetchall()
    if not rows:
        return
    row = tuple(rows[int(pick_row * len(rows))])
    key = tuple(row[: len(keys)])
    where = " WHERE " + " AND ".join(name + "=?" for name in keys)
    if table == "quality":
        kinds = ("delete", "more", "fewer", "earlier", "later", "narrower")
        kind = kinds[int(pick_kind * len(kinds))]
        records, first, last = row[len(keys) :]
        if kind == "delete":
            db.execute("DELETE FROM quality" + where, key)
            return
        # Narrower: the stored bounds no longer cover every counted record.
        middle = first + (last - first) // 2
        values = {
            "more": (records + 1, first, last),
            "fewer": (records - 1, first, last),
            "earlier": (records, first - NS, last),
            "later": (records, first, last + NS),
            "narrower": (records, middle, middle),
        }[kind]
        db.execute("UPDATE quality SET records=?,first_stamp=?,last_stamp=?" + where, values + key)
        return
    value = json.loads(row[len(keys)])
    if table == "device_profile":
        kinds = ("delete", "later", "earlier", "person")
    else:
        kinds = ("delete", "more", "fewer", "later", "earlier", "first", "flag", "unflag")
    kind = kinds[int(pick_kind * len(kinds))]
    if kind == "delete":
        db.execute("DELETE FROM " + table + where, key)
        return
    if kind == "more":
        value["records"] += 1
        value["upload_bytes"] += 7
    elif kind == "fewer":
        value["records"] -= 1
    elif kind in ("later", "earlier") and "event_ns" in value:
        value["event_ns"] += NS if kind == "later" else -NS
    elif kind == "first" and "first_event_ns" in value:
        value["first_event_ns"] -= NS
    elif kind == "person" and "person_ns" in value:
        value["person_ns"] -= NS
    elif kind == "flag" and "flag_counts" in value:
        value["flag_counts"]["test_marker"] = 1
    elif kind == "unflag" and value.get("flag_counts"):
        counts = value["flag_counts"]
        flag = sorted(counts)[int(extra * len(counts))]
        counts[flag] -= 1 + int(extra * 997) % max(1, counts[flag])
    db.execute("UPDATE " + table + " SET payload=?" + where, (json.dumps(value), *key))


class Traffic:
    """A synthetic FortiGate: devices, their connections and the records they log."""

    def __init__(self, rng, zone):
        self.rng = rng
        self.clock = accounting.timestamp_ns(STARTS[zone])
        self.first = self.clock
        self.offset = OFFSETS[0]
        self.devices = [self.device(index) for index in range(rng.randint(3, 5))]
        self.conns = []
        self.serial = 100
        self.held = []  # (batch index, record) delivered late
        self.delivered = []
        for _ in range(rng.randint(3, 6)):
            self.connect()

    def device(self, index):
        rng = self.rng
        # About a third of the endpoints have no MAC address: IP-only identities.
        mac = "" if rng.random() < 0.3 else "02:00:00:00:%02x:%02x" % (rng.randrange(256), index)
        return {
            "mac": mac,
            "macfield": rng.choice(("mastersrcmac", "srcmac")),
            "srcip": "192.0.2.%d" % (10 + index),
            "srcname": "device-%d" % index,
            "srcintf": rng.choice(("staff", "staff", "guests")),
            "profile": dict(rng.choice(PROFILES)),
            "person": dict(rng.choice(PEOPLE)),
        }

    def connect(self):
        rng = self.rng
        self.serial += 1
        device = rng.choice(self.devices)
        self.conns.append(
            {
                "device": device,
                # The address the device had when the connection opened.
                "srcip": device["srcip"],
                # Some connections log another name for the same endpoint.
                "srcname": device["srcname"] + ("-alias" if rng.random() < 0.3 else ""),
                "sessionid": str(self.serial),
                "srcport": str(rng.randrange(1024, 65536)),
                "dstip": "198.51.100.%d" % rng.randrange(1, 255),
                "dstport": rng.choice(("443", "443", "80", "53")),
                "dstintf": "uplink-a" if rng.random() < 0.9 else "uplink-b",
                "dstrole": "wan" if rng.random() < 0.92 else "lan",
                "vd": "root" if rng.random() < 0.95 else "other",
                "subtype": "forward" if rng.random() < 0.96 else "local",
                "rate": rng.choice((0.3, 0.6, 0.9)),
                "app": dict(rng.choice(APPS)),
                "start": None,
                "last": None,
                "sent": 0,
                "rcvd": 0,
                "closed": False,
            }
        )

    def fields(self, conn, logid):
        device = conn["device"]
        fields = {
            "devid": "FG-FIXTURE",
            "vd": conn["vd"],
            "type": "traffic",
            "subtype": conn["subtype"],
            "logid": logid,
            "srcip": conn["srcip"],
            "dstip": conn["dstip"],
            "srcport": conn["srcport"],
            "dstport": conn["dstport"],
            "proto": "6",
            "sessionid": conn["sessionid"],
            "srcintf": device["srcintf"],
            "dstintf": conn["dstintf"],
            "srcintfrole": "lan",
            "dstintfrole": conn["dstrole"],
            "srcname": conn["srcname"],
        }
        if device["mac"]:
            fields[device["macfield"]] = device["mac"]
        if self.rng.random() < 0.9:
            fields["tz"] = self.offset
        return fields

    def traffic(self, conn, at, *, close=False, strong=None, steady=False):
        """One traffic record of `conn` at `at`; `steady` keeps its counters consistent."""
        rng = self.rng
        device = conn["device"]
        fields = self.fields(conn, "0000000013" if close else "0000000020")
        if conn["start"] is None:
            conn["start"] = at - at % NS
        if not steady and rng.random() < 0.03:
            conn["start"] = at - at % NS - rng.randint(0, 20) * NS  # the duration restarts
        if not steady and rng.random() < 0.03:
            conn["sent"] = conn["rcvd"] = 0  # the counters restart
        sent, rcvd = rng.randint(0, 3000), rng.randint(0, 30000)
        conn["sent"] += sent
        conn["rcvd"] += rcvd
        if steady or rng.random() < 0.9:
            fields["duration"] = str(max(0, (at - conn["start"]) // NS))
        roll = 0 if steady else rng.random()
        if roll < 0.8:
            fields.update(sentbyte=str(conn["sent"]), rcvdbyte=str(conn["rcvd"]))
        elif roll < 0.88:
            fields["rcvdbyte"] = str(conn["rcvd"])
        roll = 0 if steady else rng.random()
        if roll < 0.75:
            fields.update(sentdelta=str(sent), rcvddelta=str(rcvd))
        elif roll < 0.8:
            fields.update(sentdelta="n/a", rcvddelta=str(rcvd + 500))
        elif roll < 0.85:
            fields["rcvddelta"] = str(rcvd)
        if conn["last"] is not None and rng.random() < 0.7:
            fields["durationdelta"] = str(max(0, (at - conn["last"]) // NS))
        if device["mac"] and not steady and rng.random() < 0.03:
            fields[device["macfield"]] = "02:00:00:00:ff:%02x" % rng.randrange(256)
        if rng.random() < 0.05:
            # Another name for the same endpoint: rows of one device at one
            # second can then differ in their representative identifiers.
            fields["srcname"] = device["srcname"] + "-renamed"
        if not steady and rng.random() < 0.03:
            fields["dstintfrole"] = "lan"  # one internal record in the session
        if rng.random() < 0.08:
            conn["app"] = dict(rng.choice(APPS))
        fields.update(conn["app"])
        if rng.random() < 0.08:
            fields["apprisk"] = rng.choice(("low", "medium", "high"))
        if rng.random() < 0.6:
            fields.update(device["profile"])
        elif rng.random() < 0.2:
            fields.update(rng.choice(PROFILES))
        if rng.random() < 0.5:
            fields.update(device["person"])
        elif rng.random() < 0.2:
            fields.update(rng.choice(PEOPLE))
        if rng.random() < 0.2:
            fields["dstcountry"] = "Reserved"
        if rng.random() < 0.03:
            device["profile"] = dict(rng.choice(PROFILES))
        if rng.random() < 0.03:
            device["person"] = dict(rng.choice(PEOPLE))
        if strong is None:
            strong = rng.random() < 0.92
        stamp = at + (rng.randint(0, 3) * NS if rng.random() < 0.97 else 400 * NS)
        if strong:
            fields["eventtime"] = str(at)
        event_ns = at if strong else stamp
        conn["last"] = event_ns if conn["last"] is None else max(conn["last"], event_ns)
        if close:
            conn["closed"] = True
        return {"timestamp_ns": stamp, "fields": fields}

    def utm(self, conn, at):
        """An Application Control or Web Filter record naming the site of `conn`."""
        rng = self.rng
        fields = self.fields(conn, "1059028704")
        fields.update(
            type="utm",
            subtype=rng.choice(("app-ctrl", "webfilter")),
            hostname=rng.choice(HOSTS),
            eventtime=str(at),
            **conn["app"],
        )
        return {"timestamp_ns": at + rng.randint(0, 2) * NS, "fields": fields}

    def advance(self, conn, index):
        rng = self.rng
        out = []
        if conn["start"] is None:
            if rng.random() < 0.05:
                out.append(self.utm(conn, self.clock))  # the site before any traffic
            if rng.random() < 0.4:
                out.append(self.traffic(conn, self.clock - rng.randint(0, 30) * NS))
            return out
        if conn["closed"]:
            roll = rng.random()
            if roll < 0.05:
                # The same close logged again, with the same start.
                at = conn["last"] + rng.randint(1, 20) * NS
                out.append(self.traffic(conn, at, close=True, strong=True, steady=True))
            elif roll < 0.09:
                out.append(self.utm(conn, self.clock))  # the site after the traffic
            elif roll < 0.16:
                # A new connection reuses the session number and ports.
                conn.update(start=None, sent=0, rcvd=0, closed=False)
            return out
        if rng.random() < 0.03:
            out.append(self.utm(conn, self.clock))  # the site during the traffic
        if rng.random() >= conn["rate"]:
            return out
        at = self.clock - (rng.randint(1, 40) * NS if rng.random() < 0.2 else 0)
        if at <= conn["last"] and rng.random() < 0.7:
            at = conn["last"] + rng.randint(1, 3) * NS
        if rng.random() < 0.1:
            at += rng.randint(1, NS - 1)
        record = self.traffic(conn, at, close=rng.random() < 0.035)
        if rng.random() < 0.07:
            self.held.append((index + rng.randint(1, 4), record))  # delivered late
        else:
            out.append(record)
        if rng.random() < 0.07:
            out.append(self.traffic(conn, at, strong=True))  # another record of that second
        if rng.random() < 0.03:
            # A record at the session's newest time, delivered in a later batch.
            late = self.traffic(conn, conn["last"], strong=True)
            self.held.append((index + rng.randint(1, 3), late))
        if rng.random() < 0.04:
            # A record of the session's newest second with no duration and fewer
            # bytes, so it sorts before the records already stored at that second.
            early = self.traffic(conn, conn["last"], strong=True, steady=True)
            fields = early["fields"]
            fields.pop("duration", None)
            fields.pop("durationdelta", None)
            fields.update(sentbyte=str(rng.randint(0, 50)), rcvdbyte=str(rng.randint(0, 50)))
            self.held.append((index + rng.randint(1, 3), early))
        return out

    def batch(self, index):
        rng = self.rng
        roll = rng.random()
        if roll < 0.05:
            seconds = 0
        elif roll < 0.2:
            seconds = rng.randint(1, 5)
        elif roll < 0.93:
            seconds = rng.randint(20, 400)
        else:
            seconds = rng.randint(3600, 9 * 3600)
        self.clock += seconds * NS
        if rng.random() < 0.04:
            self.offset = rng.choice(OFFSETS)
        if rng.random() < 0.04:
            # A new address for a device; its later connections use it.
            rng.choice(self.devices)["srcip"] = "192.0.2.%d" % rng.randrange(100, 250)
        if rng.random() < 0.05:
            # A batch that only links a session to a site.
            return [self.utm(rng.choice(self.conns), self.clock)]
        records = [record for due, record in self.held if due <= index]
        self.held = [item for item in self.held if item[0] > index]
        if rng.random() < 0.12 and len(self.conns) < 18:
            self.connect()
        for conn in self.conns:
            records.extend(self.advance(conn, index))
        if self.delivered and rng.random() < 0.1:
            for _ in range(rng.randint(1, 3)):
                again = deepcopy(rng.choice(self.delivered))
                if rng.random() < 0.4:
                    # Read again later: another delivery of the same event.
                    again["timestamp_ns"] += rng.randint(1, 300) * NS
                records.append(again)
        if rng.random() < 0.5:
            rng.shuffle(records)
        self.delivered = (self.delivered + deepcopy(records))[-200:]
        return records


def scenario(seed):
    """One seed's options and steps, the same for each storage format."""
    rng = random.Random(seed)
    zone = ZONES[seed % len(ZONES)]
    limits = {}
    if seed % 4 == 1:
        limits["SESSION_EVENTS_LIMIT"] = rng.randint(4, 20)
    if seed % 5 == 3:
        limits["FOOTPRINT_LIMIT"] = 2
    if seed % 7 == 5:
        limits.update(FOOTPRINT_MAX_ROWS=4, FOOTPRINT_MAX_RUNS=2)
    reopen = {}
    if seed % 6 == 0:
        reopen = {"expected_devid": "FG-FIXTURE"}
    elif zone == "UTC" and seed % 8 == 4:
        reopen = {"accounting_timezone": "fortigate"}
    if seed % 3 != 2:
        # Prunes run as the service runs them: a step, then a batch, until done.
        # Small pages make each phase stop and continue in the middle.
        limits.update(PRUNE_PAGE=2 + seed % 3, SITE_LINK_PAGE=2)
    options = {
        "zone": zone,
        "storages": ("compact", "legacy") if seed % 3 == 2 else ("compact",),
        "tail": 1 + seed % 3,
        "limits": limits,
        # A forward-only contract change made when the stores are reopened.
        "reopen": reopen,
        "prune_rows": None if seed % 3 == 2 else 1 + seed % 5,
    }
    traffic = Traffic(rng, zone)
    insert_at = rng.randint(15, 45) if seed % 5 == 0 else None
    expire_at = rng.randint(20, 50) if seed % 5 == 1 else None
    steps = []
    for index in range(rng.randint(60, 90)):
        roll = rng.random()
        if index == expire_at or (index > 10 and roll < 0.01):
            # Website rows expire after 90 days, while a 100-day ledger keeps
            # their sessions: every site row goes, the sessions stay.
            steps.append(("prune", traffic.clock + 95 * DAY, 100))
        elif index > 5 and roll < 0.045:
            floor = traffic.clock - rng.randint(0, traffic.clock - traffic.first)
            days = rng.randint(1, 3)
            steps.append(("prune", floor + days * DAY, days))
        elif roll < 0.075:
            steps.append(("reopen",))
        elif roll < 0.11:
            steps.append(("external", tamper_spec(rng) if rng.random() < 0.5 else None))
        elif roll < 0.14:
            steps.append(("tamper", tamper_spec(rng)))
        if index == insert_at or (index > 5 and rng.random() < 0.02):
            active = [
                conn
                for conn in traffic.conns
                if conn["start"] is not None and not conn["closed"] and conn["subtype"] == "forward"
            ]
            if active:
                # After every record of the connection, so after the newest event a
                # footprint can describe: the read-back only sees later events.
                conn = rng.choice(active)
                at = max(traffic.clock, conn["last"]) + NS
                steps.append(("insert", traffic.traffic(conn, at, strong=True)))
        fault = None
        if index > 3 and rng.random() < 0.07:
            fault = rng.choice((("insert_fact", rng.randint(1, 6)), ("_flush_rollups", 1)))
        checkpoint = traffic.clock if rng.random() < 0.3 else None
        steps.append(("batch", traffic.batch(index), fault, checkpoint))
    return options, steps


class Pair:
    """A reference store, always deriving in full, and a candidate using the tail path."""

    def __init__(self, test, folder, *, storage="compact", config=None, tail=1, prune_rows=None):
        self.test, self.storage, self.tail = test, storage, tail
        self.config = {**CONFIG, "accounting_websites": True, **(config or {})}
        self.paths = [Path(folder) / "reference.sqlite", Path(folder) / "candidate.sqlite"]
        self.stores = [open_store(path, self.config, storage) for path in self.paths]
        self.derive = {"tail": 0, "full": 0, "footprints_built": 0, "fallback": Counter()}
        self.writes = 0
        self.changed_elsewhere = False
        # Prune in steps of this many rows, one after each batch; None: at once.
        self.prune_rows = prune_rows
        self.pruning = False
        self.prune_steps = 0

    @property
    def ref(self):
        return self.stores[0]

    @property
    def cand(self):
        return self.stores[1]

    def close(self):
        for store in self.stores:
            store.close()

    def compare(self, where):
        expected, actual = table_digests(self.ref), table_digests(self.cand)
        for name in sorted(set(expected) | set(actual)):
            if expected.get(name) != actual.get(name):
                self.test.fail(
                    "%s: table %s differs (reference %s, candidate %s)"
                    % (where, name, short(expected.get(name)), short(actual.get(name)))
                )

    def ingest(self, records, where, *, fault=None, checkpoint=None):
        """Feed one batch to both stores; the candidate may fail once first, then retries."""
        with tail_setting(None):
            expected = self.ref.ingest(deepcopy(records), checkpoint=checkpoint)
        actual = None
        if fault is not None:
            before = table_digests(self.cand)
            with tail_setting(self.tail), injected(self.cand, *fault) as fired:
                try:
                    actual = self.cand.ingest(deepcopy(records), checkpoint=checkpoint)
                except InjectedFault:
                    pass
            if fired:
                # Rolled back: nothing written, nothing staged and no footprint kept.
                after = table_digests(self.cand)
                for name in sorted(set(before) | set(after)):
                    if before.get(name) != after.get(name):
                        self.test.fail("%s: failed batch changed table %s" % (where, name))
                self.test.assertIsNone(self.cand._staged, where)
                self.test.assertFalse(self.cand._footprints, where)
        if actual is None:
            with tail_setting(self.tail):
                actual = self.cand.ingest(deepcopy(records), checkpoint=checkpoint)
        if expected != actual:
            keys = sorted(
                k for k in set(expected) | set(actual) if expected.get(k) != actual.get(k)
            )
            self.test.fail("%s: ingest() results differ in %s" % (where, ", ".join(keys)))
        self.note(where)
        self.compare(where)
        if self.pruning:
            self.prune_step(where + " then a prune step")
        return actual

    def note(self, where):
        """Check the derivation counters of the last batch and add the candidate's up."""
        reference, candidate = self.ref.last_derive, self.cand.last_derive
        self.test.assertEqual(
            (reference["tail"], reference["fallback"], reference["footprints_built"]),
            (0, {}, 0),
            where,
        )
        self.test.assertFalse(self.ref._footprints, where)
        self.test.assertIsNone(self.cand._staged, where)
        held = len(self.cand._footprints)
        self.test.assertEqual(candidate["footprints_held"], held, where)
        self.test.assertLessEqual(held, accounting.FOOTPRINT_LIMIT, where)
        if self.changed_elsewhere:
            # Another connection committed: every footprint was forgotten first.
            self.test.assertEqual(candidate["tail"], 0, where)
            self.changed_elsewhere = False
        for name in ("tail", "full", "footprints_built"):
            self.derive[name] += candidate[name]
        self.derive["fallback"].update(candidate["fallback"])

    def prune(self, now, days, where):
        """Prune both stores: at once, or a pass the batches that follow continue."""
        if self.prune_rows is None:
            before = session_rows(self.cand)
            for store, tail in ((self.ref, None), (self.cand, self.tail)):
                with tail_setting(tail):
                    store.prune(now, ledger_days=days)
            self.check_footprints(before, where)
            self.compare(where)
            return
        while self.pruning:
            self.prune_step(where + " finishing the pass before")
        self.prune_step(where, now, days)

    def prune_step(self, where, now=0, days=1):
        """One prune step in each store; arguments only matter when a pass starts."""
        before = session_rows(self.cand)
        done = []
        for store, tail in ((self.ref, None), (self.cand, self.tail)):
            with tail_setting(tail):
                done.append(store.prune_step(now, ledger_days=days, rows=self.prune_rows))
        self.test.assertEqual(done[0], done[1], where)
        self.pruning = not done[0]
        self.prune_steps += 1
        self.check_footprints(before, where)
        self.compare(where)

    def check_footprints(self, before, where):
        """No session the prune changed may keep a footprint; one it left as it was may."""
        after = session_rows(self.cand)
        changed = {s for s in set(before) | set(after) if before.get(s) != after.get(s)}
        kept = changed & set(self.cand._footprints or ())
        self.test.assertFalse(kept, where + ": a pruned session kept its footprint")

    def reopen(self, where, changes=None):
        for store in self.stores:
            store.close()
        self.config.update(changes or {})
        self.stores = [open_store(path, self.config, self.storage) for path in self.paths]
        self.test.assertFalse(self.cand._footprints, where)
        self.compare(where)

    def external(self, spec, where):
        """Another connection commits to each database, as an operator's tool might."""
        self.writes += 1
        for path in self.paths:
            other = sqlite3.connect(str(path), timeout=20)
            try:
                other.execute(
                    "INSERT INTO state VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    ("test_external_writer", json.dumps(self.writes)),
                )
                if spec is not None:
                    tamper(other, spec)
                other.commit()
            finally:
                other.close()
        self.changed_elsewhere = True
        self.compare(where)

    def insert(self, record, where):
        """An event written on the store's own connection, its session not derived."""
        for store in self.stores:
            event = accounting.normalize(deepcopy(record), store.config["source_id"])
            event.pop("site", None)
            if event["event_ns"] < store.state("ledger_floor_ns", 0):
                continue
            kind, vlan = accounting.direction(event["fields"], store.inventory, store.config)
            event["network_evidence"] = {"classification": kind, "vlan": vlan, "flags": []}
            with store.db:
                store.ledger.insert_event(event)
        self.compare(where)

    def tamper(self, spec, where):
        """A summary row changed on the store's own connection, unseen by data_version."""
        for store in self.stores:
            with store.db:
                tamper(store.db, spec)
        self.compare(where)


def perform(pair, step, options, where):
    kind = step[0]
    if kind == "batch":
        pair.ingest(step[1], where, fault=step[2], checkpoint=step[3])
    elif kind == "prune":
        pair.prune(step[1], step[2], where)
    elif kind == "reopen":
        pair.reopen(where, options["reopen"])
    elif kind == "external":
        pair.external(step[1], where)
    elif kind == "insert":
        pair.insert(step[1], where)
    else:
        pair.tamper(step[1], where)


def run_seed(test, seed, storage, options, steps):
    with tempfile.TemporaryDirectory() as folder, module_limits(options["limits"]):
        config = {"accounting_timezone": options["zone"]}
        pair = Pair(
            test,
            folder,
            storage=storage,
            config=config,
            tail=options["tail"],
            prune_rows=options["prune_rows"],
        )
        try:
            for number, step in enumerate(steps + [("finish",)], 1):
                where = "seed %d %s step %d %s" % (seed, storage, number, step[0])
                try:
                    if step[0] == "finish":
                        while pair.pruning:
                            pair.prune_step(where)
                    else:
                        perform(pair, step, options, where)
                except AssertionError:
                    raise
                except Exception as error:
                    raise AssertionError("%s: %s" % (where, type(error).__name__)) from error
            return {**pair.derive, "prune_steps": pair.prune_steps}
        finally:
            pair.close()


def session_rows(store):
    """Per session, a digest of its ledger events and facts."""
    if store.storage_format == "compact":
        queries = (
            "SELECT session,uid,stamp,details FROM compact_events",
            "SELECT e.session,e.uid,f.classification,f.details FROM compact_facts f "
            "JOIN compact_events e ON e.id=f.event_id",
        )
    else:
        queries = (
            "SELECT session,'event',uid,payload FROM events",
            "SELECT session,'fact',uid,payload FROM facts",
        )
    rows = {}
    for kind, query in enumerate(queries):
        for row in store.db.execute(query):
            values = [value.hex() if isinstance(value, bytes) else value for value in row]
            rows.setdefault(values[0], []).append(repr((kind, *values[1:])))
    return {
        session: hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()
        for session, found in rows.items()
    }


def connection(sessionid, start, count, *, interval=138, mac="02:00:00:00:00:01", **labels):
    """Interim records of one long-lived connection with cumulative counters."""
    first = accounting.timestamp_ns(start)
    records, sent, rcvd = [], 0, 0
    for index in range(count):
        at = first + index * interval * NS
        sent, rcvd = sent + 100 + index, rcvd + 1000 + index
        fields = {
            "devid": "FG-FIXTURE",
            "vd": "root",
            "type": "traffic",
            "subtype": "forward",
            "logid": "0000000020",
            "srcip": "192.0.2.10",
            "dstip": "198.51.100.10",
            "srcport": str(40000 + int(sessionid)),
            "dstport": "443",
            "proto": "6",
            "sessionid": sessionid,
            "srcintf": "staff",
            "dstintf": "uplink-a",
            "srcintfrole": "lan",
            "dstintfrole": "wan",
            "mastersrcmac": mac,
            "srcname": "fixture",
            "duration": str(30 + index * interval),
            "durationdelta": str(interval),
            "sentbyte": str(sent),
            "rcvdbyte": str(rcvd),
            "sentdelta": str(100 + index),
            "rcvddelta": str(1000 + index),
            "eventtime": str(at),
            **labels,
        }
        records.append({"timestamp_ns": at + NS, "fields": fields})
    return records


def session_of(record):
    return accounting.normalize(deepcopy(record), CONFIG["source_id"])["session"]


def count_ledger_calls(ledger, counts):
    """Count the compact ledger's decodes, fact inserts and fact deletes."""
    for name in ("_decode_event", "_decode_fact", "insert_fact", "delete_session_facts"):
        original = getattr(ledger, name)

        def counted(*args, _name=name, _original=original, **kwargs):
            counts[_name] += 1
            return _original(*args, **kwargs)

        setattr(ledger, name, counted)


class RandomizedEquivalenceTests(unittest.TestCase):
    def test_tail_path_leaves_every_table_as_full_derivation_does(self):
        totals, reasons = Counter(), Counter()
        skipped = 0
        for seed in range(FIRST_SEED, FIRST_SEED + SEEDS):
            options, steps = scenario(seed)
            if not zone_available(options["zone"]):
                skipped += 1
                continue
            for storage in options["storages"]:
                with self.subTest(seed=seed, storage=storage):
                    derive = run_seed(self, seed, storage, options, steps)
                    totals.update({name: derive[name] for name in ("tail", "full")})
                    totals["footprints_built"] += derive["footprints_built"]
                    totals["prune_steps"] += derive["prune_steps"]
                    reasons.update(derive["fallback"])
        if os.environ.get("FORTILENS_TAIL_REPORT"):
            print("\ntail path: %s; fallbacks: %s" % (dict(totals), dict(reasons)), file=sys.stderr)
        if skipped:
            # A skipped seed may be the only one to take a path: only Cairo
            # seeds hit the event limit (seed % 4 == 1 sets SESSION_EVENTS_LIMIT).
            self.skipTest("%d seeds need IANA timezone data (install tzdata)" % skipped)
        if SEEDS < DEFAULT_SEEDS:
            return
        self.assertGreater(totals["tail"], 0)
        self.assertGreater(totals["footprints_built"], 0)
        self.assertGreater(totals["prune_steps"], 0)
        missing = [reason for reason in REASONS if not reasons[reason]]
        self.assertEqual(missing, [], "fallback reasons never taken")


class TailInvalidationTests(unittest.TestCase):
    def pair(self, **options):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pair = Pair(self, folder.name, **options)
        self.addCleanup(pair.close)
        return pair

    def test_a_failure_in_a_tail_append_or_a_later_full_session_rolls_back(self):
        # The first session sorts first: its tail append runs before the second's
        # full derivation in the same batch. Both are one device, sharing rows.
        first, second = sorted(("1", "2"), key=lambda sid: session_of(connection(sid, START, 1)[0]))
        for failing_call, frame in ((1, "_derive_tail"), (2, "_derive_again")):
            with self.subTest(frame=frame):
                pair = self.pair(tail=1)
                old, new = connection(first, START, 3), connection(second, START, 1)
                pair.ingest(old[:2], "first batch")
                appended, fresh = session_of(old[0]), session_of(new[0])
                self.assertIn(appended, pair.cand._footprints)
                batch = [old[2], new[0]]
                with tail_setting(None):
                    expected = pair.ref.ingest(deepcopy(batch))
                before = table_digests(pair.cand)
                seen, original = {}, pair.cand.ledger.insert_fact

                def failing(fact, session, *, _call=failing_call, _seen=seen, **kwargs):
                    _seen["calls"] = _seen.get("calls", 0) + 1
                    if _seen["calls"] == _call:
                        _seen.update(
                            session=session,
                            staged=set(pair.cand._staged),
                            tail=pair.cand.last_derive["tail"],
                            frames=[entry.name for entry in traceback.extract_stack()],
                        )
                        raise InjectedFault("insert_fact")
                    return original(fact, session, **kwargs)

                pair.cand.ledger.insert_fact = failing
                try:
                    with tail_setting(1), self.assertRaises(InjectedFault):
                        pair.cand.ingest(deepcopy(batch))
                finally:
                    del pair.cand.ledger.insert_fact
                # The failing insert ran inside the tail path or the full path.
                self.assertIn(frame, seen["frames"])
                other = {"_derive_tail", "_derive_again"} - {frame}
                self.assertNotIn(other.pop(), seen["frames"])
                if failing_call == 1:
                    self.assertEqual((seen["session"], seen["staged"]), (appended, set()))
                else:
                    # The tail append had finished and staged its footprint.
                    self.assertEqual(
                        (seen["session"], seen["staged"], seen["tail"]), (fresh, {appended}, 1)
                    )
                self.assertEqual(table_digests(pair.cand), before)
                self.assertIsNone(pair.cand._staged)
                self.assertFalse(pair.cand._footprints)
                with tail_setting(1):
                    actual = pair.cand.ingest(deepcopy(batch))
                self.assertEqual(actual, expected)
                self.assertEqual(pair.cand.last_derive["fallback"], {"no_footprint": 2})
                pair.compare("retry")

    def test_b_a_commit_by_another_connection_forces_the_full_path(self):
        pair = self.pair(tail=1)
        records = connection("1", START, 5)
        pair.ingest(records[:2], "first")
        pair.ingest(records[2:3], "tail")
        self.assertEqual(pair.cand.last_derive["tail"], 1)
        pair.external(None, "another connection")
        pair.ingest(records[3:4], "after the other commit")
        derive = pair.cand.last_derive
        self.assertEqual(
            (derive["tail"], derive["full"], derive["fallback"]), (0, 1, {"no_footprint": 1})
        )
        pair.ingest(records[4:], "footprint again")
        self.assertEqual(pair.cand.last_derive["tail"], 1)

    def test_c_a_changed_zone_timeline_forgets_every_footprint(self):
        pair = self.pair(tail=1, config={"accounting_timezone": "fortigate"})
        first = connection("1", "2026-11-08T10:00:00Z", 3, tz="+0200")
        second = connection("2", "2026-11-08T14:00:00Z", 1, tz="+0300")
        third = connection("3", "2026-11-08T15:00:00Z", 1, tz="+0200")
        pair.ingest(first[:2], "+02:00")
        self.assertEqual(pair.cand.state("zone_timeline"), [[None, 7200]])
        self.assertIn(session_of(first[0]), pair.cand._footprints)
        pair.ingest(second, "+03:00 from the next day")
        timeline = [[None, 7200], ["2026-11-09", 10800]]
        self.assertEqual(pair.cand.state("zone_timeline"), timeline)
        self.assertEqual(set(pair.cand._footprints), {session_of(second[0])})
        # Back to +02:00 before the change takes effect: the timeline changes again.
        pair.ingest(third, "+02:00 again")
        self.assertEqual(pair.cand.state("zone_timeline"), [[None, 7200]])
        self.assertEqual(set(pair.cand._footprints), {session_of(third[0])})
        pair.ingest(first[2:], "append")
        self.assertEqual(pair.cand.last_derive["fallback"], {"no_footprint": 1})

    def test_d_pruning_a_session_drops_its_footprint(self):
        pair = self.pair(tail=1)
        old = connection("1", "2026-10-20T10:00:00Z", 6, interval=6 * 3600)
        recent = connection("2", "2026-10-21T08:00:00Z", 4, interval=600, mac="02:00:00:00:00:02")
        pair.ingest(old[:3], "old")
        pair.ingest(recent[:2], "recent")
        pruned, kept = session_of(old[0]), session_of(recent[0])
        self.assertLessEqual({pruned, kept}, set(pair.cand._footprints))
        pair.prune(accounting.timestamp_ns("2026-10-22T06:00:00Z"), 1, "prune")
        self.assertNotIn(pruned, pair.cand._footprints)
        self.assertIn(kept, pair.cand._footprints)
        pair.ingest(old[4:5], "append to the anchored session")
        self.assertEqual(pair.cand.last_derive["fallback"], {"no_footprint": 1})
        pair.ingest(recent[2:3], "tail of the kept session")
        self.assertEqual(pair.cand.last_derive["tail"], 1)
        pair.ingest(old[5:], "tail after the anchor")
        self.assertEqual(pair.cand.last_derive["tail"], 1)

    def test_e_a_reopened_store_starts_without_footprints(self):
        pair = self.pair(tail=1)
        records = connection("1", START, 4)
        pair.ingest(records[:2], "first")
        self.assertTrue(pair.cand._footprints)
        pair.reopen("reopen")
        self.assertFalse(pair.cand._footprints)
        pair.ingest(records[2:3], "after reopening")
        self.assertEqual(pair.cand.last_derive["fallback"], {"no_footprint": 1})
        pair.ingest(records[3:], "tail")
        self.assertEqual(pair.cand.last_derive["tail"], 1)

    def test_writes_on_the_own_connection_fall_back_to_the_full_path(self):
        pair = self.pair(tail=1)
        records = connection("1", START, 6)
        pair.ingest(records[:2], "first")
        # An event no batch derived: the read-back finds more than the batch added.
        pair.insert(records[2], "own-connection event")
        pair.ingest(records[3:4], "append")
        self.assertEqual(pair.cand.last_derive["fallback"], {"readback": 1})
        # Website rows expire after 90 days while a 100-day ledger keeps the session.
        site = deepcopy(records[4])
        site["fields"].update(type="utm", subtype="app-ctrl", hostname="www.example.com")
        pair.ingest([site], "link")
        self.assertEqual(pair.cand.last_derive["fallback"], {"site_link": 1})
        pair.ingest(records[4:5], "tail with a site")
        self.assertEqual(pair.cand.last_derive["tail"], 1)
        self.assertTrue(pair.cand.db.execute("SELECT COUNT(*) FROM site_daily").fetchone()[0])
        pair.prune(accounting.timestamp_ns(START) + 95 * DAY, 100, "site rows expire")
        self.assertFalse(pair.cand.db.execute("SELECT COUNT(*) FROM site_daily").fetchone()[0])
        pair.ingest(records[5:], "append without its site rows")
        self.assertEqual(pair.cand.last_derive["fallback"], {"precheck": 1})

    def test_a_flag_count_lost_on_the_own_connection_falls_back_to_the_full_path(self):
        # Two sessions of one device share its daily row. The first session's
        # first record has no interval, so the row holds two flags; one of them
        # then counts fewer records than the first session alone adds.
        pair = self.pair(tail=1)
        first, second = connection("1", START, 3), connection("2", START, 2)
        for name in ("duration", "durationdelta"):
            first[0]["fields"].pop(name)
        pair.ingest(first[:2] + second, "two sessions")
        self.assertIn(session_of(first[0]), pair.cand._footprints)
        for store in pair.stores:
            rows = store.db.execute("SELECT day,device,vlan,payload FROM daily").fetchall()
            self.assertEqual(len(rows), 1)
            *key, payload = rows[0]
            value = json.loads(payload)
            self.assertEqual(
                (value["records"], value["flag_counts"]),
                (4, {"contribution_interval_unknown": 1, "source_binding_not_confirmed": 4}),
            )
            value["flag_counts"]["source_binding_not_confirmed"] = 1
            with store.db:
                store.db.execute(
                    "UPDATE daily SET payload=? WHERE day=? AND device=? AND vlan=?",
                    (json.dumps(value), *key),
                )
        pair.compare("flag counts lost")
        pair.ingest(first[2:], "append")
        self.assertEqual(pair.cand.last_derive["fallback"], {"precheck": 1})

    def test_a_failed_batch_leaves_no_offset_it_recorded(self):
        # A batch that reports a new FortiGate offset and then fails rolls the
        # timeline back; later records must not be counted on the new offset's days.
        pair = self.pair(tail=1, config={"accounting_timezone": "fortigate"})
        long = connection("1", "2026-10-20T15:30:00Z", 12, interval=6 * 3600, tz="+0200")
        other = connection("2", "2026-10-21T04:00:00Z", 1, tz="+0300", mac="02:00:00:00:00:02")
        pair.ingest(long[:3], "+02:00")
        for store, tail in ((pair.ref, None), (pair.cand, pair.tail)):
            with tail_setting(tail), injected(store, "_flush_rollups", 1) as fired:
                with self.assertRaises(InjectedFault):
                    store.ingest(deepcopy(other))
            self.assertTrue(fired)
            self.assertEqual(store.state("zone_timeline"), [[None, 7200]])
        pair.compare("failed batch")
        # No offset field: the days follow the stored timeline. 21:30 UTC on
        # 22 October is 23:30 at +02:00, not 00:30 on the 23rd at +03:00.
        for record in long[3:10]:
            record["fields"].pop("tz")
        pair.ingest(long[3:10], "without an offset")
        days = {row[0] for row in pair.cand.db.execute("SELECT day FROM daily")}
        self.assertEqual(days, {"2026-10-20", "2026-10-21", "2026-10-22"})
        pair.ingest(long[10:], "+02:00 again")
        self.assertEqual(pair.cand.last_derive["tail"], 1)

    def test_an_application_entry_that_keeps_changing_keeps_the_footprint(self):
        # Risk present on every other record: each record starts a new catalog
        # run. Only the last two runs are kept, so the footprint never outgrows
        # FOOTPRINT_MAX_RUNS and every append takes the tail path.
        pair = self.pair(tail=1)
        labels = {"app": "HTTPS.BROWSER", "appid": "40568", "appcat": "Web.Client"}
        records = connection("1", START, 3 * accounting.FOOTPRINT_MAX_RUNS, **labels)
        for record in records[::2]:
            record["fields"]["apprisk"] = "elevated"
        pair.ingest(records[:1], "first")
        for number, record in enumerate(records[1:], 2):
            pair.ingest([record], "record %d" % number)
            self.assertEqual(pair.cand.last_derive["tail"], 1, number)

    def test_a_summary_row_missing_a_field_is_left_to_the_full_path(self):
        # A shared row written without a field the full path rewrites: the full
        # path adds it back where its own order puts it, so the row is left to it.
        pair = self.pair(tail=1)
        records, other = connection("1", START, 3), connection("2", START, 2)
        pair.ingest(records[:2] + other, "two sessions of one device")
        for store in pair.stores:
            ((key, payload),) = store.db.execute("SELECT rowid,payload FROM daily").fetchall()
            value = json.loads(payload)
            del value["source_interface"]
            with store.db:
                store.db.execute(
                    "UPDATE daily SET payload=? WHERE rowid=?", (json.dumps(value), key)
                )
        pair.compare("row without a field")
        pair.ingest(records[2:], "append")
        self.assertEqual(pair.cand.last_derive["fallback"], {"precheck": 1})

    def test_footprints_beyond_their_size_limit_are_dropped_oldest_first(self):
        pair = self.pair(tail=1)
        first = connection("1", START, 3)
        second = connection("2", START, 3, mac="02:00:00:00:00:02")
        pair.ingest(first[:2], "first session")
        size = pair.cand.last_derive["footprint_bytes"]
        self.assertGreater(size, 0)
        with patch.object(accounting, "FOOTPRINT_BYTES", size + size // 2):
            pair.ingest(second[:2], "second session")
            derive = pair.cand.last_derive
            self.assertEqual(derive["footprints_held"], 1)
            self.assertLessEqual(derive["footprint_bytes"], size + size // 2)
            self.assertEqual(set(pair.cand._footprints), {session_of(second[0])})
            pair.ingest(second[2:], "append to the kept session")
            self.assertEqual(pair.cand.last_derive["tail"], 1)
            pair.ingest(first[2:], "append to the dropped session")
            self.assertEqual(pair.cand.last_derive["fallback"], {"no_footprint": 1})


class TailWorkTests(unittest.TestCase):
    def test_f_per_batch_work_stays_flat_on_the_tail_path(self):
        """No timing: decodes, inserts and deletes per one-record batch of a 300-event session."""
        records = connection(
            "7",
            "2026-10-20T18:00:00Z",
            300,
            app="ExampleVideo",
            appid="15832",
            appcat="Video/Audio",
            apprisk="elevated",
            osname="Linux",
            user="ann.example",
        )
        stores, counts = {}, {}
        for name in ("reference", "candidate"):
            stores[name] = accounting.Store(
                ":memory:", CONFIG, deepcopy(INVENTORY), storage_format="compact"
            )
            self.addCleanup(stores[name].close)
            counts[name] = Counter()
            count_ledger_calls(stores[name].ledger, counts[name])
        work = {"reference": [], "candidate": []}
        for record in records:
            for name, tail in (("reference", None), ("candidate", 16)):
                counts[name].clear()
                with tail_setting(tail):
                    stores[name].ingest([deepcopy(record)])
                work[name].append((stores[name].last_derive["tail"], dict(counts[name])))
        first = next(index for index, (tail, _) in enumerate(work["candidate"]) if tail)
        self.assertLessEqual(first, 16)
        for index in range(first, len(records)):
            tail, calls = work["candidate"][index]
            self.assertEqual(tail, 1, index)
            self.assertLessEqual(calls.get("_decode_event", 0), 3, index)
            self.assertEqual(
                (
                    calls.get("_decode_fact", 0),
                    calls.get("insert_fact", 0),
                    calls.get("delete_session_facts", 0),
                ),
                (0, 1, 0),
                index,
            )
        for index, (tail, calls) in enumerate(work["reference"]):
            # The full path reads, deletes and writes the whole session again.
            self.assertEqual(tail, 0, index)
            self.assertGreaterEqual(calls.get("_decode_event", 0), index + 1, index)
            self.assertGreaterEqual(calls.get("_decode_fact", 0), index, index)
            self.assertEqual(calls.get("insert_fact", 0), index + 1, index)
        expected, actual = table_digests(stores["reference"]), table_digests(stores["candidate"])
        self.assertEqual(
            [name for name in expected if expected[name] != actual.get(name)], [], "tables"
        )


if __name__ == "__main__":
    unittest.main()
