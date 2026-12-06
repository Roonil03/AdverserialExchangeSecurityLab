"""Replay each provider's wire format through the public CLI."""

import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from zlib import crc32

from exchange_lab.kraken_capture import _record
from tests.test_cli import run_cli


_TARDIS_HEADER = "exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount\n"


def _kraken_message(kind, bids, asks, checksum):
    def levels(rows):
        return "[" + ",".join(f'{{"price":{price},"qty":{qty}}}' for price, qty in rows) + "]"

    return (
        f'{{"channel":"book","type":"{kind}","data":[{{"symbol":"BTC/USD",'
        f'"timestamp":"2026-01-02T00:00:00.000000001Z","bids":{levels(bids)},'
        f'"asks":{levels(asks)},"checksum":{checksum}}}]}}'
    )


def _snapshot():
    return _kraken_message("snapshot", [("99.00", "2.00")], [("101.00", "1.00")], crc32(b"101001009900200"))


class RecordedMarketDataTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)

    def write(self, name, content):
        path = self.directory / name
        if path.suffix == ".gz":
            path.write_bytes(gzip.compress(content.encode("utf-8"), mtime=0))
        else:
            path.write_bytes(content.encode("utf-8"))
        return path

    def replay(self, *args, status=0):
        result = run_cli("replay-feed", *args)
        self.assertEqual(result.returncode, status, result.stderr)
        return json.loads(result.stdout)

    def test_kraken_preserves_scale_and_applies_all_updates_before_the_checksum(self):
        update = _kraken_message("update", [("99.0", "0"), ("99.0", "3.00")], [], crc32(b"10100100990300"))
        path = self.write("feed.ndjson", _snapshot() + "\n" + update + "\n")
        output = self.directory / "report.json"
        report = self.replay("kraken", path, "--output", output)
        observed = report["observed"]
        self.assertEqual(observed["reference"]["matches"], 2)
        self.assertEqual(observed["final_book"]["bids"], [["99", "3"]])
        self.assertEqual(observed["time"]["first_ns"] % 1_000_000_000, 1)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), report)
        self.assertEqual(self.replay("kraken", path), report)

    def test_kraken_checksum_mismatch_exits_nonzero_and_waits_for_fresh_snapshot(self):
        mismatch = _kraken_message("update", [("99.00", "4.00")], [], 0)
        update = _kraken_message("update", [("99.00", "2.00")], [], crc32(b"101001009900200"))
        path = self.write("feed.ndjson", "\n".join([_snapshot(), mismatch, update, _snapshot()]) + "\n")
        report = self.replay("kraken", path, "--limit", 3, status=1)["observed"]
        self.assertIsNone(report["final_book"])
        self.assertEqual(report["updates_while_unsynchronized"], 1)
        report = self.replay("kraken", path, status=1)["observed"]
        self.assertEqual(report["reference"]["first_mismatch_frame"], 2)
        self.assertEqual(report["reference"]["last_resynchronization_frame"], 4)
        self.assertEqual(report["reference"]["resynchronizations"], 1)
        self.assertIsNotNone(report["final_book"])

    def test_lobster_pairs_reference_rows_and_only_checks_visible_transitions(self):
        messages = self.write("messages.csv", (
            "34200.000000001,1,11,5,1010000,-1\n"
            "34200.000000001,1,12,2,1010000,-1\n"
            "34200.1,4,11,3,1010000,-1\n"
            "34200.2,1,13,2,1030000,-1\n"
            "34200.3,7,0,0,-1,-1\n"
        ))
        books = self.write("book.csv.gz", (
            "1010000,5,990000,5\n"
            "1010000,7,990000,5\n"
            "1010000,4,990000,5\n"
            "1010000,4,990000,5\n"
            "1010000,4,-9999999999,0\n"
        ))
        observed = self.replay("lobster", messages, "--orderbook", books)["observed"]
        self.assertEqual(observed["reference"]["matches"], 2)
        self.assertEqual(observed["reference"]["unverifiable_transitions"], 2)
        self.assertEqual(observed["visible_executed_shares"], 3)
        self.assertEqual(observed["message_counts"]["trading_halt"], 1)
        self.assertEqual(observed["final_book"]["asks"], [["101", "4"]])
        self.assertEqual(observed["final_book"]["bids"], [])

    def test_tardis_replays_complete_batches_skips_leading_updates_and_resets_on_new_snapshots(self):
        path = self.write("tardis.csv.gz", _TARDIS_HEADER + (
            "bitmex,XBTUSD,9,10,false,bid,98.00,1\n"
            "bitmex,XBTUSD,11,12,true,ask,101.00,2\n"
            "bitmex,XBTUSD,11,12,true,bid,99.00,3\n"
            "bitmex,XBTUSD,13,14,false,bid,99.00,0\n"
            "bitmex,XBTUSD,13,14,false,bid,100.00,4\n"
            "bitmex,XBTUSD,15,16,true,bid,94.00,5\n"
            "bitmex,XBTUSD,17,18,true,ask,101.00,6\n"
        ))
        limited = self.replay("tardis", path, "--limit", 3)
        self.assertTrue(limited["limit_reached"])
        self.assertEqual(limited["input"][0]["lines_read"], 7)
        self.assertEqual(limited["observed"]["final_book"]["bids"], [["100", "4"]])
        self.assertEqual(limited["observed"]["updates_while_unsynchronized"], 1)
        observed = self.replay("tardis", path)["observed"]
        self.assertEqual((observed["frames"], observed["snapshots"], observed["updates"]), (5, 3, 2))
        self.assertIsNone(observed["reference"])
        self.assertEqual(observed["final_book"]["bids"], [])
        self.assertEqual(observed["final_book"]["asks"], [["101", "6"]])

    def test_tardis_same_timestamp_rows_are_observed_together_even_across_a_snapshot_boundary(self):
        path = self.write("tardis.csv", _TARDIS_HEADER + (
            "bitmex,XBTUSD,1,5,false,bid,105,2\n"
            "bitmex,XBTUSD,2,5,true,ask,101,2\n"
            "bitmex,XBTUSD,3,5,true,bid,99,2\n"
            "bitmex,XBTUSD,4,5,false,bid,100,2\n"
        ))
        observed = self.replay("tardis", path)["observed"]
        self.assertEqual((observed["frames"], observed["level_rows"], observed["crossed_books"]), (1, 4, 0))
        self.assertEqual(observed["time"]["first_exchange_timestamp_ns"], 1000)
        self.assertEqual(observed["time"]["last_exchange_timestamp_ns"], 4000)
        self.assertEqual(observed["final_book"]["bids"], [["100", "2"], ["99", "2"]])

    def test_invalid_inputs_preserve_existing_output_and_input(self):
        input_path = self.write("messages.csv", "34200,1,11,1,1000000,1\n")
        book = self.write("book.csv", "")
        output = self.write("report.json", "previous report\n")
        failed = run_cli("replay-feed", "lobster", input_path, "--orderbook", book, "--output", output)
        self.assertEqual(failed.returncode, 2)
        self.assertIn("different row counts", failed.stderr)
        self.assertEqual(output.read_bytes(), b"previous report\n")
        failed = run_cli("replay-feed", "lobster", input_path, "--orderbook", book, "--output", input_path)
        self.assertEqual(failed.returncode, 2)
        self.assertIn("different from the feed inputs", failed.stderr)
        self.assertEqual(input_path.read_bytes(), b"34200,1,11,1,1000000,1\n")

    def test_capture_preserves_raw_decimal_tokens_and_subscribes_only_to_the_public_book(self):
        connection = Mock()
        connection.recv.side_effect = ['{"channel":"heartbeat"}', _snapshot(), TimeoutError()]
        content = io.StringIO()
        self.assertEqual(_record(connection, content, "BTC/USD", 10, 30), 2)
        self.assertEqual(json.loads(connection.send.call_args.args[0]), {
            "method": "subscribe",
            "params": {"channel": "book", "symbol": ["BTC/USD"], "depth": 10, "snapshot": True},
        })
        self.assertIn('"price":99.00,"qty":2.00', content.getvalue())
        path = self.write("capture.ndjson", content.getvalue())
        self.assertEqual(self.replay("kraken", path)["observed"]["reference"]["matches"], 1)
