"""Bar-by-bar driver for the reference strategies, plus a CSV fixture loader.

WHY THIS LIVES IN tests/ AND NOT IN engine/core/engine.py
---------------------------------------------------------
Spec §3 reserves `core/engine.py` for THE orchestrator, the one used by
backtest and live alike, and §9 does not schedule it in phase 2. The loop
below is deliberately not that file, for one concrete reason: the fill
path is not yet decided.

In a backtest a queued order fills when the next bar arrives, which is why
`SimBroker.fill_pending(bar)` exists. Live fills are not discovered that
way at all -- Appendix A.4 and A.7 describe polling MT5 deal history over
a time range and matching it against a durable intent log. A loop written
today around `fill_pending(bar)` would work for the simulated broker and
no other, and a loop that works for only one wiring is precisely the
separate backtester P1 forbids. It would look harmless now and diverge
later.

So this is a test harness: the smallest thing that can stream bars through
a real `Strategy`, a real `SimBroker`, a real `CostModel` and the real
`Portfolio`, so that phase 2's exit criterion can be measured. It contains
no strategy logic and no accounting of its own -- every number it reports
comes out of `Portfolio`. When the real orchestrator arrives and the live
fill path is settled, this should be deleted rather than extended.

WHAT ONE BAR DOES, in order
---------------------------
Since PC.4a, steps 1, 2 (the fills), 2b (the stops), 3 and the mark (5) are
the VENUE's: `SimVenue.tick` does them by itself, reading nothing of the
engine's, and the engine then applies what happened -- consuming targets,
recording the overrun -- in the venue's order. The order of effects is
unchanged; only who performs them moved.

  1. charge rollovers in (previous bar's close, this bar's open], against
     the position as it stood BEFORE this bar's fills
  2. fill any order queued by the previous bar's decision, at this bar's open;
     an entry whose stop is already reached is rejected by the venue
     (decision B) and its target consumed ("entry_rejected")
  2b. the venue executes every stop of THIS symbol that this bar reaches
     (PC.3), each stopped ticket recorded with its overrun; the target that
     sized the position is consumed ("stopped_out"). A rollover strictly
     inside a bar in which a stop fired is refused (case 6)
  3. charge rollovers in (this bar's open, this bar's close], against the
     position as it stands AFTER those fills and stops -- a position stopped
     inside the bar is not charged the rollover at its close
  4. update the feature pipeline with this bar
  5. mark the portfolio to this bar's close, asking the cost model what a
     long and a short could each exit at
  6. ask the strategy for its target positions
  7. ask the position book what the target needs (`PositionBook.assess`,
     PC.3): nothing (held, or consumed: a note), a stop move (decision 5,
     decision A), or sizing. A stop move is made at the decision, on every
     open ticket; if the venue rejects it, NOTHING is ordered from that
     target this bar ("stop_rejected"; retried when restated). Otherwise,
     for a stop target, the cost model gives the loss per lot at the stop
     (None: already reached at the close -> "stop_beyond_entry", not
     consumed), and the sizer sizes it; a widened or added stop only ever
     reduces
  8. ask the position book (PC.1, spec §2.10) for the orders that move
     held-plus-pending lots to the sized target, under the run's position
     mode, and queue them for the next bar. Netting: one order for the
     difference. Hedging: a new ticket for an increase; closes naming
     tickets, oldest first, for a reduction; closes then an opening order
     for a flip

THE DECIDING BAR IS PER SYMBOL (phase 3c.3, operator 2026-11-23). A target
is sized from the latest bar of ITS OWN symbol, whichever symbol's bar is
being processed -- that bar may be hours old if its market is closed. A
target for a symbol with no bar yet waits (no order, a `no_bar_yet` note);
a symbol targeted but never given a bar in the whole run raises
`NoBarForTargetError` at the end.

STOPS ARE EXECUTED BY THE VENUE (PC.3, replacing 3c.3 decision D's guard).
The stop rides on the opening order, lives on the position at SimBroker,
and is executed there (step 2b). The loop never watches prices itself.

Step 2 happening before step 6 is the entire point of the fill rule: a
decision made at bar N's close cannot be acted on until bar N+1 exists.

STEPS 1 AND 3 ARE SPLIT AROUND THE FILL, and that is what makes the size
at each rollover exact rather than approximate. Rollovers land on bar
boundaries and fills land on bar opens, so a single charge per bar would
have to guess which side of the fill a boundary rollover belonged to. Two
windows do not guess. The consequences are the two cases worth stating
plainly:

- A position OPENED at exactly a rollover instant is NOT charged for it.
  The instant falls in window 1, which is evaluated before the fill, when
  the book was still flat.
- A position CLOSED at exactly a rollover instant IS charged for it. The
  same window 1 is evaluated before the closing fill, while the position
  is still held.

Which is the right way round: you owe for the night you held, and you do
not owe for one that ended before you were in.

Step 5 asks the cost model rather than using `bar.close` directly, because
what a position is worth is what it could be closed at, and that differs
by direction once there is a spread. The same cost model answers for the
fill in step 2, so the two cannot drift apart.
"""

from __future__ import annotations

import csv
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from engine.brokers.base import Rejection
from engine.brokers.sim import SimBroker
from engine.core.instruments import InstrumentSpec
from engine.core.portfolio import ExitPrices, Portfolio, PortfolioView, Position
from engine.core.positions import PositionBook
from engine.core.stop_accounts import StopAccounts, StopOut  # noqa: F401 -- StopOut re-exported
from engine.core.types import Bar, Fill, Order, PositionMode, TargetPosition
from engine.costs.base import CostModel
from engine.costs.zero import ZeroCostModel
from engine.features.technical import TechnicalFeatureSet
from engine.sizing.base import Sizer, SizingContext
from engine.sizing.equity import NoteKind, SizingNote
from engine.sizing.fixed import FixedQuantitySizer
from engine.strategies.base import Strategy

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTRUMENTS_CONFIG = REPO_ROOT / "config" / "instruments.yaml"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

CSV_COLUMNS = ("ts_open", "ts_close", "open", "high", "low", "close", "volume", "spread")


class RolloverInsideStoppedBarError(RuntimeError):
    """A rollover fell strictly inside a bar in which a stop fired (PC.3,
    case 6). The stop's time inside the bar is unknown, so whether the
    position was held at the rollover cannot be known either; refused
    rather than guessed. Never on M15 bars, whose edges carry the rollover."""


class NoBarForTargetError(RuntimeError):
    """A strategy targeted a symbol that received no bar in the whole run
    (operator, 2026-11-23). Waiting for a first bar is right bar by bar; a
    whole run of waiting means the feed and the strategy disagree about the
    instruments, and the result would silently omit one of them."""


# --- PC.4c: the restart -- DESIGNED, NOT BUILT (docs/state.md, "PC.4c -- the
# restart: design"; spec v3.15 §5.3). These names exist so the failing tests
# can be written against them; using any of them raises "not built yet".

NOT_BUILT = "PC.4c: the restart is not built yet"

# Every named place in one bar where a test may kill the engine, in the order
# an uninterrupted bar reaches them.
DEATH_POINTS: tuple[str, ...] = (
    "bar_start",  # the venue has ticked the bar; nothing of it recorded
    "event_recorded",  # after one venue_event record (occurrence: the nth of the bar)
    "attempt_recorded",  # after a stop_move_attempt record, before any stop is sent
    "stop_modified",  # after the venue answered one ticket's stop move
    "intent_recorded",  # after an intent record, before any of its orders is sent
    "order_submitted",  # after the venue accepted a submit, before order_sent
    "order_sent_recorded",  # after an order_sent record
    "bar_decided",  # every target recorded and sent, before the watermark
    "watermark_recorded",  # after the watermark record
)

# Every named step of a restart where a test may kill it again.
RESTART_STEPS: tuple[str, ...] = (
    "restart_opened",  # store opened and rebuilt, the venue read; nothing written
    "restart_recorded",  # after the restart record
    "restart_event_recorded",  # after replaying one venue event
    "restart_stop_modified",  # resolving an attempt: after one ticket's stop move
    "restart_outcome_recorded",  # after the attempt's intent (outcome) record
    "restart_bar_skipped",  # after a bar_skipped record
    "restart_order_cancelled",  # after an order_cancelled record
    "restart_order_submitted",  # after resending a saved order
    "restart_order_sent_recorded",  # after its order_sent record
    "restart_done",  # everything resolved; finishing or resuming next
)


@dataclass(frozen=True)
class Point:
    """One place a run reached: a name from DEATH_POINTS or RESTART_STEPS; the
    bar being processed (for a restart step: the newest bar closed when the
    restart happens); which time that name was reached within the bar or the
    restart (0 first); and how many restarts came before (0 in the first life)."""

    name: str
    bar_index: int
    occurrence: int = 0
    restart: int = 0


@dataclass(frozen=True)
class Death:
    """Kill the engine the first time `at` is reached; the venue then goes
    through `downtime_bars` bars alone (cut at the end of the data).
    `during_downtime`, if given, is done to the venue at the START of the
    downtime, so the downtime bars can fill what it sends."""

    at: Point
    downtime_bars: int = 0
    during_downtime: Callable[[SimVenue], None] | None = None


class Killed(BaseException):
    """Raised at a death point. A BaseException so no `except Exception` in
    the engine can swallow it, as nothing can catch a real kill."""


class UnexplainedPositionError(RuntimeError):
    """The venue holds a ticket, or reported a fill, that no saved intent
    explains (spec §5.3 step 4): halt before sending anything."""


@dataclass(frozen=True)
class BacktestResult:
    """Everything the run produced, so a failure can be read rather than
    debugged."""

    total_pnl: Decimal
    final_equity: Decimal
    realised_pnl: Decimal
    unrealised_pnl: Decimal
    # Financing sitting on still-open positions. Separate from realised
    # because that is where the venue keeps it until a position closes.
    financing_accrued: Decimal
    orders: tuple[Order, ...]
    fills: tuple[Fill, ...]
    unfilled_orders: tuple[Order, ...]
    bars_processed: int
    first_bar: Bar
    last_bar: Bar
    # What the sizer capped or declined (3c.3), so it is visible. Into the
    # decision log at orchestrator design.
    sizing_notes: tuple = ()
    # Each traded symbol's share of total_pnl (3c.4): its realised P&L
    # (closed lots, released financing, fees) plus its open position at the
    # last mark. Sums to total_pnl exactly; a symbol never filled is absent.
    pnl_by_symbol: Mapping[str, Decimal] = field(default_factory=dict)
    # PC.3: one record per stopped ticket (overrun), what the venue rejected,
    # and the broker's positions at the end (their stops included).
    stop_outs: tuple = ()
    rejections: tuple = ()
    final_positions: tuple = ()
    # PC.4c (not built): the engine's state at the end (book, accounts, the
    # target applied per symbol, watermark, each order's status); every Point
    # the run reached; the venue's numbered events as the store holds them;
    # how many restarts; and the store's records at the end.
    engine_state: Mapping[str, Any] = field(default_factory=dict)
    points: tuple[Point, ...] = ()
    venue_events: tuple = ()
    restarts: int = 0
    records: tuple = ()

    def describe(self) -> str:
        """A plain-text account of the run, used as the message on a failed
        assertion. Values are printed in full and are NOT rounded: rounding
        here would hide a mismatch in the last decimal place, which is
        exactly the kind this phase is looking for."""
        lines = [
            "",
            f"bars processed:   {self.bars_processed}",
            f"first bar:        {self.first_bar.ts_open.isoformat()} "
            f"open={self.first_bar.open} close={self.first_bar.close}",
            f"last bar:         {self.last_bar.ts_open.isoformat()} "
            f"open={self.last_bar.open} close={self.last_bar.close}",
            f"orders placed:    {len(self.orders)}",
        ]
        lines += [
            f"  order  {order.side} {order.quantity} {order.symbol} "
            f"(client_order_id={order.client_order_id})"
            for order in self.orders
        ]
        lines.append(f"fills:            {len(self.fills)}")
        lines += [
            f"  fill   {fill.quantity} {fill.symbol} @ {fill.price} "
            f"at {fill.ts.isoformat()} fees={fill.fees}"
            for fill in self.fills
        ]
        if self.unfilled_orders:
            lines.append(f"NEVER FILLED:     {len(self.unfilled_orders)} order(s) left queued")
        lines += [
            f"realised P&L:     {self.realised_pnl}",
            f"unrealised P&L:   {self.unrealised_pnl}",
            f"total P&L:        {self.total_pnl}",
            f"final equity:     {self.final_equity}",
            "",
        ]
        return "\n".join(lines)


def run_backtest(  # noqa: PLR0912, PLR0913, PLR0915 -- one argument per component; one loop, deleted at orchestrator design
    bars: Sequence[Bar],
    strategy: Strategy,
    *,
    position_mode: PositionMode,
    contract_sizes: Mapping[str, Decimal],
    starting_balance: Decimal = Decimal(0),
    cost_model: CostModel | None = None,
    sizer: Sizer | None = None,
    instruments: Mapping[str, InstrumentSpec] | None = None,
    store: Literal["none", "memory", "file"] = "none",
    store_path: Path | None = None,
    venue_journal: Path | None = None,
    resume: bool = False,
    deaths: Sequence[Death] = (),
    at_point: Callable[[Point], None] | None = None,
) -> BacktestResult:
    """Stream `bars` through `strategy` and report what came out.

    `starting_balance` defaults to zero so that `total_pnl` and
    `final_equity` are the same number in a test that only cares about
    P&L. Nothing in the accounting depends on the starting balance --
    it is added to both sides.

    PC.4c (NOT BUILT): `store` "memory" or "file" (with `store_path`) records
    the run (spec §5.4); `deaths` kills and restarts it in this process;
    `venue_journal` and `resume` let a second process resume a killed one;
    `at_point` is told of every Point reached. "none" is today's loop.
    """
    if store != "none" or store_path or venue_journal or resume or deaths or at_point:
        raise NotImplementedError(NOT_BUILT)
    if not bars:
        raise ValueError("run_backtest needs at least one bar")
    specs = dict(instruments or {})
    for symbol, spec in specs.items():
        if symbol in contract_sizes and contract_sizes[symbol] != spec.contract_size:
            raise ValueError(
                f"{symbol}: contract size {contract_sizes[symbol]} disagrees with the "
                f"instrument spec's {spec.contract_size}"
            )

    costs = cost_model or ZeroCostModel(contract_sizes=contract_sizes)
    portfolio = Portfolio(
        starting_balance=starting_balance,
        contract_sizes=contract_sizes,
        position_mode=position_mode,
    )
    broker = SimBroker(cost_model=costs, portfolio=portfolio, position_mode=position_mode)
    venue = SimVenue(costs, portfolio, broker)
    book = PositionBook(portfolio, position_mode)
    features = TechnicalFeatureSet([])
    sizing = sizer or FixedQuantitySizer()
    strategy_name = type(strategy).__name__
    orders: list[Order] = []
    fills: list[Fill] = []

    accounts = StopAccounts(contract_sizes)
    applied: dict[str, TargetPosition] = {}  # symbol -> the target last applied
    order_target: dict[str, TargetPosition] = {}  # client_order_id -> its target
    # Each symbol's latest bar: the DECIDING bar for a target in that symbol,
    # whichever symbol's bar is being processed (3c.3, operator 2026-11-23).
    latest_bar: dict[str, Bar] = {}
    waits: list[SizingNote] = []  # the loop's own notes (waits, stops, consumption)
    for bar_index, bar in enumerate(bars):
        # Steps 1-3 and the mark are the VENUE's (PC.4a): it ticks on its own,
        # and the engine then applies what happened, in the venue's order.
        tick = venue.tick(bar)
        # 2. rejected entries consume their target; fills feed the accounts.
        for rejection in tick.rejections:
            if rejection.kind == "entry_stop_reached" and rejection.client_order_id:
                book.consume(order_target[rejection.client_order_id], by="rejected_entry")
        accounts.record_fills(tick.fills, dict(tick.held_before))
        fills.extend(tick.fills)
        # 2b. stop-outs: their overrun, and the target they consume.
        if tick.stop_fills:
            accounts.record_stops(tick.stop_fills, tick.before_stops)
            if bar.symbol in applied:
                book.consume(applied[bar.symbol], by="stop_out")
            fills.extend(tick.stop_fills)
        latest_bar[bar.symbol] = bar
        features.update(bar)
        snapshot = features.snapshot()
        if bar_index < strategy.warmup_bars:
            continue
        targets = strategy.on_bar(bar, snapshot, portfolio)
        for intent_index, target in enumerate(targets):
            if target.symbol not in latest_bar:
                # No close to size from yet. The target waits: targets are
                # restated every bar, so it is sized on its symbol's first bar.
                waits.append(
                    SizingNote(bar.ts_close, target.symbol, "no_bar_yet", Decimal(0), Decimal(0))
                )
                continue
            symbol = target.symbol

            def note(kind: NoteKind, symbol: str = symbol, ts: datetime = bar.ts_close) -> None:
                waits.append(SizingNote(ts, symbol, kind, Decimal(0), Decimal(0)))

            pending = broker.pending_orders()
            committed = _committed(portfolio, pending, symbol)
            opening_pending = book.opening_pending(symbol, pending)
            kind = book.assess(target, committed, opening_pending=opening_pending)
            if kind == "consumed":
                by = book.consumed_by(symbol)
                note("entry_rejected" if by == "rejected_entry" else "stopped_out")
                continue
            if kind == "held":
                continue
            direction = 1 if (target.weight or target.quantity or 0) > 0 else -1
            same_side = committed != 0 and (committed > 0) == (direction > 0)
            moves = (
                same_side
                and target.stop_price is not None
                and target.stop_price != book.stop_in_force(symbol)
            )
            if moves:
                # Decision 5: every open ticket's stop, at the decision.
                if not _move_stops(broker, portfolio, symbol, target.stop_price):
                    note("stop_rejected")  # nothing ordered from this target
                    book.record_rejected_stop(target)  # decision 3
                    continue
                accounts.stops_moved(portfolio.tickets(symbol))
            if kind == "tighten":
                book.record_sizing(target)
                applied[symbol] = target
                continue
            loss = None
            if target.stop_price is not None:
                loss = costs.loss_per_lot_at_stop(
                    "long" if direction > 0 else "short", latest_bar[symbol], target.stop_price
                )
                if loss is None:
                    note("stop_beyond_entry")  # sized to zero, NOT consumed
                    if committed != 0 and not same_side:
                        # Fix 1: a flip into a stop already reached closes
                        # what is held and opens nothing.
                        for order in book.plan(
                            symbol,
                            Decimal(0),
                            pending_orders=pending,
                            intent_id=_client_order_id(strategy_name, symbol, bar, intent_index),
                        ):
                            broker.submit(order)
                            orders.append(order)
                            order_target[order.client_order_id] = target
                    continue
            context = SizingContext(
                bar=latest_bar[symbol],
                committed=committed,
                spec=specs.get(symbol),
                loss_per_lot_at_stop=loss,
            )
            sized = sizing.size(target, portfolio, snapshot, context)
            if kind == "reduce_only" and abs(sized) > abs(committed):
                sized = committed  # a widened or added stop never increases
            book.record_sizing(target)
            applied[symbol] = target
            # Only a risk-sized target (a weight with a stop) has a budget.
            budget = loss if target.weight is not None else None
            # The sized quantity, not the target's own, is what the engine aims
            # for: the sizer alone decides how big a position is. Pending
            # orders count as held (see `_committed`).
            for order in book.plan(
                symbol,
                sized,
                pending_orders=pending,
                intent_id=_client_order_id(strategy_name, symbol, bar, intent_index),
                stop_loss=target.stop_price,
            ):
                broker.submit(order)
                orders.append(order)
                order_target[order.client_order_id] = target
                accounts.budget_for(order.client_order_id, budget)

    never_seen = sorted({note.symbol for note in waits} - set(latest_bar))
    if never_seen:
        raise NoBarForTargetError(
            f"the strategy targeted {never_seen} but no bar for "
            f"{'it' if len(never_seen) == 1 else 'them'} arrived in the whole run, so "
            "those targets were never sized; the feed and the strategy disagree about "
            "the instruments"
        )
    return BacktestResult(
        total_pnl=portfolio.equity - starting_balance,
        final_equity=portfolio.equity,
        realised_pnl=portfolio.realised_pnl,
        unrealised_pnl=portfolio.unrealised_pnl,
        financing_accrued=sum(
            (position.financing_accrued for position in portfolio.positions().values()),
            Decimal(0),
        ),
        orders=tuple(orders),
        fills=tuple(fills),
        unfilled_orders=tuple(broker.pending_orders()),
        bars_processed=len(bars),
        first_bar=bars[0],
        last_bar=bars[-1],
        sizing_notes=tuple(
            sorted([*waits, *getattr(sizing, "notes", ())], key=lambda note: note.ts)
        ),
        pnl_by_symbol={
            symbol: portfolio.realised_pnl_for(symbol) + portfolio.unrealised_pnl_for(symbol)
            for symbol in dict.fromkeys(fill.symbol for fill in fills)
        },
        stop_outs=tuple(accounts.stop_outs),
        rejections=tuple(broker.rejections()),
        final_positions=tuple(broker.positions()),
    )


def _committed(portfolio: PortfolioView, pending_orders: Sequence[Order], symbol: str) -> Decimal:
    """Held plus ordered-but-not-filled, signed.

    LOTS ORDERED AND NOT FILLED ARE AS COMMITTED AS LOTS HELD. Counting only
    filled lots looks correct with one instrument -- each bar fills the
    previous bar's order before the strategy is asked again -- and breaks
    the moment two instruments interleave: a bar for one symbol cannot fill
    the other's pending order, the book looks flat while the order is in
    flight, and the whole position is ordered a second time under a new
    `client_order_id`, which §5.2 idempotency does not stop. The position
    book (`PositionBook.plan`) counts pending orders the same way.
    """
    return portfolio.position_quantity(symbol) + _net_pending_quantity(pending_orders, symbol)


@dataclass(frozen=True)
class VenueTick:
    """What the simulated venue did on one bar, in its order (PC.4a): the
    engine applies it afterwards. `held_before` and `before_stops` are the
    bar's symbol's tickets just before the fills and just before the stops,
    which the overrun accounts need."""

    bar: Bar
    # TEMPORARY (operator, 2026-12-22): a real venue gives no such snapshot. In
    # PC.4c the engine works it out from the numbered venue events and its store.
    held_before: Mapping[str, Decimal]
    fills: tuple[Fill, ...]
    rejections: tuple[Rejection, ...]
    # TEMPORARY, as `held_before`: to be worked out by the engine in PC.4c.
    before_stops: Mapping[str, Position]
    stop_fills: tuple[Fill, ...]


class SimVenue:
    """The simulated venue's side of the loop (PC.4a, spec v3.14): everything
    a real venue does by itself as time passes, which therefore survives the
    engine dying (PC.4c). It owns the broker, the ledger and the cost model,
    and on each bar of a symbol, in order:

      1. charges rollovers in (previous close, this open], on the position as
         it stood BEFORE this bar's fills
      2. fills the orders queued for this symbol at this bar's open; an entry
         whose stop is already reached is rejected (decision B)
      2b. executes every stop of THIS symbol the bar reaches; a rollover
         strictly inside a bar in which a stop fired is refused (case 6)
      3. charges rollovers in (this open, this close], on the position AFTER
         the fills and stops -- a position stopped inside the bar is not
         charged the rollover at its close
      4. marks the symbol at this close, each direction at the price it could
         exit at

    It reads nothing of the engine's. Stays in tests/ until the orchestrator
    is designed, like the rest of this harness.
    """

    def __init__(self, costs: CostModel, portfolio: Portfolio, broker: SimBroker) -> None:
        self._costs = costs
        self._portfolio = portfolio
        self._broker = broker
        self._last_close: dict[str, datetime] = {}

    def submit_by_hand(self, order: Order) -> None:
        """PC.4c (NOT BUILT): an order the engine never sent, as a person at
        the terminal would place it. For the test that an unexplained ticket
        halts a restart."""
        raise NotImplementedError(NOT_BUILT)

    def tick(self, bar: Bar) -> VenueTick:
        portfolio, costs, broker = self._portfolio, self._costs, self._broker
        previous_close = self._last_close.get(bar.symbol)
        if previous_close is not None:
            _accrue_financing(portfolio, costs, bar.symbol, previous_close, bar.ts_open)
        held_before = {p.ticket: p.quantity for p in portfolio.tickets(bar.symbol)}
        seen = len(broker.rejections())
        fills = broker.fill_pending(bar)
        rejections = broker.rejections()[seen:]
        before_stops = {p.ticket: p for p in portfolio.tickets(bar.symbol)}
        stop_fills = broker.execute_stops(bar)
        if stop_fills:
            _refuse_a_rollover_inside(bar, costs, [before_stops[f.ticket] for f in stop_fills])
        _accrue_financing(portfolio, costs, bar.symbol, bar.ts_open, bar.ts_close)
        self._last_close[bar.symbol] = bar.ts_close
        portfolio.mark(
            bar.symbol,
            ExitPrices(
                long_exit=costs.executable_price("sell", bar, bar.close),
                short_exit=costs.executable_price("buy", bar, bar.close),
            ),
        )
        return VenueTick(
            bar=bar,
            held_before=held_before,
            fills=tuple(fills),
            rejections=tuple(rejections),
            before_stops=before_stops,
            stop_fills=tuple(stop_fills),
        )


def _move_stops(broker: SimBroker, portfolio: Portfolio, symbol: str, stop: Decimal) -> bool:
    """Move every open ticket of `symbol` to `stop` (decision 5). False if
    the venue rejected the move (case 4): the old stop stays in force."""
    seen = len(broker.rejections())
    for position in portfolio.tickets(symbol):
        broker.modify_stop(position.ticket, stop)
        if len(broker.rejections()) > seen:
            return False
    return True


def _refuse_a_rollover_inside(bar: Bar, costs: CostModel, stopped: Sequence[Position]) -> None:
    """Case 6: a rollover strictly inside a bar in which a stop fired. The
    window (open, close - 1 microsecond] holds every instant strictly after
    the open and before the close; a charge there means a rollover the stop
    cannot be ordered against. One at the close itself is excluded -- that
    one is decided: the position is gone by then."""
    inside_end = bar.ts_close - timedelta(microseconds=1)
    for position in stopped:
        if costs.financing(position, bar.ts_open, inside_end) != 0:
            raise RolloverInsideStoppedBarError(
                f"{bar.symbol}: a stop fired in the bar opening {bar.ts_open.isoformat()} "
                "and a rollover falls strictly inside that bar; the stop's time inside "
                "the bar is unknown, so the two cannot be ordered (case 6)"
            )


def _accrue_financing(
    portfolio: Portfolio,
    costs: CostModel,
    symbol: str,
    window_start: datetime,
    window_end: datetime,
) -> None:
    """Ask the cost model what the rollovers in this window cost, and put
    it on the position.

    The loop contributes a window and a position and nothing else. It does
    no date arithmetic, counts no nights, and knows nothing about weekends
    or triple days -- all of that is behind the `CostModel` seam, where a
    bug in it cannot reach a run using `ZeroCostModel`.
    """
    # One charge per position (ticket), as MT5 charges swap: under hedging a
    # symbol can hold several, each with its own open time and lots.
    for position in portfolio.tickets(symbol):
        amount = costs.financing(position, window_start, window_end)
        if amount != 0:
            portfolio.accrue_financing(position.ticket, amount)


def _client_order_id(strategy_name: str, symbol: str, bar: Bar, intent_index: int) -> str:
    """Compose the deterministic intent id required by §5.2.

    Derived from strategy name, the PROCESSED bar's symbol and close time,
    the target's symbol, and the index of the intent within that bar, so an
    identical run produces identical ids and a retry after a crash carries
    the id the broker already knows. The processed bar's symbol is there
    since v3.14 (PC.4a): without it, two bars closing at the same instant
    gave two different decisions for one symbol the same id, and the venue
    dropped the second as a duplicate.

    It is composed as text rather than run through Python's `hash()`,
    which §5.2 names literally: `hash()` on strings is salted per process
    (PYTHONHASHSEED), so identical runs would produce different ids and
    determinism -- the property that makes a result reproducible at all --
    would be lost.
    """
    return f"{strategy_name}:{bar.symbol}@{bar.ts_close.isoformat()}:{symbol}:{intent_index}"


def _net_pending_quantity(orders: Sequence[Order], symbol: str) -> Decimal:
    """Signed lots ordered for `symbol` and not yet filled. Positive is
    buying, negative is selling, and a buy and a sell of the same size
    cancel -- they leave the position where it is."""
    total = Decimal(0)
    for order in orders:
        if order.symbol == symbol:
            total += order.quantity if order.side == "buy" else -order.quantity
    return total


def merge_bars(series: Mapping[str, Sequence[Bar]], order: Sequence[str]) -> list[Bar]:
    """Several instruments' bars as one stream: by bar open, and at a shared
    open by `order` -- the SAME-TIMESTAMP PROCESSING ORDER, stated by the
    caller, never left to file or dictionary order (3c.4, operator
    2026-11-23). It matters: a bar processed first at an instant is marked
    before the others decide at that instant.

    `order` must name each symbol exactly once. A series must hold only its
    own symbol's bars, and no instant twice.
    """
    if len(set(order)) != len(order) or set(order) != set(series):
        raise ValueError(
            f"the processing order {list(order)} must name each of {sorted(series)} exactly once"
        )
    for symbol, bars in series.items():
        strangers = {bar.symbol for bar in bars} - {symbol}
        if strangers:
            raise ValueError(f"bars of {sorted(strangers)} filed under {symbol}")
        opens = [bar.ts_open for bar in bars]
        if len(set(opens)) != len(opens):
            raise ValueError(f"{symbol} has a bar opening at the same instant twice")
    rank = {symbol: index for index, symbol in enumerate(order)}
    return sorted(
        (bar for bars in series.values() for bar in bars),
        key=lambda bar: (bar.ts_open, rank[bar.symbol]),
    )


def load_bars_from_csv(path: Path, symbol: str) -> list[Bar]:
    """Read a fixture CSV into `Bar` objects, in file order.

    Expected header -- exactly these names, in any order:

        ts_open,ts_close,open,high,low,close,volume,spread

    `spread` is in PRICE units, not points: the conversion happened at the
    feed, when the fixture was exported. A fixture without the column is
    rejected rather than defaulted to zero, because a spread-less bar
    would price a backtest as though crossing were free.

    Timestamps are ISO-8601 and must carry an offset:
    "2026-01-05 13:45:00+00:00" or "2026-01-05T13:45:00Z". An offset other
    than UTC is converted; a timestamp with no offset at all is rejected
    rather than assumed to be UTC. Four clocks are in play on this project
    -- operator UTC+4, MT5 server UTC+2/+3, the firm's accounting day, and
    internal UTC -- so "it's probably UTC" is wrong more often than right.

    Prices are read as text straight into `Decimal`, never through
    `float()`. 1.1005 is not exactly representable as a float, and one
    float anywhere in the accounting path is enough to make a
    to-the-cent comparison fail for reasons that have nothing to do with
    the engine.

    Rows are used in file order. They are not sorted, deduplicated or
    gap-filled: a fixture spanning a weekend simply has Friday's last bar
    followed by Monday's first, which is what stored data looks like
    (Appendix B.6).
    """
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if not rows:
        raise ValueError(f"fixture {path} has a header but no data rows")
    missing = [column for column in CSV_COLUMNS if column not in rows[0]]
    if missing:
        raise ValueError(
            f"fixture {path} is missing column(s): {', '.join(missing)}. "
            f"Expected header: {','.join(CSV_COLUMNS)}"
        )
    return [
        Bar(
            symbol=symbol,
            ts_open=_parse_utc(row["ts_open"]),
            ts_close=_parse_utc(row["ts_close"]),
            open=Decimal(row["open"].strip()),
            high=Decimal(row["high"].strip()),
            low=Decimal(row["low"].strip()),
            close=Decimal(row["close"].strip()),
            volume=Decimal(row["volume"].strip()),
            is_final=True,
            spread=Decimal(row["spread"].strip()),
        )
        for row in rows
    ]


def _parse_utc(text: str) -> datetime:
    parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(
            f"timestamp {text!r} has no UTC offset. Write it as "
            "'2026-01-05 13:45:00+00:00' or '2026-01-05T13:45:00Z' -- a bare "
            "timestamp is ambiguous between four clocks on this project"
        )
    return parsed.astimezone(UTC)
