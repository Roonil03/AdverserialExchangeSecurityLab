"""Tests for the offline custom-agent boundary."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch
import uuid

from exchange_lab import worker


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "passive_agent.py"
SNAPSHOT = {"tick": 4, "seed": 7, "best_bid": 99, "best_ask": 101}


def response(intents):
    return json.dumps({"version": worker.PROTOCOL_VERSION, "intents": intents}).encode()


class WorkerProtocolTests(unittest.TestCase):
    def test_request_embeds_source_as_data(self):
        request = json.loads(worker._request(EXAMPLE, SNAPSHOT))
        self.assertEqual(request["version"], worker.PROTOCOL_VERSION)
        self.assertEqual(request["source"], EXAMPLE.read_bytes().decode("utf-8-sig"))
        self.assertEqual(request["snapshot"], SNAPSHOT)

    def test_request_rejects_invalid_data(self):
        with self.assertRaisesRegex(worker.WorkerError, "finite JSON"):
            worker._request(EXAMPLE, {"value": float("nan")})
        with self.assertRaisesRegex(worker.WorkerError, "snapshot exceeds"):
            worker._request(EXAMPLE, {"value": "a" * worker.MAX_SNAPSHOT_BYTES})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agent.py"
            path.write_bytes(b"a" * (worker.MAX_SOURCE_BYTES + 1))
            with self.assertRaisesRegex(worker.WorkerError, "source exceeds"):
                worker._request(path, SNAPSHOT)
            path.write_bytes(b"\xff")
            with self.assertRaisesRegex(worker.WorkerError, "UTF-8"):
                worker._request(path, SNAPSHOT)

    def test_response_enforces_protocol_and_intent_count(self):
        for invalid in (
            b'{"version":1,"version":1,"intents":[]}',
            b'{"version":true,"intents":[]}',
            b'{"version":2,"intents":[]}',
            b'{"version":1,"intents":{}}',
            b'{"version":1,"intents":[]} {}',
            b'\xff',
            response([{"kind": "cancel", "order_id": "bid"}] * (worker.MAX_INTENTS + 1)),
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(worker.WorkerError):
                    worker._response(invalid)

    def test_response_enforces_order_fields(self):
        bid = {"kind": "submit", "order_id": "bid", "side": "buy", "price": 99, "quantity": 1}
        cancel = {"kind": "cancel", "order_id": "bid"}
        self.assertEqual(worker._response(response([bid, cancel])), [bid, cancel])
        for changes in (
            {"owner": "other"}, {"tick": 9}, {"side": "bid"}, {"price": -1},
            {"quantity": True}, {"quantity": 1e9}, {"price": 1_000_000_001}, {"order_id": "bad id"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(worker.WorkerError, "invalid intent at index 1"):
                    worker._response(response([cancel, bid | changes]))

    def test_missing_docker_and_remote_endpoint_fail_closed(self):
        with patch.object(worker.shutil, "which", return_value=None):
            with self.assertRaisesRegex(worker.WorkerError, "Docker CLI is required"):
                worker.decide(EXAMPLE, SNAPSHOT)
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://127.0.0.1:2375", "DOCKER_CONTEXT": ""}):
            with self.assertRaisesRegex(worker.WorkerError, "requires a local Docker socket"):
                worker._local_endpoint("docker")


@unittest.skipUnless(os.getenv("EXCHANGE_LAB_TEST_DOCKER") == "1", "requires local Linux Docker and a cached image")
class DockerWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.agent = Path(directory.name) / "agent.py"
        worker_id = uuid.uuid4()
        self.worker_name = f"exchange-lab-worker-{worker_id.hex}"
        self.addCleanup(self._assert_cleaned_up)
        docker = shutil.which("docker")
        self.assertIsNotNone(docker)
        self.docker = [docker, "--host", worker._local_endpoint(docker)]
        self.patch = patch.object(worker.uuid, "uuid4", return_value=worker_id)

    def _assert_cleaned_up(self):
        env = os.environ.copy()
        for key in worker._DOCKER_ENDPOINT_ENV:
            env.pop(key, None)
        result = subprocess.run(
            self.docker + ["container", "ls", "-aq", "--filter", f"name={self.worker_name}"],
            capture_output=True, check=True, timeout=10, env=env,
        )
        self.assertEqual(result.stdout, b"")

    def run_source(self, source):
        self.agent.write_text(textwrap.dedent(source), encoding="utf-8")
        with self.patch:
            return worker.decide(self.agent, SNAPSHOT)

    def test_example_agent(self):
        with self.patch:
            intents = worker.decide(EXAMPLE, SNAPSHOT)
        self.assertEqual([(intent["side"], intent["price"]) for intent in intents], [("buy", 99), ("sell", 101)])

    def test_container_is_non_root_read_only_and_offline(self):
        self.assertEqual(self.run_source("""
            import errno
            import os
            from pathlib import Path
            import socket

            def decide(snapshot):
                assert os.getuid() == os.getgid() == 65534
                assert {name for _, name in socket.if_nameindex()} == {'lo'}
                status = Path('/proc/self/status').read_text()
                assert 'CapEff:\\t0000000000000000' in status
                assert 'NoNewPrivs:\\t1' in status
                assert 'Seccomp:\\t2' in status
                try:
                    Path('/tmp/lab-worker-check').touch(exist_ok=False)
                except OSError as error:
                    assert error.errno == errno.EROFS
                else:
                    raise AssertionError('root filesystem is writable')
                print('worker diagnostics')
                return []
        """), [])

    def test_timeout_cleans_up(self):
        with self.assertRaisesRegex(worker.WorkerError, "timed out"):
            self.run_source("""
                import time

                def decide(snapshot):
                    time.sleep(30)
                    return []
            """)

    def test_output_limit_cleans_up(self):
        with self.assertRaisesRegex(worker.WorkerError, "stream exceeds"):
            self.run_source("""
                def decide(snapshot):
                    print('a' * 32768)
                    return []
            """)

    def test_response_limit_cleans_up(self):
        with self.assertRaisesRegex(worker.WorkerError, "stream exceeds"):
            self.run_source("""
                def decide(snapshot):
                    return [{'kind': 'cancel', 'order_id': 'bid'}] * 1000
            """)

    def test_memory_limit_cleans_up(self):
        with self.assertRaisesRegex(worker.WorkerError, "execution failed"):
            self.run_source("""
                def decide(snapshot):
                    assert len(bytearray(80 * 1024 * 1024)) == 80 * 1024 * 1024
                    return []
            """)

    def test_invalid_intent_cleans_up(self):
        with self.assertRaisesRegex(worker.WorkerError, "invalid intent"):
            self.run_source("""
                def decide(snapshot):
                    return [{'kind': 'cancel', 'order_id': 'bid', 'owner': 'other'}]
            """)
