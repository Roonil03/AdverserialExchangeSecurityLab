import unittest
from dataclasses import FrozenInstanceError

from exchange_lab import (
    Account,
    CancelIntent,
    EventKind,
    OrderBook,
    OrderIntent,
    Side,
    generate_workload,
    normalize_intent,
    replay,
)


class MatchingTests(unittest.TestCase):
    def test_sweeps_price_levels_with_fifo_and_partial_fill_at_resting_price(self):
        result = replay([
            OrderIntent(0, "alice", "better", Side.SELL, 99, 2),
            OrderIntent(0, "bob", "first", Side.SELL, 100, 3),
            OrderIntent(0, "carol", "second", Side.SELL, 100, 4),
            OrderIntent(0, "dana", "worse", Side.SELL, 101, 1),
            OrderIntent(1, "eve", "taker", Side.BUY, 101, 6),
        ])
        fills = [event for event in result.events if event.kind == EventKind.FILL]
        self.assertEqual([(e.counterparty_order_id, e.price, e.quantity) for e in fills], [
            ("better", 99, 2), ("first", 100, 3), ("second", 100, 1),
        ])
        self.assertEqual([(order.order_id, order.remaining) for order in result.snapshot.asks], [
            ("second", 3), ("worse", 1),
        ])
        self.assertEqual(result.snapshot.bids, ())
        self.assertEqual(result.trade_count, 3)
        self.assertEqual(result.executed_lots, 6)
        self.assertEqual(result.snapshot.accounts, (
            Account("alice", -2, 198), Account("bob", -3, 300),
            Account("carol", -1, 100), Account("dana"), Account("eve", 6, -598),
        ))

    def test_partial_aggressor_rests_and_cancel_preserves_fifo(self):
        result = replay([
            OrderIntent(0, "alice", "ask", Side.SELL, 100, 2),
            OrderIntent(1, "bob", "first", Side.BUY, 100, 5),
            OrderIntent(2, "carol", "middle", Side.BUY, 100, 3),
            OrderIntent(3, "dana", "last", Side.BUY, 100, 4),
            CancelIntent(4, "carol", "middle"),
            OrderIntent(5, "eve", "cross", Side.SELL, 100, 5),
        ])
        fills = [event for event in result.events if event.kind == EventKind.FILL]
        self.assertEqual([(e.counterparty_order_id, e.quantity) for e in fills], [
            ("ask", 2), ("first", 3), ("last", 2),
        ])
        self.assertEqual([(order.order_id, order.remaining) for order in result.snapshot.bids], [("last", 2)])

    def test_rejections_leave_orders_and_accounts_intact(self):
        result = replay([
            OrderIntent(0, "alice", "order", Side.BUY, 100, 2),
            CancelIntent(1, "bob", "order"),
            OrderIntent(2, "alice", "invalid", Side.SELL, 100, False),
            CancelIntent(3, "alice", "order"),
            CancelIntent(4, "alice", "order"),
            OrderIntent(5, "alice", "order", Side.BUY, 100, 2),
        ])
        self.assertEqual([event.reason for event in result.events if event.kind == EventKind.REJECTED], [
            "not_order_owner", "invalid_quantity", "unknown_order", "duplicate_order_id",
        ])
        self.assertEqual(result.snapshot.bids, ())
        self.assertEqual(result.snapshot.asks, ())
        self.assertEqual(result.snapshot.accounts, (Account("alice"),))
        self.assertEqual(result.snapshot.accepted_order_ids, ("order",))

    def test_orders_cannot_reuse_filled_identifiers(self):
        result = replay([
            OrderIntent(0, "alice", "sell", Side.SELL, 100, 1),
            OrderIntent(1, "bob", "buy", Side.BUY, 100, 1),
            OrderIntent(2, "carol", "sell", Side.SELL, 100, 1),
        ])
        self.assertEqual(result.events[-1].reason, "duplicate_order_id")
        self.assertEqual(result.trade_count, 1)

    def test_direct_matching_requires_monotonic_time(self):
        book = OrderBook()
        book.apply(OrderIntent(9, "alice", "order", Side.BUY, 100, 2))
        state = book.snapshot()
        with self.assertRaisesRegex(ValueError, "monotonic"):
            book.apply(CancelIntent(8, "alice", "order"))
        self.assertEqual(state, book.snapshot())


class ReplayTests(unittest.TestCase):
    def test_seeded_workload_repeats_and_contains_three_baseline_agents(self):
        workload = generate_workload(73, steps=40)
        first = replay(workload)
        second = replay(generate_workload(73, steps=40))
        self.assertEqual(first, second)
        self.assertNotEqual(first.workload_hash, replay(generate_workload(74, steps=40)).workload_hash)
        self.assertEqual({intent.owner for intent in workload}, {"maker", "flow", "liquidity"})
        self.assertGreater(first.trade_count, 0)
        self.assertIn(EventKind.CANCELED, {event.kind for event in first.events})
        self.assertEqual(sum(row.position for row in first.snapshot.accounts), 0)
        self.assertEqual(sum(row.cash for row in first.snapshot.accounts), 0)
        self.assertEqual([e.sequence for e in first.events], list(range(1, len(first.events) + 1)))
        with self.assertRaises(FrozenInstanceError):
            first.events[0].sequence = 0

    def test_replay_schedules_by_tick_and_breaks_ties_by_input_order(self):
        result = replay([
            OrderIntent(1, "alice", "last-input-time", Side.BUY, 100, 3),
            OrderIntent(0, "bob", "first", Side.SELL, 100, 2),
            OrderIntent(0, "carol", "second", Side.SELL, 100, 2),
        ])
        self.assertEqual([event.order_id for event in result.events[:3]], ["first", "second", "last-input-time"])
        self.assertEqual(result.events[3].counterparty_order_id, "first")
        self.assertEqual(result.events[4].counterparty_order_id, "second")


class WorkerIntentTests(unittest.TestCase):
    def test_normalizes_submit_and_cancel_with_runner_identity(self):
        self.assertEqual(
            normalize_intent({"kind": "submit", "order_id": "a", "side": "buy", "price": 10, "quantity": 2},
                             tick=7, owner="child"),
            OrderIntent(7, "child", "a", Side.BUY, 10, 2),
        )
        self.assertEqual(normalize_intent({"kind": "cancel", "order_id": "a"}, tick=8, owner="child"),
                         CancelIntent(8, "child", "a"))

    def test_rejects_malformed_worker_payloads(self):
        order = {"kind": "submit", "order_id": "a", "side": "buy", "price": 10, "quantity": 2}
        payloads = [
            None, [order], order | {"quantity": True}, order | {"price": 0}, order | {"price": 10.0},
            order | {"side": []}, order | {"order_id": "a "}, order | {"owner": "other"},
            order | {"tick": 2}, {"kind": "cancel", "order_id": "a", "quantity": 1},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    normalize_intent(payload, tick=0, owner="child")


if __name__ == "__main__":
    unittest.main()
