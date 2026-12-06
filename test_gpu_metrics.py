import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import gpu_metrics
import status_dashboard as dashboard


ROW = "GPU-test, NVIDIA GeForce RTX 3070, 37, 6239, 8192, 41, 22.23, 100.00\n"


class GpuMonitoringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "metrics.json"

    def write_snapshot(self, age=0, gpu=None):
        self.path.write_text(json.dumps({
            "sampled_at": time.time() - age,
            "gpu": gpu_metrics.parse_nvidia_csv(ROW) if gpu is None else gpu,
        }))

    def test_nvidia_values_and_vram_units(self):
        gpu = gpu_metrics.parse_nvidia_csv(ROW)
        self.assertEqual(gpu["gpu_percent"], 37)
        self.assertEqual(gpu["gpu_temp_celsius"], 41)
        self.assertEqual(gpu["gpu_power_watts"], 22.23)
        self.assertEqual(gpu["gpu_power_limit_watts"], 100)
        self.assertEqual(gpu["gpu_memory"]["used_bytes"], 6239 * 1024**2)
        self.assertEqual(gpu["gpu_memory"]["total_bytes"], 8 * 1024**3)

    def test_unsupported_sensors_are_unknown_without_losing_valid_values(self):
        gpu = gpu_metrics.parse_nvidia_csv(ROW.replace("37, 6239", "N/A, 6239").replace("22.23", "[Not Supported]"))
        self.assertIsNone(gpu["gpu_percent"])
        self.assertIsNone(gpu["gpu_power_watts"])
        self.assertEqual(gpu["gpu_temp_celsius"], 41)
        gpu = gpu_metrics.parse_nvidia_csv(ROW.replace("6239", "N/A"))
        self.assertIsNone(gpu["gpu_memory"])

    def test_rejects_ambiguous_or_impossible_sensor_values(self):
        for row in ("", ROW + ROW, ROW.replace("37,", "101,"),
                    ROW.replace("6239", "9999"), ROW.replace("41,", "nan,"),
                    ROW.replace("22.23", "inf")):
            with self.subTest(row=row), self.assertRaises(ValueError):
                gpu_metrics.parse_nvidia_csv(row)

    def test_missing_stale_future_and_corrupt_snapshots_are_unknown(self):
        self.assertEqual(gpu_metrics.read_snapshot(self.path), {})
        self.write_snapshot()
        self.assertEqual(gpu_metrics.read_snapshot(self.path)["gpu_percent"], 37)
        for age in (11, -20, float("nan")):
            self.write_snapshot(age)
            self.assertEqual(gpu_metrics.read_snapshot(self.path), {})
        for data in ("{", "[]", '{"sampled_at":true}', '{"sampled_at":null}',
                     json.dumps({"sampled_at": time.time(), "gpu": {"gpu_memory": 1}})):
            self.path.write_text(data)
            self.assertEqual(gpu_metrics.read_snapshot(self.path), {})

    def test_failed_query_invalidates_previous_snapshot_then_recovers(self):
        self.write_snapshot()
        with mock.patch.object(gpu_metrics.subprocess, "run", side_effect=subprocess.TimeoutExpired("nvidia-smi", 2)):
            gpu_metrics.collect_once(self.path, "0000:01:00.0")
        self.assertEqual(gpu_metrics.read_snapshot(self.path), {})
        result = subprocess.CompletedProcess([], 0, ROW, "")
        with mock.patch.object(gpu_metrics.subprocess, "run", return_value=result):
            gpu_metrics.collect_once(self.path, "0000:01:00.0")
        self.assertEqual(gpu_metrics.read_snapshot(self.path)["gpu_percent"], 37)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_snapshot_reaches_server_api_and_history_with_gaps_when_stale(self):
        self.write_snapshot()
        with mock.patch.object(dashboard, "GPU_SAMPLE_FILE", self.path), \
                mock.patch.object(dashboard, "probe", return_value=None), \
                mock.patch.object(dashboard, "filesystem_usage", return_value=[]), \
                mock.patch.object(dashboard, "primary_temperature", return_value=None), \
                mock.patch.object(dashboard, "room_temperature", return_value=None):
            try:
                payload = dashboard.status_payload()
                self.assertEqual(payload["server"]["gpu_memory"]["total_bytes"], 8 * 1024**3)
                self.assertEqual(payload["server_history"][-1]["gpu"], 37)
                self.assertEqual(payload["server_history"][-1]["gpu_power"], 22.23)
                self.assertEqual(payload["server_history"][-1]["gpu_temp"], 41)
                self.write_snapshot(age=30)
                payload = dashboard.status_payload()
                self.assertNotIn("gpu_percent", payload["server"])
                self.assertIsNone(payload["server_history"][-1]["gpu"])
                self.assertIsNone(payload["server_history"][-1]["gpu_vram"])
                json.dumps(payload, allow_nan=False)
            finally:
                dashboard.SERVER_HISTORY.clear()


if __name__ == "__main__":
    unittest.main()
