import json
import unittest
from unittest.mock import patch

from exchange_lab import queue_audit
from exchange_lab.queue_audit import ChangeKind, LevelChange, LevelTape, estimate_queue


class IdenticalTapeTests(unittest.TestCase):
    def test_same_l2_paths_have_different_canonical_probe_fills(self):
        histories = queue_audit.hand_fixture()
        ahead, behind = histories["cancel_ahead"], histories["cancel_behind"]
        index = ahead["l2_probe_row_index"]
        self.assertEqual(index, behind["l2_probe_row_index"])
        self.assertEqual(ahead["l2_rows"][:index], behind["l2_rows"][:index])
        self.assertEqual(ahead["l2_rows"], behind["l2_rows"])
        self.assertEqual(
            [(row["tick_us"], row["kind"], row["before_lots"], row["after_lots"]) for row in ahead["l2_rows"]],
            [(0, "add", 0, 60), (0, "add", 60, 100), (0, "add", 100, 101),
             (10, "add", 101, 161), (20, "cancel", 161, 101), (30, "trade", 101, 51)],
        )
        self.assertEqual(ahead["canonical_orders_ahead_at_arrival"], ["old-sixty", "old-forty"])
        self.assertEqual(behind["canonical_orders_ahead_at_arrival"], ahead["canonical_orders_ahead_at_arrival"])
        self.assertEqual([event["order_id"] for event in ahead["canonical_events"] if event["kind"] == "canceled"],
                         ["old-sixty"])
        self.assertEqual([event["order_id"] for event in behind["canonical_events"] if event["kind"] == "canceled"],
                         ["later-sixty"])
        self.assertEqual((ahead["canonical_filled_lots"], behind["canonical_filled_lots"]), (1, 0))
        self.assertEqual(ahead["estimates"], behind["estimates"])
        self.assertEqual(ahead["estimates"]["conservative_fills"], 0)
        self.assertGreater(ahead["estimates"]["fill_probability"], 0)
        self.assertLess(ahead["estimates"]["fill_probability"], 0.5)
        self.assertTrue(all("order_id" not in row for row in ahead["l2_rows"]))

    def test_cancellation_beyond_behind_lots_moves_queue_and_no_model_overfills(self):
        tape = LevelTape((
            LevelChange(0, ChangeKind.ADD, 100, 101),
            LevelChange(1, ChangeKind.ADD, 101, 111),
            LevelChange(2, ChangeKind.CANCEL, 111, 91),
            LevelChange(3, ChangeKind.TRADE, 91, 0),
            LevelChange(4, ChangeKind.ADD, 0, 1_000),
            LevelChange(5, ChangeKind.TRADE, 1_000, 0),
        ), 0)
        estimate = estimate_queue(tape)
        self.assertEqual(estimate.conservative_fills, 1)
        self.assertEqual(estimate.fill_probability, 1.0)

    def test_unknown_size_disappearance_cannot_establish_a_fill(self):
        tape = LevelTape((
            LevelChange(0, ChangeKind.ADD, 8, 9),
            LevelChange(1, ChangeKind.UNKNOWN, 9, 0),
            LevelChange(2, ChangeKind.ADD, 0, 2),
            LevelChange(3, ChangeKind.TRADE, 2, 0),
        ), 0)
        self.assertEqual(estimate_queue(tape), queue_audit.QueueEstimate(0, 0.0))


class AuditTests(unittest.TestCase):
    def test_benchmark_reuses_background_and_is_repeatable(self):
        with patch.object(queue_audit, "_replay_probe", wraps=queue_audit._replay_probe) as replays:
            first = queue_audit.audit_queue(7, 8)
        calls = replays.call_args_list[:24]
        for index in range(0, len(calls), 3):
            batch = calls[index:index + 3]
            self.assertTrue(all(call.args[0] is batch[0].args[0] for call in batch))
            self.assertEqual([call.args[1] for call in batch], [0, 100, 1_000])
        self.assertEqual(first, queue_audit.audit_queue(7, 8))
        self.assertEqual(first, json.loads(json.dumps(first)))
        for report in first["latencies"]:
            self.assertEqual(report["probes"], 8)
            self.assertEqual(report["conservative"]["false_fills"], 0)
            self.assertLessEqual(report["fifo_fills"], 8)
            self.assertLessEqual(report["probabilistic"]["expected_fill_rate"], 1.0)

    def test_threshold_counts_expected_rate_and_brier_have_separate_denominators(self):
        scores = queue_audit._Scores()
        for truth, probability in ((1, 0.9), (1, 0.4), (0, 0.5), (0, 0.1)):
            scores.add(truth, probability)
        report = scores.report()
        self.assertEqual((report["false_fills"], report["false_fill_denominator"]), (1, 2))
        self.assertEqual((report["missed_fills"], report["miss_denominator"]), (1, 2))
        self.assertEqual(report["false_fill_rate"], 0.5)
        self.assertEqual(report["miss_rate"], 0.5)
        self.assertEqual(report["threshold_fill_rate_error_pp"], 0)
        self.assertAlmostEqual(report["expected_fill_rate_error_pp"], -2.5)
        self.assertAlmostEqual(report["brier_score"], 0.1575)
        all_misses = queue_audit._Scores()
        all_misses.add(1, 0.1)
        self.assertIsNone(all_misses.report()["false_fill_rate"])
        all_negatives = queue_audit._Scores()
        all_negatives.add(0, 0.1)
        self.assertIsNone(all_negatives.report()["miss_rate"])

    def test_trace_limit_keeps_summary_and_exposes_all_pairwise_disagreements(self):
        result = queue_audit.audit_queue(7, 40, trace_limit=40)
        compact = queue_audit.audit_queue(7, 40, trace_limit=0)
        for full, summary in zip(result["latencies"], compact["latencies"]):
            counts = full["disagreement_counts"]
            traces = full["disagreement_traces"]
            self.assertEqual(counts, summary["disagreement_counts"])
            self.assertEqual(summary["disagreement_traces"], [])
            self.assertEqual(len(traces), counts["either_model_vs_fifo"])
            between_models = sum(trace["threshold_disagreements"]["between_models"] for trace in traces)
            self.assertEqual(between_models, counts["between_models"])
            self.assertEqual(counts["either_model_vs_fifo"], between_models + counts["both_models_vs_fifo"])
            for model in ("conservative", "probabilistic"):
                errors = sum(trace["threshold_disagreements"][f"{model}_vs_fifo"] for trace in traces)
                self.assertEqual(errors, full[model]["false_fills"] + full[model]["missed_fills"])


if __name__ == "__main__":
    unittest.main()
