"""The stop rule, once (spec §2.8, v3.13; phase PC.3).

Every cost model answers "is this stop reached?" and "where does it fill
before slippage?" the same way, through its OWN `executable_price`: a long's
stop closes by selling (the bid side), a short's by buying (the ask). Kept
here, outside any one model, so `ZeroCostModel` and `ConfiguredCostModel`
cannot drift into two rules -- the same reasoning that made
`executable_price` a single rule in v3.8.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from engine.core.types import Bar
from engine.costs.base import CostModel


def reached_at(
    model: CostModel, held: Literal["long", "short"], bar: Bar, reference: Decimal, stop: Decimal
) -> bool:
    """Whether a `held` position's stop is reached at the quoted price
    `reference` on `bar`, judged at the EXECUTABLE price of the order that
    would close it: a long sells (the bid side), a short buys (the ask).
    Shared by the cost models so the rule exists once (spec §2.8, v3.13)."""
    if held == "long":
        return model.executable_price("sell", bar, reference) <= stop
    return model.executable_price("buy", bar, reference) >= stop


def stop_base(
    model: CostModel, held: Literal["long", "short"], bar: Bar, stop: Decimal
) -> Decimal | None:
    """The price a stop fills at on `bar` before slippage, or None if the
    bar does not reach it. A gap -- the stop already reached at the open --
    fills at the executable price at the open (a short: the ASK open);
    otherwise at the stop itself, with no spread added again."""
    if reached_at(model, held, bar, bar.open, stop):
        side: Literal["buy", "sell"] = "sell" if held == "long" else "buy"
        return model.executable_price(side, bar, bar.open)
    extreme = bar.low if held == "long" else bar.high
    if reached_at(model, held, bar, extreme, stop):
        return stop
    return None
