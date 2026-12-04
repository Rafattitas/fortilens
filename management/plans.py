"""Reviewed plans: prepare, review, install, complete, restore and prune."""

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time
import yaml
from .common import Problem, atomic, fingerprint, guarded, load, report_failure, setup
from .models import Settings
from .compose_policy import NOTIFY_KEYS, NOTIFY_SECRET, SERVICES, _compose_changes, _same_content

# Reviewed plans kept after an Apply, newest first, for rollback.
PLANS_KEPT = 5


def mail_recorded(state):
    """Whether this release recorded the state's mail binding for its applied
    revision. After a downgrade an earlier release can apply or roll back
    without updating the record."""
    return "mail_file" in state and state.get("mail_revision") == state.get("applied_revision")


def record_mail(state, held, revision, inherited):
    """Record the alert secrets file an Apply or rollback of this release left
    (fingerprint ``held``) as the one the binding describes, for ``revision``.
    ``inherited``: the binding is still the one an earlier release left."""
    state.update(mail_file=held, mail_revision=revision)
    if inherited:
        state["mail_inherited"] = True
    else:
        state.pop("mail_inherited", None)


class PlansMixin:
    """The plan lifecycle. Each plan is a private folder under control/plans."""

    def prepare(self, revision):
        with self.lock:
            state = self.state()
            if revision != state["revision"]:
                raise Problem("revision_conflict", "Reload the latest saved revision.", 409)
            settings = Settings.model_validate(state["settings"])
            token = self.token()
            if not token:
                raise Problem(
                    "token_required", "Save the FortiGate API token before preparing deployment."
                )
            baseline = load(self.root / state["site_file"], {})
            pending = load(self.secret_path, {})
            if pending and pending.get("revision") != state["revision"]:
                raise Problem(
                    "interrupted_draft",
                    "The last draft save was interrupted. Save the form again before preparing.",
                )
            # A state an earlier release wrote records no alert secrets file: the
            # file as it is now is the one its mail binding describes. Recorded
            # before this plan can write another (see mail_entered_for), as the
            # binding that release left (see mail_binding).
            if "mail_file" not in state:
                state["mail_file"] = fingerprint(self.root / NOTIFY_SECRET)
                state["mail_revision"] = state.get("applied_revision")
                state["mail_inherited"] = True
                atomic(self.state_path, state)
            # The candidate hands the saved token and mail password to the
            # services, which send them to the servers this draft names.
            for key in ("token", "smtp_password"):
                self.require_bound(key, state["settings"], state, pending)
            # Resolve write-only CA operations before validating the effective
            # candidate. An applied CA must not invalidate its pending removal.
            baseline = deepcopy(baseline)
            if "ca" in pending:
                baseline["api_ca_file"] = "secrets/web-fortigate-ca.pem" if pending["ca"] else ""
            if not settings.api_tls_verify and baseline.get("api_ca_file"):
                raise Problem(
                    "tls_ca_conflict",
                    "A custom CA cannot be actively used while TLS verification is disabled. Explicitly remove the custom CA or enable certificate verification.",
                )
            c = settings.portable(baseline)
            identity = secrets.token_hex(16)
            folder = self.control / "plans" / identity
            folder.mkdir(parents=True, mode=0o700)
            # render reads CA files but accepts no browser-supplied paths.
            render_config = deepcopy(c)
            if c["api_ca_file"]:
                path = (
                    folder / "ca.pem" if "ca" in pending else guarded(self.root, c["api_ca_file"])
                )
                if "ca" in pending:
                    atomic(path, pending["ca"].encode())
                render_config["api_ca_file"] = str(path)
            stage = folder / "generated"
            setup.render(render_config, stage, token)
            files = self._patch(stage, settings, c)
            if not self.compose():
                c = self._fresh_candidate(stage, settings, files)
            from .configuration import destination, notifications  # it imports this module

            # The mail password left stored must be one entered for this draft's
            # mail server: typed with the draft for it, or else the stored one when
            # it was entered for this server. Any other passed only because this
            # draft never sends it (no login or no server). Once applied it would
            # count as entered for this server, so it is not kept.
            mail = destination(state["settings"], "smtp_password")
            typed = pending.get("smtp_password")
            stored = notifications.read_secrets(self.root / NOTIFY_SECRET).get("smtp_password")
            held = fingerprint(self.root / NOTIFY_SECRET)
            bound, inherited = self.mail_binding(state, held)
            if typed and list(pending.get("smtp_password_for") or mail) == mail:
                password, inherited = typed, False
            elif stored and list(bound or []) == mail:
                password = stored
            else:
                password, inherited = "", False
            foreign = password != (typed or stored or "")
            if NOTIFY_SECRET in files or any(pending.get(k) for k in NOTIFY_KEYS) or foreign:
                merged = {k: v for k, v in self.notify_secrets().items() if v}
                merged.pop("smtp_password", None)
                if password:
                    merged["smtp_password"] = password
                files[NOTIFY_SECRET] = (json.dumps(merged) + "\n").encode()
            if self.compose() and "ca" in pending and pending["ca"]:
                files["secrets/web-fortigate-ca.pem"] = pending["ca"].encode()
            files[state["site_file"]] = setup.dumps(c).encode()
            records = []
            for name, data in files.items():
                target = guarded(self.root, name)
                candidate = guarded(folder / "candidate", name)
                atomic(candidate, data, mode=0o644)
                meta = target.stat() if target.exists() else None
                records.append(
                    {
                        "path": name,
                        "before": fingerprint(target),
                        "after": fingerprint(candidate),
                        "mode": stat.S_IMODE(meta.st_mode) if meta else 0o644,
                        "uid": meta.st_uid if meta else None,
                        "gid": meta.st_gid if meta else None,
                    }
                )
            plan = {
                "id": identity,
                "revision": revision,
                "status": "PREPARED",
                "files": records,
                "fresh": not state["configured"],
                "settings": state["settings"],
                "previous": state,
                "created": time.time(),
                "secret_fingerprint": fingerprint(self.secret_path),
                # This Prepare kept only a mail password entered for the plan's
                # mail server. Earlier releases' plans have no such mark.
                "mail_checked": True,
                # The stored mail password it kept counted as entered for this
                # server only by the binding an earlier release left.
                "mail_inherited": inherited,
                # A first installation starts every enabled service.
                "affected_services": (
                    self.affected_services(folder, records) if state["configured"] else None
                ),
            }
            atomic(folder / "plan.json", plan)
            return self.review(plan)

    def affected_services(self, folder, records):
        """Services that read a file this candidate changes, in SERVICES order.

        Readers come from the installed and candidate Compose files: bind
        mounts, file-backed secrets and build contexts. A Compose change counts
        only for the service definitions that differ, and a YAML or JSON file
        whose content is unchanged (only rewritten) affects nothing. Returns
        None when a change cannot be traced to particular services; Apply then
        recreates every enabled service, as before.
        """
        candidate = folder / "candidate"
        before = self.compose() or {"services": {}}
        after = before
        if guarded(candidate, self.compose_name).is_file():
            after = yaml.safe_load(
                guarded(candidate, self.compose_name).read_text(encoding="utf-8-sig")
            )
            if not isinstance(after, dict) or not isinstance(after.get("services"), dict):
                return None
        affected = set()
        for row in records:
            path = row["path"]
            if row["before"] == row["after"]:
                continue
            if path == self.compose_name:
                changed = _compose_changes(before, after)
                if changed is None:
                    return None
                affected |= changed
            elif row["before"] is None or not _same_content(
                guarded(self.root, path), guarded(candidate, path)
            ):
                readers = self._readers(path, before) | self._readers(path, after)
                # The site file reaches services only through mounts; the console
                # reads it directly. Any other file nothing mounts is untraceable.
                if not readers and path != self.state()["site_file"]:
                    return None
                affected |= readers
        return [name for name in SERVICES if name in affected]

    def _readers(self, path, compose):
        """Services in ``compose`` that read the installation file ``path``."""
        target = Path(os.path.normpath(self.root / path))

        def covers(source):
            if not isinstance(source, str) or not source.startswith((".", "/")):
                return False  # A named volume, not a host path.
            base = Path(os.path.normpath(self.root / source))
            # A mount outside the installation (node-exporter reads /) is not a reader.
            if base != self.root and self.root not in base.parents:
                return False
            return target == base or base in target.parents

        secrets = {
            name
            for name, value in (compose.get("secrets") or {}).items()
            if isinstance(value, dict) and covers(value.get("file"))
        }
        readers = set()
        for name, service in (compose.get("services") or {}).items():
            for volume in service.get("volumes") or []:
                source = (
                    volume.split(":")[0]
                    if isinstance(volume, str)
                    else (volume or {}).get("source")
                )
                if covers(source):
                    readers.add(name)
            for secret in service.get("secrets") or []:
                if (secret if isinstance(secret, str) else (secret or {}).get("source")) in secrets:
                    readers.add(name)
            build = service.get("build")
            context = build if isinstance(build, str) else (build or {}).get("context")
            if covers(context):
                readers.add(name)
            env_files = service.get("env_file") or []
            for env_file in [env_files] if isinstance(env_files, str) else env_files:
                if covers(env_file if isinstance(env_file, str) else (env_file or {}).get("path")):
                    readers.add(name)
        return readers

    def review(self, plan):
        return {
            "plan_id": plan["id"],
            "revision": plan["revision"],
            "status": plan["status"],
            "fresh_installation": plan["fresh"],
            "changed_files": [r["path"] for r in plan["files"] if r["before"] != r["after"]],
            "services_requiring_review": list(SERVICES),
            "settings": plan["settings"],
            "warnings": [
                "Service restarts may create collection gaps. Existing alert rules are not changed.",
                *(
                    [
                        "Choose an actual SLA check name before relying on Internet health or SLA measurements. A blank selection remains unknown."
                    ]
                    if not plan["settings"].get("sla")
                    else []
                ),
                *(
                    [
                        "Native UDP is best effort. The receiver restricts source addresses but does not authenticate the sender or prove complete delivery."
                    ]
                    if plan["settings"].get("syslog_format") == "fortigate"
                    else []
                ),
                *(
                    [
                        "The native receiver shares the Linux host network namespace. A bind-only root bootstrap permanently drops to UID/GID 10001 with no usable capabilities before processing. TCP handoff and health remain loopback-only; receiver metrics are local and are not scraped by bridge Prometheus."
                    ]
                    if plan["settings"].get("syslog_network") == "host"
                    else []
                ),
                "Syslog sender configuration and FortiGate read permissions must be set by its administrator.",
                "WAN/SLA/interface views share the existing exporter.",
                "Missing telemetry remains unknown; a completed deployment does not certify traffic accuracy.",
            ],
        }

    def plan(self, identity):
        if not re.fullmatch(r"[a-f0-9]{32}", identity):
            raise Problem("invalid_plan", "Choose a server-generated configuration plan.")
        folder = self.control / "plans" / identity
        try:
            plan = load(folder / "plan.json")
        except (OSError, ValueError) as exc:
            report_failure("configuration_plan_read_failed", exc)
            raise Problem(
                "plan_unavailable",
                "The reviewed plan is unreadable. Review host storage and prepare a new candidate.",
                503,
            ) from None
        if not plan:
            raise Problem("plan_missing", "This reviewed plan is not available.", 404)
        if (
            not isinstance(plan, dict)
            or plan.get("id") != identity
            or type(plan.get("revision")) is not int
            or plan.get("status")
            not in ("PREPARED", "APPLYING", "APPLIED", "FAILED", "ROLLED_BACK")
            or not isinstance(plan.get("files"), list)
            or not isinstance(plan.get("settings"), dict)
            or not isinstance(plan.get("previous"), dict)
        ):
            raise Problem(
                "plan_invalid",
                "The reviewed plan is incomplete. Review the current installation and prepare a new candidate before applying.",
                503,
            )
        for row in plan["files"]:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("path"), str)
                or type(row.get("mode")) is not int
                or not 0 <= row["mode"] <= 0o7777
                or not all(key in row for key in ("before", "after", "uid", "gid"))
                or row["before"] is not None
                and not re.fullmatch(r"[a-f0-9]{64}", str(row["before"]))
                or not re.fullmatch(r"[a-f0-9]{64}", str(row["after"]))
            ):
                raise Problem(
                    "plan_invalid",
                    "The reviewed plan is incomplete. Review the current installation and prepare a new candidate before applying.",
                    503,
                )
            guarded(self.root, row["path"])
        return folder, plan

    def install_files(self, identity):
        with self.lock:
            folder, plan = self.plan(identity)
            if plan["status"] != "PREPARED" or plan["revision"] != self.state()["revision"]:
                raise Problem("stale_plan", "Prepare and review the latest revision.", 409)
            if plan.get("mail_checked") is not True:
                # An earlier release's Prepare could keep a mail password entered
                # for another server than the plan's.
                raise Problem(
                    "stale_plan",
                    "This plan was prepared by an earlier release. Prepare and review it again.",
                    409,
                )
            if fingerprint(self.secret_path) != plan["secret_fingerprint"]:
                raise Problem(
                    "draft_changed", "The write-only credential draft changed after review.", 409
                )
            for row in plan["files"]:
                if (
                    fingerprint(guarded(self.root, row["path"])) != row["before"]
                    or fingerprint(guarded(folder / "candidate", row["path"])) != row["after"]
                ):
                    raise Problem(
                        "external_edit",
                        "Files changed after review. Prepare a new candidate; nothing was overwritten.",
                        409,
                    )
            for row in plan["files"]:
                if row["before"] is not None:
                    atomic(
                        guarded(folder / "before", row["path"]),
                        guarded(self.root, row["path"]).read_bytes(),
                    )
            plan["status"] = "APPLYING"
            atomic(folder / "plan.json", plan)
            # Save already refused every change except the forward-only ones,
            # so the recorded scope follows them and cannot be undone later.
            if plan["settings"]["monitoring"]["accounting"]:
                atomic(
                    self.control / "accounting-contract.json",
                    {
                        k: plan["settings"][k]
                        for k in ("vdom", "accounting_timezone", "expected_devid")
                    },
                )
            for row in plan["files"]:
                self.write_target(row, guarded(folder / "candidate", row["path"]).read_bytes())
            return plan

    def restore(self, identity):
        with self.lock:
            folder, plan = self.plan(identity)
            if plan["status"] not in ("APPLYING", "APPLIED", "FAILED"):
                raise Problem(
                    "rollback_unavailable",
                    "This plan has no applied configuration to restore.",
                    409,
                )
            for row in plan["files"]:
                if fingerprint(guarded(self.root, row["path"])) not in (
                    row["before"],
                    row["after"],
                ):
                    raise Problem(
                        "rollback_external_edit",
                        "An operator changed a managed file. Rollback will not overwrite it.",
                        409,
                    )
            for row in plan["files"]:
                if row["before"] is not None:
                    self.write_target(row, guarded(folder / "before", row["path"]).read_bytes())
                # Newly created files/volumes are retained for recovery, never deleted.
            # The files are again those of the configuration applied before this
            # plan, so that one is recorded as applied. The saved draft stays a
            # draft, shown as changes not applied, and its secrets stay bound to
            # the servers they were entered for.
            previous = plan["previous"]
            state = self.state()
            revision = state["revision"] + 1
            pending = load(self.secret_path, {})
            if pending and pending.get("revision") == state["revision"]:
                # The draft's write-only values move with it to the new revision.
                pending["revision"] = revision
                atomic(self.secret_path, pending)
            from .configuration import destination  # configuration imports this module

            # The server the stored mail password was entered for just now, for an
            # alert secrets file this plan leaves as it is. (The files are
            # already restored; this one only if the plan listed it.) When an
            # earlier release applied this plan, its Prepare could keep a password
            # entered for another server than the plan's, and the binding from
            # before the plan holds, unless this release has recorded one of its
            # own since (not one passed on from the binding the earlier release
            # left).
            held = fingerprint(self.root / NOTIFY_SECRET)
            own = mail_recorded(state) and not state.get("mail_inherited")
            was_for, was_inherited = self.mail_binding(state if own else previous, held)
            state.update(
                revision=revision,
                configured=previous["configured"],
                applied=previous.get("applied"),
                applied_revision=previous.get("applied_revision"),
            )
            # A first install's files are all kept, so its stored secrets are still
            # the ones entered for its servers. A later plan rolled back to those
            # kept files hands their binding back. The next apply clears this.
            retained = None
            if previous.get("applied") is None:
                if all(row["before"] is None for row in plan["files"]):
                    retained = plan["settings"]
                else:
                    retained = previous.get("retained")

            # A stored mail password counts as entered only for the mail server it
            # was entered for: the console does not send it to another, or let a
            # draft name another, until it is entered again. The alert secrets
            # file is either restored, with the server it had before this plan;
            # or created by this plan and kept, with this plan's password; or left
            # as it is, with the server it had just now. That server is recorded
            # when the restored configuration does not imply it (empty when
            # unknown), with the file it describes; the next apply clears the
            # record. A file an earlier release's plan created holds whatever
            # password its Prepare kept, not one checked for its server. The
            # record also keeps whether the binding is still one an earlier
            # release left.
            def mail(settings):
                return destination(settings, "smtp_password") if settings else None

            row = next((r for r in plan["files"] if r["path"] == NOTIFY_SECRET), None)
            if row is None:
                mail_for, inherited = was_for, was_inherited
            elif row["before"] is None:
                # Nothing was stored before the plan created the file.
                mail_for = mail(plan["settings"]) if plan.get("mail_checked") is True else None
                inherited = False
            else:
                mail_for, inherited = self.mail_binding(previous, row["before"])
            mail_for = list(mail_for or [])
            if mail_for == mail(state.get("applied") or retained):
                mail_for = None
            record_mail(state, held, state.get("applied_revision"), inherited)
            for key, value in (("retained", retained), ("mail_for", mail_for)):
                if value is None:
                    state.pop(key, None)
                else:
                    state[key] = value
            atomic(self.state_path, state)
            # Do not record a completed rollback before its configuration state
            # is durable. A failed state write keeps the plan recoverable.
            plan["status"] = "ROLLED_BACK"
            atomic(folder / "plan.json", plan)
            self.audit("configuration_rollback")
            return state

    def mail_entered_for(self, state, held):
        """The mail server the password in an alert secrets file was entered
        for (see `mail_binding`). None when unknown."""
        return self.mail_binding(state, held)[0]

    def mail_binding(self, state, held):
        """The mail server the password in an alert secrets file was entered
        for, and whether that is only the binding an earlier release left.

        ``held`` is the file's fingerprint. ``state`` binds the file an Apply or
        rollback of this release left, or the one there was when this release
        first prepared a plan (`mail_file`, for the applied revision
        `mail_revision`). Until then a state of an earlier release binds whatever
        file there is, as that release did: to the applied mail server. A binding
        this release passes on from it stays marked `mail_inherited`. After a
        downgrade, an earlier release that applied or rolled back since leaves a
        binding not known here. A file changed since was written by a plan whose
        Apply has not finished; that plan's Prepare (of this release) kept only a
        password entered for the plan's own mail server. None when unknown.
        """
        from .configuration import destination, stored_for  # it imports this module

        if "mail_file" not in state:
            return stored_for("smtp_password", state), True
        if not mail_recorded(state):
            return None, False
        if held == state["mail_file"]:
            return stored_for("smtp_password", state), bool(state.get("mail_inherited"))
        writer = None
        for path in (self.control / "plans").glob("*/plan.json"):
            try:
                plan = load(path, {})
                if (
                    plan["status"] in ("APPLYING", "APPLIED", "FAILED", "ROLLED_BACK")
                    and plan.get("mail_checked") is True
                    and isinstance(plan["settings"], dict)
                    and any(
                        row["path"] == NOTIFY_SECRET and row["after"] == held
                        for row in plan["files"]
                    )
                    and (writer is None or plan["created"] > writer["created"])
                ):
                    writer = plan
            except (OSError, ValueError, TypeError, KeyError):
                continue  # An unreadable plan names no server.
        if writer is None:
            return None, False
        inherited = writer.get("mail_inherited") is True
        return destination(writer["settings"], "smtp_password"), inherited

    def prune_plans(self, keep):
        """Delete all but the newest reviewed plans; ``keep`` and running ones stay.

        Each plan holds copies of the configuration and its secrets, so old
        ones must not pile up. The newest few remain for rollback.
        """
        root = self.control / "plans"
        folders = [
            p for p in root.iterdir() if p.is_dir() and re.fullmatch(r"[a-f0-9]{32}", p.name)
        ]
        folders.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for folder in folders[PLANS_KEPT:]:
            if folder.name == keep or load(folder / "plan.json", {}).get("status") == "APPLYING":
                continue
            shutil.rmtree(folder)

    def write_target(self, row, data):
        target = guarded(self.root, row["path"])
        # Directory mounts must be traversable by the existing nonroot service
        # users. The installation/control roots and host secret directory stay
        # private; individual secret binds retain their container-readable mode.
        missing = []
        parent = target.parent
        while not parent.exists() and parent != self.root:
            missing.append(parent)
            parent = parent.parent
        for parent in reversed(missing):
            parent.mkdir(mode=0o700 if parent.name == "secrets" else 0o755)
        atomic(target, data, mode=row["mode"])
        if hasattr(os, "geteuid") and os.geteuid() == 0 and row["uid"] is not None:
            os.chown(target, row["uid"], row["gid"])

    def complete(self, identity):
        with self.lock:
            folder, plan = self.plan(identity)
            state = self.state()
            state.update(
                configured=True, applied_revision=plan["revision"], applied=plan["settings"]
            )
            state.pop("retained", None)
            state.pop("mail_for", None)
            # The mail password now stored is the one this plan wrote or kept.
            record_mail(
                state,
                fingerprint(self.root / NOTIFY_SECRET),
                plan["revision"],
                plan.get("mail_inherited") is True,
            )
            plan["status"] = "APPLIED"
            atomic(folder / "plan.json", plan)
            atomic(self.state_path, state)
            # The apply has committed; a failed cleanup must not look like a failed apply.
            try:
                atomic(self.secret_path, {})
            except OSError as exc:
                report_failure("pending_secret_clear_failed", exc)
            try:
                self.prune_plans(identity)
            except OSError as exc:
                report_failure("plan_prune_failed", exc)
            self.audit(
                "configuration_applied",
                [row["path"] for row in plan["files"] if row["before"] != row["after"]],
            )
