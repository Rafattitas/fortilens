"""Deriving only a long session's new records must store what deriving it in full does.

Store.ingest derives the new records of a long-lived session from its in-memory
footprint (Store._derive_tail) instead of taking all of the session's facts out
of the summary rows and deriving every event again (Store._derive_again). These
tests hold the tail path to the full one, piece by piece and as a whole:

- DeriveSplitTests: derive_session is a left fold, so a derivation resumed from
  a saved end state gives the facts of one derivation over all events.
- ClosedFormTests: what taking a session's facts out of a batch's rows and
  adding them back does equals the closed form replayed from its footprint,
  whenever the precheck accepts the batch; what it rejects is the documented
  unsafe kind.
- ShadowTests: a footprint's rows are the rows the session alone would store,
  folded from derived facts (a decoded fact orders its keys differently).
- TailPathTests, ZoneChangeTests and RandomizedEquivalenceTests: whole stores,
  the tail path against the full path (TAIL_MIN_EVENTS=None), after every batch.

The one accepted difference: old facts keep their compact_facts.id (legacy
rowid), so facts are compared by event uid; every other table is compared row
by row in scan order. Fixed seeds; every record is synthetic, with 192.0.2.x
addresses and 02:00:... MAC addresses.
"""

import collections
import copy
import json
import random
import sqlite3
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "portable"))
import accounting as a
from accounting_storage import FACT_FIELDS
from test_accounting import CONFIG, INVENTORY, zone_available

NS = a.NS
SOURCE = CONFIG["source_id"]
# Twenty minutes before midnight UTC, so sessions cross into the next day.
START = a.timestamp_ns("2026-10-20T23:40:00Z")
MACS = ("02:00:00:00:00:01", "02:00:00:00:00:02", "02:00:00:00:00:03")
CAIRO = {**CONFIG, "accounting_timezone": "Africa/Cairo", "expected_devid": "FG-FIXTURE"}
# Odd seeds count days in CAIRO. Without IANA data (Windows Python without the
# tzdata package) the tests skip those seeds and the coverage checks after them.
CAIRO_LOADS = zone_available(CAIRO["accounting_timezone"])
WEBSITES = {**CONFIG, "accounting_websites": True}
# The rows a batch holds, keyed as Store._row keys them.
BATCH_TABLES = ("quality", "daily", "app_daily", "site_daily", "person_daily", "device_profile")
# (appid, app, category): 41540 is renamed; appid 0 and "" never enter the catalog.
APPS = (
    ("41540", "Chat-A", "GenAI"),
    ("41540", "Chat-B", "GenAI"),
    ("16190", "Video-A", "Video/Audio"),
    ("0", "Unknown-A", "Unknown"),
    ("", "Quic-A", "Network.Service"),
)
PEOPLE = ("user-a", "USER-A", "user-b")  # the first two name one person
SITES = ("example.com", "example.net")


def traffic(at, *, received=None, **fields):
    """A forward-traffic record of one connection at `at` ns; a None field is left out."""
    values = {
        "devid": "FG-FIXTURE",
        "vd": "root",
        "type": "traffic",
        "subtype": "forward",
        "logid": "0000000020",
        "srcip": "192.0.2.10",
        "dstip": "192.0.2.200",
        "srcport": "40000",
        "dstport": "443",
        "proto": "6",
        "sessionid": "700",
        "srcintf": "staff",
        "dstintf": "uplink-a",
        "srcintfrole": "lan",
        "dstintfrole": "wan",
        "mastersrcmac": MACS[0],
        "srcname": "fixture",
        "eventtime": str(at),
        **fields,
    }
    return {
        "timestamp_ns": at if received is None else received,
        "fields": {key: value for key, value in values.items() if value is not None},
    }


def utm(at, host, **fields):
    """An Application Control record naming the website of a traffic session."""
    item = traffic(at, type="utm", subtype="app-ctrl", logid="1059028704", **fields)
    item["fields"].update(hostname=host, app="Web-A")
    return item


def event_of(record, *, evidence=True):
    """An event as Store.ingest stores it: normalized, with its network evidence."""
    event = a.normalize(record, SOURCE)
    event.pop("site", None)
    if evidence:
        cls, vlan = a.direction(event["fields"], INVENTORY, CONFIG)
        event["network_evidence"] = {"classification": cls, "vlan": vlan, "flags": []}
    return event


def delta(rng, change):
    """A delta field: the counter change, or more, less, missing or unreadable."""
    roll = rng.random()
    if roll < 0.08:
        return None
    if roll < 0.12:
        return "x"
    if roll < 0.2:
        return str(max(0, change) + 7)
    if roll < 0.28:
        return str(max(0, change - 7))
    return str(max(0, change))


def connection(
    rng,
    count,
    *,
    start=START,
    sessionid="700",
    mac=MACS[0],
    steps=(0, 0, 1, 59, 138, 600, 3600),
    extra=(),
):
    """Records of one connection with what long sessions meet: counter resets,
    missing and unreadable counters, restarts, endpoint changes, closes, repeated
    closes, reuse after a close, equal times, weak event times and skew. `extra`
    holds fields every record of the connection carries."""
    records, at = [], start
    begin = start // NS - rng.randrange(0, 600)
    sent = rcvd = last_sent = last_rcvd = 0
    closed = False
    for _ in range(count):
        at += rng.choice(steps) * NS
        if rng.random() < 0.08:
            begin = at // NS - rng.randrange(0, 30)  # the connection started again
        if rng.random() < 0.08:
            sent, rcvd = rng.randrange(0, 900), rng.randrange(0, 900)  # counters reset
        else:
            sent, rcvd = sent + rng.randrange(0, 5000), rcvd + rng.randrange(0, 50000)
        close = rng.random() < (0.5 if closed else 0.15)
        fields = {
            **dict(extra),
            "sessionid": sessionid,
            "logid": "0000000013" if close else "0000000020",
            "duration": str(max(0, at // NS - begin)),
            "sentbyte": str(sent),
            "rcvdbyte": str(rcvd),
            "sentdelta": delta(rng, sent - last_sent),
            "rcvddelta": delta(rng, rcvd - last_rcvd),
        }
        closed, last_sent, last_rcvd = close, sent, rcvd
        if rng.random() < 0.1:
            fields["sentbyte"] = None  # missing after present
        if rng.random() < 0.05:
            fields["rcvdbyte"] = "n/a"
        if rng.random() < 0.08:
            fields["duration"] = None
        if rng.random() < 0.3:
            fields["durationdelta"] = str(rng.randrange(0, 400))
        roll = rng.random()
        if mac is None or roll < 0.06:
            fields["mastersrcmac"] = None
        elif roll < 0.1:
            fields.update(mastersrcmac=None, srcmac=mac)
        elif roll < 0.15:
            fields["mastersrcmac"] = rng.choice(MACS)  # the endpoint changed
        else:
            fields["mastersrcmac"] = mac
        if rng.random() < 0.05:
            fields["vd"] = "other"
        if rng.random() < 0.08:
            fields["srcintf"] = "guests"
        if rng.random() < 0.05:
            fields.update(dstintf="guests", dstintfrole="lan")
        received = at + rng.choice((0, 0, 0, 400 * NS))
        if rng.random() < 0.08:
            fields["eventtime"] = None  # the event time is the receive time
        records.append(traffic(at, received=received, **fields))
    return records


def long_download(
    count, *, start=START, sessionid="900", srcport="41000", mac=MACS[0], interval=138
):
    """Interim logs of one long labelled connection: cumulative counters and deltas."""
    records, sent, rcvd = [], 0, 0
    for index in range(count):
        up, down = 1000 + 37 * index, 20000 + 911 * index
        sent, rcvd = sent + up, rcvd + down
        records.append(
            traffic(
                start + index * interval * NS,
                sessionid=sessionid,
                srcport=srcport,
                mastersrcmac=mac,
                duration=str(30 + index * interval),
                durationdelta=str(interval),
                sentbyte=str(sent),
                rcvdbyte=str(rcvd),
                sentdelta=str(up),
                rcvddelta=str(down),
                appid="16190",
                app="Video-A" if index < 25 else "Video-B",  # the application is renamed
                appcat="Video/Audio",
                apprisk="elevated",
                user="user-a",
                osname="os-a" if index < 30 else "os-b",
            )
        )
    return records


def decoded(fact):
    """The fact as the compact ledger reads it back: equal values, other key order."""
    out = {key: fact[key] for key in FACT_FIELDS}
    out.update(uid=fact["uid"], event_ns=fact["event_ns"], classification=fact["classification"])
    return json.loads(json.dumps(out))


def rollup(store, facts, labels, site, sign):
    """Count facts into, or take them out of, the batch's rows as _derive_again does."""
    for fact in facts:
        own = labels.get(fact["uid"], {})
        store._rollup(fact, sign)
        store._app_rollup(fact, own, sign)
        store._site_rollup(fact, site, sign)
        store._person_rollup(fact, own, sign)


def labels_of(rng):
    """One record's descriptive labels; empty values are included on purpose."""
    if rng.random() < 0.15:
        return {}
    labels = {"dstcountry": "Reserved"}
    if rng.random() < 0.85:
        appid, app, category = rng.choice(APPS)
        labels.update(appid=appid, app=app, appcat=category)
    risk = rng.choice((None, None, "", "low", "elevated"))
    if risk is not None:
        labels["apprisk"] = risk
    if rng.random() < 0.4:
        labels[rng.choice(("user", "unauthuser"))] = rng.choice(PEOPLE)
    for key, values in (
        ("osname", ("os-a", "os-b")),
        ("srchwvendor", ("vendor-a",)),
        ("devtype", ("type-a", "")),
    ):
        if rng.random() < 0.3:
            labels[key] = rng.choice(values)
    return labels


def parsed(text):
    """A footprint and its shadow rows, freshly parsed as _derive_tail parses them."""
    footprint = json.loads(text)
    return footprint, [(table, tuple(key), value) for table, key, value in footprint["rows"]]


def outcome(store, *batches):
    """For each batch: every row any of them holds, as the text a flush would store
    (or the stored text when the batch holds no copy), its pending catalog, its
    first times, and the rows it would rewrite (a REPLACE moves a row's rowid)."""
    keys = {table: set().union(*(batch[table] for batch in batches)) for table in BATCH_TABLES}
    results = []
    for batch in batches:
        result = {}
        for table in BATCH_TABLES:
            for key in keys[table]:
                if key in batch[table]:
                    value = batch[table][key]
                else:
                    found = store.db.execute(store._ROW_SELECT[table], key).fetchone()
                    value = (
                        None
                        if found is None
                        else list(found)
                        if table == "quality"
                        else json.loads(found[0])
                    )
                result[(table, key)] = json.dumps(value)
        result["catalog"] = {
            appid: json.dumps(entry) for appid, entry in batch.get("catalog", {}).items()
        }
        result["first"] = batch["first"]
        result["people_first"] = batch["people_first"]
        result["rewritten"] = sorted(item for item in batch["dirty"] if item[0] in BATCH_TABLES)
        results.append(result)
    return results


def first_difference(left, right):
    """The first entry two outcomes differ in, or None; for a list, what only each side has."""
    for key in sorted(set(left) | set(right), key=repr):
        one, other = left.get(key), right.get(key)
        if one != other:
            if isinstance(one, list) and isinstance(other, list):
                return key, sorted(set(one) - set(other)), sorted(set(other) - set(one))
            return key, one, other
    return None


def unsafe_kind(store, state, footprint, shadows):
    """The documented reason the closed form may not apply to `state`, or None:
    a counted row is missing or holds fewer records than the session's; a row
    shared with other sessions keeps fewer of a flag than the session adds, or
    (applications) is older than the session's newest fact in it; a device
    profile is older than the session's labels."""
    store._batch = copy.deepcopy(state)
    for table, key, shadow in shadows:
        row = store._row(table, key)
        if row is None:
            return "missing"
        records, own = (
            (row[0], shadow[0]) if table == "quality" else (row["records"], shadow["records"])
        )
        if records < own:
            return "records_below"
        if records > own and table == "daily":
            if any(row["flag_counts"].get(f, 0) < n for f, n in shadow["flag_counts"].items()):
                return "flag_below"
        if records > own and table == "app_daily" and row["event_ns"] < shadow["event_ns"]:
            return "app_older"
    for group, field in (("profile", "event_ns"), ("person", "person_ns")):
        for device, (stamp, _) in footprint[group].items():
            if (store._row("device_profile", (device,)) or {}).get(field, -1) < stamp:
                return "profile_older"
    return None


def held(store, state, table, key):
    """A row as the batch `state` sees it, read into it the way _row reads."""
    store._batch = state
    return copy.deepcopy(store._row(table, key))


def make_unsafe(rng, store, state, footprint, shadows):
    """Change `state` into one of the documented unsafe kinds; the kind, or None."""
    kind = rng.choice(("missing", "records_below", "flag_below", "app_older", "profile_older"))
    if kind == "profile_older":
        options = [
            (field, device, stamp)
            for group, field in (("profile", "event_ns"), ("person", "person_ns"))
            for device, (stamp, _) in footprint[group].items()
        ]
        if not options:
            return None
        field, device, stamp = rng.choice(options)
        row = held(store, state, "device_profile", (device,)) or {}
        row[field] = stamp - 1
        state["device_profile"][(device,)] = row
        return kind
    tables = {"flag_below": ("daily",), "app_older": ("app_daily",)}.get(kind, a.SHADOW_TABLES)
    options = [
        shadow
        for shadow in shadows
        if shadow[0] in tables and (kind != "flag_below" or shadow[2]["flag_counts"])
    ]
    if not options:
        return None
    table, key, shadow = rng.choice(options)
    row = held(store, state, table, key)
    if kind == "missing":
        row = None
    elif kind == "records_below":
        if table == "quality":
            row[0] = shadow[0] - 1
            row = row if row[0] > 0 else None
        else:
            row["records"] = shadow["records"] - 1
            row = row if row["records"] > 0 else None
    else:
        if row["records"] == shadow["records"]:
            row["records"] += 1  # shared with another session
        if kind == "flag_below":
            flag = rng.choice(sorted(shadow["flag_counts"]))
            row["flag_counts"][flag] = shadow["flag_counts"][flag] - 1
            if not row["flag_counts"][flag]:
                del row["flag_counts"][flag]
        else:
            row["event_ns"] = shadow["event_ns"] - rng.choice((1, NS))
    state[table][key] = row
    return kind


SAFE_KINDS = (
    "records_above",
    "flags_above",
    "bytes",
    "daily_identifiers",
    "app_identifiers",
    "app_newer",
    "app_risk",
    "first_times",
    "quality_span",
    "site_person_times",
    "profile_newer",
    "profile_relabelled",
    "catalog",
    "first_marks",
)


def make_safe(rng, store, state, footprint, shadows):
    """Change `state` in a way the closed form must still replay exactly; the kind, or None."""
    kind = rng.choice(SAFE_KINDS)
    if kind == "catalog":
        store._catalog_seen = {
            "41540": {"app": rng.choice(("Chat-A", "Chat-B")), "category": "GenAI", "risk": ""}
        }
        state["catalog"] = rng.choice(
            ({}, {"41540": {"app": "Chat-C", "category": "GenAI", "risk": "low"}})
        )
        return kind
    if kind == "first_marks":
        state["first"] = rng.choice((None, START - NS, START + 86400 * NS))
        state["people_first"] = rng.choice((None, START - NS, START + 86400 * NS))
        return kind
    if kind in ("profile_newer", "profile_relabelled"):
        options = [
            (field, device)
            for group, field in (("profile", "event_ns"), ("person", "person_ns"))
            for device in footprint[group]
        ]
        if not options:
            return None
        field, device = rng.choice(options)
        row = held(store, state, "device_profile", (device,))
        if kind == "profile_newer":
            row[field] += rng.choice((1, NS))
            if rng.random() < 0.5:
                row["os"] = "os-z"
        else:
            # Another session's record at the same time named other labels last;
            # the full path's re-added facts at that time take the profile back.
            row.update(
                {"os": "os-z", "person": "user-z"} if field == "event_ns" else {"person": "user-z"}
            )
        state["device_profile"][(device,)] = row
        return kind
    tables = {
        "flags_above": ("daily",),
        "bytes": ("daily", "app_daily", "site_daily", "person_daily"),
        "daily_identifiers": ("daily",),
        "app_identifiers": ("app_daily",),
        "app_newer": ("app_daily",),
        "app_risk": ("app_daily",),
        "first_times": ("daily", "app_daily", "site_daily", "person_daily"),
        "quality_span": ("quality",),
        "site_person_times": ("site_daily", "person_daily"),
    }.get(kind, a.SHADOW_TABLES)
    options = [shadow for shadow in shadows if shadow[0] in tables]
    if not options:
        return None
    table, key, shadow = rng.choice(options)
    row = held(store, state, table, key)
    step = rng.choice((1, NS, 3600 * NS))
    if kind == "records_above":
        if table == "quality":
            row[0] += rng.randint(1, 3)
        else:
            row["records"] += rng.randint(1, 3)
    elif kind == "flags_above":
        flag = rng.choice(sorted(row["flag_counts"]) + ["phantom_flag"])
        row["flag_counts"][flag] = row["flag_counts"].get(flag, 0) + rng.randint(1, 3)
    elif kind == "bytes":
        row["upload_bytes"] += rng.randint(-99, 99)
        row["download_bytes"] += rng.randint(-99, 99)
    elif kind == "daily_identifiers":
        # Another session's record, newer or at the same time, last set them.
        row.update(event_ns=row["event_ns"] + rng.choice((-step, 0, 0, step)), ip="192.0.2.99")
        row["hostname"] = "other-host"
    elif kind == "app_identifiers":
        row.update(hostname="other-host", ip="192.0.2.99", risk="phantom")
    elif kind == "app_newer":
        row.update(event_ns=row["event_ns"] + step, risk="phantom", hostname="other-host")
    elif kind == "app_risk":
        row["risk"] = rng.choice(("phantom", ""))
    elif kind == "first_times":
        if "first_event_ns" not in row:
            return None
        if table in ("daily", "app_daily") and rng.random() < 0.4:
            del row["first_event_ns"]  # written before the field existed
        else:
            row["first_event_ns"] += rng.choice((-step, step))
    elif kind == "quality_span":
        row[1] += rng.choice((-step, step))
        row[2] += rng.choice((-step, step))
    elif kind == "site_person_times":
        row["event_ns"] += rng.choice((-step, step))
        row["first_event_ns"] += rng.choice((-step, step))
    state[table][key] = row
    return kind


def sessions_of(rng, config):
    """1-5 sessions with labels, on shared and own devices, at shared times."""
    sessions = {}
    for index in range(rng.randint(1, 5)):
        name = str(800 + index)
        records = connection(
            rng,
            rng.randint(1, 9),
            start=START + rng.choice((0, 0, 60, 600)) * NS,
            sessionid=name,
            mac=rng.choice((MACS[0], MACS[0], MACS[1], None)),
            steps=(0, 1, 60, 60, 600),
            # One device reaches the internet from other addresses and names,
            # so the representative identifiers of a shared row tell sessions apart.
            extra={"srcip": "192.0.2.%d" % (10 + index), "srcname": "host-%d" % index},
        )
        events = [event_of(record) for record in records]
        if rng.random() < 0.2:  # retained since a prune: its oldest event is an anchor
            oldest = min(events, key=a.event_order)
            oldest.update(anchor=True, generation_seed="seed-" + oldest["uid"][:12])
        fold = {}
        facts = a.derive_session(events, INVENTORY, config, end=fold)
        sessions[name] = {
            "facts": facts,
            "labels": {event["uid"]: labels_of(rng) for event in events},
            "site": rng.choice((None, *SITES)),
            "fold": fold,
        }
    return sessions


class Bench:
    """A store whose summary rows count the facts of 1-5 sessions, built only by
    the real rollup steps, as _derive_again counts them over two batches."""

    def __init__(self, seed):
        self.rng = rng = random.Random(seed)
        self.config = (CONFIG, CAIRO)[seed % 2]
        self.store = a.Store(":memory:", self.config, INVENTORY)
        self.sessions = sessions_of(rng, self.config)
        self.names = sorted(self.sessions)
        stamps = sorted(f["event_ns"] for s in self.sessions.values() for f in s["facts"])
        # Websites off, counted from before every record, or from inside the sessions.
        self.since = rng.choice((None, 0, stamps[len(stamps) // 2], rng.choice(stamps)))
        self.store._websites_since = self.since
        self.store._catalog_seen = {}
        self.counted = dict.fromkeys(self.names, 0)
        self.linked = {name: rng.choice((None, s["site"])) for name, s in self.sessions.items()}
        with self.store.db, self.store._rollup_batch():
            for name in rng.sample(self.names, len(self.names)):
                self.step(name)
            for _ in range(rng.randint(0, 6)):
                self.step(rng.choice(self.names))
            self.store._flush_rollups()
        self.store._catalog_seen.update(self.store._catalog_pending)
        self.age(stamps)

    def close(self):
        self.store.close()

    def step(self, name):
        """Derive one session again, as _derive_again does, possibly with more events."""
        rng, session = self.rng, self.sessions[name]
        size = rng.randint(max(1, self.counted[name]), len(session["facts"]))
        before = self.linked[name]
        if before is None and session["site"] and rng.random() < 0.3:
            self.linked[name] = session["site"]  # linked to its website in this batch
        old = [decoded(fact) for fact in session["facts"][: self.counted[name]]]
        rng.shuffle(old)
        rollup(self.store, old, session["labels"], before, -1)
        rollup(self.store, session["facts"][:size], session["labels"], self.linked[name], 1)
        self.counted[name] = size

    def age(self, stamps):
        """Rows stored before first_event_ns existed, and other earliest times."""
        rng, db = self.rng, self.store.db
        with db:
            for table in ("daily", "app_daily"):
                for rowid, payload in db.execute("SELECT rowid,payload FROM " + table).fetchall():
                    if rng.random() < 0.3:
                        value = json.loads(payload)
                        del value["first_event_ns"]
                        db.execute(
                            "UPDATE " + table + " SET payload=? WHERE rowid=?",
                            (json.dumps(value), rowid),
                        )
            for key in ("applications_first_ns", "people_first_ns"):
                roll = rng.random()
                if roll < 0.2:
                    db.execute("DELETE FROM state WHERE key=?", (key,))
                elif roll < 0.4:
                    self.store.set_state(key, stamps[0] - 1)
                elif roll < 0.6:
                    self.store.set_state(key, stamps[-1] + 1)
        if rng.random() < 0.5:
            self.store._catalog_seen = {
                "41540": {"app": rng.choice(("Chat-A", "Chat-B")), "category": "GenAI", "risk": ""}
            }

    @contextmanager
    def batch(self):
        """The next batch, after a few other sessions were derived in it."""
        with self.store._rollup_batch():
            for _ in range(self.rng.randint(0, 3)):
                self.step(self.rng.choice(self.names))
            yield copy.deepcopy(self.store._batch)

    def footprint(self, name):
        """The session's counted facts and the footprint a full derivation leaves."""
        session = self.sessions[name]
        facts = session["facts"][: self.counted[name]]
        site = self.linked[name]
        return facts, self.store._footprint(None, facts, session["labels"], site, session["fold"])

    def literal(self, state, name, facts):
        """The full path: the stored facts out in any order, then back in event order."""
        store, session, site = self.store, self.sessions[name], self.linked[name]
        store._batch = copy.deepcopy(state)
        old = [decoded(fact) for fact in facts]
        self.rng.shuffle(old)
        rollup(store, old, session["labels"], site, -1)
        rollup(store, facts, session["labels"], site, 1)
        return store._batch

    def closed(self, state, text, *, check=True):
        """The tail path: the precheck, then the closed form replayed from the footprint."""
        store = self.store
        store._batch = copy.deepcopy(state)
        footprint, shadows = parsed(text)
        consistent = store._counted_rows_consistent(footprint, shadows)
        if consistent or not check:
            store._replay_counted(footprint, shadows)
        return store._batch, consistent


def table_rows(store):
    """Every table as stored: rows in scan order, facts keyed by their event uid."""
    tables = {}
    names = store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    for (name,) in names:
        if name == "compact_facts":
            query = (
                "SELECT e.uid,f.event_id,f.classification,f.details FROM compact_facts f"
                " JOIN compact_events e ON e.id=f.event_id ORDER BY e.uid"
            )
        elif name == "facts":
            query = "SELECT * FROM facts ORDER BY uid"
        else:
            query = "SELECT * FROM " + name
        tables[name] = [tuple(row) for row in store.db.execute(query)]
    return tables


def remove_newest(path, storage, session):
    """Delete a session's newest records and their facts through another connection."""
    other = sqlite3.connect(path)
    try:
        other.execute("PRAGMA foreign_keys=ON")  # facts go with their compact events
        with other:
            if storage == "compact":
                key = bytes.fromhex(session)
                other.execute(
                    "DELETE FROM compact_events WHERE session=? AND stamp="
                    "(SELECT MAX(stamp) FROM compact_events WHERE session=?)",
                    (key, key),
                )
            else:
                newest = (
                    "(SELECT uid FROM events WHERE session=? AND stamp="
                    "(SELECT MAX(stamp) FROM events WHERE session=?))"
                )
                other.execute("DELETE FROM facts WHERE uid IN " + newest, (session, session))
                other.execute("DELETE FROM events WHERE uid IN " + newest, (session, session))
    finally:
        other.close()


class StoreComparison:
    def assertSameStores(self, candidate, reference, context):
        """Every table equal; on a difference, report its first differing row."""
        got, want = table_rows(candidate), table_rows(reference)
        self.assertEqual(sorted(got), sorted(want), context)
        for name in sorted(want):
            if got[name] != want[name]:
                index = next(
                    (i for i, pair in enumerate(zip(got[name], want[name])) if pair[0] != pair[1]),
                    min(len(got[name]), len(want[name])),
                )
                self.fail(
                    "%r: table %s differs at row %d of %d/%d:\n tail %r\n full %r"
                    % (
                        context,
                        name,
                        index,
                        len(got[name]),
                        len(want[name]),
                        got[name][index : index + 1],
                        want[name][index : index + 1],
                    )
                )


class DeriveSplitTests(unittest.TestCase):
    def test_resuming_from_the_end_state_equals_deriving_all_events(self):
        seen = set()
        skipped = 0
        for seed in range(150):
            if seed % 2 and not CAIRO_LOADS:
                skipped += 1
                continue
            rng = random.Random(seed)
            config = (CONFIG, CAIRO)[seed % 2]
            mode = ("all", "none", "mixed")[seed % 3]
            events = [
                event_of(record, evidence=mode == "all" or mode == "mixed" and rng.random() < 0.5)
                for record in connection(rng, rng.randint(1, 24))
            ]
            ordered = sorted(events, key=a.event_order)
            if rng.random() < 0.5:  # a prune anchor, usually the oldest retained event
                index = 0 if rng.random() < 0.6 else rng.randrange(len(ordered))
                anchor = {**ordered[index], "anchor": True, "generation_seed": "seed-%d" % seed}
                ordered[index] = anchor
            whole_end = {}
            whole = a.derive_session(ordered, INVENTORY, config, end=whole_end)
            self.assertEqual(json.loads(json.dumps(whole_end)), whole_end, seed)
            for flag in (flag for fact in whole for flag in fact["flags"]):
                seen.update((flag, flag.removeprefix("upload_").removeprefix("download_")))
            seen.update(fact["classification"] for fact in whole)
            seen.update(
                ("with_evidence" if "network_evidence" in e else "without_evidence")
                for e in ordered
            )
            for before, after in zip(ordered, ordered[1:]):
                was, now = before["fields"], after["fields"]
                if was.get("logid") == "0000000013" and now.get("logid") == "0000000020":
                    seen.add("close_then_reuse")
                if "sentbyte" in was and "sentbyte" not in now:
                    seen.add("counter_missing_after_present")
                counters = [a.number(fields.get("rcvdbyte")) for fields in (was, now)]
                if None not in counters and counters[1] < counters[0]:
                    seen.add("counter_reset")
            cuts = [
                cut
                for cut in range(len(ordered) + 1)
                if cut in (0, len(ordered))
                or ordered[cut - 1]["event_ns"] < ordered[cut]["event_ns"]
            ]
            for cut in cuts:
                older, newer = ordered[:cut], ordered[cut:]
                end = {}
                first = a.derive_session(rng.sample(older, len(older)), INVENTORY, config, end=end)
                resumed_end = {}
                second = a.derive_session(
                    rng.sample(newer, len(newer)),
                    INVENTORY,
                    config,
                    start=json.loads(json.dumps(end)),
                    end=resumed_end,
                )
                self.assertEqual(json.dumps(first + second), json.dumps(whole), (seed, cut))
                self.assertEqual(resumed_end, whole_end, (seed, cut))
                if any(x["event_ns"] == y["event_ns"] for x, y in zip(newer, newer[1:])):
                    seen.add("same_time_in_later_part")
                if any(event.get("anchor") for event in older):
                    seen.add("anchor_in_earlier_part")
                if first and second:
                    for flag in (
                        "repeated_close_observation",
                        "session_restart_or_counter_reset",
                        "session_endpoint_changed",
                    ):
                        if flag in second[0]["flags"]:
                            seen.add("resumed_" + flag)
        if skipped:
            self.skipTest("%d seeds need IANA timezone data (install tzdata)" % skipped)
        missing = {
            "session_restart_or_counter_reset",
            "repeated_close_observation",
            "session_endpoint_changed",
            "baseline_fallback",
            "cumulative_without_safe_baseline",
            "delta_exceeds_counter_change",
            "unobserved_counter_bytes",
            "invalid_delta",
            "contribution_missing",
            "event_identity_uses_loki_timestamp",
            "source_timestamp_skew",
            "physical_device_identity_unverified",
            "calendar_boundary_allocation_uncertain",
            "unscoped_source",
            "internal",
            "BASELINE_ANCHOR",
            "INTERNET",
            "with_evidence",
            "without_evidence",
            "close_then_reuse",
            "counter_missing_after_present",
            "counter_reset",
            "same_time_in_later_part",
            "anchor_in_earlier_part",
            "resumed_repeated_close_observation",
            "resumed_session_restart_or_counter_reset",
            "resumed_session_endpoint_changed",
        } - seen
        self.assertFalse(missing, "cases the generator never produced")


class ClosedFormTests(unittest.TestCase):
    def setUp(self):
        # Size caps only decide whether a footprint is kept, never what it holds.
        for name in ("FOOTPRINT_MAX_ROWS", "FOOTPRINT_MAX_RUNS"):
            patch = mock.patch.object(a, name, 10**6)
            patch.start()
            self.addCleanup(patch.stop)

    def test_closed_form_equals_taking_the_facts_out_and_adding_them_back(self):
        covered = collections.Counter()
        skipped = 0
        for seed in range(80):
            if seed % 2 and not CAIRO_LOADS:
                skipped += 1
                continue
            bench = Bench(seed)
            try:
                with bench.batch() as state:
                    for name in bench.names:
                        facts, text = bench.footprint(name)
                        self.assertIsNotNone(text)
                        literal = bench.literal(state, name, facts)
                        closed, consistent = bench.closed(state, text)
                        self.assertTrue(consistent, (seed, name))
                        left, right = outcome(bench.store, literal, closed)
                        self.assertIsNone(first_difference(left, right), (seed, name))
                        covered.update(self.cases(bench, name, facts, text, state))
            finally:
                bench.close()
        if skipped:
            self.skipTest("%d seeds need IANA timezone data (install tzdata)" % skipped)
        # The generator reached each case the closed form distinguishes.
        for case in (
            "shared_row",
            "own_row",
            "own_flag",
            "shared_flag",
            "tie_with_other_session",
            "tied_risk_present",
            "tied_risk_absent",
            "tied_risk_empty",
            "app_row_without_first",
            "daily_row_without_first",
            "site_cut",
            "person",
            "mac",
            "not_mac",
            "renamed_app",
            "profile_stub",
            "person_stub",
            "anchor",
        ):
            self.assertTrue(covered[case], case)

    def cases(self, bench, name, facts, text, state):
        """Which distinctions of the closed form this session's comparison exercised."""
        store, footprint = bench.store, json.loads(text)
        cases = set()
        store._batch = copy.deepcopy(state)
        for table, key, shadow in footprint["rows"]:
            row = store._row(table, tuple(key))
            records = (
                (row[0], shadow[0]) if table == "quality" else (row["records"], shadow["records"])
            )
            cases.add("shared_row" if records[0] > records[1] else "own_row")
            if table == "daily":
                for flag in shadow["flag_counts"]:
                    shared = row["flag_counts"][flag] > shadow["flag_counts"][flag]
                    cases.add("shared_flag" if shared else "own_flag")
                if "first_event_ns" not in row:
                    cases.add("daily_row_without_first")
                if row["event_ns"] == shadow["event_ns"] and records[0] > records[1]:
                    cases.add("tie_with_other_session")
            if table == "app_daily" and "first_event_ns" not in row:
                cases.add("app_row_without_first")
            if (
                table == "site_daily"
                and bench.since
                and min(f["event_ns"] for f in facts) < bench.since
            ):
                cases.add("site_cut")
            if table == "person_daily":
                cases.add("person")
        for risks in footprint["ties"].values():
            cases.add(
                "tied_risk_absent"
                if not risks
                else "tied_risk_empty"
                if risks == [""]
                else "tied_risk_present"
            )
        cases.update("mac" if f["identity_kind"] == "MAC" else "not_mac" for f in facts)
        if any(len({entry["app"] for entry in runs}) > 1 for runs in footprint["catalog"].values()):
            cases.add("renamed_app")
        if footprint["profile"]:
            cases.add("profile_stub")
        if footprint["person"]:
            cases.add("person_stub")
        if any(f["classification"] == "BASELINE_ANCHOR" for f in facts):
            cases.add("anchor")
        return cases

    def test_rejected_batches_are_the_documented_unsafe_kind_and_the_rest_replay_exactly(self):
        made, differing = collections.Counter(), collections.Counter()
        skipped = 0
        for seed in range(1000, 1080):
            if seed % 2 and not CAIRO_LOADS:
                skipped += 1
                continue
            bench = Bench(seed)
            rng = bench.rng
            try:
                with bench.batch() as state:
                    for name in bench.names:
                        facts, text = bench.footprint(name)
                        footprint, shadows = parsed(text)
                        for _ in range(4):
                            changed = copy.deepcopy(state)
                            safe = rng.random() < 0.5
                            change = make_safe if safe else make_unsafe
                            kind = change(rng, bench.store, changed, footprint, shadows)
                            if kind is None:
                                continue
                            made[kind] += 1
                            context = (seed, name, kind)
                            literal = bench.literal(changed, name, facts)
                            if safe:
                                closed, consistent = bench.closed(changed, text)
                                self.assertTrue(consistent, context)
                                left, right = outcome(bench.store, literal, closed)
                                self.assertIsNone(first_difference(left, right), context)
                                continue
                            try:
                                closed, consistent = bench.closed(changed, text, check=False)
                            except (TypeError, KeyError):
                                differs = True  # the closed form cannot even be applied
                                bench.store._batch = copy.deepcopy(changed)
                                consistent = bench.store._counted_rows_consistent(*parsed(text))
                            else:
                                left, right = outcome(bench.store, literal, closed)
                                differs = first_difference(left, right) is not None
                            self.assertFalse(consistent, context)
                            documented = unsafe_kind(bench.store, changed, footprint, shadows)
                            self.assertTrue(differs or documented, context)
                            differing[kind] += differs
            finally:
                bench.close()
        if skipped:
            self.skipTest("%d seeds need IANA timezone data (install tzdata)" % skipped)
        for kind in (*SAFE_KINDS, "missing", "records_below", "flag_below", "app_older"):
            self.assertTrue(made[kind], kind)
        # The precheck is not idle: these unsafe kinds really do replay differently.
        for kind in ("missing", "records_below", "flag_below", "app_older"):
            self.assertTrue(differing[kind], (kind, made, differing))


class ShadowTests(unittest.TestCase):
    def test_shadow_rows_are_the_rows_of_a_store_holding_only_the_session(self):
        session_records = long_download(20)
        since = session_records[7]["timestamp_ns"]
        # The website is named before the traffic; the same device has another session.
        link = utm(START - NS, "www.example.com", sessionid="900", srcport="41000")
        other = long_download(5, start=START + 3 * 138 * NS, sessionid="901", srcport="41001")
        session = a.normalize(session_records[0], SOURCE)["session"]

        def store_of(records):
            store = a.Store(":memory:", WEBSITES, INVENTORY, storage_format="compact")
            self.addCleanup(store.close)
            with store.db:
                store.set_state("websites_since_ns", since)
            store.ingest(copy.deepcopy(records))
            return store

        mixed = store_of([link, *session_records, *other])
        alone = store_of([link, *session_records])
        self.assertEqual(mixed.last_derive["footprints_built"], 1)
        footprint = json.loads(mixed._footprints[session])
        shadows = {(t, tuple(k)): json.dumps(v) for t, k, v in footprint["rows"]}
        stored = {}
        for day, cls, records, first, last in alone.db.execute("SELECT * FROM quality"):
            if cls != "UNSUPPORTED_RECORD":  # the website record's own count
                stored[("quality", (day, cls))] = json.dumps([records, first, last])
        for table in ("daily", "app_daily", "site_daily", "person_daily"):
            for row in alone.db.execute("SELECT * FROM " + table):
                stored[(table, tuple(row)[:-1])] = row[-1]
        self.assertEqual(stored, shadows)
        tables = collections.Counter(table for table, _ in shadows)
        self.assertEqual(set(tables), set(a.SHADOW_TABLES))
        self.assertGreater(tables["daily"], 1)  # the session crosses midnight
        site_rows = [json.loads(text) for (t, _), text in shadows.items() if t == "site_daily"]
        self.assertEqual(min(row["first_event_ns"] for row in site_rows), since)
        # The mixed store's daily rows also count the other session.
        self.assertTrue(
            any(
                mixed.db.execute(mixed._ROW_SELECT["daily"], key).fetchone()[0] != text
                for (table, key), text in shadows.items()
                if table == "daily"
            )
        )

        # Folding decoded facts instead would give daily rows another key order.
        facts = mixed.ledger.session_facts(session)
        labels = {e["uid"]: e.get("meta") or {} for e in mixed.ledger.session_events(session)}
        refolded = {
            (table, key): value
            for table, key, value in mixed._scratch_rollups([], facts, labels, footprint["site"])
        }
        self.assertEqual(set(refolded), set(shadows))
        for (table, key), text in shadows.items():
            shadow = json.loads(text)
            self.assertEqual(refolded[(table, key)], shadow, (table, key))
            if table == "daily":
                self.assertEqual(next(iter(shadow)), "uid")
                self.assertEqual(next(iter(refolded[(table, key)])), "generation_seed")
                self.assertNotEqual(json.dumps(refolded[(table, key)]), text, key)
            else:
                self.assertEqual(json.dumps(refolded[(table, key)]), text, (table, key))


class TailPathTests(StoreComparison, unittest.TestCase):
    def test_one_record_per_batch_takes_the_tail_path_and_stores_the_same(self):
        for storage in ("compact", "legacy"):
            with self.subTest(storage=storage), tempfile.TemporaryDirectory() as folder:
                tail = a.Store(Path(folder) / "t.sqlite", CONFIG, INVENTORY, storage_format=storage)
                full = a.Store(Path(folder) / "f.sqlite", CONFIG, INVENTORY, storage_format=storage)
                try:
                    self.one_record_per_batch(storage, tail, full)
                finally:
                    tail.close()
                    full.close()

    def one_record_per_batch(self, storage, tail, full):
        """40 interim logs crossing midnight; the reference derives every batch in full."""
        for number, item in enumerate(long_download(40), 1):
            got = tail.ingest([copy.deepcopy(item)])
            with mock.patch.object(a, "TAIL_MIN_EVENTS", None):
                want = full.ingest([copy.deepcopy(item)])
            self.assertEqual(got, want, number)
            derive = tail.last_derive
            # The 16th record leaves a footprint; from the 17th on, only new records are derived.
            expected = (1, 0) if number > a.TAIL_MIN_EVENTS else (0, 1)
            self.assertEqual((derive["tail"], derive["full"]), expected, (number, derive))
            self.assertEqual(derive["footprints_held"], int(number >= a.TAIL_MIN_EVENTS))
            self.assertEqual((full.last_derive["tail"], full.last_derive["full"]), (0, 1))
            self.assertSameStores(tail, full, (storage, number))


class ZoneChangeTests(StoreComparison, unittest.TestCase):
    def test_a_reverted_fortigate_offset_moves_counted_days_and_is_derived_in_full(self):
        """UTC+03:00 from 9 November is reported, then reverted before it applies:
        facts the session counted on 9 November belong to 8 November again."""
        follow = {**CONFIG, "accounting_timezone": "fortigate"}

        def report(at, sessionid, offset):
            return traffic(a.timestamp_ns(at), sessionid=sessionid, srcport="42000", tz=offset)

        session = long_download(24, start=a.timestamp_ns("2026-11-08T20:40:00Z"))
        batches = [
            [report("2026-11-08T10:00:00Z", "11", "+0200")],
            [report("2026-11-08T14:00:00Z", "12", "+0300")],
            *([item] for item in session[:18]),
            [report("2026-11-08T15:00:00Z", "13", "+0200")],
            *([item] for item in session[18:]),
        ]
        revert = 20  # the batch that reverts the change
        derived, days = [], []
        with tempfile.TemporaryDirectory() as folder:
            tail = a.Store(Path(folder) / "t.sqlite", follow, INVENTORY, storage_format="compact")
            full = a.Store(Path(folder) / "f.sqlite", follow, INVENTORY, storage_format="compact")
            try:
                for number, batch in enumerate(batches):
                    got = tail.ingest(copy.deepcopy(batch))
                    with mock.patch.object(a, "TAIL_MIN_EVENTS", None):
                        want = full.ingest(copy.deepcopy(batch))
                    self.assertEqual(got, want, number)
                    self.assertSameStores(tail, full, number)
                    derived.append(tail.last_derive)
                    days.append([d for (d,) in tail.db.execute("SELECT DISTINCT day FROM daily")])
                self.assertEqual(tail.state("zone_timeline"), [[None, 7200]])
            finally:
                tail.close()
                full.close()
        self.assertEqual(sorted(days[revert - 1]), ["2026-11-08", "2026-11-09"])
        self.assertEqual(days[-1], ["2026-11-08"])
        self.assertEqual(derived[revert - 1]["tail"], 1)  # the footprint was in use
        self.assertEqual(derived[revert + 1]["fallback"], {"no_footprint": 1})
        self.assertEqual(derived[-1]["tail"], 1)


class RandomizedEquivalenceTests(StoreComparison, unittest.TestCase):
    """Whole stores over random streams: late, repeated and same-second records,
    website links, pruning, a failed batch, a reopen and another connection's write."""

    def stream(self, rng):
        records = []
        for index in range(rng.randint(4, 7)):
            name, address = str(1000 + index), "192.0.2.%d" % (20 + index)
            mac = rng.choice((MACS[0], MACS[0], MACS[1], MACS[2], None))
            start = START + rng.randrange(-30, 30) * 60 * NS
            interval = rng.choice((60, 120, 300)) * NS
            count, rename = rng.randint(2, 26), rng.randrange(30)
            sent = rcvd = 0
            for step in range(count):
                up, down = rng.randrange(0, 4000), rng.randrange(0, 90000)
                sent, rcvd = sent + up, rcvd + down
                fields = dict(
                    sessionid=name,
                    srcip=address,
                    mastersrcmac=mac,
                    duration=str(10 + step * interval // NS),
                    sentbyte=str(sent),
                    rcvdbyte=str(rcvd),
                    sentdelta=str(up),
                    rcvddelta=str(down),
                )
                if step == count - 1 and rng.random() < 0.4:
                    fields["logid"] = "0000000013"
                if rng.random() < 0.85:
                    fields.update(
                        appid="41540",
                        app="Chat-A" if step < rename else "Chat-B",
                        appcat="GenAI",
                        apprisk="low" if rng.random() < 0.9 else "elevated",
                    )
                if rng.random() < 0.5:
                    fields["user"] = rng.choice(PEOPLE)
                if rng.random() < 0.3:
                    fields["osname"] = rng.choice(("os-a", "os-b"))
                records.append(traffic(start + step * interval, **fields))
            if rng.random() < 0.6:
                at = start + rng.randrange(-2, count + 2) * interval
                records.append(utm(at, "www." + rng.choice(SITES), sessionid=name, srcip=address))
        records.sort(key=lambda item: item["timestamp_ns"])
        arrival = []
        for item in records:
            arrival.append(item)
            if rng.random() < 0.06 and len(arrival) > 3:  # arrives late
                arrival.insert(len(arrival) - rng.randint(1, 3), arrival.pop())
            if rng.random() < 0.04:
                arrival.append(copy.deepcopy(item))  # delivered again
        return arrival

    def test_tail_path_stores_exactly_what_the_full_path_stores(self):
        reasons, tails, external = collections.Counter(), 0, 0
        for seed in range(8):
            rng = random.Random(seed)
            storage = "legacy" if seed % 4 == 3 else "compact"
            records = self.stream(rng)
            since = rng.choice((0, START))
            tail_min = rng.choice((1, 2, 4))
            limit = rng.choice((a.SESSION_EVENTS_LIMIT, a.SESSION_EVENTS_LIMIT, 12))
            footprints = rng.choice((2, a.FOOTPRINT_LIMIT))
            batches, position = [], 0
            while position < len(records):
                size = rng.randint(1, 8)
                batches.append(records[position : position + size])
                position += size
            prune_at = rng.randrange(len(batches) // 2, len(batches))
            fail_at, reopen_at, write_at = (rng.randrange(len(batches)) for _ in range(3))
            written = False
            with tempfile.TemporaryDirectory() as folder:
                paths = {"tail": Path(folder) / "t.sqlite", "full": Path(folder) / "f.sqlite"}

                def open_store(role):
                    store = a.Store(paths[role], WEBSITES, INVENTORY, storage_format=storage)
                    with store.db:
                        store.set_state("websites_since_ns", since)
                    return store

                def ingest(store, role, batch):
                    with (
                        mock.patch.object(
                            a, "TAIL_MIN_EVENTS", tail_min if role == "tail" else None
                        ),
                        mock.patch.object(a, "SESSION_EVENTS_LIMIT", limit),
                        mock.patch.object(a, "FOOTPRINT_LIMIT", footprints),
                    ):
                        return store.ingest(copy.deepcopy(batch))

                stores = {role: open_store(role) for role in paths}
                try:
                    for number, batch in enumerate(batches):
                        context = (seed, number)
                        if number == fail_at:
                            for role, store in stores.items():
                                with (
                                    mock.patch.object(
                                        store,
                                        "_flush_rollups",
                                        side_effect=RuntimeError("synthetic"),
                                    ),
                                    self.assertRaises(RuntimeError),
                                ):
                                    ingest(store, role, batch)
                            self.assertSameStores(stores["tail"], stores["full"], context)
                        if number == reopen_at:
                            for role in paths:
                                stores[role].close()
                                stores[role] = open_store(role)
                        if number >= write_at and not written and stores["tail"]._footprints:
                            # Another connection removes the newest record of a session
                            # the tail path holds a footprint for, in both stores.
                            session = next(reversed(stores["tail"]._footprints))
                            for path in paths.values():
                                remove_newest(path, storage, session)
                            written = True
                            external += 1
                        got = ingest(stores["tail"], "tail", batch)
                        want = ingest(stores["full"], "full", batch)
                        self.assertEqual(got, want, context)
                        derive = stores["tail"].last_derive
                        tails += derive["tail"]
                        reasons.update(derive["fallback"])
                        self.assertSameStores(stores["tail"], stores["full"], context)
                        if number == prune_at:
                            ingested = [item for part in batches[: number + 1] for item in part]
                            floor = sorted(item["timestamp_ns"] for item in ingested)[
                                len(ingested) // 2
                            ]
                            with mock.patch.object(a, "SESSION_EVENTS_LIMIT", limit):
                                for store in stores.values():
                                    store.prune(floor + 86400 * NS, ledger_days=1)
                            self.assertSameStores(stores["tail"], stores["full"], context)
                finally:
                    for store in stores.values():
                        store.close()
        self.assertGreater(tails, 20)
        self.assertGreater(external, 3)
        for reason in ("no_footprint", "not_append", "site_link"):
            self.assertTrue(reasons[reason], (reason, reasons))


if __name__ == "__main__":
    unittest.main()
