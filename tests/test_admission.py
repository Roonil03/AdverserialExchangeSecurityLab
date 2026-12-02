import json
import unittest

from exchange_lab.admission import AdmissionSchedule, compare_admission


class AdmissionTests(unittest.TestCase):
    def test_matched_delays_change_fills_and_pnl(self):
        result = compare_admission(7)
        self.assertEqual(result, compare_admission(7))
        self.assertEqual(result, json.loads(json.dumps(result)))
        clean, scenario = (result["runs"][arm] for arm in ("clean", "scenario"))
        self.assertEqual(len(result["manifest"]["delayed_order_ids"]), 8)
        self.assertEqual(result["manifest"]["source_workload_hash"], clean["admission"]["admitted_workload_hash"])
        self.assertEqual(clean["admission"]["submit_attempts"], scenario["admission"]["submit_attempts"])
        self.assertNotEqual(clean["market"]["state_hash"], scenario["market"]["state_hash"])
        self.assertEqual((clean["market"]["executed_lots"], scenario["market"]["executed_lots"]), (133, 127))
        self.assertEqual(result["participant_deltas_from_clean"]["scenario"]["flow"]["pnl"], 28)
        self.assertEqual(scenario["admission"]["prearrival_cancel_rejections"], 8)
        self.assertEqual(scenario["admission"]["max_arrival_latency_ticks"], 4)

    def test_age_guard_rejects_late_orders_and_preserves_clean_control(self):
        result = compare_admission(7)
        clean, scenario, defended, control = (
            result["runs"][arm] for arm in ("clean", "scenario", "defended", "clean_defended")
        )
        self.assertEqual(control["market"], clean["market"])
        self.assertEqual(control["participants"], clean["participants"])
        self.assertEqual(control["admission"]["expired_submits"], 0)
        self.assertEqual(scenario["admission"]["expired_submits"], 0)
        self.assertEqual(defended["admission"]["expired_submits"], 8)
        self.assertEqual(defended["admission"]["prearrival_cancel_rejections"], 8)
        self.assertEqual(defended["admission"]["invariant_violations"], 0)
        self.assertLess(defended["participants"]["maker"]["pnl"], scenario["participants"]["maker"]["pnl"])
        self.assertNotEqual(defended["market"]["event_hash"], clean["market"]["event_hash"])

    def test_guard_allows_arrivals_within_threshold(self):
        result = compare_admission(7, max_age=4)
        scenario, defended = (result["runs"][arm] for arm in ("scenario", "defended"))
        self.assertEqual(defended["market"], scenario["market"])
        self.assertEqual(defended["admission"]["expired_submits"], 0)

    def test_schedule_and_guard_are_bounded(self):
        for settings in ({"ticks": 65}, {"first": 0}, {"every": True}, {"count": 17}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                AdmissionSchedule(**settings)
        with self.assertRaises(ValueError):
            compare_admission(7, max_age=-1)
        short = compare_admission(7, steps=1)
        self.assertEqual(short["manifest"]["delayed_order_ids"], [])
        self.assertEqual(short["runs"]["scenario"]["market"], short["runs"]["clean"]["market"])


if __name__ == "__main__":
    unittest.main()
