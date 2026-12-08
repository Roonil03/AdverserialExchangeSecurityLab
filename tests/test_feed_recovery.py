"""Exercise independent verification and the recovery publication gate."""

from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from exchange_lab.book import Side
from exchange_lab.feed_recovery import RecoveryGate, RecoveryState, SequencedFrame, compare_recovery
from exchange_lab.feed_sources import BookFrame


ROOT = Path(__file__).resolve().parents[1]


def expected_digest(sequence):
    levels = f'{{"asks":[["101","2"]],"bids":[["100","{sequence + 1}"]]}}'
    return sha256(levels.encode("ascii")).hexdigest()


def delivery(sequence, tick, *, snapshot=False, quantity=None):
    quantity = sequence + 1 if quantity is None else quantity
    rows = [(Side.BUY, Decimal(100), Decimal(quantity))]
    if snapshot:
        rows.append((Side.SELL, Decimal(101), Decimal(2)))
    return SequencedFrame(sequence, tick, BookFrame(snapshot, tuple(rows), None, "FIXTURE/TEST", "synthetic"))


def gate():
    return RecoveryGate(
        delivery(0, 0, snapshot=True), expected_hashes={seq: expected_digest(seq) for seq in range(9)},
        checkpoint_sequences=(1, 3, 5), depth=2,
    )


class RecoveryGateTests(unittest.TestCase):
    def assert_blocked(self, gate, observed, state, reason):
        self.assertEqual(observed["state"], state.value)
        self.assertEqual(observed["reason"], reason)
        self.assertIsNone(observed["trusted_sha256"])
        self.assertIsNone(gate.trusted_book)

    def test_loss_blocks_delayed_updates_until_a_new_snapshot_and_contiguous_update_match(self):
        recovery = gate()
        self.assertEqual(recovery.state, RecoveryState.HEALTHY)
        self.assertEqual(recovery.receive(delivery(1, 1))["trusted_sha256"], expected_digest(1))
        self.assert_blocked(recovery, recovery.receive(delivery(3, 3)), RecoveryState.STALE, "sequence_gap")
        self.assert_blocked(recovery, recovery.receive(delivery(2, 4)), RecoveryState.STALE, "awaiting_snapshot")
        self.assert_blocked(
            recovery, recovery.receive(delivery(1, 5, snapshot=True)), RecoveryState.STALE, "old_snapshot",
        )
        self.assert_blocked(
            recovery, recovery.receive(delivery(3, 6, snapshot=True, quantity=99)),
            RecoveryState.STALE, "snapshot_mismatch",
        )
        snapshot = recovery.receive(delivery(3, 7, snapshot=True))
        self.assert_blocked(recovery, snapshot, RecoveryState.RECOVERING, "snapshot_accepted")
        self.assertEqual(snapshot["candidate_sha256"], expected_digest(3))
        decision = recovery.receive(delivery(4, 10))
        self.assertEqual(decision["state"], RecoveryState.VERIFIED.value)
        self.assertEqual(decision["trusted_sha256"], expected_digest(4))
        self.assertEqual(recovery.trusted_book["bids"], [["100", "5"]])

    def test_corrupted_contiguous_update_requires_a_fresh_later_snapshot(self):
        recovery = gate()
        recovery.receive(delivery(3, 3))
        recovery.receive(delivery(3, 4, snapshot=True))
        self.assert_blocked(
            recovery, recovery.receive(delivery(4, 5, quantity=42)), RecoveryState.STALE, "update_mismatch",
        )
        self.assert_blocked(recovery, recovery.receive(delivery(4, 6)), RecoveryState.STALE, "awaiting_snapshot")
        self.assert_blocked(
            recovery, recovery.receive(delivery(3, 7, snapshot=True)), RecoveryState.STALE, "old_snapshot",
        )
        self.assert_blocked(
            recovery, recovery.receive(delivery(5, 8, snapshot=True)), RecoveryState.RECOVERING, "snapshot_accepted",
        )
        self.assertEqual(recovery.receive(delivery(6, 9))["trusted_sha256"], expected_digest(6))

    def test_duplicate_gap_and_missing_payload_close_the_gate_while_recovering(self):
        for frame, reason in (
            (delivery(3, 5), "duplicate_sequence"),
            (delivery(5, 5), "sequence_gap"),
            (SequencedFrame(4, 5, None), "missing_payload"),
        ):
            with self.subTest(reason=reason):
                recovery = gate()
                recovery.receive(delivery(3, 3))
                recovery.receive(delivery(3, 4, snapshot=True))
                self.assert_blocked(recovery, recovery.receive(frame), RecoveryState.STALE, reason)

    def test_matching_hash_requires_approved_checkpoint_and_known_identity(self):
        recovery = gate()
        recovery.receive(delivery(3, 3))
        unapproved = recovery.receive(delivery(4, 4, snapshot=True))
        self.assert_blocked(recovery, unapproved, RecoveryState.STALE, "unapproved_snapshot")
        substitute = delivery(5, 5, snapshot=True)
        substitute = replace(substitute, frame=replace(substitute.frame, symbol="OTHER/TEST"))
        self.assert_blocked(recovery, recovery.receive(substitute), RecoveryState.STALE, "wrong_feed")
        self.assert_blocked(
            recovery, recovery.receive(delivery(5, 6, snapshot=True)), RecoveryState.RECOVERING, "snapshot_accepted",
        )
        self.assertEqual(recovery.receive(delivery(6, 7))["trusted_sha256"], expected_digest(6))

    def test_healthy_or_verified_publication_requires_valid_payload_and_reference(self):
        recovery = gate()
        self.assert_blocked(
            recovery, recovery.receive(delivery(1, 1, quantity=20)), RecoveryState.STALE, "update_mismatch",
        )
        recovery.receive(delivery(3, 3, snapshot=True))
        self.assertEqual(recovery.receive(delivery(4, 4))["state"], RecoveryState.VERIFIED.value)
        extra = delivery(5, 5)
        invalid = replace(extra, frame=replace(extra.frame, levels=extra.frame.levels * 2))
        self.assert_blocked(recovery, recovery.receive(invalid), RecoveryState.STALE, "duplicate_price_level")


class RecoveryComparisonTests(unittest.TestCase):
    def test_one_hundred_seeded_trials_compare_publications_and_reference_state(self):
        report = compare_recovery()
        self.assertEqual(report["status"], "ok")
        result = report["summary"]
        self.assertEqual(result["trials_by_continuity_fault"], {"omitted": 50, "delayed": 50})
        self.assertEqual(result["verified_trials"], 100)
        self.assertEqual(result["guarded_exact_at_verification"], 100)
        self.assertEqual(result["guarded_exact_final_book"], 100)
        self.assertEqual(result["guarded_unverified_outputs"], 0)
        self.assertEqual(result["guarded_state_mismatches"], 0)
        self.assertEqual(result["ungated_unverified_outputs"], 550)
        self.assertEqual(result["ungated_state_mismatches"], 300)
        self.assertEqual(result["ungated_exact_final_book"], 100)
        self.assertEqual(result["snapshot_to_verified_simulated_ticks"]["min"], 1)
        self.assertEqual(result["snapshot_to_verified_simulated_ticks"]["max"], 5)
        for run in report["trials"]:
            with self.subTest(seed=run["seed"]):
                trace = run["trace"]
                states = list(dict.fromkeys(row["state"] for row in trace))
                self.assertEqual(states, ["healthy", "stale", "recovering", "verified"])
                for row in trace:
                    if row["state"] in ("stale", "recovering"):
                        self.assertIsNone(row["trusted_sha256"])
                    else:
                        self.assertEqual(row["trusted_sha256"], row["expected_sha256"])
                missing = run["manifest"]["missing_at_sequence"]
                self.assertEqual(any(row["sequence"] == missing for row in trace), run["manifest"]["continuity_fault"] == "delayed")

    def test_wall_clock_appears_only_in_separate_opt_in_section(self):
        ordinary = compare_recovery(seed=7, trials=2)
        measured = compare_recovery(seed=7, trials=2, wall_clock=True)
        timing = measured.pop("wall_clock")
        self.assertEqual(ordinary, measured)
        self.assertEqual([row["seed"] for row in timing["trials"]], [7, 8])
        self.assertTrue(all(row["snapshot_to_verified_ns"] >= 0 for row in timing["trials"]))

    def test_module_cli_saves_reproducible_manifest_and_trace(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.json"
            command = [
                sys.executable, "-B", "-m", "exchange_lab.feed_recovery", "--trials", "2", "--output", str(path),
            ]
            first = subprocess.run(command, cwd=ROOT, check=True, text=True, capture_output=True, timeout=15)
            original = path.read_bytes()
            report = json.loads(original)
            self.assertEqual(json.loads(first.stdout)["summary"], report["summary"])
            self.assertEqual(report["manifest"]["trials"], 2)
            trial = report["trials"][0]
            reference = trial["manifest"]["expected_states"]
            hashed = sha256(json.dumps(reference, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
            self.assertEqual(trial["manifest"]["reference_sha256"], hashed)
            self.assertEqual(len(reference), 21)
            self.assertIn("levels", report["trials"][0]["trace"][0])
            subprocess.run(command, cwd=ROOT, check=True, capture_output=True, timeout=15)
            self.assertEqual(path.read_bytes(), original)
