# Exchange Security Lab design

Build a deterministic Python lab for measuring how an exchange and its monitors behave under controlled synthetic faults. A single-instrument limit order book processes generated orders and cancellations locally. The lab compares clean behavior, faulted behavior, and behavior with optional defenses enabled using the same workload. It produces replayable evidence for engineering tests and examples.

Recorded market-data replay builds a separate observed book from local provider files. It reports reference checks, source fingerprints, and final book hashes. The optional Kraken collector subscribes to one public Level 2 book for a bounded interval. [Recorded market data](market-data.md)

## Project landscape and reuse

The lab's original source uses the repository's [Eclipse Public License 2.0](../LICENSE). All six projects are design references. The lab uses original code and generated fixtures. For any future adoption, record the exact upstream revision, inspect file-level terms and data provenance, and meet applicable notice requirements. The public repositories with unclear terms supply research context only. [GitHub licensing guide](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository)

- **ABIDES.** A message-based Python discrete-event simulation with interacting agents and configurable network latency. Its repository license is BSD-3-Clause and includes additional component notices. Adopt the ideas of a simulated clock and explicit messages. The lab needs a smaller scheduler and a single local exchange. [Project and paper](https://github.com/abides-sim/abides), [license and notices](https://github.com/abides-sim/abides/blob/master/LICENSE.txt)
- **JAX-LOB.** A GPU-batched order-book simulator built for reinforcement-learning research. Use its separation of the book from the experiment environment as a reference. A small CPU-only runner makes this lab easier to replay and inspect. No clear project-wide reuse license was visible in the `jaxV3` directories of the two author repositories or the `jaxlob` PyPI metadata reviewed. [Paper](https://arxiv.org/abs/2308.13289), [jax-lob](https://github.com/KangOxford/jax-lob), [AlphaTrade](https://github.com/KangOxford/AlphaTrade), [PyPI metadata](https://pypi.org/project/jaxlob/)
- **HftBacktest.** A market-data replay engine that models feed latency, order latency, and queue position. Its project license is MIT. Use its distinction between event time, delivery time, and execution as a reference. The lab generates normal flow locally and owns the matching state, so its orders can change the simulated market. [Project documentation](https://github.com/nkaz001/hftbacktest), [license](https://github.com/nkaz001/hftbacktest/blob/master/LICENSE)
- **QuantConnect LEAN.** A modular event-driven engine for backtesting and live algorithm execution. Its engine license is Apache-2.0. Its component interfaces and interchangeable execution models are relevant design ideas. The lab's CLI only runs local simulations. Exchange adapters, live execution, and licensed market datasets are outside its scope. [Engine repository](https://github.com/QuantConnect/Lean), [license](https://github.com/QuantConnect/Lean/blob/master/LICENSE)
- **pitsim.** A single-venue Go simulator with agent-generated flow, invariant tests, and paired evaluation against a same-seed baseline. Its project license is MIT. Reuse the evaluation ideas of comparing paired seeds and reporting non-improvements. The lab uses reviewed, fixed fault schedules. [Project and evaluation](https://github.com/harsha-moparthy/pitsim), [license](https://github.com/harsha-moparthy/pitsim/blob/main/LICENSE)
- **Sentinel Trade Surveillance.** The `alimekawi9` project uses labeled synthetic data, simple rules, and a trained classifier to evaluate streaming alerts. Use its separation of synthetic ground truth, detector input, and reporting as a reference. The initial lab uses deterministic rules. No clear repository-wide license was visible on the default branch or in the package metadata reviewed. [Project and results](https://github.com/alimekawi9/sentinel-trade-surveillance), [package metadata](https://github.com/alimekawi9/sentinel-trade-surveillance/blob/master/pyproject.toml)

## Architecture

### Matching and replay

- Keep canonical state in a single-threaded order book. Use integer ticks for prices, integer lots for quantities, and simulated time. Match at the resting order's price, apply price priority followed by FIFO, and support partial fills and cancellation by order ID. Record deterministic rejections for invalid actions. Define order statuses and the untouched state each rejection guarantees.
- Generate all ordinary workload intents before applying faults. Use a seeded random generator for workload input and deterministic tie-breakers for events with equal timestamps. Reset exchange state and sequence counters for each run, and record the replay format version, config, workload seed, and input identity.
- Check exact quantity and ledger conservation where accounting is modeled. Verify that each fill has two known sides, quantities remain non-negative, canceled orders cannot fill later, and executable bids and asks clear without leaving a crossed book. Cover FIFO, partial fills, multi-price matching, and duplicate identifiers with focused examples.

### Faults and defenses

- Model faults as a small set of typed edits to generated events. Begin with bounded delay, drop, duplicate, or reorder operations on the simulated feed. Apply each at a declared event or interval and enforce limits on the scheduled operations. Preserve event identity and source sequence metadata so expected observations have a deterministic basis.
- Publish a canonical exchange transcript and pass only the delivered event stream to each monitor. A replay evaluator can read the fault schedule and canonical record. Monitors see public event metadata and maintain their own state. Candidate controls include duplicate suppression and sequence-gap alarms. This boundary makes it possible to compare observational disruption with matching correctness.
- Keep the simulation and standard strategies in the CLI process. Run user-supplied trading agents only inside a resource-limited, network-disabled Linux container. Pass a bounded synthetic snapshot in and validate the returned intent before scheduling it. A missing worker runtime or failed isolation check must stop custom-agent execution. Scenario authors use a bounded, data-only vocabulary for delays, drops, reordering, stale observations, service degradation, invalid messages, duplicates, and labeled market-integrity fixtures.

## Comparisons and evidence

- Run three arms with paired seeds and equivalent initial state and ordinary workload. Start with clean input and basic checks, apply the declared fault schedule with the same checks, then replay the fault schedule with the additional defense. Apply defenses to clean input as a control when measuring false alarms. Record the arm and any limits reached.
- Compare delivered and canonical event counts, fill and executed-lot totals, final-state hashes, and invariant violations. For feed-only faults, require the canonical trade and final book results to stay equivalent across arms. Record both the injected fault count and the number of events affected when those differ.
- For monitors, count true positives, false positives, and false negatives against the predeclared detection unit and matching rule. Report precision, recall, and detection delay in simulated ticks where defined. Record no-observation cases as undefined when a denominator is zero. Track duplicates and gaps separately and report per-seed outcomes and paired differences across several seeds.
- Persist a run manifest, event records, and a readable comparison. Include failure status and the first invariant or resource violation. Use canonical serialization to hash replayable evidence, keeping elapsed wall time outside deterministic hashes. Report elapsed runtime separately when relevant.

## Phased backlog

1. **Design and source review.** Document the experiment question, source and license findings, architecture boundaries, and risk register.
2. **Matching and clean replay.** Build a standard-library Python order book and a seeded event runner. Exit when the matching invariants and a repeatable clean run pass.
3. **Faults, defenses, and comparison.** Add bounded fault fixtures, a rule monitor, and the paired comparisons. Exit when a known fixture produces the expected evidence, an unfaulted control produces no false alerts for that fixture, and detector tests verify expected misses and false alerts.
4. **Worker and reproducibility.** Validate worker inputs, exercise resource limits and timeouts, and document replay commands. Exit when a clean checkout can generate the sample comparison locally and a worker failure leaves a controlled, diagnosable result.
5. **Broader evaluation.** Add more generated workloads and seed coverage, then review detector behavior on unseen fixtures and revisit the risk register before extending scope.

## Risk register

- **External access or capability drift (high).** Keep all runs local and scenario types declarative. Validate inputs at the worker boundary, run trusted code, and keep integrations and executable payloads outside the scenario format. Verify the local demo works offline.
- **Incorrect exchange state (high).** Lock down price-time priority, partial-fill accounting, and cancellation with fixed fixtures and conservation tests. Record rejected events and surface any invariant failure before comparing outcomes.
- **Replay divergence (high).** Use a simulated clock, stable event ordering, explicit seeded generation, and canonical records. Test that two independent runs with the same inputs agree at both event and final-state level.
- **Unbounded worker consumption (high).** Cap schedules, event counts, artifact size, and worker runtime. Treat limit hits and process failures as explicit outcomes. Test that interrupted runs leave inspectable diagnostics.
- **Misleading detector scores (medium).** Prevent access to schedule labels during detection, apply the same workloads across arms, and report missed faults and clean-run false alerts. Interpret scores within the synthetic workload and declared detection unit.
- **License or fixture provenance (medium).** Track upstream sources and reuse decisions. Use generated fixtures and original implementation. Confirm terms and notices before introducing any external artifact.

## Security development references

NIST SSDF 1.1 provides the development practices for this plan. Record requirements and design risks under PO.1 and PW.1, review and test the code under PW.7 and PW.8, and convert verified issues into regression cases under RV.2 and RV.3. NIST's publication index lists SSDF 1.1 as final and 1.2 as an initial public draft. [NIST SP 800-218](https://csrc.nist.gov/pubs/sp/800/218/final), [SSDF publications](https://csrc.nist.gov/projects/ssdf/publications)

NIST CSF 2.0 supplies vocabulary for the intended controls. Governing and identifying cover setting scope and reviewing risks, protecting covers worker limits and input validation, detecting covers monitoring and invariants, and responding and recovering cover diagnosing a failed run and verifying a clean replay. These are project mappings to framework outcomes. [NIST CSF 2.0](https://www.nist.gov/publications/nist-cybersecurity-framework-csf-20)
