# Adversarial Exchange Security Lab

Adversarial Exchange Security Lab is a local simulator for testing a limit order book and its market-data monitors under controlled faults. It generates a seeded order stream, replays it against a single synthetic instrument, and compares clean behavior with faulted and defended feed delivery.

## Quickstart

Open a terminal at the checkout root. Use Python 3.11 or newer. The built-in simulation, tests, and benchmark use the standard library.

```sh
python --version
python -m exchange_lab compare
```

The comparison runs the bundled feed scenario and prints a summary. Run `python -m exchange_lab.admission --seed 7 --steps 40` to see how late order arrivals change fills and P&L. [Admission experiment](docs/admission.md)

To run the matching engine by itself, choose a seed and the number of workload generation ticks.

```sh
python -m exchange_lab --seed 7 --steps 40
```

For a comparison with an agent file and an explicit scenario, use a local Linux Docker daemon and a cached worker image. The command saves a JSON report to `report.json`. [Worker setup and agent contract](docs/worker.md)

```sh
python -m exchange_lab compare --agent examples/passive_agent.py --scenario examples/scenario.json --output report.json
```

Run the benchmark with three seeds and three repetitions per seed. Wall-clock timings depend on the host and workload. [Benchmark method](docs/benchmark.md)

```sh
python -m exchange_lab benchmark --steps 100 --seeds 7 17 29 --repeats 3
```

## Read the results

- Compare canonical fills, executed lots, and final-state hashes across runs that use the same workload. Feed-only faults change the delivered stream while preserving the exchange transcript and book state.
- Use delivered event counts and detector results to see which synthetic faults were visible to the monitor. Read precision and recall alongside the underlying counts. Detection delay is measured in simulated ticks.
- Prices use integer price ticks and quantities use integer lots. Workload steps and delivery ticks describe simulation time. Benchmark timings describe elapsed wall time on your machine.

The simulator models one instrument and one sequential venue. Its fixtures explore how the implemented controls behave under specified inputs. [Matching model and limitations](docs/model.md) · [Scenario format and metric definitions](docs/scenarios.md)

## Replay recorded market data

Use `python -m exchange_lab replay-feed --help` to replay a Kraken book recording, paired LOBSTER CSV files, or a Tardis incremental order-book CSV. The replay runs offline and reports reconstructed book state and available reference checks. Live Kraken capture is a separate command with one optional Python dependency. [Market-data replay guide](docs/market-data.md)

## Offline experiments

The offline queue audit compares fill estimates with synthetic FIFO. The recovery experiment tests when a feed can publish trusted updates after a gap. [Experiment commands and evidence](docs/replay-audits.md)

## Contribute

Run `python -m unittest discover -s tests` from the checkout root. [Contribution guide](CONTRIBUTING.md) · [Design, source review, and NIST references](docs/design.md) · [Eclipse Public License 2.0](LICENSE)

Project source and generated examples use EPL-2.0. The core has no third-party Python dependencies. [OSI license entry](https://opensource.org/license/EPL-2.0)
