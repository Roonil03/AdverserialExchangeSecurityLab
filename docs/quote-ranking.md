# Quote policy ranking

The experiment ranks symmetric quote offsets of one, two, and three ticks under the canonical FIFO matcher and the conservative and expected-fill models for each resolution view. The default uses 30 held-out synthetic sessions, seeds 30001 through 30030, separate from the resolution scoring seed. It applies the fixed model settings to every session. [Market-data resolution audit](resolution-audit.md)

```sh
python -m exchange_lab.quote_ranking
python -m exchange_lab.quote_ranking --sessions 2
mkdir -p .local
python -m exchange_lab.quote_ranking --output .local/quote-ranking.json
```

The command prints the manifest and aggregate comparison. Create `.local/` before saving the report there. `--output` also saves the per-session rankings, policy metrics, paired differences, and background and canonical replay fingerprints. `--sessions` takes a prefix of the held-out range for a shorter run.

## Paired sessions

Each session starts with zero policy inventory and cash. Every policy posts a one-lot bid and a one-lot ask around a fixed 100-tick anchor. For example, the two-tick policy posts 98 and 102. Each pair rests for 1,000 modeled microseconds. The round then cancels any remainder. The next pair uses the same offset. There are 12 rounds per session and 24 submitted lots per policy. Inventory and cash carry across rounds. A single synthetic closing mark from 96, 98, 100, 102, or 104 is drawn before replay and shared by all policies and views for that session.

Background quotes, cancellations, sweep quantities and price limits are fixed before any policy is replayed. The canonical run inserts the policy into the book and executes the same background instructions, so the policy can change the matched counterparties, subsequent displayed depth, and available liquidity. In the frozen runs, the background book evolves once without the policy. Each model sees opening depth and the per-price observations of this common tape. In the labeled view a known trade can use the recorded execution volume at that level. Frozen depth can miss volume from an aggressor that would have reached a marginal quote in canonical replay. The coarser views additionally infer from unknown reductions or sample intervals. [Canonical matching](model.md) · [Market-data resolution audit](resolution-audit.md)

The ledger charges one half tick-lot per filled lot. It marks closing inventory at the common close and subtracts these fees from gross P&L. Monetary values in JSON use integer half tick-lots for canonical fills and conservative witnesses. For expected fills, the ledger uses fractional lots from the equally weighted feasible histories, so expected fees and net P&L can also be fractional. The canonical cash balance before fees and closing inventory reconcile with the matching engine's participant account. Every quote's fills fit within its own size and lifetime.

The snapshot view has an opening depth sample at quote placement followed by samples every 250 modeled microseconds. The model posts estimated fills at their observed delta time or the closing sample tick for snapshots. Snapshot execution can fall anywhere within the modeled interval. End-of-tick inventory uses these posting times to compute peak absolute inventory and the integral of absolute inventory in lot-microseconds. For the expected-fill runs, both metrics use the mean position path. These values can differ from mean absolute exposure or mean peak risk across jointly realized fills.

## Rankings and uncertainty

A per-session rank compares net P&L for all three offsets. Scores within `1e-9` half tick-lots of the highest score in a rank group tie. The report keeps the co-winner set and orders offsets from smallest to largest within a tie. A strict winner flip means the new and canonical co-winner sets are disjoint. The chosen-winner count also shows changes introduced by tie-breaking. Pairwise strict reversals count comparisons where both ranks strictly prefer opposing offsets. The report includes the paired P&L difference between each model and FIFO for the same policy and the paired P&L gap between policies within each arm.

The primary ranking uses all estimated fills and counts indeterminate quotes, where feasible witnesses disagree on fill quantity or first-fill timing. The sensitivity run credits zero fills to those quotes and re-ranks the same sessions. It records how co-winners, ordering, and strict preferences change. It also counts sessions in which every policy quote is determinate. [Indeterminacy rule](resolution-audit.md)

## Held-out results

The 30 sessions use background SHA-256 `185acda2b8a5855629e2b9341f762745d18cbbe56d79e5c9a83fa69921aa3437`.

- **Canonical FIFO.** The two-tick policy wins 26 sessions and the three-tick policy wins 4. The one-, two-, and three-tick policies fill 708, 545, and 237 lots. Their total net P&L is 740, 1,639, and 1,165 half tick-lots. Mean peak absolute inventory is 1.27, 2.60, and 2.90 lots in the same order.
- **Labeled deltas.** The conservative model has 15 strict winner flips and changes the ordered ranking in 23 sessions. The expected-fill model has 9 strict winner flips and changes the ordering in 11 sessions. The two-tick policy's mean paired net P&L difference from FIFO is −39.93 half tick-lots under the conservative model and −15.61 under the expected-fill model.
- **Unlabeled deltas.** The conservative model gives zero fills to each policy and all three policies tie in every session. The expected-fill model has 2 strict winner flips and changes the ordering in 6 sessions. Its winner totals are the same as FIFO's across all 30 sessions, with the winners changing on two individual seeds.
- **Snapshots.** The conservative model gives every policy zero fills. The expected-fill model chooses the three-tick policy in all 30 sessions, producing 26 strict winner flips. Its mean paired net P&L difference from FIFO is +2.64 half tick-lots for the three-tick policy, with a mean peak absolute inventory of 0.21 lots on the mean path.

Each reduced view has at least one indeterminate quote in every session. The expected-fill snapshot model flags all 720 quotes per policy. Giving indeterminate quotes zero credit changes all 30 of that model's co-winner sets to three-way ties. The labeled expected-fill model changes its co-winner sets in 11 sessions under the same sensitivity rule. The conservative unlabeled and snapshot arms already tie throughout, so the smallest-offset rule selects one tick in all sessions while their strict winner flip counts remain zero.
