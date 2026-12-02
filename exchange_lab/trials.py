"""Run paired synthetic-feed experiments against a single exchange replay."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict
from itertools import islice

from .book import CancelIntent, Event, Intent, InvariantViolation, OrderIntent, Side, normalize_intent
from .market import REPLAY_FORMAT_VERSION, generate_workload, replay
from .metrics import REFERENCE_PRICE, market_metrics, security_metrics
from .scenarios import (
    TIMELY_TICKS, BaselineMonitor, Defense, FeedDelivery, FaultObservation, FixedScenarioAgent,
    Observation, Scenario, ScenarioAgent, SequenceDefense, make_feed,
)


TRIAL_FORMAT_VERSION = 1
MAX_EXTRA_INTENTS = 128
_SECURITY_CHANGES = (
    "true_positives", "false_alerts", "false_negatives", "precision", "recall",
    "availability", "timely_availability", "duplicates_forwarded", "recovery_ticks",
)
_PARTICIPANT_CHANGES = ("pnl", "max_drawdown", "fill_rate", "avg_slippage_ticks", "inventory")


def compare(
    seed: int,
    steps: int = 100,
    *,
    scenario: Scenario | ScenarioAgent | None = None,
    extra_intents: Iterable[Intent] = (),
    include_evidence: bool = True,
    defense: Callable[[], Defense] | None = None,
) -> dict:
    """Compare four paired arms using a fresh monitor in each arm."""
    workload = generate_workload(seed, steps)
    if scenario is None or isinstance(scenario, Scenario):
        scenario = FixedScenarioAgent(Scenario() if scenario is None else scenario)
    if not isinstance(scenario, ScenarioAgent):
        raise TypeError("expected a typed Scenario or ScenarioAgent")
    schedule = scenario.schedule(seed, steps)
    if not isinstance(schedule, Scenario):
        raise TypeError("scenario agent must return a typed Scenario")
    make_defense = SequenceDefense if defense is None else defense
    defended, defended_control = make_defense(), make_defense()
    if defended is defended_control or type(defended) is not type(defended_control):
        raise ValueError("defense factory must return fresh monitors of the same type")
    extra = tuple(islice(extra_intents, MAX_EXTRA_INTENTS + 1))
    if len(extra) > MAX_EXTRA_INTENTS:
        raise ValueError(f"at most {MAX_EXTRA_INTENTS} extra intents are supported")
    manifest = {
        "format_version": TRIAL_FORMAT_VERSION,
        "engine_replay_format_version": REPLAY_FORMAT_VERSION,
        "seed": seed,
        "steps": steps,
        "scenario": schedule.to_dict(),
        "extra_intents": [_intent_record(intent) for intent in extra],
        "timely_ticks": TIMELY_TICKS,
        "reference_price": REFERENCE_PRICE,
        "baseline_monitor": BaselineMonitor.__name__,
        "defense": type(defended).__name__,
    }
    try:
        market = replay(workload + extra)
    except InvariantViolation as error:
        return {
            "status": "failed", "manifest": manifest, "runs": {}, "deltas": {},
            "failure": {"type": "exchange_invariant", "detail": str(error), "invariant_violations": 1},
        }
    manifest.update({
        "workload_hash": market.workload_hash,
        "canonical_event_hash": market.event_hash,
        "canonical_state_hash": market.state_hash,
    })
    market_report, participants, rejections = market_metrics(market)
    clean, _ = make_feed(market.events, Scenario())
    faulted, truth = make_feed(market.events, schedule)

    arms = (
        ("clean", clean, (), 0, BaselineMonitor()),
        ("scenario", faulted, truth, len(schedule.faults), BaselineMonitor()),
        ("defended", faulted, truth, len(schedule.faults), defended),
        ("clean_defended", clean, (), 0, defended_control),
    )
    runs, evidence = {}, {}
    for name, deliveries, labels, fault_count, monitor in arms:
        observation = monitor.inspect(deliveries)
        security = security_metrics(market, deliveries, observation, labels, rejections)
        security["scheduled_faults"] = fault_count
        runs[name] = {
            "market": market_report.copy(),
            "participants": {owner: row.copy() for owner, row in participants.items()},
            "security": security,
        }
        if include_evidence:
            evidence[name] = _arm_evidence(market.events, deliveries, observation, labels)
    result = {
        "status": "ok",
        "manifest": manifest,
        "runs": runs,
        "deltas": {
            "scenario_vs_clean": _differences(runs["scenario"], runs["clean"]),
            "defended_vs_scenario": _differences(runs["defended"], runs["scenario"]),
            "clean_defended_vs_clean": _differences(runs["clean_defended"], runs["clean"]),
        },
    }
    if include_evidence:
        result["evidence"] = {"canonical": [_event_record(event) for event in market.events], "runs": evidence}
    return result


def _intent_record(intent: Intent) -> dict:
    if isinstance(intent, OrderIntent):
        if not isinstance(intent.side, Side):
            raise ValueError("extra intent has an invalid side")
        payload = {
            "kind": "submit", "order_id": intent.order_id, "side": intent.side.value,
            "price": intent.price, "quantity": intent.quantity,
        }
    elif isinstance(intent, CancelIntent):
        payload = {"kind": "cancel", "order_id": intent.order_id}
    else:
        raise ValueError("extra intent is not an exchange intent")
    normalize_intent(payload, tick=intent.tick, owner=intent.owner)
    return {"tick": intent.tick, "owner": intent.owner, **payload}


def _event_record(event: Event) -> dict:
    record = asdict(event)
    record["kind"] = event.kind.value
    record["side"] = event.side.value if event.side is not None else None
    return record


def _arm_evidence(
    canonical: tuple[Event, ...],
    deliveries: tuple[FeedDelivery, ...],
    observation: Observation,
    truth: tuple[FaultObservation, ...],
) -> dict:
    feed = []
    for delivery in deliveries:
        record = {
            "sequence": delivery.sequence, "source_tick": delivery.source_tick, "delivery_tick": delivery.delivery_tick,
        }
        if delivery.event is None:
            record["event"] = None
        elif delivery.event != canonical[delivery.sequence - 1]:
            record["event"] = _event_record(delivery.event)
        feed.append(record)
    return {
        "deliveries": feed,
        "forwarded_sequences": [delivery.sequence for delivery in observation.forwarded],
        "alerts": [{**asdict(alert), "signal": alert.signal.value} for alert in observation.alerts],
        "truth": [{**asdict(row), "signal": row.signal.value, "kind": row.kind.value} for row in truth],
    }


def _differences(current: dict, previous: dict) -> dict:
    def subtract(now: dict, before: dict, keys: tuple[str, ...]) -> dict:
        return {key: now[key] - before[key] if now[key] is not None and before[key] is not None else None for key in keys}

    return {
        "security": subtract(current["security"], previous["security"], _SECURITY_CHANGES),
        "participants": {
            owner: subtract(row, previous["participants"][owner], _PARTICIPANT_CHANGES)
            for owner, row in current["participants"].items()
        },
    }
