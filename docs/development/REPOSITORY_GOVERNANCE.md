# Repository governance recommendations

These are maintainer recommendations. Repository cleanup does not change access,
branch protection, GitHub features or publishing permissions.

## Observed configuration

Read-only inspection on November 2, 2026 found:

| Setting | Observed state |
|---|---|
| Repository | Public; default branch `main` |
| Issues | Enabled |
| Discussions | Disabled |
| Wiki | Enabled; wiki content was not audited |
| Repository rulesets | The accessible ruleset list was empty |
| Classic `main` branch protection | Unknown: GitHub returned HTTP 403, `Resource not accessible by integration` |
| Private vulnerability reporting | Not established by the available metadata; verify in repository settings |

An empty ruleset list does not establish that classic branch protection is
absent. Permissions shown for repository content do not prove administration
access. No repository settings were changed.

## Protect `main`

In **Settings → Rules → Rulesets**, create or review an active branch ruleset for
`refs/heads/main` (or use equivalent classic protection):

1. Require a pull request before merging; resolve review conversations before
   merge. Require one approval once an independent maintainer/reviewer is
   available. A sole-maintainer repository should avoid an approval requirement
   that leaves every PR permanently unmergeable.
2. Require successful CI for the exact proposed head and require the branch to
   be up to date before merging. Select the actual GitHub check contexts after
   the updated workflow has run; do not type guessed context IDs.
3. Block force pushes and branch deletion. Do not add routine bypasses for
   automation tokens. Document any tightly limited maintainer emergency bypass.
4. Keep release tags and publication under explicit maintainer control. Retain
   existing tags and published files unchanged.

The existing required behavior checks should include all four portable matrix
checks (`Python 3.10 / ubuntu-latest`, `Python 3.12 / ubuntu-latest`,
`Python 3.13 / ubuntu-latest`, `Python 3.12 / windows-latest`),
`Isolated Docker pipeline`, `Web management / Python 3.12` and
`Real Ubuntu systemd installer`. Add the quality/coverage, dependency audit and
distribution checks using their exact observed final workflow contexts. The
[QA guide](QA.md) and [release guide](RELEASING.md) describe what these checks
validate. A historical green run is not validation of a different source head.

Do not automatically merge dependency updates. Python versions, action pins,
container digests and management pins each need compatibility/security review.
Do not reduce test scope merely to obtain green checks.

## Pinned container images

`portable/templates/compose.json` pins six images by digest alone, so the
reference does not say which version runs. Record the version here in the same
change that replaces a digest; a test checks that every digest in the template
is listed. `portable/upgrade.py` compares an earlier exporter reference exactly,
so never rewrite a reference except to update it.

| Service | Image | Version | Digest |
|---|---|---|---|
| `fortigate-exporter` | `quay.io/prometheuscommunity/fortigate-exporter` | unknown — check with `docker image inspect` | `sha256:2e09b33e9b7975fb011e87c80ca1a07ae4bd9335f82004736c1a7c89d8760749` |
| `prometheus` | `prom/prometheus` | unknown — check with `docker image inspect` | `sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0` |
| `grafana` | `grafana/grafana` | unknown — check with `docker image inspect` | `sha256:ac461fb352abc50da10a51c7d02462e9c05488f11f53f14b3ad79a8145f638a0` |
| `loki` | `grafana/loki` | unknown — check with `docker image inspect` | `sha256:c316b7c7589a5eeca843b6926c7446149d18300b79ac8538dc4ae063bc478da2` |
| `alloy` | `grafana/alloy` | 1.19.2 (the native syslog check of 2026-11-02 in [validation records](../history/VALIDATION_RECORDS.md)) | `sha256:b8ec653c44235fbe910879145dac3597d66b0aaecf60bcbbe82580767771a839` |
| `node-exporter` | `quay.io/prometheus/node-exporter` | unknown — check with `docker image inspect` | `sha256:1b4e4438faca4dd7e001dd445d161a4a2091b0fededa84093b3a8dfeae1f1be0` |

To read a version, pull the exact reference on a test host and run
`docker image inspect --format '{{json .Config.Labels}}' <reference>`, or the
program's own `--version`. Replace "unknown" only with what that shows.

The accounting service, the syslog receiver and the management image build from
`python:3.12-slim`; the tag and its digest are in each Dockerfile's `FROM` line.
Dependabot proposes a new digest of that tag for all three together, monthly. A
new Python minor version is a separate change.

No workflow scans these images for advisories: none of the actions this
repository already pins can, and a scanner action would need its own review and
pin. Before a release, and when an advisory names one of these programs, scan
each reference on a test host, for example with `trivy image <reference>` or
`docker scout cves <reference>`, and update the digest in a reviewed change.

## Small label set

Reuse existing labels where possible; add only labels the maintainers will use:

| Label | Meaning |
|---|---|
| `bug` | Reproducible current behavior that needs correction |
| `enhancement` | Scoped future capability |
| `documentation` | User/contributor guide or example improvement |
| `compatibility` | FortiOS, Python, installation or deployment compatibility |
| `testing` | Test fixtures, verification evidence or coverage |
| `devops` | CI, packaging and release engineering |
| `performance` | Measured capacity, storage or query-cost work |
| `good first issue` | Bounded task with enough context for a new contributor |
| `help wanted` | Maintainer-confirmed contribution opportunity |
| `security` | Public, non-sensitive hardening work only |

Vulnerability details belong in private reporting, not a public issue carrying a
`security` label. The templates do not assume these labels already exist.

## Community channels

- Keep version-controlled `docs/` as the primary documentation so changes receive
  code review and stay associated with a source revision. Preserve existing wiki
  material until it is inventoried; migrate useful content through normal PRs
  before deciding whether the wiki is still needed.
- Keep Discussions optional while support volume is small. If maintainers later
  enable it, start with **Q&A** and **Ideas**, and link it from issue guidance.
  Avoid duplicating actionable defects across issues and Discussions.
- Use the existing contribution/security guides and focused issue forms. Do not
  require customers to publish a network topology, address, serial number,
  credential or raw traffic capture to ask for help.
- Verify and enable private vulnerability reporting if the repository's policy
  permits it. Until confirmed, follow [SECURITY.md](../../SECURITY.md): request a
  private contact route without disclosing exploit or customer details publicly.

This guide recommends policy; applying it requires a separate authorized
repository-settings action by an account with the necessary permissions.
