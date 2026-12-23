"""The restart scenario (PC.4c): shared by tests/golden/test_restart.py and by
the child process of the one test that really kills a process
(tests/golden/restart_child.py).

Two instruments, XAUUSD then EURUSD at each instant (the stated processing
order), eleven instants, zero costs and zero spread, a target decided at a
bar's close and filled at its symbol's next bar's open. Bars are written
(open, high, low, close); a single price means all four. Stream position:
gold at instant t is bar 2t, EURUSD at instant t is bar 2t + 1.

Gold, quantity targets (lots passed through):
  t0  0.30 stop 1990        entry
  t1  0.50 stop 1990        increase (hedging: a second ticket)
  t2  0.60 stop 1995        stop move on every ticket (hedging: two), AND an
                            increase of 0.10 carrying the new stop
  t3  0.60 stop 2001        stop move rejected (2001 above the bid of 2000):
                            "stop_rejected", nothing ordered
  t4  0.15 stop 1995        partial close of 0.45 (hedging: ticket 1 whole,
                            ticket 3 part -- two orders)
  t5  -0.20 stop 2010       flip (hedging: two closes then an open, three
                            orders; netting: close then open, two)
  t6  bar (2000, 2012, 2000, 2005): the short fills at 2000 and is stopped at
      2010. The same target again: consumed, "stopped_out"
  t7  0.20 stop 2006 at a close of 2010
  t8  bar opens 2004, below the stop: the entry is rejected (decision B). The
      same target again: consumed, "entry_rejected"
  t9  0 (flat): clears the consumption, orders nothing

EURUSD, weight targets with stops (EquitySizer, 1% risk; a risk budget):
  t0  +1 stop 1.09000       entry, 1.00 lot (1000 / (0.01 x 100000))
  t1, t2                    held
  t3  +1 stop 1.09500       tightened: stops moved, lots kept, flagged
  t6  bar low 1.09400: stopped at 1.09500; overrun -500 (flagged)
  t7  the same target: consumed, "stopped_out"
  t8  -1 stop 1.10500       re-entry short, open at the end with its stop

Checked on 2026-12-23 against the uninterrupted loop of today's harness
(with a bar-keyed strategy in a scratch file): every case above happens,
under both modes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from harness import BacktestResult, merge_bars, run_backtest

from engine.core.instruments import InstrumentSpec
from engine.core.types import Bar, PositionMode, TargetPosition
from engine.costs.zero import ZeroCostModel
from engine.sizing.equity import EquitySizer, SizingConfig
from engine.sizing.fixed import FixedQuantitySizer
from engine.strategies.reference.scripted import ScriptedTargets

GOLD, EUR = "XAUUSD", "EURUSD"
ORDER = [GOLD, EUR]
SIZES = {GOLD: Decimal(100), EUR: Decimal(100000)}
SPECS = {
    GOLD: InstrumentSpec(
        contract_size=Decimal(100),
        point=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_max=Decimal(50),
    ),
    EUR: InstrumentSpec(
        contract_size=Decimal(100000),
        point=Decimal("0.00001"),
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_max=Decimal(50),
    ),
}
START = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
WIDTH = timedelta(minutes=15)
BALANCE = Decimal("100000.00")
TEST_IDENTITY = "c4" * 32  # open case 1: a fixed identity for test stores

GOLD_ROWS: list[Any] = [
    *["2000"] * 6,
    ("2000", "2012", "2000", "2005"),
    "2010",
    "2004",
    "2004",
    "2004",
]
EUR_ROWS: list[Any] = [
    *["1.10000"] * 6,
    ("1.10000", "1.10000", "1.09400", "1.09600"),
    *["1.09600"] * 4,
]

# instant -> (kind, size, stop); "q" a quantity, "w" a weight
GOLD_SCRIPT = {
    0: ("q", "0.30", "1990"),
    1: ("q", "0.50", "1990"),
    2: ("q", "0.60", "1995"),
    3: ("q", "0.60", "2001"),
    4: ("q", "0.15", "1995"),
    5: ("q", "-0.20", "2010"),
    6: ("q", "-0.20", "2010"),
    7: ("q", "0.20", "2006"),
    8: ("q", "0.20", "2006"),
    9: ("q", "0", None),
}
EUR_SCRIPT = {
    0: ("w", "1", "1.09000"),
    1: ("w", "1", "1.09000"),
    2: ("w", "1", "1.09000"),
    3: ("w", "1", "1.09500"),
    4: ("w", "1", "1.09500"),
    5: ("w", "1", "1.09500"),
    6: ("w", "1", "1.09500"),
    7: ("w", "1", "1.09500"),
    8: ("w", "-1", "1.10500"),
    9: ("w", "-1", "1.10500"),
}


def bar(symbol: str, k: int, row: Any) -> Bar:
    o, h, lo, c = (row,) * 4 if isinstance(row, str) else row
    return Bar(
        symbol=symbol,
        ts_open=START + k * WIDTH,
        ts_close=START + (k + 1) * WIDTH,
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(lo),
        close=Decimal(c),
        volume=Decimal(1),
        is_final=True,
        spread=Decimal(0),
    )


def target(symbol: str, kind: str, size: str, stop: str | None) -> TargetPosition:
    return TargetPosition(
        symbol=symbol,
        quantity=Decimal(size) if kind == "q" else None,
        weight=Decimal(size) if kind == "w" else None,
        stop_price=Decimal(stop) if stop else None,
        take_profit=None,
        reason="scripted",
        confidence=None,
    )


def bars() -> list[Bar]:
    return merge_bars(
        {
            GOLD: [bar(GOLD, k, row) for k, row in enumerate(GOLD_ROWS)],
            EUR: [bar(EUR, k, row) for k, row in enumerate(EUR_ROWS)],
        },
        ORDER,
    )


def script(
    gold: Mapping[int, tuple] = GOLD_SCRIPT, eur: Mapping[int, tuple] = EUR_SCRIPT
) -> dict[tuple[str, datetime], list[TargetPosition]]:
    keyed: dict[tuple[str, datetime], list[TargetPosition]] = {}
    for symbol, entries in ((GOLD, gold), (EUR, eur)):
        for k, entry in entries.items():
            keyed[(symbol, START + (k + 1) * WIDTH)] = [target(symbol, *entry)]
    return keyed


def strategy() -> ScriptedTargets:
    return ScriptedTargets(script())


class ScenarioSizer:
    """Quantities passed through (gold); weights to EquitySizer at 1% risk
    (EURUSD), so the run has risk budgets and an overrun. Its notes are the
    EquitySizer's."""

    def __init__(self) -> None:
        self._equity = EquitySizer(SizingConfig(risk_fraction=Decimal("0.01")))
        self.notes = self._equity.notes

    def size(self, target, portfolio, features, context) -> Decimal:
        if target.quantity is not None:
            return FixedQuantitySizer().size(target, portfolio, features, context)
        return self._equity.size(target, portfolio, features, context)


class StorePaths:
    """A fresh store folder for every run of a test: a new run refuses an
    existing store."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._count = 0

    def __call__(self) -> Path:
        self._count += 1
        folder = self._root / f"run-{self._count}"
        folder.mkdir(parents=True)
        return folder / "state.jsonl"


def run(
    mode: PositionMode,
    store_path: Path,
    *,
    the_bars: list[Bar] | None = None,
    the_strategy: Any = None,
    sizer: Any = None,
    **kwargs: Any,
) -> BacktestResult:
    """The scenario (or another fixture's bars and strategy) through the
    harness with a FILE store."""
    return run_backtest(
        the_bars if the_bars is not None else bars(),
        the_strategy if the_strategy is not None else strategy(),
        position_mode=mode,
        contract_sizes=SIZES,
        instruments=SPECS,
        starting_balance=BALANCE,
        cost_model=ZeroCostModel(contract_sizes=SIZES),
        sizer=sizer if sizer is not None else ScenarioSizer(),
        store="file",
        store_path=store_path,
        **kwargs,
    )


def comparable(result: BacktestResult) -> dict[str, Any]:
    """Everything an uninterrupted run and a restarted one must agree on:
    fills, orders, notes, stop-outs, rejections, equity and the engine's final
    state. Not the points reached, the restarts or the records."""
    return {
        "fills": result.fills,
        "orders": result.orders,
        "unfilled": result.unfilled_orders,
        "notes": result.sizing_notes,
        "stop_outs": result.stop_outs,
        "rejections": result.rejections,
        "final_positions": result.final_positions,
        "total_pnl": result.total_pnl,
        "final_equity": result.final_equity,
        "realised": result.realised_pnl,
        "unrealised": result.unrealised_pnl,
        "financing": result.financing_accrued,
        "by_symbol": dict(result.pnl_by_symbol),
        "engine_state": result.engine_state,
    }


def comparable_text(result: BacktestResult) -> str:
    """`comparable` as text, for comparing across processes. repr keeps every
    Decimal's exact form."""
    return json.dumps({key: repr(value) for key, value in comparable(result).items()}, indent=1)
