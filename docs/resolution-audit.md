# Feed resolution audit

Small passive orders can receive partial fills, and multiple order histories can explain the same reported depth. This audit scores fill probability, quantity, and timing as the public feed loses information. The matcher replays each probe case once. All three estimators see projections of that one replay, so each case has the same probe, background flow, and FIFO outcome across views.

```sh
python -m exchange_lab.resolution_audit --seed 7 --probes 30
mkdir .local
python -m exchange_lab.resolution_audit --seed 20261209 --probes 10000 --output .local/resolution-audit.json
```

Create the ignored `.local/` directory once before saving the report.

## Paired observations

The audit adapts the [queue audit's seeded background episodes](queue-audit.md). It rotates through 1-, 5-, and 10-lot probes and uses each of the arrival delays 0, 100, and 1,000 modeled microseconds. Background orders take priority over the probe when timestamps tie. Order sizes, cancellation choices, and trade flow are frozen before observing any outcomes. Five independent workload seeds come from the base seed and a separate seed domain. The manifest records each workload seed, its probe count, and the combined stream hash.

- **Labeled depth deltas** show aggregate size immediately before and after each change, with its type as addition, cancellation, or trade. Trades can aggregate several matching fills. The feed conceals order and counterparty IDs and the probe's executed lots.
- **Unlabeled signed deltas** preserve the same event times and quantities. A decrease can represent execution or cancellation. An increase adds later-priority depth.
- **Periodic size snapshots** start with a synchronized measurement at quote placement. Each subsequent sample is one regular interval later, 250 µs by default. The interval hides event order, execution volume, and any offsetting changes. Events at a sample boundary contribute to that sample. A final interval shorter than the sampling period remains unobserved, and the report counts FIFO first fills in that interval.

The report records three paired examples with the FIFO fills and the exact rows given to each estimator. The estimates use only the opening depth, quote quantity, and their view of those rows. FIFO fills are matched by private order ID during scoring.

## Fixed inference

Feasible paths start with all existing depth ahead of the passive quote. For each labeled cancellation, the paths remove lots behind first, ahead first, or at the midpoint of the feasible allocations, rounded down. Labeled trades sweep from the front and can fill at most the outstanding quantity. Unlabeled paths assign a fixed share of the reduction to trade before applying the remaining cancellation. The shares are zero, one-half rounded down, and all. If the inclusive level drops below remaining quote size, cancellation alone cannot explain the decrease, so the model raises the trade quantity enough to account for the vanished quote lots.

Snapshot paths consider no offsetting replenishment or as many as 12 lots of removal followed by additions. The amount is capped at the smaller of the two sampled depths. Each combination of assumptions keeps a separate history with a running queue position and quote remainder. Histories incompatible with the observed quantity are discarded. The equal-weight mean over retained paths estimates quantity and probability. The conservative estimate uses the lowest-quantity retained path and favors the latest first fill when quantities tie. The observed range is a set of feasible witness outcomes under the fixed assumptions, with exact coverage limited to those paths. No parameters are fitted to the held-out runs.

Snapshot timing support spans the preceding sample through the sample that reveals the possible fill. The conditional point estimate uses that interval's midpoint and averages across witnesses that fill. The shared `estimate_depth` API credits estimated accounting fills at the closing sample tick, when the change becomes observable. For labeled and unlabeled deltas the witness time is the event time. A frozen external tape can use the same API with `quote_in_depth=False`. A hypothetical quote can use modeled opportunity at its price while leaving the observed background depth unchanged.

## Scoring

The report gives results overall and by quote size. Brier score averages squared errors for any-fill probability. Signed quantity error is estimated lots minus FIFO lots. Absolute quantity error measures the average magnitude. The timing denominator counts probes filled by FIFO with a predicted any-fill probability of at least 0.5. It excludes and separately counts probes with no FIFO fill by the horizon and FIFO fills below the prediction threshold. Timing errors are null when the denominator is zero.

A probe is indeterminate when feasible witnesses differ by at least one filled lot or support first-fill times at least 100 µs apart. Quantity ambiguity includes zero versus positive fills and disagreements between positive quantities. The report gives these counts separately from timing ambiguity. Even one snapshot interval can support materially different first-fill times because the execution timestamp is hidden. The CLI validates quote conservation in the matcher and every retained witness before it publishes a report.

## Held-out results

The run with base seed 20261209 compared 10,000 probes per view, using five seed blocks of 2,000 probes each. It verified 10,000 canonical replays and 30,000 view estimates with zero overfills. The stream SHA-256 was `c7e31cb7ef2634ac240209baf5ab0218ee4eadb1ac8a99e5279799e6a00b5abd`. Each view shares 6,024 FIFO fills and 3,976 FIFO probes right-censored without a fill.

- **Labeled deltas.** The expected model's Brier score was 0.08211. Mean signed and absolute quantity errors were +0.2054 and 0.7912 lots. Mean signed and absolute first-fill errors were +2.83 and 105.19 µs across 5,610 pairs, with 414 FIFO fills below the threshold. Indeterminacy affected 4,706 probes, including 3,301 with zero-versus-positive fill outcomes and 1,373 with material timing ambiguity.
- **Unlabeled deltas.** Brier was 0.14810. Mean signed and absolute quantity errors were −0.8596 and 1.6950 lots. Mean signed and absolute timing errors were +97.02 and 242.66 µs across 5,016 pairs, with 1,008 FIFO fills below the threshold. Indeterminacy affected 7,992 probes, all with zero-versus-positive outcomes. Material timing ambiguity affected 2,847.
- **250 µs snapshots.** Brier was 0.18388. Mean signed and absolute quantity errors were −1.3220 and 1.7898 lots. Mean signed and absolute timing errors were +31.29 and 248.38 µs across 4,282 pairs, with 1,742 FIFO fills below the threshold. The within-window timing rule and quantity rule both flagged 7,578 probes. All quantity disagreements included zero versus positive. No FIFO first fills fell after the last sample in this run.

For the 1-, 5-, and 10-lot groups, the sample sizes were 3,334, 3,333, and 3,333. Mean absolute quantity errors were 0.157, 0.746, and 1.471 lots with labels, 0.338, 1.618, and 3.129 without labels, and 0.349, 1.677, and 3.344 with snapshots. The JSON includes the remaining scores and timing denominators for each size.

The labeled conservative estimate had Brier 0.13330 and absolute quantity error 0.6748 lots. Its absolute first-fill error was 115.50 µs over 4,691 pairs. Under the other two views, its minimum-quantity paths predicted no fills, producing Brier 0.60240, absolute quantity error 3.0642 lots, and zero timing pairs. The indeterminate rates depend on the retained witness set for each view.
