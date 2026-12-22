"""Intent ids name the bar being processed (spec §5.2, v3.14; phase PC.4a).

Two instruments whose bars close at the same instant. The strategy is asked
on every bar, so a target for gold can be decided on gold's bar AND again on
EURUSD's bar, at the same close time. Before v3.14 the id was (strategy,
target symbol, close time, index): both decisions got the same id, the venue
took the second for a retry of the first (§5.2 idempotency) and dropped it.

    gold bar 0 (10:00-10:15): gold 0.10   -> buy 0.10
    EURUSD bar 0 (same close): gold 0.30  -> buy 0.20 more
    gold bar 1 opens at 2000: both fill, 0.30 held

Quantity targets, zero costs, both modes. The script counts its calls, which
a real strategy may not (§2.4); it is never restarted.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from harness import run_backtest

from engine.core.instruments import InstrumentSpec
from engine.core.types import Bar, PositionMode, TargetPosition
from engine.costs.zero import ZeroCostModel

GOLD, EUR = "XAUUSD", "EURUSD"
SPECS = {
    GOLD: InstrumentSpec(
        contract_size=Decimal(100),
        point=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_max=Decimal(10),
    ),
    EUR: InstrumentSpec(
        contract_size=Decimal(100000),
        point=Decimal("0.00001"),
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_max=Decimal(10),
    ),
}
SIZES = {s: spec.contract_size for s, spec in SPECS.items()}
START = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
WIDTH = timedelta(minutes=15)


def _bar(symbol: str, k: int, price: str) -> Bar:
    p = Decimal(price)
    return Bar(
        symbol=symbol,
        ts_open=START + k * WIDTH,
        ts_close=START + (k + 1) * WIDTH,
        open=p,
        high=p,
        low=p,
        close=p,
        volume=Decimal(1),
        is_final=True,
        spread=Decimal(0),
    )


class _GoldByCall:
    """A gold quantity target per strategy call, on whichever bar."""

    warmup_bars = 0

    def __init__(self, lots: list[str | None]) -> None:
        self._lots = lots
        self._calls = 0

    def on_bar(
        self,
        bar: Bar,  # noqa: ARG002 -- the strategy contract's arguments; a script needs none
        features: object,  # noqa: ARG002
        portfolio: object,  # noqa: ARG002
    ) -> list[TargetPosition]:
        index, self._calls = self._calls, self._calls + 1
        lots = self._lots[index] if index < len(self._lots) else None
        if lots is None:
            return []
        return [
            TargetPosition(
                symbol=GOLD,
                quantity=Decimal(lots),
                weight=None,
                stop_price=None,
                take_profit=None,
                reason="scripted",
                confidence=None,
            )
        ]


def _run(mode: PositionMode):
    bars = [
        _bar(GOLD, 0, "2000"),
        _bar(EUR, 0, "1.10000"),
        _bar(GOLD, 1, "2000"),
        _bar(EUR, 1, "1.10000"),
    ]
    return run_backtest(
        bars,
        _GoldByCall(["0.10", "0.30"]),
        position_mode=mode,
        contract_sizes=SIZES,
        instruments=SPECS,
        starting_balance=Decimal("100000.00"),
        cost_model=ZeroCostModel(contract_sizes=SIZES),
    )


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_two_decisions_at_one_close_time_both_reach_the_venue(mode: PositionMode) -> None:
    result = _run(mode)
    assert [(f.symbol, f.quantity) for f in result.fills] == [
        (GOLD, Decimal("0.10")),
        (GOLD, Decimal("0.20")),
    ], result.describe()
    held = sum((p.quantity for p in result.final_positions if p.symbol == GOLD), Decimal(0))
    assert held == Decimal("0.30")
    assert result.unfilled_orders == ()


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_the_two_decisions_have_different_ids_naming_the_processed_bar(mode: PositionMode) -> None:
    first, second = _run(mode).orders
    assert first.client_order_id != second.client_order_id
    assert first.intent_id != second.intent_id
    assert GOLD in first.intent_id
    assert EUR in second.intent_id
