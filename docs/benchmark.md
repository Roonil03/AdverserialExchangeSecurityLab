# Example measurements

## Trading results

Run `python -m exchange_lab compare --seed 7 --steps 40 --output report.json` for the full event evidence. The [published comparison](../examples/comparison.json) contains the same manifest, metrics and paired differences with the event evidence omitted. At seed 7 the maker ended long 40 lots, earned 274 tick-lots at the fixed mark of 100, and experienced a maximum drawdown of 122 tick-lots.

| Seed | Trades | Executed lots | Maker P&L | Liquidity provider P&L | Flow trader P&L |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 7 | 40 | 133 | 274 | 37 | −311 |
| 17 | 41 | 149 | 69 | 11 | −80 |
| 29 | 29 | 102 | 15 | 2 | −17 |

Each row comes from 40 generation steps with the bundled feed fixture. Within a seed, all four feed arms have the same trading outcomes because their faults are applied after matching. For an experiment that changes order arrival and fills, run the [admission trial](admission.md).

## Detection and recovery

For each of those three seeds, the baseline monitor detected one of ten affected observations. The defense detected all ten with zero false alerts. At seed 7, both faulted arms had 98.75% usable availability and 97.5% timely availability. Timely delivery resumed one simulated tick after the final fault settled. The defense recognized disruption, but it could not reconstruct the dropped record.

Run `python -m exchange_lab compare --seed 7 --steps 40 --scenario examples/terminal.json` to reproduce a miss. The fixture drops the final event, sequence 320. Both monitors miss it because there is no following event to expose the gap. Recall is zero, precision is undefined, and recovery is unobserved. See the [scoring rules](scenarios.md#metrics).

## Clean replay timing

```sh
python -m exchange_lab benchmark --steps 100 --seeds 7 17 29 --repeats 3
```

The benchmark generates each workload once, performs one untimed reference replay, and measures three fresh replays using the monotonic performance counter. Timing includes matching, ledger reconciliation, invariant checks, and hashing the transcript and state. It excludes workload generation, worker startup, CLI startup, and report output. Every timed replay must reproduce both reference hashes. Throughput divides the number of submitted intents, including cancellations, by median elapsed seconds.

Measured on Windows 11 build 26300, AMD64, CPython 3.12.14, with 700 intents per seed.

| Seed | Events | Trades | Elapsed ms per replay | Median intents/s |
| ---: | ---: | ---: | --- | ---: |
| 7 | 798 | 98 | 13.377, 12.999, 14.046 | 52,331 |
| 17 | 797 | 97 | 13.907, 15.496, 12.246 | 50,334 |
| 29 | 798 | 98 | 12.572, 11.903, 11.685 | 58,811 |

These short runs describe this host and workload. Background load, interpreter build, and hardware affect wall time. Use the emitted event hashes to check comparable work before comparing timing. Simulation latency and recovery use model ticks.

## Recorded-feed evidence

To measure reconstruction on observed market data, use the separate recorded-feed replay and report the provider, instrument, input fingerprint, replay settings, and available reference checks. The trading and detection examples above use seeded synthetic workloads. [Market-data replay guide](market-data.md)
