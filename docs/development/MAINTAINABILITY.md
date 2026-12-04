# Module ownership and safe maintenance

The existing architecture remains in place. Python 3.10+ portable scripts are
usable without installing a Python package; management requires Python 3.11+
and its separately pinned dependencies. A `src/` migration or relative-import
rewrite would affect shipped scripts, worker copies, installer allowlists and
Docker contexts. This cleanup deliberately adds development tooling around those
contracts instead of changing them.

## Existing seams

| Module | Responsibility and contract | Future extraction prerequisite |
|---|---|---|
| `management/app.py` | HTTP/auth boundaries, fixed routes, trusted initial-view launch and hosted-report presentation. | Separate presentation constants only after native mount, cache policy, frame entry/reload and packaging tests; preserve import names/routes. |
| `management/auth.py`, `models.py` | Private auth state, session/CSRF contracts and strict validated browser/helper inputs. | Keep management and gateway/service authentication separate; characterize errors and session persistence first. |
| `management/configuration.py` | Import existing layout, revisions, drafts and secret binding. Its parts live in `settings_changes.py` (Review wording), `compose_policy.py` (file rules), `candidate.py` (Prepare patches a registered installation in one step per installed file, `_patch_*`, in a fixed order that is also the plan order) and `plans.py` (plan lifecycle and file-only recovery), mixed into `Configuration`. | `tests/test_configuration_patch.py` pins Prepare's candidate files for 56 settings changes; it must pass unchanged before candidate serialization is split from transactions. Add a scenario for any newly accepted mount or config form. |
| `management/runtime.py` | The operation dispatcher and read-only console bridge. `compose_engine.py` holds the fixed Docker operations and readiness, `device.py` FortiGate requests, `health.py` status, storage and diagnostics, `deployment.py` Apply/rollback jobs; they are mixed into `Operations`. Tests patch names in the module that holds the code. | Separate gateway/device adapters behind existing injected interfaces; retain peer/helper registry and fixed command boundaries. |
| `management/common.py` | Safety primitives and deliberate loading of portable setup. | Preserve standard-library CLI paths and copied-worker imports; test both installed and source contexts before changing loading. |
| `portable/setup.py` | Configuration validation, rendering, CLI, dashboard import and portable bundle. | Keep command/argument/error compatibility and install output unchanged; isolated extraction needs explicit installer/bundle/Docker file updates. |
| `portable/accounting.py` | Normalization, source/session identity, conservative byte contributions, transactional ledger and summaries. Record interpretation and session contribution are module functions (`parse_line` to `derive_session`); `StoreReports` holds the read side (reports, histories, diagnostics) and `Store` adds opening, ingestion, roll-ups and pruning in one transaction per batch. A long session can be derived from its in-memory footprint (`_derive_tail`; see [long-lived sessions](../architecture/ACCOUNTING_ENGINE.md#long-lived-sessions)). `tests/test_accounting_flow.py` pins results, schema and table contents. | Require independently known fixtures, late-arrival/replay/restart/retention equivalence and database compatibility; no algorithm changes in organizational work. A change to a roll-up or `_remember_*` method must keep the closed-form and randomized tail-path tests (`tests/test_accounting_incremental*.py`) passing. |
| `portable/usage_service.py` | Bounded Loki ingestion, engine lifecycle, WAN/report access and authenticated HTTP serving. | Preserve query budgets/checkpoint transactions; any HTTP adapter extraction must preserve response/error and auth behavior. |
| `portable/portal.py` | Protected native Viewer/report gateway and read-only route allowlists. | Preserve its independent session/service credentials and query boundary; never merge it with management auth for code reuse. |
| `portable/interfaces.py`, `wan_health.py` | Exact scoped interface evidence and bounded observed WAN interval math. | Preserve historical mapping, missing-data semantics and destination-specific route scope. |
| `portable/doctor.py`, `upgrade.py` | Reusable read-only diagnostics and separately reviewed CLI upgrade/recovery. | Retain callback injection, exact project identity, file hashes and no-volume-deletion behavior. |

Repeated hash helpers, no-redirect handlers and authentication wrappers are small
and operate in different deployment/trust contexts. Similar spelling alone is
insufficient reason to introduce a shared runtime package.

## Development standards

Use the commands in [CONTRIBUTING.md](../../CONTRIBUTING.md). Correctness lint applies
across the repository, and every Python file is formatted with `ruff format`,
which CI checks. The runtime's former dense formatting was converted in one
mechanical change: every file's syntax tree was compared before and after
(docstring text aside) and the full suite was run on the result. Import ordering
is enforced for the newer tooling and tests only. The console script
`management/static/app.js` was converted the same way: formatted with Prettier
3.3.3 (`--single-quote --print-width 100 --arrow-parens avoid --no-bracket-spacing
--trailing-comma none`) and its acorn syntax tree compared before and after,
ignoring positions and literal spelling. Keep it formatted with that command.
Tests that look for code in it compare it without whitespace. No broad
type-checking claim is made for existing dynamically loaded runtime modules.
Typed internal APIs can be introduced one characterized seam at a time.

Use annotations and short docstrings where they describe a stable contract; avoid
inventing abstraction layers around fixed single-host operations. A new Python
module is not complete until every affected source/install/build allowlist and
extracted distribution has been tested.

## Verification before a future refactor

1. Capture accepted inputs, outputs, observed errors and CLI help/arguments in a
   characterization test, committed before the code changes and passing
   unchanged afterwards. Regenerate a recording only for an intended behavior
   change, and say why in that commit.
2. Include existing-layout adoption, external edits, interrupted Apply/recovery,
   database restart/replay and saved dashboard preservation as applicable.
3. Demonstrate extracted portable and full installation behavior on their supported
   environments; keep the old import/entry point where downstream use is possible.
4. Run focused tests, the full suite, isolated Docker/systemd acceptance and actual
   browser entry/reload for UI-related changes.
5. Measure coverage and remaining gaps; disclose unverified Linux/device behavior.

Formatting, runtime extraction and release-system changes should remain separate
logical commits or pull requests. The cleanup's new packaging/development tools
have no production imports or runtime dependency role.
