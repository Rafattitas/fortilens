"""Conservative received-log accounting with an idempotent SQLite event ledger.

Raw logs remain in Loki. This module stores only allowlisted accounting fields.
Traffic completeness and exact packet-time allocation are never inferred.
"""

from collections import OrderedDict, defaultdict
from datetime import date as calendar_date, datetime, timedelta, timezone, tzinfo
from contextlib import contextmanager
import functools
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from interfaces import map_source_interface
from accounting_storage import detect_storage_format, open_ledger

FIELDS = set(
    "devid vd logid type subtype sessionid srcip dstip srcport dstport proto srcintf dstintf srcintfrole dstintfrole mastersrcmac srcmac srcname sentdelta rcvddelta sentbyte rcvdbyte duration durationdelta eventtime idseq".split()
)
# Descriptive labels kept beside a record. They never enter event or delivery
# identities, so a record re-read across an upgrade keeps its identity and is
# never counted twice. They never change byte arithmetic either.
META_FIELDS = frozenset(
    "app appid appcat apprisk dstcountry osname srchwvendor devtype user unauthuser".split()
)
APP_SCHEMA = """CREATE TABLE IF NOT EXISTS app_daily(day TEXT NOT NULL,device TEXT NOT NULL,vlan TEXT NOT NULL,
app TEXT NOT NULL,category TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(day,device,vlan,app,category))"""
# Latest FortiGate device-detection labels per endpoint identity. Descriptive
# only: they never merge identities or change any byte value.
PROFILE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS device_profile(device TEXT PRIMARY KEY,payload TEXT NOT NULL)"
)
# Application Control IDs seen in records, so live FortiView rows (IDs only) get names.
APP_CATALOG_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS app_catalog(appid TEXT PRIMARY KEY,payload TEXT NOT NULL)"
)
APP_INDEXES = (
    "CREATE INDEX IF NOT EXISTS app_daily_app ON app_daily(app,category,day)",
    "CREATE INDEX IF NOT EXISTS app_daily_category ON app_daily(category,day)",
)
PROFILE_LABELS = {"osname": "os", "srchwvendor": "vendor", "devtype": "type"}
# Websites (opt-in, `accounting_websites`). Traffic logs carry bytes but no
# hostname; FortiGate Application Control and Web Filter logs carry the hostname
# and the same session key. The first site seen for a traffic session is kept,
# and the session's counted bytes are added to day × device × VLAN × site rows.
# Only the registrable site (example.com) is kept, never full URLs or paths.
SITE_SCHEMA = """CREATE TABLE IF NOT EXISTS site_daily(day TEXT NOT NULL,device TEXT NOT NULL,vlan TEXT NOT NULL,
site TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(day,device,vlan,site))"""
SESSION_SITE_SCHEMA = "CREATE TABLE IF NOT EXISTS session_site(session TEXT PRIMARY KEY,site TEXT NOT NULL,event_ns INTEGER NOT NULL)"
SITE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS site_daily_site ON site_daily(site,day)",
    "CREATE INDEX IF NOT EXISTS session_site_stamp ON session_site(event_ns)",
)
SITE_DAYS = 90
# Session links examined per statement when the ledger is pruned (see
# Store._prune_site_links).
SITE_LINK_PAGE = 512
SITE_SOURCES = frozenset({"app-ctrl", "webfilter"})
# People. A FortiGate that knows who signed in at an address (FSSO, for example
# Active Directory polling) names that person in the `user` field of its traffic
# logs (`unauthuser` when no policy asked for the sign-in). The name is a label of
# the record, like an application: it never enters an identity, and a session's
# counted bytes are added to day × device × VLAN × person rows. Records without a
# name add nothing, so person totals are the named part of device totals.
PERSON_SCHEMA = """CREATE TABLE IF NOT EXISTS person_daily(day TEXT NOT NULL,device TEXT NOT NULL,vlan TEXT NOT NULL,
person TEXT NOT NULL,payload TEXT NOT NULL,PRIMARY KEY(day,device,vlan,person))"""
PERSON_INDEXES = ("CREATE INDEX IF NOT EXISTS person_daily_person ON person_daily(person,day)",)
# Every table and index kept beside the ledger and daily/quality/state. A writer
# creates them; accounting_migrate.py copies and verifies each of their tables.
DERIVED_SCHEMA = (
    APP_SCHEMA,
    PROFILE_SCHEMA,
    APP_CATALOG_SCHEMA,
    SITE_SCHEMA,
    SESSION_SITE_SCHEMA,
    PERSON_SCHEMA,
    *APP_INDEXES,
    *SITE_INDEXES,
    *PERSON_INDEXES,
)


def person_name(labels):
    """The person a record names, case-folded, or None.

    Account names are not case-sensitive, and FortiGate may log the same account
    in capitals from one source and in lower case from another.
    """
    for key in ("user", "unauthuser"):
        name = " ".join(str(labels.get(key) or "").split()).casefold()
        if name and len(name) <= 256 and name.isprintable():
            return name
    return None


def catalog_entry(labels):
    """The application catalog entry a record's labels give, or None."""
    appid = labels.get("appid", "")
    if appid.isdigit() and appid != "0" and labels.get("app"):
        return {
            "app": labels["app"],
            "category": labels.get("appcat", ""),
            "risk": labels.get("apprisk", ""),
        }
    return None


# Public suffixes under which the registrable name has three labels. A short
# list, not the full Public Suffix List: other two-level suffixes show one level
# too short (for example "example.co.xx" as "co.xx").
SECOND_LEVEL_SUFFIXES = frozenset(
    """
co.uk org.uk ac.uk gov.uk me.uk net.uk
com.eg net.eg org.eg gov.eg edu.eg sci.eg eun.eg
com.sa net.sa org.sa gov.sa edu.sa med.sa
com.ae net.ae org.ae gov.ae ac.ae co.ae
com.kw net.kw org.kw gov.kw edu.kw com.qa net.qa org.qa gov.qa edu.qa
com.bh net.bh org.bh gov.bh edu.bh com.om net.om org.om gov.om co.om
com.jo net.jo org.jo gov.jo edu.jo com.lb net.lb org.lb gov.lb edu.lb
com.ly net.ly org.ly gov.ly edu.ly com.tn net.tn org.tn gov.tn co.ma gov.ma ac.ma
com.tr net.tr org.tr gov.tr edu.tr com.pk net.pk org.pk gov.pk edu.pk
com.au net.au org.au gov.au edu.au co.nz org.nz govt.nz ac.nz
co.jp ne.jp or.jp ac.jp go.jp co.kr or.kr ac.kr go.kr
com.cn net.cn org.cn gov.cn edu.cn com.hk net.hk org.hk gov.hk edu.hk com.tw org.tw gov.tw edu.tw
com.sg net.sg org.sg gov.sg edu.sg com.my net.my org.my gov.my edu.my
co.in net.in org.in gov.in ac.in co.id or.id go.id ac.id com.ph gov.ph edu.ph
co.za org.za gov.za ac.za com.ng gov.ng edu.ng co.ke or.ke go.ke ac.ke
com.br net.br org.br gov.br edu.br com.mx org.mx gob.mx edu.mx com.ar gob.ar
co.il org.il gov.il ac.il
""".split()
)


@functools.lru_cache(maxsize=65536)
def site_name(hostname):
    """The registrable site of a hostname ("mail.google.com" -> "google.com").

    None for IP literals, single labels and malformed names: those are not
    websites, and they are not reduced to a guess.
    """
    host = hostname.strip().lower().rstrip(".")
    if host.startswith("[") or not 3 <= len(host) <= 253:
        return None
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if canonical_ip(host) or not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_.-]*[a-z0-9])?", host):
        return None
    labels = host.split(".")
    if (
        len(labels) < 2
        or any(not label or len(label) > 63 for label in labels)
        or labels[-1].isdigit()
    ):
        return None
    keep = 3 if ".".join(labels[-2:]) in SECOND_LEVEL_SUFFIXES else 2
    return ".".join(labels[-keep:]) if len(labels) >= keep else None


# FortiGate reports these when it saw only the protocol, not the application.
GENERIC_APP = re.compile(r"(?:QUIC|SSL(?:[._].*)?|TLS(?:[._v].*)?|HTTPS?\.BROWSER)", re.IGNORECASE)
UINT64 = 2**64 - 1
NS = 1000000000
# Free pages kept for reuse before space goes back to the filesystem.
RECLAIM_RESERVE_BYTES = 256 * 1024**2
# Pruning runs in steps (Store.prune_step), each in its own transaction, so the
# service stores batches between them. A step stops after about this many rows,
# or earlier at the time limit its caller gives.
PRUNE_STEP_ROWS = 20000
# Rows a prune step reads or deletes per statement.
PRUNE_PAGE = 512
PRUNE_PHASES = ("sessions", "links", "anchors", "deliveries", "skipped", "summary")
# Summary tables a prune pass trims, in this order; site_daily keeps at most SITE_DAYS.
SUMMARY_TABLES = ("daily", "app_daily", "person_daily", "site_daily", "quality")
# A session with more retained events derives only its newest ones again.
SESSION_EVENTS_LIMIT = 10000
LONG_SESSION_FLAG = "long_session_partly_recomputed"
# A session derived in full with at least this many retained events keeps a
# footprint in memory, so its next records are derived alone (the tail path)
# instead of the whole session again. None derives every session in full.
TAIL_MIN_EVENTS = 16
# Footprints kept, least recently used dropped first, and their total size.
# Each is a few kilobytes: about 6 KiB for a long session on a busy site.
FOOTPRINT_LIMIT = 8192
FOOTPRINT_BYTES = 32 * 1024**2
# A session touching more summary rows, or with more label entries to replay,
# keeps no footprint and is always derived in full.
FOOTPRINT_MAX_ROWS = 64
FOOTPRINT_MAX_RUNS = 16
# The summary tables a session's facts are counted in.
SHADOW_TABLES = ("quality", "daily", "app_daily", "site_daily", "person_daily")
# The labels a device profile or its person is taken from.
STUB_LABELS = (*PROFILE_LABELS, "user", "unauthuser")
DAILY_REPRESENTATIVE = ("event_ns", "hostname", "ip", "mac", "source_interface", "identity_kind")
APP_REPRESENTATIVE = ("event_ns", "hostname", "ip", "mac", "identity_kind")
# Fields the full path reads or rewrites in a stored summary row when it takes
# facts out and adds them back. A row missing one makes the full path fail or
# add the field at the end of the row, so the tail path leaves that row to it.
AMOUNTS = ("upload_bytes", "download_bytes", "pending_upload_bytes", "pending_download_bytes")
ROW_KEYS = {
    "daily": (*AMOUNTS, "records", "flag_counts", *DAILY_REPRESENTATIVE),
    "app_daily": (*AMOUNTS, "records", "risk", *APP_REPRESENTATIVE),
    "site_daily": ("upload_bytes", "download_bytes", "records", "first_event_ns", "event_ns"),
    "person_daily": ("upload_bytes", "download_bytes", "records", "first_event_ns", "event_ns"),
}


class ReportTooLarge(Exception):
    """A report needed more raw partial-day records than its time budget allows."""


class LedgerExpired(ValueError):
    """Raw records for the requested time were already pruned."""


FORTIGATE_ZONE = "fortigate"


def tz(name):
    if name == "UTC":
        return timezone.utc
    if name == FORTIGATE_ZONE:
        # Until the first FortiGate offset arrives there are no days to split.
        return ZoneTimeline([])
    if name == "browser":
        raise ValueError("Accounting requires an explicit timezone")
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        raise ValueError(
            "Accounting timezone unavailable; install IANA data or choose UTC"
        ) from None


def parse_utc_offset(value):
    """FortiGate's tz log field, such as "+0200", as seconds east of UTC."""
    match = re.fullmatch(r"([+-])([0-9]{2}):?([0-9]{2})", value or "")
    if not match or int(match[2]) > 14 or int(match[3]) >= 60:
        return None
    seconds = int(match[2]) * 3600 + int(match[3]) * 60
    return seconds if match[1] == "+" else -seconds


def offset_label(seconds):
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return "UTC" + ("+" if seconds >= 0 else "-") + "%02d:%02d" % (hours, minutes)


def stored_zone(value):
    return timezone(timedelta(seconds=value)) if isinstance(value, int) else tz(value)


class ZoneTimeline(tzinfo):
    """Accounting days that follow the FortiGate's own clock.

    Each entry names the zone for local days from its first date on. A whole
    day belongs to one entry, so a change only shortens or lengthens the day it
    takes effect; days counted earlier keep their boundaries."""

    def __init__(self, entries):
        self.entries = [
            (calendar_date.min if first is None else first, zone) for first, zone in entries
        ]
        if not self.entries:
            self.entries = [(calendar_date.min, timezone.utc)]

    @classmethod
    def load(cls, stored):
        return cls(
            [
                (None if first is None else calendar_date.fromisoformat(first), stored_zone(value))
                for first, value in stored or []
            ]
        )

    def zone_for(self, day):
        chosen = self.entries[0][1]
        for first, zone in self.entries:
            if first > day:
                break
            chosen = zone
        return chosen

    def utcoffset(self, dt):
        if dt is None:
            return None
        return self.zone_for(dt.date()).utcoffset(dt.replace(tzinfo=None))

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        offset = self.utcoffset(dt) if dt is not None else None
        return offset_label(int(offset.total_seconds())) if offset is not None else "FortiGate"

    def fromutc(self, dt):
        instant = dt.replace(tzinfo=timezone.utc)
        for index in range(len(self.entries) - 1, -1, -1):
            first, zone = self.entries[index]
            local = instant.astimezone(zone)
            if local.date() < first:
                continue
            following = self.entries[index + 1][0] if index + 1 < len(self.entries) else None
            if following is not None and local.date() >= following:
                # The last day before a westward change is longer than 24
                # hours; its extra hour still belongs to that day.
                local = datetime.combine(following - timedelta(days=1), datetime.max.time(), zone)
            return local.replace(tzinfo=self)
        return instant.astimezone(self.entries[0][1]).replace(tzinfo=self)


def zone_of(config):
    """The accounting zone: a fixed IANA zone, or the FortiGate-following timeline."""
    return config.get("_zone") or tz(config["accounting_timezone"])


def unscoped(fields, config):
    """A record from another VDOM, or from another FortiGate once a serial is bound.

    Such records are received and classified UNSCOPED_SOURCE; they never count.
    """
    return fields.get("vd") != config.get("vdom") or bool(
        config.get("expected_devid") and fields.get("devid") != config["expected_devid"]
    )


def source_label(value):
    """A serial number or VDOM name read from a log, or None if it is not one."""
    valid = isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", value)
    return value if valid else None


def note_scope(scope, event, config):
    """Count one newly delivered record as in or out of scope, for doctor."""
    stamp, fields = event["record_ns"], event["fields"]
    if not unscoped(fields, config):
        scope["in_scope_records"] += 1
        if scope["last_in_scope_ns"] is None or stamp > scope["last_in_scope_ns"]:
            scope["last_in_scope_ns"] = stamp
        return
    scope["unscoped_records"] += 1
    if scope["last_unscoped"] is None or stamp >= scope["last_unscoped"]["record_ns"]:
        scope["last_unscoped"] = {
            "record_ns": stamp,
            "devid": source_label(fields.get("devid")),
            "vd": source_label(fields.get("vd")),
        }


def contract_change_allowed(existing, contract):
    """Forward-only changes an existing store accepts.

    A fixed accounting zone may start following the FortiGate, and a store
    with no bound serial may bind one. Nothing counted earlier is rewritten;
    every other change, and every way back, needs a rebuilt database."""
    if existing is None or existing == contract:
        return True
    for key in set(existing) | set(contract):
        old, new = existing.get(key), contract.get(key)
        if old == new:
            continue
        if (
            key == "accounting_timezone"
            and new == FORTIGATE_ZONE
            and old not in (None, FORTIGATE_ZONE)
        ):
            continue
        if key == "expected_devid" and not old and new:
            continue
        return False
    return True


def follows_fortigate_from(existing, contract):
    """A fixed-zone contract switching to following the FortiGate, forward only."""
    return (
        existing is not None
        and contract["accounting_timezone"] == FORTIGATE_ZONE
        and existing.get("accounting_timezone") not in (None, FORTIGATE_ZONE)
        and contract_change_allowed(existing, contract)
    )


def zone_fields(config, at_ns):
    """Report labels; "timezone" stays a name every browser formatter accepts."""
    if config["accounting_timezone"] != FORTIGATE_ZONE:
        return {
            "timezone": config["accounting_timezone"],
            "timezone_label": config["accounting_timezone"],
        }
    zone = zone_of(config)
    offset = int(datetime.fromtimestamp(at_ns // NS, zone).utcoffset().total_seconds())
    hours, rest = divmod(abs(offset), 3600)
    name = (
        "UTC"
        if offset == 0
        else ("Etc/GMT%s%d" % ("-" if offset > 0 else "+", hours) if not rest else "UTC")
    )
    return {"timezone": name, "timezone_label": "FortiGate time (" + offset_label(offset) + ")"}


def day_start_ns(day, zone):
    """When the local `day` starts. Where a clock change skips midnight, as on
    Egypt's spring-forward day, the day starts at its first existing time."""
    return timestamp_ns(datetime.combine(day, datetime.min.time(), zone).isoformat())


def starts_day(ns, zone):
    """True when `ns` is the first instant of its local day."""
    return ns == day_start_ns(datetime.fromtimestamp(ns // NS, zone).date(), zone)


def period_bounds(period, at, zone, *, start=None, end=None):
    at_ns = timestamp_ns(at)
    zone = zone if isinstance(zone, tzinfo) else tz(zone)
    local = datetime.fromtimestamp(at_ns // NS, zone)
    if period == "today":
        first = timestamp_ns(local.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    elif period == "week":
        # Today plus the six previous whole calendar days. Whole days come from
        # retained daily summaries, so the week never depends on old raw records.
        first = timestamp_ns(
            datetime.combine(
                local.date() - timedelta(days=6), datetime.min.time(), zone
            ).isoformat()
        )
    elif period == "recent":
        first = at_ns - 300 * NS
    elif period == "month":
        first = timestamp_ns(
            local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        )
    elif period == "year":
        first = timestamp_ns(
            local.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        )
    elif period == "custom":
        first, at_ns = timestamp_ns(start), timestamp_ns(end)
    else:
        raise ValueError("Unsupported accounting period")
    if first >= at_ns:
        raise ValueError("Report start must precede its end")
    return first, at_ns


def unsupported(fields):
    """Records outside forward-traffic accounting never contribute bytes."""
    return (
        fields.get("type") != "traffic"
        or fields.get("subtype") != "forward"
        or fields.get("logid") not in {"0000000013", "0000000020"}
    )


def number(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}", value):
        return None
    value = int(value)
    return value if value <= UINT64 else None


def eventtime_ns(value):
    """FortiOS eventtime in seconds, milliseconds, microseconds or nanoseconds, as nanoseconds.

    The unit follows the number of digits, as the doctor reads it. Seconds and
    nanoseconds, the forms FortiOS sends by default, convert as before.
    """
    if value is None:
        return None
    for digits, scale in ((18, 1), (15, 1000), (12, 1000000)):
        if value >= 10**digits:
            return value * scale
    return value * NS


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def timestamp_ns(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ValueError("An explicit-offset timestamp or integer nanoseconds is required")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Timestamps require an explicit UTC offset")
    return int(stamp.timestamp()) * NS + stamp.microsecond * 1000


def iso(ns):
    return datetime.fromtimestamp(ns // NS, timezone.utc).isoformat()


def parse_line(line):
    if not isinstance(line, str) or len(line.encode()) > 65536:
        raise ValueError("Log line exceeds the normalized input budget")
    fields, pos = {}, 0
    while pos < len(line):
        if line[pos].isspace():
            pos += 1
            continue
        match = re.match(r"([A-Za-z_][A-Za-z0-9_.-]*)=", line[pos:])
        if not match:
            end = pos
            while end < len(line) and not line[end].isspace():
                end += 1
            token = line[pos:end]
            # RFC5424 prefixes and standalone logfmt keys contain no quotes or
            # equals sign. Malformed key/value pairs must not be skipped.
            if '"' in token or "=" in token:
                raise ValueError("Malformed logfmt field")
            pos = end
            continue
        key = match.group(1)
        pos += match.end()
        if pos < len(line) and line[pos] == '"':
            start, pos = pos, pos + 1
            while pos < len(line):
                if line[pos] == "\\":
                    pos += 2
                    continue
                if line[pos] == '"':
                    break
                pos += 1
            if pos >= len(line):
                raise ValueError("Unterminated logfmt value")
            value = json.loads(line[start : pos + 1])
            pos += 1
            if pos < len(line) and not line[pos].isspace():
                raise ValueError("Malformed quoted logfmt value")
        else:
            start = pos
            while pos < len(line) and not line[pos].isspace():
                pos += 1
            value = line[start:pos]
            if '"' in value or "=" in value:
                raise ValueError("Malformed unquoted logfmt value")
        if key in fields:
            raise ValueError("Duplicate log keys require review")
        fields[key] = value
    return {
        k: v
        for k, v in fields.items()
        if k in FIELDS or k in META_FIELDS or k in ("hostname", "tz")
    }


def normalize(record, source_id):
    stamp = timestamp_ns(record.get("timestamp_ns", record.get("timestamp")))
    if stamp < 0 or stamp >= 2**63:
        raise ValueError("Timestamp outside the supported SQLite nanosecond range")
    raw = record.get("fields")
    fields = parse_line(record["line"]) if raw is None else raw
    if not isinstance(fields, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and len(v) <= 4096 for k, v in fields.items()
    ):
        raise ValueError("Normalized fields must be bounded strings")
    meta = {k: v for k, v in fields.items() if k in META_FIELDS and v}
    hostname = fields.get("hostname", "")
    utc_offset = parse_utc_offset(fields.get("tz"))
    fields = {k: v for k, v in fields.items() if k in FIELDS}
    eventtime = fields.get("eventtime", "")
    event_ns = eventtime_ns(number(eventtime))
    strong = event_ns is not None and 0 <= event_ns < 2**63
    event_ns = event_ns if strong else stamp
    uid = digest([source_id, event_ns, fields])
    session = [
        source_id,
        fields.get("devid", ""),
        fields.get("vd", ""),
        fields.get("sessionid", ""),
        *[fields.get(k, "") for k in ("srcintf", "srcip", "srcport", "dstip", "dstport", "proto")],
    ]
    site = (
        site_name(hostname)
        if hostname and fields.get("type") == "utm" and fields.get("subtype") in SITE_SOURCES
        else None
    )
    # The session key forward-traffic records of this connection get; it is
    # never part of this record's own identity.
    traffic_session = digest(session) if site and fields.get("sessionid") else None
    if not fields.get("sessionid"):
        session.append(uid)
    if unsupported(fields):
        session.append(uid)
    event = {
        "uid": uid,
        "delivery_uid": digest([source_id, stamp, fields]),
        "source": source_id,
        "event_ns": event_ns,
        "record_ns": stamp,
        "fields": fields,
        "session": digest(session),
        "strong_event_time": strong,
    }
    if meta and not unsupported(fields):
        event["meta"] = meta
    if traffic_session:
        event["site"] = (site, traffic_session)
    if utc_offset is not None:
        event["utc_offset"] = utc_offset
    return event


@functools.lru_cache(maxsize=65536)
def endpoint_digest(key):
    """digest() of a MAC endpoint key; one device repeats it in every record."""
    return digest(list(key))


@functools.lru_cache(maxsize=65536)
def canonical_ip(text):
    """Canonical address text, or "" when it is not an IP; the same address
    repeats in many records, so the parse is cached."""
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return ""


def identity(event, generation):
    f = event["fields"]
    mac = next(
        (
            f[k].lower()
            for k in ("mastersrcmac", "srcmac")
            if re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", f.get(k, ""))
            and f[k].lower() not in {"00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}
            and not int(f[k][:2], 16) & 1
        ),
        "",
    )
    ip = canonical_ip(f.get("srcip", ""))
    kind = (
        "MAC"
        if mac
        else "IP_SESSION"
        if ip and f.get("sessionid") and number(f.get("duration")) is not None
        else "OBSERVATION"
    )
    scope = [event["source"], f.get("devid", ""), f.get("vd", "")]
    key = scope + (
        ["mac", mac]
        if mac
        else ["session", event["session"], generation]
        if kind == "IP_SESSION"
        else ["observation", event["uid"]]
    )
    return {
        "device_id": endpoint_digest(tuple(key)) if mac else digest(key),
        "identity_kind": kind,
        "mac": mac,
        "ip": ip,
        "hostname": f.get("srcname", ""),
        "source_interface": f.get("srcintf", ""),
        "vdom": f.get("vd", ""),
    }


def direction(fields, inventory, config):
    """Outbound internal-origin sessions only; response bytes are downloads."""
    vdom, src, dst = (fields.get(k, "") for k in ("vd", "srcintf", "dstintf"))
    source = map_source_interface(inventory, vdom, src)
    target = map_source_interface(inventory, vdom, dst)
    wan = set(config.get("confirmed_wan_interfaces", []))
    src_role, dst_role = fields.get("srcintfrole"), fields.get("dstintfrole")
    if src in wan or src_role == "wan" or source["role"] == "wan":
        return "EXTERNAL_OR_TRANSIT", source
    if dst_role in {"lan", "dmz"} or target["role"] in {"lan", "dmz"}:
        return "INTERNAL", source
    if source["status"] == "AMBIGUOUS" or target["status"] == "AMBIGUOUS":
        return "UNRESOLVED_DIRECTION", source
    internal = src_role in {"lan", "dmz"} or source["role"] in {"lan", "dmz"}
    external = dst in wan or dst_role == "wan" or target["role"] == "wan"
    return ("INTERNET" if internal and external else "UNRESOLVED_DIRECTION"), source


MAPPING_FIELDS = ("name", "vdom", "vlan_id", "parent", "role", "type")


def mapping_signature(inventory):
    """What a VLAN/direction mapping depends on; refresh time and counters excluded."""
    return sorted(
        tuple(str(item.get(k)) for k in MAPPING_FIELDS)
        for item in (inventory or {}).get("interfaces", [])
    )


def carry_mapping_since(previous, current):
    """Keep the time from which the current interface mapping is known unchanged.

    Inventory is refreshed periodically and each refresh gets a new
    `collected_at`. Records older than a refresh are still correctly mapped when
    the mapping itself did not change, so only a changed (or first) mapping
    moves `mapping_verified_since` forward.
    """
    current = dict(current)
    if not current.get("interfaces"):
        return current
    if (
        previous
        and previous.get("interfaces")
        and mapping_signature(previous) == mapping_signature(current)
    ):
        current["mapping_verified_since"] = (
            previous.get("mapping_verified_since")
            or previous.get("collected_at")
            or current.get("collected_at")
        )
    else:
        current["mapping_verified_since"] = current.get("collected_at")
    return current


def event_order(event):
    f = event["fields"]
    return (
        event["event_ns"],
        f.get("logid") == "0000000013",
        number(f.get("duration")) or 0,
        (number(f.get("sentbyte")) or 0) + (number(f.get("rcvdbyte")) or 0),
        event["uid"],
    )


def derive_session(events, inventory, config, *, start=None, end=None):
    """Derive one fact per event of a session, in event order.

    The derivation is a left fold: only seven values pass from one event to
    the next. `start` resumes a fold from those values, and `end` (a dict)
    receives them after the last event. Deriving events A, then events B from
    A's end state, gives the same facts as deriving A and B together whenever
    every event of B sorts after every event of A.
    """
    zone = zone_of(config)
    previous, ended, generation, previous_time, previous_duration = {}, False, None, None, None
    previous_start, previous_mac = None, None
    if start is not None:
        previous, ended, generation = dict(start["previous"]), start["ended"], start["generation"]
        previous_time, previous_duration = start["previous_time"], start["previous_duration"]
        previous_start, previous_mac = start["previous_start"], start["previous_mac"]
    results = []
    for event in sorted(events, key=event_order):
        f, flags = event["fields"], []
        stamp = event["event_ns"]
        cumulative = {k: number(f.get(k)) for k in ("sentbyte", "rcvdbyte")}
        duration = number(f.get("duration"))
        inferred_start = stamp // NS - duration if duration is not None else None
        current_mac = identity(event, event["uid"])["mac"]
        mac_changed = bool(previous_mac and current_mac and previous_mac != current_mac)
        repeated_close = (
            ended
            and f.get("logid") == "0000000013"
            and inferred_start is not None
            and inferred_start == previous_start
        )
        reset = (
            (ended and not repeated_close)
            or mac_changed
            or (
                duration is not None
                and previous_duration is not None
                and duration < previous_duration
            )
        )
        # Missing-MAC endpoint identities cannot be carried across inconsistent
        # session-start evidence just because an IP/session number was reused.
        if not current_mac and previous_start is not None and inferred_start != previous_start:
            reset = True
        reset = reset or any(
            cumulative[k] is not None
            and previous.get(k) is not None
            and cumulative[k] < previous[k]
            for k in cumulative
        )
        if generation is None or reset:
            generation, previous, previous_time = (
                event.get("generation_seed", event["uid"]) if not reset else event["uid"],
                {},
                None,
            )
        if reset:
            flags.append("session_restart_or_counter_reset")
        if mac_changed:
            flags.append("session_endpoint_changed")
        if repeated_close:
            flags.append("repeated_close_observation")
        endpoint = identity(event, generation)
        evidence = event.get("network_evidence")
        cls, vlan = (
            (evidence["classification"], evidence["vlan"])
            if evidence
            else direction(f, inventory, config)
        )
        if evidence:
            flags.extend(evidence.get("flags", []))
        if unscoped(f, config):
            cls = "UNSCOPED_SOURCE"
        if unsupported(f):
            cls = "UNSUPPORTED_RECORD"
        if not f.get("devid"):
            flags.append("source_device_id_missing")
        if not config.get("expected_devid"):
            flags.append("source_binding_not_confirmed")
        if not event["strong_event_time"]:
            flags.append("event_identity_uses_loki_timestamp")
        if abs(stamp - event["record_ns"]) > 300 * NS:
            flags.append("source_timestamp_skew")
        if endpoint["identity_kind"] != "MAC":
            flags.append("physical_device_identity_unverified")
        if vlan["status"] not in {"MAPPED", "NOT_VLAN"}:
            flags.append("vlan_mapping_" + vlan["status"].lower())
        interval = number(f.get("durationdelta"))
        interval_start = stamp - interval * NS if interval is not None else previous_time
        if interval_start is None and duration is not None:
            interval_start = stamp - duration * NS
        if interval_start is None:
            flags.append("contribution_interval_unknown")
        elif (
            datetime.fromtimestamp(max(0, interval_start) // NS, zone).date()
            != datetime.fromtimestamp(stamp // NS, zone).date()
        ):
            flags.append("calendar_boundary_allocation_uncertain")
        amounts, pending = {}, {}
        for label, delta, counter in (
            ("upload", "sentdelta", "sentbyte"),
            ("download", "rcvddelta", "rcvdbyte"),
        ):
            value, waiting = 0, 0
            raw, total, prior = f.get(delta, ""), cumulative[counter], previous.get(counter)
            if raw != "":
                value = number(raw)
                if value is None:
                    value = 0
                    flags.append(label + "_invalid_delta")
                elif total is not None and prior is not None:
                    difference = total - prior
                    if value > difference:
                        waiting, value = value, 0
                        flags.append(label + "_delta_exceeds_counter_change")
                    elif value < difference:
                        flags.append(label + "_unobserved_counter_bytes")
                elif repeated_close and not reset:
                    waiting, value = value, 0
                    flags.append(label + "_post_close_delta_unverified")
            elif f.get("logid") == "0000000013" and total is not None:
                if prior is not None:
                    value = total - prior
                    flags.append(label + "_baseline_fallback")
                elif (
                    not mac_changed
                    and previous_time is None
                    and duration is not None
                    and interval_start is not None
                    and datetime.fromtimestamp(max(0, interval_start) // NS, zone).date()
                    == datetime.fromtimestamp(stamp // NS, zone).date()
                ):
                    value = total
                    flags.append(label + "_end_only_session")
                else:
                    waiting = total
                    flags.append(label + "_cumulative_without_safe_baseline")
            else:
                flags.append(label + "_contribution_missing")
            amounts[label], pending[label] = (value, waiting) if cls == "INTERNET" else (0, 0)
            if total is not None:
                previous[counter] = total
        if cls != "INTERNET":
            flags.append(cls.lower())
        if event.get("anchor"):
            cls = "BASELINE_ANCHOR"
        fact = {
            "uid": event["uid"],
            "generation_seed": generation,
            "event_ns": stamp,
            "day": datetime.fromtimestamp(stamp // NS, zone).date().isoformat(),
            **endpoint,
            "vlan": vlan,
            "wan": f.get("dstintf", ""),
            "classification": cls,
            "upload_bytes": amounts["upload"],
            "download_bytes": amounts["download"],
            "pending_upload_bytes": pending["upload"],
            "pending_download_bytes": pending["download"],
            "flags": sorted(set(flags)),
        }
        results.append(fact)
        previous_time, previous_duration, previous_start, previous_mac, ended = (
            stamp,
            duration,
            inferred_start,
            current_mac,
            f.get("logid") == "0000000013",
        )
    if end is not None:
        end.update(
            previous=dict(previous),
            ended=ended,
            generation=generation,
            previous_time=previous_time,
            previous_duration=previous_duration,
            previous_start=previous_start,
            previous_mac=previous_mac,
        )
    return results


class StoreReports:
    """Read side of the accounting store: reports, histories and diagnostics.

    Every method here only reads. ``Store`` adds the write side: opening and
    migrating the database, ingestion, roll-ups and pruning. A reader opened
    with ``Store.reader()`` uses the same methods on its own connection.
    """

    def _has_table(self, name):
        # A reader of a file not yet opened by this version has no such table.
        return (
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def _app_table(self):
        return self._has_table("app_daily")

    def _with_profiles(self, rows):
        found = self.profiles(row["device_id"] for row in rows)
        for row in rows:
            row["profile"] = found.get(row["device_id"])
        return rows

    def app_catalog(self, ids):
        """Names for Application Control IDs seen in received records."""
        ids = [str(i) for i in ids if str(i).isdigit()]
        if not ids or not self._has_table("app_catalog"):
            return {}
        result = {}
        for index in range(0, len(ids), 500):
            page = ids[index : index + 500]
            for appid, payload in self.db.execute(
                "SELECT appid,payload FROM app_catalog WHERE appid IN ("
                + ",".join("?" * len(page))
                + ")",
                page,
            ):
                result[appid] = json.loads(payload)
        return result

    def recent_identities(self, days=2):
        """Endpoint identities from the latest daily rows, keyed by MAC and by IP.

        Live FortiView rows carry only addresses; this names them with what the
        accounting engine already recorded. Newer rows win.
        """
        start = self.db.execute("SELECT MAX(day) FROM daily").fetchone()[0]
        if not start:
            return {}, {}
        first = (datetime.fromisoformat(start).date() - timedelta(days=days - 1)).isoformat()
        rows = sorted(
            (
                json.loads(p)
                for (p,) in self.db.execute("SELECT payload FROM daily WHERE day>=?", (first,))
            ),
            key=lambda r: r["event_ns"],
        )
        by_mac, by_ip = {}, {}
        for row in rows:
            identity = {
                "device_id": row["device_id"],
                "hostname": row.get("hostname", ""),
                "ip": row.get("ip", ""),
                "mac": row.get("mac", ""),
                "identity_kind": row.get("identity_kind", ""),
            }
            if identity["mac"]:
                by_mac[identity["mac"].lower()] = identity
            if identity["ip"]:
                by_ip[identity["ip"]] = identity
        profiles = self.profiles({x["device_id"] for x in (*by_mac.values(), *by_ip.values())})
        for identity in (*by_mac.values(), *by_ip.values()):
            identity["profile"] = profiles.get(identity["device_id"])
        return by_mac, by_ip

    def profiles(self, devices):
        """Latest FortiGate OS/vendor/type labels for the given endpoint identities."""
        if not devices or not self._has_table("device_profile"):
            return {}
        result, devices = {}, list(devices)
        for index in range(0, len(devices), 500):
            page = devices[index : index + 500]
            for device, payload in self.db.execute(
                "SELECT device,payload FROM device_profile WHERE device IN ("
                + ",".join("?" * len(page))
                + ")",
                page,
            ):
                value = json.loads(payload)
                value.pop("event_ns", None)
                result[device] = value
        return result

    def app_history(
        self, app=None, category=None, *, device=None, vlan=None, months=False, limit=400
    ):
        """Whole-day (or month) recorded bytes for one application or category."""
        if not self._app_table() or app is None and category is None:
            return []
        values = {}
        if app is not None:
            query, params = (
                "app=?" + (" AND category=?" if category is not None else ""),
                (app,) + ((category,) if category is not None else ()),
            )
        else:
            query, params = "category=?", (category,)
        for day, row_device, row_app, row_category, payload in self.db.execute(
            "SELECT day,device,app,category,payload FROM app_daily WHERE "
            + query
            + " ORDER BY day",
            params,
        ):
            if (
                app is not None
                and row_app != app
                or category is not None
                and row_category != category
            ):
                continue
            if row_app == "" and row_category == "" or device and row_device != device:
                continue
            row = json.loads(payload)
            if vlan and row["vlan"]["key"] != vlan:
                continue
            key = day[:7] if months else day
            value = values.setdefault(
                key,
                {
                    "period": key,
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "pending_upload_bytes": 0,
                    "pending_download_bytes": 0,
                    "observed_days": set(),
                },
            )
            for column in (
                "upload_bytes",
                "download_bytes",
                "pending_upload_bytes",
                "pending_download_bytes",
            ):
                value[column] += row[column]
            value["observed_days"].add(day)
        result = []
        for key in sorted(values)[-limit:]:
            value = values[key]
            value["observed_days"] = len(value["observed_days"])
            result.append(value)
        return result

    def _app_day_complete(self, day):
        """True when every Internet fact of `day` is also in `app_daily`.

        Both tables count the same facts, so equal record counts show the day was
        maintained by application rollups from its start.
        """
        if not self._app_table():
            return False
        count = "SELECT COALESCE(SUM(json_extract(payload,'$.records')),0) FROM {} WHERE day=?"
        return (
            self.db.execute(count.format("daily"), (day,)).fetchone()[0]
            == self.db.execute(count.format("app_daily"), (day,)).fetchone()[0]
        )

    def _iter_app_rows(self, start, end, deadline=None):
        """Whole days from `app_daily`; partial edges from retained facts and labels.

        Reading retained facts is the one unbounded step; past `deadline`
        (a `time.monotonic()` value) it stops with ReportTooLarge, as reports do.
        """
        zone = self.zone()
        start_local = datetime.fromtimestamp(start // NS, zone)
        end_local = datetime.fromtimestamp(end // NS, zone)
        first_full = start_local.date() + (
            timedelta() if starts_day(start, zone) else timedelta(days=1)
        )
        last_full_end = end_local.date()
        whole = (
            self.db.execute(
                "SELECT day,device,app,category,payload FROM app_daily WHERE day>=? AND day<?",
                (first_full.isoformat(), last_full_end.isoformat()),
            )
            if self._app_table()
            else ()
        )
        for day, device, app, category, payload in whole:
            yield {
                **json.loads(payload),
                "day": day,
                "device_id": device,
                "app": app,
                "category": category,
            }
        middle_start = timestamp_ns(
            datetime.combine(first_full, datetime.min.time(), zone).isoformat()
        )
        middle_end = timestamp_ns(
            datetime.combine(last_full_end, datetime.min.time(), zone).isoformat()
        )
        for a, b in ((start, min(end, middle_start)), (max(start, middle_end, middle_start), end)):
            if a < b:
                if a < self.state("ledger_floor_ns", 0):
                    raise ValueError(
                        "Partial-day detail expired; request whole calendar days or increase ledger retention before collection"
                    )
                # Like reports: a day row whose events all lie inside the edge is
                # used as is. Only the rest is rebuilt from retained facts, so
                # "today so far" does not decode every record of the day.
                day_local = datetime.fromtimestamp(a // NS, zone).date()
                day_start = timestamp_ns(
                    datetime.combine(day_local, datetime.min.time(), zone).isoformat()
                )
                # A day that began before application rows were kept has only part
                # of its records in `app_daily`; it is rebuilt from retained facts.
                complete = self._app_day_complete(day_local.isoformat())
                included, partial = set(), not complete
                rows = (
                    self.db.execute(
                        "SELECT device,vlan,app,category,payload FROM app_daily WHERE day=?",
                        (day_local.isoformat(),),
                    )
                    if complete
                    else ()
                )
                for device, vlan_key, app, category, payload in rows:
                    value = json.loads(payload)
                    first, last = value.get("first_event_ns", day_start), value["event_ns"]
                    if a <= first and last < b:
                        included.add((device, vlan_key, app, category))
                        yield {
                            **value,
                            "day": day_local.isoformat(),
                            "device_id": device,
                            "app": app,
                            "category": category,
                        }
                    elif last >= a and first < b:
                        partial = True
                if not partial:
                    continue
                for count, (fact, labels) in enumerate(self.ledger.range_facts_labels(a, b)):
                    if deadline is not None and count % 1000 == 0 and time.monotonic() > deadline:
                        raise ReportTooLarge(
                            "Partial-day application detail did not finish in time"
                        )
                    if fact["classification"] != "INTERNET":
                        continue
                    app, category = labels.get("app", ""), labels.get("appcat", "")
                    if (fact["device_id"], fact["vlan"]["key"], app, category) in included:
                        continue
                    yield {
                        **fact,
                        "records": 1,
                        "app": app,
                        "category": category,
                        "risk": labels.get("apprisk", ""),
                    }

    def applications(
        self,
        start,
        end,
        *,
        app=None,
        category=None,
        device=None,
        vlan=None,
        history=False,
        deadline=None,
    ):
        """Recorded Internet bytes by application and category for [start,end).

        `app`/`category` select one application or category ("" = unidentified)
        and add its devices. Bytes recorded before labels were kept carry no
        labels at all; they are reported apart as `untracked`, never as
        unidentified, and `tracking_started_ns` says when labels begin.
        """
        start, end = timestamp_ns(start), timestamp_ns(end)
        if start >= end:
            raise ValueError("Report start must precede its end")
        amounts = (
            "upload_bytes",
            "download_bytes",
            "pending_upload_bytes",
            "pending_download_bytes",
        )
        columns = (*amounts, "records")
        apps, categories, devices = {}, {}, {}
        untracked = {c: 0 for c in columns}

        def add(target, row):
            for column in columns:
                target[column] += row[column]

        for row in self._iter_app_rows(start, end, deadline):
            if vlan and row["vlan"]["key"] != vlan or device and row["device_id"] != device:
                continue
            if row["app"] == "" and row["category"] == "":
                add(untracked, row)
                continue
            key = (row["app"], row["category"])
            entry = apps.setdefault(
                key,
                {
                    "app": row["app"] or None,
                    "category": row["category"] or None,
                    "risk": None,
                    "generic": bool(GENERIC_APP.fullmatch(row["app"])),
                    "event_ns": -1,
                    "devices": set(),
                    **{c: 0 for c in columns},
                },
            )
            add(entry, row)
            entry["devices"].add(row["device_id"])
            if row["event_ns"] >= entry["event_ns"]:
                entry["event_ns"], entry["risk"] = row["event_ns"], row.get("risk") or entry["risk"]
            group = categories.setdefault(
                row["category"],
                {
                    "category": row["category"] or None,
                    "apps": set(),
                    "devices": set(),
                    **{c: 0 for c in columns},
                },
            )
            add(group, row)
            group["apps"].add(row["app"])
            group["devices"].add(row["device_id"])
            if (
                app is not None
                and row["app"] == app
                and (category is None or row["category"] == category)
            ) or (app is None and category is not None and row["category"] == category):
                # One row per endpoint identity; its VLANs are listed, not repeated.
                target = devices.setdefault(
                    row["device_id"],
                    {
                        "device_id": row["device_id"],
                        "vlan": row["vlan"],
                        "vlans": {},
                        "event_ns": -1,
                        "hostname": "",
                        "ip": "",
                        "mac": "",
                        "identity_kind": "",
                        **{c: 0 for c in columns},
                    },
                )
                add(target, row)
                target["vlans"][row["vlan"]["key"]] = row["vlan"]
                if row["event_ns"] >= target["event_ns"]:
                    for column in ("event_ns", "hostname", "ip", "mac", "identity_kind", "vlan"):
                        target[column] = row[column]

        def finish(values, *sets):
            result = []
            for value in values:
                value = dict(value)
                for name in sets:
                    value[name] = len(value[name])
                value.pop("event_ns", None)
                value["total_bytes"] = value["upload_bytes"] + value["download_bytes"]
                result.append(value)
            return sorted(
                result,
                key=lambda x: (
                    -x["total_bytes"],
                    str(x.get("app") or x.get("category") or x.get("device_id")),
                ),
            )

        rows = finish(apps.values(), "devices")
        selected = finish(devices.values()) if (app is not None or category is not None) else []
        found = self.profiles(x["device_id"] for x in selected)
        for row in selected:
            row["profile"] = found.get(row["device_id"])
            row["vlans"] = list(row["vlans"].values())
        total = sum(x["total_bytes"] for x in rows)
        unidentified = sum(x["total_bytes"] for x in rows if x["app"] is None)
        generic = sum(x["total_bytes"] for x in rows if x["generic"])
        named = [x for x in rows if x["app"] is not None and not x["generic"]]
        genai = next(
            (c for c in finish(categories.values(), "apps", "devices") if c["category"] == "GenAI"),
            None,
        )
        untracked_total = untracked["upload_bytes"] + untracked["download_bytes"]
        result = {
            "start_utc": iso(start),
            "end_utc": iso(end),
            "boundary": "[start,end)",
            **zone_fields(self.config, end),
            "applications": rows,
            "categories": finish(categories.values(), "apps", "devices"),
            "devices": selected,
            "totals": {c: sum(x[c] for x in rows) if rows else None for c in amounts},
            "summary": {
                "total_bytes": total if rows else None,
                "applications": len(rows),
                "top_application": named[0]["app"] if named else None,
                "identified_bytes": total - unidentified - generic if rows else None,
                "unidentified_bytes": unidentified if rows else None,
                "generic_bytes": generic if rows else None,
                "genai_bytes": genai["total_bytes"] if genai else 0,
                "genai_devices": genai["devices"] if genai else 0,
            },
            "unidentified_bytes": unidentified if rows else None,
            "untracked": {**untracked, "total_bytes": untracked_total}
            if untracked["records"]
            else None,
            "tracking_started_ns": self.state("applications_first_ns"),
            "applications_since": self.db.execute(
                "SELECT MIN(day) FROM app_daily WHERE category<>'' OR app<>''"
            ).fetchone()[0]
            if self._app_table()
            else None,
            "traffic_coverage": "UNKNOWN",
            "status": "RECORDED_ONLY" if rows else "UNAVAILABLE",
            "note": "Application labels come from FortiGate Application Control on each record. Records without an application label are unidentified; protocol-only labels such as QUIC or SSL are marked generic. Device names are not authenticated user accounts.",
        }
        if history and (app is not None or category is not None):
            result["daily_history"] = self.app_history(app, category, device=device, vlan=vlan)
            result["monthly_history"] = self.app_history(
                app, category, device=device, vlan=vlan, months=True, limit=36
            )
        return result

    def site_days(self, start, end, now, what="Website"):
        """The calendar days a website (or people) report covers, or ValueError.

        Website and person totals are kept per day. A period must start at
        midnight and end at midnight, or end inside the current day ("so far today").
        """
        zone = self.zone()
        start, end = timestamp_ns(start), timestamp_ns(end)
        if start >= end:
            raise ValueError("Report start must precede its end")
        first, last = (
            datetime.fromtimestamp(start // NS, zone),
            datetime.fromtimestamp(end // NS, zone),
        )
        if not starts_day(start, zone):
            raise ValueError(
                what + " totals are kept per day; choose a period that starts at midnight"
            )
        if starts_day(end, zone):
            final = last.date() - timedelta(days=1)
        elif last.date() == datetime.fromtimestamp(timestamp_ns(now) // NS, zone).date():
            final = last.date()
        else:
            raise ValueError(
                what + " totals are kept per day; choose a period that ends at midnight"
            )
        return first.date().isoformat(), final.isoformat()

    def _labelled_coverage(self, table, since_ns, first, last, device, vlan, deadline=None):
        """``(labelled bytes, Internet bytes)`` on the days a labelled roll-up covers.

        `table` (site_daily, person_daily) started at `since_ns`. Its first day's
        daily row also holds usage from before that moment, so on that day only
        facts from then on are compared while the ledger still has them; once it
        does not, the day is left out on both sides. Reading those facts is the
        one unbounded step: past `deadline` (a `time.monotonic()` value) both
        values are unknown, so the caller's lock is never held longer.
        """
        zone = self.zone()
        since = datetime.fromtimestamp(since_ns // NS, zone).date()

        def counted(source, low):
            where, values = ["day>=?", "day<=?"], [low, last]
            for column, value in (("device", device), ("vlan", vlan)):
                if value:
                    where.append(column + "=?")
                    values.append(value)
            return self.db.execute(
                "SELECT COALESCE(SUM(json_extract(payload,'$.upload_bytes')+json_extract(payload,'$.download_bytes')),0) FROM "
                + source
                + " WHERE "
                + " AND ".join(where),
                values,
            ).fetchone()[0]

        if since.isoformat() < first:
            return counted(table, first), counted("daily", first)
        next_day = since + timedelta(days=1)
        if since_ns >= self.state("ledger_floor_ns", 0):
            day_end = timestamp_ns(
                datetime.combine(next_day, datetime.min.time(), zone).isoformat()
            )
            internet = counted("daily", next_day.isoformat())
            for count, (fact, _) in enumerate(self.ledger.range_facts_labels(since_ns, day_end)):
                if deadline is not None and count % 1000 == 0 and time.monotonic() > deadline:
                    # Unknown, not a share of the records read so far.
                    return None, None
                if (not device or fact["device_id"] == device) and (
                    not vlan or fact["vlan"]["key"] == vlan
                ):
                    internet += fact["upload_bytes"] + fact["download_bytes"]
            return counted(table, since.isoformat()), internet
        if next_day.isoformat() > last:
            # Nothing comparable is left in the period: unknown, not zero.
            return None, None
        return counted(table, next_day.isoformat()), counted("daily", next_day.isoformat())

    def websites(
        self, start, end, *, now, site=None, device=None, vlan=None, limit=500, deadline=None
    ):
        """Recorded Internet bytes by website for whole days, from `site_daily`.

        Only sessions whose site FortiGate logged (Application Control or Web
        Filter) are included; `coverage` is their share of all recorded Internet
        bytes on the same days since websites were switched on.
        """
        first, last = self.site_days(start, end, now)
        since_ns = self.state("websites_since_ns")
        since = (
            datetime.fromtimestamp(since_ns // NS, self.zone()).date().isoformat()
            if since_ns is not None
            else None
        )
        result = {
            "start_utc": iso(timestamp_ns(start)),
            "end_utc": iso(timestamp_ns(end)),
            "first_day": first,
            "last_day": last,
            **zone_fields(self.config, timestamp_ns(end)),
            "enabled": self.websites_enabled,
            "since_ns": since_ns,
            "retention_days": SITE_DAYS,
            "sites": [],
            "devices": [],
            "site": site,
            "summary": {
                "total_bytes": None,
                "sites": 0,
                "top_site": None,
                "internet_bytes": None,
                "coverage": None,
            },
            "note": "Websites come from FortiGate Application Control and Web Filter logs for the same session. Sessions without such a log are not included. Only the site name (example.com) is kept, never full addresses. Device names are not authenticated user accounts.",
        }
        if not self._has_table("site_daily"):
            return result
        where, params = ["day>=?", "day<=?"], [first, last]
        for column, value in (("device", device), ("vlan", vlan)):
            if value:
                where.append(column + "=?")
                params.append(value)
        sites, devices = {}, {}
        for day, row_device, row_site, payload in self.db.execute(
            "SELECT day,device,site,payload FROM site_daily WHERE " + " AND ".join(where), params
        ):
            value = json.loads(payload)
            entry = sites.setdefault(
                row_site,
                {
                    "site": row_site,
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "records": 0,
                    "devices": set(),
                },
            )
            for column in ("upload_bytes", "download_bytes", "records"):
                entry[column] += value[column]
            entry["devices"].add(row_device)
            if row_site == site:
                target = devices.setdefault(
                    row_device,
                    {
                        "device_id": row_device,
                        "upload_bytes": 0,
                        "download_bytes": 0,
                        "records": 0,
                        "vlans": {},
                        "event_ns": -1,
                    },
                )
                for column in ("upload_bytes", "download_bytes", "records"):
                    target[column] += value[column]
                target["vlans"][value["vlan"]["key"]] = value["vlan"]
                target["event_ns"] = max(target["event_ns"], value["event_ns"])
        rows = []
        for entry in sites.values():
            entry["devices"] = len(entry["devices"])
            entry["total_bytes"] = entry["upload_bytes"] + entry["download_bytes"]
            rows.append(entry)
        rows.sort(key=lambda x: (-x["total_bytes"], x["site"]))
        selected = sorted(
            devices.values(),
            key=lambda x: (-(x["upload_bytes"] + x["download_bytes"]), x["device_id"]),
        )[:limit]
        profiles = self.profiles(x["device_id"] for x in selected)
        for target in selected:
            # Representative identifiers from the device's latest daily row.
            latest = self.db.execute(
                "SELECT payload FROM daily WHERE device=? AND day>=? AND day<=? ORDER BY day DESC LIMIT 1",
                (target["device_id"], first, last),
            ).fetchone()
            known = json.loads(latest[0]) if latest else {}
            target.update({k: known.get(k, "") for k in ("hostname", "ip", "mac", "identity_kind")})
            target["vlans"] = list(target["vlans"].values())
            target["total_bytes"] = target["upload_bytes"] + target["download_bytes"]
            target["profile"] = profiles.get(target["device_id"])
            target.pop("event_ns")
        total = sum(x["total_bytes"] for x in rows)
        internet = None
        if since and since <= last:
            site_bytes, internet = self._labelled_coverage(
                "site_daily", since_ns, first, last, device, vlan, deadline
            )
            result["summary"]["coverage"] = min(1.0, site_bytes / internet) if internet else None
        result.update(sites=rows[:limit], devices=selected, truncated=len(rows) > limit)
        result["summary"].update(
            total_bytes=total if rows else None,
            sites=len(rows),
            top_site=rows[0]["site"] if rows else None,
            internet_bytes=internet,
        )
        return result

    def people(
        self, start, end, *, now, person=None, device=None, vlan=None, limit=500, deadline=None
    ):
        """Recorded Internet bytes by the person FortiGate named, for whole days.

        Only records that name a person count (see `person_name`); `coverage` is
        their share of all recorded Internet bytes on the days since the first
        name was recorded. A person's devices are the endpoint identities whose
        records named them; one device can serve several people.
        """
        first, last = self.site_days(start, end, now, what="Person")
        if person is not None:
            # Names are stored normalized (see `person_name`), so a selection is too.
            person = person_name({"user": person})
        since_ns = self.state("people_first_ns")
        result = {
            "start_utc": iso(timestamp_ns(start)),
            "end_utc": iso(timestamp_ns(end)),
            "first_day": first,
            "last_day": last,
            **zone_fields(self.config, timestamp_ns(end)),
            "since_ns": since_ns,
            "person": person,
            "people": [],
            "devices": [],
            "truncated": False,
            "summary": {
                "total_bytes": None,
                "people": 0,
                "top_person": None,
                "devices": 0,
                "internet_bytes": None,
                "coverage": None,
            },
            "note": "Names come from the FortiGate, which learns who signed in at each address, for example from Active Directory. Only records that name a person are counted here; devices nobody signed in on, such as phones and printers, are not.",
        }
        if not self._has_table("person_daily"):
            return result
        where, params = ["day>=?", "day<=?"], [first, last]
        for column, value in (("device", device), ("vlan", vlan)):
            if value:
                where.append(column + "=?")
                params.append(value)
        people, devices, named = {}, {}, set()
        for row_device, row_person, payload in self.db.execute(
            "SELECT device,person,payload FROM person_daily WHERE " + " AND ".join(where), params
        ):
            value = json.loads(payload)
            named.add(row_device)
            entry = people.setdefault(
                row_person,
                {
                    "person": row_person,
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "records": 0,
                    "device_ids": set(),
                    "last_event_ns": -1,
                },
            )
            for column in ("upload_bytes", "download_bytes", "records"):
                entry[column] += value[column]
            entry["device_ids"].add(row_device)
            entry["last_event_ns"] = max(entry["last_event_ns"], value["event_ns"])
            if row_person == person:
                target = devices.setdefault(
                    row_device,
                    {
                        "device_id": row_device,
                        "upload_bytes": 0,
                        "download_bytes": 0,
                        "records": 0,
                        "vlans": {},
                        "last_event_ns": -1,
                    },
                )
                for column in ("upload_bytes", "download_bytes", "records"):
                    target[column] += value[column]
                target["vlans"][value["vlan"]["key"]] = value["vlan"]
                target["last_event_ns"] = max(target["last_event_ns"], value["event_ns"])
        # Representative identifiers from each named device's latest daily row.
        known = {}
        ids = sorted(named)
        for index in range(0, len(ids), 500):
            page = ids[index : index + 500]
            # The newest day comes from the primary-key index alone; only that
            # day's rows are read and decoded.
            for day, row_device, payload in self.db.execute(
                "SELECT d.day,d.device,d.payload FROM daily d JOIN (SELECT device,MAX(day) AS day "
                "FROM daily WHERE day>=? AND day<=? AND device IN ("
                + ",".join("?" * len(page))
                + ") GROUP BY device) m ON d.day=m.day AND d.device=m.device",
                [first, last, *page],
            ):
                if day >= known.get(row_device, ("",))[0]:
                    known[row_device] = (day, json.loads(payload))

        def identifiers(device_id):
            row = known.get(device_id, ("", {}))[1]
            return {k: row.get(k, "") for k in ("hostname", "ip", "mac", "identity_kind")}

        rows = []
        for entry in people.values():
            entry["total_bytes"] = entry["upload_bytes"] + entry["download_bytes"]
            found = (identifiers(d) for d in entry["device_ids"])
            names = sorted({x["hostname"] or x["ip"] for x in found} - {""})
            entry["devices"] = len(entry.pop("device_ids"))
            entry["device_names"] = names[:5]
            rows.append(entry)
        rows.sort(key=lambda x: (-x["total_bytes"], x["person"]))
        selected = sorted(
            devices.values(),
            key=lambda x: (-(x["upload_bytes"] + x["download_bytes"]), x["device_id"]),
        )[:limit]
        profiles = self.profiles(x["device_id"] for x in selected)
        for target in selected:
            target.update(identifiers(target["device_id"]))
            target["vlans"] = list(target["vlans"].values())
            target["total_bytes"] = target["upload_bytes"] + target["download_bytes"]
            target["profile"] = profiles.get(target["device_id"])
        total = sum(x["total_bytes"] for x in rows)
        internet = None
        if since_ns is not None:
            since = datetime.fromtimestamp(since_ns // NS, self.zone()).date().isoformat()
            if since <= last:
                named_bytes, internet = self._labelled_coverage(
                    "person_daily", since_ns, first, last, device, vlan, deadline
                )
                result["summary"]["coverage"] = (
                    min(1.0, named_bytes / internet) if internet else None
                )
        result.update(people=rows[:limit], devices=selected, truncated=len(rows) > limit)
        result["summary"].update(
            total_bytes=total if rows else None,
            people=len(rows),
            top_person=rows[0]["person"] if rows else None,
            devices=len(named),
            internet_bytes=internet,
        )
        return result

    def range_rows(self, start, end):
        """Return the historical list interface for direct callers."""
        return list(self._iter_range_rows(start, end))

    def newest_record_ns(self):
        """Event time of the newest received record, from the two latest daily summaries."""
        latest = self.db.execute("SELECT MAX(day) FROM daily").fetchone()[0]
        if not latest:
            return None
        first = (datetime.fromisoformat(latest).date() - timedelta(days=1)).isoformat()
        stamps = [
            json.loads(p).get("event_ns")
            for (p,) in self.db.execute("SELECT payload FROM daily WHERE day>=?", (first,))
        ]
        stamps = [s for s in stamps if type(s) is int]
        return max(stamps) if stamps else None

    def _iter_range_rows(self, start, end, deadline=None):
        # A partial day can contain millions of facts. Reports consume each row
        # immediately rather than keeping a second complete ledger in memory.
        zone = self.zone()
        start_local = datetime.fromtimestamp(start // NS, zone)
        end_local = datetime.fromtimestamp(end // NS, zone)
        first_full = start_local.date() + (
            timedelta() if starts_day(start, zone) else timedelta(days=1)
        )
        last_full_end = end_local.date()
        for row in self.db.execute(
            "SELECT payload FROM daily WHERE day>=? AND day<?",
            (first_full.isoformat(), last_full_end.isoformat()),
        ):
            yield json.loads(row[0])
        middle_start = timestamp_ns(
            datetime.combine(first_full, datetime.min.time(), zone).isoformat()
        )
        middle_end = timestamp_ns(
            datetime.combine(last_full_end, datetime.min.time(), zone).isoformat()
        )
        edges = [(start, min(end, middle_start)), (max(start, middle_end, middle_start), end)]
        for a, b in edges:
            if a < b:
                if a < self.state("ledger_floor_ns", 0):
                    raise ValueError(
                        "Partial-day detail expired; request whole calendar days or increase ledger retention before collection"
                    )
                day = datetime.fromtimestamp(a // NS, zone).date().isoformat()
                candidates = [
                    json.loads(r[0])
                    for r in self.db.execute("SELECT payload FROM daily WHERE day=?", (day,))
                ]
                included = set()
                partial = False
                for value in candidates:
                    first, last = value.get("first_event_ns", -1), value["event_ns"]
                    if a <= first and last < b:
                        yield value
                        included.add((value["device_id"], value["vlan"]["key"]))
                    elif last >= a and first < b:
                        partial = True
                if partial:
                    for count, value in enumerate(
                        self.ledger.range_facts(a, b, classification="INTERNET")
                    ):
                        # Reading raw records is the one unbounded step: stop
                        # before a caller's gateway gives up, and say why.
                        if (
                            deadline is not None
                            and count % 1000 == 0
                            and time.monotonic() > deadline
                        ):
                            raise ReportTooLarge("Partial-day detail did not finish in time")
                        if (
                            value["classification"] == "INTERNET"
                            and (value["device_id"], value["vlan"]["key"]) not in included
                        ):
                            yield {
                                **value,
                                "records": 1,
                                "flag_counts": {k: 1 for k in value["flags"]},
                            }

    def report(self, start, end, *, vlan=None, device=None, search="", deadline=None):
        start, end = timestamp_ns(start), timestamp_ns(end)
        if start >= end:
            raise ValueError("Report start must precede its end")
        grouped, flags = {}, defaultdict(int)
        for row in self._iter_range_rows(start, end, deadline):
            if vlan and row["vlan"]["key"] != vlan or device and row["device_id"] != device:
                continue
            if (
                search
                and search.casefold()
                not in " ".join(
                    str(row.get(k, "")) for k in ("ip", "mac", "hostname", "device_id")
                ).casefold()
            ):
                continue
            key = row["device_id"], row["vlan"]["key"]
            if key not in grouped:
                grouped[key] = {
                    **row,
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "pending_upload_bytes": 0,
                    "pending_download_bytes": 0,
                    "records": 0,
                    "flag_counts": {},
                }
            target = grouped[key]
            if row["event_ns"] > target["event_ns"]:
                for column in ("event_ns", "hostname", "ip", "mac", "source_interface"):
                    target[column] = row[column]
            for column in (
                "upload_bytes",
                "download_bytes",
                "pending_upload_bytes",
                "pending_download_bytes",
                "records",
            ):
                target[column] += row[column]
            for flag, count in row["flag_counts"].items():
                flags[flag] += count
                target["flag_counts"][flag] = target["flag_counts"].get(flag, 0) + count
        rows = sorted(
            grouped.values(), key=lambda x: x["upload_bytes"] + x["download_bytes"], reverse=True
        )
        totals = {
            column: sum(x[column] for x in rows) if rows else None
            for column in (
                "upload_bytes",
                "download_bytes",
                "pending_upload_bytes",
                "pending_download_bytes",
            )
        }
        vlans, devices = {}, {}
        for entry in rows:
            for grouping, key in ((vlans, entry["vlan"]["key"]), (devices, entry["device_id"])):
                if key not in grouping:
                    grouping[key] = {
                        **entry,
                        "upload_bytes": 0,
                        "download_bytes": 0,
                        "pending_upload_bytes": 0,
                        "pending_download_bytes": 0,
                        "records": 0,
                        "device_ids": set(),
                        "vlans": {},
                        "source_interfaces": set(),
                    }
                target = grouping[key]
                for column in (
                    "upload_bytes",
                    "download_bytes",
                    "pending_upload_bytes",
                    "pending_download_bytes",
                    "records",
                ):
                    target[column] += entry[column]
                target["device_ids"].add(entry["device_id"])
                target["vlans"][entry["vlan"]["key"]] = entry["vlan"]
                target["source_interfaces"].add(entry["source_interface"])
                if entry["event_ns"] > target["event_ns"]:
                    for column in ("event_ns", "hostname", "ip", "mac"):
                        target[column] = entry[column]
        for grouping in (vlans, devices):
            for entry in grouping.values():
                entry["observed_endpoint_identities"] = len(entry.pop("device_ids"))
                entry["source_interfaces"] = sorted(entry["source_interfaces"])
                entry["vlans"] = list(entry["vlans"].values())
                entry["total_bytes"] = entry["upload_bytes"] + entry["download_bytes"]
        return {
            "start_utc": iso(start),
            "end_utc": iso(end),
            "boundary": "[start,end)",
            **zone_fields(self.config, end),
            "source_record_classifications": self.classifications(start, end),
            "rows": rows,
            "devices": self._with_profiles(
                sorted(devices.values(), key=lambda x: x["total_bytes"], reverse=True)
            ),
            "vlans": sorted(vlans.values(), key=lambda x: x["total_bytes"], reverse=True),
            "totals": totals,
            "observed_endpoint_identities": len({x["device_id"] for x in rows}),
            "unverified_endpoint_identities": len(
                {x["device_id"] for x in rows if x["identity_kind"] != "MAC"}
            ),
            "flags": dict(flags),
            "traffic_coverage": "UNKNOWN",
            "status": "RECORDED_ONLY" if rows else "UNAVAILABLE",
            "note": "Received-log accounting, not certified billing. Bytes follow event timestamps; cross-boundary intervals and missing source traffic remain uncertain.",
        }

    def classifications(self, start, end):
        """Source-wide received counts, explicitly independent of device filters."""
        zone = self.zone()
        first = datetime.fromtimestamp(start // NS, zone).date().isoformat()
        last = datetime.fromtimestamp((end - 1) // NS, zone).date().isoformat()
        counts = defaultdict(int)
        for row in self.db.execute(
            "SELECT day,classification,records,first_stamp,last_stamp FROM quality WHERE day>=? AND day<=?",
            (first, last),
        ):
            if start <= row[3] and row[4] < end:
                counts[row[1]] += row[2]
            else:
                boundary = timestamp_ns(
                    datetime.fromisoformat(row[0]).replace(tzinfo=zone).isoformat()
                )
                stop = timestamp_ns(
                    (datetime.fromisoformat(row[0]) + timedelta(days=1))
                    .replace(tzinfo=zone)
                    .isoformat()
                )
                # Expired partial-day selections were already refused by the
                # main report path. Count retained facts at the exact edges.
                count = self.ledger.count_classification(
                    max(start, boundary), min(end, stop), row[1]
                )
                counts[row[1]] += count
        return dict(counts)

    def line_devices(self, start, end, interface, *, limit=15, deadline=None):
        """Devices whose recorded Internet traffic left through one line in [start,end).

        Reads raw records, so the window must still be inside the raw ledger. The line is
        the record's own egress interface, not a guess from current SD-WAN rules.
        """
        start, end = timestamp_ns(start), timestamp_ns(end)
        if start >= end or not 1 <= limit <= 100:
            raise ValueError("A positive window and a device limit from 1 to 100 are required")
        if start < self.state("ledger_floor_ns", 0):
            raise LedgerExpired("Device detail for this time is no longer kept")
        grouped, scanned_until = {}, end
        for count, fact in enumerate(
            self.ledger.range_facts(start, end, classification="INTERNET")
        ):
            # Records come in time order: stopping early still describes [start, here).
            if deadline is not None and count % 1000 == 0 and time.monotonic() > deadline:
                scanned_until = fact["event_ns"]
                break
            if fact.get("wan") != interface:
                continue
            row = grouped.get(fact["device_id"])
            if row is None:
                row = grouped[fact["device_id"]] = {
                    "device_id": fact["device_id"],
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "records": 0,
                    "event_ns": -1,
                }
            if fact["event_ns"] > row["event_ns"]:
                row.update(
                    event_ns=fact["event_ns"],
                    hostname=fact.get("hostname", ""),
                    ip=fact.get("ip", ""),
                    mac=fact.get("mac", ""),
                    vlan=(fact.get("vlan") or {}).get("interface")
                    or (fact.get("vlan") or {}).get("key", ""),
                )
            row["upload_bytes"] += fact.get("upload_bytes") or 0
            row["download_bytes"] += fact.get("download_bytes") or 0
            row["records"] += 1
        rows = sorted(
            grouped.values(),
            key=lambda r: (-(r["upload_bytes"] + r["download_bytes"]), r["device_id"]),
        )
        return {
            "interface": interface,
            "complete": scanned_until == end,
            "scanned_until_ns": scanned_until,
            "device_count": len(rows),
            "upload_bytes": sum(r["upload_bytes"] for r in rows),
            "download_bytes": sum(r["download_bytes"] for r in rows),
            "devices": rows[:limit],
        }

    def history(self, device, *, months=False, vlan=None, limit=400):
        if not re.fullmatch(r"[a-f0-9]{64}", device) or not 1 <= limit <= 3650:
            raise ValueError("Invalid device history selection")
        # The primary key is (day,device,vlan): looking each kept day up with the
        # device is an index seek, where `WHERE device=?` alone walks every row.
        oldest, newest = self.db.execute("SELECT MIN(day),MAX(day) FROM daily").fetchone()
        rows = []
        if oldest:
            last = datetime.fromisoformat(newest).date()
            span = (last - datetime.fromisoformat(oldest).date()).days + 1
            days = [(last - timedelta(days=i)).isoformat() for i in range(min(span, 10000))]
            for index in range(0, len(days), 500):
                page = days[index : index + 500]
                rows += self.db.execute(
                    "SELECT day,payload FROM daily WHERE day IN ("
                    + ",".join("?" * len(page))
                    + ") AND device=?",
                    [*page, device],
                ).fetchall()
        values = {}
        for day, payload in rows:
            row = json.loads(payload)
            if vlan and row["vlan"]["key"] != vlan:
                continue
            key = day[:7] if months else day
            if key not in values:
                values[key] = {
                    "period": key,
                    "upload_bytes": 0,
                    "download_bytes": 0,
                    "pending_upload_bytes": 0,
                    "pending_download_bytes": 0,
                    "traffic_coverage": "UNKNOWN",
                    "observed_days": set(),
                }
            for column in (
                "upload_bytes",
                "download_bytes",
                "pending_upload_bytes",
                "pending_download_bytes",
            ):
                values[key][column] += row[column]
            values[key]["observed_days"].add(day)
        result = []
        for key in sorted(values)[-limit:]:
            value = values[key]
            value["observed_days"] = len(value["observed_days"])
            result.append(value)
        return result

    def diagnostics(self):
        # Separate extrema let the existing facts_stamp index stop at its ends.
        floor = self.state("ledger_floor_ns", 0)
        first, last = self.ledger.fact_extrema(floor)
        delivery = self.delivery_max()
        try:
            # Application Control IDs learned from logs; none means Live shows IDs, not names.
            app_ids = self.db.execute("SELECT count(*) FROM app_catalog").fetchone()[0]
        except sqlite3.OperationalError:
            app_ids = None
        # Listed once a session went over SESSION_EVENTS_LIMIT (see _derive_again).
        long_sessions = {
            key: self.state(key)
            for key in ("long_sessions", "long_session_uncounted_records")
            if self.state(key)
        }
        return {
            "app_ids_seen": app_ids,
            "checkpoint_ns": self.state("checkpoint_ns"),
            "last_received_event_ns": last,
            "first_retained_event_ns": first,
            "last_delivery_ns": delivery,
            "replay_candidates": self.state("replay_candidates", 0),
            "late_rejections": self.state("late_rejections", 0),
            "parser_rejections": self.state("parser_rejections", 0),
            "ledger_floor_ns": self.state("ledger_floor_ns"),
            "summary_floor_day": self.state("summary_floor_day"),
            "traffic_coverage": "UNKNOWN",
            "source_identity_bound": bool(self.config.get("expected_devid")),
            "inventory_available": bool(self.inventory.get("interfaces")),
            **long_sessions,
        }


class _PruneBudget:
    """What one prune step may still do: a number of rows and, when given, seconds.

    It is never spent before the first piece of work, so every step makes
    progress however little time it is given.
    """

    def __init__(self, rows, seconds):
        self.left, self.used, self.started = rows, 0, False
        self.deadline = None if seconds is None else time.monotonic() + seconds

    def use(self, rows):
        self.started = True
        self.left -= rows
        self.used += rows

    def spent(self):
        return self.started and (
            self.left <= 0 or (self.deadline is not None and time.monotonic() >= self.deadline)
        )


class Store(StoreReports):
    def __init__(self, path, config, inventory=None, *, storage_format=None):
        if config["accounting_timezone"] == "browser":
            raise ValueError("Accounting requires an explicit IANA timezone")
        tz(config["accounting_timezone"])
        self.config, self.inventory = dict(config), inventory or {"interfaces": []}
        self.websites_enabled = config.get("accounting_websites") is True
        self.path = None if str(path) == ":memory:" else Path(path).resolve()
        self.db = sqlite3.connect(str(path), timeout=20, check_same_thread=False)
        try:
            self.db.row_factory = sqlite3.Row
            if not self.db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                # A new file returns freed space to the filesystem (reclaim_space).
                self.db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            selected_format = detect_storage_format(self.db, storage_format)
            self.db.executescript(
                "PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA journal_size_limit=134217728; PRAGMA cache_size=-2048; PRAGMA foreign_keys=ON;"
            )
            self.ledger = open_ledger(self.db, storage_format=selected_format)
            self.storage_format = self.ledger.format
            contract = {
                k: config.get(k)
                for k in ("accounting_timezone", "source_id", "vdom", "expected_devid")
            }
            existing = self.state("contract")
            follow = follows_fortigate_from(existing, contract)
            if not contract_change_allowed(existing, contract):
                raise ValueError(
                    "Accounting identity/timezone contract changed; use an explicitly rebuilt database"
                )
            with self.db:
                for statement in DERIVED_SCHEMA:
                    self.db.execute(statement)
                # Websites are counted from the moment they are switched on. While
                # off nothing is linked or added, and existing rows simply expire.
                if self.websites_enabled and self.state("websites_since_ns") is None:
                    self.set_state("websites_since_ns", time.time_ns())
                elif not self.websites_enabled and self.state("websites_since_ns") is not None:
                    self.set_state("websites_since_ns", None)
                if follow and self.state("zone_timeline") is None:
                    # Days counted so far keep their zone; the FortiGate's own
                    # offset applies from the next local day it reports.
                    self.set_state("zone_timeline", [[None, existing["accounting_timezone"]]])
                self.set_state("contract", contract)
                self._load_zone()
                # Rebuild this optional derived observation once on writer open,
                # including after an older version or an offline DB restore.
                self.set_state("delivery_max_ns", self.ledger.max_delivery_stamp())
        except Exception:
            # Construction did not return a usable Store to its caller. Close
            # its connection, retaining the original failure if close also fails.
            try:
                self.db.close()
            except Exception:
                pass
            raise

    def close(self):
        self.db.close()

    def zone(self):
        return zone_of(self.config)

    def _load_zone(self, fallback=None):
        if self.config["accounting_timezone"] == FORTIGATE_ZONE:
            self.config["_zone"] = ZoneTimeline.load(self.state("zone_timeline") or fallback)

    def _follow_fortigate_clock(self, events):
        """Record the FortiGate's UTC offset; a change applies from the next local day."""
        if self.config["accounting_timezone"] != FORTIGATE_ZONE:
            return
        seen = self.state("zone_observed_ns", -1)
        latest = max(
            (e for e in events if "utc_offset" in e and e["event_ns"] >= seen),
            key=lambda e: e["event_ns"],
            default=None,
        )
        if latest is None:
            return
        offset, at = latest["utc_offset"], latest["event_ns"]
        stored = self.state("zone_timeline")
        if stored is None:
            stored = [[None, offset]]
        else:
            zone = ZoneTimeline.load(stored)
            day = datetime.fromtimestamp(at // NS, zone).date()
            if stored[-1][0] is not None and calendar_date.fromisoformat(stored[-1][0]) > day:
                # A change not in effect yet is replaced by what the FortiGate reports now.
                stored = stored[:-1]
                zone = ZoneTimeline.load(stored)
            local = datetime.fromtimestamp(at // NS, zone).replace(tzinfo=None)
            if zone.zone_for(day).utcoffset(local) != timedelta(seconds=offset):
                reported = datetime.fromtimestamp(
                    at // NS, timezone(timedelta(seconds=offset))
                ).date()
                effective = max(reported, day) + timedelta(days=1)
                stored = stored + [[effective.isoformat(), offset]]
        self.set_state("zone_timeline", stored)
        self.set_state("zone_observed_ns", at)
        self.config["_zone"] = ZoneTimeline.load(stored)

    @classmethod
    def open_readonly(cls, path, config, inventory=None, *, storage_format=None):
        """Read an existing format without initializing schema or writer state."""
        if str(path) == ":memory:":
            raise ValueError("Read-only storage requires an existing file-backed database")
        if config["accounting_timezone"] == "browser":
            raise ValueError("Accounting requires an explicit IANA timezone")
        tz(config["accounting_timezone"])
        reader = object.__new__(cls)
        reader.config, reader.inventory = dict(config), inventory or {"interfaces": []}
        reader.websites_enabled = config.get("accounting_websites") is True
        reader.path = Path(path).resolve()
        reader.db = sqlite3.connect(
            reader.path.as_uri() + "?mode=ro", uri=True, timeout=2, check_same_thread=False
        )
        try:
            reader.db.row_factory = sqlite3.Row
            reader.db.execute("PRAGMA query_only=ON")
            reader.db.execute("PRAGMA cache_size=-2048")
            reader.ledger = open_ledger(reader.db, storage_format=storage_format, initialize=False)
            reader.storage_format = reader.ledger.format
            contract = {
                key: config.get(key)
                for key in ("accounting_timezone", "source_id", "vdom", "expected_devid")
            }
            existing = reader.state("contract")
            follow = follows_fortigate_from(existing, contract)
            if not contract_change_allowed(existing, contract):
                raise ValueError(
                    "Accounting identity/timezone contract changed; use an explicitly rebuilt database"
                )
            reader._load_zone([[None, existing["accounting_timezone"]]] if follow else None)
        except Exception:
            reader.db.close()
            raise
        return reader

    def reader(self):
        """Open an independent, non-migrating reader of the existing WAL store.

        Never call the writer constructor here: reports cannot create tables,
        update the contract or write state. In-memory callers keep the serialized
        compatibility path because an ordinary :memory: DB cannot be reopened.
        """
        if self.path is None:
            return None
        return self.open_readonly(
            self.path, self.config, self.inventory, storage_format=self.storage_format
        )

    def state(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, key, value):
        self.db.execute(
            "INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def reclaim_space(self, max_bytes=1024**3):
        """Return free pages above a reserve to the filesystem; the bytes returned.

        Pruning frees pages inside the file. Writes reuse them, so a reserve is
        kept; the rest is released, at most ``max_bytes`` per call, so the file
        shrinks back after a backlog instead of keeping its largest size. Only
        files created with incremental auto-vacuum can do this; an older file
        needs one offline compaction (accounting_migrate.py --slim).
        """
        db = self.db
        if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
            return 0
        page = db.execute("PRAGMA page_size").fetchone()[0]
        total = db.execute("PRAGMA page_count").fetchone()[0]
        free = db.execute("PRAGMA freelist_count").fetchone()[0]
        reserve = max(RECLAIM_RESERVE_BYTES // page, (total - free) // 10)
        pages = min(free - reserve, max_bytes // page)
        if pages <= 0:
            return 0
        db.execute("PRAGMA incremental_vacuum(" + str(int(pages)) + ")").fetchall()
        return pages * page

    def delivery_max(self):
        missing = object()
        maximum = self.state("delivery_max_ns", missing)
        return self.ledger.max_delivery_stamp() if maximum is missing else maximum

    @contextmanager
    def _rollup_batch(self):
        """Summary rows touched by one ingest live here until its transaction
        ends; a failed batch rolls back and its cache is discarded."""
        self._batch = {
            "quality": {},
            "daily": {},
            "app_daily": {},
            "site_daily": {},
            "person_daily": {},
            "device_profile": {},
            "dirty": set(),
            "first": None,
            "people_first": None,
            "sites": {},
            "sites_before": {},
        }
        try:
            yield
        finally:
            self._batch = None

    _ROW_SELECT = {
        "quality": "SELECT records,first_stamp,last_stamp FROM quality WHERE day=? AND classification=?",
        "daily": "SELECT payload FROM daily WHERE day=? AND device=? AND vlan=?",
        "app_daily": "SELECT payload FROM app_daily WHERE day=? AND device=? AND vlan=? AND app=? AND category=?",
        "site_daily": "SELECT payload FROM site_daily WHERE day=? AND device=? AND vlan=? AND site=?",
        "person_daily": "SELECT payload FROM person_daily WHERE day=? AND device=? AND vlan=? AND person=?",
        "device_profile": "SELECT payload FROM device_profile WHERE device=?",
    }

    _websites_since = None
    # Tail-path state of the writer (see _derive_tail). Class defaults, because
    # readers are created without __init__ and never ingest.
    _footprints = None  # session -> footprint text, for committed batches only
    _staged = None  # footprints of the batch being ingested
    _data_version = None
    _zone_seen = None
    # How the last ingest derived its sessions; written to the service's last_batch.
    last_derive = None
    # The floor, steps and rows of the last prune pass this process finished.
    last_prune = None
    # ((start, floor), sessions) of the pass under way that kept an anchor.
    _prune_anchored = None
    _ROW_KEYS = {
        "daily": ("day", "device", "vlan"),
        "app_daily": ("day", "device", "vlan", "app", "category"),
        "site_daily": ("day", "device", "vlan", "site"),
        "person_daily": ("day", "device", "vlan", "person"),
    }

    def _row(self, table, key):
        """A summary row as this batch currently sees it; None when absent.

        Each row is read at most once per batch and written once by
        `_flush_rollups`, instead of a read, decode, encode and write for every
        fact. The steps applied to it are unchanged, so the stored rows are the
        same as applying each fact directly.
        """
        rows = self._batch[table]
        if key not in rows:
            # A detached batch folds facts on their own and never reads stored rows.
            if self._batch.get("detached"):
                rows[key] = None
                return None
            found = self.db.execute(self._ROW_SELECT[table], key).fetchone()
            rows[key] = (
                None
                if found is None
                else list(found)
                if table == "quality"
                else json.loads(found[0])
            )
        return rows[key]

    def _put(self, table, key, value):
        self._batch[table][key] = value
        self._batch["dirty"].add((table, key))

    def _flush_rollups(self):
        batch = self._batch
        for table, key in sorted(batch["dirty"], key=lambda item: (item[0], item[1])):
            value = batch[table][key]
            if table == "quality":
                if value is None:
                    self.db.execute("DELETE FROM quality WHERE day=? AND classification=?", key)
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO quality VALUES(?,?,?,?,?)", (*key, *value)
                    )
            elif table == "device_profile":
                self.db.execute(
                    "INSERT OR REPLACE INTO device_profile VALUES(?,?)", (*key, json.dumps(value))
                )
            elif value is None:
                where = " AND ".join(c + "=?" for c in self._ROW_KEYS[table])
                self.db.execute("DELETE FROM " + table + " WHERE " + where, key)
            else:
                self.db.execute(
                    "INSERT OR REPLACE INTO "
                    + table
                    + " VALUES("
                    + ",".join("?" * (len(key) + 1))
                    + ")",
                    (*key, json.dumps(value)),
                )
        if batch["first"] is not None and batch["first"] != self.state("applications_first_ns"):
            self.set_state("applications_first_ns", batch["first"])
        people_first = batch["people_first"]
        if people_first is not None and people_first != self.state("people_first_ns"):
            self.set_state("people_first_ns", people_first)
        for appid, entry in sorted(batch.get("catalog", {}).items()):
            self.db.execute(
                "INSERT OR REPLACE INTO app_catalog VALUES(?,?)", (appid, json.dumps(entry))
            )
        self._catalog_pending = batch.get("catalog", {})
        self._batch = None

    def _rollup(self, fact, sign):
        if fact["classification"] == "BASELINE_ANCHOR":
            return
        qkey = (fact["day"], fact["classification"])
        current = self._row("quality", qkey)
        if current is None:
            current = [sign, fact["event_ns"], fact["event_ns"]]
        else:
            current = [
                current[0] + sign,
                min(current[1], fact["event_ns"]),
                max(current[2], fact["event_ns"]),
            ]
        self._put("quality", qkey, current if current[0] > 0 else None)
        if fact["classification"] != "INTERNET":
            return
        key = (fact["day"], fact["device_id"], fact["vlan"]["key"])
        value = self._row("daily", key)
        if value is None:
            # A JSON round trip gives the same independent copy a stored row would.
            value = json.loads(
                json.dumps(
                    {
                        **fact,
                        "records": 0,
                        "upload_bytes": 0,
                        "download_bytes": 0,
                        "pending_upload_bytes": 0,
                        "pending_download_bytes": 0,
                        "flag_counts": {},
                        "first_event_ns": fact["event_ns"],
                    }
                )
            )
        for column in (
            "upload_bytes",
            "download_bytes",
            "pending_upload_bytes",
            "pending_download_bytes",
        ):
            value[column] += sign * fact[column]
        value["records"] += sign
        if sign > 0:
            value["first_event_ns"] = min(
                value.get("first_event_ns", fact["event_ns"]), fact["event_ns"]
            )
        for flag in fact["flags"]:
            value["flag_counts"][flag] = value["flag_counts"].get(flag, 0) + sign
        value["flag_counts"] = {k: v for k, v in value["flag_counts"].items() if v}
        if sign > 0 and fact["event_ns"] >= value["event_ns"]:
            for column in (
                "event_ns",
                "hostname",
                "ip",
                "mac",
                "source_interface",
                "identity_kind",
            ):
                value[column] = fact[column]
        self._put("daily", key, value if value["records"] > 0 else None)

    def _app_rollup(self, fact, labels, sign):
        """Maintain day × device × VLAN × application totals beside `daily`.

        Labels come from the fact's own record. Bytes are exactly the fact's, so
        application totals add up to device totals for the days they cover.
        """
        if fact["classification"] != "INTERNET":
            return
        if sign > 0 and labels:
            self._remember_labels(fact, labels)
        key = (
            fact["day"],
            fact["device_id"],
            fact["vlan"]["key"],
            labels.get("app", ""),
            labels.get("appcat", ""),
        )
        value = self._row("app_daily", key)
        if value is None:
            value = json.loads(
                json.dumps(
                    {
                        "vlan": fact["vlan"],
                        "records": 0,
                        "upload_bytes": 0,
                        "download_bytes": 0,
                        "pending_upload_bytes": 0,
                        "pending_download_bytes": 0,
                        "risk": "",
                        "event_ns": fact["event_ns"],
                        "hostname": fact["hostname"],
                        "ip": fact["ip"],
                        "mac": fact["mac"],
                        "identity_kind": fact["identity_kind"],
                        "first_event_ns": fact["event_ns"],
                    }
                )
            )
        for column in (
            "upload_bytes",
            "download_bytes",
            "pending_upload_bytes",
            "pending_download_bytes",
        ):
            value[column] += sign * fact[column]
        value["records"] += sign
        if sign > 0 and "first_event_ns" in value:
            # Lower bound of the row's events; rows written before this field
            # existed fall back to the start of their own day when read.
            value["first_event_ns"] = min(value["first_event_ns"], fact["event_ns"])
        if sign > 0 and fact["event_ns"] >= value["event_ns"]:
            for column in ("event_ns", "hostname", "ip", "mac", "identity_kind"):
                value[column] = fact[column]
            value["risk"] = labels.get("apprisk", value["risk"])
        self._put("app_daily", key, value if value["records"] > 0 else None)

    def _session_site(self, session):
        """The site linked to a traffic session, as this batch sees it."""
        sites = self._batch["sites"]
        if session not in sites:
            found = self.db.execute(
                "SELECT site FROM session_site WHERE session=?", (session,)
            ).fetchone()
            sites[session] = found[0] if found else None
        return sites[session]

    def _link_site(self, site, session, event_ns):
        """Keep the first site seen for a session. True when this added a link.

        The site the session had before this batch is remembered, so facts the
        session already counted are taken back out of the same rows.
        """
        if self._session_site(session) is not None:
            return False
        self._batch["sites_before"].setdefault(session, None)
        self.db.execute("INSERT INTO session_site VALUES(?,?,?)", (session, site, event_ns))
        self._batch["sites"][session] = site
        return True

    def _site_rollup(self, fact, site, sign):
        """Day × device × VLAN × site totals, from exactly the fact's counted bytes."""
        if site is None or fact["classification"] != "INTERNET":
            return
        since = self._websites_since
        if since is None or fact["event_ns"] < since:
            return
        key = (fact["day"], fact["device_id"], fact["vlan"]["key"], site)
        value = self._row("site_daily", key)
        if value is None:
            value = {
                "vlan": fact["vlan"],
                "records": 0,
                "upload_bytes": 0,
                "download_bytes": 0,
                "first_event_ns": fact["event_ns"],
                "event_ns": fact["event_ns"],
            }
        value["upload_bytes"] += sign * fact["upload_bytes"]
        value["download_bytes"] += sign * fact["download_bytes"]
        value["records"] += sign
        if sign > 0:
            value["first_event_ns"] = min(value["first_event_ns"], fact["event_ns"])
            value["event_ns"] = max(value["event_ns"], fact["event_ns"])
        self._put("site_daily", key, value if value["records"] > 0 else None)

    def _person_rollup(self, fact, labels, sign):
        """Day × device × VLAN × person totals, from exactly the fact's counted bytes.

        The person is the one the fact's own record names, so a device used by
        two people in a day is split by record, never guessed.
        """
        if fact["classification"] != "INTERNET":
            return
        person = person_name(labels)
        if person is None:
            return
        if sign > 0:
            self._note_people_first(fact["event_ns"])
        key = (fact["day"], fact["device_id"], fact["vlan"]["key"], person)
        value = self._row("person_daily", key)
        if value is None:
            value = {
                "vlan": fact["vlan"],
                "records": 0,
                "upload_bytes": 0,
                "download_bytes": 0,
                "first_event_ns": fact["event_ns"],
                "event_ns": fact["event_ns"],
            }
        value["upload_bytes"] += sign * fact["upload_bytes"]
        value["download_bytes"] += sign * fact["download_bytes"]
        value["records"] += sign
        if sign > 0:
            value["first_event_ns"] = min(value["first_event_ns"], fact["event_ns"])
            value["event_ns"] = max(value["event_ns"], fact["event_ns"])
        self._put("person_daily", key, value if value["records"] > 0 else None)

    def _note_people_first(self, event_ns):
        """The earliest record that names a person; it only ever moves earlier."""
        first = self._batch["people_first"]
        if first is None:
            first = self.state("people_first_ns")
        if first is None or event_ns < first:
            self._batch["people_first"] = event_ns

    def _remember_labels(self, fact, labels):
        """Record when labelled evidence starts and each endpoint's latest profile."""
        self._remember_first(fact["event_ns"])
        entry = catalog_entry(labels)
        if entry is not None:
            self._remember_app(labels["appid"], entry)
        self._remember_profile(fact, labels)

    def _remember_first(self, event_ns):
        """The earliest labelled record; it only ever moves earlier."""
        batch = self._batch
        first = (
            batch["first"] if batch["first"] is not None else self.state("applications_first_ns")
        )
        if first is None or event_ns < first:
            first = event_ns
        batch["first"] = first

    def _remember_app(self, appid, entry):
        """Queue an application's name for the catalog when it differs from the known one."""
        known = getattr(self, "_catalog_seen", None)
        if known is None:
            known = self._catalog_seen = {}
        pending = self._batch.setdefault("catalog", {})
        if pending.get(appid, known.get(appid)) != entry:
            # Remembered as written only after the batch commits (see ingest).
            pending[appid] = entry

    def _remember_profile(self, fact, labels):
        """Keep the endpoint's latest detection labels and the person it last named."""
        profile = {name: labels[key] for key, name in PROFILE_LABELS.items() if labels.get(key)}
        # Only a device known by its MAC address keeps the person beside it. Other
        # identities last one session or one record, so a profile for each of them
        # would grow with every named session; profiles are never pruned.
        person = person_name(labels) if fact.get("identity_kind") == "MAC" else None
        if not profile and person is None:
            return
        key = (fact["device_id"],)
        old = self._row("device_profile", key) or {}
        value = dict(old)
        if profile and old.get("event_ns", -1) <= fact["event_ns"]:
            # The latest detection labels replace the previous ones together.
            value = {k: v for k, v in old.items() if k in ("person", "person_ns")}
            value.update(profile, event_ns=fact["event_ns"])
        if person is not None and old.get("person_ns", -1) <= fact["event_ns"]:
            # The last person a record named on this device; records that name
            # nobody leave it, since most records of a signed-in device do.
            value.update(person=person, person_ns=fact["event_ns"])
        if value != old:
            self._put("device_profile", key, value)

    def _derive_again(self, session, added):
        """Take a session's facts back out and derive them again from its events.

        A session with more than SESSION_EVENTS_LIMIT retained events keeps the
        facts of its older events as counted. Only the newest events are derived
        again, from a baseline anchor made of the last older event, as pruning
        does, so one long session never stops ingestion. Their facts are
        flagged; a new record older than the cut is kept but not counted.

        A session derived here in full, without a cut, leaves a footprint for
        the tail path once it has TAIL_MIN_EVENTS events (see _derive_tail).
        """
        if self._footprints:
            self._footprints.pop(session, None)
        self._count("full")
        cut = self.ledger.stamp_before_newest(session, SESSION_EVENTS_LIMIT)
        rows = self.ledger.session_events(session, limit=SESSION_EVENTS_LIMIT + 1, after=cut)
        events, anchor = rows, None
        if cut is not None:
            same_stamp = self.ledger.latest_session_events_before(session, cut + 1)
            uid, event = max(same_stamp, key=lambda row: event_order(row[1]))
            fact = self.ledger.event_fact(uid)
            seed = fact["generation_seed"] if fact else event.get("generation_seed", uid)
            anchor = {**event, "anchor": True, "generation_seed": seed}
            events = [anchor, *rows]
            if self.ledger.stamp_before_newest(session, SESSION_EVENTS_LIMIT + len(added)) is None:
                # Over the limit only since this batch: count the session once.
                self.set_state("long_sessions", self.state("long_sessions", 0) + 1)
            late = sum(stamp <= cut for stamp in added)
            if late:
                total = self.state("long_session_uncounted_records", 0) + late
                self.set_state("long_session_uncounted_records", total)
        labels = {row["uid"]: row.get("meta") or {} for row in rows}
        site_now = self._session_site(session) if self._websites_since is not None else None
        site_before = self._batch["sites_before"].get(session, site_now)
        for old in self.ledger.session_facts(session, after=cut):
            self._rollup(old, -1)
            self._app_rollup(old, labels.get(old["uid"], {}), -1)
            self._site_rollup(old, site_before, -1)
            self._person_rollup(old, labels.get(old["uid"], {}), -1)
        self.ledger.delete_session_facts(session, after=cut)
        fold = {}
        facts = derive_session(events, self.inventory, self.config, end=fold)
        for fact in facts:
            if anchor is not None:
                if fact["uid"] == anchor["uid"]:
                    continue
                fact["flags"] = sorted({*fact["flags"], LONG_SESSION_FLAG})
            self.ledger.insert_fact(fact, session)
            self._rollup(fact, 1)
            self._app_rollup(fact, labels.get(fact["uid"], {}), 1)
            self._site_rollup(fact, site_now, 1)
            self._person_rollup(fact, labels.get(fact["uid"], {}), 1)
        if (
            cut is None
            and TAIL_MIN_EVENTS is not None
            and self._staged is not None
            and len(rows) >= TAIL_MIN_EVENTS
            and all(row.get("network_evidence") for row in rows)
        ):
            # Only from every retained event and no cut, so the footprint's
            # event count is exact and its facts are all the session's facts.
            footprint = self._footprint(None, facts, labels, site_now, fold)
            if footprint is not None:
                self._staged[session] = footprint
                self._count("footprints_built")

    # The tail path.
    #
    # Deriving a session in full takes its stored facts back out of the summary
    # rows, deletes them, derives every event again and adds the facts back. For
    # a long-lived connection that logs every few minutes, that repeats work
    # growing with its age on every batch. When every new event of a session
    # sorts after all its retained ones, the old facts come out of the
    # derivation unchanged (derive_session is a left fold over events in time
    # order), so only the new events need deriving. What taking the old facts
    # out and adding them back does to the summary rows is computed in closed
    # form from the session's footprint: the summary rows its facts alone would
    # make ("shadow rows") and the few label side effects that can fire again.
    # The result is the same stored rows, facts and state as the full path,
    # except that old facts keep their row ids. Whenever a condition for that
    # does not hold, the session is derived in full, which also rebuilds its
    # footprint. Footprints live only in memory and only for committed batches.

    def _count(self, name, reason=None):
        counts = self.last_derive
        if counts is None:
            return
        if reason is None:
            counts[name] += 1
        else:
            counts[name][reason] = counts[name].get(reason, 0) + 1

    def _check_footprints(self):
        """Forget every footprint when another connection changed the database."""
        version = self.db.execute("PRAGMA data_version").fetchone()[0]
        if version != self._data_version:
            if self._footprints:
                self._footprints.clear()
            self._data_version = version

    def _scratch_rollups(self, seed, facts, labels, site):
        """The summary rows `facts` alone make, folded onto the rows in `seed`.

        The facts are counted by the same rollup steps as a real batch, in a
        detached batch that reads no stored row and no state, so the result is
        exactly what the session's facts would build on their own.
        """
        saved = self._batch
        batch = {table: {} for table in (*SHADOW_TABLES, "device_profile")}
        batch.update(
            dirty=set(),
            first=-1,
            people_first=-1,
            sites={},
            sites_before={},
            catalog={},
            detached=True,
        )
        for table, key, value in seed:
            batch[table][key] = value
        self._batch = batch
        try:
            for fact in facts:
                own = labels.get(fact["uid"], {})
                self._rollup(fact, 1)
                self._app_rollup(fact, own, 1)
                self._site_rollup(fact, site, 1)
                self._person_rollup(fact, own, 1)
        finally:
            self._batch = saved
        return [
            (table, key, value)
            for table in SHADOW_TABLES
            for key, value in batch[table].items()
            if value is not None
        ]

    def _footprint(self, base, facts, labels, site, fold):
        """A session's footprint, as compact JSON text, or None when too large.

        `base` is the parsed footprint the facts extend, or None for a session
        derived in full. Shadow rows are folded only from derived facts: their
        key order, which a row created from a fact copies, is part of the
        stored text, and decoded facts order their keys differently.
        """
        if base is None:
            base = {
                "events": 0,
                "last_stamp": None,
                "rows": [],
                "ties": {},
                "catalog": {},
                "labelled": None,
                "named": None,
                "profile": {},
                "person": {},
            }
        seed = [(table, tuple(key), value) for table, key, value in base["rows"]]
        latest = {json.dumps(list(key)): v["event_ns"] for t, key, v in seed if t == "app_daily"}
        rows = self._scratch_rollups(seed, facts, labels, site)
        ties, catalog = base["ties"], base["catalog"]
        labelled, named = base["labelled"], base["named"]
        groups = {"profile": base["profile"], "person": base["person"]}
        for index, fact in enumerate(facts, base["events"]):
            if fact["classification"] != "INTERNET":
                continue
            own, stamp, device = labels.get(fact["uid"], {}), fact["event_ns"], fact["device_id"]
            # An application row takes the risk of its newest facts, last one first.
            name = json.dumps(
                [
                    fact["day"],
                    device,
                    fact["vlan"]["key"],
                    own.get("app", ""),
                    own.get("appcat", ""),
                ]
            )
            if name not in latest or stamp > latest[name]:
                latest[name] = stamp
                ties[name] = [own["apprisk"]] if "apprisk" in own else []
            elif stamp == latest[name] and "apprisk" in own:
                ties[name] = [own["apprisk"]]
            person = person_name(own)
            if person is not None:
                named = stamp if named is None else min(named, stamp)
            if not own:
                continue
            labelled = stamp if labelled is None else min(labelled, stamp)
            entry = catalog_entry(own)
            if entry is not None:
                runs = catalog.setdefault(own["appid"], [])
                if not runs or runs[-1] != entry:
                    runs.append(entry)
                    # Replaying runs leaves the same pending entry as replaying
                    # the last two: the last differs from the one before it.
                    del runs[:-2]
            stub = [
                index,
                {"device_id": device, "identity_kind": fact["identity_kind"], "event_ns": stamp},
                {key: own[key] for key in STUB_LABELS if key in own},
            ]
            for group, fires in (
                ("profile", any(own.get(key) for key in PROFILE_LABELS)),
                ("person", person is not None and fact["identity_kind"] == "MAC"),
            ):
                held = groups[group].get(device)
                if not fires:
                    continue
                if held is None or stamp > held[0]:
                    groups[group][device] = [stamp, [stub]]
                elif stamp == held[0]:
                    held[1].append(stub)
        stubs = sum(len(held[1]) for group in groups.values() for held in group.values())
        if (
            len(rows) > FOOTPRINT_MAX_ROWS
            or sum(len(runs) for runs in catalog.values()) > FOOTPRINT_MAX_RUNS
            or stubs > FOOTPRINT_MAX_RUNS
        ):
            return None
        stamps = [fact["event_ns"] for fact in facts]
        if base["last_stamp"] is not None:
            stamps.append(base["last_stamp"])
        return json.dumps(
            {
                "v": 1,
                "events": base["events"] + len(facts),
                "last_stamp": max(stamps),
                "fold": fold,
                "site": site,
                "since": self._websites_since,
                "rows": [[table, list(key), value] for table, key, value in rows],
                "ties": ties,
                "catalog": catalog,
                "labelled": labelled,
                "named": named,
                "profile": groups["profile"],
                "person": groups["person"],
            },
            separators=(",", ":"),
        )

    def _counted_rows_consistent(self, footprint, shadows):
        """True when the closed form equals taking the facts out and adding them back.

        Each summary row must have the fields the full path reads and still hold
        at least the session's records. A row shared with other sessions must
        keep every flag count the session adds, and an application row must not
        be older than the session's newest fact in it. Each device profile must
        already be at least as new as the session's labels. Rows are read as this
        batch sees them; nothing is written.
        """
        for table, key, shadow in shadows:
            row = self._row(table, key)
            if table == "quality":
                if not isinstance(row, list) or len(row) != 3 or row[0] < shadow[0]:
                    return False
                continue
            if (
                not isinstance(row, dict)
                or any(column not in row for column in ROW_KEYS[table])
                or (table == "daily" and not isinstance(row["flag_counts"], dict))
                or row["records"] < shadow["records"]
            ):
                return False
            if row["records"] == shadow["records"]:
                continue
            if table == "daily" and any(
                row["flag_counts"].get(flag, 0) < count
                for flag, count in shadow["flag_counts"].items()
            ):
                return False
            if table == "app_daily" and row["event_ns"] < shadow["event_ns"]:
                return False
        for group, field in (("profile", "event_ns"), ("person", "person_ns")):
            for device, (stamp, _) in footprint[group].items():
                if (self._row("device_profile", (device,)) or {}).get(field, -1) < stamp:
                    return False
        return True

    def _replay_counted(self, footprint, shadows):
        """Apply what taking the session's counted facts out and back in does.

        Taking a row's `k` facts out and adding them back in event order leaves
        its counts and bytes as they are. A row holding only those facts is
        deleted and built again, which is exactly the shadow row. Otherwise the
        earliest times take the minimum, a flag count reaching zero moves to the
        end, the newest facts' identifiers are copied again, and an application
        row takes the risk of its newest facts. The label side effects are the
        ones a fact at the latest stamp, or the earliest, can still cause.
        """
        for table, key, shadow in shadows:
            row = self._row(table, key)
            if table == "quality":
                value = (
                    shadow
                    if row[0] == shadow[0]
                    else [row[0], min(row[1], shadow[1]), max(row[2], shadow[2])]
                )
                # Written even when unchanged, as the full path does: a REPLACE gives
                # the row a new rowid, and so its place in an unordered scan.
                self._put(table, key, value)
                continue
            if row["records"] == shadow["records"]:
                value = shadow
            else:
                value = json.loads(json.dumps(row))
                if table == "daily":
                    counts = {
                        flag: count - shadow["flag_counts"].get(flag, 0)
                        for flag, count in row["flag_counts"].items()
                    }
                    counts = {flag: count for flag, count in counts.items() if count}
                    for flag, count in shadow["flag_counts"].items():
                        counts[flag] = counts.get(flag, 0) + count
                    value["flag_counts"] = counts
                    value["first_event_ns"] = min(
                        row.get("first_event_ns", shadow["first_event_ns"]),
                        shadow["first_event_ns"],
                    )
                    if shadow["event_ns"] >= row["event_ns"]:
                        for column in DAILY_REPRESENTATIVE:
                            value[column] = shadow[column]
                elif table == "app_daily":
                    if "first_event_ns" in value:
                        value["first_event_ns"] = min(
                            value["first_event_ns"], shadow["first_event_ns"]
                        )
                    if shadow["event_ns"] == row["event_ns"]:
                        for column in APP_REPRESENTATIVE:
                            value[column] = shadow[column]
                        tie = footprint["ties"].get(json.dumps(list(key)), [])
                        if tie:
                            value["risk"] = tie[0]
                else:
                    value["first_event_ns"] = min(value["first_event_ns"], shadow["first_event_ns"])
                    value["event_ns"] = max(value["event_ns"], shadow["event_ns"])
            self._put(table, key, value)
        for appid, runs in footprint["catalog"].items():
            for entry in runs:
                self._remember_app(appid, entry)
        if footprint["labelled"] is not None:
            self._remember_first(footprint["labelled"])
        stubs = {}
        for group in ("profile", "person"):
            for _, held in footprint[group].values():
                for index, fact, own in held:
                    stubs[index] = (fact, own)
        for index in sorted(stubs):
            self._remember_profile(*stubs[index])
        if footprint["named"] is not None:
            self._note_people_first(footprint["named"])

    def _derive_tail(self, session, added):
        """Derive only the session's new events from its footprint; False if it cannot.

        False leaves everything as it was, and the caller derives the session
        in full. The footprint is used up either way: a session derived here
        stages an extended one, which becomes current when the batch commits.
        """
        if TAIL_MIN_EVENTS is None or self._staged is None:
            return False
        text = self._footprints.pop(session, None) if self._footprints else None
        if text is None:
            self._count("fallback", "no_footprint")
            return False
        footprint = json.loads(text)
        if session in self._batch["sites_before"]:
            self._count("fallback", "site_link")
            return False
        if not added or min(added) <= footprint["last_stamp"]:
            self._count("fallback", "not_append")
            return False
        if footprint["events"] + len(added) > SESSION_EVENTS_LIMIT:
            self._count("fallback", "limit")
            return False
        site = self._session_site(session) if self._websites_since is not None else None
        if site != footprint["site"] or self._websites_since != footprint["since"]:
            self._count("fallback", "site_link")
            return False
        rows = self.ledger.session_events(
            session, limit=len(added) + 1, after=footprint["last_stamp"]
        )
        if sorted(row["event_ns"] for row in rows) != sorted(added) or not all(
            row.get("network_evidence") for row in rows
        ):
            self._count("fallback", "readback")
            return False
        shadows = [(table, tuple(key), value) for table, key, value in footprint["rows"]]
        if not self._counted_rows_consistent(footprint, shadows):
            self._count("fallback", "precheck")
            return False
        self._replay_counted(footprint, shadows)
        labels = {row["uid"]: row.get("meta") or {} for row in rows}
        fold = {}
        facts = derive_session(rows, self.inventory, self.config, start=footprint["fold"], end=fold)
        for fact in facts:
            self.ledger.insert_fact(fact, session)
            self._rollup(fact, 1)
            self._app_rollup(fact, labels.get(fact["uid"], {}), 1)
            self._site_rollup(fact, site, 1)
            self._person_rollup(fact, labels.get(fact["uid"], {}), 1)
        # A fresh parse: the batch may now hold the shadow rows used above.
        extended = self._footprint(json.loads(text), facts, labels, site, fold)
        if extended is not None:
            self._staged[session] = extended
        self._count("tail")
        return True

    def ingest(self, records, *, checkpoint=None):
        if len(records) > 30000:
            raise ValueError("Batch exceeds bounded ingestion size")
        normalized, rejected = [], []
        for record in records:
            try:
                normalized.append(
                    normalize(record, self.config.get("source_id", "dedicated-listener"))
                )
            except (ValueError, TypeError, KeyError):
                rejected.append(digest([self.config.get("source_id"), record]))
        added = defaultdict(list)  # times of the events this batch adds, per session
        counts = {}
        # New records from the configured FortiGate and VDOM, and from any other.
        scope = {
            "in_scope_records": 0,
            "unscoped_records": 0,
            "last_in_scope_ns": None,
            "last_unscoped": None,
        }
        if self._footprints is None:
            self._footprints = OrderedDict()
        self._staged = {}
        self.last_derive = {
            "tail": 0,
            "full": 0,
            "fallback": {},
            "footprints_built": 0,
            "footprints_held": 0,
            "footprint_bytes": 0,
        }
        try:
            self._ingest(normalized, rejected, checkpoint, scope, added, counts)
        except BaseException:
            # A failed batch rolls back; footprints may describe what it wrote,
            # and a FortiGate offset it recorded is rolled back with it.
            self._footprints.clear()
            self._staged = None
            self._zone_seen = None
            try:
                self._load_zone()
            except Exception:
                pass  # The batch's own failure is the one to report.
            raise
        # Committed: the footprints this batch made describe the stored rows now.
        for session, footprint in self._staged.items():
            self._footprints[session] = footprint
            self._footprints.move_to_end(session)
        held = self._footprints
        size = sum(map(len, held.values()))
        while held and (len(held) > FOOTPRINT_LIMIT or size > FOOTPRINT_BYTES):
            size -= len(held.popitem(last=False)[1])
        self._staged = None
        self.last_derive["footprints_held"] = len(held)
        self.last_derive["footprint_bytes"] = size
        # Committed: application names written by this batch need no rewrite.
        if getattr(self, "_catalog_pending", None):
            self._catalog_seen.update(self._catalog_pending)
            self._catalog_pending = {}
        return {
            "new_events": counts["inserted"],
            "new_replay_candidates": counts["repeated"],
            "rejected_input_records": len(rejected),
            "affected_sessions": counts["affected"] + counts["singletons"],
            **scope,
        }

    def _ingest(self, normalized, rejected, checkpoint, scope, added, counts):
        """One batch's transaction; `scope` and `counts` receive its results."""
        affected, inserted, repeated, singletons = set(), 0, 0, 0
        with self.db, self.ledger.write_unit(), self._rollup_batch():
            self._follow_fortigate_clock(normalized)
            zone = self.state("zone_timeline")
            if zone != self._zone_seen:
                # Facts' days follow the zone; footprints made before the change do not.
                self._footprints.clear()
                self._zone_seen = zone
            maximum = self.delivery_max()
            self._websites_since = (
                self.state("websites_since_ns") if self.websites_enabled else None
            )
            for uid in rejected:
                new = self.ledger.insert_delivery(uid, "invalid", checkpoint or 0)
                if new:
                    maximum = (
                        max(maximum, checkpoint or 0) if maximum is not None else checkpoint or 0
                    )
                    self.set_state("parser_rejections", self.state("parser_rejections", 0) + 1)
            for event in normalized:
                site = event.pop("site", None)
                new_delivery = self.ledger.insert_delivery(
                    event["delivery_uid"], event["uid"], event["record_ns"]
                )
                if new_delivery:
                    maximum = (
                        max(maximum, event["record_ns"])
                        if maximum is not None
                        else event["record_ns"]
                    )
                    note_scope(scope, event, self.config)
                if event["event_ns"] < self.state("ledger_floor_ns", 0):
                    if new_delivery:
                        self.set_state("late_rejections", self.state("late_rejections", 0) + 1)
                    continue
                if (
                    site
                    and self._websites_since is not None
                    and self._link_site(site[0], site[1], event["event_ns"])
                ):
                    # Counted bytes the session already has move to this site.
                    affected.add(site[1])
                if self.ledger.supports_skipped and unsupported(event["fields"]):
                    # Normalization gives each unsupported record its own session,
                    # so its only effect is one source-wide classification count.
                    new_event = self.ledger.insert_skipped(
                        event["uid"], event["event_ns"], "UNSUPPORTED_RECORD"
                    )
                    inserted += new_event
                    repeated += bool(new_delivery and not new_event)
                    if new_event:
                        singletons += 1
                        day = (
                            datetime.fromtimestamp(event["event_ns"] // NS, self.zone())
                            .date()
                            .isoformat()
                        )
                        self._rollup(
                            {
                                "day": day,
                                "classification": "UNSUPPORTED_RECORD",
                                "event_ns": event["event_ns"],
                            },
                            1,
                        )
                    continue
                cls, vlan = direction(event["fields"], self.inventory, self.config)
                evidence_flags = []
                collected = self.inventory.get("mapping_verified_since") or self.inventory.get(
                    "collected_at"
                )
                if collected and event["event_ns"] < timestamp_ns(collected):
                    evidence_flags.append("historical_vlan_mapping_not_verified")
                    vlan = {
                        **vlan,
                        "status": "UNKNOWN",
                        "vlan_id": None,
                        "key": "unknown:" + vlan["interface"],
                    }
                    # A current inventory cannot establish historical direction.
                    # Contemporaneous roles in the record may still establish it.
                    cls, _ = direction(
                        event["fields"],
                        {"interfaces": []},
                        {**self.config, "confirmed_wan_interfaces": []},
                    )
                    if cls == "UNRESOLVED_DIRECTION":
                        evidence_flags.append("historical_direction_not_verified")
                event["network_evidence"] = {
                    "classification": cls,
                    "vlan": vlan,
                    "flags": evidence_flags,
                }
                new_event = self.ledger.insert_event(event)
                inserted += new_event
                repeated += bool(new_delivery and not new_event)
                if new_event:
                    affected.add(event["session"])
                    added[event["session"]].append(event["event_ns"])
            # A session to derive was added by a write of this batch, so the batch
            # holds the write lock: no other connection can commit until it ends.
            self._check_footprints()
            # Sorted: a set's order varies between processes, and the first fact of a
            # daily row supplies its representative identifiers.
            for session in sorted(affected):
                new = added.get(session, ())
                if not self._derive_tail(session, new):
                    self._derive_again(session, new)
            self._flush_rollups()
            self.set_state("replay_candidates", self.state("replay_candidates", 0) + repeated)
            self.set_state("delivery_max_ns", maximum)
            if checkpoint is not None:
                self.set_state("checkpoint_ns", checkpoint)
        counts.update(
            inserted=inserted, repeated=repeated, affected=len(affected), singletons=singletons
        )

    def prune(self, now, ledger_days=3, summary_days=400):
        """Remove what is older than the retention at `now`, in as many steps as it takes.

        A pass left unfinished, by a restart or by the service between its
        steps, completes first. The database is then as one prune of
        everything in a single transaction would leave it.
        """
        while self.state("prune_pass") is not None:
            self.prune_step(now, ledger_days, summary_days)
        while not self.prune_step(now, ledger_days, summary_days):
            pass

    def prune_step(self, now, ledger_days=3, summary_days=400, *, rows=None, seconds=None):
        """Run one step of a prune pass in its own transaction; True when no pass is left.

        A pass removes what left the retention at the `now` it started with:
        ledger records older than its floor, `now` minus `ledger_days`, and
        summary rows older than `summary_days`. Its first step raises
        ledger_floor_ns to the floor, so from then on reports refuse ranges
        before it and late records before it are not ingested, as after a whole
        prune. Each step deletes about `rows` rows (PRUNE_STEP_ROWS), or what
        it can in `seconds`, and stores where it stopped with them, so a pass
        an interrupted process left continues where it stopped. While a pass is
        under way, a call continues it whatever its arguments.
        """
        if not 1 <= ledger_days <= 365 or not ledger_days <= summary_days <= 3650:
            raise ValueError(
                "Ledger retention must cover at least one day; summary retention must cover the ledger"
            )
        limit = PRUNE_STEP_ROWS if rows is None else rows
        if limit < 1 or (seconds is not None and seconds <= 0):
            raise ValueError("A prune step must be allowed some work")
        budget = _PruneBudget(limit, seconds)
        try:
            with self.db, self.ledger.write_unit():
                work = self.state("prune_pass")
                if work is None:
                    work = self._start_prune(now, ledger_days, summary_days)
                if self.ledger.prune_in_steps:
                    finished = self._prune_phases(work, budget)
                else:
                    self._prune_at_once(work, budget)
                    finished = True
                work["steps"] += 1
                work["rows"] += budget.used
                if not finished:
                    self.set_state("prune_pass", work)
                    return False
                self.db.execute("DELETE FROM state WHERE key='prune_pass'")
        except BaseException:
            # Rolled back: the sessions it anchored are not pruned after all.
            self._prune_anchored = None
            raise
        self._prune_anchored = None
        self.last_prune = {key: work[key] for key in ("floor", "steps", "rows")}
        return True

    def _start_prune(self, now, ledger_days, summary_days):
        """A new prune pass, after raising the ledger floor to where it prunes."""
        stamp = timestamp_ns(now)
        floor = stamp - ledger_days * 86400 * NS
        start = self.state("ledger_floor_ns", 0) or 0
        zone = self.zone()

        def day(ns):
            return datetime.fromtimestamp(ns // NS, zone).date().isoformat()

        self.set_state("ledger_floor_ns", max(floor, start))
        return {
            "floor": floor,
            # Where earlier passes stopped: every record before it is an anchor
            # one of them kept, since records before the floor are not ingested.
            "start": start,
            "summary_cutoff": day(stamp - summary_days * 86400 * NS),
            "site_cutoff": day(stamp - min(SITE_DAYS, summary_days) * 86400 * NS),
            "phase": PRUNE_PHASES[0],
            "after": [start, 0],
            "steps": 0,
            "rows": 0,
        }

    def _prune_phases(self, work, budget):
        """Continue the pass from its phase until the budget is spent; True when done.

        Sessions come first: links and anchors are judged by the records
        sessions keep. Each phase stores its position in `work["after"]`.
        """
        steps = {
            "sessions": self._prune_sessions,
            "links": self._prune_links,
            "anchors": self._prune_anchors,
            "deliveries": self._prune_deliveries,
            "skipped": self._prune_skipped,
            "summary": self._prune_summary,
        }
        while True:
            phase = work["phase"]
            if budget.spent():
                return False
            if not steps[phase](work, budget):
                return False
            if phase == "summary":
                return True
            work["phase"] = PRUNE_PHASES[PRUNE_PHASES.index(phase) + 1]
            work["after"] = [work["start"], 0] if work["phase"] == "links" else [-(2**63), 0]

    def _prune_session(self, session, floor, unlink=True):
        """Prune one session's records before `floor`.

        The last of them stays as a baseline anchor while the session is open,
        and no fact of a record before the floor remains. A session left without
        records loses its website link, unless `unlink` is false because the
        caller deletes such links afterwards. The session's footprint is dropped
        when anything changed. Returns the rows deleted plus one, and whether
        the session kept an anchor.
        """
        same_stamp = self.ledger.latest_session_events_before(session, floor)
        if not same_stamp:
            return 1, False
        uid, event = max(same_stamp, key=lambda row: event_order(row[1]))
        # Keep one baseline for an open session, without contributing its
        # bytes to a retained daily summary a second time.
        keep = event["fields"].get("logid") == "0000000020"
        deleted = self.ledger.delete_events_before(session, floor, uid if keep else "")
        changed = deleted > 0
        if keep:
            if not event.get("anchor"):
                fact = self.ledger.event_fact(uid)
                event.update(
                    anchor=True,
                    generation_seed=fact["generation_seed"]
                    if fact
                    else event.get("generation_seed", event["uid"]),
                )
                self.ledger.update_event(event)
                changed = True
            # Deriving the session in full again gives its anchor a fact.
            changed = self.ledger.delete_session_facts_before(session, floor) > 0 or changed
        elif unlink and not self.ledger.has_session_events(session):
            # A link stays as long as its session keeps any record. A link
            # dropped earlier let a later record link the session again and
            # count its bytes twice. The session is the table's key: one row,
            # deleted without the session-key function.
            self.db.execute(
                "DELETE FROM session_site WHERE session=? AND event_ns<?", (session, floor)
            )
        if changed and self._footprints:
            # Its next batch derives it in full again. Safe on rollback too.
            self._footprints.pop(session, None)
        return deleted + 1, keep

    def _prune_sessions(self, work, budget):
        """Prune each session with a record in [start, floor), in the order of the first.

        A session is pruned whole the first time the scan meets it. The scan
        meets the anchor it kept again later; by then a batch between steps
        may have derived the session in full again, which gives the anchor a
        fact. That fact is left for the next pass, as a batch after a whole
        prune leaves it, so the session's footprint is not dropped twice.
        """
        floor, seen = work["floor"], set()
        mark = (work["start"], floor)
        if self._prune_anchored is None or self._prune_anchored[0] != mark:
            # In memory: after a restart the anchor is pruned once more, unchanged
            # but for such a fact, while every footprint is gone anyway.
            self._prune_anchored = (mark, set())
        anchored = self._prune_anchored[1]
        while not budget.spent():
            page = self.ledger.events_to_prune(work["after"], floor, PRUNE_PAGE)
            if not page:
                return True
            for stamp, ident, session in page:
                if session not in seen and session not in anchored:
                    seen.add(session)
                    rows, kept = self._prune_session(session, floor)
                    budget.use(rows)
                    if kept:
                        anchored.add(session)
                work["after"] = [stamp, ident]
                if budget.spent():
                    return False
        return False

    def _prune_links(self, work, budget):
        """Delete the links in [start, floor) whose session keeps no record.

        A session the pass emptied lost its link with its records; older links
        of sessions without records went in earlier passes. These are the rest,
        such as the link of an unsupported record, which keeps no event.
        """
        stale = "NOT " + self.ledger.has_events_sql("session_site.session")
        while not budget.spent():
            low, after = work["after"]
            page = self.db.execute(
                "SELECT event_ns,rowid," + stale + " FROM session_site"
                " WHERE event_ns>=? AND event_ns<? AND (event_ns>? OR rowid>?)"
                " ORDER BY event_ns,rowid LIMIT ?",
                (low, work["floor"], low, after, SITE_LINK_PAGE),
            ).fetchall()
            if not page:
                return True
            gone = [row[1] for row in page if row[2]]
            if gone:
                self.db.execute(
                    "DELETE FROM session_site WHERE rowid IN (" + ",".join("?" * len(gone)) + ")",
                    gone,
                )
            work["after"] = [page[-1][0], page[-1][1]]
            budget.use(len(page))
        return False

    def _prune_anchors(self, work, budget):
        """Delete the facts of the anchors earlier passes kept.

        Deriving a session in full gives its anchor a fact, which pruning
        removes. The session's footprint goes too: the full path would insert
        that fact again. Anchors this pass kept lost their facts with the
        session's other records.
        """
        end = min(work["start"], work["floor"])
        while not budget.spent():
            page = self.ledger.prune_anchor_facts(work["after"], end, PRUNE_PAGE)
            if not page:
                return True
            for _, _, session in page:
                if session is not None and self._footprints:
                    self._footprints.pop(session, None)
            work["after"] = [page[-1][0], page[-1][1]]
            budget.use(len(page))
        return False

    def _prune_deliveries(self, work, budget):
        while not budget.spent():
            count = self.ledger.delete_deliveries_page(work["floor"], PRUNE_PAGE)
            budget.use(count)
            if count < PRUNE_PAGE:
                return True
        return False

    def _prune_skipped(self, work, budget):
        if not self.ledger.supports_skipped:
            return True
        while not budget.spent():
            count = self.ledger.delete_skipped_page(work["floor"], PRUNE_PAGE)
            budget.use(count)
            if count < PRUNE_PAGE:
                return True
        return False

    def _prune_summary(self, work, budget):
        """Summary rows past their retention, then the state that marks it: the last phase.

        Rows go a page at a time, table by table (SUMMARY_TABLES, the table's
        index in `work["after"][1]`): lowering the summary retention can expire
        months of rows at once, and a website day is large on a busy site.
        """
        floor, cutoff = work["floor"], work["summary_cutoff"]
        index = work["after"][1]
        while index < len(SUMMARY_TABLES):
            table = SUMMARY_TABLES[index]
            # Website rows are kept for at most SITE_DAYS.
            day = work["site_cutoff"] if table == "site_daily" else cutoff
            while True:
                if budget.spent():
                    work["after"] = [work["after"][0], index]
                    return False
                count = self.db.execute(
                    "DELETE FROM " + table + " WHERE rowid IN"
                    " (SELECT rowid FROM " + table + " WHERE day<? LIMIT ?)",
                    (day, PRUNE_PAGE),
                ).rowcount
                budget.use(count)
                if count < PRUNE_PAGE:
                    break
            index += 1
        maximum = self.delivery_max()
        if maximum is not None and maximum < floor:
            self.set_state("delivery_max_ns", None)
        self.set_state("ledger_floor_ns", max(floor, self.state("ledger_floor_ns", 0)))
        self.set_state("summary_floor_day", cutoff)
        return True

    def _prune_at_once(self, work, budget):
        """The whole pass in one step, for a ledger without the indexes steps use."""
        floor = work["floor"]
        for session in self.ledger.sessions_before(floor):
            # Every session with a record before the floor, as before steps.
            if self._footprints:
                self._footprints.pop(session, None)
            # _prune_site_links below deletes the links of emptied sessions.
            budget.use(self._prune_session(session, floor, unlink=False)[0])
        self.ledger.delete_facts_before(floor)
        self.ledger.delete_deliveries_before(floor)
        if self.ledger.supports_skipped:
            self.ledger.delete_skipped_before(floor)
        self._prune_site_links(floor)
        work["after"] = [0, 0]
        summary = _PruneBudget(float("inf"), None)
        self._prune_summary(work, summary)
        budget.use(summary.used)

    def _prune_site_links(self, floor):
        """Delete the session links older than `floor` whose session keeps no record.

        A single DELETE that tests every old link calls the compact ledger's
        session-key function, and a statement that calls a function can fail
        halfway. SQLite therefore keeps a statement journal of every page that
        DELETE changes, in its temporary directory: a 16 MiB tmpfs in the
        container. A day of links on a busy site outgrew it, the whole prune
        rolled back, and every retry failed the same way. The links are read in
        pages instead, and the stale ones are deleted by row id, so each DELETE
        calls no function and changes at most SITE_LINK_PAGE rows.
        """
        stale = "NOT " + self.ledger.has_events_sql("session_site.session")
        after = (-1, -1)
        while True:
            page = self.db.execute(
                "SELECT event_ns,rowid," + stale + " FROM session_site"
                " WHERE event_ns<? AND (event_ns,rowid)>(?,?) ORDER BY event_ns,rowid LIMIT ?",
                (floor, *after, SITE_LINK_PAGE),
            ).fetchall()
            if not page:
                return
            gone = [row[1] for row in page if row[2]]
            if gone:
                self.db.execute(
                    "DELETE FROM session_site WHERE rowid IN (" + ",".join("?" * len(gone)) + ")",
                    gone,
                )
            after = page[-1][:2]
