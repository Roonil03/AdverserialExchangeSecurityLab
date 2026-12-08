# Offline feed recovery

This exercise tests when a consumer can publish a trustworthy Level 2 book after continuity loss. It delivers bounded synthetic updates for one instrument to a guarded consumer and an arrival-order consumer. Both use the lab's observed-book reconstruction. The sequence numbers, checkpoint permissions, and clocks belong to the fixture. [Recorded provider feeds](market-data.md)

## Run the exercise

Run from the repository root with Python 3.11 or newer. Create `.local/` to save a report.

```sh
python -m exchange_lab.feed_recovery
python -m exchange_lab.feed_recovery --seed 7 --trials 1 --output .local/recovery-seed7.json
python -m exchange_lab.feed_recovery --wall-clock
```

The default runs seeds 1 through 100 and prints a JSON summary. Add `--output` to save the complete report, with the manifest, scheduled deliveries, exact decimal rows, per-seed comparison, and decision traces. The same seeds produce identical evidence on repeat runs of the same version. The command exits with status 1 if the guarded consumer publishes unverified state or fails to verify and finish on the exact reference state in every trial.

## Publication states

- **Healthy.** The fixture supplies a trusted initial snapshot. The consumer validates each subsequent contiguous update against the independently stored expected state before publishing.
- **Stale.** A missing, duplicate, or old sequence, an invalid payload, or a state mismatch closes publication. Late deltas leave the gate closed. A replacement snapshot must use an approved checkpoint at least as recent as the highest known sequence observed and newer than the last accepted sequence. Its identity, depth, and complete state hash must match the configured reference.
- **Recovering.** The approved snapshot has rebuilt the candidate book. The next sequence must arrive with a valid incremental payload and produce the independently expected book. A gap, duplicate, missing payload, or mismatch discards the candidate and requires a later approved snapshot.
- **Verified.** A matching contiguous update reopens publication. Each subsequent update still needs to pass the sequence and state checks.

Use `RecoveryGate` with a `SequencedFrame` containing a sequence, receipt tick, and observed book frame. The caller configures checkpoint sequences and expected hashes ahead of replay. The fixture builds each expected full book from its own unperturbed state before delivering the affected stream. Each hash covers both sides through the configured depth, including prices and sizes beyond the report preview. A received frame provides the levels to test. `receive()` returns the diagnostic decision and candidate hash when available. `trusted_book` and each decision's `trusted_sha256` are null in the stale and recovering states.

In seed 7, the missing sequence 6 becomes visible at tick 7 when sequence 7 arrives. The gate rejects an older checkpoint at tick 10 and an incorrect candidate for checkpoint 9 at tick 11. The valid checkpoint arrives at tick 12 and enters recovering. Sequence 10 reconciles at tick 17, five simulated ticks later, and opens publication.

## Results for 100 seeds

Each trial has 21 canonical sequence positions including the initial snapshot and up to 12 levels per side. The fault schedule permanently omits one delta in 50 trials and delays it until a later sequence has arrived in the other 50. Each trial offers an old snapshot, a wrong snapshot, and then a valid snapshot.

- The guarded consumer verified the exact book in all 100 trials and finished with the exact final book in all 100. It emitted zero unverified outputs and zero state mismatches.
- The arrival-order consumer published 550 unverified outputs, including 300 with a state hash different from the reference at the row's sequence. It also finished with the exact final book in all 100 trials. A final hash alone misses the publications during lost continuity.
- The valid snapshot receipt to verification interval ranged from 1 to 5 simulated ticks, with a median of 3 and p95 of 5. The harness measures the difference between receipt ticks assigned by the delivery schedule. It uses the nearest-rank p95.

An unverified output is a publication during the independently scheduled interval from gap detection through the last receipt before verification, or a publication whose state hash differs from the expected hash at that sequence. State mismatch counts measure the hash comparison alone. The arrival-order control measures the effect of publication without a continuity check using the same deliveries.

`--wall-clock` measures local elapsed time from the call that receives the valid snapshot through the call that verifies the candidate. It includes book processing and bookkeeping between those calls. The simulator advances receipt ticks without sleeping. One Windows run with Python 3.12.13 measured a median of 0.364 ms and p95 of 0.620 ms. These timings vary by run and appear in a separate `wall_clock` section, outside the deterministic traces and manifests.
