<p align="center">
  <img src="docs/assets/hero.svg" alt="FortiLens: see your FortiGate clearly" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Rafattitas/fortilens/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Rafattitas/fortilens/actions/workflows/ci.yml/badge.svg"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-56ddb0?style=flat-square"></a>
  <img alt="Python 3.10 or later for the CLI, 3.11 or later for web setup" src="https://img.shields.io/badge/Python-3.10%2B_CLI_%7C_3.11%2B_web-3776AB?style=flat-square">
  <img alt="Docker Compose" src="https://img.shields.io/badge/deploy-Docker_Compose-2496ED?style=flat-square">
  <img alt="Early access" src="https://img.shields.io/badge/status-early_access-F3BB66?style=flat-square">
</p>

<p align="center">
  <strong>See link health, recorded usage, and the evidence behind them.</strong><br>
  A self-hosted FortiGate workspace with native Grafana monitoring and guided web setup.
</p>

<p align="center">
  <a href="https://rafattitas.github.io/fortilens/"><strong>Try the live demo</strong></a> ·
  <a href="#install">Install</a> ·
  <a href="docs/README.md">Documentation</a> ·
  <a href="docs/architecture/ARCHITECTURE.md">Architecture</a> ·
  <a href="ROADMAP.md">Roadmap</a> ·
  <a href="CONTRIBUTING.md">Contribute</a>
</p>

<p align="center">
  <img src="docs/design/screenshots/01-overview-dark.png" alt="FortiLens Overview showing shared Internet-state timelines, link measurements and recorded consumers using synthetic data" width="100%">
  <br><sub>Overview in the shipped interface, rendered with synthetic fixtures. No customer data is shown. <a href="https://rafattitas.github.io/fortilens/">Open the live demo</a> to click through every page in your browser.</sub>
</p>

## What it answers

FortiLens brings FortiGate metrics and received traffic logs into one workspace on
your own server, with your own credentials and data.

| Your question | Where to look |
|---|---|
| Are my Internet links healthy, and were they healthy earlier? | **Overview** and **Internet links** show SLA state, latency, jitter, packet loss, physical state and observed history. |
| How much did each line carry, and who used it? | **Internet links** shows each line's download and upload per hour or day from its own counters, and the devices whose recorded traffic left through it. |
| Which device used the most, in which direction? | **Devices** searches endpoints and opens each device's daily and monthly history. |
| Which person used the most, and on which devices? | **People** groups recorded usage by the person signed in on each device, when the FortiGate knows the name, for example from Active Directory. See [usage by person](docs/operations/PEOPLE.md). |
| How much did each VLAN use? | **Segments** compares exact VLAN and interface mappings, and names VLANs with no received records. |
| Which applications used the Internet, and which devices used them? | **Applications** groups recorded usage by FortiGate Application Control label and category, with GenAI and risk filters. |
| Which websites used the Internet, and which devices visited them? | **Websites** (opt-in, off by default) groups recorded usage by site name from FortiGate Application Control and Web Filter logs, kept up to 90 days. See [website usage](docs/operations/WEBSITES.md). |
| Who is using the Internet right now? | **Live usage** shows current download and upload per device, application, segment and WAN link from FortiGate realtime sessions, refreshed every 10 seconds. |
| What was the total for a period? | **Reports** covers today, the last 7 days, this month, this year, recent 5 minutes or a custom range. |
| Will I hear about a problem without watching the screen? | **Alerts** sends Telegram or email messages when a line goes down, slows, carries far less than usual or is filled by one device, when logs stop or the FortiGate stops answering, and when SD-WAN rules change. Daily, weekly and monthly reports, including a per-line report for your provider, arrive on a schedule. See [alerts and reports](docs/operations/ALERTS.md). |
| Can I trust these numbers? | **Data quality** shows collection gaps, pending counters and identity limits. |
| What is happening right now, in detail? | **Firewall dashboard** opens the native Grafana dashboard. |
| Is the installation itself working? | **Health** and **Settings** cover services, collection checks and reviewed configuration changes. |

Usage figures come from received accounting records. Missing records never become
zero traffic or a confirmed outage, and totals are not complete billing figures.

<details>
<summary>See Live usage, People, Applications, Devices, Reports, Internet links and Alerts screenshots</summary>

![Live usage showing current download and upload per device, application, segment and link](docs/design/screenshots/17-live.png)

*Live usage: who is using the Internet right now, from FortiGate realtime sessions and WAN interface counters. Shipped UI with synthetic fixtures.*

![People showing usage by the person signed in on each device, with one person's devices](docs/design/screenshots/21-people.png)

*People: recorded usage by person and the devices each one used, with the share of usage that names a person. Shipped UI with synthetic fixtures.*

![Applications showing labelled usage, the largest named applications and filters](docs/design/screenshots/16-applications.png)

*Applications: usage by Application Control label, with protocol-only traffic kept apart. Shipped UI with synthetic fixtures.*

![Devices with a selected device and its recorded history](docs/design/screenshots/04-usage-docked.png)

*Devices: endpoint identities, directional totals and device history. Shipped UI with synthetic fixtures.*

![Reports showing period totals, largest consumers and segment distribution](docs/design/screenshots/05-reports.png)

*Reports: a period summary drawn from the same accounting evidence as Devices. Shipped UI with synthetic fixtures.*

![Internet links showing separate link states, measurements and observed history](docs/design/screenshots/07-internet.png)

*Internet links: SLA observations, physical state and history with missing evidence marked. Shipped UI with synthetic fixtures.*

![Alerts showing one open alert and the messages sent, with each channel's delivery](docs/design/screenshots/19-alerts.png)

*Alerts: what is wrong now and every message FortiLens sent, including failed deliveries. Shipped UI with synthetic fixtures.*

</details>

The [screenshot gallery](docs/design/screenshots/README.md) has the remaining views,
themes and narrow layouts.

## Is it a good fit?

**Good fit:** you run one FortiGate per installation, have a Linux server for it, and
want link health and usage by device, person or VLAN without sending data to a third
party.

**Not a fit today:**

- Several firewalls in one installation. Use a separate installation for each.
- Security-event analytics, or domain analytics from DNS queries. These are
  [planned](ROADMAP.md), not shipped. Applications and Websites are shipped; they
  rely on FortiGate Application Control and Web Filter data in the logs.
- Certified billing, or complete traffic capture.
- High availability or multiple writers.
- Sites far above about 2,000 devices without extra CPU for accounting. See
  [capacity and sizing](docs/operations/CAPACITY.md) for measured rates and storage.
- ARM hosts. Deployed monitoring targets Linux/amd64.

## Install

Both paths need HTTPS access to the FortiGate with a read-only API token, a trusted
certificate or private CA, and forward-traffic syslog configured by the firewall
administrator. FortiLens never changes FortiGate settings.

| | Web setup (recommended) | Portable CLI |
|---|---|---|
| **Gives you** | Browser setup, the full console, reviewed Apply and rollback | Command-line setup; the console is opt-in |
| **Host** | Ubuntu 24.04+ x86-64 (Python 3.11+) | Linux x86-64, Python 3.10+ |
| **Also needs** | systemd, Python venv, Docker Engine, Docker Compose v2 | Docker Compose v2 |
| **Available from** | `main`, or the v0.7.4 full archive | `main`, or the v0.7.4 portable ZIP |
| **Guide** | [Web Setup & Settings](docs/getting-started/WEB_SETUP.md) | [Portable guide](portable/README.md) |

Size resources for your actual traffic and retention; container limits are not a
capacity guarantee.

### Web setup

```bash
git clone https://github.com/Rafattitas/fortilens.git
cd fortilens
sudo ./install.sh --install-dependencies
```

`--install-dependencies` installs the Python venv package, and Docker and Docker
Compose v2 when they are missing, from Ubuntu's repositories. It never replaces
or removes an existing Docker. Leave it out if they are already installed.

Management listens on loopback by default. From your workstation, open a tunnel and
then browse to `http://127.0.0.1:3030`:

```bash
ssh -N -L 3030:127.0.0.1:3030 user@monitoring-server
```

Create your administrator with the one-time token that `install.sh` prints (it is
also in `/var/lib/fortilens/web/bootstrap.token`), then configure the
connection, WANs, syslog and retention in the browser. Review and Apply starts the
monitoring stack. There is no default password.

**Already running FortiLens?** Do not initialize again. To move a web-managed
installation to a new version, run `sudo ./install.sh --upgrade` from the new
source; it keeps a backup and restores the previous version if any step fails.
To bring a portable installation under the console, run
`sudo ./install.sh --adopt /path/to/installation --project <compose-project>` with
its exact existing Compose project name. Both are described in the
[web setup guide](docs/getting-started/WEB_SETUP.md#upgrade-to-a-new-version).

### Portable CLI

```bash
git clone https://github.com/Rafattitas/fortilens.git
cd fortilens/portable
python3 setup.py init
python3 setup.py start
python3 setup.py doctor
```

Add `--enable-portal` to `init` for the unified console. The setup utility uses only the Python standard library. For a versioned package,
download [fortilens-v0.7.4.zip](https://github.com/Rafattitas/fortilens/releases/download/v0.7.4/fortilens-v0.7.4.zip)
and [SHA256SUMS.txt](https://github.com/Rafattitas/fortilens/releases/download/v0.7.4/SHA256SUMS.txt),
verify the checksum, and run the same commands from its `forti-monitor/` directory.
The [v0.7.4 release](https://github.com/Rafattitas/fortilens/releases/tag/v0.7.4) also
has a full archive with the web installer; run `sudo ./install.sh` from its
`fortilens/` directory.

The [portable guide](portable/README.md) covers passwords, addresses, FortiGate
logging and daily commands. `doctor` is read-only and never restarts anything.

### Then send logs from the FortiGate

Send forward traffic logs to the monitoring server. The default receiver is
**TCP 1514 / RFC5424**. For an existing native UDP sender, use the explicit
[native UDP profile](docs/operations/SYSLOG_NATIVE_UDP.md).

Keep browser services on loopback behind an SSH tunnel or a reviewed HTTPS proxy.
Credentials must not cross an untrusted plain-HTTP network.

### Check that data arrives

Give it a few minutes after Apply (web) or `start` (portable), while there is traffic.

- **Web setup:** open **Health**. `fortigate_scrape` and `fortigate_api` at
  `PASS` mean metrics arrive; `recent_logs` at `PASS` means Loki received logs in
  the last five minutes. With accounting on, **Data quality** then shows records
  moving from received to processed, and **Devices** fills in.
- **Portable CLI:** run `python3 setup.py doctor`. It checks the services, metric
  timestamps, the scrape and recent logs, and with accounting also polling and lag.
  `--api-check` adds one read-only FortiGate API request.

If `recent_logs` stays `UNKNOWN`, no logs were seen: review the FortiGate syslog
destination, port, protocol and format. The
[Diagnostics reference](docs/operations/DIAGNOSTICS.md) explains every check.

## How it fits together

<p align="center">
  <img src="docs/assets/architecture.svg" alt="FortiGate sends metrics through the Exporter to Prometheus and logs through Alloy to Loki. Grafana and optional accounting feed an optional gateway, which reaches your browser through fortilens-helper and fortilens-web." width="100%">
</p>

Node Exporter also adds host metrics to Prometheus. Native UDP logs reach Alloy through a
managed receiver, and accounting also reads FortiGate metadata and Prometheus samples.

The web process has no Docker access. Only the helper operates the one registered
Compose project, using fixed commands. See [architecture](docs/architecture/ARCHITECTURE.md)
and [management architecture](docs/architecture/MANAGEMENT_ARCHITECTURE.md).

## Honest signals, clear limits

- **Missing data stays missing.** Dropdown fallback choices are configuration, not measurements. No SLA series does not establish a WAN outage.
- **SLA selection is explicit.** Review fresh names in the intended VDOM and select the check that represents your Internet-health policy. Blank selection stays supported and requires review; a name such as `google` is a site choice, never a new public default.
- **Collection paths need separate evidence.** Native UDP source filtering is not authentication. Receiver readiness and TCP handoff do not prove Loki storage, complete traffic capture or accurate site totals.
- **Usage means received-log evidence.** Valid zero deltas stay zero; unsafe cumulative candidates stay pending. Stable event identities prevent replay double counting. Missing MACs remain explicitly unverified. [Read the accounting contract](docs/architecture/ACCOUNTING_ENGINE.md).
- **Interface metadata has a scope and time.** VLAN mapping uses exact VDOM/interface keys, never subnets. Current inventory cannot establish an old VLAN assignment. FortiGate settings are never changed automatically.
- **Early access.** Clean Docker installations and controlled HTTPS/syslog fixtures have been tested. Only FortiOS 7.2.14 has been checked on a real device; Health shows how well your version is covered (see [FortiOS compatibility](docs/operations/COMPATIBILITY.md)). ARM and new real-device onboarding are not yet validated.
- **Current scope.** One FortiGate per installation. Alerts and reports are off until a channel is set up and applied in Settings; they never change the FortiGate. The older optional Grafana alert candidates stay paused until an operator activates them. Complete topology discovery and per-flow SD-WAN route attribution are not inferred.

## Also included

- [Compact accounting storage](docs/architecture/COMPACT_ACCOUNTING.md): new databases use compact storage; existing ones can be converted as a verified offline copy, never automatically.
- [Console guide](docs/getting-started/CONSOLE_GUIDE.md): what each page shows, where its numbers come from, and what to open when someone says the Internet is slow.
- [Optional alert candidates](docs/operations/OPTIONAL_ALERTS.md): paused WAN, performance and collection rules that leave existing notifications alone.
- [Read-only diagnostics](docs/operations/TROUBLESHOOTING.md): tell failed collection, old samples, missing logs and authentication problems apart.
- [Upgrades from v0.1.0](docs/operations/UPGRADE.md): a reviewed migration with hash-guarded rollback.

## Built to be inspectable

The source includes accounting, identity, period, VLAN and WAN tests, a Linux and
Windows Python matrix, and an isolated Docker pipeline. Synthetic traffic checks the
full Alloy → Loki → accounting → Prometheus path, including replay and restart. The
[local checks](CONTRIBUTING.md#local-checks) list what CI runs, and
[verification](docs/development/VERIFICATION.md) states the real-device limits.

## Contributing

FortiOS compatibility reports, sanitized API fixtures, accounting edge cases and
documentation fixes are especially useful. Read the
[contribution guide](CONTRIBUTING.md) or
[open an issue](https://github.com/Rafattitas/fortilens/issues/new/choose), and
follow the [code of conduct](CODE_OF_CONDUCT.md). If
FortiLens helps you, a star makes it easier for other network engineers to find.

## Security and license

Report sensitive findings using [SECURITY.md](SECURITY.md). Keep tokens, production
configurations, raw customer logs and private screenshots out of public issues and
pull requests. FortiLens is distributed under the [MIT license](LICENSE); see the
[third-party notices](THIRD_PARTY_NOTICES.md).

Built by [Rafat Almudarres](https://github.com/Rafattitas).

<sub>Independent community project. Not affiliated with or endorsed by Fortinet. FortiGate and related names belong to their respective owners.</sub>
