"""Cost model protocol. See docs/trading-engine-architecture.md §2.8 and
Appendix C.

P6: costs are a first-class model, not a constant. Spread, slippage,
commission and financing all come from here, so that the assumptions
behind a backtest's costs can be examined and argued with rather than
being a number buried in the fill logic. Appendix A.1 makes the same point
about why MT5's own Strategy Tester is not used: its fill simulation is a
black box that cannot be inspected or replaced.

Two implementations are required by §2.8. `ZeroCostModel`, for engine
testing only and never for evaluation, and `SpreadAwareCostModel`, with
spread as a function of time-of-day and volatility rather than a constant.
Only the first exists in phase 2; the second is phase 3.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from engine.core.portfolio import Position
from engine.core.types import Bar, Order


class BookSnapshot:
    """Placeholder for order-book depth at the moment of a fill.

    Nothing populates this yet, and every `fill_price` call in phases 2
    and 3 receives `None`. It is named in the §2.8 signature and kept here
    so the signature does not have to change when a venue that offers
    depth arrives. Deliberately empty: inventing fields before there is a
    feed to fill them would be guessing at another system's shape.
    """


class CostModel(Protocol):
    def executable_price(
        self,
        side: Literal["buy", "sell"],
        bar: Bar,
        reference_price: Decimal,
    ) -> Decimal:
        """The price a trade in `side` actually executes at, given a quoted
        reference price on `bar`.

        ADDED IN SPEC v3.8, and the reason is drift. Two separate places
        need the same answer: what a fill costs, and what an open position
        could be closed at. Those are the same question -- "if I traded
        this direction now, at what price?" -- and if each place works it
        out for itself they will disagree eventually, in a way no test
        catches, because both will look locally correct.

        So this is the single rule. `fill_price` is a wrapper over it using
        `bar.open`, and position valuation calls it with `bar.close`, once
        per direction. A long is valued at the price it could SELL at; a
        short at the price it could BUY at. Whether the quoted price is a
        bid or a mid, and how much of the spread each side pays, lives in
        the implementation and nowhere else.

        `reference_price` is passed separately rather than read off `bar`
        because the caller chooses which price is being quoted -- the open
        for a fill, the close for a valuation. `bar` is still needed in
        full: the spread comes from it, and so does the date a zero spread
        is judged against.
        """
        ...

    def fill_price(self, order: Order, bar: Bar, book: BookSnapshot | None) -> Decimal:
        """Model the realistic fill, including spread and market impact.

        `bar` is the bar the fill happens on -- for a market order decided
        at the previous bar's close, that is the bar whose open the order
        is being filled against. The spread used is therefore the FILL
        bar's, never the deciding bar's: the deciding bar's spread is a
        price that was already gone by the time the order existed.
        """
        ...

    def fees(self, order: Order, fill_price: Decimal, opening_quantity: Decimal) -> Decimal:
        """Commission and any per-order charge. Positive means charged.

        SIGNATURE CHANGED IN SPEC v3.12 (position conventions, PC.2).
        `opening_quantity` is the unsigned part of the fill that opens or
        adds to a position; the rest closes. The broker works it out,
        because only the broker knows what the fill traded against. Per-side
        and percentage commission charge every lot; `per_lot_round_turn`
        charges the opening part only, so a close pays nothing and a netting
        flip pays the round turn on its opening part alone.
        """
        ...

    def stop_fill_price(
        self, held: Literal["long", "short"], bar: Bar, stop: Decimal
    ) -> Decimal | None:
        """Spec §2.8, v3.12 amended v3.13 (2026-12-22). None if `bar` does not
        reach `stop`; otherwise the stop's fill price. Every comparison and
        the gap fill use `executable_price` (the corrected spread), never the
        raw bar spread: a long is reached when the executable sell price at
        the low <= stop, a short when the executable buy price (the ask) at
        the high >= stop. Gap: a long whose executable sell at the open is
        already <= stop, or a short whose ASK at the open is already >= stop,
        fills there. Otherwise it fills at the stop itself, which is already
        a closing-side price, so no spread is added again. Then slippage
        against the trader and the grid rounded against the trader. The gap
        rule is UNVERIFIED against the venue."""
        ...

    def loss_per_lot_at_stop(
        self, direction: Literal["long", "short"], bar: Bar, stop: Decimal
    ) -> Decimal | None:
        """Spec §2.8, v3.12 amended v3.13. Money lost by one lot entered at
        `bar`'s close and stopped at `stop`, estimated on `bar` (the DECIDING
        bar): the entry fill by `fill_price`'s rules at the close, the stop
        fill by `stop_fill_price`'s rules without a gap, and both commissions
        (the entry's opening one lot, the exit's opening none). None when the
        stop is already reached at the close -- an entry there would be
        rejected (decision B), so it cannot be sized (operator case 5)."""
        ...

    def financing(
        self,
        position: Position,
        window_start: datetime,
        window_end: datetime,
    ) -> Decimal:
        """Overnight financing for the rollovers in (window_start, window_end].

        SIGNATURE CHANGED IN SPEC v3.9. It used to take a `Bar`, which
        cannot express this question: whether a rollover happened depends
        on where time was BEFORE this bar, and a bar does not know that.
        An explicit half-open window does, and it tiles -- consecutive
        windows cover every instant exactly once, so nothing is charged
        twice and nothing is missed across a weekend or a session gap.

        The returned amount is SIGNED: negative is charged to the account,
        positive is paid to it. Two of this venue's five instruments
        currently credit a short, so a caller that assumed financing is
        always a cost would be wrong today.

        Every rollover decision belongs to the implementation -- when the
        server's day turns, which weekdays are free, which is charged
        three times, whether the position existed yet. The caller supplies
        a window and a position and asks. That division is deliberate: a
        per-bar charge placed in the engine loop once reddened three
        backtests that were using a zero-cost model, because the loop is
        shared by every wiring and the cost model is not.

        `Bar` is deliberately absent. The implemented shapes need rates,
        lots and the instrument's specification, none of which is on a
        bar. MT5's interest-based swap modes would need a price, and
        supporting them would mean changing this signature again -- which
        is honest, since they also need a day-count convention nobody has
        verified.
        """
        ...
