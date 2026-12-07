"""
Search over item states, pairs and triples for the contract cells with the best expected log growth (pure, numpy), and its chance test.

Per entry and cell, g = log(1 + 0.05 * net return): the log growth of risking 5% of capital on the premium. For a state (a yes/no per entry) and a cell:
effect = mean g over entries where the state is true - mean g over the other entries, both over entries where the cell exists. A cell result counts only
when the state holds at least MINIMUM_ENTRIES entries with the cell and the others too.

Plateau rule: a (state, cell) counts only when the effect and the mean g of the state are positive and the neighbouring cells (next delta, next expiry,
next hold, same type) are positive as well, with a median of at least half the effect. Everything else scores NaN, so a lone spike never wins.

Pipeline (one run): singles; screen to the best SCREEN_SHARE of states; pairs from different items that overlap less than MAXIMUM_OVERLAP; triples from the
best TRIPLE_BASE_PAIRS pairs plus one screened state. The chance test shifts every state series by the same random number of days (circular, per coin),
reruns the WHOLE pipeline and keeps the best score per stage, so the screens and the plateau rule are inside the test.
"""

import warnings
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

import numpy as np

GRID = (2, 6, 6, 5)
"""Cell axes: option type, delta, expiry, hold."""
CELLS = int(np.prod(GRID))
RISK_SHARE = 0.05
MINIMUM_ENTRIES = 30
SCREEN_SHARE = 0.4
MAXIMUM_OVERLAP = 0.7
TRIPLE_BASE_PAIRS = 100
PLATEAU_MEDIAN_SHARE = 0.5
MINIMUM_NEIGHBOURS = 3
STAGES = ("single", "pair", "triple")


def growth_matrix(net_returns: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """(g with 0 where missing, 1 where present) for net returns of shape (entries, ...cells), flattened to (entries, cells)."""
    flat = net_returns.reshape(len(net_returns), -1)
    present = ~np.isnan(flat)
    growth = np.where(present, np.log1p(RISK_SHARE * np.where(present, flat, 0.0)), 0.0)
    return growth, present.astype(float)


@dataclass
class Rule:
    """One state combination and its best plateau cell."""

    stage: str
    states: Tuple[int, ...]
    cell: int
    effect: float
    mean_growth: float
    entries: int


@dataclass
class PipelineResult:
    """Best score per stage, and (when collected) the best rules."""

    maxima: Dict[str, float]
    rules: List[Rule] = field(default_factory=list)
    pair_count: int = 0
    triple_count: int = 0


def effect_statistics(selection: np.ndarray, growth: np.ndarray, present: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    For each column of ``selection`` (entries x k, 0/1): (entries with the cell, mean g in the state, effect against the others), each k x cells.
    NaN where the state or the others have fewer than MINIMUM_ENTRIES entries with the cell.
    """
    inside_count = selection.T @ present
    inside_sum = selection.T @ growth
    outside_count = present.sum(axis=0)[None, :] - inside_count
    outside_sum = growth.sum(axis=0)[None, :] - inside_sum
    enough = (inside_count >= MINIMUM_ENTRIES) & (outside_count >= MINIMUM_ENTRIES)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean_inside = np.where(enough, inside_sum / np.maximum(inside_count, 1), np.nan)
        mean_outside = np.where(enough, outside_sum / np.maximum(outside_count, 1), np.nan)
    return inside_count, mean_inside, mean_inside - mean_outside


def plateau_scores(effect: np.ndarray, mean_inside: np.ndarray) -> np.ndarray:
    """Effect where the plateau rule holds, NaN elsewhere (arrays k x cells)."""
    count = effect.shape[0]
    grid = effect.reshape((count,) + GRID)
    padded = np.pad(grid, ((0, 0), (0, 0), (1, 1), (1, 1), (1, 1)), constant_values=np.nan)
    neighbours = []
    for axis in (2, 3, 4):
        for step in (-1, 1):
            offsets = [1, 1, 1]
            offsets[axis - 2] += step
            neighbours.append(padded[:, :, offsets[0]:offsets[0] + GRID[1], offsets[1]:offsets[1] + GRID[2], offsets[2]:offsets[2] + GRID[3]])
    stack = np.stack(neighbours)
    valid_neighbours = (~np.isnan(stack)).sum(axis=0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        lowest = np.nanmin(stack, axis=0)
        median = np.nanmedian(stack, axis=0)
    holds = ((grid > 0) & (valid_neighbours >= MINIMUM_NEIGHBOURS) & (lowest > 0) & (median >= PLATEAU_MEDIAN_SHARE * grid)
             & (mean_inside.reshape((count,) + GRID) > 0))
    return np.where(holds, grid, np.nan).reshape(count, CELLS)


def best_per_row(scores: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """(best score per row with -inf where none, its cell)."""
    filled = np.where(np.isnan(scores), -np.inf, scores)
    cell = filled.argmax(axis=1)
    return filled[np.arange(len(filled)), cell], cell


def overlap_matrix(selection: np.ndarray) -> np.ndarray:
    """Jaccard overlap of the columns of a 0/1 matrix."""
    inter = selection.T @ selection
    size = np.diag(inter)
    return inter / np.maximum(size[:, None] + size[None, :] - inter, 1.0)


def evaluate(selection: np.ndarray, growth: np.ndarray, present: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(best plateau score, its cell, best raw effect, entries at the best cell, mean g there) per column."""
    inside_count, mean_inside, effect = effect_statistics(selection, growth, present)
    score, cell = best_per_row(plateau_scores(effect, mean_inside))
    raw = np.where(np.isnan(effect), -np.inf, effect).max(axis=1)
    rows = np.arange(len(cell))
    return score, cell, raw, inside_count[rows, cell], mean_inside[rows, cell]


def run_pipeline(states: np.ndarray, item_of_state: np.ndarray, growth: np.ndarray, present: np.ndarray, collect: bool = False, keep: int = 30) -> PipelineResult:
    """One pass over singles, pairs and triples; see the module description."""
    selection = states.astype(float)
    single_score, single_cell, single_raw, single_entries, single_mean = evaluate(selection, growth, present)
    maxima = {"single": max(float(single_score.max()), 0.0) if len(single_score) else 0.0, "pair": 0.0, "triple": 0.0}
    rules: List[Rule] = []

    def keep_best(stage, combos, score, cell, entries, mean):
        order = np.argsort(-score)[:keep]
        for position in order:
            if score[position] > 0:
                rules.append(Rule(stage, tuple(int(value) for value in combos[position]), int(cell[position]), float(score[position]),
                                  float(mean[position]), int(entries[position])))

    if collect:
        keep_best("single", [(index,) for index in range(len(single_score))], single_score, single_cell, single_entries, single_mean)
    ranked = np.argsort(-single_raw)
    screened = ranked[:max(2, int(np.ceil(SCREEN_SHARE * len(ranked))))]
    screened = screened[np.isfinite(single_raw[screened])]
    if len(screened) < 2:
        return PipelineResult(maxima, rules)
    overlap = overlap_matrix(selection[:, screened])
    pairs = [(screened[i], screened[j]) for i in range(len(screened)) for j in range(i + 1, len(screened))
             if item_of_state[screened[i]] != item_of_state[screened[j]] and overlap[i, j] < MAXIMUM_OVERLAP]
    pair_count = len(pairs)
    if not pairs:
        return PipelineResult(maxima, rules)
    pair_selection = np.stack([selection[:, a] * selection[:, b] for a, b in pairs], axis=1)
    pair_score, pair_cell, pair_raw, pair_entries, pair_mean = evaluate(pair_selection, growth, present)
    maxima["pair"] = max(float(pair_score.max()), 0.0)
    if collect:
        keep_best("pair", pairs, pair_score, pair_cell, pair_entries, pair_mean)
    base = np.argsort(-pair_raw)[:TRIPLE_BASE_PAIRS]
    distinct = set()
    for index in base:
        if not np.isfinite(pair_raw[index]):
            continue
        a, b = pairs[index]
        for c in screened:
            if item_of_state[c] not in (item_of_state[a], item_of_state[b]):
                distinct.add(tuple(sorted((int(a), int(b), int(c)))))        # one entry per set of three, whatever the order
    triples = sorted(distinct)
    if triples:
        triple_selection = np.stack([selection[:, a] * selection[:, b] * selection[:, c] for a, b, c in triples], axis=1)
        triple_score, triple_cell, _, triple_entries, triple_mean = evaluate(triple_selection, growth, present)
        maxima["triple"] = max(float(triple_score.max()), 0.0)
        if collect:
            keep_best("triple", triples, triple_score, triple_cell, triple_entries, triple_mean)
    return PipelineResult(maxima, rules, pair_count, len(triples))


def shift_states(states: np.ndarray, coin_codes: np.ndarray, shift_days: int) -> np.ndarray:
    """Circularly shift every state series by ``shift_days`` rows within each coin (rows must be in day order per coin)."""
    shifted = np.empty_like(states)
    for code in np.unique(coin_codes):
        rows = np.where(coin_codes == code)[0]
        shifted[rows] = np.roll(states[rows], shift_days, axis=0)
    return shifted


def chance_test(states: np.ndarray, item_of_state: np.ndarray, growth: np.ndarray, present: np.ndarray, coin_codes: np.ndarray, runs: int,
                minimum_shift: int, seed: int = 1) -> Dict[str, np.ndarray]:
    """Best score per stage in ``runs`` reruns of the whole pipeline on shifted states, plus "any" (the best of the three)."""
    generator = np.random.default_rng(seed)
    days = int((coin_codes == coin_codes[0]).sum())
    if days <= 2 * minimum_shift:
        raise ValueError("not enough days for the minimum shift")
    results = {stage: np.zeros(runs) for stage in STAGES}
    for run in range(runs):
        shifted = shift_states(states, coin_codes, int(generator.integers(minimum_shift, days - minimum_shift)))
        maxima = run_pipeline(shifted, item_of_state, growth, present).maxima
        for stage in STAGES:
            results[stage][run] = maxima[stage]
    results["any"] = np.max(np.stack([results[stage] for stage in STAGES]), axis=0)
    return results


def day_block_interval(inside: np.ndarray, growth: np.ndarray, present: np.ndarray, cell: int, day_index: np.ndarray, draws: int = 1000,
                       seed: int = 1) -> Tuple[float, float, float]:
    """
    (effect, low, high) of one state at one cell, with a 95% interval from resampling whole days (both coins of a day stay together).
    NaN interval when the days are too few.
    """
    inside = inside.astype(bool)
    valid = present[:, cell] > 0
    values = growth[:, cell]

    def effect_of(rows: np.ndarray) -> float:
        chosen = rows & valid
        return float(values[chosen & inside].mean() - values[chosen & ~inside].mean()) if (chosen & inside).any() and (chosen & ~inside).any() else np.nan

    estimate = effect_of(np.ones(len(inside), dtype=bool))
    days = np.unique(day_index)
    generator = np.random.default_rng(seed)
    members = {day: np.where(day_index == day)[0] for day in days}
    results = []
    for _ in range(draws):
        weights = np.zeros(len(inside))
        for day in generator.choice(days, len(days)):
            weights[members[day]] += 1
        rows = weights > 0
        chosen = rows & valid
        inside_rows, outside_rows = chosen & inside, chosen & ~inside
        if inside_rows.any() and outside_rows.any():
            results.append(np.average(values[inside_rows], weights=weights[inside_rows]) - np.average(values[outside_rows], weights=weights[outside_rows]))
    if len(results) < draws // 2:
        return estimate, np.nan, np.nan
    low, high = np.percentile(results, [2.5, 97.5])
    return estimate, float(low), float(high)
