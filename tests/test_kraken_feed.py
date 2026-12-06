"""Validate Kraken's native book protocol without opening a connection."""

from argparse import Namespace
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from zlib import crc32

from exchange_lab.__main__ import _run_kraken_capture
from exchange_lab.feed_sources import kraken_book_frames, kraken_message
from exchange_lab.kraken_capture import _record
from exchange_lab.market_data import replay_feed


def _book(kind, bids, asks, checksum, *, symbol="BTC/USD"):
    def rows(values):
        return "[" + ",".join(f'{{"price":{price},"qty":{quantity}}}' for price, quantity in values) + "]"

    return (
        f'{{"channel":"book","type":"{kind}","data":[{{"symbol":"{symbol}",'
        f'"bids":{rows(bids)},"asks":{rows(asks)},"checksum":{checksum}}}]}}'
    )


def _ack(*, symbol="BTC/USD", depth=10, snapshot=True):
    return json.dumps({
        "method": "subscribe", "success": True,
        "result": {"channel": "book", "symbol": symbol, "depth": depth, "snapshot": snapshot},
    })


def _connection(*messages):
    connection = Mock()
    connection.recv.side_effect = [*messages, TimeoutError()]
    return connection


_SNAPSHOT = _book("snapshot", [("99.00", "2.00")], [("101.00", "1.00")], crc32(b"101001009900200"))


class KrakenWireTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "kraken.ndjson"

    def replay(self, *messages):
        self.path.write_text("\n".join(messages) + "\n", encoding="utf-8")
        return replay_feed("kraken", self.path)["observed"]

    def test_matches_kraken_published_checksum_snapshot(self):
        # Data values from https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2#example
        bids = [
            ("45283.5", "0.10000000"), ("45283.4", "1.54582015"), ("45282.1", "0.10000000"),
            ("45281.0", "0.10000000"), ("45280.3", "1.54592586"), ("45279.0", "0.07990000"),
            ("45277.6", "0.03310103"), ("45277.5", "0.30000000"), ("45277.3", "1.54602737"),
            ("45276.6", "0.15445238"),
        ]
        asks = [
            ("45285.2", "0.00100000"), ("45286.4", "1.54571953"), ("45286.6", "1.54571109"),
            ("45289.6", "1.54560911"), ("45290.2", "0.15890660"), ("45291.8", "1.54553491"),
            ("45294.7", "0.04454749"), ("45296.1", "0.35380000"), ("45297.5", "0.09945542"),
            ("45299.5", "0.18772827"),
        ]
        snapshot = _book("snapshot", bids, asks, 3310070434)
        output = io.StringIO()
        status = '{"channel":"status","type":"update","data":[{"system":"online"}]}'
        self.assertEqual(_record(_connection(status, _ack(), snapshot), output, "BTC/USD", 10, 1), 3)
        self.assertIn("0.10000000", output.getvalue())
        observed = self.replay(*output.getvalue().splitlines())
        self.assertEqual(observed["reference"]["matches"], 1)
        self.assertIsNone(observed["time"]["first_ns"])
        self.assertEqual(observed["final_book"]["asks"][0], ["45285.2", "0.001"])

    def test_matches_published_matic_checksums_with_original_decimal_scales(self):
        # The L2 reference display strips some trailing zeros. The CRCs require 4 price and 8 quantity digits.
        # https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/book.md
        bids = [
            ("0.5666", "4831.75496356"), ("0.5665", "6658.22734739"), ("0.5664", "18724.91513344"),
            ("0.5663", "11563.92544914"), ("0.5662", "14006.65365711"), ("0.5661", "17454.85679807"),
            ("0.5660", "18097.15470000"), ("0.5659", "33644.89175666"), ("0.5658", "148.34640000"),
            ("0.5657", "606.70854372"),
        ]
        asks = [
            ("0.5668", "4410.79769741"), ("0.5669", "4655.40412487"), ("0.5670", "49844.89424998"),
            ("0.5671", "24306.41678000"), ("0.5672", "29783.25223475"), ("0.5673", "57234.71239278"),
            ("0.5674", "45065.04744000"), ("0.5675", "5912.76380354"), ("0.5676", "42514.92434778"),
            ("0.5677", "36304.08470220"),
        ]
        snapshot = _book("snapshot", bids, asks, 2439117997, symbol="MATIC/USD")
        update = _book("update", [("0.5657", "1098.39475580")], [], 2114181697, symbol="MATIC/USD")
        output = io.StringIO()
        self.assertEqual(_record(_connection(_ack(symbol="MATIC/USD"), snapshot, update), output, "MATIC/USD", 10, 1), 3)
        self.assertEqual(self.replay(*output.getvalue().splitlines())["reference"]["matches"], 2)
        unpadded = snapshot.replace("0.5660", "0.566")
        self.assertEqual(self.replay(unpadded)["reference"]["mismatches"], 1)

    def test_truncation_does_not_restore_implicitly_removed_levels(self):
        bids = [(str(price), "1") for price in range(100, 90, -1)]
        asks = [("200", "1")]

        def expected_crc(top_bids):
            return crc32(("2001" + "".join(price + quantity for price, quantity in top_bids)).encode("ascii"))

        snapshot = _book("snapshot", bids, asks, expected_crc(bids))
        insert = _book("update", [("101", "1")], [], expected_crc([("101", "1"), *bids[:9]]))
        remove = _book("update", [("101", "0")], [], expected_crc(bids[:9]))
        observed = self.replay(snapshot, insert, remove)
        self.assertEqual(observed["reference"]["matches"], 3)
        self.assertEqual(observed["final_book"]["bids"], [["100", "1"], *[list(level) for level in bids[1:9]]])

    def test_rejects_malformed_snapshots(self):
        invalid = (
            (_SNAPSHOT.replace('"asks":[{"price":101.00,"qty":1.00}],', ""), "invalid Kraken asks"),
            (_book("snapshot", [("99.0", "1"), ("99.00", "2")], [], 0), "duplicate Kraken bids price"),
            (_book("snapshot", [("99", "0")], [], 0), "invalid quantity"),
            (_book("snapshot", [('"99.00"', "1")], [], 0), "must be JSON numbers"),
        )
        for raw, reason in invalid:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.replay(raw)

    def test_tracks_exponent_scale_and_checks_timestamp_offsets(self):
        snapshot = _book("snapshot", [("99", "1.0e-7")], [], crc32(b"9910"))
        message = snapshot.replace('"checksum":', '"timestamp":"2026-01-02T00:00:00.123456789+00:00","checksum":')
        observed = self.replay(message)
        self.assertEqual(observed["time"]["first_ns"] % 1_000_000_000, 123456789)
        self.assertEqual(observed["reference"]["matches"], 1)
        equivalent = message.replace("00:00:00.123456789+00:00", "05:30:00.123456789+05:30")
        self.assertEqual(self.replay(equivalent)["time"], observed["time"])
        for invalid in (
            message.replace("+00:00", "+00:60"),
            message.replace("+00:00", "-00:61"),
            message.replace("+00:00", "+24:01"),
            message.replace("T00:00:00", "T00:60:00"),
            message.replace("T00:00:00", "T00:00:61"),
        ):
            with self.subTest(message=invalid), self.assertRaisesRegex(ValueError, "invalid Kraken timestamp"):
                self.replay(invalid)

    def test_control_and_subscription_messages_are_not_snapshots(self):
        fake = _SNAPSHOT.replace('{"channel":', '{"method":"pong","channel":')
        self.assertEqual(kraken_book_frames(kraken_message(fake), 10), ())
        with self.assertRaisesRegex(ValueError, "no book snapshot"):
            self.replay('{"channel":"heartbeat"}', _ack(), fake)
        with self.assertRaisesRegex(ValueError, "no Kraken snapshot"):
            _record(_connection(fake, _ack()), io.StringIO(), "BTC/USD", 10, 1)

    def test_unidentifiable_trailing_messages_fail_and_pong_envelopes_remain_controls(self):
        time_fields = '"req_id":101,"time_in":"2023-09-24T14:10:23.799685Z","time_out":"2023-09-24T14:10:23.799703Z"'
        pong = '{"method":"pong",' + time_fields + "}"
        methodless = "{" + time_fields + "}"
        self.assertEqual(self.replay(_SNAPSHOT, pong, methodless)["frames"], 1)
        for invalid in ("{}", '{"type":"update","data":[]}', '{"req_id":101}', '{"type":"snapshot",' + time_fields + "}"):
            with self.subTest(message=invalid):
                with self.assertRaisesRegex(ValueError, "unidentifiable Kraken message"):
                    self.replay(_SNAPSHOT, invalid)
                with self.assertRaisesRegex(ValueError, "unidentifiable Kraken message"):
                    _record(_connection(_SNAPSHOT, invalid), io.StringIO(), "BTC/USD", 10, 1)

    def test_mixed_case_kraken_pairs_keep_their_wire_spelling(self):
        symbol = "AAPLx/USD"
        snapshot = _SNAPSHOT.replace("BTC/USD", symbol)
        output = io.StringIO()
        self.assertEqual(_record(_connection(_ack(symbol=symbol), snapshot), output, symbol, 10, 1), 2)
        self.assertEqual(self.replay(*output.getvalue().splitlines())["symbol"], symbol)

    def test_rejects_mismatched_and_malformed_acknowledgements(self):
        with self.assertRaisesRegex(ValueError, "replay depth differs"):
            self.replay(_ack(depth=25), _SNAPSHOT)
        with self.assertRaisesRegex(ValueError, "one exchange and symbol"):
            self.replay(_ack(symbol="ETH/USD"), _SNAPSHOT)
        invalid = (
            (_ack(symbol="ETH/USD"), "instead of BTC/USD"),
            (_ack(depth=25), "requested book depth"),
            (_ack(snapshot=False), "requested snapshot"),
            (_ack().replace('"success": true', '"success": 1'), "invalid Kraken subscription acknowledgement"),
            ('{"method":"subscribe","success":false,"error":"symbol not supported"}', "rejected the subscription"),
        )
        for raw, reason in invalid:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                _record(_connection(raw, _SNAPSHOT), io.StringIO(), "BTC/USD", 10, 1)

    def test_capture_checks_update_and_preserves_existing_output_on_failure(self):
        bad_update = _book("update", [("99.00", "4.00")], [], 0)

        def capture(output, *, symbol, depth, seconds):
            return _record(_connection(_ack(), _SNAPSHOT, bad_update), output, symbol, depth, seconds)

        self.path.write_bytes(b"previous capture\n")
        args = Namespace(output=self.path, symbol="BTC/USD", depth=10, seconds=1)
        with patch("exchange_lab.kraken_capture.capture_kraken", side_effect=capture):
            with self.assertRaisesRegex(ValueError, "checksum mismatch at captured message 3"):
                _run_kraken_capture(args)
        self.assertEqual(self.path.read_bytes(), b"previous capture\n")

    def test_capture_rejects_pre_snapshot_updates_unexpected_pairs_and_bad_snapshot_crc(self):
        invalid = (
            (_book("update", [("99", "1")], [], 0), "update before its snapshot"),
            (_SNAPSHOT.replace("BTC/USD", "ETH/USD"), "sent a book for ETH/USD"),
            (_book("snapshot", [("99", "1")], [], 0), "checksum mismatch"),
            (_book("snapshot", [("99", "0")], [], 0), "invalid quantity"),
        )
        for raw, reason in invalid:
            with self.subTest(reason=reason):
                output = io.StringIO()
                with self.assertRaisesRegex(ValueError, reason):
                    _record(_connection(raw), output, "BTC/USD", 10, 1)
                self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
