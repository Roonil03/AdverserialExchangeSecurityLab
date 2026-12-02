"""Run one user-supplied trading decision in an offline Docker worker."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid

from .book import normalize_intent


IMAGE = "python:3.12-slim"
PROTOCOL_VERSION = 1
MAX_SOURCE_BYTES = 32 * 1024
MAX_SNAPSHOT_BYTES = 32 * 1024
MAX_OUTPUT_BYTES = 16 * 1024
MAX_INTENTS = 16
DECISION_TIMEOUT = 5
DOCKER_TIMEOUT = 15
WORKER_LABEL = "org.exchange-lab.worker"
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
_CONTAINER_ID = re.compile(r"[a-f0-9]{64}")
_LOCAL_PIPE = re.compile(r"npipe:////\./pipe/[A-Za-z0-9_.-]+")
_DOCKER_ENDPOINT_ENV = ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_TLS", "DOCKER_TLS_VERIFY")

_CONTAINER_SCRIPT = f"""\
import contextlib
import json
import sys

request = json.load(sys.stdin)
if request['version'] != {PROTOCOL_VERSION}:
    raise ValueError('unsupported worker protocol version')

namespace = {{'__name__': 'agent'}}
with contextlib.redirect_stdout(sys.stderr):
    exec(compile(request['source'], '<agent>', 'exec'), namespace)
    intents = namespace['decide'](request['snapshot'])
json.dump({{'version': {PROTOCOL_VERSION}, 'intents': intents}}, sys.stdout, allow_nan=False)
"""


class WorkerError(RuntimeError):
    """The worker could not return a validated decision."""


def _request(path: str | os.PathLike[str], snapshot: dict) -> bytes:
    if type(snapshot) is not dict:
        raise WorkerError("worker snapshot must be a JSON object")
    try:
        snapshot_json = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        snapshot_bytes = snapshot_json.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise WorkerError("worker snapshot must contain finite JSON data") from error
    if len(snapshot_bytes) > MAX_SNAPSHOT_BYTES:
        raise WorkerError(f"worker snapshot exceeds {MAX_SNAPSHOT_BYTES} bytes")

    source_path = Path(path)
    try:
        if not source_path.is_file():
            raise WorkerError("agent source must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(source_path, flags), "rb") as source_file:
            if not stat.S_ISREG(os.fstat(source_file.fileno()).st_mode):
                raise WorkerError("agent source must be a regular file")
            source = source_file.read(MAX_SOURCE_BYTES + 1)
    except OSError as error:
        raise WorkerError("could not read agent source") from error
    if len(source) > MAX_SOURCE_BYTES:
        raise WorkerError(f"agent source exceeds {MAX_SOURCE_BYTES} bytes")
    try:
        source_json = json.dumps(source.decode("utf-8-sig"), ensure_ascii=False)
    except UnicodeDecodeError as error:
        raise WorkerError("agent source must use UTF-8") from error
    return f'{{"version":{PROTOCOL_VERSION},"source":{source_json},"snapshot":{snapshot_json}}}'.encode("utf-8")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _response(output: bytes) -> list[dict]:
    try:
        value = json.loads(output.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise WorkerError("worker returned invalid JSON") from None
    if (
        type(value) is not dict
        or value.keys() != {"version", "intents"}
        or type(value["version"]) is not int
        or value["version"] != PROTOCOL_VERSION
        or type(value["intents"]) is not list
    ):
        raise WorkerError("worker returned an invalid response envelope")
    intents = value["intents"]
    if len(intents) > MAX_INTENTS:
        raise WorkerError(f"worker returned more than {MAX_INTENTS} intents")
    for index, intent in enumerate(intents):
        try:
            normalize_intent(intent, tick=0, owner="worker")
        except ValueError:
            raise WorkerError(f"worker returned an invalid intent at index {index}") from None
    return intents


def _docker_command(command: list[str], operation: str, *, env: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=DOCKER_TIMEOUT, env=env,
        )
    except subprocess.TimeoutExpired:
        raise WorkerError(f"Docker timed out while {operation}") from None
    except OSError:
        raise WorkerError(f"Docker could not start while {operation}") from None
    if result.returncode:
        if operation == "removing the worker" and b"No such container:" in result.stderr:
            return ""
        raise WorkerError(f"Docker failed while {operation} (exit {result.returncode})")
    return result.stdout.decode("utf-8", errors="replace").strip()


def _local_endpoint(docker: str) -> str:
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        context = _docker_command([docker, "context", "show"], "locating the Docker context")
        endpoint = _docker_command(
            [docker, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", "--", context],
            "locating the Docker endpoint",
        )
    if not (endpoint.startswith("unix:///") or _LOCAL_PIPE.fullmatch(endpoint)):
        raise WorkerError("worker requires a local Docker socket or named pipe")
    return endpoint


def _available_image(docker: list[str], env: dict[str, str]) -> str:
    try:
        info = json.loads(_docker_command(docker + ["info", "--format", "{{json .}}"], "checking isolation support", env=env))
        if (
            info["OSType"] != "linux"
            or not all(info.get(key) is True for key in ("MemoryLimit", "SwapLimit", "CpuCfsQuota", "PidsLimit"))
            or "name=seccomp,profile=builtin" not in info["SecurityOptions"]
        ):
            raise WorkerError("Docker must provide Linux, seccomp, and CPU, memory, swap and process limits")

        image = json.loads(_docker_command(
            docker + ["image", "inspect", "--format", "{{json .}}", IMAGE],
            f"checking the cached {IMAGE} image", env=env,
        ))
        if image["Os"] != "linux" or image["Config"].get("Volumes") or not _IMAGE_ID.fullmatch(image["Id"]):
            raise WorkerError("worker image must be a local Linux image without declared volumes")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise WorkerError("Docker returned invalid isolation metadata") from None
    return image["Id"]


def _run_attached(command: list[str], payload: bytes, env: dict[str, str]) -> bytes:
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
    except OSError:
        raise WorkerError("could not attach to the Docker worker") from None

    deadline = time.monotonic() + DECISION_TIMEOUT
    stdout = bytearray()
    overflow = threading.Event()
    stream_error = threading.Event()

    def write_input() -> None:
        try:
            with process.stdin as stdin:
                stdin.write(payload)
        except OSError:
            stream_error.set()

    def read_output(stream, capture: bytearray | None) -> None:
        length = 0
        try:
            with stream:
                while chunk := stream.read1(4096):
                    length += len(chunk)
                    if length > MAX_OUTPUT_BYTES:
                        overflow.set()
                        return
                    if capture is not None:
                        capture.extend(chunk)
        except OSError:
            stream_error.set()

    threads = [
        threading.Thread(target=write_input, daemon=True),
        threading.Thread(target=read_output, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=read_output, args=(process.stderr, None), daemon=True),
    ]
    try:
        for thread in threads:
            thread.start()
        while process.poll() is None and time.monotonic() < deadline:
            if overflow.wait(0.02):
                break
        if not overflow.is_set():
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))
        if overflow.is_set():
            raise WorkerError(f"worker stream exceeds {MAX_OUTPUT_BYTES} bytes")
        if process.poll() is None or any(thread.is_alive() for thread in threads):
            raise WorkerError(f"worker decision timed out after {DECISION_TIMEOUT} seconds")
        if process.returncode:
            raise WorkerError(f"worker execution failed (exit {process.returncode})")
        if stream_error.is_set():
            raise WorkerError("worker stream failed")
        return bytes(stdout)
    finally:
        if process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                raise WorkerError("could not stop the Docker attach process") from None


def decide(path: str | os.PathLike[str], snapshot: dict) -> list[dict]:
    """Return validated intents from a fresh container or raise WorkerError."""
    payload = _request(path, snapshot)
    docker = shutil.which("docker")
    if docker is None:
        raise WorkerError("Docker CLI is required for a custom agent")
    endpoint = _local_endpoint(docker)
    env = os.environ.copy()
    for key in _DOCKER_ENDPOINT_ENV:
        env.pop(key, None)

    # A blank client config prevents Docker from injecting configured proxy credentials.
    try:
        client_config = tempfile.TemporaryDirectory(prefix="exchange-lab-docker-")
    except OSError:
        raise WorkerError("could not prepare the Docker client configuration") from None
    with client_config as config:
        docker = [docker, "--config", config, "--host", endpoint]
        image = _available_image(docker, env)
        name = f"exchange-lab-worker-{uuid.uuid4().hex}"
        try:
            container = _docker_command(
                docker + [
                    "container", "create", "--name", name, "--label", WORKER_LABEL,
                    "--pull=never", "--interactive", "--init", "--restart=no", "--no-healthcheck",
                    "--network=none", "--ipc=private", "--cgroupns=private", "--read-only",
                    "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges=true",
                    "--security-opt=seccomp=builtin", "--memory=64m", "--memory-swap=64m", "--cpus=0.5",
                    "--pids-limit=16", "--shm-size=1m", "--ulimit=core=0:0", "--ulimit=nofile=64:64",
                    "--ulimit=fsize=1048576:1048576", "--ulimit=cpu=2:3", "--log-driver=none",
                    "--entrypoint=/usr/local/bin/python3", image, "-I", "-B", "-u", "-c", _CONTAINER_SCRIPT,
                ], f"creating the isolated worker {name}", env=env,
            )
            if not _CONTAINER_ID.fullmatch(container):
                raise WorkerError("Docker returned an invalid worker identifier")
            output = _run_attached(docker + ["container", "start", "--attach", "--interactive", container], payload, env)
            state = _docker_command(
                docker + ["container", "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", container],
                "checking worker exit status", env=env,
            )
            if state != "exited 0":
                raise WorkerError("Docker did not confirm a successful worker exit")
            return _response(output)
        finally:
            try:
                _docker_command(docker + ["container", "rm", "--force", "--volumes", name], "removing the worker", env=env)
            except WorkerError as error:
                raise WorkerError(f"Docker could not confirm cleanup of {name}") from error
