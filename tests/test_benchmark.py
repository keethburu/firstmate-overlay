#!/usr/bin/env python3
"""Verify reproducible benchmark replay on synthetic public fixtures and external inputs."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPLAY = ROOT / "benchmarks/replay.py"


class BenchmarkReplayTest(unittest.TestCase):
    def run_replay(self, *args):
        result = subprocess.run([sys.executable, REPLAY, *args], capture_output=True, text=True, check=True)
        return result.stdout

    def test_synthetic_public_fixtures_distinguish_simulations_and_safety(self):
        report = json.loads(self.run_replay("--format", "json"))
        self.assertEqual(report["schema"], "fm-overlay-benchmark-report.v1")
        self.assertEqual(report["evidence_kind"], "synthetic-fixture")
        self.assertEqual(report["measurement_status"], "simulated-replay-not-measured-savings")
        self.assertGreaterEqual(len(report["unknowns"]), 4)

        by_id = {item["id"]: item for item in report["periods"]}

        p_light = by_id["pooled-p90-blocks-light"]
        self.assertTrue(p_light["baseline"]["zero_progress"])
        self.assertEqual([s["id"] for s in p_light["overlay"]["local_starts"]], ["inv-1", "inv-2"])
        self.assertTrue(p_light["simulated_recovered_from_zero_progress"])

        p_backfill = by_id["heavy-head-of-line-backfill"]
        self.assertTrue(p_backfill["baseline"]["zero_progress"])
        self.assertEqual([s["id"] for s in p_backfill["overlay"]["local_starts"]], ["inv-1", "inv-2"])
        self.assertTrue(p_backfill["overlay"]["deferred"][0].get("reserved_next_fit"))

        p_ovf_ok = by_id["heavy-overflow-guarded"]
        self.assertTrue(p_ovf_ok["baseline"]["zero_progress"])
        self.assertEqual([s["id"] for s in p_ovf_ok["overlay"]["overflow_handoffs"]], ["build-1"])
        self.assertTrue(p_ovf_ok["simulated_recovered_from_zero_progress"])

        p_ovf_no = by_id["heavy-overflow-unguarded"]
        self.assertTrue(p_ovf_no["overlay"]["zero_progress"])
        self.assertEqual(p_ovf_no["overlay"]["deferred"][0]["reason"], "overflow-guard-unavailable:memory")

        for safe_id in ("reserve-flag-blocks-all", "memory-pressure-blocks-all",
                        "unmeasurable-blocks-overlay", "unknown-class-conservative",
                        "away-spend-cap-blocks-all"):
            self.assertTrue(by_id[safe_id]["overlay"]["zero_progress"], safe_id)
            self.assertEqual(by_id[safe_id]["overlay"]["overflow_handoffs"], [], safe_id)

        summary = report["summary"]
        self.assertEqual(summary["total_periods"], 9)
        self.assertEqual(summary["simulated_recovered_periods"], 3)
        self.assertEqual(summary["simulated_local_starts_overlay"], 4)
        self.assertEqual(summary["simulated_overflow_handoffs_overlay"], 1)
        self.assertEqual(summary["overflow_guard_deferrals"], 1)

    def test_external_observation_file_and_text_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            obs = Path(tmp) / "obs.json"
            obs.write_text(json.dumps({
                "schema": "fm-overlay-benchmark.v1",
                "evidence_kind": "synthetic-external",
                "periods": [{
                    "id": "custom-1",
                    "host": {
                        "mem_total_gb": 16, "mem_avail_gb": 6, "cpu_cores": 8, "cpu_load": 0.5,
                        "disk_free_gb": 50, "machine_lanes": 0, "min_avail_gb": 4, "min_disk_gb": 10,
                        "max_lanes": 4, "reserve_flag": False, "memory_pressure_closed": False,
                        "live_workers": 0, "spend_max_concurrent_workers": 4,
                    },
                    "history": [{"peak_mem_gb": 8, "mean_cpu_cores": 2, "disk_gb": 5}] * 5,
                    "young_lanes": [],
                    "overflow_guard_ready": False,
                    "queue": [{"id": "t1", "class": "light", "overflow": False}],
                }],
            }))
            text = self.run_replay(str(obs), "--evidence-kind", "private-observation-replay")
            self.assertIn("private-observation-replay", text)
            self.assertIn("simulated-replay-not-measured-savings", text)
            self.assertIn("Unknowns (not measured by replay):", text)


if __name__ == "__main__":
    unittest.main()
