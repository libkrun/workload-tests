# SPDX-License-Identifier: Apache-2.0
"""Summaries of independent process runs and paired, interleaved comparisons."""
import math
import random
import statistics


def percentile(values, fraction):
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(values):
    if not values or not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError("Performance samples must be finite and positive")
    median = statistics.median(values)
    return {"samples": len(values), "median": median, "minimum": min(values),
            "maximum": max(values), "mad": statistics.median(abs(v - median) for v in values),
            "cv_percent": 100 * statistics.stdev(values) / statistics.mean(values) if len(values) > 1 else 0}


def compare(baseline, candidate, higher_is_better=True):
    if len(baseline) != len(candidate) or len(baseline) < 3:
        raise ValueError("Comparisons require at least three complete paired runs")
    base = summarize(baseline)
    current = summarize(candidate)
    ratios = [c / b for b, c in zip(baseline, candidate)]
    rng = random.Random(74736904)
    boot = [statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(10000)]
    interval = [100 * (percentile(boot, q) - 1) for q in (0.025, 0.975)]
    noise = max(5, 300 * base["mad"] / base["median"])
    regression = interval[1] < -noise if higher_is_better else interval[0] > noise
    return {"baseline": base, "candidate": current,
            "median_change_percent": 100 * (current["median"] / base["median"] - 1),
            "paired_median_change_percent": 100 * (statistics.median(ratios) - 1),
            "paired_bootstrap_95_percent": interval,
            "noise_threshold_percent": noise, "regression_candidate": regression,
            "higher_is_better": higher_is_better}
