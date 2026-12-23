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

from harness import (
    DEATH_POINTS,
    TEST_IDENTITY,  # noqa: F401 -- re-exported for the tests
    BacktestResult,
    Point,
    merge_bars,
    run_backtest,
)

from engine.core.instruments import InstrumentSpec
from engine.core.portfolio import Portfolio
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
# TEST_IDENTITY (from the harness): open case 1, a fixed identity for test stores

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


def bar(symbol: str, k: int, row: Any, spread: str = "0") -> Bar:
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
        spread=Decimal(spread),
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


def bars(gold_spread: str = "0", eur_spread: str = "0") -> list[Bar]:
    return merge_bars(
        {
            GOLD: [bar(GOLD, k, row, gold_spread) for k, row in enumerate(GOLD_ROWS)],
            EUR: [bar(EUR, k, row, eur_spread) for k, row in enumerate(EUR_ROWS)],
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


def two_per_bar() -> ScriptedTargets:
    """The scenario's targets, but BOTH returned on each gold bar, gold first:
    the EURUSD target is decided on gold's bar, from EURUSD's latest bar."""
    keyed: dict[tuple[str, datetime], list[TargetPosition]] = {}
    for k, gold in GOLD_SCRIPT.items():
        close = START + (k + 1) * WIDTH
        keyed[(GOLD, close)] = [target(GOLD, *gold), target(EUR, *EUR_SCRIPT[k])]
    return ScriptedTargets(keyed)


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


def run(  # noqa: PLR0913 -- one keyword per run setting a test varies
    mode: PositionMode,
    store_path: Path | None,
    *,
    the_bars: list[Bar] | None = None,
    the_strategy: Any = None,
    sizer: Any = None,
    cost_model: Any = None,
    store: str = "file",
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
        cost_model=cost_model if cost_model is not None else ZeroCostModel(contract_sizes=SIZES),
        sizer=sizer if sizer is not None else ScenarioSizer(),
        store=store,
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


# --- checks shared by the restart tests ------------------------------------------


def of(result: BacktestResult, kind: str) -> list[Any]:
    return [record for record in result.records if record.type == kind]


def intents(result: BacktestResult) -> list[Any]:
    return of(result, "intent")


def intent_at(result: BacktestResult, position: int, index: int = 0) -> Any:
    found = [
        r
        for r in intents(result)
        if r.data["bar"]["position"] == position and r.data["index"] == index
    ]
    assert len(found) == 1, f"intent records for bar {position}, target {index}: {found}"
    return found[0]


def consumed_by(effect: Mapping[str, Any]) -> str | None:
    if effect["op"] != "book.symbol" or effect["state"] is None:
        return None
    return (effect["state"]["consumed"] or {}).get("by")


def kill_points(result: BacktestResult) -> list[Point]:
    return [p for p in result.points if p.name in DEATH_POINTS and p.restart == 0]


def diff(got: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    return [key for key in expected if got.get(key) != expected[key]]


def report(failures: list[tuple]) -> str:
    shown = "\n".join(f"  {item}" for item in failures[:20])
    return f"{len(failures)} failing case(s), first {min(20, len(failures))}:\n{shown}"


def order_kinds(result: BacktestResult) -> dict[str, dict[str, Any]]:
    """client order id -> the order as its intent record saved it, plus the
    decision's processed bar."""
    out = {}
    for record in intents(result):
        for order in record.data["orders"]:
            out[order["client_order_id"]] = {**order, "decided": record.data["bar"]}
    return out


def problems_after_restart(result: BacktestResult) -> list[str]:
    """Checked after EVERY restart, not only at the end (operator, test 6):
    rule E -- every venue ticket's stop equals the engine's stop in force --
    as the harness captured both when each restart was resolved; and no
    consumed target ever re-entered, from the records."""
    problems = []
    for state in result.restart_states:
        for ticket, (symbol, stop) in state["venue"].items():
            if stop != state["engine"].get(symbol):
                problems.append(
                    f"restart {state['point']}: ticket {ticket} holds {stop}, "
                    f"the engine {state['engine'].get(symbol)}"
                )
    consumed: dict[str, set] = {}
    for record in result.records:
        if record.type == "intent":
            for order in record.data["orders"]:
                if order["kind"] != "open":
                    continue
                pair = (1 if order["side"] == "buy" else -1, order["stop_loss"])
                if pair in consumed.get(order["symbol"], set()):
                    problems.append(f"consumed target re-entered: {order['client_order_id']}")
        for effect in record.data.get("effects", []):
            if effect["op"] == "book.symbol":
                state = effect["state"]
                pairs = (state or {}).get("consumed") or {"pairs": []}
                consumed[effect["symbol"]] = {(d, s) for d, s in pairs["pairs"]}
    return problems


def problems_after_downtime(
    result: BacktestResult, bars: list[Bar], mode: PositionMode
) -> list[str]:
    """The properties a run with downtime must keep (operator, 2026-12-23)."""
    problems = problems_after_restart(result)
    # Each venue event applied exactly once, in order.
    events = of(result, "venue_event")
    if [r.data["cursor"] for r in events] != list(range(1, len(result.venue_events) + 1)):
        problems.append("venue cursors are not exactly 1..N")
    if [r.data["event"] for r in events] != list(result.venue_events):
        problems.append("the recorded events differ from the venue's")
    kinds = order_kinds(result)
    # No saved close ever opens a position: replay the fills in order.
    ledger = Portfolio(starting_balance=Decimal(0), contract_sizes=SIZES, position_mode=mode)
    for fill in result.fills:
        order = kinds.get(fill.client_order_id)
        if order is not None and order["kind"] == "close":
            held = ledger.positions().get(fill.ticket)
            if (
                held is None
                or (held.quantity > 0) == (fill.quantity > 0)
                or abs(fill.quantity) > abs(held.quantity)
            ):
                problems.append(f"close {fill.client_order_id} opened or overshot ({fill})")
        ledger.apply_fill(fill)
    # Old opening orders never fill late, and never early: an opening fill is
    # at the first bar of its symbol opening at or after the decision's close
    # -- the next instant's (operator decision, 2026-12-23: no fill at a price
    # earlier than its decision).
    for fill in result.fills:
        order = kinds.get(fill.client_order_id)
        if order is None or order["kind"] != "open":
            continue
        decided = order["decided"]["ts_close"]
        first = min(b.ts_open for b in bars if b.symbol == fill.symbol and b.ts_open >= decided)
        if fill.ts != first:
            problems.append(f"opening order {fill.client_order_id} filled late, at {fill.ts}")
    # A cancelled order never fills.
    filled = {f.client_order_id for f in result.fills}
    for record in of(result, "order_cancelled"):
        if record.data["client_order_id"] in filled:
            problems.append(f"cancelled order {record.data['client_order_id']} filled")
    # No position left without the engine's stop (and none with another).
    book = result.engine_state["book"]
    for position in result.final_positions:
        stop = (book.get(position.symbol) or {}).get("stop")
        if position.stop_loss != stop:
            problems.append(f"{position.ticket} holds stop {position.stop_loss}, the engine {stop}")
    return problems


def unaccounted(result: BacktestResult) -> list[str]:
    """Operator, 2026-12-23: every bar is processed once, fed once per life,
    and either decided (a watermark), recorded as skipped, or covered by a
    restart record as missed. What breaks that, as text."""
    problems = []
    lives: dict[tuple[int, int], int] = {}
    for life, position in result.feeds:
        lives[(life, position)] = lives.get((life, position), 0) + 1
    problems += [f"bar {p} fed {n} times in life {life}" for (life, p), n in lives.items() if n > 1]
    decided = {r.data["position"] for r in of(result, "watermark")}
    skipped = {r.data["bar"]["position"] for r in of(result, "bar_skipped")}
    missed: set[int] = set()
    for record in of(result, "restart"):
        span = record.data.get("missed")
        if span is not None:
            missed |= set(range(span["first"], span["last"] + 1))
    for position in range(result.bars_processed):
        if position not in decided | skipped | missed:
            problems.append(f"bar {position} neither decided, skipped nor missed")
    return problems
