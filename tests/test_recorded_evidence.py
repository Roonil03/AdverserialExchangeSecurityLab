"""Verify the published recordings from input bytes to portable book hashes."""

from contextlib import redirect_stdout
import gzip
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from exchange_lab.__main__ import main
from tests.test_cli import run_cli


RECORDINGS = Path(__file__).resolve().parents[1] / "examples" / "recorded"
EXPECTED_LEVELS = b'{"asks":[["101.0001","5"]],"bids":[["100.0001","4"]]}'


class RecordedEvidenceTests(unittest.TestCase):
    def test_offline_replays_identify_input_bytes_and_agree_on_observed_state(self):
        with tempfile.TemporaryDirectory() as directory:
            archived = Path(directory) / "tardis.csv.gz"
            archived.write_bytes(gzip.compress((RECORDINGS / "tardis.csv").read_bytes(), mtime=0))
            books = RECORDINGS / "lobster-orderbook.csv"
            cases = [
                ("kraken", RECORDINGS / "kraken.ndjson", []),
                ("lobster", RECORDINGS / "lobster-message.csv", ["--orderbook", str(books)]),
                ("tardis", RECORDINGS / "tardis.csv", []),
                ("tardis", archived, []),
            ]
            for source, path, options in cases:
                with self.subTest(path=path.name):
                    output = Path(directory) / "report.json"
                    args = ["replay-feed", source, str(path), *options, "--output", str(output)]
                    with patch("socket.socket", side_effect=AssertionError("replay opened a socket")), \
                         patch("exchange_lab.book.OrderBook.apply", side_effect=AssertionError("synthetic match")), \
                         redirect_stdout(io.StringIO()):
                        main(args)
                    first = output.read_bytes()
                    rerun = run_cli(*args)
                    self.assertEqual(rerun.returncode, 0, rerun.stderr)
                    self.assertEqual(output.read_bytes(), first)
                    report = json.loads(first)
                    book = report["observed"]["final_book"]
                    self.assertEqual(book["state_sha256"], hashlib.sha256(EXPECTED_LEVELS).hexdigest())
                    self.assertEqual(book["asks"], [["101.0001", "5"]])
                    self.assertEqual(book["bids"], [["100.0001", "4"]])
                    inputs = [path, books] if source == "lobster" else [path]
                    self.assertEqual(len(report["input"]), len(inputs))
                    for item, supplied in zip(report["input"], inputs):
                        raw = supplied.read_bytes()
                        data = gzip.decompress(raw) if supplied.suffix == ".gz" else raw
                        self.assertEqual(item["decompressed_bytes_read"], len(data))
                        self.assertEqual(item["decompressed_prefix_sha256"], hashlib.sha256(data).hexdigest())

    def test_parse_and_reference_failures_leave_last_good_report_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            output.write_bytes(b"last verified report\n")
            samples = [
                ("kraken", "bad.ndjson", (RECORDINGS / "kraken.ndjson").read_bytes() + b"{", [], 2),
                ("kraken", "crc.ndjson", (RECORDINGS / "kraken.ndjson").read_bytes().replace(b"2665953638", b"0"), [], 1),
                ("lobster", "short.csv", b"43200,1,10,2,1000001,1\n", ["--orderbook", RECORDINGS / "lobster-orderbook.csv"], 2),
                ("tardis", "bad.csv", (RECORDINGS / "tardis.csv").read_bytes() + b"bad,row\n", [], 2),
                ("tardis", "broken.csv.gz", gzip.compress((RECORDINGS / "tardis.csv").read_bytes())[:-5], [], 2),
            ]
            for provider, name, content, options, status in samples:
                with self.subTest(name=name):
                    path = Path(directory) / name
                    path.write_bytes(content)
                    result = run_cli("replay-feed", provider, path, *options, "--output", output)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(output.read_bytes(), b"last verified report\n")
                    self.assertNotIn("Traceback", result.stderr)
