"""Exercise the local experiment CLI through its normal entry points."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from exchange_lab import __main__ as cli
from exchange_lab import generate_workload, replay, worker


ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-m", "exchange_lab", *map(str, args)],
        cwd=ROOT, text=True, capture_output=True, timeout=30,
    )


class ComparisonCliTests(unittest.TestCase):
    def test_clean_cli_keeps_legacy_arguments(self):
        result = run_cli("--seed", 7, "--steps", 40)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual((payload["seed"], payload["steps"]), (7, 40))
        self.assertEqual(payload["trades"], replay(generate_workload(7, 40)).trade_count)

    def test_benchmark_cli_uses_requested_ticks_seeds_and_repetitions(self):
        result = run_cli("benchmark", "--steps", 40, "--seeds", 7, 17, "--repeats", 2)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual((payload["steps"], payload["timed_repeats"]), (40, 2))
        self.assertEqual([row["seed"] for row in payload["rows"]], [7, 17])
        self.assertTrue(all(len(row["elapsed_ms"]) == 2 for row in payload["rows"]))

    def test_default_comparison_prints_summary(self):
        result = run_cli("compare")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Trading across all arms", result.stdout)
        self.assertIn("canonical events", result.stdout)
        self.assertIn("Feed security", result.stdout)
        self.assertIn("clean_defended", result.stdout)
        self.assertIn("timely availability", result.stdout)

    def test_full_evidence_is_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            command = ("compare", "--seed", 7, "--steps", 40, "--output", output)
            first = run_cli(*command)
            self.assertEqual(first.returncode, 0, first.stderr)
            original = output.read_bytes()
            report = json.loads(original)
            second = run_cli(*command)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(output.read_bytes(), original)
            self.assertEqual(set(report["runs"]), {"clean", "scenario", "defended", "clean_defended"})
            clean = report["runs"]["clean"]["market"]
            self.assertEqual(len(report["evidence"]["canonical"]), clean["canonical_events"])
            self.assertGreater(report["runs"]["scenario"]["security"]["scheduled_faults"], 0)
            for value in report["runs"].values():
                self.assertEqual(value["market"], clean)
            published = json.loads((ROOT / "examples/comparison.json").read_text(encoding="utf-8"))
            self.assertEqual({key: value for key, value in report.items() if key != "evidence"}, published)

    def test_invalid_scenario_and_step_cap_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = Path(directory) / "scenario.json"
            cases = [
                (b'{"name":"a","name":"b","faults":[]}', "duplicate JSON field"),
                (b'{"name":"a","faults":[{"kind":"unrecognized","sequence":1}]}', "unknown fault kind"),
                (b" " * (cli.MAX_SCENARIO_BYTES + 1), "scenario file exceeds"),
            ]
            for data, message in cases:
                with self.subTest(message=message):
                    scenario.write_bytes(data)
                    result = run_cli("compare", "--scenario", scenario)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
        result = run_cli("compare", "--steps", cli.MAX_COMPARE_STEPS + 1)
        self.assertEqual(result.returncode, 2)
        self.assertIn("comparison steps", result.stderr)

    def test_failed_evidence_write_preserves_existing_report(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            output.write_text("previous report", encoding="utf-8")
            with self.assertRaises(ValueError):
                cli._write_evidence(output, {"invalid": float("nan")})
            self.assertEqual(output.read_text(encoding="utf-8"), "previous report")
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_agent_failure_exits_without_replacing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            agent = Path(directory) / "agent.py"
            agent.write_text("raise RuntimeError('agent ran outside the worker')\n", encoding="utf-8")
            output = Path(directory) / "report.json"
            output.write_text("previous report", encoding="utf-8")
            error = io.StringIO()
            with patch.object(worker.shutil, "which", return_value=None), redirect_stderr(error):
                with self.assertRaises(SystemExit) as exit_status:
                    cli.main(["compare", "--agent", str(agent), "--output", str(output)])
            self.assertEqual(exit_status.exception.code, 2)
            self.assertIn("custom agent failed", error.getvalue())
            self.assertIn("Docker CLI is required", error.getvalue())
            self.assertEqual(output.read_text(encoding="utf-8"), "previous report")

    def test_guest_uses_warmup_snapshot_and_scoped_order_ids_in_each_arm(self):
        local_id = "maker-bid-0"
        rows = [
            {"kind": "submit", "order_id": local_id, "side": "buy", "price": 1, "quantity": 2},
            {"kind": "cancel", "order_id": local_id},
        ]
        seed, steps = 7, 40
        midpoint = steps // 2
        book = replay(intent for intent in generate_workload(seed, steps) if intent.tick < midpoint).snapshot
        expected_snapshot = {
            "tick": midpoint,
            "seed": seed,
            "best_bid": book.bids[0].price if book.bids else None,
            "best_ask": book.asks[0].price if book.asks else None,
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            scenario = Path(directory) / "scenario.json"
            scenario.write_text('{"name":"empty","faults":[]}', encoding="utf-8")
            agent = Path(directory) / "agent.py"
            with patch.object(cli, "decide", return_value=rows) as decide, redirect_stdout(io.StringIO()):
                cli.main([
                    "compare", "--seed", str(seed), "--steps", str(steps), "--scenario", str(scenario),
                    "--agent", str(agent), "--output", str(output),
                ])
            decide.assert_called_once_with(agent, expected_snapshot)
            report = json.loads(output.read_text(encoding="utf-8"))
        added = report["manifest"]["extra_intents"]
        self.assertEqual(len(added), 2)
        self.assertTrue(all(row["owner"] == "guest" and row["tick"] == midpoint for row in added))
        scoped_id = added[0]["order_id"]
        self.assertEqual(scoped_id, added[1]["order_id"])
        self.assertNotEqual(scoped_id, local_id)
        guest_events = [row for row in report["evidence"]["canonical"] if row["order_id"] == scoped_id]
        self.assertEqual([row["kind"] for row in guest_events], ["accepted", "canceled"])
        self.assertTrue(all("guest" in run["participants"] for run in report["runs"].values()))
