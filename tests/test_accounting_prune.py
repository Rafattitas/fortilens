"""Pruning in steps leaves the database as one prune in a single transaction did.

The hourly prune deleted an hour of old records in one transaction, and the
writer stored no batch until it ended: minutes on a busy site. Now a pass runs
in steps (Store.prune_step), each its own transaction, with batches between.
Here a reference store prunes with the earlier single-transaction code, kept
below as the oracle, and a candidate prunes in steps of a few rows; both get
the synthetic steps of the tail-path tests, and every table must be identical
after every step. The other tests cover what happens between steps.
"""

import os
import sys
import tempfile
import unittest
import unittest.mock
from copy import deepcopy
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "portable"))
sys.path.insert(0, str(ROOT / "tests"))
import accounting  # noqa: E402
import test_accounting_incremental_random as randomized  # noqa: E402
from test_accounting_incremental_random import (  # noqa: E402
    DAY,
    NS,
    Pair,
    connection,
    module_limits,
    open_store,
    perform,
    scenario,
    session_of,
    table_digests,
    tail_setting,
)
from test_accounting import CONFIG, zone_available  # noqa: E402

SEEDS = int(os.environ.get("FORTILENS_PRUNE_SEEDS") or 12)


def old_prune(store, now, ledger_days=3, summary_days=400):
    """Store.prune before it ran in steps: all of it in one transaction."""
    floor = accounting.timestamp_ns(now) - ledger_days * DAY
    ledger = store.ledger
    with store.db, ledger.write_unit():
        for session in ledger.sessions_before(floor):
            if store._footprints:
                store._footprints.pop(session, None)
            same_stamp = ledger.latest_session_events_before(session, floor)
            last = max(same_stamp, key=lambda row: accounting.event_order(row[1]))
            event = last[1]
            keep = event["fields"].get("logid") == "0000000020"
            ledger.delete_events_before(session, floor, last[0] if keep else "")
            if keep and not event.get("anchor"):
                fact = ledger.event_fact(last[0])
                event.update(
                    anchor=True,
                    generation_seed=fact["generation_seed"]
                    if fact
                    else event.get("generation_seed", event["uid"]),
                )
                ledger.update_event(event)
        ledger.delete_facts_before(floor)
        ledger.delete_deliveries_before(floor)
        if ledger.supports_skipped:
            ledger.delete_skipped_before(floor)
        maximum = store.delivery_max()
        if maximum is not None and maximum < floor:
            store.set_state("delivery_max_ns", None)

        def day(days):
            stamp = (accounting.timestamp_ns(now) - days * DAY) // NS
            return datetime.fromtimestamp(stamp, store.zone()).date().isoformat()

        cutoff = day(summary_days)
        for table in ("daily", "app_daily", "person_daily"):
            store.db.execute("DELETE FROM " + table + " WHERE day<?", (cutoff,))
        store.db.execute(
            "DELETE FROM site_daily WHERE day<?", (day(min(accounting.SITE_DAYS, summary_days)),)
        )
        stale = "NOT " + ledger.has_events_sql("session_site.session")
        gone = [
            row[0]
            for row in store.db.execute(
                "SELECT rowid FROM session_site WHERE event_ns<? AND " + stale, (floor,)
            ).fetchall()
        ]
        for rowid in gone:
            store.db.execute("DELETE FROM session_site WHERE rowid=?", (rowid,))
        store.db.execute("DELETE FROM quality WHERE day<?", (cutoff,))
        store.set_state("ledger_floor_ns", max(floor, store.state("ledger_floor_ns", 0)))
        store.set_state("summary_floor_day", cutoff)


class OraclePair(Pair):
    """The reference prunes as before, in one transaction; the candidate in steps."""

    prunes = 0

    def prune(self, now, days, where):
        with tail_setting(None):
            old_prune(self.ref, now, days)
        with tail_setting(self.tail):
            self.cand.prune(now, ledger_days=days)
        self.prunes += 1
        self.compare(where)


class PruneOracleTests(unittest.TestCase):
    def test_a_prune_in_steps_leaves_every_table_as_one_whole_prune(self):
        # Without the tail path only pruning can differ; with it, footprints a
        # pass keeps must also be right for the batches after it.
        prunes = steps = skipped = 0
        for seed in range(SEEDS):
            options, plan = scenario(seed)
            if not zone_available(options["zone"]):
                skipped += 1
                continue
            limits = {
                **options["limits"],
                "PRUNE_STEP_ROWS": 1 + seed % 4,
                "PRUNE_PAGE": 2 + seed % 2,
                "SITE_LINK_PAGE": 2,
            }
            for storage in options["storages"]:
                for tail in (None, options["tail"]):
                    with (
                        self.subTest(seed=seed, storage=storage, tail=tail),
                        tempfile.TemporaryDirectory() as folder,
                        module_limits(limits),
                    ):
                        config = {"accounting_timezone": options["zone"]}
                        pair = OraclePair(self, folder, storage=storage, config=config, tail=tail)
                        counted = count_steps(pair.cand)
                        try:
                            for number, step in enumerate(plan, 1):
                                where = "seed %d %s tail %s step %d %s" % (
                                    seed,
                                    storage,
                                    tail,
                                    number,
                                    step[0],
                                )
                                perform(pair, step, options, where)
                                counted = count_steps(pair.cand, counted)
                        finally:
                            pair.close()
                        prunes += pair.prunes
                        steps += counted[1]
        if skipped:
            self.skipTest("%d seeds need IANA timezone data (install tzdata)" % skipped)
        if SEEDS >= 12:
            # Passes ran in many steps, not one each.
            self.assertGreater(prunes, 20)
            self.assertGreater(steps, 3 * prunes)


def count_steps(store, counted=(None, 0)):
    """Follow the steps the store's passes took, through Store.last_prune."""
    last, total = counted
    if store.last_prune is not None and store.last_prune is not last:
        return store.last_prune, total + store.last_prune["steps"]
    return last, total


def batch(records):
    return [deepcopy(record) for record in records]


class PruneStepTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = {**CONFIG, "accounting_websites": True, "accounting_timezone": "UTC"}

    def stores(self):
        """Two stores with the same records: an hourly session for two days, and others."""
        result = []
        for name in ("oracle", "steps"):
            store = open_store(self.folder / (name + ".sqlite"), self.config, "compact")
            self.addCleanup(store.close)
            store.ingest(batch(connection("1", "2026-10-20T00:00:00Z", 48, interval=3600)))
            for number in range(2, 8):
                start = "2026-10-20T0%d:00:00Z" % number
                store.ingest(batch(connection(str(number), start, 3, interval=600)))
            result.append(store)
        return result

    def test_b_the_first_step_raises_the_floor_and_a_reopened_store_continues(self):
        oracle, store = self.stores()
        now = "2026-10-21T06:00:00Z"
        floor = accounting.timestamp_ns(now) - DAY
        old_prune(oracle, now, 1)
        self.assertFalse(store.prune_step(now, 1, rows=1))
        self.assertEqual(store.state("ledger_floor_ns"), floor)
        self.assertEqual(store.state("prune_pass")["phase"], "sessions")
        # From the first step on, nothing before the floor counts any more.
        with self.assertRaises(ValueError):
            store.report("2026-10-20T03:30:00Z", "2026-10-20T04:00:00Z")
        late = connection("9", "2026-10-20T04:00:00Z", 1)
        before = store.state("late_rejections", 0)
        store.ingest(batch(late))
        oracle.ingest(batch(late))
        self.assertEqual(store.state("late_rejections", 0), before + 1)
        # Its delivery is stored, stamped before the floor, and the pass removes
        # it: as a whole prune at the end of the pass would.
        old_prune(oracle, now, 1)
        path = store.path
        store.close()
        store = open_store(path, self.config, "compact")
        self.addCleanup(store.close)
        steps = 1
        while not store.prune_step("2030-01-01T00:00:00Z", 3, rows=1):
            steps += 1
        self.assertGreater(steps, 3)
        self.assertIsNone(store.state("prune_pass"))
        self.assertEqual(store.state("ledger_floor_ns"), floor)
        self.assertEqual(table_digests(store), table_digests(oracle))

    def test_c_prune_finishes_a_pass_under_way_before_its_own(self):
        oracle, store = self.stores()
        old_prune(oracle, "2026-10-21T02:00:00Z", 1)
        old_prune(oracle, "2026-10-21T08:00:00Z", 1)
        self.assertFalse(store.prune_step("2026-10-21T02:00:00Z", 1, rows=1))
        store.prune("2026-10-21T08:00:00Z", 1)
        self.assertEqual(store.last_prune["floor"], accounting.timestamp_ns("2026-10-20T08:00:00Z"))
        self.assertEqual(table_digests(store), table_digests(oracle))

    def test_d_a_failed_step_rolls_back_and_the_pass_continues(self):
        oracle, store = self.stores()
        now = "2026-10-21T06:00:00Z"
        old_prune(oracle, now, 1)
        self.assertFalse(store.prune_step(now, 1, rows=2))
        before = table_digests(store)
        original = store.ledger.delete_events_before
        calls = []

        def failing(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise sqlite3_error()
            return original(*args, **kwargs)

        store.ledger.delete_events_before = failing
        try:
            with self.assertRaises(Exception):
                store.prune_step(now, 1, rows=50)
        finally:
            del store.ledger.delete_events_before
        self.assertEqual(table_digests(store), before)
        self.assertIsNone(store._prune_anchored)
        store.prune(now, 1)
        self.assertEqual(table_digests(store), table_digests(oracle))

    def test_e_a_step_stops_at_its_time_limit(self):
        _, store = self.stores()
        moments = iter(range(0, 10**6, 5))
        with unittest.mock.patch.object(accounting.time, "monotonic", lambda: next(moments)):
            self.assertFalse(store.prune_step("2026-10-21T06:00:00Z", 1, seconds=12))
        # The deadline is 12. The clock is first read after the first session
        # (5), then after each record the scan passes (10, 15), so the step
        # stops far below its row budget: the session's five records before
        # the floor, and the session itself.
        work = store.state("prune_pass")
        self.assertEqual((work["phase"], work["steps"], work["rows"]), ("sessions", 1, 6))
        with self.assertRaises(ValueError):
            store.prune_step("2026-10-21T06:00:00Z", 1, rows=0)

    def test_f_a_session_pruned_once_keeps_its_footprint_for_the_rest_of_the_pass(self):
        pair = self.pair()
        records = connection("1", "2026-10-20T00:00:00Z", 60, interval=1800)
        pair.ingest(records[:40], "a day of a long session")
        long_session = session_of(records[0])
        for number in range(2, 12):
            short = connection(str(number), "2026-10-20T0%d:10:00Z" % (number % 10), 2, interval=60)
            pair.ingest(short, "short session %d" % number)
        # The pass prunes the long session first; a batch after that step
        # derives it in full again, which gives its new anchor a fact.
        pair.prune(accounting.timestamp_ns("2026-10-21T06:00:00Z"), 1, "first step")
        self.assertTrue(pair.pruning)
        self.assertNotIn(long_session, pair.cand._footprints)
        pair.ingest(records[40:41], "full derivation after the first step")
        self.assertIn(long_session, pair.cand._footprints)
        while pair.pruning:
            pair.prune_step("a later step")
            self.assertIn(long_session, pair.cand._footprints)
        pair.ingest(records[41:42], "tail after the pass")
        self.assertEqual(pair.cand.last_derive["tail"], 1)

    def test_g_summary_rows_expire_a_page_at_a_time(self):
        # Lowering the summary retention can expire months of rows at once.
        oracle, store = self.stores()
        for target in (oracle, store):
            with target.db:
                for number in range(30):
                    day = "2026-09-%02d" % (number + 1)
                    for device in ("device-1", "device-2", "device-3", "device-4"):
                        key = (day, device, "10")
                        target.db.execute("INSERT INTO daily VALUES(?,?,?,?)", (*key, "{}"))
                        target.db.execute(
                            "INSERT INTO app_daily VALUES(?,?,?,?,?,?)",
                            (*key, "ExampleApp", "Example", "{}"),
                        )
                        target.db.execute(
                            "INSERT INTO person_daily VALUES(?,?,?,?,?)",
                            (*key, "ann.example", "{}"),
                        )
                        target.db.execute(
                            "INSERT INTO site_daily VALUES(?,?,?,?,?)", (*key, "example.com", "{}")
                        )
                        target.db.execute(
                            "INSERT INTO quality VALUES(?,?,?,?,?)", (day, device, 1, 0, 0)
                        )
        now = "2026-10-21T06:00:00Z"
        old_prune(oracle, now, 1, summary_days=20)
        seen = []
        with unittest.mock.patch.object(accounting, "PRUNE_PAGE", 5):
            while not store.prune_step(now, 1, 20, rows=7):
                work = store.state("prune_pass")
                seen.append((work["phase"], work["rows"]))
        # Each step in the summary phase deleted two pages of five rows.
        summary = [rows for phase, rows in seen if phase == "summary"]
        self.assertGreater(len(summary), 50)
        self.assertTrue(all(0 < b - a <= 10 for a, b in zip(summary, summary[1:])))
        self.assertEqual(table_digests(store), table_digests(oracle))
        self.assertEqual(store.db.execute("SELECT min(day) FROM daily").fetchone()[0], "2026-10-20")

    def pair(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pair = Pair(self, folder.name, tail=1, prune_rows=3)
        self.addCleanup(pair.close)
        return pair


def sqlite3_error():
    import sqlite3

    return sqlite3.OperationalError("database or disk is full")


if __name__ == "__main__":
    unittest.main()
