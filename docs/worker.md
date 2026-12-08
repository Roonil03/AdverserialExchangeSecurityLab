# Offline trading agents

A custom agent is a UTF-8 Python file that defines `decide(snapshot)`. The runner supplies a synthetic snapshot with the simulation `tick`, workload `seed`, and integer `best_bid` and `best_ask` values. A side without orders has a `null` price in JSON and `None` in Python. The agent returns a list of order intents. [`passive_agent.py`](../examples/passive_agent.py) joins both sides at one lot per order.

```python
def decide(snapshot):
    bid = snapshot["best_bid"]
    if bid is None:
        return []
    return [{"kind": "submit", "order_id": "bid", "side": "buy", "price": bid, "quantity": 1}]
```

A cancellation has the fields `kind` (set to `cancel`) and `order_id`. A submission adds `side` (`buy` or `sell`), integer `price` in ticks, and integer `quantity` in lots. Prices and quantities must be in `[1, 1_000_000_000]`. Use order IDs of up to 64 ASCII characters beginning with a letter or digit, followed by letters, digits, underscores, periods, or hyphens. The runner assigns the owner and the simulation tick. One decision accepts at most 16 intents. A malformed intent rejects the entire decision.

The Python API is `exchange_lab.worker.decide(path, snapshot)`. It uses a fresh container for each call. Keep decisions deterministic by using the snapshot and its seed as inputs. The standard Python library in the image is available to agent code.

## Runtime and trust boundary

The host trusts its Docker CLI, local Linux daemon and kernel, and the locally cached `python:3.12-slim` image. Cache that official image before working offline. An unavailable daemon, missing image, or missing isolation control fails with `WorkerError`. The worker never pulls and accepts only a local Unix socket or Windows named pipe. Docker Desktop must use Linux containers. Docker isolation depends on the daemon and kernel, so use a dedicated disposable environment for code whose trust level exceeds the container boundary.

The container starts as UID and GID 65534 with all Linux capabilities dropped, built-in seccomp, and no new privileges. Its network namespace has loopback only. It uses a read-only root filesystem, no host mounts, a private IPC namespace, and 1 MiB of shared memory. It has 64 MiB of memory with no additional swap, half a CPU, a 16-process limit, and a five-second decision deadline. The host uses an empty Docker client configuration to avoid injecting proxy credentials. No credentials or host environment variables are passed to the agent. See the [Docker container create reference](https://docs.docker.com/reference/cli/docker/container/create/) and [Docker security options](https://docs.docker.com/reference/cli/docker/container/run/#optional-security-options---security-opt).

The versioned JSON request carries at most 32 KiB of source and 32 KiB of serialized snapshot. The host sends both through stdin. It caps stdout and stderr at 16 KiB each while streaming. `print()` from the agent goes to stderr and counts toward that limit. The host validates the response only after a successful container exit. It force-removes the container after every decision attempt and reports the container name if Docker cannot confirm removal. When Docker is available again, `docker container ls -a --filter label=org.exchange-lab.worker` lists any worker containers for inspection.

## Testing

With Docker configured and the worker image cached, run `python -m exchange_lab compare --agent examples/passive_agent.py`. If you have local worker tests in `tests/`, set `EXCHANGE_LAB_TEST_DOCKER=1` to enable checks that need the daemon.
