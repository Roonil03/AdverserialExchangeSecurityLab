# Offline queue and recovery experiments

The queue audit measures fill-model error against synthetic order-by-order FIFO. The recovery experiment measures when trusted book output can resume after loss of continuity. Historical reconstruction checks observed snapshots and events from a provider sample.

Create an ignored `.local/` directory for data and reports before running the examples.

## Queue-model audit

```sh
python -m exchange_lab.queue_audit --seed 7 --probes 10000 --output .local/queue.json
```

The same 10,000 probes are evaluated at each of the three modeled delays. The report contains the hand-checkable cancellation example and disagreement traces. [Queue assumptions and benchmark results](queue-audit.md)

## Feed recovery

```sh
python -m exchange_lab.feed_recovery --seed 1 --trials 100 --output .local/recovery.json
```

This command saves the per-trial diagnostics, simulated recovery times, and book hashes. Add `--wall-clock` for local processing timings. [Recovery protocol and benchmark results](feed-recovery.md)

## Quick checks

```sh
python -m exchange_lab compare
python -m exchange_lab.queue_audit --seed 7 --probes 40
python -m exchange_lab.feed_recovery --seed 1 --trials 4
python -m exchange_lab.resolution_audit --seed 20261209 --probes 30
python -m exchange_lab.quote_ranking --sessions 2
python -m exchange_lab.pnltrace_export
```

GitHub Actions runs these checks on Python 3.11 and 3.12. The full commands above produce the published benchmark evidence.

## Resolution and quoting

Use the experiment guides to interpret the results. [Fill-estimation experiment](resolution-audit.md) · [Quote-policy rankings](quote-ranking.md) · [PnLTrace interchange export](pnltrace-export.md)

```sh
python -m exchange_lab.resolution_audit --seed 20261209 --probes 10000 --output .local/resolution.json
python -m exchange_lab.quote_ranking --sessions 30 --output .local/ranking.json
```

## Historical reconstruction

Download the public GOOG level-1 sample dated June 21, 2012. Extract the paired message and order-book files and substitute their paths in this command. Keep the vendor files and reports with observed prices in local storage under the applicable terms. [GOOG sample archive](https://php.lobsterdata.com/info/sample/LOBSTER_SampleFile_GOOG_2012-06-21_1.zip) · [LOBSTER terms](https://php.lobsterdata.com/termsAndConditions.php)

```sh
python -m exchange_lab replay-feed lobster .local/goog-message.csv --orderbook .local/goog-orderbook.csv --limit 50000 --output .local/goog-report.json
```

The verified run processed 49,482 row pairs, with 45,568 matching visible-size transitions, one unverifiable transition, and zero mismatches. The final reconstructed book hash was `1fa2ceb1d24e68d38c9149596d2c208f440b55f0ad133a2d28de10b22747bcc3`.

| Input | SHA-256 of consumed bytes |
| --- | --- |
| GOOG message file | `4d1c8b44c9c1c5d5bbb49fb2876cc3bbc1645e2d57694679a6d5116113c07924` |
| GOOG order-book file | `e0f365aee42d7bf74c0bc0a404c4466dd3d22658b9bc62755820e87e79219697` |

This measurement checks reconstruction of the observed visible book. Inferring a hypothetical historical fill from recorded depth would yield a model estimate. The fill-error and recovery results here come from controlled synthetic fixtures. [Recorded market-data replay](market-data.md#lobster-nasdaq-samples)
