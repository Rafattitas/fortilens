# Changelog

## Unreleased

### Fixed

- Accounting no longer skips a batch now and then with
  `accounting_storage_unavailable`. The accounting worker made two small reads
  without the engine lock while the alert check, once a minute, used the same
  database connection. The two could fail with SQLITE_MISUSE, which delayed
  that batch by one poll interval, or silently get each other's value. Every use
  of that connection now takes the lock.
- The log says which part of a failed poll, prune or late sweep failed and
  names the SQLite result, for example
  `phase=poll detail=SQLITE_BUSY/OperationalError`. The error message itself is
  still never logged.
- The report gateway's own sign-in, the one `--enable-portal` offers, counts
  only rejected attempts toward its limit of 10 a minute per address, as the
  management console's does.

### Documentation and online demo

- The README lists People and each line's usage among the questions FortiLens
  answers. The roadmap marks alerts, scheduled reports, usage per line, website
  usage and usage by person as shipped.
- Every screenshot is taken again from the current interface, with a new one of
  People.
- The online demo says what the open page answers, with a link to its section in
  the console guide.
- Each period on the demo's usage pages has its own dates and totals. People and
  Websites showed a week under "Today", and the totals never changed.

## v0.7.4 — 2026-12-07 — Usage by person, and accounting that keeps up on a busy site

### Upgrade

- v0.7.3 was not published as a release of its own, so an upgrade from v0.7.2
  also brings its changes: read its upgrade notes below as well.
- No dashboard migration. The accounting database gains a
  `person_daily` table on first start; nothing existing is rewritten. Upgrade
  in place with `install.sh --upgrade`; it restarts the management service and
  rebuilds the accounting service and the console gateway. Collection (Alloy,
  Loki, Prometheus) and Grafana keep running.
- Names appear only for records counted after the upgrade, including logs that
  were still waiting to be counted, and only when the FortiGate learns sign-ins
  (FSSO, for example Active Directory polling). A FortiGate that sends no
  names shows an empty People page with a note.
- The accounting service's memory limit is 512 MiB. An installation still at the
  earlier 192 MiB gets it at the next Apply in the console, which recreates only
  the accounting service for it; a limit you set yourself is kept.
- A configuration plan prepared before the upgrade is refused at Apply: prepare
  it again.
- Enter the mail password again in Settings → Alerts & Reports, then apply, if
  an earlier release applied a change of mail server while no mail login was
  set, or undid an Apply that changed Alerts & Reports or turned accounting
  on, with Restore Previous Configuration or after that Apply failed. Until
  then the stored password counts as entered for the mail server applied now.

### Usage by person

- New **People** page under Recorded usage: usage per person for a period,
  largest first, with each person's devices, last seen time and the share of
  recorded usage that names a person. Select a person to list their devices.
- The person comes from the `user` field of FortiGate traffic logs, or
  `unauthuser` when the FortiGate learned the sign-in passively. Names are
  compared without regard to case. The name is a label of the record: it never
  changes device identities or byte arithmetic, and person totals are the named
  part of device totals.
- Devices, Live usage, Applications and Websites show the last person signed in
  beside each device known by its MAC address; device details show when.
- New `/api/people`; device `profile` gains `person` and `person_ns`.
- Guide: [usage by person](docs/operations/PEOPLE.md).

### Fixed

- **Accounting lag from long-lived connections.** Each batch derived every
  affected session again from its first record. Connections that stay open for
  a day and log every few minutes made that work grow with their age, so on a
  busy site processing fell an hour or more behind during working hours. Such
  a session's new records are now derived alone, from a footprint kept in
  memory, with the same facts, summary rows and totals; see
  [long-lived sessions](docs/architecture/ACCOUNTING_ENGINE.md#long-lived-sessions).
  In a benchmark with sessions of 900 records, a batch took 26 s before and
  under 1 s now ([measurements](docs/operations/CAPACITY.md#long-lived-sessions)).
  The first batches after a restart still derive in full.
- **Accounting stalls during the hourly cleanup.** The cleanup of old ledger
  records ran in one transaction, and no new batch was stored until it ended:
  about 3 minutes for an hour of old records on a busy test site, and 14 to
  22 minutes while the service caught up on a backlog. It now runs in steps of
  about 20,000 rows or 10 seconds with a batch after each, continues after a
  restart, and leaves the database as before; see
  [pruning](docs/architecture/ACCOUNTING_ENGINE.md#pruning). A legacy-format
  accounting database still prunes in one transaction. On the same site an
  hour's cleanup now spends about 30 seconds pruning in the evening and about
  1.5 minutes (85 to 103 seconds) in the busy hours of a working day, and the
  hourly peak of the lag stays under a minute
  ([measurements](docs/operations/CAPACITY.md#hourly-pruning)). New metrics
  show a cleanup under way and how long the last one spent pruning.
- **FortiGate offset after a failed batch.** A batch that recorded a new
  FortiGate UTC offset and then failed rolled the stored offset back but kept
  using the new one, so later records without an offset field could be counted
  on the wrong day. The stored offset is now read again after a failed batch.
- **Accounting memory.** On a busy site the ledger pages the writer looks up no
  longer fit in 192 MiB, so it read them from disk again and again and spent
  about a quarter of its time waiting. The limit is now 512 MiB; see
  [accounting memory](docs/operations/CAPACITY.md#accounting-memory).
- **Hourly cleanup.** When the accounting ledger's cleanup fails, it is tried
  again after 10 minutes. It was tried again before every batch, and on a busy
  site each attempt ran for minutes before it rolled back, so new records were
  read further and further behind.
- **Usage per line** on the Internet links page loads in the console and the
  report gateway. Both refused its route, so it worked only in the demo. A test
  now checks every route the report page calls.
- **FortiGate unreachable** is raised only when nothing arrives from the
  FortiGate. One failed exporter probe, for example an endpoint the API token
  may not read, raised the critical alert while everything else was collected.
- **Line down**, disagreeing health checks and the provider report count a line
  as down only when a health check reports it down and none reports it up. A
  line that is not a member of a check, or a member turned off in SD-WAN, is no
  longer an outage; in the provider report those intervals are unobserved, as
  is the rest of an interval in which a member was turned off or on.
- Telegram's "too many requests" and temporary mail-server replies (4xx) are
  sent again with the retry delays instead of being marked failed, as is a
  message every recipient refused when one refusal was temporary. A mail
  server that refuses only some recipients is recorded as such, and a
  scheduled report is not sent again to the recipients who received it.
- A scheduled report whose usage or applications read was only busy is retried
  later in its window instead of being sent with "Recorded usage is
  unavailable" or without its applications.
- **Applications** stops a long raw-record scan in time with "This range needs
  more raw records than can be read in time", as the device report does,
  instead of holding every other report meanwhile. **People** and **Websites**
  stop the coverage scan of their first day in time and show the share as
  unknown.
- **Live usage** waits at most 20 seconds behind another read and then shows the
  last result if it is at most a minute old, counting the wait, and the
  heavy-device alert never uses an older one; a failed FortiGate read is not
  repeated for 5 seconds, and the page no longer starts a new read every 10
  seconds while one is still waiting.
- The Internet links history reads only the WAN lines, the VDOM and the
  configured health check from Prometheus, and the interface counters over the
  last minutes only. Over 7 days the whole reply could exhaust the accounting
  service's memory on a FortiGate with many interfaces.
- Device details look each kept day up by the device instead of reading every
  daily row of every device.
- **Restore Previous Configuration** starts the services of the configuration
  that ran before the Apply. It started those of the draft it undid, so a
  collector the draft turned off, such as accounting, stayed stopped while the
  job said the previous configuration was restored.
- After a failed Apply or a rollback, Settings show the draft as saved but not
  applied, and the configuration that runs as applied. Before, the draft was
  marked applied, and Check the draft asked to save the form again.
- Test Connection, interface discovery and test messages send a saved FortiGate
  API token or mail password only to the server it was entered for, and Check
  the draft refuses a plan that would send it elsewhere; v0.7.2 checked this
  only when saving. After a rollback a draft could name another server than the
  restored secret's, and these sent the secret there or prepared an Apply that
  did. After rolling back a first install, whose files are kept, its secrets
  still work for the servers they were entered for, also when a later Apply
  is rolled back to those files. A rollback keeps an alert secrets file the
  undone Apply created; a mail password in it that was entered for another
  mail server than the restored one must be entered again before it is sent,
  unless a later rollback restores the server it was entered for. When a draft
  without a mail login is applied, a mail password entered for another mail
  server is not kept: a typed one is discarded and a stored one removed, so a
  login added later does not send it to the new server. A rollback restores a
  removed password with its server. A mail password written by an Apply that
  has not finished, such as one interrupted after writing its files, counts as
  entered for that Apply's mail server, not the applied one. A configuration
  plan prepared before upgrading to this release is refused at Apply: prepare
  it again. After a downgrade, once the earlier release has applied or rolled
  back a configuration, the mail password must be entered again after upgrading
  back. Rolling back an earlier release's Apply that created the alert secrets
  file keeps the file, and its mail password must be entered again. Until
  it is entered again, a stored mail password keeps the binding the earlier
  release gave it: the applied mail server, and after rolling back an earlier
  release's Apply, the server applied before it. Enter it again after upgrading
  if an earlier release applied a mail server change without a mail login, or
  rolled back an Apply that created the file. Not changed: rolling back to a
  plan older than the latest can still leave a later plan's mail password for
  the accounting service to send to the restored mail server.
- An Apply rewrites the accounting service's copy of the FortiGate API token
  when it differs from the exporter's, so both read the FortiGate with the
  same token; a matching copy is left alone and restarts nothing.
- An Apply or rollback whose answer did not arrive shows **Deployment status
  unavailable** with **Refresh deployment status**. Before, Save, Test
  Connection, Discover and Apply stayed disabled until the page was reloaded.
  Applying while another Apply or rollback runs now follows that one.
- **Save draft** with a field to correct in another section opens that section
  and points at the field. It did nothing, for example on first setup with the
  FortiGate address still empty. A save the server refuses names the sections
  of the fields to review.
- The management console's sign-in counts only rejected attempts toward its
  limit of 10 a minute per address. Successful ones counted too, so behind a
  local proxy, where every browser has the same address, signing in often
  could lock everyone out for a minute. Checking a password no longer holds up
  every signed-in request. The report gateway's own sign-in, the one
  `--enable-portal` offers, still counts every attempt.
- One session with more than 10,000 retained records, such as a camera or VPN
  connection logged every 2 minutes with ledger retention raised to 30 days,
  stopped all usage accounting: every batch was refused and read again. Such a
  session now keeps its older records as counted and derives only its newest
  10,000 again. Its records are flagged and the processing details count it.
- The offline copy to compact storage (`accounting_migrate.py`) copies and
  verifies the application, website and device-profile tables too. It left them
  out while still reporting the copy as verified, so after switching to the
  copy past Applications were empty and Websites coverage showed 0. A table it
  does not know now stops the copy. `--slim` verifies these tables as well.
- With a fixed accounting timezone whose clock change skips midnight, such as
  Africa/Cairo, the spring-forward day starts at 01:00 and counts as a whole
  day. It was treated as part of a day, so "Last 7 days" covering it failed with
  "Partial-day detail expired" and Websites refused periods starting on it.
- **Websites** keeps a session's link to its site while any record of the
  session is kept. The link expired with the record that named the site, so a
  later Application Control or Web Filter record for the same session counted
  its bytes for the site a second time, and later traffic of the session was
  not counted for the site. Expired links are removed a page at a time:
  removing them in one statement needed more temporary space than the
  container has, so the hourly cleanup failed.
- `install.sh --upgrade` keeps the accounting and syslog images of a stack
  adopted from the command line, which names them `:local`, and a failed
  upgrade or `--rollback-upgrade` returns to them. No copy was kept, so a
  rollback ran the new image beside the previous code and still reported
  success. The upgrade refuses to start when it cannot find an image to keep.
- The restore after a failed upgrade, and `--rollback-upgrade`, recreate only
  the services the upgrade rebuilt. A failure before the rebuild, such as pip
  unable to reach PyPI, no longer restarts the accounting service, the portal
  and the receiver. A service that was unhealthy before the upgrade, such as
  the receiver while Alloy is down, no longer fails the restore, and a restore
  step that fails no longer leaves the management console stopped. An
  interruption while the management environment was being replaced left none
  to start; the previous one is now put back.
- `install.sh` with an HTTPS certificate chain that does not include its root,
  such as the `fullchain.pem` of a public CA, passes its readiness check. On
  Python before 3.13 (Ubuntu 24.04 has 3.12) the check verified only a
  self-signed certificate, so the installation was never recorded as finished
  and an upgrade and its restore both failed.
- `install.sh --install-dependencies` installs Ubuntu's Docker packages only
  when Docker or Docker Compose is missing, and never lets apt remove a
  package. On a server with Docker's own `docker-ce`, apt could remove it to
  install `docker.io`, stopping every container. Without `python3-venv` the
  installer now stops first and names the package, instead of failing later
  with "Required host operation failed: python3".
- Health and `setup.py doctor` warn (`accounting_scope`) when, for an hour,
  logs come only from another FortiGate serial number or VDOM, and name it.
  After a FortiGate replacement or an HA failover to a unit with another
  serial, nothing was counted while every accounting check passed.
  `accounting_poll` names the engine's last error and fails when processing
  stopped at the accounting database limit; that showed only as "catching up".
- The online demo opens the **Firewall dashboard** when a link to it is
  opened or the page is reloaded on it. It reloaded endlessly. The console
  now reloads at most once to load a view opened directly; if the page that
  comes back still has no frame for the view, it loads the view itself.
- **Applications**, **Websites** and **People** read their own data when the
  period, the VLAN or Refresh changes. They first waited for a full device
  report, a year-long scan for "This year", and when that report failed the
  previous period's rows stayed. Rows are now dimmed while the new reply
  loads and cleared when it fails, and the VLAN filter lists the FortiGate's
  VLANs when one of these pages is opened directly.
- **Live usage** shows "Not measured" for a line whose interface counters gave
  no rate, for example after a counter reset. Its tile read "0 bps" while the
  link list said "Measuring". The all-lines figures, which add only the
  measured lines, now say so, for example "1 of 2 lines measured".
- Signing out of the reports stops Live usage and clears Applications,
  Websites, People, Live usage and the line usage on Internet links, with the
  chosen person, website or category, and every search box. Live usage kept
  asking every 10 seconds without a sign-in, those pages kept their names and
  usage, and a request still on its way could end the next sign-in.
- Keyboard focus stays on the same row, tile or button when Live usage
  refreshes and when a person, website, category or line is chosen. Focus
  dropped to the top of the page every 10 seconds, so keyboard and
  screen-reader users lost their place. Closing device details returns to the
  row even when Live usage redrew it meanwhile.
- While another person or website loads, a redraw of People or Websites, such
  as typing in the search box, keeps naming the one whose devices are shown.
  It put the new name over the previous one's devices. Clear is offered
  whenever a person or website is shown, and the demo's Websites page opens
  on the overview, as an installation does. In Recent 5 minutes, which keeps
  no person or website totals, the title names the chosen one and Clear
  drops it; it kept the name of the one shown before and Clear changed
  nothing.

### Internal

- The Python 3.11 CI job and the packaged release run fail when a test is
  skipped, as the Python 3.12 job already did. Management test modules skip
  when they cannot be imported, so a management change that fails only on
  Python 3.11 passed both with every management test skipped.
- Tests check that the management helper refuses another local user, a wrong
  key and a wrong path, and that the console proxy of an applied configuration
  refuses traversal and unlisted paths with their exact errors. The earlier
  console test used an unapplied configuration, which is refused anyway.
- Upgrade tests cover a new management version that cannot read the
  configuration after its environment was replaced, one whose console does not
  answer, and a restore whose console does not answer, finished by
  `--rollback-upgrade`. The real installer CI job now upgrades its installation
  to a changed source and rolls it back, checking the services after each.
- Dependabot proposes new digests of the `python:3.12-slim` base image of the
  three Dockerfiles. The repository governance guide records the version of
  each image `compose.json` pins by digest, as far as the repository shows it,
  and how to scan the images by hand; a test checks every digest is listed.
- `integration_management.py --installed`, whose teardown deletes the
  registered project's volumes, also requires a marker file that only the CI
  workflow writes, and refuses a project that already has volumes. It checked
  only `GITHUB_ACTIONS=true` and root, so the CI command copied onto a newly
  installed server could delete its stack's volumes.
- The accounting equivalence and pruning tests skip their seeds in Africa/Cairo
  or Europe/Berlin where Python has no IANA zone data, as on the Windows CI job,
  and then skip their coverage checks. The other seeds still run there.

## v0.7.3 — 2026-11-25 — How much each line carries, who is on it and which SD-WAN rule put them there

Prepared but not published as a release of its own: these changes first ship
in v0.7.4.

### Upgrade

- No configuration, database or dashboard migration. Upgrade in place with
  `install.sh --upgrade`; it restarts the management service and rebuilds the
  accounting service and the console gateway. Collection (Alloy, Loki,
  Prometheus) and Grafana keep running.
- Usage per line reads the interface counters Prometheus already keeps, so it
  covers the past as far back as the metric retention set in Settings.
- The SD-WAN rule of each device needs the FortiGate API token to read firewall
  address objects and address groups. Without that permission the pages say so
  and show everything else.
- How full a line is shows only for lines whose speed is set in Settings →
  Network Interfaces & WAN.

### Who uses each line

- **Live usage** opens with a tile per line: download and upload now, a bar
  for how full each is against the speed set in Settings (amber from 70%,
  red and "Full" from 90%), and its devices and sessions. Selecting a tile
  shows only that line's devices, each rate with a bar for its share of the
  line, and the SD-WAN rule. **All lines** shows each device's total and the
  lines it uses. A chosen line offers the devices that used it in the last 15
  minutes from the logs, which include sessions the FortiGate's live estimates
  can miss (network-processor offload, short bursts). When the listed devices
  explain less than 70% of what a busy line's counter measured, the page says
  so first. Before, the page showed only each device's total, so a full line
  and the devices filling it had to be worked out from the logs.
- **Internet links** has **Usage per line**: what each line carried today,
  yesterday, in the last 7 days, this month or last month, from its own
  counters (all traffic, as the provider counts it), with each line's share and
  a chart per hour or per day. Hours or days the counters were not read show as
  not recorded, never zero. The daily, weekly and monthly reports list the same
  per line. Before, no page said how much each line carried.
- **Internet links** has **Who used each line**: for one line and the last
  15 minutes, hour, 3 hours or 12 hours, the devices whose recorded traffic left
  through it, with bars for each one's share of the line's upload and download,
  and the line's totals and average rate against its speed. Before, this was
  shown only for an incident.
- Both, and the devices of an incident, name the SD-WAN rules that can carry
  each device's traffic, in the order the FortiGate checks them, for example
  "engineering → uplink-b". They are matched on the device's address and
  MAC address against the rules' source objects. A rule limited to some
  destinations, such as Office 365, is listed before the rule that takes the
  rest. A source that cannot be judged from an address, such as an FQDN object,
  is marked "maybe". FortiLens reads the firewall address objects for this,
  read-only and at most every 5 minutes; when the API token cannot read them,
  the pages say so and show the rest.

## v0.7.2 — 2026-11-25 — Loki gets a memory limit, failed alerts are sent again, and one Health page

### Upgrade

- No database migration. Upgrade in place with `install.sh --upgrade`; the
  upgrade itself restarts the management service only.
- The Loki memory limit reaches an existing installation at its next Apply.
  That Apply also recreates Loki, which pauses log intake for a few seconds;
  logs Loki had not yet written are recovered. Until then Loki runs as before.
- The first Apply after the upgrade keeps the five newest reviewed plans and
  deletes older ones, so a rollback to one of those older plans is no longer
  offered.
- Bookmarks to the former Status (`#overview`) and Diagnostics
  (`#diagnostics`) pages open Health.

### Logs

- Loki now has a 2 GiB memory limit, a Go memory target of 1600 MiB below it,
  and replays at most 1 GB of unflushed logs after a restart instead of 4 GB.
  Before, Loki had no limit: one very heavy query, such as many days of raw
  lines or every line split into its own series, could take the memory that
  Grafana, Prometheus and the accounting service need, and the kernel then
  stopped Loki after collection had already stalled for minutes. Such a query
  still fails, but it can now only stop Loki, which restarts within seconds and
  recovers the logs it had not yet written. Normal use measured about 380 MiB.
  Apply adds the limit, the target and the replay ceiling to an existing
  installation when it has none of its own, and recreates only Loki for it.
  See [Capacity](docs/operations/CAPACITY.md#loki-memory).

### Firewall dashboard

- A line added or removed in Settings now reaches the Grafana dashboard. Apply
  updates only what Settings own in the saved dashboard: the FortiGate, VDOM,
  SLA and Internet line selectors and a title FortiLens wrote. A selection that
  is still offered, a title changed in Grafana, the time settings and every
  panel, row and other selector stay as they are. Before, the line list was
  fixed at installation. The dashboard as it was is saved first to a private
  `grafana/dashboard.before-update-*.json`.

### Alerts and reports

- An alert that could not reach Telegram or the mail server is sent again after
  1, 2, 5, 10 and 15 minutes, then every 15 minutes, for up to six hours, marked
  "Sent late" with its original time. Later alerts about the same subject wait
  behind it, so a recovery never arrives before its outage. A refused password
  or recipient is not retried. History shows "not reached yet, trying again",
  "delivered late" or the final failure with the number of tries. Before, a
  "Line down" alert sent over the line that was down was lost.
- A scheduled report says when usage was counted only part of the period
  ("Usage is counted only up to …; these figures are incomplete"), or that it is
  unknown how far usage was counted, instead of showing partial totals as the
  whole period.
- The monthly provider report finds outages shorter than its 5-minute sample
  interval. Each interval now holds the share of the time the line was alive, so
  an outage of 2 minutes or longer is listed with the minutes it was down, and
  "worked" counts partial intervals. Before, one sample per 5 minutes could miss
  an outage between samples, as the guide promised 2 minutes.
- The alert history file is flushed to disk before it replaces the previous one.

### Security

- A saved FortiGate API token or mail password is only sent to the server it
  was entered for. Saving a different FortiGate address or port, or a different
  mail server while a login is set, now asks for the token or password again.
  Before, an administrator session could point the draft at another host and
  use Test or Send test message to send the stored secret there.
- After an Apply, only the five newest reviewed plans are kept. Older plans,
  which each held copies of the configuration and its secrets, are deleted.

### Accounting

- Lines that Loki stores after the poll has passed them (Loki restarted, Alloy
  retried a push) are no longer lost. Every 10 minutes the last half hour is
  compared with Loki in 5-minute windows by count, and a window with more lines
  in Loki is read again. Records already counted are recognised and not counted
  twice.
- A new accounting database returns space freed by retention to the
  filesystem every hour, keeping a 256 MiB or 10% reserve, so the file shrinks
  back after a backlog. An existing database keeps its size until one offline
  compaction with `accounting_migrate.py --slim`, whose copy now has the same
  behaviour.
- FortiOS `eventtime` in milliseconds or microseconds is read in its unit, as
  the doctor already did. Before, it was taken as nanoseconds and placed the
  record in 1970. Seconds and nanoseconds, the FortiOS defaults, are unchanged.

### Setup

- The syslog fields show the FortiGate CLI (`config log syslogd setting`) for
  the chosen protocol, port and format under **Send logs from the FortiGate**.
- The first-run label says "Step 2 of 8" and the setup guide lists the eight
  steps, including Alerts & Reports.
- Review & Apply shows a middle dot instead of "Â·" between values.

### Console navigation

- Status and Diagnostics are one page, **Health**: services, storage and
  configuration readiness at the top, then the read-only checks. Old `#overview`
  and `#diagnostics` links open it, and messages that pointed to Diagnostics now
  name Health, including the ones after Apply, when monitoring is unavailable,
  for a clock difference and for an unchecked FortiOS version.
- **Data quality** moved under Recorded usage, next to the figures it explains.
  The sidebar has 13 entries instead of 14, in three groups.
- The FortiLens logo opens Overview instead of the Firewall dashboard.

## v0.7.1 — 2026-11-23 — Apply restarts only what changed, and alert tests say whether alerts will be sent

### Upgrade

- No configuration, database or dashboard migration. Upgrade in place with
  `install.sh --upgrade`; the upgrade itself restarts the management service
  only.
- A review prepared before the upgrade still recreates every enabled service
  when applied. Prepare it again to apply with the new rule.

### Settings

- Apply now recreates only the services whose inputs changed, instead of every
  enabled service. Before, saving any setting, even the line speeds or an alert
  channel, recreated Grafana, Loki, Prometheus, Alloy, the exporter and the
  accounting service and left a short gap in collection. A service is affected
  when its Compose definition, a file it mounts (such as `site.json` or the
  Prometheus, Loki and Alloy configurations), a secret file or its build
  context changes; a YAML or JSON file rewritten with the same content does not
  count. Services being enabled and enabled services that are not running are
  started too, the console gateway still follows Grafana, and Alloy and the
  native receiver still stop together when both are recreated. Changing the
  accounting CPU limit, for example, restarts only the accounting service, so
  collection in Prometheus, Loki, Alloy and the exporter continues. The
  review's `restarts` list is computed by the same rule, so it names exactly
  what Apply recreates, and the finished job reports it as `restarted`. A first
  installation, a plan prepared before this release and a change that cannot
  be traced to particular services still recreate every enabled service.
  Rollback is unchanged.
- Updating the native receiver's Alloy message limit now changes only the
  number, so an unchanged Alloy configuration is no longer rewritten (and
  restarted) on the first Apply after installation.

### Alerts

- **Send test message** now says whether alerts will use the channel. A test
  is sent even when "Send alerts to Telegram" or "Send critical alerts by
  email" is off, so a delivered test looked like a working setup while no alert
  would be sent. The result now names the switch to turn on, or asks to apply
  the saved draft.
- Send test message, Preview and Send a sample now save the draft without the
  "Review and apply it when ready" notice, which appeared while the test was
  still sending and read as if Apply were required first.
- A failed test or report sample is recorded in the management audit log with
  its fixed reason, like a delivered one. Before, only deliveries were recorded.

## v0.7.0 — 2026-11-21 — alerts and reports, and why the Internet drops or slows down

### Upgrade

- No configuration, database or dashboard migration. Upgrade in place with
  `install.sh --upgrade`. Line speeds are optional, and the site configuration
  is unchanged until they are set.
- Alerts and reports are off after the upgrade and send nothing until a
  channel is set up and applied in Settings → Alerts & Reports. Their state is
  kept in `alerts.json` beside the accounting database.
- The SD-WAN rules are read with the existing FortiGate API token
  (`GET /api/v2/cmdb/system/sdwan`, read-only). When the token cannot read
  them, **Who goes where** says so and the rest of the page works from metrics.

### Alerts

- FortiLens can now send alerts to Telegram, and critical ones by email. Set
  up in Settings → Alerts & Reports, off until applied. Alerts: line down,
  Internet slow on a line, line carries little traffic for its hour, logs
  stopped arriving, FortiGate unreachable, accounting behind, storage nearly
  full, SD-WAN rules changed. Each sends one message when it starts, a
  reminder every 2 hours and one when it ends; missing evidence never opens or
  closes one. Outside working hours only critical alerts are sent.
- **Send test message** checks a channel from the saved draft. The bot token
  and mail password are write-only and reach only the accounting service, as
  `secrets/notify_credentials`.
- One device filling a line (half of its upload or download for 20 minutes)
  is sent right away, naming the device. Line losing packets, line nearly full,
  health checks that disagree and new devices are listed in the daily summary
  only.
- Reports: a daily summary on working days (Telegram), a weekly report and an
  optional monthly report (email). The monthly report adds a provider report per
  line: the share of time it worked, and every outage and degraded period with
  its time, length, loss and delay. **Preview** and **Send a sample now** in
  Settings.
- New page System → Alerts: open alerts and the last 100 messages with their
  delivery. New endpoints `/api/alerts`, `/api/alerts/report` and, in the
  console, `POST /api/notifications/test`, `/preview` and `/report`. See
  [Alerts and reports](docs/operations/ALERTS.md).
- Upgrades add a code file that a newer version introduces to a deployed
  service, instead of failing its image build.
- The online demo shows the Alerts page and the Alerts & Reports settings with
  synthetic data, and its report Preview works. Two new screenshots, and the
  others are retaken with the current interface.

### Settings

- Saved changes that are not applied yet are now visible everywhere in
  Settings: a bar above every section names them and offers **Review and
  apply**, Settings in the sidebar shows their count, and each section that
  holds one is marked. Before, only a line in the status bar said a draft was
  waiting, and Apply was reachable only from the last section.
- **Save Configuration** is now **Save draft** and says the change is not
  active until applied.
- Review & Apply checks a saved draft as soon as it opens. It lists each
  changed setting with its running value and its value after Apply, the
  services Apply restarts and any running service it stops, and states that
  nothing changes on the FortiGate. The file list stays, folded. Approval is
  still required; on a running installation the button reads **Apply
  changes**, and the first installation keeps **Apply & Start FortiLens**.
- After Apply, the message names the revision now running and the services
  that restarted.
- `GET /api/settings` gains `changes`: each saved setting that differs from the
  running one, with its label, section and both values as text. A new API
  token or trust bundle is listed without its value. The prepared review gains
  the same list plus `restarts`, `stops` and `stops_known`.

### Internet links

- The Internet links page now explains why the Internet drops or slows down. For
  the last hour, 24 hours or 7 days it states what is wrong in plain sentences
  (a line overloaded with sessions whose loss rises with load, a line that
  loses packets even when quiet, lines that fail together, health checks that
  disagree, a line outside the configured health check), compares the lines,
  shows each line's state over the period, lists incidents of 20 minutes or
  longer with whether other lines were affected, and charts loss against load.
  The current-state table and history remain under **Right now**.
- Each line is judged by the configured health check when it covers the line,
  otherwise by its other health check. A line counts as down only when no
  health check reports it alive; opposite answers are reported as a check
  problem, not an outage.
- New read-only endpoint `/api/wan/insights`. It reads only Prometheus and
  changes nothing on the FortiGate.
- Incidents list the devices whose recorded traffic left through the affected
  line at the time, largest first, from the raw records (kept for the ledger
  retention). New endpoint `/api/wan/incident`.
- **Who goes where** shows the SD-WAN rules, read-only from the FortiGate
  (`cmdb/system/sdwan`), and what keeps each from applying: a rule below one
  that takes all traffic, sources already taken by an earlier rule, and manual
  mode that never moves traffic off a degraded line. Findings name a catch-all
  rule that pins everyone else to one troubled line.
- Each line's current session count, as the FortiGate counts it, appears in
  the Right now table and next to each line in Live usage. Lines in this period
  shows the average and peak count over the period.
- Settings → Network Interfaces & WAN accepts each line's contracted
  speed. The page then shows average and busy-time use of each line and warns
  when one is nearly full. Without speeds the site configuration is unchanged.

### Overview

- When accounting falls behind, the overview and the status bar now say
  "Accounting is 28 minutes behind" instead of "No logs received for 28
  minutes". The last log time they show is the newest processed record, so a
  backlog looked like logs had stopped although they were still arriving. When
  logs really stop, the message is unchanged. A growing backlog points at
  Settings → Storage, where accounting can be given more CPU.

## v0.6.1 — 2026-11-16 — upgrades keep stopped services stopped, steadier reports and a complete source archive

### Upgrade

- `install.sh --upgrade` no longer starts a service that was stopped. When the
  native syslog receiver is defined but disabled (syslog arrives through the
  host receiver or Alloy) and its code changed, the upgrade started it. It now
  copies the new code, leaves the service stopped and says so. A rollback,
  automatic or with `--rollback-upgrade`, likewise restarts only the services
  that were running before the upgrade.

### Reports and live usage

- Choosing another period while a report is loading no longer loses the
  choice when the earlier request fails. The failure of the period already
  left is ignored and the new period is requested; a failure for the period
  still selected is shown and not retried, as before.
- Pause on Live usage now discards a reading that was already on its way, so
  nothing changes on the page after Pause. Resume starts a new reading.

### Documentation

- README no longer calls Websites planned: it is shipped and opt-in. Only domain
  analytics from DNS queries is planned. README also gains a "Check that data
  arrives" step for both install paths, a Python badge that names both
  versions, and loses a literal "\n" that GitHub displayed.
- CONTRIBUTING "Local checks" is the one list of development commands and
  mirrors CI, including `ruff format --check`, the native-host integration and
  the browser test. QA, VERIFICATION and RELEASING link to it instead of
  keeping their own, older lists.
- The portable guide and Web Setup now state the timezone defaults:
  accounting days follow `fortigate`, and the display follows `browser`.
- Website usage documents the portable `accounting_websites` key and uses the
  console's period names; the accounting contract gains a Websites section.
- Dated test runs, measurements and review notes moved from QA,
  ERROR_HANDLING, COMPACT_ACCOUNTING, SYSLOG_NATIVE_UDP, MANAGEMENT_VERIFICATION
  and VERIFICATION to `docs/history/VALIDATION_RECORDS.md`; each guide links to
  them. Every existing doc path is kept, and the docs index now lists the paths
  that published packages link to. A developer preview note moved from the
  operator troubleshooting guide to QA.

### Internal

- `accounting.Store` is split into its read side, `StoreReports` (reports,
  applications, websites, histories, classifications, diagnostics and their
  helpers), and `Store`, which adds opening, ingestion, roll-ups and pruning.
  Methods moved without edits in the same module; the accounting
  characterization test (results, schema and every table) passes unchanged.
- The accounting store is pinned by a characterization test: one synthetic
  stream (outbound, inbound, local, labelled, cumulative, across midnight,
  unknown interface, other VDOM) is ingested once, twice, in reverse batches,
  across a restart and with a late record after pruning, in both storage
  formats. Every report the services read and a digest of every SQLite table
  and the schema are recorded.
- The management Diagnostics response (`Operations.diagnostics`, 200 lines) is
  split into the doctor request adapter, the exporter probe exclusions, the
  monitoring report and the collection summary. A characterization test,
  committed first, pins the full response and the order of service requests
  in seven installation states; it passes unchanged.
- The installer's `_main()` (380 lines) is split into named steps in the same
  order: arguments, host checks, access (listener, TLS, origin), existing state,
  web account, progress record, directories, source and virtual environment,
  secrets, registry, registration check, systemd units, start and report. The
  installer characterization test passes unchanged.
- The host installer's main flow (`management/install.py`) is pinned by a
  characterization test: 41 scenarios record every command, written file
  (path, mode, owner, content) and message for fresh, TLS, adopted, resumed,
  re-run and upgrade installs and for each refusal. Installer coverage rises
  from 31% to 73% from this test alone.
- The report page's JavaScript and CSS are formatted with Prettier (single
  quotes, 100 columns); the page went from 408 to 3,467 lines and its longest
  script line from about 4,200 to 225 characters. Behavior is unchanged: the
  markup outside the script and style blocks is byte-identical, and both blocks
  give identical canonical output before and after (esbuild for JavaScript,
  Lightning CSS for CSS).
- The report page tracks request order with one helper, `latest()`, instead of
  six copies of the same counter code (Live usage, Websites, Applications,
  device details, Internet links and monitoring). Tests read shipped functions
  with a small scanner (`tests/support/js_source.py`) instead of assuming each
  function is on one line, and two text checks no longer depend on spacing, so
  the page can be reformatted.
- The three report kinds (Reports, Websites, Applications) share one cache
  helper, `Engine._cached`, instead of three copies of the same lookup, JSON
  copy, 2 MiB limit and four-entry eviction. A new test, committed first, pins
  that behavior for all three kinds; only Reports had cache tests before.
- Prepare's file patching for a registered installation (`_patch` in
  `management/configuration.py`, 418 lines in one method) is split into one
  step per installed file. No behavior changed: a new characterization test,
  committed first, records the candidate files of 56 settings changes on fresh,
  web-managed and CLI-adopted installations, including the refusals for
  customized files, and passes unchanged on the new code.

### Release packaging

- The full source archive now includes the 11 test files and the icon
  rendering tool that were added after the archive list was last updated. The
  v0.6.0 archive left them out; the application and installer files were
  complete, but the packaged-source check ran 30 of 41 test modules.
- A unit test compares the archive list with `git ls-files`. Every tracked file
  must be packaged or named in `SOURCE_ONLY` in `tools/release.py`, so a new
  file can no longer be left out silently.

## v0.6.0 — 2026-11-10 — FortiGate-time accounting days, clearer Diagnostics and sturdier reports

### Time zones

- Accounting days follow the FortiGate clock by default (`fortigate`). Every log
  carries the FortiGate's UTC offset; the first one sets it and a later change,
  such as daylight saving time or an administrator changing the timezone, applies
  from the next local day. Days already counted keep their boundaries; only the
  day a change takes effect is shorter or longer. A fixed IANA zone or UTC can
  still be chosen.
- An installation that already counts days in UTC or another fixed zone can
  switch to `fortigate` in Settings → Monitoring & Syslog → Accounting days. The
  switch is forward only; other accounting-scope changes stay locked.
- The display timezone defaults to `browser`: every viewer sees times in their
  own device timezone. Name a zone to show one timezone to everyone. The Overview
  timeline axis names the timezone it shows.
- Reports label their days, for example "Accounting days: FortiGate time
  (UTC+02:00)".

### Diagnostics

- `direct_api` shows the last Test Connection result and when it ran, instead of
  "Unavailable" five minutes after every test. A success stays until the
  connection settings change.
- New `INFO` status for choices made in Settings. Omitting optional exporter
  capabilities is `INFO`, not "Needs review"; custom exclusions stay `WARN`.
  `INFO` does not lower the overall status.
- An installation with no expected serial number can now bind one in Settings →
  Monitoring & Syslog. Apply checks it against Test Connection first, because the
  binding cannot be undone. `accounting_source` explains what binding changes.
- Settings no longer shows Accounting days as read-only on an existing
  installation, so the switch to `fortigate` can actually be made there.
- Data quality marks only the classifications that may hide Internet usage
  (`UNSCOPED SOURCE`, `UNRESOLVED DIRECTION`). Other log types and local
  traffic are listed without a warning.
- Test Connection labels the serial number it reports.

### Clock differences and slow reports

- A FortiGate clock ahead of the server no longer stops the console. Its newest
  records carried times after the server's "now", so every report for a period
  ending now (Today, Last 7 days, This month, This year, Recent 5 minutes) cut
  the current day short and read all of its raw records. On a test server 9
  minutes behind, Today took 215 seconds instead of 0.03, and requests queued
  behind it until every page showed "Monitoring is unavailable". These periods
  now end after the newest received record, from the daily summaries.
- New `clock_offset` check in Diagnostics: it compares FortiGate log times with
  the server's clock, says which one is ahead and by how much, and how to fix it.
  `WARN` above one minute, `FAIL` above five. Reports show the same note when
  the FortiGate is ahead.
- One slow request no longer blocks every page. A report request waits at most
  10 seconds for another to finish and then answers that the service is busy; a
  raw-record scan stops after 15 seconds and asks for whole days or a shorter
  range. When the console's 30-second limit is reached it says so and points to
  Diagnostics, instead of "Monitoring is unavailable".

### Upgrades and the CLI

- An upgrade now removes the `-pre-<time>` image copies left by earlier
  upgrades and keeps only its own, the one a rollback uses. A test server had
  collected 28 of them.
- `setup.py doctor` finds the services of a web-managed or adopted installation.
  It looked only under the CLI's own Compose project name and reported "no
  container found" for every service while they were all running. It now reads
  the project name from the containers started from the installation's compose
  file.

### Source formatting

- All Python source is now formatted with `ruff format`, and CI checks it. The
  runtime modules previously packed several statements on one line. No behavior
  changed: every file's syntax tree is identical before and after (docstring
  text aside), and the full test suite passes on the result.

### Documentation

- New [console guide](docs/getting-started/CONSOLE_GUIDE.md): what each page
  shows, where its numbers come from, and what to open when the Internet is slow.
- New [Diagnostics reference](docs/operations/DIAGNOSTICS.md) covering every
  check, its statuses and what to do.
- New [reporting API](docs/architecture/REPORTING_API.md) reference: periods,
  parameters, response fields and error codes.

### Grafana

- Removed the Grafana panels that read raw syslog from Loki for a whole period:
  recorded device usage for Today, Last 7 days and This month, their help text,
  and the received-record counts. The weekly and monthly ones took 30 to 55
  seconds each, and 134 to 170 seconds when opened together, so they showed
  errors after the console gateway's 30-second limit. Reports and Data quality
  in the console show the same evidence from the accounting store.
- The first configuration apply after upgrading removes these panels from the
  running dashboard, only where they still match what FortiLens generated, and
  the rows they leave empty, and updates the header text if it is unedited.
  Everything else in the saved dashboard is kept, and the previous dashboard is
  saved privately first.
- `prepare-usage-quality` is removed; `prepare-dashboard-style` leaves the
  retired panels out of its candidate.

## v0.5.0 — 2026-11-08 — websites, clearer navigation and an online demo

### Websites (opt-in)

- New **Websites** page: recorded usage by site name (`whatsapp.com`), and the
  devices that used each site. Off by default; switch it on in Settings →
  Monitoring → Website Usage per Device.
- The site comes from FortiGate Application Control and Web Filter logs, linked
  to the traffic session with the same key. Website totals use exactly the
  bytes accounting already counted, so they never add to or change device totals.
- Only registrable site names are kept, never full hostnames or URLs, for 90
  days. The page shows what share of usage has a known website.
- Guide: [website usage](docs/operations/WEBSITES.md).

### Console navigation

- The sidebar is grouped by the question it answers: Overview; Right now (Live
  usage, Internet links, Firewall dashboard); Recorded usage (Devices, Segments,
  Applications, Websites, Reports); System (Status, Data quality, Diagnostics, Settings).
  Every page is one top-level item with its own icon, and the active page has an
  accent bar.
- Renamed pages: Usage is now Devices, Internet is Internet links, Evidence is
  Data quality, System is Status and Live monitoring is Firewall dashboard. URL
  fragments such as `#devices` and `#quality` are unchanged, so bookmarks keep
  working.
- Browser tabs show the FortiLens lens icon, with a PNG fallback and a
  home-screen icon. The standalone report page carries the same icon.

### Online demo

- A read-only [online demo](https://rafattitas.github.io/fortilens/) runs the
  shipped console with synthetic data in the browser, published to GitHub Pages
  from `main` and checked on every pull request. See
  [online demo](docs/development/DEMO.md).

### Documentation

- README and guides use the new page names, show the dependency install option
  for a fresh Ubuntu 24.04 host, and say where the one-time setup token is.

### FortiOS compatibility

- Diagnostics shows the FortiOS version and build read from the FortiGate, and
  whether that version has been checked on a real device (only 7.2.14 so far).
- Live usage reads each FortiGate API part separately. Without FortiView, link
  totals still show; missing fields, an ignored bandwidth sort, and missing
  application statistics or interface counters are named on the page and in
  Diagnostics instead of showing as zero.
- Diagnostics warns when no Application Control IDs have arrived in logs.
- New guide: [FortiOS compatibility](docs/operations/COMPATIBILITY.md).

### Fixes

- Installations whose settings were saved before v0.4.0 now show the running
  accounting CPU limit. Before, the console showed 0.5 and a later Save reset a
  manually raised limit to 0.5.

## v0.4.0 — 2026-11-06 — live usage and busy sites

### Busy sites and capacity

- Accounting no longer stalls on busy sites. Each Loki read is bounded to 30,000
  records; when the 120-second window holds more, it halves until a read fits
  and grows back when traffic drops. Before, a full window stopped processing,
  which capped a site at about 200 records per second.
- Accounting is about 35% faster. Daily, application, quality and profile
  summary rows are updated in memory and written once per batch instead of
  being read, decoded, re-encoded and written for every fact, and repeated IP
  parsing and endpoint digests are cached. Results are unchanged:
  `tests/support/compare_engines.py` found every summary table and all 231,371
  ledger facts identical to the previous code on 510,000 real records, and on
  synthetic data with large and small batches.
- New capacity guide with measured figures: about 1,600 records per second at
  the production limits (0.5 CPU, 192 MiB) and 2,700 with 1.0 CPU, about 730
  bytes per raw record, and sizing for 100 to 3,000 devices.
  `tests/support/benchmark_scale.py` reproduces the measurement with synthetic data.
- An application name whose write was rolled back with a failed batch is now
  written again by the next batch.
- Settings → Storage has an Accounting Processing CPU choice (0.5, 1 or 2 cores)
  applied to the accounting service's Compose limit with the usual reviewed
  Apply and rollback. An existing installation shows its current limit.
- The README and screenshot gallery include Live usage; the roadmap marks Live
  usage and the performance work.

### Live usage

- A Live usage view shows who is using the Internet right now: download and
  upload per device, what each device is doing, applications, segments and WAN
  links. It refreshes every 10 seconds, pauses when hidden or on request, and
  keeps the last good update if a refresh fails.
- Figures come from FortiGate realtime FortiView statistics through the existing
  read-only API token, limited to traffic leaving through WAN interfaces and
  cached for 5 seconds. They are live estimates, not recorded usage totals.
- FortiView pages are sorted by bandwidth, so the 500-row page holds the
  busiest sources. Link totals come from WAN interface counters and include
  every session, including FortiGate's own traffic and VPN; the page shows them
  beside the share attributed to listed devices.
- Devices are named from recent accounting records (MAC, then IP) with their
  FortiGate profile. Application Control IDs (`appid`) are now kept as a
  descriptive label so live rows show application names; identities and totals
  are unchanged.

## v0.3.1 — 2026-11-06 — in-place upgrades

### Fixes

- Device details stay visible when the device's application list cannot load.
  Before, a failed applications request replaced the loaded details with
  "Evidence unavailable".
- `install.sh` no longer writes root-owned `__pycache__` folders into the source
  checkout when run with `sudo`.

### In-place upgrades

- `sudo ./install.sh --upgrade`, run from new reviewed source, upgrades a
  web-managed installation. It saves the management source, metadata and any
  service code it replaces, and tags the current accounting and syslog images.
  It rebuilds the management environment only when its requirements change and
  restarts and health-checks the management units. It then refreshes code in the
  accounting and native syslog services that already exist and rebuilds only
  those images.
- Any failed step restores the previous source, environment, service code and
  images and starts the previous version again. `--rollback-upgrade` returns to
  it after a completed upgrade. Settings, secrets and data volumes are never
  changed, and no service is added.
- Running the installer from changed source now points to `--upgrade` instead of
  a manual procedure.

## v0.3.0 — 2026-11-06 — unified console, Web Setup & Settings and application usage

### Applications view

- Reports now show recorded Internet usage by application and by Application
  Control category, which devices used an application, which applications a device
  used, and a GenAI filter. Records without a label are shown as unidentified.
- Labels (`app`, `appcat`, `apprisk`, `dstcountry`) come from forward-traffic
  records and never enter event identities, so records re-read across the upgrade
  are not counted twice. Application bytes are the same facts as device totals.
- Application summaries start when this version starts; earlier days remain in
  device totals only. The view shows the first day with labels.
- The view shows which device used which application. Organizations may need to
  tell employees before enabling it.
- Bytes recorded before labels were kept are reported apart, with the time labels
  began, instead of appearing as unidentified traffic.
- Protocol-only labels (QUIC, SSL/TLS, browser HTTP/HTTPS) are marked as generic,
  with guidance when they are a large share of traffic.
- The view adds summary cards (identified share, top application, GenAI use), a
  chart of the largest applications, a category mix, share columns, search, top-N
  and risk filters, and daily history for a selected application or category.
- FortiGate device detection (`osname`, `srchwvendor`, `devtype`) is kept as the
  latest profile per endpoint and shown beside device identities. It never merges
  identities.
- "Today" and other periods ending now no longer decode every retained record of
  the current day: day rows whose events all lie inside the window are used as is,
  as reports already did (about 6 s to well under a second on a real site).

### VLAN mapping and segment list

- Records received after an hourly interface refresh were marked "VLAN not
  verified" even when the mapping had not changed, splitting one VLAN into two
  rows. The time a mapping was first verified is now kept while it stays the same.
- The VLAN filter lists every VLAN the FortiGate reports, and the segment table
  names VLANs with no received records, with a hint to check policy logging.
- Summary cards are centred, and the application filters align on one row.
- A failed Applications request shows its error message again; the error path
  referred to a panel that no longer exists.

### Repository

- README, roadmap and screenshots describe the Applications view. Screenshot
  fixtures cover Applications and the interface inventory, and use the VLAN key
  format the accounting engine produces.
- Added a code of conduct.

### Smaller accounting storage for usage monitoring

- Unsupported records (local traffic, UTM, other log IDs) are stored as exact counted
  markers instead of full event and fact rows. They never contributed bytes.
- Compact storage version 2 compresses record details. Version 1 files upgrade in
  place on the next writer start; older rows stay readable. An older release cannot
  open a version 2 file, so keep a database backup with any rollback.
- New databases created by the accounting service use compact storage.
- Raw ledger retention defaults to 3 days (minimum 1). Existing installations keep
  their saved value until it is changed in Settings.
- Last 7 days now means today plus the six previous whole calendar days, and a This
  year period is added. Both read whole days from daily summaries.
- Near the database limit the worker expires the oldest raw days instead of stopping
  ingestion. Daily summaries are kept.
- `accounting_migrate.py --slim` builds a verified, vacuumed version 2 copy of an
  existing compact database without changing the source.

### Reliability and storage maintenance

- Keep accounting retention running when ingestion stops at the storage ceiling, cap
  the retained SQLite WAL at 128 MiB, and close the database on container stop.
- Add a delivery timestamp index to legacy accounting databases. It is created on the
  next service start and does not change stored evidence.
- Keep reports available when a stored hostname contains invalid Unicode.
- Report unknown states as unknown when the console cannot read service, log or
  pending-byte evidence, and resume Overview refresh after a hidden browser tab.
- Fix paused collection alert candidates that could not fire on probe, poll or lag
  failures, and stop exporting zero for a native receiver that has not forwarded yet.
- Tighten deployment, proxy and installer failure handling, the build context and
  report page content policy, and reduce repeated CI runs.

### A Precision console design

- Replace the console and report styling with the approved A Precision design,
  in light and dark themes, with IBM Plex Sans served locally.
- Add an Overview page built from existing APIs, an evidence status bar and a
  Ctrl K command palette. Existing routes, element IDs and API calls are kept.

### Source collection and diagnostics

- Include the vendored management fonts and their license in installer/full
  distribution inputs, and retain fonts plus the existing clock adapter in the
  Docker build context. Check dependencies referenced by the shipped stylesheet
  so installed and containerized management retain the source checkout's assets.
  Copy reviewed source files byte-for-byte so binary fonts and source hashes
  survive installation while preserving atomic writes and existing permissions.

- Add an opt-in compact SQLite ledger and a separately published, fully verified
  offline copy tool. Preserve exact event/fact/delivery evidence, frozen metadata,
  summaries, checkpoints and accounting calculations. Existing databases and
  fresh-install defaults remain legacy; no automatic conversion or activation.
  Include differential, failure, concurrency and isolated container rollback checks.
  Stream partial-day report inputs to bound memory, and reject occupied migration
  sidecars before copying or publishing a candidate.

- Replace short-window retention extrapolation with explicit next-24-hour
  additional file-size growth trends from bounded, persisted observations.
  Withhold accounting forecasts during catch-up, retain observation timestamps
  across refreshes, and separate applied retention/capacity facts from estimates.
  Compare additional growth on the measured filesystem; preserve all accounting
  calculations, retention policies, resource limits and stored records.

- Read accounting reports from committed WAL snapshots independently of the
  ingestion lock; reuse bounded exact report results and diagnostics, plus recent
  authenticated device/VLAN navigation results, while preserving accounting math,
  checkpoints, schemas, authentication and explicit refresh behavior.

- Display and edit the accounting database ceiling in GiB while preserving
  existing integer-byte API/configuration values and exact untouched limits.

- Add explicit source-preserving native UDP reception for rootful Linux Docker
  Engine, selectable in Web Setup/Settings and portable configuration. Keep the
  existing bridge default, exact source filter and data identities; use private
  loopback handoff/health ports without requiring an external rsyslog service.
  Document host-network isolation tradeoffs and local-only receiver metrics.

- Separate managed Device usage from period Reports: retain device inspection in
  the former and show aggregate totals, top consumers and segment distribution
  in the latter, reusing existing accounting evidence and filters.
- Preserve the applied SLA on inner-console Monitoring launches and compensate
  detected browser clock skew inside the native Grafana document only. Warn
  clearly, retain saved dashboards and explicit dates, and cover independent
  calendar-period panel queries without changing OS or stored timestamps.
- Add an explicit managed `fortigate`/UDP native log profile with a bounded
  standard-library receiver, internal RFC5424/TCP forwarding to existing Alloy,
  fixed internal health/metrics and additive source/build inputs. Keep the
  existing TCP 1514 / RFC5424 default and published releases unchanged.
- Separate native receiver readiness, TCP handoff, Loki receipt and accounting
  delivery; surface cumulative queue/validation losses without treating a source
  filter as authentication or a successful poll as complete capture.
- Keep blank SLA supported but require explicit diagnostic review; retain fresh
  VDOM-scoped observed names without selecting one automatically. A selected
  missing/stale/wrong-VDOM check cannot borrow another check's samples. SLA names
  remain site choices, and saved native dashboards are preserved.
- Expose narrowly scoped optional exporter exclusions as an explicit reviewed
  policy while preserving unchanged/legacy coverage and required probes. Omitted
  capabilities remain visible; TLS trust remains a separate owner decision.
- Document managed native UDP setup, best-effort limits and the retained
  operator-managed rsyslog alternative; add isolated source-path regressions.

### Error handling and recovery

- Keep configuration drafts independent of hidden browser autofill values,
  isolate the masked API-token form, and preserve reviewed or locked device
  identities during connection tests. Add first-run browser regressions.
- Collapse successful deployment progress into compact history, restore only
  active/failing operations, preserve explicit failure acknowledgement and guard
  duplicate Apply/rollback requests. Add real-browser lifecycle regressions.
- Resolve pending CA replacement/removal before candidate validation and return
  safe typed configuration errors. Retained active CA plus disabled TLS remains
  an explicit conflict requiring removal or verified TLS.
- Show connection-scope discovery readiness and recorded deployment revisions;
  diagnostics observe applied settings, distinguish polling from source delivery,
  report explicit optional-probe policy and warn about disabled TLS verification.
- Provide a narrowly validated optional-probe policy helper without changing
  default probe coverage or silently weakening existing installations.

- Return bounded, safe operational errors across management/helper HTTP,
  reporting/gateway services, CLI/installer/tools and browser transport. Keep
  successful API/CLI contracts and existing authentication checks.
- Recover partial configuration writes conservatively; release failed queue
  locks, retain observable job failures when journaling is unavailable, and avoid
  undoing committed configuration when only final diagnostics cannot be saved.
- Reject replayed deployment plans before entering automatic recovery, including
  a repeated request at the unchanged saved revision; explicit rollback remains
  a separate confirmed operation.
- Reject malformed upstream payloads before recording checkpoints or displaying
  telemetry. Keep missing evidence unknown and close resources on failed startup.
- Add browser deadlines and safe failure messages, clear rejected sessions,
  restore pending controls and require status review after unknown POST outcomes.
- Add synthetic failure-injection regressions without new runtime dependencies,
  schema changes, altered accounting/WAN formulas or production operations.
- Keep full-archive extraction timestamps compatible with the existing portable
  ZIP builder and verify rebuilding the identical portable payload after real
  extraction. Published assets are not replaced.

### Repository engineering

- Reorganize the README around the questions FortiLens answers, who it suits and
  how to choose an installation path. Move maintainer guidance to the contribution
  guide and five historical records to `docs/history/`.
- Group guides under `docs/` by purpose and move integration and support scripts to
  `tests/integration/` and `tests/support/`. Five pointer pages keep the addresses
  the published v0.2.0 package links to. Application code and runtime behavior are
  unchanged.
- Add an explicitly allowlisted full source distribution beside the compatible
  portable ZIP, with reproducible archive metadata, source provenance,
  SHA256 checksums and extracted-artifact tests. Existing release assets remain
  immutable; no new version is tagged or published by this preparation.
- Prepare read-only PR/manual package validation and disposable packaged
  Docker/Ubuntu acceptance before an explicitly published release can attach assets.
- Add development-only Ruff/EditorConfig, branch coverage, dependency advisory
  auditing, update automation and source/link/YAML checks while retaining the
  existing Python/OS matrix and real integration scenarios.
- Add a documentation index, realistic roadmap, sanitized issue/PR forms,
  maintainer recommendations, repository audit and validation report.
- Expand private-state/tool-output ignore patterns. Preserve runtime files,
  dependency pins, installer/build allowlists, CLI/API contracts, data formats,
  service/volume identity and existing security/accounting behavior.
- Document module responsibilities and defer broad runtime reformatting/import
  restructuring to independently characterized changes.

### Application changes already on main

- Restore one dark operations workspace with flat summary strips, wider borderless
  monitoring/reports, clearer pending configuration and scoped report styling.
- Add keyboard-accessible mobile navigation, compact settings selection, loading
  feedback and direct access to the existing data-quality evidence page.
- Make monitoring the configured entry, prevent a duplicate report sign-in flash,
  validate shipped JavaScript in CI and privately cache only fingerprinted native
  code assets while keeping authentication, HTML and API responses uncached.
- Load the initial protected view from server-rendered HTML and preserve its route
  on reload, including legacy hash links, without requiring Reload view in Chrome.

- Primary FortiLens navigation with protected native Grafana monitoring, fixed-period
  device/VLAN reports, WAN evidence and data quality behind the existing Viewer boundary.
- Independent nonroot FastAPI management, one-time administrator bootstrap, secure
  sessions/CSRF/rate limits and permanent English setup/settings/diagnostics.
- Read-only TLS-tested FortiGate connection and interface discovery, explicit WAN
  selection, supported monitoring/syslog/retention controls and measured storage evidence.
- Idempotent Ubuntu/systemd installer, explicit existing-project adoption, authenticated
  restricted helper, revisioned candidates, private backups and configuration-only rollback.
- Preserve legacy implicit 443 exporter credentials/probe selections, real scrape
  intervals and additional Alloy listener bindings during adoption/settings changes.
- Mount native Grafana at its configured `/grafana/` path under the management
  login; preserve runtime router settings, plugin IDs and external links.
- Repository `AGENTS.md`, public project context, QA guide and a discoverable
  `fortilens-maintainer` skill for future AI-assisted work.
- Existing accounting algorithms, persistent volumes, native dashboards and active
  alert/notification configuration are preserved. Standalone v0.2.0 artifacts are unchanged.

## 0.2.0 — received-log accounting and evidence

- Optional persistent Python/SQLite service: session-aware directional accounting, replay idempotency, conservative cumulative fallback, bounded incremental Loki reads and retained daily/monthly summaries.
- MAC endpoints with explicit unverified session/observation fallbacks; no permanent identity from an IP or hostname alone.
- Exact VDOM/interface/VLAN/parent mappings, Internet direction checks, unknown historical mappings, VLAN aggregation and device drilldown.
- Protected responsive reporting portal with fixed day/rolling-week/month periods, custom ranges, search, top consumers, history and data-quality evidence.
- Clearer native Grafana layout that preserves existing query groups/selectors; live dashboards are not automatically overwritten.
- WAN physical/Internet/route evidence separated; observed outages/degradation, coverage and unknown intervals.
- Read-only engine diagnostics and paused optional Grafana alert/notification candidates.
- Reviewable hash-guarded v0.1.0 upgrade/rollback, existing secrets/history/volumes preserved, explicit runtime activation.
- Repair unavailable original exporter digest to the published v1.25.0 linux/amd64 manifest.
- Linux/Windows automated tests and isolated Docker acceptance with synthetic logs, authenticated scrapes and restart/replay checks.

Received-log accounting is not certified billing. Real FortiOS compatibility, site-specific completeness, packet-time allocation and production capacity still require deployment-specific verification. See the verification and accounting guides.

## 0.1.0

Initial public single-device monitoring stack, guided setup, interface inventory, chained selectors and read-only readiness checks. Existing release artifacts remain unchanged.
