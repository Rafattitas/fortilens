"""Accounting days that follow the FortiGate clock, and viewer-local display time."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "portable"))
import accounting as a

sys.path.insert(0, str(ROOT / "tests"))
from test_accounting import CONFIG, INVENTORY, record  # noqa: E402

FOLLOW = {**CONFIG, "accounting_timezone": "fortigate"}
NS = 1_000_000_000


def at(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def days(store):
    return [row[0] for row in store.db.execute("SELECT DISTINCT day FROM daily ORDER BY day")]


class OffsetTests(unittest.TestCase):
    def test_fortigate_tz_field(self):
        self.assertEqual(a.parse_utc_offset("+0200"), 7200)
        self.assertEqual(a.parse_utc_offset("-0330"), -12600)
        self.assertEqual(a.parse_utc_offset("+05:45"), 20700)
        for bad in ("", "0200", "+2", "+1500", "+0260", None):
            self.assertIsNone(a.parse_utc_offset(bad), bad)
        self.assertEqual(a.offset_label(7200), "UTC+02:00")
        self.assertEqual(a.offset_label(-12600), "UTC-03:30")

    def test_offset_never_changes_event_identity(self):
        plain, stamped = record(), record(tz="+0200")
        self.assertEqual(
            a.normalize(plain, "fixture")["uid"], a.normalize(stamped, "fixture")["uid"]
        )
        self.assertEqual(a.normalize(stamped, "fixture")["utc_offset"], 7200)
        self.assertNotIn("utc_offset", a.normalize(plain, "fixture"))


class TimelineTests(unittest.TestCase):
    def test_fixed_offset_day_boundaries(self):
        zone = a.ZoneTimeline.load([[None, 7200]])
        self.assertEqual(
            datetime.fromtimestamp(at("2026-11-08T21:59:59Z"), zone).date(), date(2026, 11, 8)
        )
        self.assertEqual(
            datetime.fromtimestamp(at("2026-11-08T22:00:00Z"), zone).date(), date(2026, 11, 9)
        )
        first, last = a.period_bounds("today", "2026-11-09T10:00:00Z", zone)
        self.assertEqual(first, at("2026-11-08T22:00:00Z") * NS)

    def test_eastward_change_shortens_only_the_last_old_day(self):
        zone = a.ZoneTimeline.load([[None, "UTC"], ["2026-11-09", 7200]])
        # 8 November stays a UTC day but ends where 9 November starts in UTC+2.
        self.assertEqual(
            datetime.fromtimestamp(at("2026-11-08T21:30:00Z"), zone).date(), date(2026, 11, 8)
        )
        self.assertEqual(
            datetime.fromtimestamp(at("2026-11-08T22:30:00Z"), zone).date(), date(2026, 11, 9)
        )
        start8 = a.period_bounds("today", "2026-11-08T12:00:00Z", zone)[0]
        start9 = a.period_bounds("today", "2026-11-09T12:00:00Z", zone)[0]
        self.assertEqual(start8, at("2026-11-08T00:00:00Z") * NS)
        self.assertEqual(start9, at("2026-11-08T22:00:00Z") * NS)
        self.assertEqual((start9 - start8) // NS, 22 * 3600)

    def test_westward_change_lengthens_the_last_old_day(self):
        zone = a.ZoneTimeline.load([[None, 10800], ["2026-11-09", 7200]])
        start8 = a.period_bounds("today", "2026-11-08T12:00:00Z", zone)[0]
        start9 = a.period_bounds("today", "2026-11-09T12:00:00Z", zone)[0]
        self.assertEqual((start9 - start8) // NS, 25 * 3600)
        # The extra hour, 21:00-22:00 UTC, still belongs to 8 November.
        extra = datetime.fromtimestamp(at("2026-11-08T21:30:00Z"), zone)
        self.assertEqual(extra.date(), date(2026, 11, 8))
        self.assertEqual(a.period_bounds("today", "2026-11-08T21:30:00Z", zone)[0], start8)

    def test_week_spans_a_change(self):
        zone = a.ZoneTimeline.load([[None, "UTC"], ["2026-11-09", 7200]])
        first, last = a.period_bounds("week", "2026-11-10T12:00:00Z", zone)
        self.assertEqual(first, at("2026-11-04T00:00:00Z") * NS)


class FollowFortiGateTests(unittest.TestCase):
    def test_new_store_takes_the_first_reported_offset(self):
        store = a.Store(":memory:", FOLLOW, INVENTORY)
        self.addCleanup(store.close)
        store.ingest([record("2026-11-08T23:30:00Z", tz="+0200")])
        self.assertEqual(store.state("zone_timeline"), [[None, 7200]])
        self.assertEqual(days(store), ["2026-11-09"])
        report = store.report("2026-11-08T22:00:00Z", "2026-11-09T22:00:00Z")
        self.assertEqual(report["timezone"], "Etc/GMT-2")
        self.assertEqual(report["timezone_label"], "FortiGate time (UTC+02:00)")

    def test_a_changed_offset_applies_from_the_next_local_day(self):
        store = a.Store(":memory:", FOLLOW, INVENTORY)
        self.addCleanup(store.close)
        store.ingest([record("2026-11-08T10:00:00Z", tz="+0200")])
        # The FortiGate moves to UTC+03:00 in the afternoon of 8 November.
        store.ingest([record("2026-11-08T14:00:00Z", sessionid="11", tz="+0300")])
        self.assertEqual(store.state("zone_timeline"), [[None, 7200], ["2026-11-09", 10800]])
        # 22:30 at UTC+02:00 is still 8 November on the old offset; 9 November
        # starts at midnight UTC+03:00, 21:00 UTC, so 8 November has 23 hours.
        store.ingest([record("2026-11-08T20:30:00Z", sessionid="12", tz="+0300")])
        self.assertEqual(days(store), ["2026-11-08"])
        store.ingest([record("2026-11-08T21:30:00Z", sessionid="13", tz="+0300")])
        self.assertEqual(days(store), ["2026-11-08", "2026-11-09"])
        rows = dict(store.db.execute("SELECT day, COUNT(*) FROM daily GROUP BY day").fetchall())
        self.assertEqual(rows, {"2026-11-08": 1, "2026-11-09": 1})

    def test_reverting_before_the_change_cancels_it(self):
        store = a.Store(":memory:", FOLLOW, INVENTORY)
        self.addCleanup(store.close)
        store.ingest([record("2026-11-08T10:00:00Z", tz="+0200")])
        store.ingest([record("2026-11-08T11:00:00Z", sessionid="11", tz="+0300")])
        store.ingest([record("2026-11-08T12:00:00Z", sessionid="12", tz="+0200")])
        self.assertEqual(store.state("zone_timeline"), [[None, 7200]])

    def test_late_records_do_not_move_the_timeline_back(self):
        store = a.Store(":memory:", FOLLOW, INVENTORY)
        self.addCleanup(store.close)
        store.ingest([record("2026-11-08T12:00:00Z", tz="+0300")])
        store.ingest([record("2026-11-08T09:00:00Z", sessionid="11", tz="+0200")])
        self.assertEqual(store.state("zone_timeline"), [[None, 10800]])

    def test_existing_utc_store_switches_forward_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            store = a.Store(path, CONFIG, INVENTORY)
            store.ingest([record("2026-11-08T23:30:00Z", sessionid="1")])
            store.close()
            self.assertEqual(days_of(path, CONFIG), ["2026-11-08"])
            # Stores close inside the folder's lifetime; Windows cannot delete open files.
            follow = a.Store(path, FOLLOW, INVENTORY)
            try:
                self.assertEqual(follow.state("zone_timeline"), [[None, "UTC"]])
                self.assertEqual(follow.state("contract")["accounting_timezone"], "fortigate")
                follow.ingest([record("2026-11-09T08:00:00Z", sessionid="2", tz="+0200")])
                self.assertEqual(
                    follow.state("zone_timeline"), [[None, "UTC"], ["2026-11-10", 7200]]
                )
                # 9 November is still a UTC day; 10 November starts at 22:00 UTC.
                follow.ingest([record("2026-11-09T22:30:00Z", sessionid="3", tz="+0200")])
                self.assertEqual(days(follow), ["2026-11-08", "2026-11-09", "2026-11-10"])
            finally:
                follow.close()
            reader = a.Store.open_readonly(path, FOLLOW, INVENTORY)
            try:
                self.assertEqual(
                    datetime.fromtimestamp(at("2026-11-09T22:30:00Z"), reader.zone()).date(),
                    date(2026, 11, 10),
                )
            finally:
                reader.close()

    def test_other_contract_changes_and_going_back_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            a.Store(path, FOLLOW, INVENTORY).close()
            with self.assertRaises(ValueError):
                a.Store(path, CONFIG, INVENTORY)
            with self.assertRaises(ValueError):
                a.Store(path, {**FOLLOW, "vdom": "other"}, INVENTORY)
            # Switching zones never permits changing a bound serial.
            utc = Path(folder) / "utc.sqlite"
            a.Store(utc, {**CONFIG, "expected_devid": "FG-FIXTURE"}, INVENTORY).close()
            with self.assertRaises(ValueError):
                a.Store(utc, {**FOLLOW, "expected_devid": "FG-OTHER"}, INVENTORY)

    def test_fixed_zones_keep_their_behaviour(self):
        store = a.Store(":memory:", CONFIG, INVENTORY)
        self.addCleanup(store.close)
        store.ingest([record("2026-11-08T23:30:00Z", tz="+0200")])
        self.assertIsNone(store.state("zone_timeline"))
        self.assertEqual(days(store), ["2026-11-08"])
        report = store.report("2026-11-08T00:00:00Z", "2026-11-09T00:00:00Z")
        self.assertEqual((report["timezone"], report["timezone_label"]), ("UTC", "UTC"))


class MidnightGapTests(unittest.TestCase):
    """Egypt's spring-forward skips midnight: 2026-04-24 starts at 01:00 local time."""

    CAIRO = {**CONFIG, "accounting_timezone": "Africa/Cairo", "accounting_websites": True}
    GAP_DAY = "2026-04-23T22:00:00Z"  # 01:00 local, the first instant of 2026-04-24
    NEXT_DAY = "2026-04-24T21:00:00Z"
    THURSDAY = "2026-04-30T09:00:00Z"

    def setUp(self):
        try:
            self.zone = a.tz("Africa/Cairo")
        except ValueError as error:  # Windows Python ships no IANA data without tzdata
            self.skipTest(str(error))
        if datetime.fromtimestamp(at(self.GAP_DAY), self.zone).hour != 1:
            self.skipTest("This IANA database predates Egypt's 2023 daylight saving time")
        self.store = a.Store(":memory:", self.CAIRO, INVENTORY)
        self.addCleanup(self.store.close)
        with self.store.db:
            self.store.set_state("websites_since_ns", 0)
        site = record("2026-04-24T06:59:59Z", type="utm", subtype="app-ctrl", logid="1059028704")
        for key in ("sentdelta", "rcvddelta", "duration"):
            site["fields"].pop(key)
        site["fields"]["hostname"] = "www.example.com"
        self.store.ingest([site, record("2026-04-24T07:00:00Z", app="Example", appcat="Video")])

    def test_the_day_starts_at_its_first_existing_time(self):
        start = a.timestamp_ns(self.GAP_DAY)
        self.assertEqual(a.day_start_ns(date(2026, 4, 24), self.zone), start)
        self.assertTrue(a.starts_day(start, self.zone))
        self.assertFalse(a.starts_day(start + 3600 * NS, self.zone))
        self.assertEqual(days(self.store), ["2026-04-24"])

    def test_whole_day_reads_use_summaries_after_the_ledger_expired(self):
        self.store.prune(self.THURSDAY, ledger_days=3)
        # "Last 7 days" on the next Thursday starts on the gap day.
        start, end = a.period_bounds("week", self.THURSDAY, self.zone)
        self.assertEqual(start, a.timestamp_ns(self.GAP_DAY))
        self.assertEqual(self.store.report(start, end)["totals"]["upload_bytes"], 100)
        day = (self.GAP_DAY, self.NEXT_DAY)
        self.assertEqual(self.store.report(*day)["totals"]["download_bytes"], 200)
        self.assertEqual(self.store.applications(*day)["totals"]["upload_bytes"], 100)
        websites = self.store.websites(*day, now=self.THURSDAY)
        self.assertEqual([row["site"] for row in websites["sites"]], ["example.com"])

    def test_website_periods_may_start_or_end_on_the_gap_day(self):
        now = self.THURSDAY
        self.assertEqual(
            self.store.site_days(self.GAP_DAY, self.NEXT_DAY, now), ("2026-04-24", "2026-04-24")
        )
        self.assertEqual(
            self.store.site_days("2026-04-22T22:00:00Z", self.GAP_DAY, now),
            ("2026-04-23", "2026-04-23"),
        )
        with self.assertRaises(ValueError):
            self.store.site_days("2026-04-23T23:00:00Z", self.NEXT_DAY, now)


def days_of(path, config):
    store = a.Store.open_readonly(path, config, INVENTORY)
    try:
        return days(store)
    finally:
        store.close()


class SettingsTests(unittest.TestCase):
    def setUp(self):
        try:
            sys.path.insert(0, str(ROOT))
            from management.models import Settings
        except ImportError as error:  # management dependencies are optional here
            self.skipTest(str(error))
        self.Settings = Settings

    def test_defaults_follow_viewer_and_fortigate(self):
        fields = self.Settings.model_fields
        self.assertEqual(fields["timezone"].default, "browser")
        self.assertEqual(fields["accounting_timezone"].default, "fortigate")

    def test_console_formats_browser_as_the_viewer_zone(self):
        # Compared without whitespace: app.js is formatted code.
        script = re.sub(r"\s+", "", (ROOT / "management/static/app.js").read_text(encoding="utf-8"))
        self.assertIn(
            "functiondisplayZone(){constzone=state.view?.settings.timezone;"
            "returnzone&&zone!=='browser'?zone:undefined;}",
            script,
        )
        self.assertNotIn("settings.timezone||'UTC'", script)


if __name__ == "__main__":
    unittest.main()
