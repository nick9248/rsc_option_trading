"""Purging training outcomes whose exit reaches the held-out period."""

import numpy as np

from coding.core.analytics.research.entry_outcomes import DAY_MILLISECONDS
from coding.service.research.short_history_tables import HOLD_DAYS, purge_overlap


def test_cells_whose_exit_reaches_the_boundary_are_removed_and_the_rest_kept():
    entry_ms = np.array([0, 10 * DAY_MILLISECONDS])
    expiry_ms = np.full((2, 2, 6, 6), 100.0 * DAY_MILLISECONDS)
    expiry_ms[0, :, :, 0] = 2 * DAY_MILLISECONDS                    # an early-expiring contract on the first entry
    returns = np.ones((2, 2, 6, 6, len(HOLD_DAYS)))
    boundary = 12 * DAY_MILLISECONDS
    purged = purge_overlap(returns, expiry_ms, entry_ms, boundary)
    one_day, fourteen_day, to_expiry = HOLD_DAYS.index(1), HOLD_DAYS.index(14), HOLD_DAYS.index(None)
    assert not np.isnan(purged[0, 0, 0, 1, one_day]) and np.isnan(purged[0, 0, 0, 1, fourteen_day])      # 0 + 14 d is past 12 d
    assert not np.isnan(purged[0, 0, 0, 0, fourteen_day])                       # expires after 2 d, before the boundary
    assert np.isnan(purged[0, 0, 0, 1, to_expiry]) and not np.isnan(purged[0, 0, 0, 0, to_expiry])
    assert purged[1, 0, 0, 0, one_day] == 1.0                                   # 10 d + 1 d is before 12 d
    assert np.isnan(purged[1, 0, 0, 0, HOLD_DAYS.index(3)])                    # 10 d + 3 d reaches 13 d
    assert not np.isnan(returns).any()                                         # the input is untouched
