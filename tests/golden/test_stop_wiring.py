"""Stops through the harness, under both position modes (phase PC.3).

Every scenario is XAUUSD, contract size 100, zero costs unless stated, a
target decided at each bar's close and filled at the next bar's open. Bars
are written (open, high, low, close); "flat P" means all four are P.

Hand figures are beside each scenario. None of this is the operator's
property test (tests/properties/, PC.5).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from harness import RolloverInsideStoppedBarError, run_backtest

from engine.core.instruments import InstrumentSpec
from engine.core.portfolio import Position
from engine.core.positions import PlanError, StopRemovalRefusedError
from engine.core.types import Bar, PositionMode, TargetPosition
from engine.costs.configured import ConfiguredCostModel
from engine.costs.profile import CostProfile
from engine.costs.zero import ZeroCostModel
from engine.sizing.equity import EquitySizer, SizingConfig

GOLD = "XAUUSD"
SPEC = InstrumentSpec(
    contract_size=Decimal(100),
    point=Decimal("0.01"),
    volume_min=Decimal("0.10"),
    volume_step=Decimal("0.05"),
    volume_max=Decimal("5.00"),
)
SIZES = {GOLD: Decimal(100)}
START = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
WIDTH = timedelta(minutes=15)
D = Decimal
MODES = ["hedging", "netting"]


def _bar(k: int, ohlc: Sequence[str] | str, spread: str = "0") -> Bar:
    o, h, lo, c = (ohlc,) * 4 if isinstance(ohlc, str) else ohlc
    return Bar(
        symbol=GOLD,
        ts_open=START + k * WIDTH,
        ts_close=START + (k + 1) * WIDTH,
        open=D(o),
        high=D(h),
        low=D(lo),
        close=D(c),
        volume=D(1),
        is_final=True,
        spread=D(spread),
    )


def _bars(rows: Sequence[Sequence[str] | str], spreads: Sequence[str] | None = None) -> list[Bar]:
    return [_bar(k, row, (spreads or ["0"] * len(rows))[k]) for k, row in enumerate(rows)]


class _Script:
    """One target per bar, by bar index: ("w", weight, stop), ("q", lots,
    stop) or ("tp", weight, stop, take_profit); None or past the end: no
    target that bar."""

    warmup_bars = 0

    def __init__(self, script: Sequence[tuple | None]) -> None:
        self._script = list(script)
        self._seen = 0

    def on_bar(
        self,
        bar: Bar,  # noqa: ARG002 -- the strategy contract's arguments; a script needs none
        features: object,  # noqa: ARG002
        portfolio: object,  # noqa: ARG002
    ) -> list[TargetPosition]:
        index, self._seen = self._seen, self._seen + 1
        entry = self._script[index] if index < len(self._script) else None
        if entry is None:
            return []
        kind, size, stop = entry[0], D(entry[1]), D(entry[2]) if entry[2] else None
        return [
            TargetPosition(
                symbol=GOLD,
                quantity=size if kind == "q" else None,
                weight=None if kind == "q" else size,
                stop_price=stop,
                take_profit=D(entry[3]) if kind == "tp" else None,
                reason="scripted",
                confidence=None,
            )
        ]


def _run(  # noqa: PLR0913 -- one keyword per run setting a scenario varies
    mode, script, bars, *, sized=False, balance="100000.00", cost_model=None
):
    return run_backtest(
        bars,
        _Script(script),
        position_mode=mode,
        contract_sizes=SIZES,
        instruments={GOLD: SPEC},
        starting_balance=D(balance),
        cost_model=cost_model or ZeroCostModel(contract_sizes=SIZES),
        sizer=EquitySizer(SizingConfig(risk_fraction=D("0.01"))) if sized else None,
    )


def _fills(result) -> list[tuple]:
    return [(f.ticket, f.quantity, f.price, f.trigger) for f in result.fills]


def _orders(result) -> list[tuple]:
    return [(o.side, o.quantity, o.closes_ticket, o.stop_loss) for o in result.orders]


def _positions(result) -> list[tuple]:
    return [(p.ticket, p.quantity, p.stop_loss) for p in result.final_positions]


# --- 1. one stop closes two tickets; a stop-out consumes its target ------------
#
# Quantity targets with a stop (the pass-through sizer):
#   bar 0: 0.30 @ stop 1990 -> buy 0.30, fills bar 1 open 2000
#   bar 1: 0.50 @ stop 1990 -> buy 0.20, fills bar 2 open 2000
#   bar 3: (1995, 1995, 1989, 1992) -- the low reaches 1990: stopped at 1990,
#          not a gap (opens above). Both tickets under hedging, one fill
#          under netting. Loss 10 x 0.50 x 100 = 500.00.
#   bars 3, 4: the same target again -> consumed: no order, "stopped_out"
#   bar 5: 0.50 @ stop 1985 -> a changed stop re-enters: buy 0.50, fills
#          bar 6 open 1993, marked at 1993: nothing open in P&L.
#   Total -500.00. No risk budget (quantity targets), so no overrun.

ROWS_1 = ["2000", "2000", "2000", ("1995", "1995", "1989", "1992"), "1992", "1992", "1993"]
SCRIPT_1 = [("q", "0.30", "1990"), ("q", "0.50", "1990"), ("q", "0.50", "1990"),
            ("q", "0.50", "1990"), ("q", "0.50", "1990"), ("q", "0.50", "1985")]  # fmt: skip
FILLS_1 = {
    "hedging": [
        ("1", D("0.30"), D("2000"), "order"),
        ("2", D("0.20"), D("2000"), "order"),
        ("1", D("-0.30"), D("1990"), "stop_loss"),
        ("2", D("-0.20"), D("1990"), "stop_loss"),
        ("3", D("0.50"), D("1993"), "order"),
    ],
    "netting": [
        (GOLD, D("0.30"), D("2000"), "order"),
        (GOLD, D("0.20"), D("2000"), "order"),
        (GOLD, D("-0.50"), D("1990"), "stop_loss"),
        (GOLD, D("0.50"), D("1993"), "order"),
    ],
}


@pytest.mark.parametrize("mode", MODES)
def test_one_stop_closes_every_ticket_and_consumes_the_target(mode: PositionMode) -> None:
    result = _run(mode, SCRIPT_1, _bars(ROWS_1))
    assert _fills(result) == FILLS_1[mode], result.describe()
    assert result.total_pnl == D("-500.00"), result.describe()


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_fill_is_stamped_with_its_bars_open(mode: PositionMode) -> None:
    bars = _bars(ROWS_1)
    result = _run(mode, SCRIPT_1, bars)
    assert {f.ts for f in result.fills if f.trigger == "stop_loss"} == {bars[3].ts_open}


@pytest.mark.parametrize("mode", MODES)
def test_the_consumed_target_is_noted_and_a_changed_stop_re_enters(mode: PositionMode) -> None:
    bars = _bars(ROWS_1)
    result = _run(mode, SCRIPT_1, bars)
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("stopped_out", bars[3].ts_close),
        ("stopped_out", bars[4].ts_close),
    ]
    assert _orders(result)[-1] == ("buy", D("0.50"), None, D("1985"))


@pytest.mark.parametrize("mode", MODES)
def test_no_risk_budget_means_no_overrun(mode: PositionMode) -> None:
    result = _run(mode, SCRIPT_1, _bars(ROWS_1))
    assert result.stop_outs, "the stop-outs are recorded"
    assert {(s.budget, s.overrun) for s in result.stop_outs} == {(None, None)}


# --- 2. rollovers around a stop --------------------------------------------------
#
# Scenario 1 with financing of -10.00 per lot at one instant R, for a
# position open before R (0.50 lots -> -5.00 in either mode):
#   R at bar 2's close: held through it -> charged: total -505.00.
#   R at bar 3's close: the position was stopped inside bar 3, so it is not
#     held at that close -> not charged: total -500.00.
#   R strictly inside bar 3: the stop's time inside the bar is unknown, so
#     the two cannot be ordered -> the run is refused (case 6).
#   R strictly inside bar 2 (no stop there): charged as usual, -505.00.


class _RolloverAt(ZeroCostModel):
    def __init__(self, instant: datetime) -> None:
        super().__init__(contract_sizes=SIZES)
        self._instant = instant

    def financing(
        self, position: Position, window_start: datetime, window_end: datetime
    ) -> Decimal:
        if window_start < self._instant <= window_end and position.opened_at < self._instant:
            return D("-10.00") * abs(position.quantity)
        return D(0)


@pytest.mark.parametrize("mode", MODES)
def test_a_rollover_while_held_is_charged(mode: PositionMode) -> None:
    bars = _bars(ROWS_1)
    result = _run(mode, SCRIPT_1, bars, cost_model=_RolloverAt(bars[2].ts_close))
    assert result.total_pnl == D("-505.00"), result.describe()


@pytest.mark.parametrize("mode", MODES)
def test_no_rollover_is_charged_at_the_close_of_the_bar_that_stopped_it(
    mode: PositionMode,
) -> None:
    bars = _bars(ROWS_1)
    result = _run(mode, SCRIPT_1, bars, cost_model=_RolloverAt(bars[3].ts_close))
    assert result.total_pnl == D("-500.00"), result.describe()


@pytest.mark.parametrize("mode", MODES)
def test_a_rollover_strictly_inside_the_stopped_bar_refuses_the_run(mode: PositionMode) -> None:
    bars = _bars(ROWS_1)
    inside = bars[3].ts_open + timedelta(minutes=5)
    with pytest.raises(RolloverInsideStoppedBarError):
        _run(mode, SCRIPT_1, bars, cost_model=_RolloverAt(inside))


@pytest.mark.parametrize("mode", MODES)
def test_a_rollover_inside_a_bar_without_a_stop_is_charged_as_usual(mode: PositionMode) -> None:
    bars = _bars(ROWS_1)
    inside = bars[2].ts_open + timedelta(minutes=5)
    result = _run(mode, SCRIPT_1, bars, cost_model=_RolloverAt(inside))
    assert result.total_pnl == D("-505.00"), result.describe()


# --- 3. the overrun --------------------------------------------------------------
#
# Weight +1 with stop 1990, risk 0.01 of 100,000 = 1,000.00. Zero costs: the
# loss per lot is (2000 - 1990) x 100 = 1,000.00 -> 1.00 lot, filled bar 1
# open 2000. Bar 2 opens at 1985, beyond the stop: a gap, filled at 1985.
# Actual loss (2000 - 1985) x 1.00 x 100 = 1,500.00; budget 1,000.00;
# overrun 500.00.

ROWS_3 = ["2000", "2000", ("1985", "1986", "1984", "1985")]


@pytest.mark.parametrize("mode", MODES)
def test_a_gap_through_the_stop_is_an_overrun(mode: PositionMode) -> None:
    result = _run(mode, [("w", "1", "1990")] * 3, _bars(ROWS_3), sized=True)
    (stop_out,) = result.stop_outs
    assert (stop_out.lots, stop_out.fill_price) == (D("1.00"), D("1985"))
    assert (stop_out.actual_loss, stop_out.budget, stop_out.overrun) == (
        D("1500.00"),
        D("1000.00"),
        D("500.00"),
    )
    assert stop_out.stop_moved is False


@pytest.mark.parametrize("mode", MODES)
def test_a_ticket_whose_stop_was_moved_is_flagged(mode: PositionMode) -> None:
    """Bar 1 tightens the stop to 1992 (lots kept); bar 2 gaps to 1985.
    Same budget (it was sized at 1990), same overrun, flagged."""
    script = [("w", "1", "1990"), ("w", "1", "1992"), ("w", "1", "1992")]
    result = _run(mode, script, _bars(ROWS_3), sized=True)
    (stop_out,) = result.stop_outs
    assert (stop_out.lots, stop_out.overrun, stop_out.stop_moved) == (D("1.00"), D("500.00"), True)


# --- 4. decision B: an entry with its stop already reached -----------------------
#
# 0.30 long (no stop) from bar 1 at 2000. Bar 2 asks for 0.20 SHORT with a
# stop at 2005. Bar 3 opens at 2006: the close of the long fills (+6.00 x
# 0.30 x 100 = +180.00); the short's stop is already reached at its fill
# price, so the venue rejects it. Under netting the flip into a stop target
# is two orders (addition 2), so both modes end flat. The target is then
# consumed: bars 3 and 4 order nothing. Total +180.00.

ROWS_4 = ["2000", "2000", "2000", ("2006", "2007", "2005.5", "2006"), "2006"]
SCRIPT_4 = [("q", "0.30", None), ("q", "0.30", None), ("q", "-0.20", "2005"),
            ("q", "-0.20", "2005"), ("q", "-0.20", "2005")]  # fmt: skip
ORDERS_4 = {
    "hedging": [
        ("buy", D("0.30"), None, None),
        ("sell", D("0.30"), "1", None),
        ("sell", D("0.20"), None, D("2005")),
    ],
    "netting": [
        ("buy", D("0.30"), None, None),
        ("sell", D("0.30"), None, None),
        ("sell", D("0.20"), None, D("2005")),
    ],
}


@pytest.mark.parametrize("mode", MODES)
def test_a_rejected_flip_leaves_both_modes_flat(mode: PositionMode) -> None:
    result = _run(mode, SCRIPT_4, _bars(ROWS_4))
    assert _orders(result) == ORDERS_4[mode], result.describe()
    assert result.final_positions == ()
    assert [r.kind for r in result.rejections] == ["entry_stop_reached"]
    assert result.total_pnl == D("180.00"), result.describe()


@pytest.mark.parametrize("mode", MODES)
def test_a_rejected_entry_consumes_its_target(mode: PositionMode) -> None:
    """Its own note, "entry_rejected"; "stopped_out" is kept for real
    stop-outs (operator, 2026-12-22)."""
    bars = _bars(ROWS_4)
    result = _run(mode, SCRIPT_4, bars)
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("entry_rejected", bars[3].ts_close),
        ("entry_rejected", bars[4].ts_close),
    ]


# --- 5. decision A: a stop-only change never increases --------------------------
#
# Weight +1 throughout, equity 100,000.00 throughout (flat 2000, zero costs).
#   bar 0: stop 1990: 1000 / (10 x 100) = 1.00 lot
#   bar 2: stop 1995, tightened: stops moved, 1.00 kept
#   bar 3: stop 1992, widened from 1995: fresh 1000 / 800 = 1.25 > 1.00 ->
#          never increased: 1.00 kept, stops moved
#   bar 4: stop 1980, widened: fresh 1000 / 2000 = 0.50 -> reduce by 0.50
#          (hedging: closes ticket 1, the only one), stops moved to 1980

SCRIPT_5 = [("w", "1", s) for s in ("1990", "1990", "1995", "1992", "1980", "1980")]
ORDERS_5 = {
    "hedging": [("buy", D("1.00"), None, D("1990")), ("sell", D("0.50"), "1", None)],
    "netting": [("buy", D("1.00"), None, D("1990")), ("sell", D("0.50"), None, None)],
}


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_only_change_tightens_or_reduces_but_never_increases(mode: PositionMode) -> None:
    result = _run(mode, SCRIPT_5, _bars(["2000"] * 7), sized=True)
    assert _orders(result) == ORDERS_5[mode], result.describe()
    ticket = "1" if mode == "hedging" else GOLD
    assert _positions(result) == [(ticket, D("0.50"), D("1980"))]
    assert result.rejections == ()


# --- 6. adding a stop; removing one ----------------------------------------------
#
# Weight 0.5, no stop: 0.5 x 100,000 / (100 x 2000) = 0.25 lots. Then weight
# +1 with stop 1990: fresh 1.00 > 0.25 -> never increased; the stop is
# attached to the 0.25 held (addition 6).


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_added_is_attached_without_increasing(mode: PositionMode) -> None:
    script = [("w", "0.5", None), ("w", "0.5", None), ("w", "1", "1990"), ("w", "1", "1990")]
    result = _run(mode, script, _bars(["2000"] * 5), sized=True)
    assert _orders(result) == [("buy", D("0.25"), None, None)], result.describe()
    ticket = "1" if mode == "hedging" else GOLD
    assert _positions(result) == [(ticket, D("0.25"), D("1990"))]


@pytest.mark.parametrize("mode", MODES)
def test_removing_a_stop_is_refused(mode: PositionMode) -> None:
    script = [("w", "1", "1990"), ("w", "0.5", None)]
    with pytest.raises(StopRemovalRefusedError):
        _run(mode, script, _bars(["2000"] * 3), sized=True)


# --- 7. case 5: the stop already reached at the deciding close -------------------
#
# A short with its stop at 2001.00, bid-based prices with the bar's spread
# on the ask. Balance 10,000 -> budget 100.00.
#   bar 0: spread 1.50, ask 2001.50 >= 2001: sized to zero, a
#          "stop_beyond_entry" note, NOT consumed
#   bar 1: spread 0.50, ask 2000.50 < 2001: loss per lot (2001.00 - 2000.00)
#          x 100 = 100.00 -> 1.00 lot: sell 1.00 with the stop


class _AskSpread(ZeroCostModel):
    def __init__(self) -> None:
        super().__init__(contract_sizes=SIZES)

    def executable_price(self, side, bar, reference_price):
        return reference_price + bar.spread if side == "buy" else reference_price


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_already_reached_at_the_close_is_sized_again_next_bar(mode: PositionMode) -> None:
    bars = _bars(["2000"] * 4, spreads=["1.50", "0.50", "0.50", "0.50"])
    result = _run(
        mode, [("w", "-1", "2001.00")] * 3, bars, sized=True, balance="10000.00",
        cost_model=_AskSpread(),
    )  # fmt: skip
    assert _orders(result) == [("sell", D("1.00"), None, D("2001.00"))], result.describe()
    first = result.sizing_notes[0]
    assert (first.kind, first.ts, first.final) == ("stop_beyond_entry", bars[0].ts_close, D(0))
    assert "stopped_out" not in {n.kind for n in result.sizing_notes}


# --- 8. take-profit ----------------------------------------------------------------


def test_a_take_profit_is_refused_until_phase_6() -> None:
    with pytest.raises(ValueError, match="take-profit"):
        _run("hedging", [("tp", "1", "1990", "2050")], _bars(["2000"] * 2), sized=True)


# --- 9. two instruments: one symbol's bar never touches another's stop -----------
#
# Gold and EURUSD, each 0.10 long by quantity target with a stop: gold 1990,
# EURUSD 1.09000. Gold is flat at 2000. EURUSD's bar 2 dips to 1.08000: its
# own stop fills at 1.09000, (1.10000 - 1.09000) x 0.10 x 100,000 = -100.00.
# Every EURUSD price is far below gold's 1990, so a check that ignored the
# symbol would stop gold too. Gold keeps 0.10 and its stop. Total -100.00.

EUR = "EURUSD"
EUR_SPEC = InstrumentSpec(
    contract_size=Decimal(100000),
    point=Decimal("0.00001"),
    volume_min=Decimal("0.01"),
    volume_step=Decimal("0.01"),
    volume_max=Decimal("5.00"),
)
BOTH_SIZES = {GOLD: Decimal(100), EUR: Decimal(100000)}


class _BothLong:
    warmup_bars = 0

    def on_bar(
        self,
        bar: Bar,  # noqa: ARG002 -- the strategy contract's arguments; a script needs none
        features: object,  # noqa: ARG002
        portfolio: object,  # noqa: ARG002
    ) -> list[TargetPosition]:
        return [
            TargetPosition(
                symbol=symbol,
                quantity=D("0.10"),
                weight=None,
                stop_price=D(stop),
                take_profit=None,
                reason="scripted",
                confidence=None,
            )
            for symbol, stop in ((GOLD, "1990"), (EUR, "1.09000"))
        ]


def _eur(k: int, low: str = "1.10000", close: str = "1.10000") -> Bar:
    return Bar(
        symbol=EUR,
        ts_open=START + k * WIDTH,
        ts_close=START + (k + 1) * WIDTH,
        open=D("1.10000"),
        high=D("1.10000"),
        low=D(low),
        close=D(close),
        volume=D(1),
        is_final=True,
        spread=D(0),
    )


@pytest.mark.parametrize("mode", MODES)
def test_one_symbols_bar_never_triggers_another_symbols_stop(mode: PositionMode) -> None:
    bars = []
    for k in range(4):
        bars.append(_bar(k, "2000"))
        bars.append(_eur(k, low="1.08000", close="1.08500") if k == 2 else _eur(k))
    result = run_backtest(
        bars,
        _BothLong(),
        position_mode=mode,
        contract_sizes=BOTH_SIZES,
        instruments={GOLD: SPEC, EUR: EUR_SPEC},
        starting_balance=D("100000.00"),
        cost_model=ZeroCostModel(contract_sizes=BOTH_SIZES),
    )
    stops = [(f.symbol, f.price) for f in result.fills if f.trigger == "stop_loss"]
    assert stops == [(EUR, D("1.09000"))], result.describe()
    assert [(p.symbol, p.quantity, p.stop_loss) for p in result.final_positions] == [
        (GOLD, D("0.10"), D("1990"))
    ]
    assert result.total_pnl == D("-100.00"), result.describe()


# --- 10. quantity targets: a changed stop moves every ticket's stop --------------
#
#   bar 0: 0.30 @ 1990 -> buy 0.30, fills bar 1 open 2000
#   bar 1: 0.30 @ 1985 -> lots unchanged; the stop moves to 1985 NOW
#   bar 2: (2000, 2000, 1987, 2000) -- below the old 1990, above the new 1985:
#          survives only because the stop moved at the decision
#   bar 2: 0.50 @ 1980 -> the stop moves to 1980 and 0.20 more is bought (the
#          quantity sets the lots, so it may increase), fills bar 3 open 2000
#   Both modes end with every stop at 1980, 0.50 lots, equity unchanged.

ROWS_10 = ["2000", "2000", ("2000", "2000", "1987", "2000"), "2000", "2000"]
SCRIPT_10 = [("q", "0.30", "1990"), ("q", "0.30", "1985"), ("q", "0.50", "1980"),
             ("q", "0.50", "1980")]  # fmt: skip
POSITIONS_10 = {
    "hedging": [("1", D("0.30"), D("1980")), ("2", D("0.20"), D("1980"))],
    "netting": [(GOLD, D("0.50"), D("1980"))],
}


@pytest.mark.parametrize("mode", MODES)
def test_a_quantity_targets_changed_stop_moves_every_ticket(mode: PositionMode) -> None:
    result = _run(mode, SCRIPT_10, _bars(ROWS_10))
    assert _orders(result) == [
        ("buy", D("0.30"), None, D("1990")),
        ("buy", D("0.20"), None, D("1980")),
    ], result.describe()
    assert [f.trigger for f in result.fills] == ["order", "order"]
    assert _positions(result) == POSITIONS_10[mode]
    assert result.total_pnl == D("0.00"), result.describe()


@pytest.mark.parametrize("mode", MODES)
def test_a_quantity_target_removing_its_stop_is_refused(mode: PositionMode) -> None:
    with pytest.raises(StopRemovalRefusedError):
        _run(mode, [("q", "0.30", "1990"), ("q", "0.30", None)], _bars(["2000"] * 3))


# --- 11. a rejected stop move, through the harness ---------------------------------
#
# Weight +1, stop 1990: 1.00 lot. Bar 1 tightens to 2001 with the bid at
# 2000: beyond the price, rejected; the old 1990 stays in force, a
# "stop_rejected" note. Bar 2 dips to 1995 -- it would stop a 2001 stop, not
# a 1990 one -- and restates 2001 at 2000: rejected again. Bar 3 closes at
# 2005: restated, accepted. Lots never change.

ROWS_11 = ["2000", "2000", ("2000", "2000", "1995", "2000"), ("2000", "2005", "2000", "2005"),
           "2005"]  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_rejected_stop_move_keeps_the_old_stop_and_is_retried(mode: PositionMode) -> None:
    bars = _bars(ROWS_11)
    script = [("w", "1", "1990")] + [("w", "1", "2001")] * 3
    result = _run(mode, script, bars, sized=True)
    assert _orders(result) == [("buy", D("1.00"), None, D("1990"))], result.describe()
    assert [f.trigger for f in result.fills] == ["order"]
    assert [r.kind for r in result.rejections] == ["stop_change_beyond_price"] * 2
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("stop_rejected", bars[1].ts_close),
        ("stop_rejected", bars[2].ts_close),
    ]
    ticket = "1" if mode == "hedging" else GOLD
    assert _positions(result) == [(ticket, D("1.00"), D("2001"))]


# Quantity 0.30 @ 1990; then 0.50 @ 2001 at a bid of 2000: the stop move is
# rejected, so the 0.20 increase is NOT ordered. Restated at bar 2 (still
# 2000): rejected again. Restated at bar 3's close of 2005: accepted, the
# stop moves, and 0.20 is bought with it, filled at bar 4's open, 2005.

ROWS_11B = ["2000", "2000", "2000", ("2000", "2005", "2000", "2005"), "2005", "2005"]
POSITIONS_11B = {
    "hedging": [("1", D("0.30"), D("2001")), ("2", D("0.20"), D("2001"))],
    "netting": [(GOLD, D("0.50"), D("2001"))],
}


@pytest.mark.parametrize("mode", MODES)
def test_no_increase_is_ordered_from_a_target_whose_stop_move_was_rejected(
    mode: PositionMode,
) -> None:
    script = [("q", "0.30", "1990")] + [("q", "0.50", "2001")] * 3
    result = _run(mode, script, _bars(ROWS_11B))
    assert _orders(result) == [
        ("buy", D("0.30"), None, D("1990")),
        ("buy", D("0.20"), None, D("2001")),
    ], result.describe()
    assert len(result.rejections) == 2
    assert _positions(result) == POSITIONS_11B[mode]


# --- 12. a stop added beyond the price to a held position --------------------------
#
# Weight 0.5, no stop: 0.25 lots. Bar 1 adds weight +1 with stop 2001 at a
# bid of 2000: beyond the price -> rejected, lots kept, a "stop_rejected"
# note, NOT closed. Bar 2 closes at 2005: retried, attached; the fresh size,
# 1000 / ((2005 - 2001) x 100) = 2.50, is above 0.25, so nothing changes.


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_added_beyond_the_price_keeps_the_lots_and_retries(mode: PositionMode) -> None:
    bars = _bars(["2000", "2000", ("2000", "2005", "2000", "2005"), "2005"])
    script = [("w", "0.5", None), ("w", "1", "2001"), ("w", "1", "2001")]
    result = _run(mode, script, bars, sized=True)
    assert _orders(result) == [("buy", D("0.25"), None, None)], result.describe()
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [("stop_rejected", bars[1].ts_close)]
    ticket = "1" if mode == "hedging" else GOLD
    assert _positions(result) == [(ticket, D("0.25"), D("2001"))]


# --- 13. the overrun with every cost on: exactly zero --------------------------------
#
# Bid-based prices, spread 0.30 on every bar, slippage 0.05, commission 3.50
# per lot per side. Weight +1, stop 1990, budget 1,000.00.
#   Loss per lot, on the deciding bar (close 2000.00):
#     entry  2000.00 + 0.30 + 0.05 = 2000.35;  stop  1990.00 - 0.05 = 1989.95
#     (2000.35 - 1989.95) x 100 = 1,040.00 + 3.50 + 3.50 = 1,047.00
#   Lots: 1000 / 1047 = 0.955 -> 0.95.  Budget: 1,047.00 x 0.95 = 994.65.
#   The fill bar opens at 2000.00 with the same 0.30 spread: entry 2000.35.
#   Bar 2 opens at 1995 and dips to 1989, no gap: stop fill 1989.95.
#   Actual: (2000.35 - 1989.95) x 0.95 x 100 = 988.00, plus commission
#   3.325 in and 3.325 out = 994.65. Overrun 0.00.
# A swap of -5.00 at bar 1's close is charged to the account but is NOT in
# the actual loss: total P&L -994.65 - 5.00 = -999.65.


class _CostedWithSwap(ConfiguredCostModel):
    def __init__(self, instant: datetime) -> None:
        profile = CostProfile.model_validate(
            {
                "profile": "unit-test",
                "price_basis": "bid",
                "financing": {"instruments": {GOLD: {"shape": "disabled"}}},
                "instruments": {
                    GOLD: {
                        "commission": {"shape": "per_lot_per_side", "value": "3.50"},
                        "slippage": {"shape": "fixed", "value": "0.05"},
                        "fallback_spread": "0.30",
                    }
                },
            }
        )
        super().__init__(profile, {GOLD: SPEC})
        self._instant = instant

    def financing(
        self, position: Position, window_start: datetime, window_end: datetime
    ) -> Decimal:
        if window_start < self._instant <= window_end and position.opened_at < self._instant:
            return D("-5.00")
        return D(0)


@pytest.mark.parametrize("mode", MODES)
def test_the_overrun_is_exactly_zero_when_the_estimate_comes_true(mode: PositionMode) -> None:
    bars = _bars(["2000.00", "2000.00", ("1995.00", "1995.00", "1989.00", "1990.00")],
                 spreads=["0.30"] * 3)  # fmt: skip
    costs = _CostedWithSwap(bars[1].ts_close)
    result = _run(mode, [("w", "1", "1990")] * 3, bars, sized=True, cost_model=costs)
    (stop_out,) = result.stop_outs
    assert (stop_out.lots, stop_out.fill_price) == (D("0.95"), D("1989.95"))
    assert (stop_out.actual_loss, stop_out.budget, stop_out.overrun) == (
        D("994.65"),
        D("994.65"),
        D("0.00"),
    )
    assert result.total_pnl == D("-999.65"), result.describe()


# --- 14. case 5 on a flip (fix 1) -----------------------------------------------
#
# Bid-based prices, the bar's spread on the ask, quantity targets.
#   bar 0: 0.30 long, no stop -> buy 0.30, fills bar 1 open 2000
#   bar 1: 0.20 SHORT, stop 2001.00, spread 1.50: ask close 2001.50 >= 2001 --
#          the new stop is already reached. Close the long (fills bar 2 open),
#          do NOT open the short, a "stop_beyond_entry" note, NOT consumed.
#   bar 2: the same target, spread 0.50: ask close 2000.50 < 2001 -> the short
#          is opened now, filling at bar 3's open.
# Before the fix the long was kept at bar 1 and closed with the open at bar 3.

ROWS_14 = ["2000"] * 5
SPREADS_14 = ["0.50", "1.50", "0.50", "0.50", "0.50"]
SCRIPT_14 = [("q", "0.30", None), ("q", "-0.20", "2001.00"), ("q", "-0.20", "2001.00"),
             ("q", "-0.20", "2001.00")]  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_flip_into_a_stop_already_reached_closes_and_does_not_open(mode: PositionMode) -> None:
    bars = _bars(ROWS_14, spreads=SPREADS_14)
    result = _run(mode, SCRIPT_14, bars, cost_model=_AskSpread())
    assert [(f.ts, f.quantity) for f in result.fills] == [
        (bars[1].ts_open, D("0.30")),
        (bars[2].ts_open, D("-0.30")),
        (bars[3].ts_open, D("-0.20")),
    ], result.describe()
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("stop_beyond_entry", bars[1].ts_close)
    ]
    assert [(p.quantity, p.stop_loss) for p in result.final_positions] == [
        (D("-0.20"), D("2001.00"))
    ]


# --- 15. a stop or direction change while an opening order is unfilled (fix 2) ---
#
# Gold and EURUSD bars interleave, and the strategy is asked on every bar, so
# a gold target can be restated on EURUSD's bar while gold's opening order
# (decided on gold's bar) is still unfilled. Changing its stop or direction
# then is refused (PlanError) under netting as under hedging -- including
# for an opening order without a stop. A pending CLOSE is not an opening
# order. Calls alternate: 0 gold bar 0, 1 EURUSD bar 0, 2 gold bar 1, ...


class _GoldPerCall:
    """A gold target per strategy call (gold and EURUSD bars alike)."""

    warmup_bars = 0

    def __init__(self, script: Sequence[tuple | None]) -> None:
        self._inner = _Script(script)

    def on_bar(self, bar, features, portfolio) -> list[TargetPosition]:
        return self._inner.on_bar(bar, features, portfolio)


def _interleaved(n: int) -> list[Bar]:
    bars = []
    for k in range(n):
        bars += [_bar(k, "2000"), _eur(k)]
    return bars


def _run_two(mode: PositionMode, script: Sequence[tuple | None], n: int = 3):
    return run_backtest(
        _interleaved(n),
        _GoldPerCall(script),
        position_mode=mode,
        contract_sizes=BOTH_SIZES,
        instruments={GOLD: SPEC, EUR: EUR_SPEC},
        starting_balance=D("100000.00"),
        cost_model=ZeroCostModel(contract_sizes=BOTH_SIZES),
    )


@pytest.mark.parametrize("mode", MODES)
def test_adding_a_stop_while_an_opening_order_is_unfilled_is_refused(mode: PositionMode) -> None:
    with pytest.raises(PlanError, match="unfilled"):
        _run_two(mode, [("q", "0.10", None), ("q", "0.10", "1990")])


@pytest.mark.parametrize("mode", MODES)
def test_changing_direction_while_an_opening_order_is_unfilled_is_refused(
    mode: PositionMode,
) -> None:
    with pytest.raises(PlanError, match="unfilled"):
        _run_two(mode, [("q", "0.10", None), ("q", "-0.10", None)])


@pytest.mark.parametrize("mode", MODES)
def test_changing_a_stop_while_an_opening_order_is_unfilled_is_refused(mode: PositionMode) -> None:
    with pytest.raises(PlanError, match="unfilled"):
        _run_two(mode, [("q", "0.10", "1990"), ("q", "0.10", "1985")])


@pytest.mark.parametrize("mode", MODES)
def test_a_pending_close_is_not_an_opening_order(mode: PositionMode) -> None:
    """0.10 @ 1990 fills at gold bar 1. Gold bar 1 reduces to 0.05 (a close,
    unfilled); EURUSD bar 1 then moves the stop to 1985 -- allowed. The close
    fills at gold bar 2: 0.05 left, stop 1985."""
    script = [("q", "0.10", "1990"), None, ("q", "0.05", "1990"), ("q", "0.05", "1985")]
    result = _run_two(mode, script, n=3)
    ticket = "1" if mode == "hedging" else GOLD
    assert [(p.ticket, p.quantity, p.stop_loss) for p in result.final_positions] == [
        (ticket, D("0.05"), D("1985"))
    ]


# --- 16. a rejected stop move, then the old stop hit (operator decision 3) -------
#
# Weight +1 @ 1990: 1.00 lot. Bar 1 tightens to 2001 at a bid of 2000:
# rejected. Bar 2 dips to 1989: the OLD stop, 1990, is hit -- -1,000.00,
# equity 99,000.00. The stop-out consumes BOTH 1990 and the rejected 2001:
#   bar 2: 2001 again -> consumed ("stopped_out")
#   bar 3: 1990 again -> consumed
#   bar 4: 1985 -> clears it: 0.01 x 99,000 / ((2005 - 1985) x 100) = 0.495
#          -> 0.45 lots, filled at bar 5's open.

ROWS_16 = ["2000", "2000", ("2000", "2005", "1989", "2005"), "2005", "2005", "2005"]
SCRIPT_16 = [("w", "1", "1990"), ("w", "1", "2001"), ("w", "1", "2001"), ("w", "1", "1990"),
             ("w", "1", "1985")]  # fmt: skip


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_out_after_a_rejected_move_consumes_both_targets(mode: PositionMode) -> None:
    bars = _bars(ROWS_16)
    result = _run(mode, SCRIPT_16, bars, sized=True)
    assert _orders(result) == [
        ("buy", D("1.00"), None, D("1990")),
        ("buy", D("0.45"), None, D("1985")),
    ], result.describe()
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("stop_rejected", bars[1].ts_close),
        ("stopped_out", bars[2].ts_close),
        ("stopped_out", bars[3].ts_close),
    ]
