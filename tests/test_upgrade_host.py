"""In-place upgrade of a web-managed installation, in a temporary layout.

A fake host records service operations; no systemd, Docker or real installation
is touched, and nothing runs as root.
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from management import install, upgrade  # noqa: E402


OLD_USAGE = "sha256:" + "1" * 64
OLD_SYSLOG = "sha256:" + "2" * 64


class FakeHost:
    """Docker as far as the upgrade sees it: image names, image IDs and containers.

    `references` is the image name Compose gives each service, `tags` maps image
    names to IDs, and `containers` holds the image ID each service runs. A
    build gives the service's image name a new ID.
    """

    def __init__(self, registry, fail=None, local=False):
        self.registry = registry
        self.fail = fail
        self.calls = []
        self.images = []
        self.defined = {"fortilens-usage", "fortilens-portal", "grafana"}
        self.active = {"fortilens-usage", "fortilens-portal", "grafana"}
        # A web installation names images after its project; a stack adopted
        # from the command line keeps `:local`.
        suffix = "local" if local else registry["project"]
        self.references = {
            "fortilens-usage": "fortilens-usage:" + suffix,
            "fortilens-portal": "fortilens-usage:" + suffix,
            "fortilens-syslog": "fortilens-syslog:" + suffix,
            "grafana": "grafana/grafana@sha256:" + "9" * 64,
        }
        self.tags = {
            "fortilens-usage:" + suffix: OLD_USAGE,
            "fortilens-syslog:" + suffix: OLD_SYSLOG,
        }
        self.containers = {
            s: self.tags.get(self.references[s]) for s in self.active if s in self.references
        }
        self.builds = 0
        # Health by service; "unhealthy" stays so whatever image runs.
        self.states = {}

    def _maybe_fail(self, name):
        # `fail` names one failure, or a list of failures that each happen once.
        pending = [self.fail] if isinstance(self.fail, str) else list(self.fail or [])
        if name in pending:
            pending.remove(name)
            self.fail = pending
            raise upgrade.UpgradeError(
                "The fortilens-usage service did not become healthy (unhealthy)."
            )

    def run(self, *args, **kwargs):
        self.calls.append(("run",) + args)

    def services(self):
        return set(self.defined)

    def running(self):
        return set(self.active)

    def image_reference(self, service):
        return self.references.get(service)

    def image_id(self, image):
        return self.tags.get(image, image if image in self.tags.values() else None)

    def image_exists(self, image):
        return self.image_id(image) is not None

    def tag(self, source, target):
        self.calls.append(("tag", source, target))
        if not self.image_exists(source):
            raise upgrade.UpgradeError("A host operation failed: docker image tag.")
        self.tags[target] = self.image_id(source)

    def image_tags(self, repository):
        self._maybe_fail("image_tags")
        names = sorted(set(self.images) | set(self.tags))
        return [image for image in names if image.startswith(repository + ":")]

    def untag(self, image):
        self.calls.append(("untag", image))
        self.tags.pop(image, None)

    def compose(self, *args, **kwargs):
        self.calls.append(("compose",) + args)
        if args[0] == "up":
            service = args[-1]
            if "--build" in args:
                self.builds += 1
                self.tags[self.references[service]] = "sha256:%064x" % (0xB00 + self.builds)
            self.containers[service] = self.tags[self.references[service]]

    def health(self, service):
        return self.states.get(service, "healthy")

    def wait_healthy(self, service):
        self.calls.append(("healthy", service))
        self._maybe_fail("healthy:" + service)
        if self.health(service) == "unhealthy":
            raise upgrade.UpgradeError(
                "The " + service + " service did not become healthy (unhealthy)."
            )

    def systemctl(self, *args):
        self.calls.append(("systemctl",) + args)

    def wait_web(self, access):
        self.calls.append(("web",))
        self._maybe_fail("web")

    def validate(self, prefix):
        self._maybe_fail("validate")

    def build_venv(self, prefix, requirements):
        target = Path(prefix) / "venv.new"
        target.mkdir()
        (target / "marker").write_text("new")
        return target


def owned_put(path, data, mode=0o600, uid=0, gid=0):
    return ORIGINAL_PUT(path, data, mode=mode, uid=os.getuid(), gid=os.getgid())


ORIGINAL_PUT = install.put


@unittest.skipUnless(hasattr(os, "getuid"), "POSIX ownership is required")
class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.prefix, self.control, self.stack = (
            self.tmp / "opt",
            self.tmp / "control",
            self.tmp / "stack",
        )
        names = install.source_files(ROOT)
        for name in names:
            target = self.prefix / "src" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, target)
        # The installed version differs in one management file and in service code.
        (self.prefix / "src/management/app.py").write_text("# previous version\n")
        self.old_meta = {
            "data": "/var/lib/fortilens",
            "origin": "http://127.0.0.1:3030",
            "source": install.source_files(self.prefix / "src"),
        }
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        (self.prefix / "venv").mkdir()
        (self.prefix / "venv/marker").write_text("old")
        (self.stack / "usage").mkdir(parents=True)
        for relative, origin in upgrade.STACK_CODE.items():
            if relative.startswith("usage/"):
                (self.stack / relative).write_bytes((ROOT / origin).read_bytes())
        (self.stack / "usage/usage_service.py").write_text("# previous worker\n")
        self.control.mkdir()
        self.registry = {
            "installation": str(self.stack),
            "control": str(self.control),
            "project": "fortilens-test",
            "compose_file": "compose.yaml",
            "management_port": 3030,
        }
        registry_file = self.tmp / "registry.json"
        registry_file.write_text(json.dumps(self.registry))
        unit = self.tmp / "web.service"
        unit.write_text(
            "ExecStart=/opt/fortilens/venv/bin/python -m management.app --host 127.0.0.1 --port 3030\n"
        )
        for patch in (
            mock.patch.object(upgrade, "REGISTRY", str(registry_file)),
            mock.patch.object(upgrade, "WEB_UNIT", str(unit)),
            mock.patch.object(upgrade.install, "put", owned_put),
            mock.patch.object(upgrade.os, "geteuid", lambda: 0),
            mock.patch.object(upgrade, "MIN_FREE", 0),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def journal(self):
        return json.loads(upgrade.journal_path(self.control).read_text())

    def test_upgrade_replaces_source_and_service_code_then_records_completion(self):
        host = FakeHost(self.registry)
        upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_bytes(),
            (ROOT / "management/app.py").read_bytes(),
        )
        self.assertEqual(
            (self.stack / "usage/usage_service.py").read_bytes(),
            (ROOT / "portable/usage_service.py").read_bytes(),
        )
        self.assertEqual(
            json.loads((self.prefix / "installation.json").read_text())["source"],
            install.source_files(ROOT),
        )
        journal = self.journal()
        self.assertEqual(
            (journal["status"], journal["stack"]), ("COMPLETE", ["usage/usage_service.py"])
        )
        # Only the worker is rebuilt; the portal shares its image and is recreated after it.
        compose = [c for c in host.calls if c[0] == "compose"]
        self.assertEqual(
            compose,
            [
                (
                    "compose",
                    "up",
                    "-d",
                    "--no-deps",
                    "--build",
                    "--force-recreate",
                    "fortilens-usage",
                ),
                ("compose", "up", "-d", "--no-deps", "--force-recreate", "fortilens-portal"),
            ],
        )
        # The image the worker ran is kept under the backup name and recorded.
        self.assertEqual(
            host.tags["fortilens-usage:fortilens-test-pre-" + journal["id"]], OLD_USAGE
        )
        self.assertEqual(
            journal["images"],
            {"usage": {"image": "fortilens-usage:fortilens-test", "id": OLD_USAGE}},
        )
        self.assertNotEqual(host.containers["fortilens-usage"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-portal"], host.containers["fortilens-usage"])
        stops = host.calls.index(("systemctl", "stop", "fortilens-web", "fortilens-helper"))
        self.assertLess(
            stops, host.calls.index(("systemctl", "start", "fortilens-helper", "fortilens-web"))
        )
        # Unchanged requirements keep the existing environment.
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertIsNone(upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry)))

    def test_only_the_latest_previous_image_is_kept(self):
        host = FakeHost(self.registry)
        host.images = [
            "fortilens-usage:fortilens-test",
            "fortilens-usage:fortilens-test-pre-20261106T144001Z",
            "fortilens-usage:fortilens-test-pre-20261109T124405Z",
            "fortilens-syslog:fortilens-test-pre-20261106T144001Z",
            # Not this project's, or not an upgrade copy: never touched.
            "fortilens-usage:another-project-pre-20261106T144001Z",
            "fortilens-usage:fortilens-test-pre-manual",
            "fortilens-usage:local",
        ]
        journal = upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        older = [
            "fortilens-syslog:fortilens-test-pre-20261106T144001Z",
            "fortilens-usage:fortilens-test-pre-20261106T144001Z",
            "fortilens-usage:fortilens-test-pre-20261109T124405Z",
        ]
        self.assertEqual([c[1] for c in host.calls if c[0] == "untag"], older)
        # The copy this upgrade can roll back to stays.
        host.images.append("fortilens-usage:fortilens-test-pre-" + journal["id"])
        self.assertEqual(
            upgrade.prune_previous_images(host, "fortilens-test", journal["id"]), older
        )

    def test_a_failure_while_tidying_images_does_not_fail_the_upgrade(self):
        host = FakeHost(self.registry, fail="image_tags")
        journal = upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual(journal["status"], "COMPLETE")
        self.assertEqual(self.journal()["status"], "COMPLETE")

    def test_failed_service_restores_previous_source_code_and_image(self):
        host = FakeHost(self.registry, fail="healthy:fortilens-usage")
        with self.assertRaises(SystemExit) as raised:
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertIn("previous version was restored", str(raised.exception))
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )
        self.assertEqual((self.stack / "usage/usage_service.py").read_text(), "# previous worker\n")
        self.assertEqual(json.loads((self.prefix / "installation.json").read_text()), self.old_meta)
        journal = self.journal()
        self.assertEqual((journal["status"], journal["failed_step"]), ("FAILED", "services"))
        self.assertIn(("tag", OLD_USAGE, "fortilens-usage:fortilens-test"), host.calls)
        self.assertEqual(host.tags["fortilens-usage:fortilens-test"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-usage"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-portal"], OLD_USAGE)
        self.assertEqual(host.calls[-1], ("web",))

    def test_an_adopted_stack_keeps_and_restores_its_local_image(self):
        host = FakeHost(self.registry, fail="healthy:fortilens-usage", local=True)
        with self.assertRaisesRegex(SystemExit, "previous version was restored"):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        label = self.journal()["id"]
        self.assertEqual(host.tags["fortilens-usage:fortilens-test-pre-" + label], OLD_USAGE)
        # The build moved `:local` to the new image; the restore moves it back.
        self.assertEqual(host.tags["fortilens-usage:local"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-usage"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-portal"], OLD_USAGE)

    def test_a_rollback_returns_an_adopted_stack_to_its_previous_image(self):
        host = FakeHost(self.registry, local=True)
        upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertNotEqual(host.containers["fortilens-usage"], OLD_USAGE)
        upgrade.rollback(self.prefix, host=host)
        self.assertEqual(host.tags["fortilens-usage:local"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-usage"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-portal"], OLD_USAGE)

    def test_an_image_that_cannot_be_found_refuses_the_upgrade_before_any_change(self):
        for missing in ("name", "image"):
            host = FakeHost(self.registry, local=True)
            if missing == "name":
                del host.references["fortilens-usage"]
            else:
                del host.tags["fortilens-usage:local"]
            with self.subTest(missing=missing):
                with self.assertRaisesRegex(SystemExit, "Nothing was changed"):
                    upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
                self.assertEqual(
                    (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
                )
                self.assertFalse((self.control / "upgrades").exists())
                self.assertFalse([c for c in host.calls if c[0] in ("compose", "tag")])

    def test_a_journal_from_an_earlier_version_restores_the_project_image(self):
        host = FakeHost(self.registry)
        upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        journal = self.journal()
        del journal["images"]
        upgrade.write_journal(self.control, journal)
        upgrade.rollback(self.prefix, host=host)
        self.assertEqual(host.tags["fortilens-usage:fortilens-test"], OLD_USAGE)
        self.assertEqual(host.containers["fortilens-usage"], OLD_USAGE)

    def test_changed_requirements_swap_the_environment_and_rollback_returns_it(self):
        (self.prefix / "src/management/requirements.txt").write_text("fastapi==0.0.1\n")
        self.old_meta["source"] = install.source_files(self.prefix / "src")
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry), now=1_800_000_000)
        self.assertEqual((self.prefix / "venv/marker").read_text(), "new")
        self.assertTrue(self.journal()["venv_swapped"])
        upgrade.rollback(self.prefix, host=FakeHost(self.registry))
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertEqual(
            (self.prefix / "src/management/requirements.txt").read_text(), "fastapi==0.0.1\n"
        )
        self.assertEqual((self.stack / "usage/usage_service.py").read_text(), "# previous worker\n")
        self.assertEqual(self.journal()["status"], "ROLLED_BACK")
        with self.assertRaises(SystemExit):
            upgrade.rollback(self.prefix, host=FakeHost(self.registry))

    def test_failure_before_the_environment_swap_keeps_the_current_environment(self):
        (self.prefix / "venv.previous").mkdir()
        (self.prefix / "venv.previous/marker").write_text("older upgrade")
        (self.prefix / "src/management/requirements.txt").write_text("fastapi==0.0.1\n")
        self.old_meta["source"] = install.source_files(self.prefix / "src")
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        host = FakeHost(self.registry)
        host.build_venv = mock.Mock(
            side_effect=upgrade.UpgradeError("A host operation failed: pip.")
        )
        with self.assertRaises(SystemExit):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertEqual(self.journal()["status"], "FAILED")
        # No service was rebuilt, so the restore recreates none.
        self.assertFalse(self.compose_calls(host))

    def test_a_failed_restore_still_starts_management(self):
        started = ("run", "systemctl", "start", "fortilens-helper", "fortilens-web")
        host = FakeHost(self.registry, fail=["healthy:fortilens-usage", "healthy:fortilens-usage"])
        with self.assertRaisesRegex(SystemExit, "automatic restore did not finish"):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual(host.calls[-1], started)
        self.assertEqual(self.journal()["status"], "APPLYING")
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )
        # The same for a rollback that fails.
        host = FakeHost(self.registry, fail="healthy:fortilens-usage")
        with self.assertRaises(SystemExit):
            upgrade.rollback(self.prefix, host=host)
        self.assertEqual(host.calls[-1], started)
        self.assertEqual(self.journal()["status"], "APPLYING")

    def test_a_service_unhealthy_before_the_upgrade_does_not_fail_the_restore(self):
        host = FakeHost(self.registry)
        host.states["fortilens-portal"] = "unhealthy"
        with (
            mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            self.assertRaisesRegex(SystemExit, "previous version was restored"),
        ):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        journal = self.journal()
        self.assertEqual(
            (journal["status"], journal["unhealthy"]), ("FAILED", ["fortilens-portal"])
        )
        self.assertEqual(host.containers["fortilens-portal"], OLD_USAGE)
        self.assertIn("Not waiting for fortilens-portal", output.getvalue())
        self.assertEqual(host.calls[-1], ("web",))

    def test_an_interruption_during_the_environment_swap_returns_the_previous_one(self):
        (self.prefix / "src/management/requirements.txt").write_text("fastapi==0.0.1\n")
        self.old_meta["source"] = install.source_files(self.prefix / "src")
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        rename = Path.rename

        def interrupted(path, target):
            moved = rename(path, target)
            if path.name == "venv":
                raise KeyboardInterrupt
            return moved

        with (
            mock.patch.object(Path, "rename", interrupted),
            self.assertRaisesRegex(SystemExit, "Upgrade cancelled"),
        ):
            upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry), now=1_800_000_000)
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertFalse((self.prefix / "venv.new").exists())
        self.assertEqual(self.journal()["status"], "FAILED")

    def test_an_interrupted_upgrade_is_rolled_back_from_its_applying_record(self):
        # The process ends during the environment swap and nothing restores it.
        # An earlier version recorded the swap only after the first rename.
        (self.prefix / "src/management/requirements.txt").write_text("fastapi==0.0.1\n")
        self.old_meta["source"] = install.source_files(self.prefix / "src")
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        rename = Path.rename

        def killed(path, target):
            moved = rename(path, target)
            if path.name == "venv":
                raise KeyboardInterrupt
            return moved

        with (
            mock.patch.object(Path, "rename", killed),
            mock.patch.object(upgrade, "restore", side_effect=KeyboardInterrupt),
            self.assertRaisesRegex(SystemExit, "automatic restore did not finish"),
        ):
            upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry), now=1_800_000_000)
        journal = self.journal()
        self.assertEqual((journal["status"], journal["step"]), ("APPLYING", "management"))
        del journal["venv_swapped"]
        upgrade.write_journal(self.control, journal)
        self.assertFalse((self.prefix / "venv").exists())
        host = FakeHost(self.registry)
        upgrade.rollback(self.prefix, host=host)
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )
        self.assertEqual((self.stack / "usage/usage_service.py").read_text(), "# previous worker\n")
        self.assertEqual(self.journal()["status"], "ROLLED_BACK")
        # Services were never rebuilt, so none is recreated.
        self.assertFalse(self.compose_calls(host))
        self.assertEqual(host.calls[-1], ("web",))

    def assert_previous_management_restored(self, host):
        journal = self.journal()
        self.assertEqual((journal["status"], journal["failed_step"]), ("FAILED", "management"))
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )
        self.assertEqual(json.loads((self.prefix / "installation.json").read_text()), self.old_meta)
        self.assertEqual((self.prefix / "venv/marker").read_text(), "old")
        self.assertFalse((self.prefix / "venv.new").exists())
        # The failure came before the services, so none was rebuilt or recreated.
        self.assertEqual((self.stack / "usage/usage_service.py").read_text(), "# previous worker\n")
        self.assertFalse(self.compose_calls(host))
        self.assertEqual(
            host.calls[-2:],
            [("systemctl", "start", "fortilens-helper", "fortilens-web"), ("web",)],
        )

    def test_a_new_environment_that_cannot_read_the_configuration_is_swapped_back(self):
        (self.prefix / "src/management/requirements.txt").write_text("fastapi==0.0.1\n")
        self.old_meta["source"] = install.source_files(self.prefix / "src")
        (self.prefix / "installation.json").write_text(json.dumps(self.old_meta))
        host = FakeHost(self.registry, fail="validate")
        with self.assertRaisesRegex(SystemExit, "previous version was restored"):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertTrue(self.journal()["venv_swapped"])
        self.assertFalse((self.prefix / "venv.previous").exists())
        self.assert_previous_management_restored(host)
        # The new version never started.
        self.assertEqual([c for c in host.calls if c == ("web",)], [("web",)])

    def test_a_new_console_that_does_not_answer_is_replaced_by_the_previous_one(self):
        host = FakeHost(self.registry, fail="web")
        with self.assertRaisesRegex(SystemExit, "previous version was restored"):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assert_previous_management_restored(host)
        # The new console was started and checked, then stopped for the restore.
        stop = ("run", "systemctl", "stop", "fortilens-web", "fortilens-helper")
        self.assertLess(host.calls.index(("web",)), host.calls.index(stop))

    def test_a_restore_whose_console_does_not_answer_is_finished_by_a_rollback(self):
        host = FakeHost(self.registry, fail=["web", "web"])
        with self.assertRaisesRegex(SystemExit, "automatic restore did not finish"):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual(self.journal()["status"], "APPLYING")
        with self.assertRaisesRegex(SystemExit, "interrupted"):
            upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry))
        host = FakeHost(self.registry)
        upgrade.rollback(self.prefix, host=host)
        self.assertEqual(self.journal()["status"], "ROLLED_BACK")
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )
        self.assertEqual(json.loads((self.prefix / "installation.json").read_text()), self.old_meta)
        self.assertFalse(self.compose_calls(host))
        self.assertEqual(host.calls[-1], ("web",))

    def test_interrupted_upgrade_or_running_deployment_blocks_a_new_upgrade(self):
        (self.control / "upgrades").mkdir()
        upgrade.journal_path(self.control).write_text(
            json.dumps({"id": "20270115T080000Z", "status": "APPLYING", "stack": []})
        )
        with self.assertRaisesRegex(SystemExit, "interrupted"):
            upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry))
        upgrade.journal_path(self.control).unlink()
        (self.control / "plans/abc").mkdir(parents=True)
        (self.control / "plans/abc/plan.json").write_text(json.dumps({"status": "APPLYING"}))
        with self.assertRaisesRegex(SystemExit, "deployment is running"):
            upgrade.upgrade(ROOT, self.prefix, host=FakeHost(self.registry))
        self.assertEqual(
            (self.prefix / "src/management/app.py").read_text(), "# previous version\n"
        )

    def stopped_receiver(self):
        """A native syslog receiver that is defined in the stack but stopped."""
        (self.stack / "syslog").mkdir()
        for relative, origin in upgrade.STACK_CODE.items():
            if relative.startswith("syslog/"):
                (self.stack / relative).write_bytes((ROOT / origin).read_bytes())
        (self.stack / "syslog/syslog_receiver.py").write_text("# previous receiver\n")
        return self.host_with_receiver()

    def host_with_receiver(self):
        host = FakeHost(self.registry)
        host.defined.add("fortilens-syslog")
        return host

    def compose_calls(self, host):
        return [c for c in host.calls if c[0] == "compose"]

    def test_a_stopped_service_gets_the_new_code_but_stays_stopped(self):
        host = self.stopped_receiver()
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertIn(
            "refreshed services: usage. New code only, still stopped: syslog.",
            output.getvalue(),
        )
        self.assertEqual(
            (self.stack / "syslog/syslog_receiver.py").read_bytes(),
            (ROOT / "portable/syslog_receiver.py").read_bytes(),
        )
        self.assertEqual(
            self.journal()["running"], ["fortilens-portal", "fortilens-usage", "grafana"]
        )
        self.assertEqual(
            self.compose_calls(host),
            [
                (
                    "compose",
                    "up",
                    "-d",
                    "--no-deps",
                    "--build",
                    "--force-recreate",
                    "fortilens-usage",
                ),
                ("compose", "up", "-d", "--no-deps", "--force-recreate", "fortilens-portal"),
            ],
        )

    def test_a_rollback_starts_only_the_services_that_were_running(self):
        upgrade.upgrade(ROOT, self.prefix, host=self.stopped_receiver(), now=1_800_000_000)
        host = self.host_with_receiver()
        upgrade.rollback(self.prefix, host=host)
        self.assertEqual(
            (self.stack / "syslog/syslog_receiver.py").read_text(), "# previous receiver\n"
        )
        self.assertEqual(
            self.compose_calls(host),
            [
                ("compose", "up", "-d", "--no-deps", "--force-recreate", "fortilens-usage"),
                ("compose", "up", "-d", "--no-deps", "--force-recreate", "fortilens-portal"),
            ],
        )

    def test_a_failed_upgrade_restarts_only_the_services_that_were_running(self):
        host = self.stopped_receiver()
        host.fail = "healthy:fortilens-usage"
        with self.assertRaises(SystemExit):
            upgrade.upgrade(ROOT, self.prefix, host=host, now=1_800_000_000)
        self.assertEqual(self.journal()["status"], "FAILED")
        self.assertEqual(
            (self.stack / "syslog/syslog_receiver.py").read_text(), "# previous receiver\n"
        )
        self.assertFalse([c for c in self.compose_calls(host) if "fortilens-syslog" in c])

    def test_a_rollback_without_a_recorded_state_keeps_stopped_services_stopped(self):
        # Journals written before an upgrade recorded which services were running.
        upgrade.upgrade(ROOT, self.prefix, host=self.stopped_receiver(), now=1_800_000_000)
        journal = self.journal()
        del journal["running"]
        upgrade.write_journal(self.control, journal)
        host = self.host_with_receiver()
        upgrade.rollback(self.prefix, host=host)
        self.assertFalse([c for c in self.compose_calls(host) if "fortilens-syslog" in c])
        self.assertIn(
            ("compose", "up", "-d", "--no-deps", "--force-recreate", "fortilens-usage"),
            self.compose_calls(host),
        )

    def test_services_that_are_not_deployed_are_never_added(self):
        changes = upgrade.stack_changes(ROOT, self.stack)
        self.assertEqual(changes, ["usage/usage_service.py"])
        self.assertFalse((self.stack / "syslog").exists())

    def test_a_deployed_service_receives_a_file_a_newer_version_added(self):
        # An installation from before alerts has no notifications.py; its image
        # build needs it, so the upgrade adds it with the Dockerfile's mode.
        (self.stack / "usage/notifications.py").unlink()
        changes = upgrade.stack_changes(ROOT, self.stack)
        self.assertIn("usage/notifications.py", changes)
        self.assertNotIn("syslog/syslog_receiver.py", changes)
        with mock.patch.object(upgrade.install, "put") as put:
            upgrade.copy_like(self.stack / "usage/notifications.py", b"code")
        mode = (self.stack / "usage/Dockerfile").stat().st_mode & 0o777
        self.assertEqual(put.call_args.kwargs["mode"], mode)
        # The whole upgrade backs up only files that existed, then adds the new one.
        journal = upgrade.upgrade(
            ROOT, self.prefix, host=FakeHost(self.registry), now=1_800_000_000
        )
        self.assertIn("usage/notifications.py", journal["stack"])
        self.assertEqual(
            (self.stack / "usage/notifications.py").read_bytes(),
            (ROOT / "portable/notifications.py").read_bytes(),
        )

    def test_installer_points_existing_installations_to_the_upgrade(self):
        text = (ROOT / "management/install.py").read_text()
        self.assertIn("--upgrade", text)
        self.assertIn("upgrade.py", install.source_files(ROOT).__repr__())


if __name__ == "__main__":
    unittest.main()
