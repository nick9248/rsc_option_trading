r"""
Build the cached tables of the short-history search (several minutes).

Usage (from repo root):
    .venv\Scripts\python -m scripts.build_short_history_tables

Output: output/research/short_history/tables.npz and states.csv.gz (git-ignored).
"""

import logging
import sys
from pathlib import Path

import numpy as np

from coding.core.logging.logging_setup import init_logging
from coding.service.research.short_history_tables import build_tables

logger = logging.getLogger(__name__)
OUTPUT_FOLDER = Path(__file__).parents[1] / "output" / "research" / "short_history"


def main() -> int:
    """Build and cache the outcome and state tables."""
    init_logging(task_name="build_short_history_tables", log_to_file=False)
    tables = build_tables()
    OUTPUT_FOLDER.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(OUTPUT_FOLDER / "tables.npz", returns=tables.returns, expiry_ms=tables.expiry_ms,
                        currency=tables.entries.currency.to_numpy(), entry_ms=tables.entries.entry_ms.to_numpy())
    tables.states.to_csv(OUTPUT_FOLDER / "states.csv.gz", index=False)
    logger.info("%d entries, %d states, %.1f%% of cell values present", len(tables.entries), tables.states.shape[1],
                100 * float(np.mean(~np.isnan(tables.returns))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
