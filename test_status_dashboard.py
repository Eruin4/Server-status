import importlib.util
import json
import sys
import tempfile
import threading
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


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        token_file = Path(cls.temp.name) / "token"
        token_file.write_text("test-token-that-is-long-enough")
        dashboard.TOKEN_FILE = token_file
        dashboard.collect_server = lambda: {"machine": "test", "cpu_percent": 0, "memory": {}, "uptime_seconds": 1}
        cls.server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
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


if __name__ == "__main__":
    unittest.main()
