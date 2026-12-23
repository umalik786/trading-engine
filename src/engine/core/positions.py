"""The position book: turning a target quantity into orders, per position mode.

See docs/trading-engine-architecture.md §2.10 (spec v3.12, position
conventions).

A strategy and the sizer think in ONE number per symbol: the signed lots
the engine should hold. The account may not. Under netting it holds one
position per symbol, and moving from one quantity to another is one order
for the difference. Under hedging -- what both candidate venues do -- it
holds one position per opening fill, a TICKET, each with its own open
price, and a sell that names no ticket does not reduce a long: it opens a
short beside it. So under hedging a reduction must be planned as closing
orders that name tickets.

The rules, from §2.10:

| | Netting | Hedging |
|---|---|---|
| Increase | one order for the difference | one opening order (a new ticket) |
| Reduction | one order for the difference | close tickets OLDEST FIRST, the last one partly |
| To flat | one order | close every ticket |
| Flip | one order through zero | close every ticket, then open the new direction |

"Oldest first" is the ledger's order: open time, ticket number breaking
ties (`Portfolio.tickets`).

ORDERS NOT YET FILLED COUNT. As in the harness since phase 2, lots ordered
and not filled are as committed as lots held, so the plan starts from held
plus pending. Under hedging a pending close also uses up its ticket: the
lots it will close are not available to close again. A reduction that
could only be met by closing lots whose opening order has not filled yet
-- they have no ticket to name -- is refused (`PlanError`) rather than
guessed at.

IDENTIFIERS. One intent can now produce several orders (closing two
tickets, or a flip). They share the intent's `intent_id` and are told apart
by `client_order_id` = `<intent_id>:<n>`, n counting from 0 in plan order,
so the ids stay deterministic (§5.2) and no two orders share one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from engine.core.portfolio import PortfolioView
from engine.core.types import Order, PositionMode, TargetPosition

Assessment = Literal["held", "consumed", "tighten", "reduce_only", "size"]
ConsumedBy = Literal["stop_out", "rejected_entry"]


class PlanError(RuntimeError):
    """No order plan can move the book to the target without guessing. Under
    hedging: the reduction would have to close lots whose opening order has
    not filled yet, so there is no ticket to name."""


class StopRemovalRefusedError(ValueError):
    """A target without a stop for a position held with one (PC.3): removing
    a stop is refused for now (operator, 2026-12-22, addition 6)."""


class PositionBook:
    """Plans orders against the ledger, for one position mode."""

    def __init__(
        self,
        portfolio: PortfolioView,
        position_mode: PositionMode,
        *,
        journal: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        # PC.4b: told of every state change, as an effect a store can keep and
        # `apply_effect` can replay (spec §5.4). None: nothing is reported.
        self._journal = journal
        if portfolio.position_mode != position_mode:
            raise ValueError(
                f"the book's position mode ({position_mode}) and the ledger's "
                f"({portfolio.position_mode}) must be the same; they describe one account"
            )
        self._portfolio = portfolio
        self._position_mode = position_mode
        # symbol -> (weight, stop) of the weight target that last sized it
        self._sized_by: dict[str, tuple[Decimal, Decimal | None]] = {}
        # PC.3. symbol -> the stop of the last target applied (any kind), the
        # stop the engine believes is in force; a REJECTED move never lands
        # here, so restating the target retries it (case 4).
        self._stops: dict[str, Decimal | None] = {}
        # symbol -> ({(direction, stop), ...}, why): the consumed targets
        # (decision 4, decision B, operator decision 3 of 2026-12-22)
        self._consumed: dict[str, tuple[frozenset[tuple[int, Decimal | None]], ConsumedBy]] = {}
        # symbol -> (direction, stop) of targets whose stop move was REJECTED
        # since a target was last applied (operator decision 3)
        self._rejected: dict[str, list[tuple[int, Decimal | None]]] = {}

    def holds(self, target: TargetPosition, committed: Decimal) -> bool:
        """True if `target` is held as it stands, without asking the sizer
        (decision 2, §2.10): a WEIGHT target identical in weight and stop to
        the one that sized this symbol, while lots are held or ordered.

        A changed weight or stop is re-sized from current equity. A quantity
        target is never held: it states its size, so the plan orders the
        difference. With nothing committed the target is sized again, as
        before PC.2 -- a target that sized to nothing may fit once equity
        grows. (A stop-out consumes its target instead: PC.3.)
        """
        if target.weight is None or committed == 0:
            return False
        return self._sized_by.get(target.symbol) == (target.weight, target.stop_price)

    def record_sizing(self, target: TargetPosition) -> None:
        """Remember `target` as the one applied to its symbol: its weight and
        stop for rebalancing, its stop as the one in force. Called only once
        the target's stop is in force -- never for a rejected stop move.
        Engine state that a restart must not lose (§5.4): persisted in PC.4."""
        if target.weight is None:
            self._sized_by.pop(target.symbol, None)
        else:
            self._sized_by[target.symbol] = (target.weight, target.stop_price)
        self._stops[target.symbol] = target.stop_price
        self._rejected.pop(target.symbol, None)
        self._report(target.symbol)

    def forget_sizing(self, symbol: str) -> None:
        """The target that sized `symbol` no longer counts as applied (PC.4c):
        its opening order was cancelled on restart, so a restated identical
        target is sized again rather than held. The stop in force stays."""
        self._sized_by.pop(symbol, None)
        self._report(symbol)

    def record_stop_only(self, symbol: str, stop: Decimal | None) -> None:
        """Record `stop` as the one in force without counting its target as
        having sized the position (PC.4c, open case 7): a stop move finished
        on restart after a newer bar, its orders skipped."""
        self._stops[symbol] = stop
        self._sized_by.pop(symbol, None)
        self._report(symbol)

    def record_rejected_stop(self, target: TargetPosition) -> None:
        """Remember a target whose stop move the venue rejected (case 4). If
        the OLD stop is then hit, the stop-out consumes this target too
        (operator decision 3, 2026-12-22). Forgotten once a target is applied."""
        self._rejected.setdefault(target.symbol, []).append(_identity(target))
        self._report(target.symbol)

    def opening_pending(self, symbol: str, pending_orders: Sequence[Order]) -> bool:
        """Whether an unfilled order for `symbol` OPENS or adds (fix 2). Under
        hedging, any order naming no ticket. Under netting, walked in order
        from the held position: an order opens if the book is flat, it is in
        the held direction, or it goes through zero. A pending close is not
        an opening order."""
        mine = [order for order in pending_orders if order.symbol == symbol]
        if self._position_mode == "hedging":
            return any(order.closes_ticket is None for order in mine)
        position = self.net_quantity(symbol)
        for order in mine:
            signed = _signed(order)
            if position == 0 or (signed > 0) == (position > 0) or abs(signed) > abs(position):
                return True
            position += signed
        return False

    def export_state(self) -> dict[str, Any]:
        """The book's engine state, per symbol, as plain values a store can
        keep (PC.4b): the weight and stop that sized it, the stop in force,
        the consumed (direction, stop) pairs and why, and the rejected stop
        moves. Symbols with nothing recorded are absent."""
        symbols = {*self._sized_by, *self._stops, *self._consumed, *self._rejected}
        states = {symbol: self._symbol_state(symbol) for symbol in sorted(symbols)}
        return {symbol: state for symbol, state in states.items() if state is not None}

    def apply_effect(self, effect: Mapping[str, Any]) -> None:
        """Replay one journalled effect: set a symbol's state to what it was
        reported as. Used to rebuild the book from a store; reports nothing."""
        if effect.get("op") != "book.symbol":
            raise ValueError(f"unknown effect for the book: {effect.get('op')!r}")
        symbol, state = effect["symbol"], effect["state"]
        for table in (self._sized_by, self._stops, self._consumed, self._rejected):
            table.pop(symbol, None)
        if state is None:
            return
        if state["sized_by"] is not None:
            weight, stop = state["sized_by"]
            self._sized_by[symbol] = (weight, stop)
        if state["stop"] is not None:
            self._stops[symbol] = state["stop"]
        if state["consumed"] is not None:
            pairs = frozenset((direction, stop) for direction, stop in state["consumed"]["pairs"])
            self._consumed[symbol] = (pairs, state["consumed"]["by"])
        if state["rejected"]:
            self._rejected[symbol] = [(direction, stop) for direction, stop in state["rejected"]]

    def _symbol_state(self, symbol: str) -> dict[str, Any] | None:
        """One symbol's state, normalised: an absent entry and an empty one
        mean the same to every rule in this class, so they export the same."""
        sized_by = self._sized_by.get(symbol)
        consumed = self._consumed.get(symbol)
        state = {
            "sized_by": list(sized_by) if sized_by is not None else None,
            "stop": self._stops.get(symbol),
            "consumed": (
                {
                    "pairs": sorted([list(p) for p in consumed[0]], key=_pair_order),
                    "by": consumed[1],
                }
                if consumed is not None
                else None
            ),
            "rejected": [list(pair) for pair in self._rejected.get(symbol, [])],
        }
        empty = all(state[k] is None for k in ("sized_by", "stop", "consumed"))
        return None if empty and not state["rejected"] else state

    def _report(self, symbol: str) -> None:
        if self._journal is not None:
            self._journal(
                {"op": "book.symbol", "symbol": symbol, "state": self._symbol_state(symbol)}
            )

    def stop_in_force(self, symbol: str) -> Decimal | None:
        """The stop of the last target applied to `symbol`, or None."""
        return self._stops.get(symbol)

    def assess(  # noqa: PLR0911 -- one return per outcome of the decision table
        self, target: TargetPosition, committed: Decimal, *, opening_pending: bool
    ) -> Assessment:
        """What to do with `target` before asking the sizer (spec §2.10,
        v3.13; phase PC.3), given the signed lots held or ordered.

        "consumed": identical by direction and stop to a target a stop-out
        or a rejected entry consumed -- order nothing; any other target
        clears the consumption first. "size": nothing held or ordered, a
        change of direction, a quantity target, or a weight change -- size
        and plan the difference. "held": identical in weight and stop to the
        one applied. Weight unchanged, stop moved (decision A): "tighten"
        (move the stops, keep the lots) or "reduce_only" (widened, or a stop
        added: re-size, never above what is held). Refused: a take-profit
        (until phase 6), removing a stop, and a stop change while an opening
        order for the symbol is unfilled.
        """
        if target.take_profit is not None:
            raise ValueError(
                f"{target.symbol}: a take-profit ({target.take_profit}) is refused until "
                "phase 6 (decision 3)"
            )
        size = target.weight if target.weight is not None else target.quantity
        assert size is not None  # TargetPosition guarantees one of the two
        direction = _sign(size)
        consumed = self._consumed.get(target.symbol)
        if consumed is not None:
            if (direction, target.stop_price) in consumed[0]:
                return "consumed"
            del self._consumed[target.symbol]
            self._report(target.symbol)  # a clearing is a change too (R15)
        if committed == 0:
            return "size"
        if direction != _sign(committed):
            if opening_pending:
                raise PlanError(
                    f"{target.symbol}: a change of direction while an opening order is still "
                    "unfilled; refused under either mode (fix 2, 2026-12-22)"
                )
            return "size"
        in_force = self._stops.get(target.symbol)
        if in_force is not None and target.stop_price is None:
            raise StopRemovalRefusedError(
                f"{target.symbol}: the target removes the stop {in_force} from a position "
                "held with one; removing a stop is refused for now (addition 6)"
            )
        stop_changed = target.stop_price != in_force
        if stop_changed and opening_pending:
            raise PlanError(
                f"{target.symbol}: a stop change while an opening order is still unfilled "
                "would leave that order's stop behind; refused (case 8)"
            )
        if target.weight is None:
            return "size"
        if self._sized_by.get(target.symbol) == (target.weight, target.stop_price):
            return "held"
        if not stop_changed:
            return "size"
        if in_force is None:
            return "reduce_only"  # a stop added (addition 6)
        assert target.stop_price is not None
        tightened = target.stop_price > in_force if direction > 0 else target.stop_price < in_force
        return "tighten" if tightened else "reduce_only"

    def consume(self, target: TargetPosition, *, by: ConsumedBy) -> None:
        """Record that a stop-out or a rejected entry consumed `target`
        (decision 4, decision B): an identical target -- same direction and
        stop, whatever its size (case 2) -- orders nothing until a different
        one clears it (case 3). A stop-out also consumes every target whose
        stop move was rejected while the old stop stayed in force (operator
        decision 3, 2026-12-22)."""
        pairs = {_identity(target)}
        rejected = self._rejected.pop(target.symbol, [])
        if by == "stop_out":
            pairs.update(rejected)  # operator decision 3
        self._consumed[target.symbol] = (frozenset(pairs), by)
        self._report(target.symbol)

    def consumed_by(self, symbol: str) -> ConsumedBy | None:
        """Why `symbol`'s target is consumed, or None if it is not."""
        consumed = self._consumed.get(symbol)
        return consumed[1] if consumed is not None else None

    def net_quantity(self, symbol: str) -> Decimal:
        """Signed lots held in `symbol`, under either mode: what strategies,
        the sizer and target logic see."""
        return self._portfolio.position_quantity(symbol)

    def plan(
        self,
        symbol: str,
        target_quantity: Decimal,
        *,
        pending_orders: Sequence[Order],
        intent_id: str,
        stop_loss: Decimal | None = None,
    ) -> list[Order]:
        """The orders that move held-plus-pending lots in `symbol` to
        `target_quantity`, in the order they must be submitted (closes
        first). Empty if already there. `stop_loss` (PC.3) rides on every
        order that OPENS or adds, never on a close. Under netting a flip is
        two orders, close then open: since v3.13 into a target with a stop
        (so a decision-B rejection of the open leaves the account flat), and
        since v3.16 always (operator decision C, 2026-12-23), so that no
        saved order both closes and opens (PC.4c restart rules)."""
        pending = [order for order in pending_orders if order.symbol == symbol]
        committed = self.net_quantity(symbol) + sum(
            (_signed(order) for order in pending), Decimal(0)
        )
        if target_quantity == committed:
            return []
        if self._position_mode == "netting":
            flipping = (
                committed != 0
                and target_quantity != 0
                and ((target_quantity > 0) != (committed > 0))
            )
            if flipping:  # always two orders (v3.16, operator decision C)
                legs = [(-committed, None), (target_quantity, None)]
            else:
                legs = [(target_quantity - committed, None)]
        else:
            legs = self._hedging_legs(symbol, target_quantity, committed, pending)
        orders = []
        position = committed
        for n, (delta, ticket) in enumerate(legs):
            opens = ticket is None and (position == 0 or (delta > 0) == (position > 0))
            orders.append(
                Order(
                    client_order_id=f"{intent_id}:{n}",
                    symbol=symbol,
                    side="buy" if delta > 0 else "sell",
                    quantity=abs(delta),
                    order_type="market",
                    limit_price=None,
                    stop_price=None,
                    intent_id=intent_id,
                    closes_ticket=ticket,
                    stop_loss=stop_loss if opens else None,
                )
            )
            position += delta
        return orders

    def _hedging_legs(
        self,
        symbol: str,
        target: Decimal,
        committed: Decimal,
        pending: Sequence[Order],
    ) -> list[tuple[Decimal, str | None]]:
        """(signed lots, ticket closed or None) per order, under hedging."""
        same_direction = (target > 0) == (committed > 0)
        if committed == 0 or (same_direction and abs(target) > abs(committed)):
            return [(target - committed, None)]  # an increase: one new ticket
        flipping = target != 0 and not same_direction
        to_close = abs(committed) if flipping else abs(committed - target)
        close_sign = Decimal(-1) if committed > 0 else Decimal(1)
        legs: list[tuple[Decimal, str | None]] = []
        for position in self._portfolio.tickets(symbol):
            if to_close == 0:
                break
            if (position.quantity > 0) != (committed > 0):
                continue  # a ticket a pending flip is already closing out
            being_closed = sum(
                (o.quantity for o in pending if o.closes_ticket == position.ticket),
                Decimal(0),
            )
            take = min(abs(position.quantity) - being_closed, to_close)
            if take > 0:
                legs.append((close_sign * take, position.ticket))
                to_close -= take
        if to_close > 0:
            raise PlanError(
                f"{symbol}: moving {committed} committed lots to {target} would close "
                f"{to_close} lots that have no ticket yet -- their opening order has not "
                "filled. Refused rather than guessed"
            )
        if flipping:
            legs.append((target, None))  # then open the new direction
        return legs


def _pair_order(pair: list) -> tuple[int, bool, Decimal]:
    """A stable order for (direction, stop) pairs; None stops first."""
    direction, stop = pair
    return (direction, stop is not None, stop if stop is not None else Decimal(0))


def _identity(target: TargetPosition) -> tuple[int, Decimal | None]:
    """A target as consumption sees it: direction and stop (case 2)."""
    size = target.weight if target.weight is not None else target.quantity
    assert size is not None  # TargetPosition guarantees one of the two
    return _sign(size), target.stop_price


def _sign(value: Decimal) -> int:
    return (value > 0) - (value < 0)


def _signed(order: Order) -> Decimal:
    return order.quantity if order.side == "buy" else -order.quantity
