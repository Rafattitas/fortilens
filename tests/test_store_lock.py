"""One connection serves the writer and the alert thread, so every use holds the lock.

Two threads inside one sqlite3 connection fail with SQLITE_MISUSE or, worse,
silently receive each other's row. Synthetic data only; nothing is contacted.
"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "portable"))
import accounting as a
import usage_service as u
from test_accounting import CONFIG, INVENTORY


class GuardedConnection:
    """The real connection, recording every use by a thread without the lock."""

    def __init__(self, db, lock):
        self.db, self.lock, self.used, self.unlocked = db, lock, 0, []

    def check(self, what):
        self.used += 1
        if not self.lock._is_owned():
            self.unlocked.append(what)

    def execute(self, sql, *args):
        self.check(sql)
        return self.db.execute(sql, *args)

    def executemany(self, sql, *args):
        self.check(sql)
        return self.db.executemany(sql, *args)

    def __enter__(self):
        self.check("begin")
        return self.db.__enter__()

    def __exit__(self, *exc):
        self.check("end")
        return self.db.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self.db, name)


class QuietLoki:
    base, max_records = "http://loki.invalid", 1000

    def first(self, start, end):
        return end - 3600 * a.NS

    def read(self, start, end):
        return [], {"requests": 1, "records": 0}

    def count(self, start, end):
        return 1  # more than was counted, so the late sweep reads the window again


class Loops:
    def __init__(self, count):
        self.left = count

    def is_set(self):
        return self.left <= 0

    def wait(self, _seconds):
        self.left -= 1


def unavailable(*_args, **_kwargs):
    raise OSError("synthetic")


class StoreLockTests(unittest.TestCase):
    def engine(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = a.Store(Path(folder.name) / "usage.sqlite", dict(CONFIG), INVENTORY)
        self.addCleanup(store.close)
        engine = u.Engine(store, fetch=unavailable)
        self.addCleanup(engine.close)
        engine.loki = QuietLoki()
        guard = GuardedConnection(store.db, engine.lock)
        store.db = guard
        if hasattr(store.ledger, "db"):
            store.ledger.db = guard
        self.addCleanup(setattr, store, "db", guard.db)
        return engine, store, guard

    def test_the_writer_and_the_alert_check_never_use_the_connection_unlocked(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                engine, store, guard = self.engine()
                if resumed:
                    with engine.lock, store.db:
                        store.set_state("checkpoint_ns", time.time_ns() - 3600 * a.NS)
                engine.stop = Loops(40)
                with self.assertLogs(u.LOGGER, level="WARNING"):
                    u.log_failure("synthetic_marker")
                    engine.run()
                self.assertTrue(engine.last_poll_ok, engine.last_error)
                self.assertIsNotNone(engine.prune_seconds)
                before = guard.used
                engine.alert_step()
                self.assertGreater(guard.used, before)
                self.assertGreater(guard.used, 40)
                self.assertEqual(sorted(set(guard.unlocked)), [])

    def test_two_threads_always_read_their_own_state(self):
        engine, store, _guard = self.engine()
        with engine.lock, store.db:
            store.set_state("checkpoint_ns", time.time_ns())
            store.set_state("inventory_error", "synthetic_error")
        engine.stop, wrong = threading.Event(), []
        engine.config["accounting_poll_seconds"] = 0

        def alerts():
            while not engine.stop.is_set():
                with engine.lock:
                    value = store.state("checkpoint_ns")
                if type(value) is not int:
                    wrong.append(value)

        with self.assertLogs(u.LOGGER, level="WARNING") as logs:
            u.log_failure("synthetic_marker")
            threads = [threading.Thread(target=engine.run), threading.Thread(target=alerts)]
            for thread in threads:
                thread.start()
            time.sleep(1.5)
            engine.stop.set()
            for thread in threads:
                thread.join(30)
            failures = [line for line in logs.output if "accounting_poll_failed" in line]
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual((wrong[:3], failures[:3]), ([], []))


if __name__ == "__main__":
    unittest.main()
