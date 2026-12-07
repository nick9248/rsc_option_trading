"""The search finds a planted signal, rejects a lone spike, and finds nothing in noise that survives the chance test."""

import numpy as np
import pytest

from coding.core.analytics.research.combination_search import (
    CELLS, GRID, MINIMUM_ENTRIES, chance_test, day_block_interval, effect_statistics, growth_matrix, plateau_scores, run_pipeline, shift_states)


def make_world(entries=200, states=16, seed=0, planted=None, spike_only=False):
    generator = np.random.default_rng(seed)
    coin_codes = np.repeat([0, 1], entries // 2)
    state_matrix = generator.random((entries, states)) < 0.35
    returns = generator.normal(-0.2, 0.6, (entries,) + GRID).clip(-1.0, 4.0)
    if planted is not None:
        inside = state_matrix[:, planted]
        if spike_only:
            returns[inside, 0, 2, 2, 2] += 3.0
        else:
            returns[inside, 0, 1:4, 1:4, 1:4] += 1.5
    item_of_state = np.arange(states)
    growth, present = growth_matrix(returns)
    return state_matrix, item_of_state, growth, present, coin_codes


def test_effect_is_the_difference_in_mean_growth_hand_checked():
    growth = np.array([[0.1], [0.3], [0.0], [0.0]] * 20)
    present = np.ones_like(growth)
    selection = np.array([[1.0], [1.0], [0.0], [0.0]] * 20)
    count, mean_inside, effect = effect_statistics(selection, growth, present)
    assert count[0, 0] == 40 and mean_inside[0, 0] == pytest.approx(0.2) and effect[0, 0] == pytest.approx(0.2)
    few = np.zeros_like(selection)
    few[:MINIMUM_ENTRIES - 1, 0] = 1.0
    assert np.isnan(effect_statistics(few, growth, present)[2][0, 0])             # too few entries: no result, not zero


def test_a_lone_spike_does_not_pass_the_plateau_rule_but_a_broad_region_does():
    effect = np.full((1, CELLS), -0.1).reshape((1,) + GRID)
    effect[0, 0, 2, 2, 2] = 0.5
    mean_inside = np.full((1, CELLS), 0.1)
    assert np.isnan(plateau_scores(effect.reshape(1, CELLS), mean_inside)).all()
    effect[0, 0, 1:4, 1:4, 1:4] = 0.3
    scores = plateau_scores(effect.reshape(1, CELLS), mean_inside).reshape((1,) + GRID)
    assert scores[0, 0, 2, 2, 2] == pytest.approx(0.3) and np.isnan(scores[0, 1]).all()


def test_a_planted_state_is_the_best_rule_and_lifts_pairs_that_contain_it():
    states, items, growth, present, coins = make_world(entries=400, planted=3, seed=2)
    result = run_pipeline(states, items, growth, present, collect=True)
    best = max(result.rules, key=lambda rule: rule.effect)
    assert best.stage == "single" and best.states == (3,) and best.effect > 0.05
    assert result.maxima["pair"] > 0 and any(3 in rule.states for rule in result.rules if rule.stage == "pair")


def test_the_chance_test_places_a_planted_signal_above_and_pure_noise_inside_the_null():
    states, items, growth, present, coins = make_world(entries=400, planted=3, seed=2)
    null = chance_test(states, items, growth, present, coins, runs=60, minimum_shift=20)
    real = run_pipeline(states, items, growth, present).maxima["single"]
    assert real > np.percentile(null["single"], 95)
    noise_states, items, noise_growth, noise_present, coins = make_world(entries=400, seed=7)
    real_noise = run_pipeline(noise_states, items, noise_growth, noise_present).maxima["any" if False else "single"]
    null_noise = chance_test(noise_states, items, noise_growth, noise_present, coins, runs=60, minimum_shift=20)
    assert real_noise <= np.percentile(null_noise["single"], 99) + 1e-9


def test_shifting_keeps_each_coin_in_its_own_block_and_the_pattern_inside_a_state():
    states = np.arange(12).reshape(12, 1) % 5 == 0
    coins = np.array([0] * 6 + [1] * 6)
    shifted = shift_states(states, coins, 2)
    assert shifted[:6].sum() == states[:6].sum() and shifted[6:].sum() == states[6:].sum()
    assert (shifted[2:6, 0] == states[0:4, 0]).all()


def test_day_block_interval_excludes_zero_for_a_real_difference_and_includes_it_for_none():
    generator = np.random.default_rng(3)
    days = np.repeat(np.arange(100), 2)
    inside = generator.random(200) < 0.5
    growth = (generator.normal(0, 0.1, 200) + 0.3 * inside).reshape(-1, 1)
    present = np.ones_like(growth)
    effect, low, high = day_block_interval(inside, growth, present, 0, days, draws=300)
    assert low > 0 and effect == pytest.approx(0.3, abs=0.08)
    flat = generator.normal(0, 0.1, (200, 1))
    effect, low, high = day_block_interval(inside, flat, present, 0, days, draws=300)
    assert low < 0 < high


def test_triples_are_distinct_sets_whatever_the_order_of_their_states():
    states, items, growth, present, coins = make_world(entries=400, states=12, planted=3, seed=2)
    result = run_pipeline(states, items, growth, present, collect=True)
    triples = [rule.states for rule in result.rules if rule.stage == "triple"]
    assert all(list(rule) == sorted(rule) for rule in triples) and len(triples) == len(set(triples))
