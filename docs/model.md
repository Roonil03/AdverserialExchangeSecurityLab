# Exchange model and limitations

## Inputs and matching

The lab models one instrument on a single exchange. Prices are positive integer price ticks and quantities are positive integer lots. Replay uses a simulated clock. At the same tick it preserves the input order, so two calls with the same ordered workload can produce the same transcript and final state.

The best bid is the highest resting buy price. The best ask is the lowest resting sell price. An incoming buy can execute against an ask at or below its limit. An incoming sell can execute against a bid at or above its limit. At each price the oldest order executes first. A fill uses the resting price and the smaller of the two remaining quantities. The engine continues through eligible resting orders until the incoming order fills or reaches its limit. Any unfilled quantity rests at the incoming limit. A partially filled resting order keeps its place in the queue.

For example, if two asks of one lot each rest at price 101, a buy for one lot at 103 fills against the older ask at 101. The newer ask stays in the book. A buy for three lots in that same starting book generates two fills and leaves a one-lot bid at 103. Each fill counts once toward trades and its quantity counts once toward executed lots.

Order IDs are unique across accepted submissions within a run. The owner can cancel its own open order by ID, which removes the remaining lots. A cancel for a filled, canceled, or unknown order produces a rejection. Submissions with a duplicate accepted ID and cancel requests from a different owner also produce rejections without changing resting orders or balances.

## Accounting and reference price

For every fill, the buyer gains the executed lots and pays the resting price multiplied by quantity. The seller receives the same cash amount and gives up the same quantity. Cash is recorded in price ticks multiplied by lots. A participant can match against its own resting order. The fill counts toward trades and volume and the participant's cash and position changes offset each other. The engine checks transcript and book consistency, cash and position conservation, and that no crossed orders remain.

The built-in market maker, liquidity provider, and flow trader use a shared synthetic reference to place orders. The reference begins at 100 and moves by a seeded, bounded random walk. Workload generation uses a separate seeded stream for each strategy and runs before matching. Scheduled cancellations can occur after the final generation tick. The comparison defines its own mark-to-market convention for valuing final positions. [Comparison metrics](scenarios.md)

## Scope

In feed trials, one canonical matching run produces the exchange transcript and final book shared across the monitoring arms. A comparison delivers a copy of that transcript through the selected scenario so the monitor can observe faults without changing prior matching. Analysis uses the same workload across the comparison arms. [Scenario types, comparison arms, and metric definitions](scenarios.md) In [Order admission trials](admission.md), changes to order arrival before matching can change fills and final state.

Use results to reproduce behavior under the chosen synthetic fixture. Simulated ticks have no fixed conversion to milliseconds, and the workload has no calibration to real market activity. Multi-instrument and concurrent matching, fees, funding and margin, exchange-specific self-trade prevention, FIX, live order execution, and a dashboard are outside the matching model. A separate recorded-feed replay reconstructs observed books from market data. [Market-data replay guide](market-data.md) · [Design rationale, deferred work, and security practice mappings](design.md)
