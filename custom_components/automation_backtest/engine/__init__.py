"""ha-automation-backtest simulation engine.

Pure Python (only depends on jinja2), so it can be unit-tested without
Home Assistant installed.
"""

from .compare import compare
from .history import HistoryStore, StateSnapshot
from .multi import interactions
from .references import extract_entities, extract_thresholds
from .skips import apply_skips
from .simulator import BLOCKED, EXECUTED, UNCERTAIN, BacktestResult, GroupResult, backtest, backtest_group, wanted_event_types

__all__ = [
    "BLOCKED",
    "EXECUTED",
    "UNCERTAIN",
    "BacktestResult",
    "HistoryStore",
    "StateSnapshot",
    "apply_skips",
    "backtest",
    "backtest_group",
    "GroupResult",
    "compare",
    "extract_entities",
    "extract_thresholds",
    "interactions",
]
