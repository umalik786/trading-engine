"""Per-ticket bookkeeping for the overrun (spec §5.4, v3.14; phase PC.3,
moved here from the test harness in PC.4b because it is engine state that a
restart must rebuild).

For each ticket: the loss it was sized for (its risk budget), its entry
commission, and whether its stop was moved after entry; and one `StopOut`
record per stopped ticket. Reporting only -- nothing here trades.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any

from engine.core.portfolio import Position
from engine.core.types import Fill


@dataclass(frozen=True)
class StopOut:
    """One stopped ticket (PC.3). `budget` is the loss it was sized for
    (loss per lot at sizing x its lots), None when it had no risk budget;
    `overrun` = actual loss minus budget, swap excluded, None without a
    budget; `stop_moved` flags a stop moved after entry."""

    ticket: str
    symbol: str
    lots: Decimal
    fill_price: Decimal
    actual_loss: Decimal
    budget: Decimal | None
    overrun: Decimal | None
    stop_moved: bool


class StopAccounts:
    """Per-ticket bookkeeping for the overrun (PC.3, addition 5): the loss
    each ticket was sized for, its entry commission, and whether its stop
    was moved after entry. Reporting only -- nothing here trades.

    The budget of a ticket is the loss per lot at its sizing times its
    lots, None if any part of it was opened without a risk budget (a
    quantity target, or no stop). A reduction scales the budget and the
    entry commission by the lots left (one bounded division, reporting
    only). The actual loss at a stop is the price loss plus the entry and
    exit commissions; swap is NOT in it (case 7)."""

    def __init__(
        self,
        contract_sizes: Mapping[str, Decimal],
        *,
        journal: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        # PC.4b: told of every state change, as an effect a store can keep and
        # `apply_effect` can replay (spec §5.4). None: nothing is reported.
        self._journal = journal
        self._sizes = dict(contract_sizes)
        self._order_budget: dict[str, Decimal | None] = {}
        self._budget: dict[str, Decimal | None] = {}
        self._entry_fees: dict[str, Decimal] = {}
        self._moved: set[str] = set()
        self.stop_outs: list[StopOut] = []

    def export_state(self) -> dict[str, Any]:
        """The accounts as plain values a store can keep (PC.4b): each order's
        budget per lot, each ticket's state (only what is recorded for it),
        and every stop-out so far."""
        tickets = {*self._budget, *self._entry_fees, *self._moved}
        return {
            "order_budget": dict(sorted(self._order_budget.items())),
            "tickets": {t: self._ticket_state(t) for t in sorted(tickets)},
            "stop_outs": [asdict(stop_out) for stop_out in self.stop_outs],
        }

    def apply_effect(self, effect: Mapping[str, Any]) -> None:
        """Replay one journalled effect. Used to rebuild the accounts from a
        store; reports nothing."""
        op = effect.get("op")
        if op == "accounts.order_budget":
            self._order_budget[effect["client_order_id"]] = effect["per_lot"]
        elif op == "accounts.ticket":
            ticket, state = effect["ticket"], effect["state"] or {}
            self._budget.pop(ticket, None)
            self._entry_fees.pop(ticket, None)
            self._moved.discard(ticket)
            if "budget" in state:
                self._budget[ticket] = state["budget"]
            if "entry_fees" in state:
                self._entry_fees[ticket] = state["entry_fees"]
            if state.get("moved"):
                self._moved.add(ticket)
        elif op == "accounts.stop_out":
            self.stop_outs.append(StopOut(**effect["stop_out"]))
        else:
            raise ValueError(f"unknown effect for the stop accounts: {op!r}")

    def _ticket_state(self, ticket: str) -> dict[str, Any] | None:
        """Exactly what is recorded for `ticket`: an absent budget (start from
        zero) and a budget of None (no risk budget) are different things."""
        state: dict[str, Any] = {}
        if ticket in self._budget:
            state["budget"] = self._budget[ticket]
        if ticket in self._entry_fees:
            state["entry_fees"] = self._entry_fees[ticket]
        if ticket in self._moved:
            state["moved"] = True
        return state or None

    def _report(self, effect: dict[str, Any]) -> None:
        if self._journal is not None:
            self._journal(effect)

    def _report_ticket(self, ticket: str) -> None:
        self._report(
            {"op": "accounts.ticket", "ticket": ticket, "state": self._ticket_state(ticket)}
        )

    def budget_for(self, client_order_id: str, per_lot: Decimal | None) -> None:
        self._order_budget[client_order_id] = per_lot
        self._report(
            {"op": "accounts.order_budget", "client_order_id": client_order_id, "per_lot": per_lot}
        )

    def stops_moved(self, positions: Sequence[Position]) -> None:
        for position in positions:
            self._moved.add(position.ticket)
            self._report_ticket(position.ticket)

    def record_fills(self, fills: Sequence[Fill], held: dict[str, Decimal]) -> None:
        for fill in fills:
            before = held.get(fill.ticket, Decimal(0))
            opposite = before != 0 and (before > 0) != (fill.quantity > 0)
            closing = min(abs(fill.quantity), abs(before)) if opposite else Decimal(0)
            opening = abs(fill.quantity) - closing
            if closing:
                self._reduce(fill.ticket, abs(before), closing)
            if opening:
                per_lot = self._order_budget.get(fill.client_order_id)
                part = per_lot * opening if per_lot is not None else None
                had = self._budget.get(fill.ticket, Decimal(0))
                self._budget[fill.ticket] = None if had is None or part is None else had + part
                self._entry_fees[fill.ticket] = self._entry_fees.get(
                    fill.ticket, Decimal(0)
                ) + fill.fees * opening / abs(fill.quantity)
            held[fill.ticket] = before + fill.quantity
            self._report_ticket(fill.ticket)

    def record_stops(self, fills: Sequence[Fill], before: Mapping[str, Position]) -> None:
        for fill in fills:
            position = before[fill.ticket]
            price_pnl = (position.quantity * fill.price - position.cost) * self._sizes[fill.symbol]
            actual = -price_pnl + self._entry_fees.get(fill.ticket, Decimal(0)) + fill.fees
            budget = self._budget.get(fill.ticket)
            self.stop_outs.append(
                StopOut(
                    ticket=fill.ticket,
                    symbol=fill.symbol,
                    lots=abs(position.quantity),
                    fill_price=fill.price,
                    actual_loss=actual,
                    budget=budget,
                    overrun=actual - budget if budget is not None else None,
                    stop_moved=fill.ticket in self._moved,
                )
            )
            self._report({"op": "accounts.stop_out", "stop_out": asdict(self.stop_outs[-1])})
            self._forget(fill.ticket)
            self._report_ticket(fill.ticket)

    def _reduce(self, ticket: str, lots_before: Decimal, closing: Decimal) -> None:
        left = lots_before - closing
        if left == 0:
            self._forget(ticket)
            return
        budget = self._budget.get(ticket)
        if budget is not None:
            self._budget[ticket] = budget * left / lots_before
        self._entry_fees[ticket] = self._entry_fees.get(ticket, Decimal(0)) * left / lots_before

    def _forget(self, ticket: str) -> None:
        self._budget.pop(ticket, None)
        self._entry_fees.pop(ticket, None)
        self._moved.discard(ticket)
