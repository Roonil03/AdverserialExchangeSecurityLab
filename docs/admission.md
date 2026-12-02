# Order admission trials

The admission trial changes order arrival before matching. For each seed it generates the ordinary workload once, delays selected flow trader submissions, and replays the resulting inputs with and without an age guard. The clean replay and clean guard control use the original inputs. The feed experiments in [Scenario trials](scenarios.md) apply their faults after matching.

Run the example from the repository root.

```text
python -m exchange_lab.admission --seed 7 --steps 40
```

The Python entry point is `compare_admission(seed, steps=40, *, schedule=None, max_age=2)` from `exchange_lab.admission`. Pass an `AdmissionSchedule(first=3, every=5, count=8, ticks=4)` to select submissions starting at the third flow order, every fifth order after it, up to eight orders. The schedule supports up to 16 submissions and 64 ticks of delay, and selection stops at the end of the workload. The manifest records the settings, selected order IDs, and source workload hash. Each arm reports its admitted workload hash and participant metrics. The top-level `participant_deltas_from_clean` contains deltas for `scenario`, `defended`, and `clean_defended` relative to `clean`.

The guard compares arrival time with the original submission time and discards arrivals older than `max_age`. Cancellation messages keep their scheduled times. A cancel can reach the exchange before its delayed submit and return `unknown_order`, which the report counts as a prearrival cancel rejection. Guard expirations are counted at the admission boundary. These are distinct from exchange rejections after a fully filled order. Arrival latency describes attempted submissions, including expired ones.

With the default example, clean matching executes 133 lots. Admission delay reduces that to 127 lots. The guard discards eight late submissions and the defended replay executes 123 lots. The maker's P&L falls from 274 in the clean run to 253 with the delay and 171 with the guard, in tick-lots at the fixed 100-tick mark. The control rejects zero clean submissions. An age guard can remove stale orders while reducing participation, so an admission improvement can coincide with worse trading outcomes for individual participants.
