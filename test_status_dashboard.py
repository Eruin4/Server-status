import importlib.util
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


MODULE_PATH = Path(__file__).with_name("status_dashboard.py")
SPEC = importlib.util.spec_from_file_location("status_dashboard", MODULE_PATH)
dashboard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dashboard)


def valid_payload():
    return {
        "machine": "PC",
        "sentAt": "2026-08-23T13:00:00Z",
        "agentVersion": "1.0.0",
        "cpuPercent": 12.3,
        "memory": {"totalBytes": 64 * 1024**3, "usedBytes": 16 * 1024**3, "percent": 25.0},
        "gpuPercent": 4.5,
        "cpuTempCelsius": 61.5,
        "gpuTempCelsius": 48.0,
        "gpuPowerWatts": 142.7,
        "network": {"receivedBps": 2048, "transmittedBps": 1024},
    }


class PayloadTests(unittest.TestCase):
    def test_rejects_numeric_overflow_and_boolean_memory(self):
        payload = valid_payload()
        payload["cpuPercent"] = 10**400
        with self.assertRaises(ValueError):
            dashboard.normalize_main_pc_payload(payload)
        payload = valid_payload()
        payload["memory"]["usedBytes"] = True
        with self.assertRaises(ValueError):
            dashboard.normalize_main_pc_payload(payload)

    def test_normalizes_valid_payload(self):
        result = dashboard.normalize_main_pc_payload(valid_payload())
        self.assertEqual(result["machine"], "PC")
        self.assertEqual(result["memory"]["percent"], 25.0)
        self.assertEqual(result["gpu_percent"], 4.5)
        self.assertEqual(result["cpu_temp_celsius"], 61.5)
        self.assertEqual(result["gpu_temp_celsius"], 48.0)
        self.assertEqual(result["gpu_power_watts"], 142.7)
        self.assertEqual(result["network"], {"received_bps": 2048.0, "transmitted_bps": 1024.0})

    def test_rejects_invalid_network_rate(self):
        payload = valid_payload()
        payload["network"]["receivedBps"] = -1
        with self.assertRaises(ValueError):
            dashboard.normalize_main_pc_payload(payload)

    def test_rejects_out_of_range_metric(self):
        payload = valid_payload()
        payload["cpuPercent"] = 101
        with self.assertRaises(ValueError):
            dashboard.normalize_main_pc_payload(payload)

    def test_rejects_out_of_range_sensor(self):
        payload = valid_payload()
        payload["gpuPowerWatts"] = 5000
        with self.assertRaises(ValueError):
            dashboard.normalize_main_pc_payload(payload)

    def test_allows_missing_gpu_counter(self):
        payload = valid_payload()
        payload["gpuPercent"] = None
        normalized = dashboard.normalize_main_pc_payload(payload)
        self.assertIsNone(normalized["gpu_percent"])
        self.assertEqual(normalized["cpu_temp_celsius"], 61.5)

    def test_backward_compatible_without_sensor_fields(self):
        payload = valid_payload()
        del payload["cpuTempCelsius"]
        del payload["gpuTempCelsius"]
        del payload["gpuPowerWatts"]
        del payload["network"]
        normalized = dashboard.normalize_main_pc_payload(payload)
        self.assertIsNone(normalized["cpu_temp_celsius"])
        self.assertIsNone(normalized["gpu_temp_celsius"])
        self.assertIsNone(normalized["gpu_power_watts"])
        self.assertIsNone(normalized["network"])

    def test_room_temperature_json(self):
        self.assertEqual(dashboard.room_temperature_value({"data": {"temperature": 23.4}}), 23.4)
        self.assertEqual(dashboard.room_temperature_value({"success": True, "result": [
            {"code": "va_temperature", "value": 274},
        ]}), 27.4)
        with self.assertRaises(ValueError):
            dashboard.room_temperature_value({"humidity": 55})

    def test_room_humidity_from_smart_ir(self):
        reading = {"success": True, "result": [
            {"code": "va_temperature", "value": 274},
            {"code": "va_humidity", "value": 47},
        ]}
        self.assertEqual(dashboard.room_temperature_value(reading), 27.4)
        self.assertEqual(dashboard.room_humidity_value(reading), 47.0)
        self.assertIsNone(dashboard.room_humidity_value({"temperature": 27.4}))

    def test_selects_cpu_package_temperature(self):
        readings = [
            {"label": "nvme Composite", "celsius": 28.0},
            {"label": "coretemp Package id 0", "celsius": 41.0},
        ]
        self.assertEqual(dashboard.primary_temperature(readings)["celsius"], 41.0)

    def test_server_network_rates_are_recorded_in_history(self):
        server = {
            "cpu_percent": 12.0,
            "memory": {"percent": 25.0},
            "temperature": {"celsius": 40.0},
            "network": {"received_bps": 2048, "transmitted_bps": 1024},
        }
        with mock.patch.object(dashboard, "collect_server", return_value=server), \
                mock.patch.object(dashboard, "room_temperature", return_value=None):
            point = dashboard.status_payload()["server_history"][-1]
        self.assertEqual(point["network_down"], 2048)
        self.assertEqual(point["network_up"], 1024)
        dashboard.SERVER_HISTORY.clear()

    def test_display_policy_distinguishes_startup_from_an_expired_pc_report(self):
        state = {"payload": None, "received_at": None, "received_monotonic": None}
        with (
            mock.patch.object(dashboard, "MAIN_PC_STATE", state),
            mock.patch.object(dashboard, "collect_server", return_value={}),
            mock.patch.object(dashboard, "room_temperature", return_value=None),
        ):
            data = dashboard.status_payload()
            self.assertFalse(data["main_pc"]["online"])
            self.assertIsNone(data["display_policy"]["online"])
            state["received_monotonic"] = time.monotonic() - dashboard.ONLINE_SECONDS - 1
            self.assertIs(dashboard.status_payload()["display_policy"]["online"], False)
        dashboard.SERVER_HISTORY.clear()


class RoomSensorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "room-sensor.json"
        self.config.write_text(json.dumps({
            "id": "fixture-sensor", "ip": "192.0.2.105",
            "local_key": "0" * 16, "version": 3.5,
        }))
        self.device = mock.Mock(spec=["status", "close"])
        self.factory = mock.Mock(return_value=self.device)

    def test_lan_sensor_converts_scale_and_closes_connection(self):
        self.device.status.return_value = {"dps": {"101": 268, "102": 41}}
        self.assertEqual(dashboard.read_room_sensor(self.config, self.factory), {
            "temperature_celsius": 26.8, "humidity_percent": 41.0,
        })
        self.device.status.assert_called_once_with()
        self.device.close.assert_called_once_with()

    def test_invalid_sensor_readings_do_not_become_measurements(self):
        for response in ({"Error": "offline"}, {"dps": {"101": 268}},
                         {"dps": {"101": True, "102": 41}},
                         {"dps": {"101": 268, "102": 101}}):
            with self.subTest(response=response):
                self.device.reset_mock()
                self.device.status.return_value = response
                with self.assertRaises(ValueError):
                    dashboard.read_room_sensor(self.config, self.factory)
                self.device.close.assert_called_once_with()

    def test_poller_uses_lan_without_cloud_or_http(self):
        self.device.status.return_value = {"dps": {"101": 268, "102": 41}}
        cloud = mock.Mock(side_effect=AssertionError("cloud must not be used"))
        with mock.patch.object(dashboard, "ROOM_SENSOR_CONFIG", self.config), \
                mock.patch.dict(sys.modules, {"tinytuya": SimpleNamespace(Device=self.factory, Cloud=cloud)}), \
                mock.patch.object(dashboard.urllib.request, "urlopen") as http, \
                mock.patch.object(dashboard.time, "monotonic", return_value=200), \
                mock.patch.object(dashboard.time, "sleep", side_effect=StopIteration) as sleep, \
                mock.patch.dict(dashboard.ROOM_STATE, {}, clear=True):
            with self.assertRaises(StopIteration):
                dashboard.poll_room_temperature()
            self.assertEqual(dashboard.ROOM_STATE, {
                "celsius": 26.8, "humidity_percent": 41.0, "sampled_monotonic": 200,
            })
            cloud.assert_not_called()
            http.assert_not_called()
            sleep.assert_called_once_with(30)

    def test_failed_lan_read_keeps_old_timestamp_and_hides_stale_values(self):
        self.device.status.return_value = {"Error": "offline"}
        cloud = mock.Mock(side_effect=AssertionError("cloud must not be used"))
        with mock.patch.object(dashboard, "ROOM_SENSOR_CONFIG", self.config), \
                mock.patch.dict(sys.modules, {"tinytuya": SimpleNamespace(Device=self.factory, Cloud=cloud)}), \
                mock.patch.object(dashboard.urllib.request, "urlopen") as http, \
                mock.patch.object(dashboard.time, "monotonic", return_value=221), \
                mock.patch.object(dashboard.time, "sleep", side_effect=StopIteration), \
                mock.patch.dict(dashboard.ROOM_STATE, {
                    "celsius": 26.8, "humidity_percent": 41, "sampled_monotonic": 100,
                }, clear=True):
            with self.assertRaises(StopIteration):
                dashboard.poll_room_temperature()
            self.assertEqual(dashboard.ROOM_STATE["sampled_monotonic"], 100)
            self.assertEqual(dashboard.room_temperature(), {
                "celsius": None, "humidity_percent": None,
            })
            cloud.assert_not_called()
            http.assert_not_called()


class ServerCollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.proc = Path(self.temp.name)
        self.files = {
            "stat": "cpu 100 0 100 700 100 0 0 0 20 0\n",
            "meminfo": "MemTotal: 1000 kB\nMemAvailable: 250 kB\n",
            "loadavg": "0.12 0.23 0.34 1/100 123\n",
            "uptime": "1234.5 999\n",
            "net/dev": "header\nheader\neth0: 1024 0 0 0 0 0 0 0 2048 0 0 0 0 0 0 0\n",
        }
        for name, content in self.files.items():
            path = self.proc / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(content)
        for attribute, value in (("PROC", self.proc), ("SYS", self.proc / "sys"),
                                 ("FILESYSTEMS", ())):
            patcher = mock.patch.object(dashboard, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(dashboard.NETWORK_STATE, {
            "received": None, "transmitted": None, "sampled_monotonic": None,
        }, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(dashboard.SERVER_HISTORY.clear)

    def test_missing_or_malformed_proc_metrics_are_isolated(self):
        for name, key in (("stat", "cpu_percent"), ("meminfo", "memory"),
                          ("loadavg", "load_average"), ("uptime", "uptime_seconds"),
                          ("net/dev", "network")):
            for content in (None, "invalid\ninvalid\ninvalid\n"):
                with self.subTest(name=name, content=content):
                    path = self.proc / name
                    if content is None:
                        path.unlink()
                    else:
                        path.write_text(content)
                    data = dashboard.status_payload()
                    value = data["server"][key]
                    if key == "network":
                        self.assertEqual(value, {"received_bps": None, "transmitted_bps": None})
                    else:
                        self.assertIsNone(value)
                    self.assertEqual(data["server"]["machine"], "eruinserver")
                    json.dumps(data, allow_nan=False)
                    path.write_text(self.files[name])

    def test_invalid_memory_and_load_are_unknown(self):
        for content in ("MemTotal: 0 kB\nMemAvailable: 0 kB\n",
                        "MemTotal: 1 kB\nMemAvailable: 2 kB\n"):
            (self.proc / "meminfo").write_text(content)
            self.assertIsNone(dashboard.collect_server()["memory"])
        for content in ("nan 0 0", "0", "-1 0 0"):
            (self.proc / "loadavg").write_text(content)
            self.assertIsNone(dashboard.collect_server()["load_average"])

    def test_empty_network_and_invalid_uptime_are_unknown(self):
        (self.proc / "net/dev").write_text("")
        self.assertIsNone(dashboard.network_totals())
        for content in ("nan 0", "-1 0", "inf 0"):
            (self.proc / "uptime").write_text(content)
            self.assertIsNone(dashboard.collect_server()["uptime_seconds"])

    def test_temperature_failure_does_not_hide_other_metrics(self):
        with mock.patch.object(dashboard, "temperatures", side_effect=OSError("unavailable")):
            server = dashboard.collect_server()
        self.assertIsNone(server["temperature"])
        self.assertEqual(server["temperatures"], [])
        self.assertEqual(server["memory"]["percent"], 75.0)
        self.assertEqual(server["load_average"], [0.12, 0.23, 0.34])

    def test_cpu_guest_counters_are_not_counted_twice(self):
        self.assertEqual(dashboard.cpu_times(), (1000, 800))
        with mock.patch.object(dashboard, "cpu_times", side_effect=[(1000, 800), (1100, 850)]), \
                mock.patch.object(dashboard.time, "sleep"):
            self.assertEqual(dashboard.cpu_percent(), 50.0)

    def test_cpu_reset_is_unknown(self):
        with mock.patch.object(dashboard, "cpu_times", side_effect=[(1000, 800), (100, 80)]), \
                mock.patch.object(dashboard.time, "sleep"):
            self.assertIsNone(dashboard.cpu_percent())

    def test_failed_network_resets_baseline_and_recovers(self):
        with mock.patch.object(dashboard, "network_totals", side_effect=[
                (100, 200), (200, 400), None, (500, 600), (600, 800), (1, 2)]), \
                mock.patch.object(dashboard.time, "monotonic", side_effect=range(6)):
            unknown = {"received_bps": None, "transmitted_bps": None}
            self.assertEqual(dashboard.network_rates(), unknown)
            self.assertEqual(dashboard.network_rates(), {"received_bps": 100, "transmitted_bps": 200})
            self.assertEqual(dashboard.network_rates(), unknown)
            self.assertEqual(dashboard.network_rates(), unknown)
            self.assertEqual(dashboard.network_rates(), {"received_bps": 100, "transmitted_bps": 200})
            self.assertEqual(dashboard.network_rates(), unknown)

    def test_failed_disk_keeps_identity_and_healthy_disk(self):
        stats = SimpleNamespace(f_blocks=100, f_frsize=1024, f_bavail=25)
        with mock.patch.object(dashboard, "FILESYSTEMS", (
                ("bad", "FAILED", Path("/fake/bad")),
                ("good", "HEALTHY", Path("/fake/good")))), \
                mock.patch.object(dashboard.os, "statvfs", side_effect=[OSError("unavailable"), stats]):
            bad, good = dashboard.filesystem_usage()
        self.assertEqual(bad, {"key": "bad", "label": "FAILED", "total_bytes": None,
                               "used_bytes": None, "percent": None})
        self.assertEqual(good["percent"], 75.0)

    def test_zero_size_disk_is_unknown(self):
        with mock.patch.object(dashboard, "FILESYSTEMS", (("zero", "EMPTY", Path("/fake/zero")),)), \
                mock.patch.object(dashboard.os, "statvfs", return_value=SimpleNamespace(
                    f_blocks=0, f_frsize=1024, f_bavail=0)):
            self.assertIsNone(dashboard.filesystem_usage()[0]["percent"])

    def test_hung_disk_has_bounded_wait_and_one_worker(self):
        release, finished = threading.Event(), threading.Event()
        stats = SimpleNamespace(f_blocks=100, f_frsize=1024, f_bavail=25)

        def statvfs(path):
            if path == Path("/fake/hung"):
                try:
                    release.wait(5)
                finally:
                    finished.set()
            return stats

        with mock.patch.object(dashboard, "FILESYSTEMS", (
                ("hung", "HUNG", Path("/fake/hung")),
                ("good", "HEALTHY", Path("/fake/good")))), \
                mock.patch.object(dashboard, "PROBE_TIMEOUT", 0.02), \
                mock.patch.object(dashboard.os, "statvfs", side_effect=statvfs) as read:
            try:
                started = time.monotonic()
                for _ in range(2):
                    bad, good = dashboard.filesystem_usage()
                    self.assertIsNone(bad["percent"])
                    self.assertEqual(good["percent"], 75.0)
                self.assertLess(time.monotonic() - started, 1)
                self.assertEqual(read.call_args_list.count(mock.call(Path("/fake/hung"))), 1)
            finally:
                release.set()
                self.assertTrue(finished.wait(1))

    def test_probe_recovers_after_exception_or_worker_start_failure(self):
        self.assertIsNone(dashboard.probe("test-recovery", mock.Mock(side_effect=OSError)))
        self.assertEqual(dashboard.probe("test-recovery", lambda: 42), 42)
        with mock.patch.object(dashboard.threading.Thread, "start", side_effect=RuntimeError):
            self.assertIsNone(dashboard.probe("test-recovery", lambda: 42))
        self.assertEqual(dashboard.probe("test-recovery", lambda: 42), 42)


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        token_file = Path(cls.temp.name) / "token"
        token_file.write_text("test-token-that-is-long-enough")
        cls.token_patch = mock.patch.object(dashboard, "TOKEN_FILE", token_file)
        cls.collect_patch = mock.patch.object(dashboard, "collect_server", return_value={
            "machine": "test", "cpu_percent": 0, "memory": {}, "uptime_seconds": 1,
        })
        cls.token_patch.start()
        cls.collect_patch.start()
        cls.server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        cls.collect_patch.stop()
        cls.token_patch.stop()
        cls.temp.cleanup()

    def post(self, token):
        body = json.dumps(valid_payload()).encode()
        request = urllib.request.Request(
            self.base + "/api/v1/main-pc",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        return urllib.request.urlopen(request)

    def test_authenticated_ingest_and_status(self):
        with self.post("test-token-that-is-long-enough") as response:
            self.assertEqual(response.status, 204)
        with urllib.request.urlopen(self.base + "/status.json") as response:
            data = json.load(response)
        self.assertTrue(data["main_pc"]["online"])
        self.assertEqual(data["main_pc"]["machine"], "PC")
        self.assertGreaterEqual(len(data["history"]), 1)

    def test_rejects_bad_token(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("wrong-token")
        self.assertEqual(error.exception.code, 401)
        error.exception.close()

    def test_rejects_non_ascii_token(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post("invalid-\xe9")
        self.assertEqual(error.exception.code, 401)
        error.exception.close()

    def test_rejects_unreadable_or_invalid_token_file(self):
        for content in (None, b"\xff", b""):
            path = Path(self.temp.name) / "invalid-token"
            if content is not None:
                path.write_bytes(content)
            with self.subTest(content=content), mock.patch.object(dashboard, "TOKEN_FILE", path):
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.post("anything")
                self.assertEqual(error.exception.code, 401)
                error.exception.close()

    def test_health_does_not_collect_metrics(self):
        with mock.patch.object(dashboard, "collect_server", side_effect=AssertionError):
            with urllib.request.urlopen(self.base + "/health", timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"OK")

    def test_status_handles_unknown_metrics_without_caching(self):
        with mock.patch.object(dashboard, "collect_server", return_value={
                "machine": "test", "cpu_percent": None, "memory": None,
                "network": None, "temperature": None,
        }):
            with urllib.request.urlopen(self.base + "/status.json", timeout=2) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                data = json.load(response)
        self.assertIsNone(data["server_history"][-1]["ram"])
        self.assertIsNone(data["server_history"][-1]["network_down"])

    def test_slow_incomplete_request_times_out(self):
        with mock.patch.object(dashboard.Handler, "timeout", 0.05):
            client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
            try:
                client.putrequest("POST", "/api/v1/main-pc")
                client.putheader("Authorization", "Bearer test-token-that-is-long-enough")
                client.putheader("Content-Length", "100")
                client.endheaders(b"{")
                with self.assertRaises(http.client.RemoteDisconnected):
                    client.getresponse()
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
