# FIFO queue audit

Replay a one-lot passive sell probe against the canonical matcher, then estimate its fill from the same episode's aggregated Level 2 tape. Each latency uses the same seed, background intents, probe size, and price. The probe's arrival time is the only input that varies across the latency arms.

Create `.local/` to save the reports.

```sh
python -m exchange_lab.queue_audit --seed 7 --probes 40
python -m exchange_lab.queue_audit --seed 7 --probes 10000 --output .local/queue-audit.json
python -m exchange_lab.queue_audit --seed 7 --probes 10000 --trace-limit 10000 --output .local/queue-disagreements.json
```

The default is 10,000 probes for each of 0, 100, and 1,000 modeled microseconds. Each arm runs one probe per independent episode at price 100. A background intent at the same tick as a probe takes priority, so a zero-delay probe queues behind the initial resting orders. The manifest fingerprints all background intents to verify the pairing. The model assigns a microsecond to each audit tick by construction. [Exchange model](model.md)

## Frozen stream and Level 2 view

The existing seeded workload supplies one flow submission and maker ask per episode, plus the liquidity provider's resting submission when one exists. The audit uses their quantities and identifiers to construct single-price events. It uses the same source tick to group those submissions into one episode and a separate seed-derived stream for extra lot sizes, trades, and whole-order cancellation choices. It freezes the resulting background stream before applying any probe or computing outcomes. The audit timeline gives some same-price orders later priority and places additional orders ahead of probes that arrive after those orders.

The canonical matcher reports fills by resting order ID. Each Level 2 row contains only a tick, the aggregate size before and after one input event, and whether the change was an addition, known cancellation, or known trade. Multiple fills from one marketable intent appear as a single aggregate trade. The estimator receives its own placement index and this tape. The evaluator adds canonical order IDs and fills to disagreement traces after the estimate is computed.

The conservative rule gives a cancellation to later orders up to the available size behind the probe. Any remaining canceled lots must have been ahead. A known trade sweeps the estimated queue from the front, and the probe fills once the trade volume exceeds the estimated lots ahead. The probabilistic rule keeps a distribution over possible lots ahead. A cancellation of `c` lots from `n` non-probe lots, with `a` ahead, removes `k` ahead with probability `C(a,k) C(n-a,c-k) / C(n,c)`. Here `C` denotes the binomial coefficient. Known trades move probability into the filled state when they sweep past the queue ahead. Both rules cap the fill at one lot.

The probabilistic model fixes this uniform-lot assumption and the 0.5 classification threshold before evaluation. The generator cancels whole orders, so the model can assign an inaccurate probability when orders cluster on one side of the probe. When a reduction lacks a known cause the estimator treats it as cancellation and stops following the level if it disappears. The benchmark labels every trade and cancellation so it measures the ambiguity from hidden order identity.

## Hand fixture

The probe starts behind 100 lots split into orders of 60 and 40. A new 60-lot order joins behind it. The visible level moves from 100 lots before arrival to 101 after the probe, 161 after the later order, 101 after a 60-lot cancellation, and 51 after a 50-lot trade. The two histories share those exact observations and timestamps.

- Cancel the older 60-lot order. The trade fills 40 lots ahead, the probe, and 9 lots behind.
- Cancel the later 60-lot order. The trade consumes 50 of the 100 lots ahead, leaving the probe open.

The conservative rule predicts zero filled lots for both histories. The probabilistic rule assigns each the same fill probability, about 0.00000286. The full report includes the two canonical transcripts and their identical Level 2 rows.

## Scores and evidence

Threshold fill rate is predicted filled probes divided by all probes. Expected fill rate is the average fill probability. Both signed errors use percentage points relative to the FIFO fill rate. A false fill divides by the number of canonical unfilled probes and a missed fill divides by the number of canonical filled probes. The report gives the counts and those denominators explicitly. It uses JSON `null` when a denominator is zero. Brier score is the average squared difference between the estimate's probability and the binary FIFO outcome. The conservative rule is scored as a probability of 0 or 1.

The disagreement counts include cases where either model differs from FIFO, both differ from FIFO, or their threshold predictions differ from each other. The default keeps the first disagreement per latency. Use `--trace-limit 0` for summary counts and `--trace-limit 10000` to include every disagreement. Traces list the canonical intents, orders ahead at arrival, and exchange fills alongside the ID-free Level 2 tape. The JSON stores its placement row as a zero-based index.

### Seed 7 results

These results use 10,000 paired probes at each delay and background SHA-256 `2e05126cc9b34856575adf64bd646d546adb087f2c91f3f72496557ecaba0073`.

- **0 µs.** FIFO filled 8,059 probes (80.59%). The conservative rule had a −7.13 pp threshold error, 0/1,941 false fills, 713/8,059 misses, and a Brier score of 0.07130. The probabilistic rule had a +6.28 pp threshold error, a +6.22 pp expected error, 704/1,941 false fills, 76/8,059 misses, and a Brier score of 0.07043.
- **100 µs.** FIFO filled 7,328 probes (73.28%). The conservative rule had a −9.24 pp threshold error, 0/2,672 false fills, 924/7,328 misses, and a Brier score of 0.09240. The probabilistic rule had a +9.44 pp threshold error, a +9.43 pp expected error, 989/2,672 false fills, 45/7,328 misses, and a Brier score of 0.09546.
- **1,000 µs.** FIFO filled 2,207 probes (22.07%). The conservative rule had a −22.07 pp threshold error, 0/7,793 false fills, 2,207/2,207 misses, and a Brier score of 0.22070. The probabilistic rule had a +7.28 pp threshold error, a +7.37 pp expected error, 1,433/7,793 false fills, 705/2,207 misses, and a Brier score of 0.19852.

The conservative expected errors equal its threshold errors because its estimates are binary. At 1,000 µs, the conservative placement keeps all cancellation volume behind the probe whenever possible and misses every observed fill. The probabilistic model catches more of those fills and also overpredicts at each delay. These scores describe the synthetic episode generator and its cancellation choices.
