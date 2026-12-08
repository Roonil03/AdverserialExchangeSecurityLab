# Contributing to Adversarial Exchange Security Lab

Use Python 3.11 or newer and run commands from the checkout root. Simulation and offline replay use the standard library. Live Kraken capture uses an optional WebSocket client. For changes that exercise custom agents, use a local Docker daemon configured for Linux containers and prepare the cached worker image. [Market-data replay](docs/market-data.md) · [Worker setup and Docker tests](docs/worker.md)

```sh
python -m exchange_lab --seed 7 --steps 40
python -m exchange_lab compare
```

- Describe the behavior your change affects and the commands that verify it. For matching or accounting fixes, include a focused regression with a small order transcript and the expected fills or balances.
- Keep replay inputs explicit. Use seeded randomness, the simulated clock, and a stable order for events at the same tick. Exercise comparison changes with both a faulted scenario and a clean control, and record cases the detector misses.
- Use synthetic test fixtures and bounded, declarative scenarios. Keep the matching state independent of feed delivery and the monitor independent of scenario labels. Document any change to the scenario schema, replay format, metrics, or CLI alongside the change. [Scenario reference](docs/scenarios.md)
- Keep external reuse traceable. Record the upstream revision, file-level licenses, data provenance, and applicable notices for proposed additions. [Source review and license approach](docs/design.md#project-landscape-and-reuse)

Before opening a pull request, summarize the expected outcome, reproduction steps, and test results. For a performance claim, include the seed set, workload size, repetitions, and host details. [Benchmark method](docs/benchmark.md)

Keep private tests under `tests/` and local fixtures and reports under `.local/`. Git ignores both directories. CI runs the public CLI smoke commands on a clean checkout. [Public checks](docs/replay-audits.md#quick-checks) · [Rules for independent queue cases](text-context.md)
