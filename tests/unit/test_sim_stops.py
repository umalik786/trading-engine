"""SimBroker executes stops (spec §2.7, v3.12 amended v3.13; phase PC.3).

The stop lives on the position, at the venue, as on MT5's server: attached
when the opening order fills, moved with `modify_stop`, executed after each
bar's fills at the price `CostModel.stop_fill_price` gives, and reported as a
fill with trigger "stop_loss". Rejections the venue makes for market reasons
-- an entry whose stop is already reached when it would fill (decision B), a
stop moved beyond the current price (case 4) -- are RECORDED, not raised.

XAUUSD, contract size 100, bid-based prices with a 0.30 spread, commission
3.50 per lot per side, no slippage.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from engine.brokers.sim import SimBroker, SimRejectionError
from engine.core.instruments import InstrumentSpec
from engine.core.portfolio import Portfolio
from engine.core.types import Bar, Order, PositionMode
from engine.costs.configured import ConfiguredCostModel
from engine.costs.profile import CostProfile

SYMBOL = "XAUUSD"
SPECS = {
    SYMBOL: InstrumentSpec(
        contract_size=Decimal(100),
        point=Decimal("0.01"),
        quote_currency="USD",
        volume_min=Decimal("0.01"),
        volume_step=Decimal("0.01"),
        volume_max=Decimal(100),
    )
}
_T0 = datetime(2025, 6, 10, 12, 0, tzinfo=UTC)
_W = timedelta(minutes=15)
D = Decimal


def _model(shape: str = "per_lot_per_side", value: str = "3.50") -> ConfiguredCostModel:
    profile = CostProfile.model_validate(
        {
            "profile": "unit-test",
            "price_basis": "bid",
            "financing": {"instruments": {SYMBOL: {"shape": "disabled"}}},
            "instruments": {
                SYMBOL: {
                    "commission": {"shape": shape, "value": value},
                    "slippage": {"shape": "fixed", "value": "0"},
                    "fallback_spread": "0.50",
                }
            },
        }
    )
    return ConfiguredCostModel(profile, SPECS)


def _broker(
    mode: PositionMode = "hedging", model: ConfiguredCostModel | None = None
) -> tuple[SimBroker, Portfolio]:
    portfolio = Portfolio(
        starting_balance=D(0), contract_sizes={SYMBOL: D(100)}, position_mode=mode
    )
    broker = SimBroker(cost_model=model or _model(), portfolio=portfolio, position_mode=mode)
    return broker, portfolio


def _bar(  # noqa: PLR0913 -- one keyword per bar field a test varies
    k: int,
    *,
    open_: str = "2000.00",
    high: str | None = None,
    low: str | None = None,
    close: str | None = None,
    spread: str = "0.30",
) -> Bar:
    o = D(open_)
    c = D(close) if close else o
    return Bar(
        symbol=SYMBOL,
        ts_open=_T0 + k * _W,
        ts_close=_T0 + (k + 1) * _W,
        open=o,
        high=D(high) if high else max(o, c),
        low=D(low) if low else min(o, c),
        close=c,
        volume=D(1),
        is_final=True,
        spread=D(spread),
    )


def _order(
    side: str, lots: str, n: int, *, stop: str | None = None, closes: str | None = None
) -> Order:
    return Order(
        client_order_id=f"c-{n}",
        symbol=SYMBOL,
        side=side,  # type: ignore[arg-type]
        quantity=D(lots),
        order_type="market",
        limit_price=None,
        stop_price=None,
        intent_id=f"i-{n}",
        closes_ticket=closes,
        stop_loss=D(stop) if stop else None,
    )


def _long_with_stop(
    mode: PositionMode = "hedging", stop: str = "1990.00", model=None
) -> tuple[SimBroker, Portfolio]:
    """0.10 lots long, filled at bar 1's open (2000.00 bid -> 2000.30 ask),
    with `stop` attached."""
    broker, portfolio = _broker(mode, model)
    broker.submit(_order("buy", "0.10", 0, stop=stop))
    broker.fill_pending(_bar(1))
    broker.execute_stops(_bar(1))
    return broker, portfolio


class TestAttachAndExecute:
    def test_an_opening_orders_stop_is_attached_to_its_ticket(self) -> None:
        broker, _ = _long_with_stop()
        (position,) = broker.positions()
        assert position.stop_loss == D("1990.00")

    def test_a_reached_stop_closes_the_ticket(self) -> None:
        broker, portfolio = _long_with_stop()
        bar = _bar(2, open_="1998.00", low="1989.00")
        (fill,) = broker.execute_stops(bar)
        assert (fill.ticket, fill.quantity, fill.price, fill.trigger) == (
            "1",
            D("-0.10"),
            D("1990.00"),
            "stop_loss",
        )
        assert portfolio.tickets(SYMBOL) == []

    def test_a_stop_fill_is_stamped_with_the_bars_open(self) -> None:
        """The time inside the bar is unknown; the open is recorded, an
        approximation (operator addition 7)."""
        broker, _ = _long_with_stop()
        bar = _bar(2, open_="1998.00", low="1989.00")
        (fill,) = broker.execute_stops(bar)
        assert fill.ts == bar.ts_open

    def test_a_stop_fill_pays_the_commission_of_a_close(self) -> None:
        broker, _ = _long_with_stop()
        (fill,) = broker.execute_stops(_bar(2, open_="1998.00", low="1989.00"))
        assert fill.fees == D("0.35")  # 0.10 x 3.50, per side

    def test_a_stop_fill_pays_no_round_turn(self) -> None:
        """A round turn was paid on the way in; the stop opens nothing."""
        broker, _ = _long_with_stop(model=_model("per_lot_round_turn", "7.00"))
        (fill,) = broker.execute_stops(_bar(2, open_="1998.00", low="1989.00"))
        assert fill.fees == D(0)

    def test_a_stop_reached_on_the_fill_bar_is_executed_on_that_bar(self) -> None:
        broker, portfolio = _broker()
        broker.submit(_order("buy", "0.10", 0, stop="1990.00"))
        bar = _bar(1, open_="2000.00", low="1989.00", close="1995.00")
        broker.fill_pending(bar)
        (fill,) = broker.execute_stops(bar)
        assert (fill.price, fill.trigger) == (D("1990.00"), "stop_loss")
        assert portfolio.tickets(SYMBOL) == []

    def test_a_stop_not_reached_does_nothing(self) -> None:
        broker, portfolio = _long_with_stop()
        assert broker.execute_stops(_bar(2, open_="1998.00", low="1990.01")) == []
        assert portfolio.position_quantity(SYMBOL) == D("0.10")

    def test_one_stop_closes_every_ticket_as_its_own_fill_oldest_first(self) -> None:
        broker, portfolio = _broker()
        broker.submit(_order("buy", "0.10", 0, stop="1990.00"))
        broker.submit(_order("buy", "0.20", 1, stop="1990.00"))
        broker.fill_pending(_bar(1))
        fills = broker.execute_stops(_bar(2, open_="1998.00", low="1989.00"))
        assert [(f.ticket, f.quantity, f.price, f.fees) for f in fills] == [
            ("1", D("-0.10"), D("1990.00"), D("0.35")),
            ("2", D("-0.20"), D("1990.00"), D("0.70")),
        ]
        assert portfolio.tickets(SYMBOL) == []


class TestModifyStop:
    def test_a_modified_stop_is_the_one_executed(self) -> None:
        broker, portfolio = _long_with_stop()
        broker.modify_stop("1", D("1985.00"))
        assert broker.execute_stops(_bar(2, open_="1998.00", low="1989.00")) == []
        assert broker.positions()[0].stop_loss == D("1985.00")
        assert portfolio.position_quantity(SYMBOL) == D("0.10")

    def test_a_long_stop_moved_beyond_the_current_bid_is_rejected_and_the_old_kept(self) -> None:
        """Last bar's bid close is 2000.00; a long's stop at or above it would
        be hit at once. MT5 rejects such a modify (UNVERIFIED): recorded,
        not raised, and the old stop stays in force."""
        broker, _ = _long_with_stop()
        broker.modify_stop("1", D("2000.00"))
        (rejection,) = broker.rejections()
        assert (rejection.kind, rejection.ticket, rejection.stop_loss) == (
            "stop_change_beyond_price",
            "1",
            D("2000.00"),
        )
        assert broker.positions()[0].stop_loss == D("1990.00")

    def test_a_short_stop_moved_beyond_the_current_ask_is_rejected(self) -> None:
        """Ask close = 2000.00 + 0.30 = 2000.30; a short's stop at or below it
        is rejected."""
        broker, _ = _broker()
        broker.submit(_order("sell", "0.10", 0, stop="2010.00"))
        broker.fill_pending(_bar(1))
        broker.execute_stops(_bar(1))
        broker.modify_stop("1", D("2000.30"))
        assert [r.kind for r in broker.rejections()] == ["stop_change_beyond_price"]
        assert broker.positions()[0].stop_loss == D("2010.00")

    def test_modifying_a_ticket_that_is_not_open_is_an_engine_error(self) -> None:
        broker, _ = _long_with_stop()
        with pytest.raises(SimRejectionError, match="not open"):
            broker.modify_stop("9", D("1985.00"))


class TestEntryWithItsStopAlreadyReached:
    """Decision B (2026-12-22), UNVERIFIED against the venue: an opening
    order whose stop is already reached at the price it would fill at is
    rejected -- no fill, no position -- and the rejection recorded."""

    def test_a_long_whose_stop_is_at_or_above_the_bid_open_is_rejected(self) -> None:
        broker, portfolio = _broker()
        broker.submit(_order("buy", "0.10", 0, stop="2000.50"))
        assert broker.fill_pending(_bar(1, open_="2000.00")) == []
        (rejection,) = broker.rejections()
        assert (rejection.kind, rejection.client_order_id) == ("entry_stop_reached", "c-0")
        assert portfolio.tickets(SYMBOL) == []
        assert broker.pending_orders() == []

    def test_a_short_is_judged_on_the_ask_not_the_bid(self) -> None:
        """Bid open 2000.00 is below the 2000.20 stop; the ASK open, 2000.30,
        is beyond it: rejected."""
        broker, portfolio = _broker()
        broker.submit(_order("sell", "0.10", 0, stop="2000.20"))
        assert broker.fill_pending(_bar(1, open_="2000.00")) == []
        assert [r.kind for r in broker.rejections()] == ["entry_stop_reached"]
        assert portfolio.tickets(SYMBOL) == []

    def test_a_stop_on_the_right_side_fills(self) -> None:
        broker, _ = _broker()
        broker.submit(_order("buy", "0.10", 0, stop="1999.00"))
        assert len(broker.fill_pending(_bar(1, open_="2000.00"))) == 1
        assert broker.rejections() == []


class TestNettingStops:
    def test_an_adds_stop_becomes_the_positions_one_stop(self) -> None:
        broker, _ = _long_with_stop("netting")
        broker.submit(_order("buy", "0.10", 1, stop="1992.00"))
        broker.fill_pending(_bar(2))
        (position,) = broker.positions()
        assert (position.quantity, position.stop_loss) == (D("0.20"), D("1992.00"))

    def test_a_rejected_add_leaves_the_held_lots_and_their_stop(self) -> None:
        broker, _ = _long_with_stop("netting")
        broker.submit(_order("buy", "0.10", 1, stop="2001.00"))
        assert broker.fill_pending(_bar(2, open_="2000.00")) == []
        (position,) = broker.positions()
        assert (position.quantity, position.stop_loss) == (D("0.10"), D("1990.00"))

    def test_the_stop_closes_the_whole_position_as_one_fill(self) -> None:
        broker, portfolio = _long_with_stop("netting")
        broker.submit(_order("buy", "0.20", 1, stop="1990.00"))
        broker.fill_pending(_bar(2))
        (fill,) = broker.execute_stops(_bar(3, open_="1998.00", low="1989.00"))
        assert (fill.ticket, fill.quantity, fill.trigger) == (SYMBOL, D("-0.30"), "stop_loss")
        assert portfolio.tickets(SYMBOL) == []


# --- two instruments (operator, 2026-12-22): a bar for one symbol never -------
# triggers, fills or moves another symbol's stop. Gold and EURUSD, so an
# unfiltered check would fire: every EURUSD price (about 1.10) is far below a
# gold long's stop at 1990.

EUR = "EURUSD"
TWO_SPECS = {
    **SPECS,
    EUR: InstrumentSpec(
        contract_size=D(100000),
        point=D("0.00001"),
        quote_currency="USD",
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        volume_max=D(100),
    ),
}


def _two_model() -> ConfiguredCostModel:
    leg = {
        "commission": {"shape": "per_lot_per_side", "value": "0"},
        "slippage": {"shape": "fixed", "value": "0"},
        "fallback_spread": "0.00010",
    }
    profile = CostProfile.model_validate(
        {
            "profile": "unit-test",
            "price_basis": "bid",
            "financing": {
                "instruments": {SYMBOL: {"shape": "disabled"}, EUR: {"shape": "disabled"}}
            },
            "instruments": {SYMBOL: {**leg, "fallback_spread": "0.50"}, EUR: leg},
        }
    )
    return ConfiguredCostModel(profile, TWO_SPECS)


def _eur_bar(k: int, low: str = "1.10000", close: str = "1.10000") -> Bar:
    return Bar(
        symbol=EUR,
        ts_open=_T0 + k * _W,
        ts_close=_T0 + (k + 1) * _W,
        open=D("1.10000"),
        high=D("1.10000"),
        low=D(low),
        close=D(close),
        volume=D(1),
        is_final=True,
        spread=D("0.00010"),
    )


def _two_broker(mode: PositionMode) -> tuple[SimBroker, Portfolio]:
    portfolio = Portfolio(
        starting_balance=D(0),
        contract_sizes={SYMBOL: D(100), EUR: D(100000)},
        position_mode=mode,
    )
    broker = SimBroker(cost_model=_two_model(), portfolio=portfolio, position_mode=mode)
    gold = _order("buy", "0.10", 0, stop="1990.00")
    eur = Order(
        client_order_id="c-eur",
        symbol=EUR,
        side="buy",
        quantity=D("0.10"),
        order_type="market",
        limit_price=None,
        stop_price=None,
        intent_id="i-eur",
        stop_loss=D("1.09000"),
    )
    broker.submit(gold)
    broker.submit(eur)
    broker.fill_pending(_bar(1))
    broker.execute_stops(_bar(1))
    broker.fill_pending(_eur_bar(1))
    broker.execute_stops(_eur_bar(1))
    return broker, portfolio


@pytest.mark.parametrize("mode", ["hedging", "netting"])
class TestTwoInstruments:
    def test_a_bar_fills_only_its_own_symbols_orders(self, mode: PositionMode) -> None:
        portfolio = Portfolio(
            starting_balance=D(0),
            contract_sizes={SYMBOL: D(100), EUR: D(100000)},
            position_mode=mode,
        )
        broker = SimBroker(cost_model=_two_model(), portfolio=portfolio, position_mode=mode)
        broker.submit(_order("buy", "0.10", 0, stop="1990.00"))
        assert broker.fill_pending(_eur_bar(1)) == []
        assert [o.symbol for o in broker.pending_orders()] == [SYMBOL]

    def test_a_eurusd_bar_stops_eurusd_and_never_gold(self, mode: PositionMode) -> None:
        broker, portfolio = _two_broker(mode)
        fills = broker.execute_stops(_eur_bar(2, low="1.08000", close="1.08500"))
        assert [(f.symbol, f.trigger) for f in fills] == [(EUR, "stop_loss")]
        assert portfolio.position_quantity(SYMBOL) == D("0.10")
        assert portfolio.position_quantity(EUR) == D(0)

    def test_a_gold_bar_never_stops_eurusd(self, mode: PositionMode) -> None:
        broker, portfolio = _two_broker(mode)
        assert broker.execute_stops(_bar(2, open_="1998.00", low="1995.00")) == []
        assert portfolio.position_quantity(EUR) == D("0.10")

    def test_a_stop_move_is_judged_on_its_own_symbols_last_bar(self, mode: PositionMode) -> None:
        """The last bar seen is EURUSD's (close 1.10). Judged against it, a
        gold long's stop of 1995 would be 'beyond the price' and rejected;
        against gold's own last bid, 2000.00, it is fine."""
        broker, _ = _two_broker(mode)
        gold_ticket = next(p.ticket for p in broker.positions() if p.symbol == SYMBOL)
        broker.modify_stop(gold_ticket, D("1995.00"))
        assert broker.rejections() == []
        stops = {p.symbol: p.stop_loss for p in broker.positions()}
        assert stops == {SYMBOL: D("1995.00"), EUR: D("1.09000")}
