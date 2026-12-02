import json
from pathlib import Path
import unittest
from unittest.mock import patch

from exchange_lab import InvariantViolation, OrderIntent, Side, normalize_intent, replay
from exchange_lab.metrics import market_metrics
from exchange_lab.scenarios import Alert, Fault, FaultKind, FixedScenarioAgent, Observation, Scenario, SignalKind
from exchange_lab.trials import compare


class ScenarioTests(unittest.TestCase):
    def test_example_pairs_identical_trading_with_changed_feed_evidence(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "scenario.json"
        scenario = Scenario.from_dict(json.loads(path.read_text(encoding="utf-8")))
        result = compare(17, 40, scenario=scenario)
        self.assertEqual(result, json.loads(json.dumps(result)))
        self.assertEqual(result, compare(17, 40, scenario=scenario))
        self.assertEqual(result["status"], "ok")
        runs = result["runs"]
        for arm in runs.values():
            self.assertEqual(arm["market"], runs["clean"]["market"])
            self.assertEqual(arm["participants"], runs["clean"]["participants"])
        baseline, defended = runs["scenario"]["security"], runs["defended"]["security"]
        self.assertEqual(baseline["scheduled_faults"], 8)
        self.assertEqual(baseline["expected_fault_units"], 10)
        self.assertEqual(baseline["true_positives"], 1)
        self.assertEqual(defended["true_positives"], 10)
        self.assertEqual(defended["duplicates_forwarded"], 0)
        self.assertEqual(baseline["duplicates_forwarded"], 1)
        self.assertEqual(defended["unavailable_sequences"], 4)
        self.assertEqual(defended["invalid_messages_rejected"], 1)
        self.assertGreater(defended["rejections_by_reason"]["unknown_order"], 0)
        self.assertLess(defended["timely_availability"], defended["availability"])
        self.assertEqual(defended["recovery_ticks"], 1)
        self.assertEqual(runs["clean_defended"]["security"]["false_alerts"], 0)
        self.assertIsNone(runs["clean_defended"]["security"]["precision"])
        self.assertIsNone(runs["clean_defended"]["security"]["recall"])
        observed = result["evidence"]["runs"]["defended"]["deliveries"]
        sequences = [row["sequence"] for row in observed]
        self.assertLess(sequences.index(9), sequences.index(8))
        self.assertNotIn(6, sequences)
        self.assertEqual(sequences.count(4), 2)
        self.assertIsNone(observed[sequences.index(17)]["event"])
        self.assertEqual(observed[sequences.index(1)]["event"]["remaining"], -1)

    def test_detector_misses_terminal_drop_and_sub_threshold_staleness(self):
        event_count = compare(1, 8, include_evidence=False)["runs"]["clean"]["market"]["canonical_events"]
        scenario = Scenario("misses", (Fault(FaultKind.STALE, 1, ticks=1), Fault(FaultKind.DROP, event_count)))
        result = compare(1, 8, scenario=scenario, include_evidence=False)
        metrics = result["runs"]["defended"]["security"]
        self.assertNotIn("evidence", result)
        self.assertEqual(metrics["false_negatives"], 2)
        self.assertEqual(metrics["recall"], 0.0)
        self.assertIsNone(metrics["precision"])
        self.assertIsNone(metrics["recovery_ticks"])
        self.assertEqual(metrics["detection_delay_ticks"], {"p50": None, "p95": None, "p99": None})

    def test_clean_control_counts_a_false_alert_without_expected_labels(self):
        class NoisyDefense:
            def __init__(self):
                self.called = False

            def inspect(self, deliveries):
                if self.called:
                    raise AssertionError("monitor instance was shared across arms")
                self.called = True
                first = deliveries[0]
                return Observation(deliveries, (Alert(first.sequence, SignalKind.TIMING, first.delivery_tick, "early"),))

        result = compare(1, 8, defense=NoisyDefense, include_evidence=False)
        control = result["runs"]["clean_defended"]["security"]
        self.assertEqual(control["false_alerts"], 1)
        self.assertEqual(control["precision"], 0.0)
        self.assertIsNone(control["recall"])
        singleton = NoisyDefense()
        with self.assertRaisesRegex(ValueError, "fresh monitors"):
            compare(1, 8, defense=lambda: singleton)

    def test_fixed_scenario_agent_uses_the_same_validated_schedule(self):
        scenario = Scenario("fixed", (Fault(FaultKind.DUPLICATE, 1),))
        result = compare(1, 8, scenario=FixedScenarioAgent(scenario))
        self.assertEqual(result, compare(1, 8, scenario=scenario))

    def test_schedule_rejects_bad_shapes_overlaps_and_out_of_range_targets(self):
        records = (
            {"name": "bounds", "faults": [{"kind": "drop", "sequence": True}]},
            {"name": "bounds", "faults": [{"kind": "delay", "sequence": 2, "ticks": 65}]},
            {"name": "bounds", "faults": [{"kind": "external", "sequence": 2}]},
            {"name": "bounds", "faults": [{"kind": "drop", "sequence": 2, "target": "external"}]},
            {"name": "bounds", "faults": [{"kind": "reorder", "sequence": 2}, {"kind": "drop", "sequence": 3}]},
        )
        for record in records:
            with self.subTest(record=record), self.assertRaises(ValueError):
                Scenario.from_dict(record)
        with self.assertRaisesRegex(ValueError, "exceeds this transcript"):
            compare(1, 8, scenario=Scenario("bounds", (Fault(FaultKind.DROP, 999),)))

    def test_manifest_replays_a_validated_extra_intent(self):
        extra = OrderIntent(2, "worker", "extra-1", Side.BUY, 96, 4)
        result = compare(7, 10, extra_intents=[extra])
        replayable = result["manifest"]["extra_intents"][0].copy()
        tick, owner = replayable.pop("tick"), replayable.pop("owner")
        restored = normalize_intent(replayable, tick=tick, owner=owner)
        self.assertEqual(result, compare(7, 10, extra_intents=[restored]))
        self.assertEqual(result["runs"]["clean"]["participants"]["worker"]["submitted_lots"], 4)

    def test_invariant_failure_survives_in_result(self):
        with patch("exchange_lab.trials.replay", side_effect=InvariantViolation("ledger mismatch")):
            result = compare(1, 8)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["detail"], "ledger mismatch")
        self.assertEqual(result["runs"], {})


class ParticipantMetricTests(unittest.TestCase):
    def test_fixed_mark_pnl_and_drawdown_follow_executed_prices(self):
        market = replay([
            OrderIntent(0, "resting", "ask", Side.SELL, 99, 2),
            OrderIntent(1, "test", "buy", Side.BUY, 100, 2),
            OrderIntent(2, "resting", "bid", Side.BUY, 98, 1),
            OrderIntent(3, "test", "sell", Side.SELL, 98, 1),
            OrderIntent(4, "passive", "open", Side.SELL, 150, 1),
        ])
        _, participants, rejections = market_metrics(market)
        row = participants["test"]
        self.assertEqual(row["pnl"], 0)
        self.assertEqual(row["inventory"], 1)
        self.assertEqual(row["peak_abs_inventory"], 2)
        self.assertEqual(row["cash"], -100)
        self.assertEqual(row["max_drawdown"], 2)
        self.assertEqual(row["avg_slippage_ticks"], 0.0)
        self.assertEqual(row["fill_rate"], 1.0)
        self.assertEqual(sum(row["pnl"] for row in participants.values()), 0)
        self.assertEqual(participants["passive"]["fill_rate"], 0.0)
        self.assertIsNone(participants["passive"]["avg_slippage_ticks"])
        self.assertEqual(rejections, {})


if __name__ == "__main__":
    unittest.main()
