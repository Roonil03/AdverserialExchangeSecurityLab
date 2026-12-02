# Scenario trials

A trial generates and replays one synthetic workload per seed, including any validated extra intents. All four arms share the resulting canonical exchange state. The `clean` and `scenario` arms use a baseline monitor that rejects missing payloads. The `defended` and `clean_defended` arms add sequence-gap and freshness checks, duplicate suppression, and record consistency checks. The defended clean arm measures alerts on ordinary feed activity.

## Run a trial

The bundled [scenario](../examples/scenario.json) exercises all supported faults. Run the following Python from the repository root. Seed 17 and 40 steps reproduce the example covered by the tests.

```python
import json
from pathlib import Path

from exchange_lab.scenarios import Scenario
from exchange_lab.trials import compare

case = Scenario.from_dict(json.loads(Path("examples/scenario.json").read_text(encoding="utf-8")))
report = compare(17, 40, scenario=case)
print(json.dumps(report["runs"]["defended"]["security"], indent=2))
```

The trial result includes a manifest with the seed, step count, normalized scenario, optional extra intents, replay format version, monitor names, and hashes for the workload, canonical events, and final state. Recreate extra intents by passing each record's remaining fields to `normalize_intent` with its recorded `tick` and `owner`. Built-in monitors can be replayed using the named implementation from the same repository revision. A trusted library caller supplying a custom defense factory also needs the corresponding code and settings to reproduce its results.

## Fault schedules

The JSON contains a `name` and a `faults` array. Each entry requires a `kind` and a one-based canonical event `sequence`. A schedule may contain up to 32 entries. Targets must exist in the selected replay, and entries may not overlap. Short runs can end before a target and reject the schedule. Constraints use the selected seed's transcript, so check schedules against each seed used in a paired study.

- `delay` adds 1 to 64 delivery `ticks` to one record.
- `drop` removes one delivery from the observed feed.
- `reorder` delivers the selected record immediately after its canonical successor at that successor's tick. Keep the successor free of another scheduled fault.
- `stale` decreases the observed source timestamp by 1 to 64 `ticks` while preserving the scheduled delivery and payload.
- `degradation` delays `count` consecutive records by the specified `ticks`. The count must be 2 to 16 and the delay must be 1 to 64 ticks.
- `duplicate` delivers one extra copy at the same tick and with the same source sequence.
- `invalid` delivers an envelope with a missing payload. The report counts the discarded frame under `invalid_messages_rejected`. Canonical exchange rejections have their own reasons, including ordinary cancellation attempts after a fill.
- `integrity` applies the synthetic `quantity_mismatch` label to a quantity-bearing event. The observed record carries an impossible remaining quantity. The evaluator holds the label separately from the record passed to the monitor.

The built-in scenarios model feed delivery and validation. Canonical order matching, positions, and P&L stay identical across the arms. An in-process `ScenarioAgent` can supply a validated schedule for a seed and step count. The bundled `FixedScenarioAgent` returns its declared schedule. Each arm gets a new `Defense` instance with an `inspect` method that receives only delivered records. The JSON vocabulary consists of the fields listed above.

## Metrics

Participant results use the fixed reference price of 100 ticks and zero starting positions and cash. P&L is cash plus inventory marked at that price. Maximum drawdown measures the largest peak-to-trough change in marked P&L after each exchange fill. Fill rate divides filled lots by accepted lots, counting each participant's side of a trade. Slippage is volume-weighted and positive for buys above the reference or sells below it. The model reports final signed inventory alongside the peak absolute inventory.

An expected detection unit is one affected source sequence paired with its signal category. The evaluator matches the first alert for the same pair and reports true positives, false alerts, false negatives, precision, and recall. A degradation range contributes one unit per affected sequence. The timing category covers delays, drops, reordering, and stale records. Detection latency is measured from the original event tick. A terminal drop can escape detection because a later source sequence never arrives, and staleness at or below two ticks can also go unflagged.

Availability is the fraction of canonical source sequences forwarded with their original payload and source time. Timely availability further requires their first usable delivery within two ticks. Delivery latency uses the first usable delivery for each sequence that arrives. The report uses nearest-rank p50, p95, and p99 for delivery latency and detection delays. Recovery measures the ticks from the last scheduled fault completion to the next unaffected timely delivery later in the run. Unavailable sequences may remain after timely delivery resumes. The output uses JSON `null` when the denominator is zero, no latency was observed, or recovery cannot be measured.

The evidence contains canonical events once. Each arm records the ordered deliveries, sequences passed on by the monitor, alerts, and evaluator truth rows. A delivery without its own `event` field refers to the canonical payload for that sequence. An explicit `null` represents a missing payload. Use `include_evidence=False` for a compact report.
