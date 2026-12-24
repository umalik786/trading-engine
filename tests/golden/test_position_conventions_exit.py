"""PC.5a -- the position-conventions exit: hand figures for one
`ScriptedTargets` run under hedging and netting (operator, 2026-12-24; plan
approved with recommendations 1-13; docs/state.md, "PC.5 plan").

THE ENGINE'S VALUES FOR THIS FIXTURE ARE NEVER SHOWN. Every test skips,
"awaiting operator figure", BEFORE the engine runs, until every figure it
checks is entered below. A mismatch names the figure, never the engine's
value, and a run that raises reports only the exception's type.

The fixture: one instrument, XAUUSD, contract size 100, prices on a 0.01
grid, M15 bars from 2026-01-05 10:00 UTC, starting balance 10,000.00.
Quantity targets (lots, no sizer arithmetic). Costs: spread 0.50 on every
bar, slippage fixed 0.10, commission 7.00 per lot ROUND TURN, financing off.

    bar  open     high     low      close    target decided at this close
    b0   2000     2000     2000     2000     long 1.00, stop 1980   entry
    b1   2000     2010     2000     2010     long 2.00, stop 1980   increase
    b2   2020     2020     2020     2020     long 1.50, stop 1980   partial close
    b3   2030     2030     2030     2030     short 1.00, stop 2050  flip
    b4   2025     2040     2025     2040     --
    b5   2060     2060     2040     2045     short 1.00, stop 2050  consumed, restated
    b6   2045     2045     2045     2045     long 1.00, stop 2035   re-enters
    b7   2045     2045     2034.80  2038     --

Rules for the hand figures (the worksheet of the plan):
R1  Bar prices are bids. Ask = bid + 0.50.
R2  A target decided at a bar's close fills at the NEXT bar's open.
R3  A market buy fills at ask open + 0.10, a sell at bid open - 0.10; then
    to the 0.01 grid, buys up, sells down.
R4  Commission 7.00 x the lots that OPEN; closes and stop fills pay 0. Taken
    from the balance at the fill.
R5  In each bar: fill pending orders at the open; then check stops against
    this bar (a position filled at this open included); then value at the close.
R6  Long stop: reached if low <= stop. Gap if open <= stop: fill at bid open
    - 0.10; otherwise at stop - 0.10.
R7  Short stop: reached if high + 0.50 >= stop. Gap if open + 0.50 >= stop:
    fill at open + 0.50 + 0.10; otherwise at stop + 0.10.
R8  Valuation at a close: a long at the bid close, a short at the ask close.
    No slippage.
R9  Money = price move x lots x 100.
R10 Hedging: each opening fill a new ticket (1, 2, 3...); reductions close
    the oldest first; a flip closes every ticket, then opens. Realised per
    ticket = (close - open) x lots x 100 for a long, (open - close) for a
    short; no commission in it.
R11 Netting: one position; cost basis = sum of lots x fill price; average =
    cost / lots; a reduction realises (exit - average) x lots x 100 for a
    long; the cost left is the old cost minus the part removed. A flip is two
    orders: close everything, then open.
R12 Balance = 10,000.00 + realised P&L - commission. Equity = balance + (the
    open position's value per R8 - its cost) x 100.
R13 A stop-out consumes its target: the same direction and stop restated
    orders nothing; another direction or stop re-enters.
R14 An entry whose stop is already reached at the price it would fill at is
    rejected (decision B).

Checkpoints: the close of b3 (bars b0-b3 alone: the flip decided at b3 is
not yet filled) and the close of b7 (the whole fixture). Each checkpoint is
also run killed at every point, without downtime, against the same figures.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import harness
import pytest
import restart_scenario as sc

from engine.core.instruments import InstrumentSpec
from engine.core.types import Bar, PositionMode, TargetPosition
from engine.costs.configured import ConfiguredCostModel
from engine.costs.profile import CostProfile
from engine.strategies.reference.scripted import ScriptedTargets

GOLD = "XAUUSD"
SPEC = InstrumentSpec(
    contract_size=Decimal(100),
    point=Decimal("0.01"),
    volume_min=Decimal("0.01"),
    volume_step=Decimal("0.01"),
    volume_max=Decimal(50),
)
SIZES = {GOLD: Decimal(100)}
START = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
WIDTH = timedelta(minutes=15)
BALANCE = Decimal("10000.00")
SPREAD = "0.50"
MODES = ["hedging", "netting"]
AWAITING = "awaiting operator figure"

ROWS = [
    ("2000", "2000", "2000", "2000"),
    ("2000", "2010", "2000", "2010"),
    ("2020", "2020", "2020", "2020"),
    ("2030", "2030", "2030", "2030"),
    ("2025", "2040", "2025", "2040"),
    ("2060", "2060", "2040", "2045"),
    ("2045", "2045", "2045", "2045"),
    ("2045", "2045", "2034.80", "2038"),
]
# bar index -> (direction, lots, stop), decided at that bar's close
SCRIPT = {
    0: ("long", "1.00", "1980"),
    1: ("long", "2.00", "1980"),
    2: ("long", "1.50", "1980"),
    3: ("short", "1.00", "2050"),
    5: ("short", "1.00", "2050"),
    6: ("long", "1.00", "2035"),
}
CHECKPOINTS = {"b3": 3, "b7": 7}  # name -> the last bar of the run

# --- THE OPERATOR'S FIGURES (None until entered) ------------------------------------
#
# Every fill, in the order the venue makes them: (bar, side, lots, ticket,
# trigger) is the design; the last item is the operator's fill price.
FILLS: dict[str, list[tuple[int, str, str, str, str, str | None]]] = {
    "hedging": [
        (1, "buy", "1.00", "1", "order", None),  # ticket 1 opens
        (2, "buy", "1.00", "2", "order", None),  # ticket 2 opens (the increase)
        (3, "sell", "0.50", "1", "order", None),  # partial close, oldest first
        (4, "sell", "0.50", "1", "order", None),  # flip: close ticket 1
        (4, "sell", "1.00", "2", "order", None),  # flip: close ticket 2
        (4, "sell", "1.00", "3", "order", None),  # flip: ticket 3 opens short
        (5, "buy", "1.00", "3", "stop_loss", None),  # ticket 3 stopped on the gap
        (7, "buy", "1.00", "4", "order", None),  # ticket 4 opens
        (7, "sell", "1.00", "4", "stop_loss", None),  # ticket 4 stopped inside b7
    ],
    "netting": [
        (1, "buy", "1.00", GOLD, "order", None),
        (2, "buy", "1.00", GOLD, "order", None),
        (3, "sell", "0.50", GOLD, "order", None),
        (4, "sell", "1.50", GOLD, "order", None),  # flip: close
        (4, "sell", "1.00", GOLD, "order", None),  # flip: open short
        (5, "buy", "1.00", GOLD, "stop_loss", None),
        (7, "buy", "1.00", GOLD, "order", None),
        (7, "sell", "1.00", GOLD, "stop_loss", None),
    ],
}
# Hedging, at the end: realised P&L per ticket (R10).
REALISED_BY_TICKET: dict[str, str | None] = {"1": None, "2": None, "3": None, "4": None}
# (mode, checkpoint) -> (balance, equity) at that checkpoint's close (R12).
BALANCE_EQUITY: dict[tuple[str, str], tuple[str | None, str | None]] = {
    ("hedging", "b3"): (None, None),
    ("hedging", "b7"): (None, None),
    ("netting", "b3"): (None, None),
    ("netting", "b7"): (None, None),
}

# --- the fixture -------------------------------------------------------------------


def fixture_bars(last: int = 7) -> list[Bar]:
    return [sc.bar(GOLD, k, ROWS[k], SPREAD) for k in range(last + 1)]


def fixture_strategy() -> ScriptedTargets:
    script: dict[tuple[str, datetime], list[TargetPosition]] = {}
    for k, (direction, lots, stop) in SCRIPT.items():
        size = lots if direction == "long" else f"-{lots}"
        script[(GOLD, START + (k + 1) * WIDTH)] = [sc.target(GOLD, "q", size, stop)]
    return ScriptedTargets(script)


def fixture_costs() -> ConfiguredCostModel:
    profile = CostProfile.model_validate(
        {
            "profile": "pc5-exit",
            "price_basis": "bid",
            "financing": {"instruments": {GOLD: {"shape": "disabled"}}},
            "instruments": {
                GOLD: {
                    "commission": {"shape": "per_lot_round_turn", "value": "7.00"},
                    "slippage": {"shape": "fixed", "value": "0.10"},
                }
            },
        }
    )
    return ConfiguredCostModel(profile, {GOLD: SPEC})


def run_fixture(
    mode: PositionMode,
    last: int,
    *,
    store_path: Path | None = None,
    deaths: Sequence[harness.Death] = (),
) -> harness.BacktestResult:
    """The fixture through b`last`. Anything it raises is reported by type
    only: its message could carry an engine value."""
    try:
        return harness.run_backtest(
            fixture_bars(last),
            fixture_strategy(),
            position_mode=mode,
            contract_sizes=SIZES,
            instruments={GOLD: SPEC},
            starting_balance=BALANCE,
            cost_model=fixture_costs(),
            store="file" if store_path is not None else "memory",
            store_path=store_path,
            deaths=deaths,
        )
    except Exception as exc:  # noqa: BLE001 -- reported by type, value withheld
        pytest.fail(
            f"the run raised {type(exc).__name__} (message withheld: it may carry an engine "
            "value)",
            pytrace=False,
        )


# --- the checks (named, never valued) ------------------------------------------------


def _need(*figures: Any) -> None:
    """Skip before the engine runs unless every figure is entered."""
    if any(figure is None for figure in figures):
        pytest.skip(AWAITING)


def _bar_of(fill: Any) -> int:
    return int((fill.ts - START) / WIDTH)


def fill_problems(mode: str, result: harness.BacktestResult, last: int) -> list[str]:
    """Each fill through b`last` against the design and the operator's price."""
    expected = [f for f in FILLS[mode] if f[0] <= last]
    fills = list(result.fills)
    if len(fills) != len(expected):
        return [f"{mode}: the number of fills through b{last} differs from the design"]
    problems = []
    for n, (fill, (bar, side, lots, ticket, trigger, price)) in enumerate(
        zip(fills, expected, strict=True), start=1
    ):
        signed = Decimal(lots) if side == "buy" else -Decimal(lots)
        where = f"{mode} fill {n} (b{bar} {side} {lots}, ticket {ticket}, {trigger})"
        if (_bar_of(fill), fill.quantity, fill.ticket, fill.trigger) != (bar, signed, ticket, trigger):
            problems.append(f"{where}: bar, lots, side, ticket or trigger differs from the design")
        elif fill.price != Decimal(price):  # type: ignore[arg-type]
            problems.append(f"{where}: price differs from the operator's figure")
    return problems


def realised_by_ticket(result: harness.BacktestResult) -> dict[str, Decimal]:
    """R10 from the engine's own fills: each ticket's later fills against its
    opening fill's price. No commission, no division."""
    opened: dict[str, Decimal] = {}
    realised: dict[str, Decimal] = {}
    for fill in result.fills:
        if fill.ticket not in opened:
            opened[fill.ticket] = fill.price
            realised[fill.ticket] = Decimal(0)
        else:
            move = fill.price - opened[fill.ticket]
            realised[fill.ticket] += move * -fill.quantity * SIZES[GOLD]
    return realised


def figure_problems(mode: str, checkpoint: str, result: harness.BacktestResult) -> list[str]:
    balance, equity = BALANCE_EQUITY[(mode, checkpoint)]
    problems = fill_problems(mode, result, CHECKPOINTS[checkpoint])
    if BALANCE + result.realised_pnl != Decimal(balance):  # type: ignore[arg-type]
        problems.append(f"{mode} {checkpoint}: balance differs from the operator's figure")
    if result.final_equity != Decimal(equity):  # type: ignore[arg-type]
        problems.append(f"{mode} {checkpoint}: equity differs from the operator's figure")
    if mode == "hedging" and checkpoint == "b7":
        got = realised_by_ticket(result)
        if set(got) != set(REALISED_BY_TICKET):
            problems.append("hedging: the tickets differ from the design")
        else:
            problems += [
                f"hedging ticket {t}: realised P&L differs from the operator's figure"
                for t, figure in REALISED_BY_TICKET.items()
                if got[t] != Decimal(figure)  # type: ignore[arg-type]
            ]
    return problems


def _figures_for(mode: str, checkpoint: str) -> list[Any]:
    last = CHECKPOINTS[checkpoint]
    figures: list[Any] = [f[5] for f in FILLS[mode] if f[0] <= last]
    figures += list(BALANCE_EQUITY[(mode, checkpoint)])
    if mode == "hedging" and checkpoint == "b7":
        figures += list(REALISED_BY_TICKET.values())
    return figures


def _report(problems: list[str]) -> None:
    if problems:
        shown = "\n".join(f"  {p}" for p in problems[:30])
        pytest.fail(f"{len(problems)} difference(s), values withheld:\n{shown}", pytrace=False)


# --- the tests -----------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_every_fill_price_matches_the_operators_figure(mode: PositionMode) -> None:
    _need(*(f[5] for f in FILLS[mode]))
    _report(fill_problems(mode, run_fixture(mode, 7), 7))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("checkpoint", list(CHECKPOINTS))
def test_balance_and_equity_at_the_checkpoint_match_the_operators_figures(
    mode: PositionMode, checkpoint: str
) -> None:
    """Also checks every fill through the checkpoint, and at b7 under
    hedging the realised P&L of each ticket."""
    _need(*_figures_for(mode, checkpoint))
    _report(figure_problems(mode, checkpoint, run_fixture(mode, CHECKPOINTS[checkpoint])))


def test_hedging_realised_pnl_per_ticket_matches_the_operators_figures() -> None:
    _need(*REALISED_BY_TICKET.values(), *(f[5] for f in FILLS["hedging"]))
    result = run_fixture("hedging", 7)
    got = realised_by_ticket(result)
    if set(got) != set(REALISED_BY_TICKET):
        _report(["hedging: the tickets differ from the design"])
    _report(
        [
            f"hedging ticket {t}: realised P&L differs from the operator's figure"
            for t, figure in REALISED_BY_TICKET.items()
            if got[t] != Decimal(figure)  # type: ignore[arg-type]
        ]
    )


@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("checkpoint", list(CHECKPOINTS))
def test_killed_at_every_point_without_downtime_still_matches_the_operators_figures(
    mode: PositionMode, checkpoint: str, tmp_path: Path
) -> None:
    """Held break 9 (the store not reloaded on restart) seen from the hand
    figures: every kill point of the checkpoint's run, restarted with no
    downtime, must give the same fills, balance, equity and tickets."""
    _need(*_figures_for(mode, checkpoint))
    paths = sc.StorePaths(tmp_path)
    last = CHECKPOINTS[checkpoint]
    points = sc.kill_points(run_fixture(mode, last, store_path=paths()))
    assert points, "the run reached no kill point"
    problems: list[str] = []
    for point in points:
        result = run_fixture(mode, last, store_path=paths(), deaths=[harness.Death(point)])
        problems += [f"killed at {point.name}:{point.bar_index}:{point.occurrence}: {p}"
                     for p in figure_problems(mode, checkpoint, result)]
    _report(problems)
