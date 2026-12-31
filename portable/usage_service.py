"""Optional single-writer usage engine and authenticated read-only reporting API."""

import argparse
import base64
import bisect
from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
import math
import os
import re
from pathlib import Path
import signal
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import accounting
import interfaces
import notifications
import wan_health


class ServiceError(ValueError):
    pass


LOGGER = logging.getLogger(__name__)


def log_failure(event, code=None, *, warning=True, detail=None, phase=None):
    """Fixed event/canonical code only; diagnostics cannot replace a failure.

    ``detail`` and ``phase`` must come from fixed vocabularies (see
    ``storage_detail``), never from an exception message.
    """
    try:
        method = LOGGER.warning if warning else LOGGER.error
        message, args = "%s", [event]
        if code is not None:
            message += " code=%s"
            args.append(code)
        if phase is not None:
            message += " phase=%s"
            args.append(phase)
        if detail is not None:
            message += " detail=%s"
            args.append(detail)
        method(message, *args)
    except Exception:
        pass


_SQLITE_CLASSES = frozenset(
    {
        "OperationalError",
        "IntegrityError",
        "DatabaseError",
        "InterfaceError",
        "ProgrammingError",
        "InternalError",
        "NotSupportedError",
        "DataError",
    }
)


def storage_detail(exc):
    """The SQLite result name of a storage failure, e.g. ``SQLITE_BUSY``.

    ``accounting_storage_unavailable`` covers every SQLite error, so the log
    could not say whether the database was locked, full or failing. The
    result name (Python 3.11+) and the exception class are canonical words;
    the message is never used, since it can quote SQL or values.
    """
    if not isinstance(exc, sqlite3.Error):
        return None
    name = getattr(exc, "sqlite_errorname", None)
    cls = type(exc).__name__
    cls = cls if cls in _SQLITE_CLASSES else "Error"
    if isinstance(name, str) and re.fullmatch(r"SQLITE_[A-Z_]{1,40}", name):
        return name + "/" + cls
    return cls


ERROR_CODES = frozenset(
    {
        "response_budget_exceeded",
        "upstream_query_incomplete",
        "invalid_response",
        "unexpected_loki_response",
        "loki_paging_budget_exhausted",
        "loki_timestamp_overflow",
        "loki_record_budget_exhausted",
        "device_endpoint_not_allowlisted",
        "accounting_storage_limit",
        "wan_history_window_outside_budget",
        "unexpected_prometheus_response",
        "report_template_unavailable",
        "reports_busy",
        "report_scan_too_long",
    }
)
# The console gateway gives up on a request after 30 seconds. Reads share one
# snapshot connection, so one slow report queues everything behind it: a request
# waits this long for its turn, and a raw-record scan runs at most this long,
# so either one ends with its reason instead of a gateway timeout.
READ_WAIT_SECONDS = 10
REPORT_SCAN_SECONDS = 15
REPORT_RETRY_SECONDS = 600
# Lines Loki stores after the poll has passed them (a restart, a retried push)
# are found by comparing counts over recent windows and read again.
LATE_SWEEP_SECONDS = 600
# A failed hourly prune is tried again after this long, not before every batch.
PRUNE_RETRY_SECONDS = 600
# The hourly prune runs in steps of at most about this long, with a batch after
# each, so processing lag grows by one step instead of the whole prune.
PRUNE_STEP_SECONDS = 10
LATE_WINDOW_SECONDS = 1800
LATE_BUCKET_SECONDS = 300
# Rules whose subject starts with a WAN line name.
LINE_RULES = frozenset(
    ("line_down", "line_slow", "line_starved", "line_loss", "line_full", "checks_disagree")
)


def watched(key, lines, speeds):
    """Whether an alert key still concerns a watched line, or a line with a speed."""
    rule, _, subject = key.partition(":")
    line = subject.split(" · ")[0]
    if rule in LINE_RULES:
        return line in lines
    if rule == "heavy_device":
        return line in speeds
    return True


# Readers see these instead of the generic "evidence unavailable".
ERROR_MESSAGES = {
    "reports_busy": "The report service is busy with another long request. Try again in a minute. "
    "If this keeps happening, open Health: a clock difference between this server and the FortiGate is a common cause.",
    "report_scan_too_long": "This range needs more raw records than can be read in time. "
    "Choose whole days, or a shorter part of today.",
}


def fetch_json(
    base, route, params=None, *, timeout=25, headers=None, context=None, budget=32 * 1024 * 1024
):
    url = base.rstrip("/") + route + ("?" + urllib.parse.urlencode(params) if params else "")
    request = urllib.request.Request(url, headers=headers or {}, method="GET")
    handlers = [urllib.request.ProxyHandler({}), interfaces.NoRedirect()]
    if context:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
        body = response.read(budget + 1)
    if len(body) > budget:
        raise ServiceError("response_budget_exceeded")
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError):
        raise ServiceError("invalid_response") from None
    if not isinstance(result, dict):
        raise ServiceError("invalid_response")
    if result.get("status") not in (None, "success") or result.get("warnings"):
        raise ServiceError("upstream_query_incomplete")
    return result


LIVE_ROUTE = "/api/v2/monitor/fortiview/statistics"
INTERFACE_ROUTE = "/api/v2/monitor/system/interface"
LIVE_ROWS = 500
MIN_STEP_SECONDS = 1
LIVE_CACHE_SECONDS = 5
# At most this long behind another Live read (two FortiView reads and a counter sample).
LIVE_WAIT_SECONDS = 20
# A shared reading older than this is no longer live: busy instead, so the
# heavy-device alert never acts on a reading more than a minute old.
LIVE_SHARE_SECONDS = 60


def fv_rows(response):
    """FortiView realtime rows; anything else is rejected, never read as zero."""
    results = response.get("results") if isinstance(response, dict) else None
    rows = results.get("details") if isinstance(results, dict) else results
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ServiceError("invalid_response")
    return rows


def _rate(row, key):
    value = row.get(key, 0)
    return (
        value
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
        else 0
    )


# FortiOS versions checked against a real device. Other versions are expected to
# work but may name or shape API fields differently; see docs/operations/COMPATIBILITY.md.
TESTED_FORTIOS = ("7.2.14",)
# FortiView source-row fields that Live usage cannot do without.
LIVE_FIELDS = ("dstintf", "srcaddr", "rx_bandwidth", "tx_bandwidth")
DEVICE_INFO_SECONDS = 3600
DEVICE_RETRY_SECONDS = 300
LIVE_CHECK_SECONDS = 3600
INSIGHT_BUCKETS = 1008  # 7 days of 10-minute intervals
SDWAN_ROUTE = "/api/v2/cmdb/system/sdwan"  # read-only: the configured rules
SDWAN_CACHE_SECONDS = 300
# read-only: firewall address objects, to tell which SD-WAN rule a device's source matches
ADDRESS_ROUTE = "/api/v2/cmdb/firewall/address"
ADDRGRP_ROUTE = "/api/v2/cmdb/firewall/addrgrp"
INCIDENT_MAX_SECONDS = 12 * 3600
# Line volume from the interface counters: longest custom period and how long a result is kept.
VOLUME_MAX_DAYS = 92
VOLUME_CACHE_SECONDS = 60


WAN_SDWAN_METRICS = (
    "up|fortigate_virtual_wan_status|fortigate_virtual_wan_latency_seconds"
    "|fortigate_virtual_wan_latency_jitter_seconds|fortigate_virtual_wan_packet_loss_ratio"
    "|fortigate_virtual_wan_active_sessions"
)
WAN_COUNTER_METRICS = (
    "fortigate_interface_link_up|fortigate_interface_receive_bytes_total"
    "|fortigate_interface_transmit_bytes_total"
)
WAN_COUNTER_POINTS = 20  # the bandwidth estimate uses the newest 20 counter samples


def wan_queries(c, seconds, scrape, freshness):
    """The Prometheus range selectors behind /api/wan.

    Only the WAN lines, the VDOM and the configured health check are read: the
    rest used to be dropped after parsing, and over 7 days it could be most of
    a reply large enough to exhaust the worker's memory. Link state and the
    interface counters are read over a short window, since only their newest
    samples are used. A missing label reads as empty in PromQL, so a trailing
    "|" keeps series without that label, as the parser does.
    """
    names = c.get("confirmed_wan_interfaces") or c.get("wan_interfaces") or []
    scope = ',job="fortigate",instance=' + json.dumps(c["fortigate_host"])
    if c.get("vdom"):
        scope += ",vdom=~" + json.dumps(re.escape(c["vdom"]) + "|")
    lines = "|".join(re.escape(n) for n in names)
    sdwan = scope
    if names:
        sdwan += ",interface=~" + json.dumps(lines + "|")
    if c.get("sla"):
        sdwan += ",sla=~" + json.dumps(re.escape(c["sla"]) + "|")
    counters = scope + (",name=~" + json.dumps(lines) if names else "")
    short = int(min(seconds, WAN_COUNTER_POINTS * scrape + 2 * freshness))
    return [
        "{__name__=~" + json.dumps(WAN_SDWAN_METRICS) + sdwan + "}[" + str(seconds) + "s]",
        "{__name__=~" + json.dumps(WAN_COUNTER_METRICS) + counters + "}[" + str(short) + "s]",
    ]


# Series every working collection returns: interface link state and SD-WAN state.
CORE_SERIES_QUERY = (
    'count(fortigate_interface_link_up{job="fortigate"})'
    ' or count(fortigate_virtual_wan_status{job="fortigate"})'
)


def fortigate_reachable(up, probes, core_series):
    """Whether the FortiGate API answers, from the exporter's scrape results.

    `up` is 0 when the exporter itself did not answer the scrape. `probe_success`
    is 0 when any selected probe failed, which can be one optional or
    permission-limited endpoint while the FortiGate answers everything else;
    only when no core series arrived either is the FortiGate unreachable.
    `core_series` is called only then. None means there is no evidence.
    """
    if not up and not probes:
        return None
    if up and min(up) < 1:
        return False
    if probes and min(probes) < 1:
        return core_series()
    return True


def fortios_support(version):
    """How far a FortiOS version is covered by real-device checks."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", str(version or ""))
    if not match:
        return {"level": "UNKNOWN", "message": "The FortiOS version has not been read yet."}
    plain = ".".join(match.groups())
    tested = ", ".join(TESTED_FORTIOS)
    if plain in TESTED_FORTIOS:
        return {
            "level": "TESTED",
            "message": "FortiOS " + plain + " has been checked on a real device.",
        }
    if any(t.startswith(match[1] + "." + match[2] + ".") for t in TESTED_FORTIOS):
        return {
            "level": "SAME_BRANCH",
            "message": "FortiOS "
            + plain
            + " has not been checked itself; "
            + tested
            + " on the same branch has.",
        }
    return {
        "level": "UNTESTED",
        "message": "FortiOS "
        + plain
        + " has not been checked on a real device (checked: "
        + tested
        + "). Reports from logs are expected to work; Live usage is the most version-sensitive.",
    }


def _bandwidth(row):
    return _rate(row, "rx_bandwidth") + _rate(row, "tx_bandwidth")


def check_live_rows(rows):
    """Fields this FortiOS left out, and whether it honoured the bandwidth sort.

    FortiOS silently ignores an unsupported sort (it returns session order), so
    the order is checked instead of trusted.
    """
    missing = [field for field in LIVE_FIELDS if rows and not any(field in row for row in rows)]
    ordered = all(_bandwidth(a) >= _bandwidth(b) for a, b in zip(rows, rows[1:]))
    return missing, ordered


def build_live(
    sources, applications, wan, inventory, vdom, by_mac, by_ip, catalog, now, interface_links=None
):
    """Group FortiView rows that leave through a WAN interface.

    FortiView reports bits per second from the source's side: tx is what the
    source sends (upload) and rx what it receives (download).
    """
    wan = set(wan)

    def app_label(entry):
        appid = str(entry.get("id", ""))
        known = catalog.get(appid)
        if known:
            return {
                "appid": appid,
                "app": known["app"],
                "category": known.get("category") or None,
                "risk": known.get("risk") or None,
            }
        if appid in ("", "0"):
            return {
                "appid": None,
                "app": str(entry.get("name") or "Unidentified"),
                "category": None,
                "risk": None,
            }
        return {"appid": appid, "app": None, "category": None, "risk": None}

    totals = {"download_bps": 0, "upload_bps": 0, "sessions": 0}
    links, devices, segments, apps = {}, {}, {}, {}
    for row in sources:
        out = str(row.get("dstintf", ""))
        if out not in wan:
            continue
        down, up, sessions = (
            _rate(row, "rx_bandwidth"),
            _rate(row, "tx_bandwidth"),
            int(_rate(row, "sessions")),
        )
        totals["download_bps"] += down
        totals["upload_bps"] += up
        totals["sessions"] += sessions
        link = links.setdefault(
            out, {"interface": out, "download_bps": 0, "upload_bps": 0, "sessions": 0}
        )
        link["download_bps"] += down
        link["upload_bps"] += up
        link["sessions"] += sessions
        mac = str(row.get("srcmac") or "").lower()
        ip = str(row.get("srcaddr") or "")
        known = by_mac.get(mac) if mac else None
        known = known or by_ip.get(ip)
        vlan = interfaces.map_source_interface(inventory, vdom, str(row.get("srcintf", "")))
        key = mac or ip
        device = devices.setdefault(
            key,
            {
                "device_id": known and known["device_id"],
                "hostname": (known or {}).get("hostname", ""),
                "ip": ip,
                "mac": mac,
                "profile": (known or {}).get("profile"),
                "vlan": vlan,
                "download_bps": 0,
                "upload_bps": 0,
                "sessions": 0,
                "apps": {},
                "lines": {},
            },
        )
        device["download_bps"] += down
        device["upload_bps"] += up
        device["sessions"] += sessions
        # Per line, so an alert can name the device that fills one.
        per_line = device["lines"].setdefault(
            out, {"download_bps": 0, "upload_bps": 0, "sessions": 0}
        )
        per_line["download_bps"] += down
        per_line["upload_bps"] += up
        per_line["sessions"] += sessions
        for entry in row.get("apps") or []:
            if isinstance(entry, dict):
                label = app_label(entry)
                name = label["app"] or "Application " + str(label["appid"])
                device["apps"][name] = device["apps"].get(name, 0) + int(_rate(entry, "count"))
        segment = segments.setdefault(
            vlan["key"], {"vlan": vlan, "download_bps": 0, "upload_bps": 0, "devices": set()}
        )
        segment["download_bps"] += down
        segment["upload_bps"] += up
        segment["devices"].add(key)
    for row in applications:
        if str(row.get("dstintf", "")) not in wan:
            continue
        entries = [e for e in row.get("apps") or [] if isinstance(e, dict)]
        label = (
            app_label(entries[0])
            if entries
            else {"appid": None, "app": "Unidentified", "category": None, "risk": None}
        )
        key = label["appid"] or label["app"]
        app = apps.setdefault(key, {**label, "download_bps": 0, "upload_bps": 0, "sessions": 0})
        app["download_bps"] += _rate(row, "rx_bandwidth")
        app["upload_bps"] += _rate(row, "tx_bandwidth")
        app["sessions"] += int(_rate(row, "sessions"))

    def ordered(values):
        return sorted(values, key=lambda x: -(x["download_bps"] + x["upload_bps"]))

    for device in devices.values():
        device["top_apps"] = [
            name for name, _ in sorted(device.pop("apps").items(), key=lambda x: -x[1])[:3]
        ]
    for segment in segments.values():
        segment["devices"] = len(segment["devices"])
    listed = {"download_bps": totals["download_bps"], "upload_bps": totals["upload_bps"]}
    totals_source = "LISTED_SESSIONS"
    measured = [x for x in (interface_links or []) if x.get("download_bps") is not None]
    if measured:
        # Interface counters cover every session, including sources past the page.
        totals["download_bps"] = sum(x["download_bps"] for x in measured)
        totals["upload_bps"] = sum(x["upload_bps"] for x in measured)
        totals_source = "INTERFACE_COUNTERS"
        link_rows = sorted(
            interface_links, key=lambda x: -((x["download_bps"] or 0) + (x["upload_bps"] or 0))
        )
    else:
        link_rows = ordered(links.values())
    return {
        "observed_at": now,
        "source": "FORTIVIEW_REALTIME",
        "unit": "bits_per_second",
        "totals": {**totals, "devices": len(devices)},
        "totals_source": totals_source,
        "listed": listed,
        "listed_sources": len(sources),
        "truncated": len(sources) >= LIVE_ROWS,
        "links": link_rows,
        "devices": ordered(devices.values()),
        "vlans": ordered(segments.values()),
        "applications": ordered(apps.values()),
        "wan_interfaces": sorted(wan),
        "note": "Live estimates from FortiGate realtime session statistics for traffic leaving through WAN interfaces. They are not recorded usage totals.",
    }


def loki_rows(response):
    """Reject malformed pages before a caller can advance its checkpoint."""
    data = response.get("data") if isinstance(response, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("resultType") != "streams"
        or not isinstance(data.get("result"), list)
    ):
        raise ServiceError("unexpected_loki_response")
    rows = []
    for stream in data["result"]:
        values = stream.get("values") if isinstance(stream, dict) else None
        if not isinstance(values, list):
            raise ServiceError("unexpected_loki_response")
        for value in values:
            if (
                not isinstance(value, (list, tuple))
                or len(value) != 2
                or not isinstance(value[1], str)
            ):
                raise ServiceError("unexpected_loki_response")
            try:
                stamp = int(value[0])
            except (ValueError, TypeError, OverflowError):
                raise ServiceError("unexpected_loki_response") from None
            if isinstance(value[0], bool) or not 0 <= stamp < 2**63:
                raise ServiceError("unexpected_loki_response")
            rows.append({"timestamp_ns": stamp, "line": value[1]})
    return rows


class LokiReader:
    def __init__(self, base, *, limit=2000, requests=31, records=30000, fetch=fetch_json):
        self.base, self.limit, self.max_requests, self.max_records, self.fetch = (
            base,
            limit,
            requests,
            records,
            fetch,
        )

    def first(self, start, end):
        while start < end:
            stop = min(end, start + 30 * 86400 * accounting.NS)
            result = self.fetch(
                self.base,
                "/loki/api/v1/query_range",
                {
                    "query": '{job="fortigate-syslog"}',
                    "start": str(start),
                    "end": str(stop - 1),
                    "direction": "forward",
                    "limit": "1",
                },
            )
            stamps = [row["timestamp_ns"] for row in loki_rows(result)]
            if stamps:
                return min(stamps)
            start = stop
        return None

    def count(self, start, end):
        """How many lines Loki holds in [start, end); both on whole seconds."""
        seconds = (end - start) // accounting.NS
        if seconds <= 0 or start % accounting.NS or end % accounting.NS:
            raise ValueError("Count windows are whole seconds")
        response = self.fetch(
            self.base,
            "/loki/api/v1/query",
            {
                # The range is (time - seconds, time]: with time one nanosecond
                # before end it is exactly [start, end).
                "query": 'sum(count_over_time({job="fortigate-syslog"}[' + str(seconds) + "s]))",
                "time": str(end - 1),
            },
        )
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or data.get("resultType") != "vector":
            raise ServiceError("unexpected_loki_response")
        result = data.get("result")
        if not isinstance(result, list) or len(result) > 1:
            raise ServiceError("unexpected_loki_response")
        if not result:
            return 0
        try:
            value = float(result[0]["value"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            raise ServiceError("unexpected_loki_response") from None
        if not 0 <= value < 2**53:
            raise ServiceError("unexpected_loki_response")
        return int(value)

    def read(self, start, end):
        budget = {"requests": 0, "records": 0}

        def page(a, b):
            budget["requests"] += 1
            if budget["requests"] > self.max_requests:
                raise ServiceError("loki_paging_budget_exhausted")
            # Loki's endpoint includes both boundaries; the engine uses [a,b).
            response = self.fetch(
                self.base,
                "/loki/api/v1/query_range",
                {
                    "query": '{job="fortigate-syslog"}',
                    "start": str(a),
                    "end": str(b - 1),
                    "direction": "forward",
                    "limit": str(self.limit),
                },
            )
            rows = loki_rows(response)
            if len(rows) >= self.limit:
                if b - a <= 1:
                    raise ServiceError("loki_timestamp_overflow")
                middle = (a + b) // 2
                return page(a, middle) + page(middle, b)
            budget["records"] += len(rows)
            if budget["records"] > self.max_records:
                raise ServiceError("loki_record_budget_exhausted")
            return rows

        return page(start, end), budget


def safe_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return (
            "http_" + str(exc.code)
            if type(exc.code) is int and 100 <= exc.code <= 599
            else "upstream_unavailable"
        )
    if isinstance(exc, ServiceError):
        return str(exc) if str(exc) in ERROR_CODES else "upstream_unavailable"
    if isinstance(exc, sqlite3.Error):
        return "accounting_storage_unavailable"
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return "timeout"
    if isinstance(reason, ssl.SSLError):
        return "tls_verification_failed"
    if isinstance(exc, (ValueError, UnicodeError)):
        return "invalid_response"
    return "upstream_unavailable"


class Engine:
    def __init__(
        self,
        store,
        *,
        loki="http://loki:3100",
        prometheus="http://prometheus:9090",
        token_file=None,
        config_root=None,
        fetch=fetch_json,
    ):
        self.store, self.config, self.lock = store, store.config, threading.RLock()
        self.loki = LokiReader(loki, fetch=fetch)
        self.prometheus, self.fetch, self.token_file, self.config_root = (
            prometheus,
            fetch,
            token_file,
            config_root,
        )
        self.stop = threading.Event()
        self.last_poll_ok = False
        self.last_error = "not_started"
        self.last_attempt = None
        self.wan_cache = {"status": "UNAVAILABLE", "interfaces": []}
        self._insight_cache = {}
        self._sdwan_cache = None
        self._address_cache = None
        self._volume_cache = OrderedDict()
        self._initial_inventory = json.loads(json.dumps(store.inventory))
        # Alerts: state beside the database, secrets read fresh at every step.
        self.alerts = notifications.Alerts(None)
        self.notify_file = None
        self._delay_baseline = (0, {})
        self._report_retry = {}
        self._late_seen = {}
        self._traffic_baseline = (None, {})
        self.read_lock = threading.RLock()
        self._reader = None
        self._reader_identity = None
        self._report_cache = OrderedDict()
        self._diagnostics_cache = None
        self.live_lock = threading.Lock()
        self._live_cache = None
        self._live_failure = None
        self._interface_sample = None
        self.step_seconds = None
        # The hourly prune: when its next step is due, whether a pass is under
        # way, and the time the last finished pass and its longest step took,
        # lock waits and commits included.
        self.prune_due = 0
        self.prune_pending = False
        self.prune_seconds = None
        self.prune_longest_step_seconds = None
        self.device = None
        self._device_attempt = None
        self.live_compatibility = None

    @contextmanager
    def _read_snapshot(self):
        if self.store.path is None:
            # Ordinary in-memory databases are private to their one connection.
            # This compatibility path is not used by the deployed file store.
            with self.lock:
                yield self.store, None
            return
        # Waiting without a limit let requests pile up behind one slow report
        # until every page timed out; a bounded wait answers with the reason.
        if not self.read_lock.acquire(timeout=READ_WAIT_SECONDS):
            raise ServiceError("reports_busy")
        try:
            info = self.store.path.stat()
            identity = (info.st_dev, info.st_ino)
            if self._reader is None or self._reader_identity != identity:
                if self._reader is not None:
                    self._reader.close()
                self._reader = None
                self._report_cache.clear()
                self._diagnostics_cache = None
                self._reader = self.store.reader()
                self._reader_identity = identity
            reader = self._reader
            reader.db.execute("BEGIN")
            try:
                # The first SELECT pins the committed snapshot before reading
                # its connection-local data_version. Never use immutable=1 or
                # read_uncommitted on this live WAL database.
                expected = {
                    key: self.config.get(key)
                    for key in ("accounting_timezone", "source_id", "vdom", "expected_devid")
                }
                if reader.state("contract") != expected:
                    raise ValueError(
                        "Accounting identity/timezone contract changed; review the existing database"
                    )
                reader._load_zone()
                version = (identity, reader.db.execute("PRAGMA data_version").fetchone()[0])
                reader.inventory = reader.state("inventory", self._initial_inventory)
                yield reader, version
            finally:
                reader.db.rollback()
        finally:
            self.read_lock.release()

    def _bounds(self, store, period, at, start, end):
        """Period bounds, and how far the newest record is ahead of this server's clock.

        Received records cannot come from the future. When the FortiGate clock runs
        ahead of this server's, its newest records carry later times than this
        server's now. A period ending at now would then cut today short and read
        every raw record of the day, so a period that ends now ends after the
        newest record instead. Explicit ends and custom ranges are kept as given.
        """
        ahead = 0
        if at is None:
            at = time.time_ns()
            newest = store.newest_record_ns() if period != "custom" else None
            if newest is not None and newest >= at:
                ahead = (newest - at) / accounting.NS
                at = newest + accounting.NS
        first, last = accounting.period_bounds(
            period, at, accounting.zone_of(self.config), start=start, end=end
        )
        return first, last, ahead

    def close(self):
        with self.read_lock:
            if self._reader is not None:
                self._reader.close()
            self._reader = None
            self._report_cache.clear()
            self._diagnostics_cache = None

    def _snapshot_diagnostics(self, store, version):
        if (
            version is None
            or self._diagnostics_cache is None
            or self._diagnostics_cache[0] != version
        ):
            details = store.diagnostics()
            if version is not None:
                self._diagnostics_cache = (version, details)
        else:
            details = self._diagnostics_cache[1]
        details = dict(details)
        checkpoint = details.get("checkpoint_ns")
        details.update(
            last_poll_ok=self.last_poll_ok,
            last_error=self.last_error,
            last_attempt=self.last_attempt,
            processing_lag_seconds=max(0, time.time() - checkpoint / accounting.NS)
            if checkpoint
            else None,
            inventory_error=store.state("inventory_error"),
            last_failure_seconds=store.state("last_failure_seconds"),
            loki_timestamps_at_receipt=self.config.get("loki_receive_timestamps", False),
        )
        # Present once a record arrived after this was introduced.
        details.update(store.state("source_scope") or {})
        return details

    def _note_scope(self, result):
        """Totals of new records from the configured FortiGate and VDOM and from
        any other, with the newest other source, kept for doctor.

        Records from another serial number or VDOM, for example after the
        FortiGate was replaced or an HA cluster failed over to a unit with
        another serial, are received but never counted. Call inside a write.
        """
        inside, outside = result.get("in_scope_records", 0), result.get("unscoped_records", 0)
        if not inside and not outside:
            return
        scope = self.store.state("source_scope") or {}
        scope["in_scope_records"] = scope.get("in_scope_records", 0) + inside
        scope["unscoped_records"] = scope.get("unscoped_records", 0) + outside
        if result.get("last_in_scope_ns") is not None:
            scope["last_in_scope_ns"] = max(
                result["last_in_scope_ns"], scope.get("last_in_scope_ns") or 0
            )
        other = result.get("last_unscoped")
        if other and other["record_ns"] >= (scope.get("last_unscoped_ns") or 0):
            scope["last_unscoped_ns"] = other["record_ns"]
            scope["last_unscoped_devid"] = other["devid"]
            scope["last_unscoped_vd"] = other["vd"]
        self.store.set_state("source_scope", scope)

    def inventory(self):
        with self._read_snapshot() as (store, _version):
            return json.loads(json.dumps(store.inventory))

    def live(self, now=None):
        """Current Internet bandwidth from FortiGate's realtime FortiView session view.

        Read-only and cached for a few seconds so several open pages share one
        pair of requests. These are FortiGate estimates of current sessions, not
        recorded accounting totals.
        """
        given, asked = now, time.monotonic()

        def after_wait():
            # A caller's time was read before the wait for the lock; add the wait.
            return time.time() if given is None else given + (time.monotonic() - asked)

        if not self.live_lock.acquire(timeout=LIVE_WAIT_SECONDS):
            # Another read is still waiting on the FortiGate. Share its last
            # result instead of queueing behind it; with none recent, say busy.
            cached = self._live_cache
            if cached and after_wait() - cached[0] <= LIVE_SHARE_SECONDS:
                return json.loads(cached[1])
            raise ServiceError("reports_busy")
        try:
            # Read the time after waiting, so a queued request can use the result
            # the request ahead of it just stored.
            now = after_wait()
            if self._live_cache and now - self._live_cache[0] < LIVE_CACHE_SECONDS:
                return json.loads(self._live_cache[1])
            # A FortiGate that just failed is not asked again for a few seconds:
            # several open pages and the alert check would otherwise each wait on it.
            failed = self._live_failure
            if failed and 0 <= now - failed[0] < LIVE_CACHE_SECONDS:
                raise ServiceError(failed[1])
            # FortiView returns rows in session order unless asked; sort_by
            # bandwidth makes a bounded page the busiest sources, not arbitrary ones.
            fixed = {"realtime": "true", "count": str(LIVE_ROWS), "sort_by": "bandwidth"}
            # Each part is read on its own: a FortiOS without one of them still
            # shows the others, and says which part is missing.
            problems = {}

            def attempt(name, read):
                try:
                    return read()
                except (ServiceError, OSError, ValueError) as exc:
                    problems[name] = safe_error(exc)
                    return None

            sources = attempt(
                "fortiview",
                lambda: fv_rows(self.read_device(LIVE_ROUTE, {**fixed, "report_by": "source"})),
            )
            applications = (
                attempt(
                    "applications",
                    lambda: fv_rows(
                        self.read_device(LIVE_ROUTE, {**fixed, "report_by": "application"})
                    ),
                )
                if sources is not None
                else None
            )
            links = attempt("interface_counters", lambda: self.interface_rates(time.monotonic))
            if sources is None and links is None:
                self.live_compatibility = {
                    "checked_at": now,
                    "fortiview": "UNAVAILABLE",
                    "fortiview_error": problems["fortiview"],
                    "applications": "UNAVAILABLE",
                    "interface_counters": "UNAVAILABLE",
                    "missing_fields": [],
                    "sorted_by_device": None,
                }
                code = (
                    problems["fortiview"]
                    if problems["fortiview"] in ERROR_CODES
                    else "upstream_unavailable"
                )
                self._live_failure = (now, code)
                raise ServiceError(code)
            self._live_failure = None
            missing, ordered = check_live_rows(sources or [])
            if not ordered:
                sources = sorted(sources, key=lambda row: -_bandwidth(row))
            if applications and not check_live_rows(applications)[1]:
                applications = sorted(applications, key=lambda row: -_bandwidth(row))
            with self._read_snapshot() as (store, _version):
                by_mac, by_ip = store.recent_identities()
                ids = {
                    str(a.get("id"))
                    for row in (applications or []) + (sources or [])
                    for a in row.get("apps") or []
                    if isinstance(a, dict)
                }
                catalog = store.app_catalog(ids)
                inventory = store.inventory
            wan = (
                self.config.get("confirmed_wan_interfaces")
                or self.config.get("wan_interfaces")
                or []
            )
            result = build_live(
                sources or [],
                applications or [],
                wan,
                inventory,
                self.config.get("vdom", ""),
                by_mac,
                by_ip,
                catalog,
                now,
                interface_links=links,
            )
            compatibility = {
                "checked_at": now,
                "fortiview": "UNAVAILABLE"
                if sources is None
                else "FIELDS_MISSING"
                if missing
                else "OK",
                "fortiview_error": problems.get("fortiview"),
                "missing_fields": missing,
                "sorted_by_device": ordered if sources is not None else None,
                "applications": "UNAVAILABLE" if applications is None else "OK",
                "interface_counters": "UNAVAILABLE" if links is None else "OK",
            }
            self.live_compatibility = compatibility
            result["compatibility"] = {**compatibility, "fortios": self.device_summary()}
            self._live_cache = (now, json.dumps(result))
            return result
        finally:
            self.live_lock.release()

    def device_summary(self):
        device = self.device or {}
        return {
            "version": device.get("version"),
            "build": device.get("build"),
            **fortios_support(device.get("version")),
        }

    def _remember_device(self, response):
        """Every FortiOS REST reply names the firmware; keep it for diagnostics."""
        version = response.get("version") if isinstance(response, dict) else None
        if isinstance(version, str) and re.fullmatch(r"v?\d+\.\d+\.\d+", version):
            build = response.get("build")
            self.device = {
                "version": version.lstrip("v"),
                "build": build if type(build) is int else None,
                "observed_at": time.time(),
            }

    def fortigate_diagnostics(self, now=None):
        """FortiOS version and Live usage support, refreshed at most hourly.

        Read-only. A failed read is retried after five minutes, so a FortiGate
        that is down cannot slow every diagnostics request.
        """
        now = time.time() if now is None else now
        error = None
        if self.token_file:
            if not self.device or now - self.device["observed_at"] > DEVICE_INFO_SECONDS:
                if (
                    self._device_attempt is None
                    or now - self._device_attempt[0] > DEVICE_RETRY_SECONDS
                ):
                    try:
                        self.read_device("/api/v2/monitor/system/status", {})
                        self._device_attempt = (now, None)
                    except (ServiceError, OSError, ValueError) as exc:
                        self._device_attempt = (now, safe_error(exc))
                error = self._device_attempt[1]
            live = self.live_compatibility
            if live is None or now - live["checked_at"] > LIVE_CHECK_SECONDS:
                try:
                    self.live(now)
                except (ServiceError, OSError, ValueError, sqlite3.Error):
                    pass
        return {
            **self.device_summary(),
            "error": error,
            "api_configured": bool(self.token_file),
            "live": self.live_compatibility,
        }

    def interface_rates(self, clock, pause=1.0):
        """WAN interface bits per second from two counter readings.

        Totals from interface counters stay exact however many sources there
        are; FortiView rows are a bounded page. A reading older than a minute is
        retaken one second apart. A counter that went backwards gives no rate.
        """
        wan = self.config.get("confirmed_wan_interfaces") or self.config.get("wan_interfaces") or []

        def sample():
            response = self.read_device(INTERFACE_ROUTE, {})
            results = response.get("results") if isinstance(response, dict) else None
            if not isinstance(results, dict):
                raise ServiceError("invalid_response")
            counters = {}
            for name in wan:
                row = results.get(name)
                if isinstance(row, dict) and all(
                    type(row.get(k)) is int and row[k] >= 0 for k in ("rx_bytes", "tx_bytes")
                ):
                    counters[name] = (row["rx_bytes"], row["tx_bytes"])
            return clock(), counters

        previous = self._interface_sample
        if previous is None or clock() - previous[0] > 60:
            previous = sample()
            time.sleep(pause)
        current = sample()
        self._interface_sample = current
        elapsed = current[0] - previous[0]
        # The FortiGate's own per-line session count, refreshed each minute with WAN health.
        sessions = {
            i.get("interface"): i.get("sessions")
            for i in (self.wan_cache or {}).get("interfaces", [])
            if isinstance(i, dict)
        }
        links = []
        for name in wan:
            old, new = previous[1].get(name), current[1].get(name)
            rate = None
            if old and new and elapsed > 0 and new[0] >= old[0] and new[1] >= old[1]:
                rate = ((new[0] - old[0]) * 8 / elapsed, (new[1] - old[1]) * 8 / elapsed)
            links.append(
                {
                    "interface": name,
                    "download_bps": round(rate[0]) if rate else None,
                    "upload_bps": round(rate[1]) if rate else None,
                    "measured_seconds": round(elapsed, 1) if rate else None,
                    "sessions_now": sessions.get(name),
                }
            )
        return links

    def read_device(self, route, params):
        if route not in (
            "/api/v2/monitor/router/lookup",
            "/api/v2/monitor/system/status",
            LIVE_ROUTE,
            INTERFACE_ROUTE,
            SDWAN_ROUTE,
            ADDRESS_ROUTE,
            ADDRGRP_ROUTE,
        ):
            raise ServiceError("device_endpoint_not_allowlisted")
        c = self.config
        token = Path(self.token_file).read_text().strip()
        ca = c.get("api_ca_file")
        if ca and not Path(ca).is_absolute():
            ca = str(Path(self.config_root) / ca)
        context = ssl.create_default_context(cafile=ca or None)
        if c.get("api_tls_verify", True) is False:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        host = c["fortigate_host"]
        host = "[" + host + "]" if ":" in host else host
        response = self.fetch(
            "https://" + host + ":" + str(c["api_port"]),
            route,
            {"vdom": c["vdom"], **params},
            headers={"Authorization": "Bearer " + token},
            context=context,
            timeout=15,
            budget=8 * 1024 * 1024,
        )
        self._remember_device(response)
        return response

    def refresh_inventory(self):
        if not self.token_file:
            return
        try:
            token = Path(self.token_file).read_text().strip()

            def exporter_request(_p, _c, path, **options):
                params = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                return self.fetch(
                    self.prometheus, "/api/v1/query", {"query": params["query"][0]}, timeout=15
                )

            report = interfaces.collect(
                self.config,
                token,
                installation=self.config_root,
                use_api=True,
                request=exporter_request,
            )
            with self.lock, self.store.db:
                # An unchanged mapping keeps its original verification time, so
                # an hourly refresh does not mark recent records as unmapped.
                report = accounting.carry_mapping_since(self.store.inventory, report)
                self.store.inventory = report
                self.store.set_state("inventory", report)
                reason = next(
                    (
                        note.split(":", 1)[0]
                        for note in report.get("notes", [])
                        if note.startswith("api_http_")
                    ),
                    "inventory_unavailable",
                )
                self.store.set_state("inventory_error", None if report["interfaces"] else reason)
        except Exception as exc:
            try:
                with self.lock, self.store.db:
                    self.store.set_state("inventory_error", safe_error(exc))
            except (sqlite3.Error, OSError):
                log_failure("accounting_inventory_state_unavailable")

    def used_bytes(self):
        """Live pages plus WAL. Freed pages are reused, so they are not counted.

        Call with the lock held: this reads the writer's connection.
        """
        db = self.store.db
        page = db.execute("PRAGMA page_size").fetchone()[0]
        live = (
            db.execute("PRAGMA page_count").fetchone()[0]
            - db.execute("PRAGMA freelist_count").fetchone()[0]
        ) * page
        path = db.execute("PRAGMA database_list").fetchone()[2]
        wal = Path(path + "-wal") if path else None
        return live + (wal.stat().st_size if wal and wal.exists() else 0)

    def fit_storage(self, cursor):
        """Near the limit, expire the oldest raw records instead of stopping.

        Daily summaries are kept. Only when even one day of raw records exceeds
        the limit does ingestion stop with the storage-limit error.
        """
        limit = self.config.get("accounting_max_bytes", 4 * 1024**3)
        with self.lock:
            if self.used_bytes() <= limit:
                return
            days = self.config.get("accounting_ledger_days", 3)
            summary = self.config.get("accounting_summary_days", 400)
            pruned = False
            while days > 1 and self.used_bytes() > limit * 0.9:
                days -= 1
                self.store.prune(cursor, days, max(days, summary))
                pruned = True
                log_failure("accounting_storage_pruned", str(days))
            if pruned:
                # Store.prune finished any pass under way and pruned further than
                # the hourly pass would, which is next due in an hour.
                self.prune_pending = False
                self.prune_due = max(self.prune_due, time.time() + 3600)
            if self.used_bytes() > limit:
                raise ServiceError("accounting_storage_limit")

    def poll(self, now=None):
        now = time.time() if now is None else now
        end = int((now - self.config.get("accounting_settle_seconds", 5)) * accounting.NS)
        with self.lock:
            checkpoint = self.store.state("checkpoint_ns")
        if checkpoint is None:
            start = end - self.config.get("accounting_backfill_days", 31) * 86400 * accounting.NS
            first = self.loki.first(start, end)
            with self.lock, self.store.db:
                self.store.set_state("scan_start_ns", start)
                self.store.set_state("checkpoint_ns", first if first is not None else end)
                self.store.set_state(
                    "initial_empty_prefix_end_ns", first if first is not None else end
                )
            checkpoint = first if first is not None else end
        configured = self.config.get("accounting_step_seconds", 120)
        step = min(configured, self.step_seconds or configured)
        target = min(end, checkpoint + int(step * accounting.NS))
        if target > checkpoint:
            # New installations timestamp Loki at receipt time, retaining source
            # eventtime in the line. Late source events therefore enter this
            # stream without rescanning a whole raw-log day every poll. Under
            # load the overlap shrinks with the window so one read stays bounded.
            overlap = min(self.config.get("accounting_overlap_seconds", 30), step)
            with self.lock:
                floor = self.store.state("scan_start_ns", 0)
            start = max(floor, checkpoint - int(overlap * accounting.NS))
            try:
                records, budget = self.loki.read(start, target)
            except ServiceError as exc:
                # A busy site can log more than one bounded read holds in a full
                # window. Halve the window and retry at once instead of stalling;
                # only a single second over budget is still an error.
                if (
                    str(exc) in ("loki_record_budget_exhausted", "loki_paging_budget_exhausted")
                    and step > MIN_STEP_SECONDS
                ):
                    self.step_seconds = max(MIN_STEP_SECONDS, step / 2)
                    log_failure("accounting_window_reduced", str(round(self.step_seconds, 1)))
                    return False
                raise
            if step < configured and len(records) * 4 <= self.loki.max_records:
                self.step_seconds = min(configured, step * 2)
            self.fit_storage(target)
            with self.lock:
                result = self.store.ingest(records, checkpoint=target)
                with self.store.db:
                    self.store.set_state("last_poll_seconds", now)
                    self.store.set_state("last_batch_records", len(records))
                    # How sessions were derived: the tail path, or in full and why.
                    self.store.set_state("last_batch", {**result, "derive": self.store.last_derive})
                    self.store.set_state("last_query_requests", budget["requests"])
                    self._note_scope(result)
        else:
            with self.lock, self.store.db:
                self.store.set_state("last_poll_seconds", now)
        self.last_poll_ok = True
        self.last_error = None
        self.last_attempt = now
        return target >= end

    def reconcile_late(self):
        """Read again recent windows where Loki now holds more lines than were counted.

        The poll reads each window once, with a short overlap. A line Loki
        stores later with an earlier timestamp (Loki restarted, Alloy retried a
        push) would be missed. Windows of the last half hour that the poll has
        passed are compared by count; one with more lines in Loki is read again.
        Records already counted are recognised and not counted twice. A window
        is not read again while its count in Loki stays the same, so lines
        that are never recorded (exact duplicates) cost one extra read only.
        Returns the number of windows read again.
        """
        ns = accounting.NS
        with self.lock:
            checkpoint = self.store.state("checkpoint_ns")
            floor = self.store.state("scan_start_ns", 0)
        if not checkpoint:
            return 0
        bucket = LATE_BUCKET_SECONDS * ns
        overlap = int(self.config.get("accounting_overlap_seconds", 30) * ns)
        end = (checkpoint - overlap) // bucket * bucket
        start = max(end - LATE_WINDOW_SECONDS * ns, -(-floor // bucket) * bucket)
        self._late_seen = {k: v for k, v in self._late_seen.items() if k >= start}
        reread = 0
        for a in range(start, end, bucket):
            held = self.loki.count(a, a + bucket)
            with self.lock:
                counted = self.store.ledger.count_deliveries(a, a + bucket)
            if held <= counted or self._late_seen.get(a) == held:
                continue
            records, _budget = self.loki.read(a, a + bucket)
            with self.lock:
                result = self.store.ingest(records)
                with self.store.db:
                    found = self.store.state("late_records_found", 0) + result["new_events"]
                    self.store.set_state("late_records_found", found)
                    self._note_scope(result)
            self._late_seen[a] = held
            reread += 1
        return reread

    def _cached(self, key, version, compute):
        """A result from the snapshot cache, or compute() stored for the next caller.

        The key includes the snapshot version, so any committed write is a miss.
        Results are kept as JSON: each caller gets its own copy and may add
        per-request fields. At most four results, each at most 2 MiB, are kept
        across all kinds of report. Without a version (an in-memory store)
        nothing is cached.
        """
        cached = self._report_cache.get(key) if version is not None else None
        if cached is not None:
            self._report_cache.move_to_end(key)
            return json.loads(cached)
        result = compute()
        if version is not None:
            encoded = json.dumps(result, ensure_ascii=False)
            if len(encoded.encode("utf-8", "surrogatepass")) <= 2 * 1024 * 1024:
                self._report_cache[key] = encoded
                while len(self._report_cache) > 4:
                    self._report_cache.popitem(last=False)
        return result

    def report(
        self,
        period="today",
        *,
        at=None,
        start=None,
        end=None,
        vlan=None,
        device=None,
        search="",
        include_history=False,
    ):
        with self._read_snapshot() as (store, version):
            first, last, ahead = self._bounds(store, period, at, start, end)

            def compute():
                try:
                    result = store.report(
                        first,
                        last,
                        vlan=vlan,
                        device=device,
                        search=search,
                        deadline=time.monotonic() + REPORT_SCAN_SECONDS,
                    )
                except accounting.ReportTooLarge:
                    raise ServiceError("report_scan_too_long") from None
                if include_history:
                    result["daily_history"] = store.history(device)
                    result["monthly_history"] = store.history(device, months=True, limit=36)
                return result

            key = (version, period, first, last, vlan, device, search, include_history)
            result = self._cached(key, version, compute)
            result["processing"] = self._snapshot_diagnostics(store, version)
        result["period"] = period
        result["source_clock_ahead_seconds"] = round(ahead)
        return result

    def websites(
        self, period="today", *, at=None, start=None, end=None, site=None, device=None, vlan=None
    ):
        now = datetime.now(timezone.utc).isoformat()
        with self._read_snapshot() as (store, version):
            first, last, _ahead = self._bounds(store, period, at, start, end)
            # A period that ends now is the current day, wherever its end moved.
            current = last if at is None and period != "custom" else now
            result = self._cached(
                ("websites", version, period, first, last, site, device, vlan),
                version,
                # The coverage scan of the first day holds the read lock: it
                # stops in time and leaves coverage unknown, as reports do.
                lambda: store.websites(
                    first,
                    last,
                    now=current,
                    site=site,
                    device=device,
                    vlan=vlan,
                    deadline=time.monotonic() + REPORT_SCAN_SECONDS,
                ),
            )
        result["period"] = period
        return result

    def people(
        self, period="today", *, at=None, start=None, end=None, person=None, device=None, vlan=None
    ):
        now = datetime.now(timezone.utc).isoformat()
        with self._read_snapshot() as (store, version):
            first, last, _ahead = self._bounds(store, period, at, start, end)
            current = last if at is None and period != "custom" else now
            result = self._cached(
                ("people", version, period, first, last, person, device, vlan),
                version,
                lambda: store.people(
                    first,
                    last,
                    now=current,
                    person=person,
                    device=device,
                    vlan=vlan,
                    deadline=time.monotonic() + REPORT_SCAN_SECONDS,
                ),
            )
        result["period"] = period
        return result

    def applications(
        self,
        period="today",
        *,
        at=None,
        start=None,
        end=None,
        app=None,
        category=None,
        device=None,
        vlan=None,
    ):
        with self._read_snapshot() as (store, version):
            first, last, _ahead = self._bounds(store, period, at, start, end)

            def compute():
                # The read lock is held meanwhile: a long raw scan would make
                # every other report wait, so it stops in time, as reports do.
                try:
                    return store.applications(
                        first,
                        last,
                        app=app,
                        category=category,
                        device=device,
                        vlan=vlan,
                        history=app is not None or category is not None,
                        deadline=time.monotonic() + REPORT_SCAN_SECONDS,
                    )
                except accounting.ReportTooLarge:
                    raise ServiceError("report_scan_too_long") from None

            result = self._cached(
                ("applications", version, period, first, last, app, category, device, vlan),
                version,
                compute,
            )
            result["processing"] = self._snapshot_diagnostics(store, version)
        result["period"] = period
        return result

    def diagnostics(self):
        with self._read_snapshot() as (store, version):
            details = self._snapshot_diagnostics(store, version)
        details["fortigate"] = self.fortigate_diagnostics()
        return details

    def wan(self, seconds=300):
        if not 60 <= seconds <= 7 * 86400:
            raise ServiceError("wan_history_window_outside_budget")
        now = time.time()
        c = self.config
        scrape = max(1, int(c.get("prometheus_scrape_seconds", 60)))
        freshness = max(120, c.get("prometheus_scrape_seconds", 60) * 2)
        result = []
        for expr in wan_queries(c, seconds, scrape, freshness):
            response = self.fetch(
                self.prometheus, "/api/v1/query", {"query": expr, "time": str(now)}
            )
            data = response.get("data") if isinstance(response, dict) else None
            if (
                not isinstance(data, dict)
                or data.get("resultType") != "matrix"
                or not isinstance(data.get("result"), list)
            ):
                raise ServiceError("unexpected_prometheus_response")
            result.extend(data["result"])
        data = {"result": result}
        up = []
        values = defaultdict(lambda: defaultdict(list))
        states = defaultdict(lambda: defaultdict(set))
        timeline = defaultdict(dict)
        for series in data["result"]:
            if (
                not isinstance(series, dict)
                or not isinstance(series.get("metric"), dict)
                or not isinstance(series.get("values", []), list)
            ):
                raise ServiceError("unexpected_prometheus_response")
            if any(
                not isinstance(point, (list, tuple)) or len(point) != 2
                for point in series.get("values", [])
            ):
                raise ServiceError("unexpected_prometheus_response")
            labels = series["metric"]
            metric = labels.get("__name__", "")
            points = [
                (float(t), float(v))
                for t, v in series.get("values", [])
                if wan_health.finite(t) is not None and wan_health.finite(v) is not None
            ]
            if metric == "up":
                up.extend(points)
                continue
            name = labels.get("interface", labels.get("name"))
            if (
                not name
                or labels.get("vdom", c["vdom"]) != c["vdom"]
                or labels.get("sla", c.get("sla")) != c.get("sla")
            ):
                continue
            values[name][metric].extend(points)
            for stamp, value in points:
                sample = timeline[name].setdefault(stamp, {"timestamp": stamp, "state": "NO DATA"})
                if metric == "fortigate_virtual_wan_status" and value == 1:
                    state = labels.get("state", "unknown").upper()
                    states[name][stamp].add(
                        {"DISABLE": "DISABLED", "ALIVE": "UP", "DEAD": "DOWN"}.get(state, state)
                    )
                elif metric == "fortigate_virtual_wan_latency_seconds":
                    sample["latency_ms"] = value * 1000
                elif metric == "fortigate_virtual_wan_packet_loss_ratio":
                    sample["packet_loss_pct"] = value * 100
        up.sort()
        up_stamps = [p[0] for p in up]
        latest_up = up[-1] if up else None
        collected = bool(latest_up and 0 <= now - latest_up[0] <= freshness and latest_up[1] == 1)
        output = []
        names = c.get("confirmed_wan_interfaces") or c.get("wan_interfaces") or sorted(values)
        for name in names:
            for stamp, active in states[name].items():
                sample = timeline[name].setdefault(stamp, {"timestamp": stamp})
                sample["state"] = next(iter(active)) if len(active) == 1 else "UNKNOWN"
                index = bisect.bisect_right(up_stamps, stamp) - 1
                prior = up[index] if index >= 0 else None
                sample["collection_ok"] = bool(
                    prior and stamp - prior[0] <= freshness and prior[1] == 1
                )

            def latest(metric):
                points = sorted(values[name].get(metric, []))
                return (
                    points[-1][1]
                    if collected and points and 0 <= now - points[-1][0] <= freshness
                    else None
                )

            def bandwidth(metric):
                points = sorted(values[name].get(metric, []))[-20:]
                if (
                    not collected
                    or len(points) < 2
                    or now - points[-1][0] > freshness
                    or any(b[0] - a[0] > freshness for a, b in zip(points, points[1:]))
                ):
                    return None
                duration = points[-1][0] - points[0][0]
                if duration <= 0:
                    return None
                change = (
                    points[-1][1]
                    - points[0][1]
                    + sum(a[1] for a, b in zip(points, points[1:]) if b[1] < a[1])
                )
                return max(0, change) * 8 / duration / 1e6

            rows = [
                {"state": state, "value": 1, "timestamp": stamp}
                for stamp, active in states[name].items()
                for state in active
            ]
            link = latest("fortigate_interface_link_up")
            output.append(
                {
                    "interface": name,
                    "internet_state": wan_health.current_state(rows, now, freshness, collected),
                    "physical_state": "UP" if link == 1 else "DOWN" if link == 0 else "NO DATA",
                    "sessions": latest("fortigate_virtual_wan_active_sessions"),
                    "download_mbps": bandwidth("fortigate_interface_receive_bytes_total"),
                    "upload_mbps": bandwidth("fortigate_interface_transmit_bytes_total"),
                    "latency_ms": None
                    if latest("fortigate_virtual_wan_latency_seconds") is None
                    else latest("fortigate_virtual_wan_latency_seconds") * 1000,
                    "jitter_ms": None
                    if latest("fortigate_virtual_wan_latency_jitter_seconds") is None
                    else latest("fortigate_virtual_wan_latency_jitter_seconds") * 1000,
                    "packet_loss_pct": None
                    if latest("fortigate_virtual_wan_packet_loss_ratio") is None
                    else latest("fortigate_virtual_wan_packet_loss_ratio") * 100,
                    "history": wan_health.summarize(
                        list(timeline[name].values()),
                        now - seconds,
                        now,
                        max_hold=freshness,
                        latency_ms=c.get("wan_latency_warning_ms", 150),
                        packet_loss_pct=c.get("wan_loss_warning_pct", 5),
                    ),
                }
            )
        route = wan_health.route_evidence({}, names, c.get("route_probe_destination", "1.1.1.1"))
        if self.token_file and self.config.get("route_lookup_enabled", False):
            try:
                route = wan_health.route_evidence(
                    self.read_device(
                        "/api/v2/monitor/router/lookup", {"destination": route["destination"]}
                    ),
                    names,
                    route["destination"],
                )
            except Exception as exc:
                route["reason"] = safe_error(exc)
        return {
            "status": "OBSERVED" if collected else "NO DATA",
            "interfaces": output,
            "route": route,
            "observed_at": now,
            "bandwidth_note": "Observed counter-sample rate; not proof of the routing decision for every flow.",
        }

    def address_book(self, now=None):
        """Firewall address objects for SD-WAN source matching, read-only and kept for a few minutes."""
        now = time.time() if now is None else now
        cached = self._address_cache
        if cached and 0 <= now - cached[0] < SDWAN_CACHE_SECONDS:
            return cached[1], cached[2]
        book, reason = None, None
        if not self.token_file:
            reason = "api_token_unavailable"
        else:
            try:
                book = wan_health.address_book(
                    self.read_device(ADDRESS_ROUTE, {}), self.read_device(ADDRGRP_ROUTE, {})
                )
            except Exception as exc:
                reason = safe_error(exc)
        self._address_cache = (now, book, reason)
        return book, reason

    def sdwan_devices(self, devices, now=None):
        """Add the SD-WAN rules that can carry each device's traffic, judged on its source.

        Each device dict gets ``sdwan`` ({"rules", "settled"}) or None. Returns the
        status: OBSERVED, or UNAVAILABLE with the reason the rules or addresses
        could not be read. Which rule one session used is not observable here.
        """
        routing = self.sdwan_rules(now)
        reason = None if routing.get("status") == "OBSERVED" else routing.get("reason")
        book = None
        if reason is None:
            book, reason = self.address_book(now)
        for device in devices:
            device["sdwan"] = (
                None
                if book is None
                else wan_health.device_rules(
                    routing["rules"], book, device.get("ip"), device.get("mac")
                )
            )
        if book is None:
            return {"status": "UNAVAILABLE", "reason": reason or "unavailable"}
        return {"status": "OBSERVED"}

    def live_view(self, now=None):
        """Live usage for the console: each line's configured speed and each device's SD-WAN rules."""
        result = self.live(now)
        speeds = self.config.get("wan_speeds") or {}
        for link in result["links"]:
            link["speed"] = speeds.get(link.get("interface"))
        result["sdwan"] = self.sdwan_devices(result["devices"], now)
        return result

    def volume_window(self, period, start=None, end=None, now=None):
        """``(start, end)`` aware datetimes for a line-volume period, in the accounting zone.

        Days start at local midnight, as in the usage reports; "week" is today and
        the six days before it. Open periods end now.
        """
        now = time.time() if now is None else now
        zone = self.store.zone()
        local = datetime.fromtimestamp(now, zone)

        def midnight(day):
            return datetime.combine(day, datetime.min.time(), zone)

        today, current = midnight(local.date()), datetime.fromtimestamp(now, timezone.utc)
        if period == "today":
            return today, current
        if period == "yesterday":
            return midnight(local.date() - timedelta(days=1)), today
        if period == "week":
            return midnight(local.date() - timedelta(days=6)), current
        if period == "month":
            return midnight(local.date().replace(day=1)), current
        if period == "last_month":
            first = local.date().replace(day=1)
            return midnight((first - timedelta(days=1)).replace(day=1)), midnight(first)
        if period == "custom":
            try:
                first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
            except (TypeError, ValueError):
                raise ServiceError("wan_history_window_outside_budget") from None
            if first.tzinfo is None or last.tzinfo is None:
                raise ServiceError("wan_history_window_outside_budget")
            if not 0 < (last - first).total_seconds() <= VOLUME_MAX_DAYS * 86400:
                raise ServiceError("wan_history_window_outside_budget")
            return first, min(last, current)
        raise ServiceError("wan_history_window_outside_budget")

    def line_volume(self, period="today", start=None, end=None, now=None, buckets=True):
        """Bytes each Internet line carried in a period, from the FortiGate interface counters.

        The counters hold all traffic through the line, including traffic no device
        owns, as the provider counts it. The period is split into hours (up to two
        days) or local days, for the chart. ``coverage_pct`` is the share of the
        period with counter samples; a line or bucket without samples is unknown
        (``None``), never zero. Results are kept for a minute.
        """
        now = time.time() if now is None else now
        first, last = self.volume_window(period, start, end, now)
        if last <= first:
            raise ServiceError("wan_history_window_outside_budget")
        key = (period, first.isoformat(), int(last.timestamp()) // 60, buckets)
        cached = self._volume_cache.get(key)
        if cached and now - cached[0] < VOLUME_CACHE_SECONDS:
            return json.loads(cached[1])
        names = self.config.get("confirmed_wan_interfaces") or []
        scrape = max(1, int(self.config.get("prometheus_scrape_seconds", 60)))
        sel = (
            'job="fortigate",instance='
            + json.dumps(self.config.get("fortigate_host", ""))
            + ",name=~"
            + json.dumps("|".join(re.escape(n) for n in names))
        )

        def amounts(begin, finish):
            """Per line ``{download, upload, samples}`` over [begin, finish)."""
            seconds = int(round(finish - begin))
            if not names or seconds < 2 * scrape:
                return {}
            window = "[" + str(seconds) + "s]"
            expr = " or ".join(
                "label_replace("
                + agg
                + " by (name) ("
                + fn
                + "(fortigate_interface_"
                + metric
                + "_bytes_total{"
                + sel
                + "}"
                + window
                + ')), "dir", "'
                + label
                + '", "", "")'
                for agg, fn, metric, label in (
                    ("sum", "increase", "receive", "download"),
                    ("sum", "increase", "transmit", "upload"),
                    ("max", "count_over_time", "receive", "samples"),
                )
            )
            out = defaultdict(dict)
            for row in self._query(expr, finish):
                labels, value = row.get("metric") or {}, row.get("value") or []
                amount = wan_health.finite(value[1]) if len(value) == 2 else None
                if labels.get("name") in names and amount is not None:
                    out[labels["name"]][labels.get("dir")] = amount
            return {
                name: {
                    "download_bytes": round(v["download"]) if "download" in v else None,
                    "upload_bytes": round(v["upload"]) if "upload" in v else None,
                    "coverage_pct": min(100.0, 100 * v.get("samples", 0) * scrape / seconds),
                }
                for name, v in out.items()
            }

        def empty():
            return {"download_bytes": None, "upload_bytes": None, "coverage_pct": 0.0}

        begin, finish = first.timestamp(), last.timestamp()
        hourly = finish - begin <= 2 * 86400
        edges, cursor = [], first
        while buckets and cursor.timestamp() < finish:
            if hourly:
                following = datetime.fromtimestamp(cursor.timestamp() + 3600, cursor.tzinfo)
            else:
                local = cursor.astimezone(first.tzinfo)
                following = datetime.combine(
                    local.date() + timedelta(days=1), datetime.min.time(), first.tzinfo
                )
            edges.append((cursor, min(following.timestamp(), finish)))
            cursor = following
        # A Prometheus failure propagates: the period is unavailable, not zero.
        totals = amounts(begin, finish)
        rows = []
        for bucket_start, bucket_end in edges:
            values = amounts(bucket_start.timestamp(), bucket_end)
            local = bucket_start.astimezone(first.tzinfo)
            rows.append(
                {
                    "start": bucket_start.isoformat(),
                    "end": datetime.fromtimestamp(bucket_end, first.tzinfo).isoformat(),
                    "label": local.strftime("%H:00") if hourly else local.date().isoformat(),
                    "lines": {name: values.get(name) or empty() for name in names},
                }
            )
        speeds = self.config.get("wan_speeds") or {}
        result = {
            "period": period,
            "start": first.isoformat(),
            "end": last.isoformat(),
            "bucket": "hour" if hourly else "day",
            "source": "INTERFACE_COUNTERS",
            "status": "OBSERVED" if totals else "NO DATA",
            "lines": [
                {"interface": name, **(totals.get(name) or empty()), "speed": speeds.get(name)}
                for name in names
            ],
            "buckets": rows,
        }
        self._volume_cache[key] = (now, json.dumps(result))
        while len(self._volume_cache) > 16:
            self._volume_cache.popitem(last=False)
        return result

    def wan_incident(self, interface, start, end):
        """Devices whose recorded traffic left through one line in a window of up to 12 hours.

        Used for an incident and for "who used this line" over a chosen window. Each
        device carries the SD-WAN rules its source matches now.
        """
        names = self.config.get("confirmed_wan_interfaces") or []
        if interface not in names:
            raise ServiceError("unknown_wan_interface")
        if not 0 < end - start <= INCIDENT_MAX_SECONDS:
            raise ServiceError("incident_window_outside_budget")
        days = self.config.get("accounting_ledger_days", 3)
        with self._read_snapshot() as (store, version):

            def compute():
                try:
                    detail = store.line_devices(
                        start * accounting.NS,
                        end * accounting.NS,
                        interface,
                        deadline=time.monotonic() + REPORT_SCAN_SECONDS,
                    )
                except accounting.LedgerExpired:
                    return {"available": False, "reason": "expired", "devices": []}
                detail["scanned_until"] = detail.pop("scanned_until_ns") // accounting.NS
                return {"available": True, **detail}

            result = self._cached(
                ("wan_incident", version, interface, start, end), version, compute
            )
        # A copy: the cached detail is shared, and rules are read fresh.
        result = {**result, "devices": [dict(d) for d in result.get("devices") or []]}
        result.update(interface=interface, start=start, end=end, ledger_days=days)
        result["speed"] = (self.config.get("wan_speeds") or {}).get(interface)
        if self.token_file and result["devices"]:
            result["sdwan"] = self.sdwan_devices(result["devices"])
        return result

    def sdwan_rules(self, now=None):
        """The FortiGate's SD-WAN rules, read-only and kept for a few minutes."""
        now = time.time() if now is None else now
        cached = self._sdwan_cache
        if cached and 0 <= now - cached[0] < SDWAN_CACHE_SECONDS:
            return cached[1]
        if not self.token_file:
            result = {"status": "UNAVAILABLE", "rules": [], "reason": "api_token_unavailable"}
        else:
            names = self.config.get("confirmed_wan_interfaces") or []
            try:
                result = wan_health.sdwan_rules(self.read_device(SDWAN_ROUTE, {}), names)
            except Exception as exc:
                result = {"status": "UNAVAILABLE", "rules": [], "reason": safe_error(exc)}
        self._sdwan_cache = (now, result)
        return result

    def wan_insights(self, seconds=7 * 86400, now=None):
        """Per-line diagnosis over a period, from Prometheus SD-WAN health-check series."""
        if not 3600 <= seconds <= 7 * 86400:
            raise ServiceError("wan_history_window_outside_budget")
        now = time.time() if now is None else now
        c = self.config
        scrape = max(1, int(c.get("prometheus_scrape_seconds", 60)))
        step = max(scrape, math.ceil(seconds / INSIGHT_BUCKETS / 60) * 60)
        end = math.floor(now / step) * step
        buckets = math.ceil(seconds / step)
        start = end - buckets * step
        key = (seconds, end)
        cached = self._insight_cache.get(seconds)
        if cached and cached[0] == key:
            return cached[1]
        ratio = c.get("wan_loss_warning_pct", 5) / 100
        sel = 'job="fortigate",instance=' + json.dumps(c["fortigate_host"])
        window = f"[{step}s]"
        loss = "fortigate_virtual_wan_packet_loss_ratio{" + sel + "}"

        def status(state):
            return "fortigate_virtual_wan_status{" + sel + ",state=" + json.dumps(state) + "}"

        def per_link(metric, fn):
            # Session and bandwidth series repeat once per health check; take one per line.
            return f"max by (interface, vdom) ({fn}_over_time({metric}{{{sel}}}{window}))"

        check_queries = {
            "loss_avg": f"avg_over_time({loss}{window})",
            "loss_max": f"max_over_time({loss}{window})",
            "loss_bad": f"sum_over_time(({loss} >= bool {ratio})[{step}s:{scrape}s])",
            "down_max": f"max_over_time({status('down')}{window})",
            "down_avg": f"avg_over_time({status('down')}{window})",
            "up_avg": f"avg_over_time({status('up')}{window})",
            "latency": f"avg_over_time(fortigate_virtual_wan_latency_seconds{{{sel}}}{window})",
        }
        link_queries = {
            "sessions": per_link("fortigate_virtual_wan_active_sessions", "avg"),
            "peak_sessions": per_link("fortigate_virtual_wan_active_sessions", "max"),
            "rx_bytes": per_link("fortigate_virtual_wan_bandwidth_rx_byte_per_second", "avg"),
            "tx_bytes": per_link("fortigate_virtual_wan_bandwidth_tx_byte_per_second", "avg"),
        }
        names = c.get("confirmed_wan_interfaces") or c.get("wan_interfaces") or []
        series = {}

        def rows(expr):
            # A bucket's value is evaluated at its end, covering the bucket's own interval.
            response = self.fetch(
                self.prometheus,
                "/api/v1/query_range",
                {"query": expr, "start": str(start + step), "end": str(end), "step": str(step)},
            )
            data = response.get("data") if isinstance(response, dict) else None
            if (
                not isinstance(data, dict)
                or data.get("resultType") != "matrix"
                or not isinstance(data.get("result"), list)
            ):
                raise ServiceError("unexpected_prometheus_response")
            for item in data["result"]:
                labels = item.get("metric") if isinstance(item, dict) else None
                values = item.get("values") if isinstance(item, dict) else None
                if not isinstance(labels, dict) or not isinstance(values, list):
                    raise ServiceError("unexpected_prometheus_response")
                name = labels.get("interface")
                if not name or labels.get("vdom", c["vdom"]) != c["vdom"]:
                    continue
                if names and name not in names:
                    continue
                out = [None] * buckets
                for point in values:
                    if not isinstance(point, (list, tuple)) or len(point) != 2:
                        raise ServiceError("unexpected_prometheus_response")
                    stamp, value = wan_health.finite(point[0]), wan_health.finite(point[1])
                    if stamp is None or value is None:
                        continue
                    index = round((stamp - start) / step) - 1
                    if 0 <= index < buckets:
                        out[index] = value
                yield name, labels, out

        for field, expr in check_queries.items():
            for name, labels, values in rows(expr):
                check = labels.get("sla")
                if check:
                    series.setdefault(name, {}).setdefault("checks", {}).setdefault(check, {})[
                        field
                    ] = values
        for field, expr in link_queries.items():
            for name, _labels, values in rows(expr):
                series.setdefault(name, {})[field] = values
        for name in names:
            series.setdefault(name, {})
        routing = self.sdwan_rules(now)
        result = wan_health.insights(
            series,
            start,
            step,
            buckets,
            check=c.get("sla"),
            loss_pct=c.get("wan_loss_warning_pct", 5),
            scrape_seconds=scrape,
            observed_at=now,
            routing=routing,
            speeds=c.get("wan_speeds"),
        )
        result["window_seconds"] = seconds
        self._insight_cache[seconds] = (key, result)
        return result

    def notification_settings(self):
        try:
            return notifications.validate(self.config.get("notifications") or {})
        except ValueError:
            return notifications.validate({})

    def _query(self, expr, now):
        response = self.fetch(
            self.prometheus, "/api/v1/query", {"query": expr, "time": str(now)}, timeout=15
        )
        data = response.get("data") if isinstance(response, dict) else None
        return data.get("result", []) if isinstance(data, dict) else []

    def _query_range(self, expr, start, end, step):
        response = self.fetch(
            self.prometheus,
            "/api/v1/query_range",
            {"query": expr, "start": str(int(start)), "end": str(int(end)), "step": str(step)},
            timeout=25,
        )
        data = response.get("data") if isinstance(response, dict) else None
        result = data.get("result", []) if isinstance(data, dict) else []
        return result[0].get("values", []) if result else []

    def _log_age(self, now):
        """Seconds since the newest FortiGate log reached Loki; None when Loki is unreadable."""
        try:
            result = self.fetch(
                self.loki.base,
                "/loki/api/v1/query_range",
                {
                    "query": '{job="fortigate-syslog"}',
                    "start": str(int((now - 6 * 3600) * accounting.NS)),
                    "end": str(int(now * accounting.NS)),
                    "direction": "backward",
                    "limit": "1",
                },
                timeout=15,
            )
            stamps = [row["timestamp_ns"] for row in loki_rows(result)]
        except (ServiceError, OSError, ValueError, KeyError, TypeError):
            return None
        return now - max(stamps) / accounting.NS if stamps else 6 * 3600

    def alert_step(self, now=None):
        """Evaluate every alert once and send what is due. Collection failures leave alerts unknown."""
        # The steps before the Live read can block on Prometheus, Loki or the
        # FortiGate; the Live reading's age must count that time too.
        started = time.monotonic()
        now = time.time() if now is None else now
        c = self.notification_settings()
        zone = self.store.zone()
        at_work = notifications.working(c, now, zone)
        query = lambda expr: self._query(expr, now)  # noqa: E731
        signals = []
        names = (
            self.config.get("confirmed_wan_interfaces") or self.config.get("wan_interfaces") or []
        )
        # A failed baseline keeps the previous one and is retried next hour;
        # it never stops the line checks below.
        failed = (ServiceError, OSError, ValueError, KeyError, IndexError, TypeError)
        if now - self._delay_baseline[0] >= 3600:
            try:
                self._delay_baseline = (now, notifications.delay_baselines(query))
            except failed:
                self._delay_baseline = (now, self._delay_baseline[1])
        hour = int(now // 3600)
        if self._traffic_baseline[0] != hour:
            try:
                baseline = notifications.traffic_baselines(self._query_range, now, zone, c, names)
            except failed:
                baseline = self._traffic_baseline[1]
            self._traffic_baseline = (hour, baseline)
        try:
            signals += notifications.line_signals(
                query,
                self.config,
                delay_baseline=self._delay_baseline[1],
                traffic_baseline=self._traffic_baseline[1],
                at_work=at_work,
            )
            fortigate_up = fortigate_reachable(
                [float(r["value"][1]) for r in query('up{job="fortigate"}')],
                [float(r["value"][1]) for r in query('probe_success{job="fortigate"}')],
                lambda: bool(query(CORE_SERIES_QUERY)),
            )
        except (ServiceError, OSError, ValueError, KeyError, IndexError, TypeError):
            fortigate_up = None
        limit = self.config.get("accounting_max_bytes")
        try:
            disk = os.statvfs(self.store.path.parent)
            free = disk.f_bavail / disk.f_blocks if disk.f_blocks else None
        except (OSError, AttributeError):
            free = None
        # The writer thread shares the store; read it under the same lock.
        with self.lock:
            try:
                checkpoint = self.store.state("checkpoint_ns")
            except (sqlite3.Error, ValueError, TypeError):
                checkpoint = None
            try:
                used = self.used_bytes() / limit if limit else None
            except (OSError, sqlite3.Error, ServiceError, TypeError):
                used = None
        signals += notifications.service_signals(
            fortigate_up=fortigate_up,
            log_age=self._log_age(now),
            lag=max(0, now - checkpoint / accounting.NS) if checkpoint else None,
            disk_free_share=free,
            db_share=used,
        )
        if self.token_file:
            signals += notifications.sdwan_signal(self.alerts, self.sdwan_rules(now))
            if c["rules"].get("heavy_device", True) and self.config.get("wan_speeds"):
                heavy = {
                    a["subject"]
                    for a in self.alerts.state["open"].values()
                    if a["rule"] == "heavy_device"
                }
                try:
                    live = self.live(now + (time.monotonic() - started))
                except (ServiceError, OSError, ValueError, sqlite3.Error):
                    live = None
                signals += notifications.device_signals(live, self.config, heavy)
        speeds = self.config.get("wan_speeds") or {}
        self.alerts.forget(lambda key: watched(key, set(names), speeds))
        messages = self.alerts.step(now, signals, c, at_work=at_work)
        secrets = notifications.read_secrets(self.notify_file) if self.notify_file else {}
        # Alerts that could not be sent earlier go first, in the order they happened.
        # A channel found unreachable is not tried again until the next minute.
        down = set()
        notifications.retry(c, secrets, self.alerts, now, zone, down=down)
        notifications.deliver(c, secrets, messages, self.alerts, zone=zone, down=down)
        self.alerts.save()
        if notifications.configured(c):
            with self.alerts.lock:
                sent = dict(self.alerts.state["reports"])
            for kind in notifications.due_reports(c, now, zone, sent):
                if now >= self._report_retry.get(kind, 0):
                    self.send_report(kind, c, secrets, now)
            self.alerts.save()
        return messages

    def send_report(self, kind, c, secrets, now):
        """Build, send and record one scheduled report; a failure is retried within its window."""
        markers = notifications.report_markers(now, self.store.zone())
        try:
            report = self.build_report(kind, now)
            result = notifications.deliver_report(c, secrets, kind, report)
            title = report["subject"].removeprefix("FortiLens · ")
        except Exception as exc:
            log_failure("report_failed", safe_error(exc))
            result = {"channel": None, "status": "failed", "error": "report_unavailable"}
            title = notifications.TITLES[kind]
        # A partly refused email reached the other recipients: sending it again
        # would repeat it to them, so it counts as sent and the refusal is recorded.
        if result["status"] == "delivered" or result.get("error") == "email_partial":
            self._report_retry.pop(kind, None)
            with self.alerts.lock:
                self.alerts.state["reports"][kind] = markers[kind]
                if kind == "daily":
                    self.alerts.state["reports"]["daily_at"] = now
        else:
            self._report_retry[kind] = now + REPORT_RETRY_SECONDS
        message = {"at": now, "key": "report:" + kind, "kind": "report", "title": title}
        self.alerts.record({**message, "text": "", "held": False}, [result])

    def new_devices(self, first_day, end_day):
        """Devices whose first recorded day falls in [first_day, end_day); None if unknown.

        Empty while the records do not reach before the window: every device
        would be new on an installation's first days.
        """
        with self._read_snapshot() as (store, _version):
            db = store.db
            earliest = db.execute("SELECT MIN(day) FROM daily").fetchone()[0]
            if not earliest or earliest >= first_day:
                return None
            rows = db.execute(
                "SELECT device, MIN(day) AS first FROM daily GROUP BY device "
                "HAVING first >= ? AND first < ? ORDER BY first LIMIT 50",
                (first_day, end_day),
            ).fetchall()
            out = []
            for device, day in rows:
                found = db.execute(
                    "SELECT vlan, payload FROM daily WHERE device = ? AND day = ? LIMIT 1",
                    (device, day),
                ).fetchone()
                payload = json.loads(found[1]) if found else {}
                out.append(
                    {
                        "name": payload.get("hostname") or payload.get("ip") or device[:12],
                        "segment": (found[0] if found else "").split(":")[-1] or "unknown",
                        "day": day,
                    }
                )
            return out

    def build_report(self, kind, now=None):
        """One report's message from recorded usage, line health and the alert digest."""
        if kind not in notifications.TITLES:
            raise ServiceError("invalid_report")
        now = time.time() if now is None else now
        c = self.notification_settings()
        zone = self.store.zone()
        last = self.alerts.state["reports"].get("daily_at")
        start, end = notifications.report_window(kind, now, zone, last)
        names = (
            self.config.get("confirmed_wan_interfaces") or self.config.get("wan_interfaces") or []
        )
        data = {
            "start": start,
            "end": end,
            "site": self.config.get("site_name", ""),
            "line_names": names,
        }
        span = {"start": start.isoformat(), "end": end.isoformat()}
        try:
            data["usage"] = self.report("custom", **span)
        except (ServiceError, ValueError, OSError, sqlite3.Error) as exc:
            # Busy now is not "unavailable for this period": fail the build so the
            # report is retried later in its window instead of going out without usage.
            if str(exc) == "reports_busy" or isinstance(exc, sqlite3.OperationalError):
                raise
            data["usage"] = None
        # How far the logs have been counted: the report says so when it falls short.
        with self.lock:
            try:
                checkpoint = self.store.state("checkpoint_ns")
            except (sqlite3.Error, ValueError, TypeError):
                checkpoint = None
        data["counted_until"] = checkpoint / accounting.NS if checkpoint else None
        if kind == "daily":
            data["digest"] = self.alerts.digest(start.timestamp(), end.timestamp())
            data["alerts_sent"] = sum(
                1
                for h in list(self.alerts.state["history"])
                if start.timestamp() <= h["at"] < end.timestamp()
                and any(d.get("status") == "delivered" for d in h.get("deliveries", []))
                and h["kind"] != "report"
            )
        else:
            try:
                data["applications"] = self.applications("custom", **span).get("applications")
            except (ServiceError, ValueError, OSError, sqlite3.Error) as exc:
                # As for usage: busy now is retried, not sent without applications.
                if str(exc) == "reports_busy" or isinstance(exc, sqlite3.OperationalError):
                    raise
                data["applications"] = None
            try:
                if kind == "weekly":
                    insights = self.wan_insights(7 * 86400, end.timestamp())
                    data["lines"] = [
                        {
                            "interface": link["interface"],
                            "avg_loss_pct": link["summary"].get("avg_loss_pct"),
                            "avg_sessions": link["summary"].get("avg_sessions"),
                            "speed": link.get("speed"),
                            "incidents": sum(
                                1
                                for i in insights.get("incidents", [])
                                if i["interface"] == link["interface"]
                            ),
                        }
                        for link in insights.get("links", [])
                    ]
                else:
                    isp = notifications.isp_lines(
                        self._query_range,
                        names,
                        start.timestamp(),
                        end.timestamp(),
                        self.config.get("sla", ""),
                    )
                    data["isp"] = isp
                    data["lines"] = [
                        {
                            "interface": line["interface"],
                            "avg_loss_pct": line["avg_loss_pct"],
                            # No samples: the number of incidents is unknown, not zero.
                            "incidents": len(line["outages"]) + len(line["degraded"])
                            if line["observed_pct"]
                            else None,
                        }
                        for line in isp
                    ]
            except (ServiceError, OSError, ValueError, KeyError, TypeError):
                data["lines"] = []
        # Each line's volume from its counters, as the provider counts it.
        try:
            data["line_volume"] = self.line_volume(
                "custom", start=start.isoformat(), end=end.isoformat(), now=now, buckets=False
            )["lines"]
        except (ServiceError, OSError, ValueError, KeyError, TypeError):
            data["line_volume"] = None
        if c["rules"].get("new_device", True):
            try:
                data["new_devices"] = self.new_devices(
                    start.date().isoformat(), end.date().isoformat()
                )
            except (sqlite3.Error, ValueError, OSError):
                data["new_devices"] = None
        return notifications.render_report(kind, data, zone)

    def alerts_view(self):
        c = self.notification_settings()
        return {
            "enabled": notifications.configured(c),
            "channels": {k: c[k]["enabled"] for k in ("telegram", "email")},
            "rules": {
                name: {
                    "label": label,
                    "critical": critical,
                    "summary": summary,
                    "enabled": c["rules"].get(name, True),
                }
                for name, (label, critical, _hold, summary) in notifications.RULES.items()
            },
            "at_work": notifications.working(c, time.time(), self.store.zone()),
            "reports": c["reports"],
            **self.alerts.view(),
        }

    def alerts_run(self):
        while not self.stop.is_set():
            try:
                self.alert_step()
            except Exception as exc:
                log_failure("alert_step_failed", safe_error(exc))
            self.stop.wait(60)

    def prune_step(self):
        """One step of the hourly prune pass; True when no pass is left.

        Each step is its own transaction under the lock, so the batch after it
        is stored without waiting for the whole pass. A pass a restart
        interrupted continues with the next step.
        """
        with self.lock:
            cursor = self.store.state("checkpoint_ns")
            if not cursor:
                return True
            finished = self.store.prune_step(
                cursor,
                self.config.get("accounting_ledger_days", 3),
                self.config.get("accounting_summary_days", 400),
                seconds=PRUNE_STEP_SECONDS,
            )
            if finished:
                # Hand freed space back so the file does not keep its peak size.
                self.store.reclaim_space()
            return finished

    def run(self):
        last_metadata, last_wan, last_late = 0, 0, 0
        pass_began, steps = 0, []
        while not self.stop.is_set():
            now = time.time()
            caught_up, phase = True, "metadata"
            try:
                if now >= self.prune_due:
                    # Retention must keep running when ingestion stops at the
                    # storage ceiling, so a failed poll cannot skip it. A pass
                    # runs one step per loop, with a batch after each.
                    if not self.prune_pending:
                        pass_began, steps = now, []
                    try:
                        finished = self.prune_step()
                        steps.append(time.time() - now)
                        self.prune_pending = not finished
                        if finished:
                            self.prune_due = pass_began + 3600
                            self.prune_seconds = round(sum(steps), 3)
                            self.prune_longest_step_seconds = round(max(steps), 3)
                    except Exception as exc:
                        log_failure(
                            "accounting_prune_failed", safe_error(exc), detail=storage_detail(exc)
                        )
                        # A failed step rolls back. A pass under way stays
                        # stored and pending, and continues from its last
                        # committed step. Retrying before every batch left
                        # almost no time to read new records, so wait a while
                        # after this attempt ended.
                        self.prune_due = time.time() + PRUNE_RETRY_SECONDS
                # The alert thread reads the same connection. Two threads in it at
                # once fail with SQLITE_MISUSE, or silently get each other's row,
                # so even one small read takes the lock.
                with self.lock:
                    mapped = self.store.inventory.get("interfaces") and not self.store.state(
                        "inventory_error"
                    )
                metadata_interval = 3600 if mapped else 60
                if now - last_metadata >= metadata_interval:
                    self.refresh_inventory()
                    last_metadata = now
                phase = "poll"
                caught_up = self.poll(now)
                if caught_up and now - last_late >= LATE_SWEEP_SECONDS:
                    # Its own failure must not count as a failed poll.
                    try:
                        self.reconcile_late()
                    except Exception as exc:
                        log_failure(
                            "accounting_late_sweep_failed",
                            safe_error(exc),
                            detail=storage_detail(exc),
                        )
                    last_late = now
                if now - last_wan >= 60:
                    try:
                        self.wan_cache = self.wan()
                    except Exception as exc:
                        self.wan_cache = {
                            "status": "UNAVAILABLE",
                            "interfaces": [],
                            "reason": safe_error(exc),
                        }
                    last_wan = now
            except Exception as exc:
                self.last_poll_ok = False
                self.last_error = safe_error(exc)
                self.last_attempt = now
                log_failure(
                    "accounting_poll_failed",
                    self.last_error,
                    phase=phase,
                    detail=storage_detail(exc),
                )
                try:
                    with self.lock, self.store.db:
                        self.store.set_state("last_failure_seconds", now)
                except (sqlite3.Error, OSError):
                    # A full/unavailable database cannot persist its own failure.
                    # Keep in-memory failure evidence and the worker alive.
                    log_failure("accounting_failure_state_unavailable")
            if self.prune_pending and self.last_poll_ok and self.prune_due <= now:
                wait = 0.05  # the pass's next step, right after this batch
            elif caught_up or not self.last_poll_ok:
                wait = self.config.get("accounting_poll_seconds", 30)
            else:
                wait = 0.05
            self.stop.wait(wait)


def metric_line(name, value, labels=None):
    if value is None:
        return ""

    def escape(value):
        return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

    suffix = (
        "{" + ",".join(k + '="' + escape(v) + '"' for k, v in (labels or {}).items()) + "}"
        if labels
        else ""
    )
    return name + suffix + " " + str(value) + "\n"


def metrics(engine):
    details = engine.diagnostics()
    output = metric_line("fortilens_accounting_poll_success", int(engine.last_poll_ok))
    output += metric_line("fortilens_accounting_traffic_coverage_known", 0)
    output += metric_line("fortilens_accounting_last_poll_seconds", details.get("last_attempt"))
    output += metric_line(
        "fortilens_accounting_last_record_seconds",
        details["last_received_event_ns"] / accounting.NS
        if details.get("last_received_event_ns")
        else None,
    )
    output += metric_line(
        "fortilens_accounting_last_delivery_seconds",
        details["last_delivery_ns"] / accounting.NS if details.get("last_delivery_ns") else None,
    )
    output += metric_line(
        "fortilens_accounting_processing_lag_seconds", details.get("processing_lag_seconds")
    )
    output += metric_line(
        "fortilens_accounting_parser_rejections", details.get("parser_rejections", 0)
    )
    output += metric_line("fortilens_accounting_late_rejections", details.get("late_rejections", 0))
    output += metric_line("fortilens_accounting_prune_pending", int(bool(engine.prune_pending)))
    output += metric_line("fortilens_accounting_prune_seconds", engine.prune_seconds)
    output += metric_line(
        "fortilens_accounting_prune_longest_step_seconds", engine.prune_longest_step_seconds
    )
    truncated = 0
    for period in ("today", "week", "month"):
        report = engine.report(period)
        for direction in ("upload", "download"):
            output += metric_line(
                "fortilens_usage_total_bytes",
                report["totals"][direction + "_bytes"],
                {"period": period, "direction": direction, "vdom": engine.config["vdom"]},
            )
        output += metric_line(
            "fortilens_usage_observed_identities",
            report["observed_endpoint_identities"] if report["devices"] else None,
            {"period": period},
        )
        limit = engine.config.get("accounting_metrics_rows", 5000)
        truncated += max(0, len(report["rows"]) - limit)
        for row in report["rows"][:limit]:
            labels = {
                "period": period,
                "device_id": row["device_id"],
                "identity_kind": row["identity_kind"],
                "srcip": row["ip"],
                "mac": row["mac"],
                "hostname": row["hostname"],
                "vdom": row["vdom"],
                "source_interface": row["source_interface"],
                "vlan": row["vlan"]["key"],
                "vlan_id": str(row["vlan"]["vlan_id"])
                if row["vlan"]["vlan_id"] is not None
                else "unknown",
            }
            for direction in ("upload", "download"):
                output += metric_line(
                    "fortilens_usage_bytes",
                    row[direction + "_bytes"],
                    {**labels, "direction": direction},
                )
                output += metric_line(
                    "fortilens_usage_pending_bytes",
                    row["pending_" + direction + "_bytes"],
                    {**labels, "direction": direction},
                )
        for row in report["vlans"]:
            labels = {
                "period": period,
                "vdom": row["vdom"],
                "vlan": row["vlan"]["key"],
                "interface": row["vlan"]["interface"],
                "vlan_id": str(row["vlan"]["vlan_id"])
                if row["vlan"]["vlan_id"] is not None
                else "unknown",
            }
            for direction in ("upload", "download"):
                output += metric_line(
                    "fortilens_vlan_usage_bytes",
                    row[direction + "_bytes"],
                    {**labels, "direction": direction},
                )
            output += metric_line(
                "fortilens_vlan_observed_identities", row["observed_endpoint_identities"], labels
            )
        for flag, count in report["flags"].items():
            output += metric_line(
                "fortilens_usage_quality_records", count, {"period": period, "reason": flag}
            )
    output += metric_line("fortilens_accounting_metrics_truncated_rows", truncated)
    return output


def handler(engine, password, root):
    expected = "Basic " + base64.b64encode(("admin:" + password).encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "FortiLens"

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *args):
            pass

        def send(self, status, payload, kind="application/json; charset=utf-8"):
            data = (
                payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            ).encode("utf-8", "backslashreplace")
            self.response_started = True
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            )
            self.end_headers()
            self.wfile.write(data)

        def fail_service(self, exc):
            code = safe_error(exc)
            # A request that cannot finish in time is the range's limit, not missing evidence.
            self.fail(
                400 if code == "report_scan_too_long" else 503,
                {
                    "error": code,
                    "message": ERROR_MESSAGES.get(
                        code,
                        "Required evidence is unavailable; no outage or zero usage is inferred.",
                    ),
                },
            )

        def fail(self, status, payload):
            if self.response_started:
                self.close_connection = True
                return
            try:
                self.send(status, payload)
            except OSError:
                self.close_connection = True

        def dispatch(self):
            if len(self.path) > 4096:
                return self.send(414, {"error": "request_too_large"})
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.scheme or parsed.netloc:
                raise ValueError("Invalid request path")
            if parsed.path == "/":
                try:
                    page = Path(root, "reporting.html").read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    raise ServiceError("report_template_unavailable") from None
                return self.send(200, page, "text/html; charset=utf-8")
            if parsed.path == "/health":
                return self.send(200, {"service": "running", "poll_success": engine.last_poll_ok})
            supplied = self.headers.get("Authorization", "")
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                # No browser Basic-auth dialog: the report page supplies a
                # transient Authorization header after its normal login form.
                return self.send(401, {"error": "authentication_required"})
            try:
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

                def value(key, default=None):
                    values = query.get(key, [default])
                    if len(values) != 1 or isinstance(values[0], str) and len(values[0]) > 512:
                        raise ValueError("Invalid query selection")
                    return values[0]

                if parsed.path == "/metrics":
                    return self.send(
                        200, metrics(engine), "text/plain; version=0.0.4; charset=utf-8"
                    )
                if parsed.path == "/api/diagnostics":
                    return self.send(200, engine.diagnostics())
                if parsed.path == "/api/inventory":
                    return self.send(200, engine.inventory())
                if parsed.path == "/api/alerts/report":
                    return self.send(200, engine.build_report(value("kind", "daily")))
                if parsed.path == "/api/alerts":
                    return self.send(200, engine.alerts_view())
                if parsed.path == "/api/wan":
                    return self.send(200, engine.wan(int(value("seconds", "86400"))))
                if parsed.path == "/api/wan/insights":
                    return self.send(200, engine.wan_insights(int(value("seconds", "604800"))))
                if parsed.path == "/api/wan/volume":
                    return self.send(
                        200,
                        engine.line_volume(
                            value("period", "today"), start=value("start"), end=value("end")
                        ),
                    )
                if parsed.path == "/api/wan/incident":
                    return self.send(
                        200,
                        engine.wan_incident(
                            value("interface", ""), int(value("start", "0")), int(value("end", "0"))
                        ),
                    )
                if parsed.path in ("/api/report", "/api/device"):
                    result = engine.report(
                        value("period", "today"),
                        at=value("at"),
                        start=value("start"),
                        end=value("end"),
                        vlan=value("vlan") or None,
                        device=value("device") or None,
                        search=value("search", ""),
                        include_history=parsed.path == "/api/device",
                    )
                    return self.send(200, result)
                if parsed.path == "/api/live":
                    return self.send(200, engine.live_view())
                if parsed.path == "/api/applications":
                    # An empty app or category selects unidentified records; absent means no filter.
                    result = engine.applications(
                        value("period", "today"),
                        at=value("at"),
                        start=value("start"),
                        end=value("end"),
                        app=value("app"),
                        category=value("category"),
                        device=value("device") or None,
                        vlan=value("vlan") or None,
                    )
                    return self.send(200, result)
                if parsed.path == "/api/websites":
                    result = engine.websites(
                        value("period", "today"),
                        at=value("at"),
                        start=value("start"),
                        end=value("end"),
                        site=value("site") or None,
                        device=value("device") or None,
                        vlan=value("vlan") or None,
                    )
                    return self.send(200, result)
                if parsed.path == "/api/people":
                    result = engine.people(
                        value("period", "today"),
                        at=value("at"),
                        start=value("start"),
                        end=value("end"),
                        person=value("person") or None,
                        device=value("device") or None,
                        vlan=value("vlan") or None,
                    )
                    return self.send(200, result)
                self.send(404, {"error": "not_found"})
            except ServiceError as exc:
                if str(exc) == "wan_history_window_outside_budget":
                    self.fail(
                        400,
                        {
                            "error": "invalid_or_unavailable_report_range",
                            "message": "Review the period, timezone and retained detail. Expired partial-day detail is not returned as zero.",
                        },
                    )
                else:
                    self.fail_service(exc)
            except ValueError:
                self.fail(
                    400,
                    {
                        "error": "invalid_or_unavailable_report_range",
                        "message": "Review the period, timezone and retained detail. Expired partial-day detail is not returned as zero.",
                    },
                )
            except Exception as exc:
                if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
                    self.close_connection = True
                    return
                log_failure("accounting_request_failed", safe_error(exc))
                self.fail(
                    503,
                    {
                        "error": safe_error(exc),
                        "message": "Required evidence is unavailable; no outage or zero usage is inferred.",
                    },
                )

        def do_GET(self):
            self.response_started = False
            try:
                self.dispatch()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except ServiceError as exc:
                log_failure("accounting_request_failed", safe_error(exc))
                self.fail_service(exc)
            except ValueError:
                self.fail(
                    400,
                    {
                        "error": "invalid_or_unavailable_report_range",
                        "message": "Review the period, timezone and retained detail. Expired partial-day detail is not returned as zero.",
                    },
                )
            except Exception as exc:
                log_failure("accounting_request_failed", safe_error(exc))
                self.fail(
                    503,
                    {
                        "error": safe_error(exc),
                        "message": "Required evidence is unavailable; no outage or zero usage is inferred.",
                    },
                )

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--database", type=Path, default=Path("/data/usage.sqlite"))
    parser.add_argument("--password-file", type=Path, required=True)
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--loki-url", default="http://loki:3100")
    parser.add_argument("--prometheus-url", default="http://prometheus:9090")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    # Telegram bot token and mail password, written by the console; absent until set.
    parser.add_argument("--notify-file", type=Path, default=Path("/run/secrets/notify_credentials"))
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("Choose a valid reporting port.")
    store = server = engine = thread = None
    shutdown_failed = False
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise ServiceError("invalid_response")
        config.setdefault("accounting_timezone", "UTC")
        args.database.parent.mkdir(parents=True, exist_ok=True)
        password = args.password_file.read_text().strip()
        if len(password) < 16:
            raise ValueError("Usage reporting password must have at least 16 characters")
        # New files use compact storage; an existing file keeps its detected format.
        fresh = not args.database.exists() or args.database.stat().st_size == 0
        store = accounting.Store(args.database, config, storage_format="compact" if fresh else None)
        store.inventory = store.state("inventory", {"interfaces": []})
        engine = Engine(
            store,
            loki=args.loki_url,
            prometheus=args.prometheus_url,
            token_file=args.token_file,
            config_root=args.config.parent,
        )
        engine.alerts = notifications.Alerts(args.database.parent / "alerts.json")
        engine.notify_file = args.notify_file
        # Bind before starting ingestion: a port failure must not leave a writer
        # running after startup has already failed.
        server = ThreadingHTTPServer(
            (args.listen, args.port), handler(engine, password, Path(__file__).parent)
        )
        thread = threading.Thread(target=engine.run, daemon=True)
        thread.start()
        threading.Thread(target=engine.alerts_run, daemon=True).start()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, stop_on_terminate)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(
            1,
            "Reporting service could not start or continue ("
            + safe_error(exc)
            + "). Review private configuration, storage and port availability.\n",
        )
    finally:
        if engine is not None:
            engine.stop.set()
        if server is not None:
            try:
                server.server_close()
            except OSError:
                log_failure("accounting_listener_close_failed", warning=False)
                shutdown_failed = True
        if thread is not None and thread.is_alive():
            thread.join(timeout=30)
        if thread is not None and thread.is_alive():
            log_failure("accounting_worker_shutdown_timed_out", warning=False)
            shutdown_failed = True
        elif store is not None:
            if engine is not None:
                try:
                    engine.close()
                except sqlite3.Error:
                    log_failure("accounting_reader_close_failed", warning=False)
                    shutdown_failed = True
            try:
                store.close()
            except sqlite3.Error:
                log_failure("accounting_store_close_failed", warning=False)
                shutdown_failed = True
    return 1 if shutdown_failed else 0


def stop_on_terminate(*_):
    # Container stop sends SIGTERM to PID 1. Close the database cleanly.
    raise KeyboardInterrupt


if __name__ == "__main__":
    raise SystemExit(main())
