"""Tests for the position book's order plans (spec v3.12, §2.10; PC.1).

Each plan is written as (side, lots, ticket closed) in submission order;
`None` means the order opens. The hedging book used throughout holds two
long tickets in XAUUSD: "1", 0.30 lots, opened first, and "2", 0.20 lots,
opened an hour later -- 0.50 lots in all.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from engine.core.portfolio import Portfolio
from engine.core.positions import PlanError, PositionBook, StopRemovalRefusedError
from engine.core.types import Fill, Order, PositionMode, TargetPosition

SYMBOL = "XAUUSD"
_TS = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
INTENT = "Scripted:XAUUSD:2026-01-05T13:00:00+00:00:0"


def _fill(quantity: str, ticket: str, ts: datetime) -> Fill:
    return Fill(
        order_id="o",
        client_order_id="c",
        symbol=SYMBOL,
        quantity=Decimal(quantity),
        price=Decimal("2000.00"),
        fees=Decimal(0),
        ts=ts,
        ticket=ticket,
    )


def _book(mode: PositionMode, *held: tuple[str, str]) -> PositionBook:
    """`held`: (signed lots, ticket) per opening fill, oldest first, an
    hour apart. Under netting every ticket is the symbol."""
    portfolio = Portfolio(
        starting_balance=Decimal(0), contract_sizes={SYMBOL: Decimal(100)}, position_mode=mode
    )
    for hour, (lots, ticket) in enumerate(held):
        portfolio.apply_fill(
            _fill(lots, SYMBOL if mode == "netting" else ticket, _TS + timedelta(hours=hour))
        )
    return PositionBook(portfolio, mode)


def _two_longs() -> PositionBook:
    return _book("hedging", ("0.30", "1"), ("0.20", "2"))


def _pending(side: str, lots: str, closes: str | None = None, n: int = 0) -> Order:
    return Order(
        client_order_id=f"earlier:{n}",
        symbol=SYMBOL,
        side=side,  # type: ignore[arg-type]
        quantity=Decimal(lots),
        order_type="market",
        limit_price=None,
        stop_price=None,
        intent_id="earlier",
        closes_ticket=closes,
    )


def _plan(book: PositionBook, target: str, pending: Sequence[Order] = ()) -> list[tuple]:
    orders = book.plan(SYMBOL, Decimal(target), pending_orders=pending, intent_id=INTENT)
    return [(o.side, o.quantity, o.closes_ticket) for o in orders]


D = Decimal


class TestNetting:
    def test_from_flat_one_order(self) -> None:
        assert _plan(_book("netting"), "0.50") == [("buy", D("0.50"), None)]

    def test_an_increase_is_one_order_for_the_difference(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan(book, "0.80") == [("buy", D("0.30"), None)]

    def test_a_reduction_is_one_order_for_the_difference(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan(book, "0.10") == [("sell", D("0.40"), None)]

    def test_a_flip_is_two_orders_close_then_open(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        # 0.50 long to 0.20 short: sell 0.50, then sell 0.20 (v3.16, decision C;
        # until then one order of 0.70 through zero)
        assert _plan(book, "-0.20") == [("sell", D("0.50"), None), ("sell", D("0.20"), None)]

    def test_already_there_plans_nothing(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan(book, "0.50") == []

    def test_a_pending_order_counts_as_held(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan(book, "0", [_pending("sell", "0.50")]) == []


class TestHedging:
    def test_from_flat_one_opening_order(self) -> None:
        assert _plan(_book("hedging"), "0.50") == [("buy", D("0.50"), None)]

    def test_an_increase_opens_a_new_ticket_for_the_difference(self) -> None:
        assert _plan(_two_longs(), "0.80") == [("buy", D("0.30"), None)]

    def test_a_reduction_closes_oldest_first_the_last_one_partly(self) -> None:
        # 0.50 to 0.10: close 0.40 -- all of ticket 1 (0.30), then 0.10 of ticket 2
        assert _plan(_two_longs(), "0.10") == [
            ("sell", D("0.30"), "1"),
            ("sell", D("0.10"), "2"),
        ]

    def test_a_small_reduction_takes_part_of_the_oldest_ticket_only(self) -> None:
        assert _plan(_two_longs(), "0.40") == [("sell", D("0.10"), "1")]

    def test_to_flat_closes_every_ticket(self) -> None:
        assert _plan(_two_longs(), "0") == [
            ("sell", D("0.30"), "1"),
            ("sell", D("0.20"), "2"),
        ]

    def test_a_flip_closes_every_ticket_then_opens_the_other_way(self) -> None:
        assert _plan(_two_longs(), "-0.20") == [
            ("sell", D("0.30"), "1"),
            ("sell", D("0.20"), "2"),
            ("sell", D("0.20"), None),
        ]

    def test_a_short_book_is_reduced_by_buys_naming_its_tickets(self) -> None:
        book = _book("hedging", ("-0.30", "1"), ("-0.20", "2"))
        assert _plan(book, "-0.10") == [
            ("buy", D("0.30"), "1"),
            ("buy", D("0.10"), "2"),
        ]

    def test_already_there_plans_nothing(self) -> None:
        assert _plan(_two_longs(), "0.50") == []

    def test_a_pending_close_uses_up_its_ticket(self) -> None:
        """Ticket 1 is already being closed, so the 0.20 held-and-committed
        is ticket 2; reducing to 0.10 closes 0.10 of ticket 2."""
        pending = [_pending("sell", "0.30", closes="1")]
        assert _plan(_two_longs(), "0.10", pending) == [("sell", D("0.10"), "2")]

    def test_a_pending_opening_order_counts_as_committed(self) -> None:
        pending = [_pending("buy", "0.20")]
        assert _plan(_two_longs(), "0.70", pending) == []

    def test_a_reduction_into_lots_not_yet_filled_is_refused(self) -> None:
        """0.50 held plus 0.20 ordered, target 0.10: closing 0.60 would
        need 0.10 of lots that have no ticket yet. Refused, not guessed."""
        with pytest.raises(PlanError, match="no ticket"):
            _plan(_two_longs(), "0.10", [_pending("buy", "0.20")])


class TestPlanIdentifiers:
    def test_every_order_of_one_intent_shares_its_intent_id(self) -> None:
        orders = _two_longs().plan(SYMBOL, Decimal("-0.20"), pending_orders=(), intent_id=INTENT)
        assert {o.intent_id for o in orders} == {INTENT}

    def test_client_order_ids_count_the_orders_in_plan_order(self) -> None:
        orders = _two_longs().plan(SYMBOL, Decimal("-0.20"), pending_orders=(), intent_id=INTENT)
        assert [o.client_order_id for o in orders] == [
            f"{INTENT}:0",
            f"{INTENT}:1",
            f"{INTENT}:2",
        ]

    def test_plans_are_market_orders_for_the_symbol(self) -> None:
        orders = _two_longs().plan(SYMBOL, Decimal("0"), pending_orders=(), intent_id=INTENT)
        assert {(o.symbol, o.order_type) for o in orders} == {(SYMBOL, "market")}


class TestBook:
    @pytest.mark.parametrize("mode", ["netting", "hedging"])
    def test_net_quantity_is_the_signed_total_under_either_mode(self, mode: PositionMode) -> None:
        book = _book(mode, ("0.30", "1"), ("0.20", "2"))
        assert book.net_quantity(SYMBOL) == Decimal("0.50")

    def test_the_book_and_the_ledger_must_agree_on_the_mode(self) -> None:
        portfolio = Portfolio(
            starting_balance=Decimal(0),
            contract_sizes={SYMBOL: Decimal(100)},
            position_mode="hedging",
        )
        with pytest.raises(ValueError, match="position mode"):
            PositionBook(portfolio, "netting")


# --- rebalancing (decision 2; spec §2.10; phase PC.2) -------------------------


def _weight_target(weight: str, stop: str | None = None, reason: str = "r") -> TargetPosition:
    return TargetPosition(
        symbol=SYMBOL,
        quantity=None,
        weight=Decimal(weight),
        stop_price=Decimal(stop) if stop else None,
        take_profit=None,
        reason=reason,
        confidence=None,
    )


def _quantity_target(lots: str) -> TargetPosition:
    return TargetPosition(
        symbol=SYMBOL,
        quantity=Decimal(lots),
        weight=None,
        stop_price=None,
        take_profit=None,
        reason="r",
        confidence=None,
    )


class TestRebalancing:
    """A weight target identical to the one that sized the position -- same
    weight, same stop -- is held while anything is held or ordered; any
    change is re-sized. A quantity target always plans the difference."""

    def test_nothing_recorded_is_not_held(self) -> None:
        assert _two_longs().holds(_weight_target("1"), Decimal("0.50")) is False

    def test_the_identical_target_is_held(self) -> None:
        book = _two_longs()
        book.record_sizing(_weight_target("1", stop="1990"))
        assert book.holds(_weight_target("1", stop="1990"), Decimal("0.50")) is True

    def test_only_weight_and_stop_count_toward_identical(self) -> None:
        book = _two_longs()
        book.record_sizing(_weight_target("1", reason="first"))
        assert book.holds(_weight_target("1", reason="restated"), Decimal("0.50")) is True

    def test_a_changed_weight_in_the_same_direction_is_resized(self) -> None:
        book = _two_longs()
        book.record_sizing(_weight_target("1"))
        assert book.holds(_weight_target("0.5"), Decimal("0.50")) is False

    def test_a_changed_stop_is_resized(self) -> None:
        book = _two_longs()
        book.record_sizing(_weight_target("1", stop="1990"))
        assert book.holds(_weight_target("1", stop="1980"), Decimal("0.50")) is False

    def test_the_identical_target_over_nothing_committed_is_sized_again(self) -> None:
        """A target that sized to nothing (below the volume minimum, say) is
        asked again on the next bar, as before PC.2: equity may have grown.
        (A stop-out is different: it consumes its target, PC.3.)"""
        book = _book("hedging")
        book.record_sizing(_weight_target("1"))
        assert book.holds(_weight_target("1"), Decimal(0)) is False

    def test_a_quantity_target_is_never_held(self) -> None:
        book = _two_longs()
        book.record_sizing(_quantity_target("0.50"))
        assert book.holds(_quantity_target("0.50"), Decimal("0.50")) is False

    def test_the_record_is_per_symbol(self) -> None:
        book = _two_longs()
        book.record_sizing(_weight_target("1"))
        other = TargetPosition(
            symbol="EURUSD",
            quantity=None,
            weight=Decimal(1),
            stop_price=None,
            take_profit=None,
            reason="r",
            confidence=None,
        )
        assert book.holds(other, Decimal("0.50")) is False


# --- stops: assess, consume, and stops on planned orders (PC.3) ---------------


def _stop_target(
    weight: str, stop: str | None, *, take_profit: str | None = None
) -> TargetPosition:
    return TargetPosition(
        symbol=SYMBOL,
        quantity=None,
        weight=Decimal(weight),
        stop_price=Decimal(stop) if stop else None,
        take_profit=Decimal(take_profit) if take_profit else None,
        reason="r",
        confidence=None,
    )


def _qty_stop_target(lots: str, stop: str | None) -> TargetPosition:
    return TargetPosition(
        symbol=SYMBOL,
        quantity=Decimal(lots),
        weight=None,
        stop_price=Decimal(stop) if stop else None,
        take_profit=None,
        reason="r",
        confidence=None,
    )


def _two_shorts() -> PositionBook:
    return _book("hedging", ("-0.30", "1"), ("-0.20", "2"))


def _assess(book: PositionBook, target: TargetPosition, committed: str, pending: bool = False):
    return book.assess(target, Decimal(committed), opening_pending=pending)


class TestAssess:
    """What the engine does with a target before asking the sizer (spec
    §2.10, v3.13). "held": nothing. "consumed": nothing, a `stopped_out`
    note. "tighten": move every ticket's stop, keep the lots. "reduce_only":
    size, never above what is held, then move the stops. "size": size and
    plan the difference."""

    def test_a_take_profit_is_refused_until_phase_6(self) -> None:
        with pytest.raises(ValueError, match="take-profit"):
            _assess(_book("hedging"), _stop_target("1", "1990", take_profit="2050"), "0")

    def test_nothing_recorded_is_sized(self) -> None:
        assert _assess(_book("hedging"), _stop_target("1", "1990"), "0") == "size"

    def test_the_identical_target_is_held(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        assert _assess(book, _stop_target("1", "1990"), "0.50") == "held"

    def test_a_weight_change_without_stops_is_sized(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("0.5", None))
        assert _assess(book, _stop_target("0.8", None), "0.50") == "size"

    def test_a_long_stop_raised_is_tightened(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        assert _assess(book, _stop_target("1", "1995"), "0.50") == "tighten"

    def test_a_short_stop_lowered_is_tightened(self) -> None:
        book = _two_shorts()
        book.record_sizing(_stop_target("-1", "2010"))
        assert _assess(book, _stop_target("-1", "2005"), "-0.50") == "tighten"

    def test_a_long_stop_lowered_is_widened_reduce_only(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        assert _assess(book, _stop_target("1", "1980"), "0.50") == "reduce_only"

    def test_a_short_stop_raised_is_widened_reduce_only(self) -> None:
        book = _two_shorts()
        book.record_sizing(_stop_target("-1", "2010"))
        assert _assess(book, _stop_target("-1", "2020"), "-0.50") == "reduce_only"

    def test_a_stop_added_to_a_position_without_one_is_reduce_only(self) -> None:
        """Addition 6: attach, re-size, only ever reduce -- whatever the old
        weight (a stop target's weight is +-1, 3c.3 decision C)."""
        book = _two_longs()
        book.record_sizing(_stop_target("0.5", None))
        assert _assess(book, _stop_target("1", "1990"), "0.50") == "reduce_only"

    def test_removing_a_stop_is_refused(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        with pytest.raises(StopRemovalRefusedError):
            _assess(book, _stop_target("0.5", None), "0.50")

    def test_a_stop_change_while_an_opening_order_is_unfilled_is_refused(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        with pytest.raises(PlanError, match="unfilled"):
            _assess(book, _stop_target("1", "1995"), "0.50", pending=True)

    def test_a_change_of_direction_is_sized(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        assert _assess(book, _stop_target("-1", "2010"), "0.50") == "size"

    def test_a_quantity_target_with_a_changed_stop_is_sized(self) -> None:
        """The quantity sets the lots, so it may increase; the engine moves
        every ticket's stop when the decision is made (operator, 2026-12-22)."""
        book = _two_longs()
        book.record_sizing(_qty_stop_target("0.50", "1990"))
        assert _assess(book, _qty_stop_target("0.80", "1985"), "0.50") == "size"

    def test_a_quantity_target_removing_its_stop_is_refused(self) -> None:
        book = _two_longs()
        book.record_sizing(_qty_stop_target("0.50", "1990"))
        with pytest.raises(StopRemovalRefusedError):
            _assess(book, _qty_stop_target("0.50", None), "0.50")

    def test_the_stop_in_force_is_the_last_one_recorded(self) -> None:
        book = _two_longs()
        assert book.stop_in_force(SYMBOL) is None
        book.record_sizing(_qty_stop_target("0.50", "1990"))
        assert book.stop_in_force(SYMBOL) == Decimal("1990")


class TestConsume:
    """Decision 4 and decision B: a stop-out, or a rejected entry, consumes
    its target. Identical means symbol, direction and stop (case 2, not
    weight); anything with another direction or stop clears it (case 3)."""

    def test_the_consumed_target_is_not_sized_again(self) -> None:
        book = _book("hedging")
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("1", "1990"), "0") == "consumed"

    def test_identical_means_direction_and_stop_not_size(self) -> None:
        book = _book("hedging")
        book.consume(_qty_stop_target("0.30", "1990"), by="stop_out")
        assert _assess(book, _qty_stop_target("0.50", "1990"), "0") == "consumed"

    def test_consumed_with_lots_still_held_means_no_new_orders(self) -> None:
        """Addition 4: after a rejected add the held lots stay held."""
        book = _two_longs()
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("1", "1990"), "0.50") == "consumed"

    def test_a_changed_stop_clears_it(self) -> None:
        book = _book("hedging")
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("1", "1985"), "0") == "size"
        assert _assess(book, _stop_target("1", "1990"), "0") == "size"

    def test_a_flat_target_clears_it(self) -> None:
        book = _book("hedging")
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("0", None), "0") == "size"
        assert _assess(book, _stop_target("1", "1990"), "0") == "size"

    def test_the_book_says_why_a_target_was_consumed(self) -> None:
        """So the engine can write "stopped_out" after a real stop-out and
        "entry_rejected" after a decision-B rejection (operator, 2026-12-22)."""
        book = _book("hedging")
        assert book.consumed_by(SYMBOL) is None
        book.consume(_stop_target("1", "1990"), by="rejected_entry")
        assert book.consumed_by(SYMBOL) == "rejected_entry"
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert book.consumed_by(SYMBOL) == "stop_out"

    def test_a_change_of_direction_clears_it(self) -> None:
        book = _book("hedging")
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("-1", "2010"), "0") == "size"
        assert _assess(book, _stop_target("1", "1990"), "0") == "size"


def _plan_stops(book: PositionBook, target: str, stop: str | None) -> list[tuple]:
    orders = book.plan(
        SYMBOL,
        Decimal(target),
        pending_orders=(),
        intent_id=INTENT,
        stop_loss=Decimal(stop) if stop else None,
    )
    return [(o.side, o.quantity, o.closes_ticket, o.stop_loss) for o in orders]


class TestPlannedStops:
    def test_a_hedging_increase_carries_the_stop(self) -> None:
        assert _plan_stops(_two_longs(), "0.80", "1990") == [("buy", D("0.30"), None, D("1990"))]

    def test_hedging_closes_carry_no_stop_and_the_flips_open_does(self) -> None:
        assert _plan_stops(_two_longs(), "-0.20", "2010") == [
            ("sell", D("0.30"), "1", None),
            ("sell", D("0.20"), "2", None),
            ("sell", D("0.20"), None, D("2010")),
        ]

    def test_a_netting_increase_carries_the_stop(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan_stops(book, "0.80", "1990") == [("buy", D("0.30"), None, D("1990"))]

    def test_a_netting_reduction_carries_no_stop(self) -> None:
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan_stops(book, "0.10", "1990") == [("sell", D("0.40"), None, None)]

    def test_a_netting_flip_into_a_stop_target_is_close_then_open(self) -> None:
        """Addition 2: so a decision-B rejection of the opening order leaves
        the account flat, as under hedging."""
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan_stops(book, "-0.20", "2010") == [
            ("sell", D("0.50"), None, None),
            ("sell", D("0.20"), None, D("2010")),
        ]

    def test_a_netting_flip_without_a_stop_is_two_orders_too(self) -> None:
        """v3.16 (operator decision C): until then one order of 0.70."""
        book = _book("netting", ("0.30", ""), ("0.20", ""))
        assert _plan_stops(book, "-0.20", None) == [
            ("sell", D("0.50"), None, None),
            ("sell", D("0.20"), None, None),
        ]


# --- PC.3 fixes (operator, 2026-12-22) ----------------------------------------


class TestRejectedMoveThenStopOut:
    """Operator decision 3: a stop move was rejected, then the OLD stop was
    hit. The stop-out consumes both the old target and the rejected one; a
    target with any other stop or direction still clears it."""

    def test_the_stop_out_consumes_the_rejected_target_too(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        book.record_rejected_stop(_stop_target("1", "2001"))
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("1", "2001"), "0") == "consumed"
        assert _assess(book, _stop_target("1", "1990"), "0") == "consumed"

    def test_any_other_stop_still_clears_both(self) -> None:
        book = _two_longs()
        book.record_sizing(_stop_target("1", "1990"))
        book.record_rejected_stop(_stop_target("1", "2001"))
        book.consume(_stop_target("1", "1990"), by="stop_out")
        assert _assess(book, _stop_target("1", "1985"), "0") == "size"
        assert _assess(book, _stop_target("1", "2001"), "0") == "size"

    def test_a_move_that_later_succeeded_is_not_consumed(self) -> None:
        book = _two_longs()
        book.record_rejected_stop(_stop_target("1", "2001"))
        book.record_sizing(_stop_target("1", "1995"))
        book.consume(_stop_target("1", "1995"), by="stop_out")
        assert _assess(book, _stop_target("1", "2001"), "0") == "size"


def _order_for(side: str, lots: str, closes: str | None = None) -> Order:
    return _pending(side, lots, closes=closes)


class TestOpeningPending:
    """Whether an unfilled order for the symbol OPENS or adds (fix 2). Under
    netting there are no tickets: an order opens if the book is flat, it is
    in the held direction, or it goes through zero. A pending close is not
    an opening order. Under hedging an order naming no ticket opens."""

    def test_netting_from_flat_an_order_opens(self) -> None:
        book = _book("netting")
        assert book.opening_pending(SYMBOL, [_order_for("buy", "0.10")]) is True

    def test_netting_an_add_in_the_held_direction_opens(self) -> None:
        book = _book("netting", ("0.30", ""))
        assert book.opening_pending(SYMBOL, [_order_for("buy", "0.10")]) is True

    def test_netting_a_pending_close_is_not_an_opening_order(self) -> None:
        book = _book("netting", ("0.30", ""))
        assert book.opening_pending(SYMBOL, [_order_for("sell", "0.10")]) is False

    def test_netting_an_order_through_zero_opens(self) -> None:
        book = _book("netting", ("0.30", ""))
        assert book.opening_pending(SYMBOL, [_order_for("sell", "0.50")]) is True

    def test_hedging_an_order_naming_no_ticket_opens(self) -> None:
        assert _two_longs().opening_pending(SYMBOL, [_order_for("buy", "0.10")]) is True

    def test_hedging_a_close_naming_its_ticket_is_not_an_opening_order(self) -> None:
        book = _two_longs()
        assert book.opening_pending(SYMBOL, [_order_for("sell", "0.10", closes="1")]) is False

    def test_another_symbols_order_does_not_count(self) -> None:
        other = Order(
            client_order_id="x:0",
            symbol="EURUSD",
            side="buy",
            quantity=Decimal("0.10"),
            order_type="market",
            limit_price=None,
            stop_price=None,
            intent_id="x",
        )
        assert _book("netting").opening_pending(SYMBOL, [other]) is False


class TestDirectionChangeWhileOpeningPending:
    @pytest.mark.parametrize("mode", ["netting", "hedging"])
    def test_a_change_of_direction_while_an_opening_order_is_unfilled_is_refused(
        self, mode: PositionMode
    ) -> None:
        book = _book(mode, ("0.30", "1"), ("0.20", "2"))
        book.record_sizing(_qty_stop_target("0.50", None))
        with pytest.raises(PlanError, match="unfilled"):
            _assess(book, _qty_stop_target("-0.20", None), "0.60", pending=True)
