r"""
Discovery study for the fade strategy (train period only): what do price and legs do after a sharp 15 to 20% move?

Usage (from repo root; run scripts.backfill_price_history first):
    .venv\Scripts\python -m scripts.study_fade_events

Descriptive and exploratory: ranges found here are frozen before any test. The test period (2024 onward) is not read.
"""

import logging
import sys
from typing import Dict, List, Optional, Sequence

import numpy as np

from coding.core.analytics.research.indicators import RELATIVE_STRENGTH_PERIODS
from coding.core.analytics.research.swing_events import FALL, RISE
from coding.core.analytics.validation.edge_evaluation import cluster_bootstrap
from coding.core.logging.logging_setup import init_logging
from coding.service.research.fade_event_study_service import HORIZONS_HOURS, TAIL_SIZES, build_events, load_candles, reversal_threshold, train_tail_benchmark

logger = logging.getLogger(__name__)

FRACTIONS = (0.10, 0.15, 0.20)
CONFIRM_HOURS = (12, 24, 48)
DEFAULT_FRACTION = 0.15
DEFAULT_CONFIRM = 24
DRAWS = 1000


def percent(log_return: float) -> str:
    """A log return as a signed percentage text."""
    return f"{100 * (np.exp(log_return) - 1):+.1f}%"


def excess(event: Dict, horizon: int, returns_key: str = "returns") -> Optional[float]:
    """The event's fade return minus the average fade return of every hour (None when the horizon is not covered)."""
    value = event[returns_key][horizon] if event[returns_key] else None
    benchmark = event["baseline"][horizon]
    return None if value is None or benchmark is None else value - benchmark


def summary_cell(events: Sequence[Dict], horizon: int, returns_key: str = "returns") -> str:
    """Mean excess fade return with its 95% cluster interval, and a star when the interval excludes zero."""
    pairs = [(excess(event, horizon, returns_key), event["cluster"]) for event in events]
    pairs = [(value, cluster) for value, cluster in pairs if value is not None]
    if len({cluster for _, cluster in pairs}) < 4:
        return f"n={len(pairs)} (too few)"
    interval = cluster_bootstrap([value for value, _ in pairs], [cluster for _, cluster in pairs], lambda values: float(np.mean(values)), draws=DRAWS)
    star = "*" if interval.excludes_zero else " "
    return f"{percent(interval.estimate):>7} [{percent(interval.low)},{percent(interval.high)}]{star} n={len(pairs)}"


def quantiles(values: Sequence[float]) -> str:
    """10, 25, 50, 75 and 90th percentiles as text."""
    if len(values) < 5:
        return f"n={len(values)} (too few)"
    return " / ".join(f"{np.percentile(values, level):.2f}" for level in (10, 25, 50, 75, 90)) + f"  (n={len(values)})"


def tail_cell(events: Sequence[Dict]) -> str:
    """Share of events whose next 4 weeks reversed by 10% and by 15% against the move, next to the share over all hours (the benchmark)."""
    usable = [event for event in events if event["reversal"] is not None and event["baseline_tail"] is not None]
    if len(usable) < 5:
        return f"n={len(usable)} (too few)"
    parts = []
    for size in TAIL_SIZES:
        threshold = reversal_threshold(size)
        share = np.mean([event["reversal"] >= threshold for event in usable])
        benchmark = np.mean([event["baseline_tail"][size] for event in usable])
        parts.append(f">={size:.0%}: {share:.0%} (all hours {benchmark:.0%})")
    return " ; ".join(parts) + f"  n={len(usable)}"


def compare_states(log, title: str, events: Sequence[Dict], state_of) -> None:
    """Print the fade return and tail shares for events in a state and for the others of the same sample."""
    log(f"  {title}")
    for label, wanted in (("yes", True), ("no", False)):
        group = [event for event in events if state_of(event) is wanted]
        log(f"    {label}: " + " | ".join(summary_cell(group, horizon) for horizon in HORIZONS_HOURS[:3]))
        log(f"        tail: {tail_cell(group)}")


def main() -> int:
    """Print the discovery tables."""
    init_logging(task_name="study_fade_events", log_to_file=False)
    candles = {currency: load_candles(currency) for currency in ("BTC", "ETH")}
    takers = {currency: load_candles(currency, "binance") for currency in candles}
    benchmarks = {(currency, direction): train_tail_benchmark(candles[currency], direction) for currency in candles for direction in (RISE, FALL)}
    store: Dict = {}
    for currency in candles:
        for direction in (RISE, FALL):
            for fraction in FRACTIONS:
                for confirm in CONFIRM_HOURS:
                    store[(currency, direction, fraction, confirm)] = build_events(candles[currency], direction, fraction, confirm, taker=takers[currency], tail_benchmark=benchmarks[(currency, direction)])
    def log(text: str = "") -> None:
        logger.info("%s", text)

    log("TRAIN period: events confirmed before 2024-01-01. Fade return = trading against the move, in excess of the average fade return of every hour.")
    log("Interval: 95% cluster bootstrap (events in the same week, both coins, are one cluster). * = interval excludes zero. Horizons: 1, 2, 4, 8 weeks.")
    log()
    log("A. How many separate episodes (train)")
    for fraction in FRACTIONS:
        counts = {f"{currency} {'rise' if direction == RISE else 'fall'}": len(store[(currency, direction, fraction, DEFAULT_CONFIRM)])
                  for currency in candles for direction in (RISE, FALL)}
        log(f"  move >= {fraction:.0%} in 72 h, confirmation {DEFAULT_CONFIRM} h: {counts}")
    log()
    log("B. Does price reverse? Excess fade return by size, confirmation time and direction (pooled over BTC and ETH)")
    for direction, name in ((None, "both directions"), (RISE, "after a rise"), (FALL, "after a fall")):
        log(f"  {name}")
        for fraction in FRACTIONS:
            for confirm in CONFIRM_HOURS:
                events = [e for (_, item_direction, item_fraction, item_confirm), items in store.items()
                          if item_fraction == fraction and item_confirm == confirm and (direction is None or item_direction == direction) for e in items]
                cells = " | ".join(summary_cell(events, horizon) for horizon in HORIZONS_HOURS)
                log(f"    >={fraction:.0%} K={confirm:>2}h: {cells}")
    log()
    log(f"C. Regime at confirmation (move >= {DEFAULT_FRACTION:.0%}, K={DEFAULT_CONFIRM} h): is the price above its 200-day average?")
    base = [event for (_, _, item_fraction, item_confirm), items in store.items()
            if item_fraction == DEFAULT_FRACTION and item_confirm == DEFAULT_CONFIRM for event in items]
    for direction, name in ((RISE, "rise"), (FALL, "fall")):
        for flag, label in ((True, "price above its 200-day average"), (False, "price below its 200-day average")):
            events = [event for event in base if event["direction"] == direction and event["price_above_average"] is flag]
            log(f"  {name}, {label}: " + " | ".join(summary_cell(events, horizon) for horizon in HORIZONS_HOURS))
    log()
    log(f"D. Legs and retrace (move >= {DEFAULT_FRACTION:.0%}, K={DEFAULT_CONFIRM} h, window 14 days after the extreme)")
    with_path = [event for event in base if event["retrace"] is not None]
    log(f"  events with a full 14-day window: {len(with_path)}")
    log("  deepest pullback as a share of the impulse, percentiles 10/25/50/75/90: " + quantiles([event["retrace"].max_depth for event in with_path]))
    second = [event for event in with_path if event["retrace"].second_leg_hours is not None]
    log(f"  second leg (a new extreme within 14 days): {len(second)} of {len(with_path)} = {100 * len(second) / max(len(with_path), 1):.0f}%")
    log("  hours to the second leg, percentiles: " + quantiles([event["retrace"].second_leg_hours for event in second]))
    log("  pullback depth BEFORE the second leg, percentiles: " + quantiles([event["retrace"].depth_before_second_leg for event in second]))
    confirmed = [event for event in second if event["second_returns"] is not None]
    log("  entering at the confirmation of the FIRST extreme (all events):      " + " | ".join(summary_cell(with_path, horizon) for horizon in HORIZONS_HOURS))
    log("  HINDSIGHT WARNING: the rows below hold only events that LATER made a second leg, and the pullback groups use tertile edges of the whole train sample.")
    log("  A star there is NOT a tradable rule: live you cannot know that a second leg will come. Use them to read the shape, never to freeze a range.")
    log(f"  entering at the confirmation of the SECOND extreme ({len(confirmed)} events): " + " | ".join(summary_cell(confirmed, horizon, "second_returns") for horizon in HORIZONS_HOURS))
    if len(confirmed) >= 9:
        depths = np.array([event["retrace"].depth_before_second_leg for event in confirmed])
        edges = np.percentile(depths, [33.3, 66.7])
        for label, mask in (("shallow", depths <= edges[0]), ("middle", (depths > edges[0]) & (depths <= edges[1])), ("deep", depths > edges[1])):
            group = [event for event, keep in zip(confirmed, mask) if keep]
            if not group:
                log(f"    second-leg entry, {label} pullback: no events")
                continue
            lowest = min(event["retrace"].depth_before_second_leg for event in group)
            highest = max(event["retrace"].depth_before_second_leg for event in group)
            log(f"    second-leg entry, {label} pullback ({lowest:.2f} to {highest:.2f}): " + " | ".join(summary_cell(group, horizon, "second_returns") for horizon in HORIZONS_HOURS))
    log()
    log(f"E. Pause: hours the close stays within a band of its confirmation close, and how it leaves (move >= {DEFAULT_FRACTION:.0%}, K={DEFAULT_CONFIRM} h)")
    for band in (0.03, 0.05, 0.08):
        rows = [event["pauses"][band] for event in base if event["pauses"][band] is not None]
        hours = [row[0] for row in rows if row[1] != 0]
        reversed_share = sum(1 for row in rows if row[1] == -1) / max(len(rows), 1)
        continued_share = sum(1 for row in rows if row[1] == 1) / max(len(rows), 1)
        never = sum(1 for row in rows if row[1] == 0) / max(len(rows), 1)
        log(f"  band +-{band:.0%}: left toward the fade {reversed_share:.0%}, continued with the move {continued_share:.0%}, stayed 14 days {never:.0%} "
            f"(n={len(rows)}); hours until it left, percentiles: {quantiles(hours)}")
    log()
    log(f"F. Tail: how often does price reverse by 10 or 15% within 4 weeks of confirmation? (move >= {DEFAULT_FRACTION:.0%}, K={DEFAULT_CONFIRM} h)")
    for direction, name in ((None, "all"), (RISE, "after a rise"), (FALL, "after a fall")):
        group = [event for event in base if direction is None or event["direction"] == direction]
        log(f"  {name}: {tail_cell(group)}")
    log()
    log("G. RSI (simple average, daily steps) stretched in the direction of the move at confirmation: >=70 after a rise, <=30 after a fall")
    for period in RELATIVE_STRENGTH_PERIODS:
        compare_states(log, f"RSI {period} days stretched?", [event for event in base if event["relative_strength_stretched"][period] is not None],
                       lambda event, period=period: event["relative_strength_stretched"][period])
    log()
    log("H. Taker pressure in the direction of the move (share of volume bought by takers for a rise, sold for a fall), Binance, from 2019-09")
    with_pressure = [event for event in base if event["pressure"] is not None]
    log(f"  events with taker data: {len(with_pressure)} of {len(base)}")
    compare_states(log, "pressure FADING (last 24 h share below the share of the 72 h before)?", with_pressure,
                   lambda event: event["pressure"]["recent"] < event["pressure"]["prior"])
    compare_states(log, "pressure OVER (last 24 h taker share on the move's side below 50%)?", with_pressure, lambda event: event["pressure"]["recent"] < 0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
