r"""
Search over item states, pairs and triples on the short history (real quotes, March 2026 on): which combinations explain the net return of long options?

Usage (from repo root, after scripts.build_short_history_tables):
    .venv\Scripts\python -m scripts.search_short_history            # train period: search, chance test, frozen list
    .venv\Scripts\python -m scripts.search_short_history --held-out # judge the frozen list ONCE on the held-out period

Train: entries to 2026-07-31, with every outcome whose exit lies on or after 2026-08-15 removed (purged), so no training outcome uses held-out prices. Held-out:
entries from 2026-08-15. The held-out run refuses to run twice, and the frozen list cannot be rewritten after it.
"""

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from coding.core.analytics.research.combination_search import (
    GRID, chance_test, day_block_interval, growth_matrix, run_pipeline)
from coding.core.logging.logging_setup import init_logging
from coding.service.research.short_history_tables import DELTAS, EXPIRY_DAYS, HOLD_DAYS, purge_overlap

logger = logging.getLogger(__name__)
FOLDER = Path(__file__).parents[1] / "output" / "research" / "short_history"
TRAIN_END = datetime(2026, 8, 1, tzinfo=timezone.utc)
HELD_OUT_START = datetime(2026, 8, 15, tzinfo=timezone.utc)
CHANCE_RUNS = 1000
MINIMUM_SHIFT_DAYS = 14
DAY_MILLISECONDS = 86_400_000
GUARD = FOLDER / "held_out_done.txt"
FROZEN = FOLDER / "frozen_rules.json"


def describe_cell(cell: int) -> str:
    """Readable name of a cell index."""
    kind, delta, expiry, hold = np.unravel_index(cell, GRID)
    exit_text = "to expiry" if HOLD_DAYS[hold] is None else f"{HOLD_DAYS[hold]} d"
    return f"{'call' if kind == 0 else 'put'} delta {DELTAS[delta]:.2f}, expiry ~{EXPIRY_DAYS[expiry]} d, sell after {exit_text}"


def load():
    """Cached tables: (net returns, entries frame, states frame)."""
    data = np.load(FOLDER / "tables.npz", allow_pickle=True)
    entries = pd.DataFrame({"currency": data["currency"], "entry_ms": data["entry_ms"]})
    states = pd.read_csv(FOLDER / "states.csv.gz")
    return data["returns"], entries, states


def rule_name(rule_states: Sequence[int], names: Sequence[str]) -> str:
    """The states of a rule joined with ' AND '."""
    return " AND ".join(names[index].replace("|", " ") for index in rule_states)


def main(arguments: Optional[Sequence[str]] = None) -> int:
    """Run the train search, or the one-time held-out judgement."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--held-out", action="store_true")
    options = parser.parse_args(arguments)
    init_logging(task_name="search_short_history", log_to_file=False)
    returns, entries, state_frame = load()
    expiry_ms = np.load(FOLDER / "tables.npz", allow_pickle=True)["expiry_ms"]
    names = list(state_frame.columns)
    states = state_frame.to_numpy(dtype=bool)
    item_of_state = pd.factorize(pd.Series([name.split("|")[0] for name in names]))[0]
    moment = pd.to_datetime(entries.entry_ms, unit="ms", utc=True)
    day_index = (entries.entry_ms // DAY_MILLISECONDS).to_numpy()
    coin_codes = (entries.currency == "ETH").to_numpy().astype(int)

    def log(text: str = "") -> None:
        logger.info("%s", text)

    if options.held_out:
        return judge_held_out(returns, states, names, moment, day_index, coin_codes, log)
    train = (moment < TRAIN_END).to_numpy()
    purged = purge_overlap(returns[train], expiry_ms[train], entries.entry_ms.to_numpy()[train], int(HELD_OUT_START.timestamp() * 1000))
    log(f"Purged {int(np.isnan(purged).sum() - np.isnan(returns[train]).sum()):,} training outcomes whose exit reaches the held-out period.")
    returns = np.concatenate([purged, returns[~train]])[np.argsort(np.concatenate([np.where(train)[0], np.where(~train)[0]]))]
    growth, present = growth_matrix(returns[train])
    log(f"TRAIN: {train.sum()} entries ({int(train.sum() / 2)} days x 2 coins), {states.shape[1]} states, {growth.shape[1]} cells, "
        f"{100 * present.mean():.0f}% of cell values present. Held-out entries ({int((moment >= HELD_OUT_START).sum())}) are not read.")
    log("ENGINE CHECK (no signal): mean net return of buying and holding, by option type, delta and hold, all expiries (far-out-of-the-money should lose):")
    flat = returns[train].reshape((-1,) + GRID)
    for kind, name in ((0, "call"), (1, "put")):
        for delta_index, delta in enumerate(DELTAS):
            cells = [np.nanmean(flat[:, kind, delta_index, :, hold]) for hold in range(len(HOLD_DAYS))]
            log(f"  {name} delta {delta:.2f}: " + "  ".join(f"{'exp' if HOLD_DAYS[hold] is None else str(HOLD_DAYS[hold]) + 'd'} {value:+.0%}" for hold, value in enumerate(cells)))
    train_states = states[train]
    result = run_pipeline(train_states, item_of_state, growth, present, collect=True)
    tests = (train_states.shape[1] + result.pair_count + result.triple_count) * growth.shape[1]
    log(f"TESTS: {train_states.shape[1]} singles, {result.pair_count} pairs, {result.triple_count} triples = {tests:,} state-cell tests "
        f"(plus roughly 400 price cells looked at in the discovery study of 2026-12-02)")
    log(f"Chance test: {CHANCE_RUNS} reruns of the whole pipeline on states shifted by {MINIMUM_SHIFT_DAYS}+ days ...")
    null = chance_test(train_states, item_of_state, growth, present, coin_codes[train], CHANCE_RUNS, MINIMUM_SHIFT_DAYS)
    limit = {stage: float(np.percentile(null[stage], 95)) for stage in null}
    for stage in ("single", "pair", "triple"):
        log(f"  {stage}: best real score {result.maxima[stage]:+.4f}; chance 95th percentile {limit[stage]:+.4f}; chance maximum {null[stage].max():+.4f}")
    best_real = max(result.maxima.values())
    log(f"  overall: best real {best_real:+.4f} against chance 95th percentile {limit['any']:+.4f} -> "
        f"{'PASSES the chance test' if best_real > limit['any'] else 'does NOT pass the chance test'}")
    finalists: List[Dict] = []
    log("")
    log("TOP RULES by stage (score = effect in log-growth points; 'passes chance' = score above the chance 95th percentile of all stages):")
    day_train, coin_train = day_index[train], coin_codes[train]
    train_returns = returns[train].reshape(train.sum(), -1)
    half = day_train <= np.median(day_train)
    for stage in ("single", "pair", "triple"):
        rules = sorted([rule for rule in result.rules if rule.stage == stage], key=lambda rule: -rule.effect)[:8]
        log(f"  --- {stage}s")
        for rule in rules:
            inside = np.all(train_states[:, list(rule.states)], axis=1)
            effect, low, high = day_block_interval(inside, growth, present, rule.cell, day_train, draws=500)
            valid = present[:, rule.cell] > 0
            by_coin = [growth[inside & valid & (coin_train == code), rule.cell].mean() - growth[~inside & valid & (coin_train == code), rule.cell].mean() for code in (0, 1)]
            by_half = [growth[inside & valid & (half == flag), rule.cell].mean() - growth[~inside & valid & (half == flag), rule.cell].mean() for flag in (True, False)]
            mean_return = float(np.nanmean(train_returns[inside, rule.cell]))
            passes = rule.effect > limit["any"]
            checks = bool(low > 0 and all(value > 0 for value in by_coin + by_half))
            log(f"    {rule_name(rule.states, names)} | {describe_cell(rule.cell)} | effect {rule.effect:+.3f} [{low:+.3f},{high:+.3f}] mean net return {mean_return:+.0%} "
                f"entries {rule.entries} | BTC {by_coin[0]:+.3f} ETH {by_coin[1]:+.3f} | 1st half {by_half[0]:+.3f} 2nd half {by_half[1]:+.3f} | "
                f"chance:{'PASS' if passes else 'no'} bar:{'PASS' if checks else 'no'}")
            if passes and checks:
                finalists.append({"stage": stage, "states": [names[index] for index in rule.states], "cell": int(rule.cell), "train_effect": rule.effect})
    FOLDER.mkdir(parents=True, exist_ok=True)
    if GUARD.exists():
        raise SystemExit("the held-out period was already judged: the frozen list is not rewritten")
    FROZEN.write_text(json.dumps({"written": datetime.now(timezone.utc).isoformat(), "finalists": finalists}, indent=1), encoding="utf-8")
    log("")
    log(f"FROZEN FINAL LIST: {len(finalists)} rule(s) passed the chance test AND the protocol bar on train; written to {FROZEN}." +
        ("" if finalists else " NOTHING PASSED: no combination is named; the rows above are NOT significant."))
    return 0


def judge_held_out(returns, states, names, moment, day_index, coin_codes, log) -> int:
    """Judge the frozen list once on the held-out entries."""
    if GUARD.exists():
        raise SystemExit(f"held-out period already judged ({GUARD.read_text(encoding='utf-8').strip()}); it can be judged only once")
    frozen = json.loads(FROZEN.read_text(encoding="utf-8"))
    GUARD.write_text(f"judged {datetime.now(timezone.utc).isoformat()} on {FROZEN.name} written {frozen['written']}", encoding="utf-8")
    held = (moment >= HELD_OUT_START).to_numpy()
    growth, present = growth_matrix(returns[held])
    held_returns = returns[held].reshape(held.sum(), -1)
    log(f"HELD-OUT: {held.sum()} entries; {len(frozen['finalists'])} frozen rule(s).")
    if not frozen["finalists"]:
        log("Nothing was frozen on train, so there is nothing to judge.")
    for rule in frozen["finalists"]:
        inside = np.all(states[held][:, [names.index(name) for name in rule["states"]]], axis=1)
        effect, low, high = day_block_interval(inside, growth, present, rule["cell"], day_index[held], draws=1000)
        mean_return = float(np.nanmean(held_returns[inside, rule["cell"]])) if inside.any() else float("nan")
        log(f"  {' AND '.join(rule['states'])} | {describe_cell(rule['cell'])} | train effect {rule['train_effect']:+.3f}; held-out effect {effect:+.3f} "
            f"[{low:+.3f},{high:+.3f}], mean net return {mean_return:+.0%}, entries {int(inside.sum())} -> {'PASS' if low > 0 else 'FAIL'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
