"""Reconstruct native historical CSV fixtures with independently specified book states."""

from decimal import localcontext
import gzip
import hashlib
from pathlib import Path
import tempfile
import unittest

from exchange_lab.market_data import replay_feed


TARDIS_HEADER = "exchange,symbol,timestamp,local_timestamp,is_snapshot,side,price,amount\n"


class HistoricalFeedTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.directory = Path(workspace.name)

    def write(self, name, rows):
        path = self.directory / name
        contents = rows.encode("utf-8")
        path.write_bytes(gzip.compress(contents, mtime=0) if path.suffix == ".gz" else contents)
        return path

    def test_lobster_keeps_native_pairs_at_equal_ticks_through_trade_and_halt_rows(self):
        message_rows = (
            "34200.000000001,1,11,8,1000001,1\n"
            "34200.000000001,4,11,3,1000001,1\n"
            "34200.000000002,5,0,12,1005001,-1\n"
            "34200.000000003,6,0,100,1005001,1\n"
            "34200.000000004,7,0,0,-1,-1\n"
            "34200.000000005,7,0,0,0,-1\n"
            "34200.000000006,7,0,0,1,-1\n"
            "34200.000000007,2,22,1,1010002,-1\n"
            "34200.000000008,3,11,5,1000001,1\n"
        )
        messages = self.write("messages.csv", message_rows)
        after_execution = "1010002,9,1000001,5,9999999999,0,990003,4\n"
        book_rows = (
            "1010002,9,1000001,8,9999999999,0,990003,4\n"
            + after_execution * 6
            + "1010002,8,1000001,5,9999999999,0,990003,4\n"
            + "1010002,8,990003,4,9999999999,0,-9999999999,0\n"
        )
        books = self.write("orderbook.csv.gz", book_rows)
        with localcontext() as context:
            context.prec = 6
            replay = replay_feed("lobster", messages, orderbook=books)

        self.assertEqual(replay["status"], "ok")
        self.assertEqual([source["lines_read"] for source in replay["input"]], [9, 9])
        self.assertEqual(replay["input"][1]["decompressed_prefix_sha256"], hashlib.sha256(book_rows.encode()).hexdigest())
        observed = replay["observed"]
        self.assertEqual(observed["time"]["first_ns"], 34_200_000_000_001)
        self.assertEqual(observed["time"]["last_ns"], 34_200_000_000_008)
        self.assertEqual(observed["message_counts"], {
            "submission": 1, "partial_cancel": 1, "deletion": 1, "visible_execution": 1,
            "hidden_execution": 1, "cross_trade": 1, "trading_halt": 3,
        })
        self.assertEqual(observed["visible_executed_shares"], 3)
        self.assertEqual(observed["reference"]["matches"], 3)
        self.assertEqual(observed["reference"]["unverifiable_transitions"], 1)
        self.assertEqual(observed["final_book"]["bids"], [["99.0003", "4"]])
        self.assertEqual(observed["final_book"]["asks"], [["101.0002", "8"]])

    def test_lobster_rejects_invalid_native_rows(self):
        valid_message = "34200.000000001,1,11,8,1000001,1\n"
        valid_book = "1010002,9,1000001,8\n"
        for message, expected in (
            ("34200.000000001" + "0" * 64 + "1,1,11,8,1000001,1\n", "invalid LOBSTER timestamp"),
            ("34200,7,1,0,-1,-1\n", "invalid LOBSTER halt indicator"),
            ("34200,7,0,0,0,1\n", "invalid LOBSTER halt indicator"),
            ("34200,7,0,0,2,-1\n", "invalid LOBSTER halt indicator"),
            ("34200,4,11,0,1000001,1\n", "positive share quantity"),
        ):
            with self.subTest(message=message):
                messages = self.write("messages.csv.gz", message)
                books = self.write("orderbook.csv", valid_book)
                with self.assertRaisesRegex(ValueError, expected):
                    replay_feed("lobster", messages, orderbook=books)

        messages = self.write("messages.csv", valid_message)
        for book, expected in (
            ("9999999999,3,1000001,8\n", "invalid LOBSTER empty-level placeholder"),
            ("1010002,9,9999999999,0\n", "invalid LOBSTER empty-level placeholder"),
            ("9999999999,0,1000001,8,1010002,9,-9999999999,0\n", "ahead of placeholders"),
            ("\n" + valid_book, "empty CSV row"),
            (valid_book * 2, "different row counts"),
        ):
            with self.subTest(book=book):
                books = self.write("orderbook.csv.gz", book)
                with self.assertRaisesRegex(ValueError, expected):
                    replay_feed("lobster", messages, orderbook=books)

    def test_tardis_uses_collector_batches_and_exact_last_value_per_price(self):
        path = self.write("incremental_book_L2.csv.gz", TARDIS_HEADER + (
            "bitmex,XBTUSD,11,20,false,bid,98,1\n"
            "bitmex,XBTUSD,10,21,true,ask,101.000000000000000001,3\n"
            "bitmex,XBTUSD,9,21,true,bid,100.000000000000000001,2\n"
            "bitmex,XBTUSD,9,21,true,bid,99.8,1\n"
            "bitmex,XBTUSD,12,22,false,bid,102.000000000000000001,0.123456789012345678901\n"
            "bitmex,XBTUSD,4,22,false,ask,101.000000000000000001,0\n"
            "bitmex,XBTUSD,3,22,false,ask,103.100000000000000001,3\n"
            "bitmex,XBTUSD,2,22,false,bid,102.000000000000000001,0.000000000000000000004\n"
            "bitmex,XBTUSD,1,22,false,bid,99.8,0\n"
        ))
        with localcontext() as context:
            context.prec = 6
            observed = replay_feed("tardis", path)["observed"]

        self.assertEqual((observed["frames"], observed["snapshots"], observed["updates"]), (3, 1, 2))
        self.assertEqual(observed["updates_while_unsynchronized"], 1)
        self.assertEqual(observed["crossed_books"], 0)
        self.assertEqual(observed["time"], {
            "clock": "collector_utc_ns", "first_ns": 20_000, "last_ns": 22_000,
            "first_exchange_timestamp_ns": 11_000, "last_exchange_timestamp_ns": 1_000,
        })
        self.assertEqual(observed["final_book"]["bids"], [
            ["102.000000000000000001", "0.000000000000000000004"], ["100.000000000000000001", "2"],
        ])
        self.assertEqual(observed["final_book"]["asks"], [["103.100000000000000001", "3"]])

    def test_tardis_adjacent_snapshots_replace_the_book_at_each_new_collector_timestamp(self):
        path = self.write("incremental_book_L2.csv", TARDIS_HEADER + (
            "hyperliquid,ETH,10,11,true,ask,101,1\n"
            "hyperliquid,ETH,10,11,true,bid,99,2\n"
            "hyperliquid,ETH,10,12,true,ask,103,3\n"
            "hyperliquid,ETH,10,12,true,bid,98,4\n"
        ))
        observed = replay_feed("tardis", path)["observed"]
        self.assertEqual((observed["frames"], observed["snapshots"], observed["updates"]), (2, 2, 0))
        self.assertEqual(observed["final_book"]["bids"], [["98", "4"]])
        self.assertEqual(observed["final_book"]["asks"], [["103", "3"]])

    def test_tardis_rejects_malformed_or_mixed_input(self):
        snapshot = "bitmex,XBTUSD,10,11,true,bid,99,2\n"
        for row, expected in (
            ("bitmex,XBTUSD,11,10,false,bid,99,4\n", "local_timestamp moved backwards"),
            ("bitmex,ETHUSD,11,12,false,bid,99,4\n", "one exchange and symbol"),
            ("bitmex,XBTUSD,11,12,false,bid,99,-2\n", "invalid amount"),
            ("bitmex,XBTUSD,11,12,false,bid,99,NaN\n", "invalid amount"),
            ("bitmex,XBTUSD,11,12,true,bid,99\n", "incorrect Tardis field count"),
        ):
            with self.subTest(row=row):
                path = self.write("incremental_book_L2.csv.gz", TARDIS_HEADER + snapshot + row)
                with self.assertRaisesRegex(ValueError, expected):
                    replay_feed("tardis", path)
