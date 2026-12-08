# Public rules for queue and quote replay

## Event and ordering rules

- Use a synthetic clock, positive integer prices in ticks, and positive integer quantities in lots. Keep the order of input rows at equal timestamps. Give each submission a fresh order ID. An owner can cancel the unfilled quantity of its own resting order.
- An incoming buy can match asks priced at or below its limit. An incoming sell can match bids priced at or above its limit. Match the best price first, then the oldest order at that price. A partial fill keeps the resting order's queue position. Each match transfers the smaller of the incoming and resting quantities at the resting order's price.
- A probe joins the back of the queue at its price if it rests. Its active window starts at arrival and ends at cancellation or the replay horizon. The case must say which event wins when a background order and the probe share a timestamp.
- The evaluator keeps IDs, order ownership, the canonical fill schedule, and the final book. Share only the observation format selected for an estimator and its own probe terms.

## Public observations

| View | Contents |
| --- | --- |
| Labeled depth deltas | Time, side, price, old and new aggregate size, and addition, cancellation, or trade class. |
| Unlabeled depth deltas | The same size transitions without cause labels. |
| Periodic snapshots | Aggregate sizes at declared sampling times. Order, timing, and cause of changes between samples are hidden. |

Choose a new tick price, split the opening size into distinct resting orders, and insert a passive probe. Add a later order at the same price. Schedule one cancellation and one marketable order against that level. Work out the FIFO answer by crossing off executed or canceled quantities in order and recording the probe's first execution time and total filled lots. To build an ambiguity case, try canceling a different same-sized order and compare the two public tapes. Each history must balance its own queue.

For a programmatic check, construct `OrderIntent(tick, owner, order_id, side, price, quantity)` and `CancelIntent(tick, owner, order_id)` records and pass them to `exchange_lab.replay`. For a passive probe, find `EventKind.FILL` events whose `counterparty_order_id` equals its ID. Sum their `quantity` and record the first matching event's `tick`. Keep those evaluator records separate from the public views.

## Scoring

- Score any fill as a binary outcome. Brier score is the mean squared difference between the model's any-fill probability and the FIFO outcome.
- Compare estimated total filled lots with FIFO in signed and absolute lots. A permissible fill path is nonnegative and cumulative filled quantity cannot exceed the probe's request.
- Compare first-fill times on cases meeting the declared joint-fill rule. State the number of cases scored alongside the error. A periodic sample tells you when a change was observed, and compatible events can have occurred before that observation.
- Use an indeterminate result when declared plausible paths yield materially different fill outcomes. State what paths and difference threshold you consider. Report the frequency separately from point-estimate errors so the denominator stays visible.
- Compare quote policies on paired sessions with equal background intents, opening inventory, fee policy, and closing mark. Use signed fills to calculate cash and inventory and mark both opening and closing positions. State how ties, modeled fills, and inventory exposure are scored.

Keep case inputs and worked answers in a local ignored directory. [Matching model](docs/model.md) · [Offline experiments](docs/replay-audits.md)
