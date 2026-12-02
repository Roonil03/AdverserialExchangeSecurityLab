"""Measure local clean runs, with an untimed reference replay for each seed."""

from __future__ import annotations

import platform
import statistics
import sys
from time import perf_counter_ns

from .market import MAX_WORKLOAD_STEPS, generate_workload, replay


def benchmark(seeds: list[int], steps: int, repeats: int) -> dict:
    if not 1 <= len(seeds) <= 16 or len(set(seeds)) != len(seeds):
        raise ValueError("provide 1 to 16 distinct seeds")
    if not 1 <= repeats <= 10:
        raise ValueError("use 1 to 10 timed repetitions")
    if not 1 <= steps <= MAX_WORKLOAD_STEPS:
        raise ValueError(f"use 1 to {MAX_WORKLOAD_STEPS} generation steps")

    rows = []
    for seed in seeds:
        workload = generate_workload(seed, steps)
        reference = replay(workload)
        durations = []
        for _ in range(repeats):
            start = perf_counter_ns()
            run = replay(workload)
            duration = perf_counter_ns() - start
            if (run.event_hash, run.state_hash) != (reference.event_hash, reference.state_hash):
                raise RuntimeError(f"benchmark replay mismatch for seed {seed}")
            durations.append(duration)
        rows.append({
            "seed": seed,
            "intents": len(workload),
            "events": len(reference.events),
            "trades": reference.trade_count,
            "event_hash": reference.event_hash,
            "elapsed_ms": [round(ns / 1e6, 3) for ns in durations],
            "median_intents_per_second": round(len(workload) * 1e9 / statistics.median(durations), 1),
        })
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        "steps": steps,
        "timed_repeats": repeats,
        "rows": rows,
    }
