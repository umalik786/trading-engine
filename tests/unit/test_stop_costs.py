"""Tests for the cost model's stop prices (spec §2.8, v3.12 amended v3.13;
phase PC.3).

`stop_fill_price`: whether a bar reaches a held position's stop and where it
fills. `loss_per_lot_at_stop`: the money one lot entered at the deciding
bar's close loses if stopped, costs included -- what the sizer divides the
risk budget by.

Operator rules of 2026-12-22: every comparison uses `executable_price` (the
corrected spread), never the raw bar spread; a short's gap test and gap fill
read the ASK at the open; a fill at the stop itself adds no spread again.

XAUUSD, contract size 100, price grid 0.01, bid-based prices: a sell
executes at the quoted (bid) price, a buy at bid + spread.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from engine.core.instruments import InstrumentSpec
from engine.core.types import Bar
from engine.costs.configured import ConfiguredCostModel
from engine.costs.profile import CostProfile
from engine.costs.zero import ZeroCostModel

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
_TS = datetime(2025, 6, 10, 12, 0, tzinfo=UTC)
D = Decimal


def _model(
    *,
    basis: str = "bid",
    slippage: str = "0",
    commission: str = "0",
    shape: str = "per_lot_per_side",
    fallback: str = "0.50",
) -> ConfiguredCostModel:
    profile = CostProfile.model_validate(
        {
            "profile": "unit-test",
            "price_basis": basis,
            "financing": {"instruments": {SYMBOL: {"shape": "disabled"}}},
            "instruments": {
                SYMBOL: {
                    "commission": {"shape": shape, "value": commission},
                    "slippage": {"shape": "fixed", "value": slippage},
                    "fallback_spread": fallback,
                }
            },
        }
    )
    return ConfiguredCostModel(profile, SPECS)


def _bar(
    *,
    open_: str = "2000.00",
    high: str = "2002.00",
    low: str = "1996.00",
    close: str = "2001.00",
    spread: str = "0.30",
) -> Bar:
    return Bar(
        symbol=SYMBOL,
        ts_open=_TS,
        ts_close=_TS + timedelta(minutes=15),
        open=D(open_),
        high=D(high),
        low=D(low),
        close=D(close),
        volume=D(1),
        is_final=True,
        spread=D(spread),
    )


# --- a long's stop: a sell, triggered on the bid ------------------------------


class TestLongStop:
    STOP = D("1995.00")

    def test_not_reached_is_none(self) -> None:
        assert _model().stop_fill_price("long", _bar(low="1995.01"), self.STOP) is None

    def test_reached_fills_at_the_stop(self) -> None:
        assert _model().stop_fill_price("long", _bar(low="1995.00"), self.STOP) == D("1995.00")

    def test_the_fill_pays_slippage(self) -> None:
        # 1995.00 - 0.05 = 1994.95
        fill = _model(slippage="0.05").stop_fill_price("long", _bar(low="1994.00"), self.STOP)
        assert fill == D("1994.95")

    def test_a_gap_fills_at_the_bid_open(self) -> None:
        bar = _bar(open_="1990.00", high="1991.00", low="1985.00", close="1988.00")
        assert _model().stop_fill_price("long", bar, self.STOP) == D("1990.00")

    def test_a_gap_fill_pays_slippage(self) -> None:
        bar = _bar(open_="1990.00", high="1991.00", low="1985.00", close="1988.00")
        assert _model(slippage="0.05").stop_fill_price("long", bar, self.STOP) == D("1989.95")

    def test_the_trigger_reads_the_executable_price(self) -> None:
        """Mid-based prices: the bid is the quote minus half the spread.
        Low 1995.10 quoted -> bid 1995.10 - 0.15 = 1994.95 <= 1995.00:
        reached, though the quoted low is above the stop."""
        bar = _bar(low="1995.10")
        assert _model(basis="mid").stop_fill_price("long", bar, self.STOP) == D("1995.00")

    def test_slippage_off_the_grid_is_rounded_against_the_trader(self) -> None:
        # 1995.00 - 0.005 = 1994.995 -> down to 1994.99 (a sell rounds down)
        fill = _model(slippage="0.005").stop_fill_price("long", _bar(low="1994.00"), self.STOP)
        assert fill == D("1994.99")


# --- a short's stop: a buy, triggered on the ask -------------------------------


class TestShortStop:
    STOP = D("2005.00")

    def test_not_reached_is_none(self) -> None:
        # ask high = 2004.69 + 0.30 = 2004.99 < 2005.00
        bar = _bar(high="2004.69", close="2004.00")
        assert _model().stop_fill_price("short", bar, self.STOP) is None

    def test_reached_on_the_ask_fills_at_the_stop_without_the_spread_again(self) -> None:
        # ask high = 2004.70 + 0.30 = 2005.00: reached. The stop is already an
        # ask price, so the fill is 2005.00, not 2005.30.
        bar = _bar(high="2004.70", close="2004.00")
        assert _model().stop_fill_price("short", bar, self.STOP) == D("2005.00")

    def test_the_fill_pays_slippage(self) -> None:
        bar = _bar(high="2004.70", close="2004.00")
        assert _model(slippage="0.05").stop_fill_price("short", bar, self.STOP) == D("2005.05")

    def test_the_gap_test_reads_the_ask_at_the_open(self) -> None:
        """Bid open 2004.80 is below the stop; the ASK open, 2004.80 + 0.30 =
        2005.10, is beyond it: a gap, filled at the ask open."""
        bar = _bar(open_="2004.80", high="2006.00", low="2004.50", close="2005.50")
        assert _model().stop_fill_price("short", bar, self.STOP) == D("2005.10")

    def test_a_gap_fills_at_the_ask_open_not_the_bid_open(self) -> None:
        # ask open = 2006.00 + 0.30 = 2006.30
        bar = _bar(open_="2006.00", high="2007.00", low="2005.50", close="2006.50")
        assert _model().stop_fill_price("short", bar, self.STOP) == D("2006.30")

    def test_the_trigger_reads_the_corrected_spread_not_the_raw_bar_spread(self) -> None:
        """The bar records a zero spread, which this profile treats as
        missing: the executable spread is the 0.50 fallback. Ask high =
        2004.60 + 0.50 = 2005.10: reached. The raw bar spread would say
        2004.60 and miss it."""
        bar = _bar(high="2004.60", close="2004.00", spread="0")
        assert _model().stop_fill_price("short", bar, self.STOP) == D("2005.00")

    def test_slippage_off_the_grid_is_rounded_against_the_trader(self) -> None:
        # 2005.00 + 0.005 = 2005.005 -> up to 2005.01 (a buy rounds up)
        bar = _bar(high="2004.70", close="2004.00")
        assert _model(slippage="0.005").stop_fill_price("short", bar, self.STOP) == D("2005.01")


class TestZeroCostStops:
    def test_a_long_stop_reached_fills_at_the_stop(self) -> None:
        assert ZeroCostModel().stop_fill_price("long", _bar(low="1995.00"), D("1995")) == D("1995")

    def test_a_long_gap_fills_at_the_open(self) -> None:
        bar = _bar(open_="1990.00", high="1991.00", low="1985.00", close="1988.00")
        assert ZeroCostModel().stop_fill_price("long", bar, D("1995")) == D("1990.00")

    def test_a_short_stop_reached_fills_at_the_stop(self) -> None:
        bar = _bar(high="2005.00", close="2004.00")
        assert ZeroCostModel().stop_fill_price("short", bar, D("2005")) == D("2005")

    def test_not_reached_is_none(self) -> None:
        assert ZeroCostModel().stop_fill_price("long", _bar(low="1996.00"), D("1995")) is None


# --- the loss per lot at the stop: what the sizer divides by --------------------

# The DECIDING bar: close 2010.00, open 2008.00, spread 0.30.
DECIDING = {"open_": "2008.00", "high": "2011.00", "low": "2007.00", "close": "2010.00"}


class TestLossPerLot:
    def test_a_long_with_slippage_and_per_side_commission(self) -> None:
        """Entry: a buy at the close, 2010.00 + 0.30 spread + 0.05 slippage =
        2010.35. Stop fill: 2000.00 - 0.05 = 1999.95. (2010.35 - 1999.95) x
        100 = 1040.00, plus 3.50 in and 3.50 out = 1047.00."""
        model = _model(slippage="0.05", commission="3.50")
        assert model.loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00")) == D("1047.00")

    def test_a_short_with_slippage_and_per_side_commission(self) -> None:
        """Entry: a sell at the bid close, 2010.00 - 0.05 = 2009.95. Stop
        fill: 2020.00 + 0.05 = 2020.05 (the stop is an ask price: no spread
        added). 10.10 x 100 = 1010.00, plus 7.00 = 1017.00."""
        model = _model(slippage="0.05", commission="3.50")
        assert model.loss_per_lot_at_stop("short", _bar(**DECIDING), D("2020.00")) == D("1017.00")

    def test_a_round_turn_is_counted_once(self) -> None:
        # 1040.00 + 9.00 once (opening part 1 lot in, none out) = 1049.00;
        # charged per side it would be 1058.00.
        model = _model(slippage="0.05", commission="9.00", shape="per_lot_round_turn")
        assert model.loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00")) == D("1049.00")

    def test_a_percentage_is_charged_at_each_fills_price(self) -> None:
        """0.01% of notional. In: 2010.35 x 100 x 0.0001 = 20.1035. Out:
        1999.95 x 100 x 0.0001 = 19.9995. 1040.00 + 40.1030 = 1080.1030."""
        model = _model(slippage="0.05", commission="0.01", shape="pct_notional")
        assert model.loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00")) == D("1080.1030")

    def test_it_uses_the_deciding_bars_close_not_its_open(self) -> None:
        # (2010.00 + 0.30 - 2000.00) x 100 = 1030.00; from the open, 2008.30,
        # it would be 830.00.
        assert _model().loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00")) == D("1030.00")

    def test_none_when_a_shorts_stop_is_already_reached_at_the_close(self) -> None:
        # ask close = 2010.00 + 0.30 = 2010.30 >= 2010.20: an entry would be
        # rejected (decision B), so there is nothing to size (case 5).
        assert _model().loss_per_lot_at_stop("short", _bar(**DECIDING), D("2010.20")) is None

    def test_none_when_a_longs_stop_is_already_reached_at_the_close(self) -> None:
        # Mid prices: bid close = 2010.00 - 0.15 = 2009.85 <= 2009.90.
        model = _model(basis="mid")
        assert model.loss_per_lot_at_stop("long", _bar(**DECIDING), D("2009.90")) is None


class TestZeroCostLossPerLot:
    def test_the_raw_distance_times_the_contract_size(self) -> None:
        model = ZeroCostModel(contract_sizes={SYMBOL: D(100)})
        # (2010.00 - 2000.00) x 100 = 1000.00; (2020.00 - 2010.00) x 100 = 1000.00
        assert model.loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00")) == D("1000.00")
        assert model.loss_per_lot_at_stop("short", _bar(**DECIDING), D("2020.00")) == D("1000.00")

    def test_without_contract_sizes_it_refuses(self) -> None:
        with pytest.raises(KeyError, match="contract size"):
            ZeroCostModel().loss_per_lot_at_stop("long", _bar(**DECIDING), D("2000.00"))
