# Exchange Security Lab design

The lab measures how a local single-instrument exchange and its monitors behave under controlled synthetic faults. Its standard-library Python engine processes generated orders and cancellations deterministically. Feed trials share one canonical matching replay across four observation arms. Admission trials change order arrival before matching and replay each arm separately. The lab produces replayable evidence for engineering tests and examples.

## Project landscape and reuse

The lab's original source uses the repository's [Eclipse Public License 2.0](../LICENSE). The lab uses original code and generated fixtures. For any future adoption, record the exact upstream revision, inspect file-level terms and data provenance, and meet applicable notice requirements. Public repositories with unclear terms supply research context only. [GitHub licensing guide](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)

The six historical project observations and source links are preserved in the [source review archive](archive/design-source-review-2026-12-02-177714a.md). Recheck upstream terms before adopting an artifact. Exchange adapters, live execution, and licensed market datasets remain outside the lab's scope.

## Architecture

### Matching and replay

- Keep canonical state in a single-threaded order book. Use integer ticks for prices, integer lots for quantities, and simulated time. Match at the resting order's price, apply price priority followed by FIFO, and support partial fills and cancellation by order ID. Record deterministic rejections for invalid actions. Define order statuses and the untouched state each rejection guarantees.
- Generate all ordinary workload intents before applying faults. Use a seeded random generator for workload input and deterministic tie-breakers for events with equal timestamps. Reset exchange state and sequence counters for each run, and record the replay format version, config, workload seed, and input identity.
- Check exact quantity and ledger conservation where accounting is modeled. Verify that each fill has two known sides, quantities remain non-negative, canceled orders cannot fill later, and executable bids and asks clear without leaving a crossed book. Cover FIFO, partial fills, multi-price matching, and duplicate identifiers with focused examples.

### Faults and defenses

- Feed scenarios apply typed edits after matching. The bounded, data-only vocabulary covers delay, drop, reorder, stale observations, service degradation, duplicates, missing payloads, and a labeled quantity-mismatch fixture. Preserve event identity and source sequence metadata. The [scenario implementation](../exchange_lab/scenarios.py) bounds schedule length, fault duration, and degradation ranges and rejects overlapping faults. The [comparison CLI](../exchange_lab/__main__.py) bounds workload length and scenario-file size. See [scenario trials](scenarios.md).
- Publish a canonical exchange transcript and pass only the delivered event stream to each monitor. The evaluator reads the fault schedule and canonical record. Monitors see public event metadata and maintain their own state. The baseline rejects missing payloads. The sequence defense suppresses duplicates, flags gaps and observations beyond its freshness threshold, and rejects missing payloads and negative remaining quantities. Gap and freshness alerts can leave events forwarded. A terminal drop and staleness within the threshold can be missed.
- Admission experiments generate the ordinary workload once, then delay selected flow submissions before matching within the [admission implementation's bounds](../exchange_lab/admission.py). An age guard discards submissions older than its configured threshold. Cancellations keep their original times and can arrive before a delayed submission. Each arm replays its admitted inputs, so fills, participant outcomes, and final state can change. See [admission trials](admission.md).
- Keep the simulation and standard strategies in the CLI process. Run user-supplied trading agents only inside a resource-limited, network-disabled Linux container. Pass a bounded synthetic snapshot in and validate the returned intents before scheduling them. A missing worker runtime or failed isolation check must stop custom-agent execution. The [worker implementation](../exchange_lab/worker.py) limits returned intents, source and snapshot size, each output stream, and decision time. See [worker controls and trust boundary](worker.md).

## Comparisons and evidence

- Feed comparisons perform one canonical matching replay and share its market and participant results across `clean`, `scenario`, `defended`, and `clean_defended`. Each arm uses a fresh monitor. The clean defended control measures false alerts. Admission comparisons use the same four arm names with separate matching replays.
- Compare delivered and canonical event counts, fill and executed-lot totals, final-state hashes, and invariant violations. Feed faults leave canonical trading results identical across arms by construction. Record both the scheduled fault count and the expected detection units when those differ.
- For monitors, match alerts to ground truth by source sequence and signal kind. Count true positives, false alerts, and false negatives, and report precision, recall, and detection delay in simulated ticks where defined. A zero denominator produces `null`. Track duplicates and sequence gaps separately, retaining gap details in per-arm alert evidence. Report availability, timely availability, and recovery. Retain per-seed outcomes and paired differences when extending seed coverage.
- The feed CLI always prints a readable comparison on success. The optional `--output` argument saves the full manifest and event evidence to a file. Canonical serialization hashes workloads, events, and final state. Benchmark wall time is reported separately. A structured exchange-invariant failure result can be saved to the requested output before the CLI exits with an error.
- Worker failure exits before writing or replacing output. Evidence writes use a temporary file and replacement, preserving the previous report if serialization fails. Saving worker and resource-failure diagnostics independently remains an open decision. Any future failure artifact must preserve the previous report behavior.

## Implemented work and open tasks

1. **Design and source review.** The experiment boundaries, source review archive, reuse guidance, and risk register are documented.
2. **Matching and clean replay.** The order book and seeded runner have matching, accounting, rejection, and deterministic replay tests.
3. **Faults, defenses, and comparison.** Bounded feed fixtures, sequence controls, four-arm evidence, and admission trials are implemented. Tests cover known detections, misses, and clean-control false alerts.
4. **Worker and reproducibility.** Worker protocol validation, isolation checks, bounded execution, replay commands, and output-preservation tests are implemented. Real Docker tests are opt-in through `EXCHANGE_LAB_TEST_DOCKER=1` and require a local Linux daemon and cached image. Saving worker and resource-failure diagnostics independently remains open.
5. **Broader evaluation.** Add more generated workloads and seed coverage, then review detector behavior on unseen fixtures and revisit the risk register before extending scope.

## Risk register

- **External access or capability drift (high).** Keep all runs local and scenario types declarative. Validate inputs at the worker boundary, run trusted code, and keep integrations and executable payloads outside the scenario format. Verify the local demo works offline.
- **Incorrect exchange state (high).** Lock down price-time priority, partial-fill accounting, and cancellation with fixed fixtures and conservation tests. Record rejected events and surface any invariant failure before comparing outcomes.
- **Replay divergence (high).** Use a simulated clock, stable event ordering, explicit seeded generation, and canonical records. Test that two independent runs with the same inputs agree at both event and final-state level.
- **Unbounded worker consumption (high).** Keep explicit bounds on event counts and artifact size as design requirements. Implemented controls cap schedules, workload size, worker inputs, output streams, and runtime. Treat limit hits and process failures as errors and test cleanup. Decide how to save worker and resource-failure diagnostics independently while preserving previous reports.
- **Misleading detector scores (medium).** Prevent access to schedule labels during detection, apply the same workloads across arms, and report missed faults and clean-run false alerts. Interpret scores within the synthetic workload and declared detection unit.
- **License or fixture provenance (medium).** Track upstream sources and reuse decisions. Use generated fixtures and original implementation. Confirm terms and notices before introducing any external artifact.

## Security development references

NIST SSDF 1.1 provides the development practices for this plan. Record requirements and design risks under PO.1 and PW.1, review and test the code under PW.7 and PW.8, and convert verified issues into regression cases under RV.2 and RV.3. Use NIST's publication index as the authority for current publication status. [NIST SP 800-218](https://csrc.nist.gov/pubs/sp/800/218/final), [SSDF publications](https://csrc.nist.gov/projects/ssdf/publications)

NIST CSF 2.0 supplies vocabulary for the intended controls. Governing and identifying cover setting scope and reviewing risks, protecting covers worker limits and input validation, detecting covers monitoring and invariants, and responding and recovering cover diagnosing a failed run and verifying a clean replay. These are project mappings to framework outcomes. [NIST CSF 2.0](https://www.nist.gov/publications/nist-cybersecurity-framework-csf-20)
