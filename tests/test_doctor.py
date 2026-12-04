"""Readiness must distinguish missing data, probe failures and auth boundaries."""

import contextlib
from copy import deepcopy
import importlib.util
import io
import json
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("doctor", ROOT / "portable/doctor.py")
doctor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doctor)
NOW = 1800000000
CONFIG = {
    "fortigate_host": "fw.example.test",
    "api_port": 8443,
    "vdom": "Office",
    "sla": "ISP_Health",
    "wan_interfaces": ["uplink.100"],
    "api_ca_file": "",
    "api_tls_verify": True,
}


def point(metric, value=1, age=10, **labels):
    return {
        "metric": {"__name__": metric, "job": "fortigate", "instance": "fw.example.test", **labels},
        "values": [[NOW - age, str(value)]],
    }


def healthy_points():
    return [
        point("up"),
        point("probe_success"),
        point(
            "fortigate_virtual_wan_status",
            0,
            vdom="Office",
            sla="ISP_Health",
            interface="uplink.100",
            state="up",
        ),
        point("fortigate_interface_link_up", 0, name="uplink.100"),
    ]


class FakeRequest:
    def __init__(self, points=None, logs=1):
        self.points = healthy_points() if points is None else points
        self.logs = logs
        self.calls = []

    def __call__(self, p, c, route, method="GET", body=None, timeout=5):
        self.calls.append((route, method, body))
        if route == "/api/health":
            return {"database": "ok"}
        if route.endswith("/health"):
            return {"status": "OK"}
        if route.startswith("/api/datasources/proxy/"):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(route).query)["query"][0]
            assert "[600s]" in query and 'instance="fw.example.test"' in query
            return {"status": "success", "data": {"resultType": "matrix", "result": self.points}}
        if route == "/api/ds/query":
            assert method == "POST" and "count_over_time" in body["queries"][0]["expr"]
            frames = (
                []
                if self.logs is None
                else [
                    {
                        "schema": {"fields": [{"type": "time"}, {"type": "number"}]},
                        "data": {"values": [[NOW * 1000], [self.logs]]},
                    }
                ]
            )
            return {"results": {"A": {"status": 200, "frames": frames}}}
        raise AssertionError("Unexpected or mutating request: " + route)


def docker_result():
    rows = [
        {"Name": "test-" + name + "-1", "Service": name, "State": "running", "Health": ""}
        for name in doctor.SERVICES
    ]
    return subprocess.CompletedProcess([], 0, "\n".join(json.dumps(x) for x in rows), "")


class DoctorTests(unittest.TestCase):
    def test_accounting_checks_report_processing_without_certifying_traffic_coverage(self):
        details = {
            "last_attempt": NOW - 10,
            "last_poll_ok": True,
            "processing_lag_seconds": 5,
            "inventory_available": True,
            "source_identity_bound": True,
            "loki_timestamps_at_receipt": True,
            "last_delivery_ns": (NOW - 20) * 10**9,
        }
        checks = doctor.accounting_checks(details, NOW, 300)
        self.assertTrue(all(x["status"] == "PASS" for x in checks))
        details.update(
            inventory_available=False,
            inventory_error="api_http_403",
            parser_rejections=2,
            processing_lag_seconds=900,
        )
        checks = doctor.accounting_checks(details, NOW, 300)
        self.assertEqual(
            next(x for x in checks if x["id"] == "accounting_inventory_permissions")["status"],
            "FAIL",
        )
        self.assertEqual(next(x for x in checks if x["id"] == "accounting_lag")["status"], "WARN")
        self.assertNotIn("SECRET", json.dumps(checks))

    def processing(self, **values):
        return {
            "last_attempt": NOW - 10,
            "last_poll_ok": True,
            "processing_lag_seconds": 5,
            "inventory_available": True,
            "source_identity_bound": True,
            "loki_timestamps_at_receipt": True,
            "last_delivery_ns": (NOW - 20) * 10**9,
            **values,
        }

    def accounting(self, details):
        return {x["id"]: x for x in doctor.accounting_checks(details, NOW, 300)}

    def test_logs_only_from_another_fortigate_or_vdom_are_named(self):
        # After a replacement or an HA failover, the unit logs another serial.
        details = self.processing(
            in_scope_records=500,
            unscoped_records=40,
            last_in_scope_ns=(NOW - 7200) * 10**9,
            last_unscoped_ns=(NOW - 20) * 10**9,
            last_unscoped_devid="FG-REPLACEMENT",
            last_unscoped_vd="root",
        )
        checks = self.accounting(details)
        item = checks["accounting_scope"]
        self.assertEqual((item["status"], item["code"]), ("WARN", "accounting_source_mismatch"))
        self.assertIn("(serial FG-REPLACEMENT, VDOM root)", item["message"])
        self.assertIn("reviewed migration", item["action"])
        self.assertEqual(checks["accounting_delivery"]["status"], "PASS")
        details.update(in_scope_records=0, last_in_scope_ns=None, last_unscoped_devid="bad id")
        details["last_unscoped_vd"] = "guest"
        item = self.accounting(details)["accounting_scope"]
        self.assertEqual(item["status"], "WARN")
        self.assertIn("(VDOM guest)", item["message"])
        self.assertNotIn("bad id", json.dumps(item))
        # Logs from the configured FortiGate within the hour pass; others are noted.
        details["last_in_scope_ns"] = (NOW - 600) * 10**9
        item = self.accounting(details)["accounting_scope"]
        self.assertEqual((item["status"], item["code"]), ("PASS", "accounting_scope_ok"))
        self.assertIn("40 record(s) from another FortiGate or VDOM", item["message"])
        # Not checked without these counts, or while no log is arriving.
        self.assertNotIn("accounting_scope", self.accounting(self.processing()))
        details.update(last_delivery_ns=(NOW - 7200) * 10**9, last_in_scope_ns=None)
        self.assertNotIn("accounting_scope", self.accounting(details))

    def test_the_last_engine_error_is_shown_and_the_storage_limit_fails(self):
        details = self.processing(last_poll_ok=False, last_error="accounting_storage_limit")
        poll = self.accounting(details)["accounting_poll"]
        self.assertEqual((poll["status"], poll["code"]), ("FAIL", "accounting_storage_limit"))
        self.assertIn("Accounting Database Limit", poll["action"])
        details["last_error"] = "timeout"
        poll = self.accounting(details)["accounting_poll"]
        self.assertEqual(poll["status"], "WARN")
        self.assertIn("Last error: timeout.", poll["message"])
        for error in ("not_started", "SECRET with spaces", None):
            details["last_error"] = error
            poll = self.accounting(details)["accounting_poll"]
            self.assertNotIn("Last error", poll["message"])

    def test_reporting_auth_failure_is_not_fortigate_auth_failure(self):
        config = {**CONFIG, "accounting_enabled": True}

        def reject(*args):
            raise urllib.error.HTTPError("http://local/", 401, "SECRET", {}, None)

        with patch.object(doctor.subprocess, "run", return_value=docker_result()):
            result = doctor.run(
                Path("/test"),
                config,
                FakeRequest(),
                lambda p, *a: ["docker", *a],
                "fm-prometheus",
                "fm-loki",
                now=NOW,
                usage_request=reject,
            )
        self.assertEqual(self.item(result, "accounting_api")["code"], "accounting_auth_rejected")
        self.assertEqual(self.item(result, "fortigate_api")["status"], "PASS")
        self.assertNotIn("SECRET", json.dumps(result))

    def run_report(self, request=None, **kwargs):
        with (
            patch.object(doctor.subprocess, "run", return_value=docker_result()) as run,
            patch.object(doctor, "api_check") as api,
        ):
            r = doctor.run(
                Path("/test"),
                CONFIG,
                request or FakeRequest(),
                lambda p, *a: ["docker", "compose", *a],
                "fm-prometheus",
                "fm-loki",
                now=NOW,
                **kwargs,
            )
            self.assertEqual(
                run.call_args.args[0], ["docker", "compose", "ps", "--all", "--format", "json"]
            )
            if not kwargs.get("direct_api"):
                api.assert_not_called()
            return r

    def item(self, report, name):
        return next(x for x in report["checks"] if x["id"] == name)

    def test_an_unbound_source_explains_what_binding_changes(self):
        details = {
            "last_attempt": NOW - 10,
            "last_poll_ok": True,
            "processing_lag_seconds": 5,
            "inventory_available": True,
            "source_identity_bound": False,
            "loki_timestamps_at_receipt": True,
            "last_delivery_ns": (NOW - 20) * 10**9,
        }
        item = next(
            x for x in doctor.accounting_checks(details, NOW, 300) if x["id"] == "accounting_source"
        )
        self.assertEqual((item["status"], item["code"]), ("WARN", "accounting_source_unavailable"))
        self.assertIn("any other FortiGate", item["message"])
        self.assertIn("Test Connection", item["action"])
        self.assertIn("HA cluster", item["action"])

    def test_deliberate_choices_are_info_and_keep_the_overall_status(self):
        r = self.run_report(probe_exclusions=["System/SensorInfo"])
        self.assertEqual(self.item(r, "exporter_probe_policy")["status"], "INFO")
        self.assertEqual(r["status"], "PASS")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(doctor.print_report(r), 0)
        self.assertIn(
            "[Note] Not collected, as chosen in Settings: System/SensorInfo.", output.getvalue()
        )
        r = self.run_report(probe_exclusions=["System/SensorInfo", "Custom/Endpoint"])
        self.assertEqual(self.item(r, "exporter_probe_policy")["status"], "WARN")
        self.assertEqual(r["status"], "WARN")
        services = [doctor.check("service:alloy", "INFO", "alloy: noted", "service_state")]
        with patch.object(doctor.subprocess, "run", return_value=docker_result()):
            r = doctor.run(
                Path("/test"),
                CONFIG,
                FakeRequest(),
                lambda p, *a: ["docker", *a],
                "fm-prometheus",
                "fm-loki",
                now=NOW,
                service_reader=lambda *a: services,
            )
        self.assertEqual(self.item(r, "service:alloy")["status"], "INFO")

    def test_received_zero_wan_state_is_data_not_collection_failure(self):
        fake = FakeRequest()
        r = self.run_report(fake)
        self.assertEqual(r["status"], "PASS")
        self.assertTrue(r["read_only"])
        self.assertFalse(r["direct_api_requested"])
        for route, method, _ in fake.calls:
            self.assertTrue(method == "GET" or route == "/api/ds/query")

    def test_missing_data_and_quiet_logs_remain_unknown(self):
        r = self.run_report(FakeRequest([], None))
        self.assertEqual(r["status"], "UNKNOWN")
        self.assertEqual(self.item(r, "fortigate_api")["status"], "UNKNOWN")
        self.assertEqual(self.item(r, "recent_logs")["code"], "logs_not_observed")
        self.assertFalse(any(x["status"] == "FAIL" for x in r["checks"]))

    def test_old_samples_do_not_pass_using_query_evaluation_time(self):
        points = healthy_points()
        for row in points:
            row["values"][0][0] = NOW - 450
        r = self.run_report(FakeRequest(points))
        for name in ["fortigate_scrape", "fortigate_api", "sla_metrics", "interface_metrics"]:
            self.assertEqual(self.item(r, name)["code"], "metrics_stale")

    def test_probe_failure_is_not_misdiagnosed_as_bad_token(self):
        points = healthy_points()
        points[1]["values"][0][1] = "0"
        r = self.run_report(FakeRequest(points))
        self.assertEqual(r["status"], "FAIL")
        self.assertEqual(self.item(r, "fortigate_scrape")["status"], "PASS")
        self.assertEqual(self.item(r, "fortigate_api")["code"], "probe_failed")
        self.assertNotIn("api_auth_rejected", json.dumps(r))

    def test_probe_success_before_failed_scrape_does_not_claim_api_ready(self):
        points = healthy_points()
        points[0]["values"][0][1] = "0"
        r = self.run_report(FakeRequest(points))
        self.assertEqual(self.item(r, "fortigate_api")["code"], "probe_not_current")

    def test_wrong_vdom_or_partial_interfaces_do_not_mean_wan_down(self):
        points = healthy_points()
        points[2]["metric"]["vdom"] = "Other"
        points[3]["metric"]["name"] = "differentPort"
        r = self.run_report(FakeRequest(points))
        self.assertEqual(self.item(r, "sla_metrics")["status"], "UNKNOWN")
        self.assertEqual(self.item(r, "interface_metrics")["status"], "WARN")

    def test_future_timestamps_are_not_fresh_evidence(self):
        points = healthy_points()
        points[1]["values"][0][0] = NOW + 600
        r = self.run_report(FakeRequest(points))
        self.assertEqual(self.item(r, "fortigate_api")["code"], "clock_skew")

    def test_grafana_auth_does_not_become_fortigate_auth_and_hides_body(self):
        def rejected(*args, **kwargs):
            raise urllib.error.HTTPError(
                "http://grafana/", 401, "SECRET_IN_REASON", {}, io.BytesIO(b"SECRET_IN_BODY")
            )

        r = self.run_report(rejected)
        self.assertEqual(self.item(r, "grafana")["code"], "grafana_auth_rejected")
        self.assertEqual(self.item(r, "fortigate_api")["status"], "UNKNOWN")
        self.assertNotIn("SECRET", json.dumps(r))

    def test_docker_not_accessible_does_not_claim_services_stopped(self):
        with patch.object(doctor.subprocess, "run", side_effect=FileNotFoundError("SECRET")):
            checks = doctor.service_checks(Path("/test"), lambda p, *a: ["docker", *a])
        self.assertTrue(all(x["status"] == "UNKNOWN" for x in checks))
        self.assertNotIn("SECRET", json.dumps(checks))

    def test_stopped_and_missing_services_are_reported(self):
        result = docker_result()
        rows = [json.loads(x) for x in result.stdout.splitlines()]
        rows[0]["State"] = "restarting"
        rows = rows[:-1]
        result.stdout = json.dumps(rows)
        with patch.object(doctor.subprocess, "run", return_value=result):
            checks = doctor.service_checks(Path("/test"), lambda p, *a: ["docker", *a])
        self.assertEqual(checks[0]["code"], "service_not_ready")
        self.assertEqual(checks[-1]["code"], "service_missing")

    def test_services_are_found_under_the_project_that_runs_the_compose_file(self):
        # A web-managed or adopted stack runs under its own Compose project name.
        empty = subprocess.CompletedProcess([], 0, "", "")

        def docker(projects):
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                if command[:2] == ["docker", "ps"]:
                    return subprocess.CompletedProcess([], 0, "\n".join(projects), "")
                return (
                    docker_result()
                    if "-p" in command
                    and command[command.index("-p") + 1] == "fortilens-registered"
                    else empty
                )

            return run, calls

        path = Path("/test")
        run, calls = docker(["fortilens-registered"] * 3)
        with patch.object(doctor.subprocess, "run", side_effect=run):
            checks = doctor.service_checks(
                path, lambda p, *a: ["docker", "compose", "-p", "forti-monitor-derived", *a]
            )
        self.assertTrue(all(x["code"] == "service_running" for x in checks), checks)
        self.assertEqual(calls[1][:4], ["docker", "ps", "--all", "--filter"])
        self.assertEqual(
            calls[1][4],
            "label=com.docker.compose.project.config_files=" + str(path / "compose.yaml"),
        )
        self.assertEqual(
            calls[2][:6],
            ["docker", "compose", "-p", "fortilens-registered", "-f", str(path / "compose.yaml")],
        )
        # No other project, several projects or an unusable name: still reported as missing.
        for projects in ([], ["one", "two"], ["Bad Name"]):
            with self.subTest(projects=projects):
                run, calls = docker(projects)
                with patch.object(doctor.subprocess, "run", side_effect=run):
                    checks = doctor.service_checks(
                        path, lambda p, *a: ["docker", "compose", "-p", "forti-monitor-derived", *a]
                    )
                self.assertTrue(all(x["code"] == "service_missing" for x in checks))
                self.assertEqual(len(calls), 2)

    def test_direct_api_status_and_network_errors_are_distinguished(self):
        with tempfile.TemporaryDirectory() as parent:
            p = Path(parent)
            (p / "secrets").mkdir()
            token = "PRIVATE_TEST_TOKEN"
            (p / "secrets/fortigate-key.yaml").write_text(
                json.dumps({"https://fw.example.test:8443": {"token": token}})
            )
            errors = [
                (urllib.error.HTTPError("https://fw/", 401, token, {}, None), "api_auth_rejected"),
                (
                    urllib.error.HTTPError("https://fw/", 403, token, {}, None),
                    "api_access_forbidden",
                ),
                (
                    urllib.error.HTTPError("https://fw/", 302, token, {}, None),
                    "api_redirect_rejected",
                ),
                (urllib.error.URLError(ssl.SSLCertVerificationError(token)), "api_tls_error"),
                (urllib.error.URLError(socket.gaierror(token)), "api_dns_error"),
                (urllib.error.URLError(TimeoutError(token)), "api_timeout"),
            ]
            for error, expected in errors:
                with (
                    self.subTest(expected=expected),
                    patch.object(doctor.urllib.request, "build_opener") as build,
                ):
                    build.return_value.open.side_effect = error
                    item = doctor.api_check(p, CONFIG)
                    self.assertEqual(item["code"], expected)
                    self.assertNotIn(token, json.dumps(item))
                    req = build.return_value.open.call_args.args[0]
                    self.assertNotIn(token, req.full_url)
                    self.assertEqual(req.get_header("Authorization"), "Bearer " + token)
                    self.assertTrue(
                        any(isinstance(x, doctor.NoRedirect) for x in build.call_args.args)
                    )

    def test_exit_codes_and_json_output(self):
        r = self.run_report()
        for status, code in [("PASS", 0), ("FAIL", 1), ("WARN", 2), ("UNKNOWN", 2)]:
            r["status"] = status
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(doctor.print_report(r, as_json=True), code)
            self.assertEqual(json.loads(out.getvalue())["status"], status)

    def test_human_readiness_report_is_in_english(self):
        report = self.run_report()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(doctor.print_report(report), 0)
        self.assertIn("FortiLens readiness check", out.getvalue())
        self.assertIn("[Ready]", out.getvalue())
        self.assertIn("No direct API request was sent.", out.getvalue())
        self.assertNotRegex(out.getvalue(), r"[\u0600-\u06ff]")


if __name__ == "__main__":
    unittest.main()
