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

import copy
import csv
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from engine.brokers.base import BrokerOrderRef, Rejection
from engine.brokers.sim import SimBroker
from engine.core.instruments import InstrumentSpec
from engine.core.portfolio import ExitPrices, Portfolio, PortfolioView, Position
from engine.core.positions import PositionBook
from engine.core.stop_accounts import StopAccounts, StopOut  # noqa: F401 -- StopOut re-exported
from engine.core.types import Bar, Fill, Order, PositionMode, TargetPosition
from engine.costs.base import CostModel
from engine.costs.zero import ZeroCostModel
from engine.features.technical import TechnicalFeatureSet
from engine.persistence.records import VENUE_EVENT, venue_event
from engine.persistence.state_store import (
    CorruptStoreError,
    FileStateStore,
    MemoryStateStore,
    Record,
    StateStore,
)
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


# --- PC.4c: the restart (docs/state.md, "PC.4c -- the restart: design"; spec
# v3.15-v3.16 §5.3). Named points where a test may kill the engine, deaths,
# and what a restart halts on.
TEST_IDENTITY = "c4" * 32  # open case 1: the identity of every test store

# Every named place in one bar where a test may kill the engine, in the order
# an uninterrupted bar reaches them.
DEATH_POINTS: tuple[str, ...] = (
    "venue_mid_instant",  # the venue has ticked one bar of an instant, not the next
    "bar_start",  # the venue has ticked every bar of the instant; nothing recorded
    "event_recorded",  # after one venue_event record (the nth of the instant)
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
    through `downtime_instants` whole INSTANTS alone -- every bar sharing a
    close time (operator, 2026-12-23) -- cut at the end of the data.
    `during_downtime`, if given, is done to the venue at the START of the
    downtime, so the downtime bars can fill what it sends."""

    at: Point
    downtime_instants: int = 0
    during_downtime: Callable[[SimVenue], None] | None = None


class Killed(BaseException):
    """Raised at a death point. A BaseException so no `except Exception` in
    the engine can swallow it, as nothing can catch a real kill."""


class RestartHaltError(RuntimeError):
    """A restart found something it must not trade around: halt."""


class UnexplainedPositionError(RestartHaltError):
    """The venue holds a ticket, a pending order, or reported a fill, that no
    saved intent explains (spec §5.3 step 4): halt before sending anything."""


class PartialCloseError(RestartHaltError):
    """Operator decision D: a saved close could now close only part of its
    lots. Halts the backtest; the live rule is a phase 7 decision."""


class StopMismatchError(RestartHaltError):
    """Operator decision E: a resolved restart left a venue ticket's stop
    different from the engine's stop in force for its symbol."""


class LookAheadError(RuntimeError):
    """An order filled at, or a stop triggered from, a price earlier than the
    decision that created it (operator decision, 2026-12-23): halt."""


class StopRestoreRefusedError(RestartHaltError):
    """Operator decision B: a ticket already loosened could not be moved back
    to its old stop."""


def saved_close_action(
    order: Order, positions: Mapping[str, Position], mode: PositionMode
) -> Literal["send", "nothing_to_close"]:
    """What a restart does with a saved, unsent close (decision D): send it if
    its position still holds all its lots, cancel it if nothing is left to
    close, halt (`PartialCloseError`) if only part is."""
    if mode == "hedging":
        held = positions.get(order.closes_ticket) if order.closes_ticket is not None else None
        if held is not None and held.symbol != order.symbol:
            held = None
    else:
        held = positions.get(order.symbol)  # under netting the ticket is the symbol
    if held is None or (held.quantity > 0) == (order.side == "buy"):
        return "nothing_to_close"
    if abs(held.quantity) < order.quantity:
        raise PartialCloseError(
            f"{order.symbol}: saved close {order.client_order_id} of {order.quantity} lots, but "
            f"ticket {held.ticket} now holds {abs(held.quantity)}; only part could be closed "
            "(operator decision D: halt; the live rule is a phase 7 decision)"
        )
    return "send"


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
    # Test 6 (operator): at each restart's end, every venue ticket's (symbol,
    # stop) and the engine's stop in force per symbol, for checking rule E.
    restart_states: tuple = ()
    # Every (life, stream position) fed to the features, in order: no bar may
    # be fed twice in one life (operator, 2026-12-23).
    feeds: tuple = ()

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


def run_backtest(  # noqa: PLR0912, PLR0913, PLR0915 -- one argument per component and run choice; one driver
    bars: Sequence[Bar],
    strategy: Strategy,
    *,
    position_mode: PositionMode,
    contract_sizes: Mapping[str, Decimal],
    starting_balance: Decimal = Decimal(0),
    cost_model: CostModel | None = None,
    sizer: Sizer | None = None,
    instruments: Mapping[str, InstrumentSpec] | None = None,
    features: Any = None,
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

    PC.4c (spec v3.15-v3.16 §5.3, §5.4): every run is recorded in a store --
    "none" and "memory" in memory, "file" in `store_path` -- and the result
    is read back from it. `features` is the run's feature set (default:
    none). `deaths` kills the engine at named Points and restarts it from
    the file store in this process, the venue living on; `venue_journal` and
    `resume` let a second PROCESS resume a killed one; `at_point` is told of
    every Point reached. A memory store refuses deaths and resume.
    """
    if not bars:
        raise ValueError("run_backtest needs at least one bar")
    specs = dict(instruments or {})
    for symbol, spec in specs.items():
        if symbol in contract_sizes and contract_sizes[symbol] != spec.contract_size:
            raise ValueError(
                f"{symbol}: contract size {contract_sizes[symbol]} disagrees with the "
                f"instrument spec's {spec.contract_size}"
            )
    _refuse_a_bad_stream(bars)
    if store in ("none", "memory"):
        if deaths or resume:
            raise ValueError(
                "a memory store cannot die or resume: nothing of it survives the process"
            )
        if store_path is not None:
            raise ValueError("a memory store takes no path")
    elif store == "file":
        if store_path is None:
            raise ValueError("a file store needs a path; there is no default")
    else:
        raise ValueError(f"store must be 'none', 'memory' or 'file', got {store!r}")
    if resume and venue_journal is None:
        raise ValueError("a resume in a new process needs the venue's journal")

    costs = cost_model or ZeroCostModel(contract_sizes=contract_sizes)
    feature_set = features if features is not None else TechnicalFeatureSet([])
    sizing = sizer or FixedQuantitySizer()
    # Fresh copies for every restarted life, taken before anything runs: a new
    # process starts from the same code and configuration, with no state.
    pristine = copy.deepcopy((strategy, sizing, costs, feature_set))
    account = {
        "starting_balance": starting_balance,
        "contract_sizes": contract_sizes,
        "position_mode": position_mode,
    }
    if resume:
        assert venue_journal is not None
        venue = SimVenue.reopen(venue_journal, costs, **account)
    else:
        venue = SimVenue.create(costs, journal=venue_journal, **account)
    run = _Run(
        bars=list(bars),
        specs=specs,
        contract_sizes=dict(contract_sizes),
        position_mode=position_mode,
        starting_balance=starting_balance,
        deaths=list(deaths),
        at_point=at_point,
        life=1 if resume else 0,
    )

    def open_store(new: bool) -> StateStore:
        if store != "file":
            return MemoryStateStore(run_id="backtest", manifest_hash=TEST_IDENTITY)
        assert store_path is not None
        if new:
            return FileStateStore.create(store_path, run_id="backtest", manifest_hash=TEST_IDENTITY)
        return FileStateStore.open(store_path, manifest_hash=TEST_IDENTITY)

    components = (strategy, sizing, costs, feature_set)
    fresh = not resume
    try:
        while True:
            state = open_store(new=fresh)
            try:
                engine = _Engine(run, venue, state, *components)
                if fresh:
                    engine.start()
                else:
                    # Before anything is read from it, the simulated venue
                    # finishes the instant it is in (operator, 2026-12-23).
                    _venue_finishes_instant(venue, run)
                    engine.restart()
                engine.run_bars()
                return engine.result()
            except Killed:
                death = run.deaths.pop(0)
                state.close()  # as a dead process's handle and lock are released
                if death.during_downtime is not None:
                    death.during_downtime(venue)
                _venue_finishes_instant(venue, run)  # time passes for the venue
                for _ in range(death.downtime_instants):  # then whole instants
                    if venue.ticked < len(run.bars):
                        first, last = run.instant_of(venue.ticked)
                        for k in range(first, last + 1):
                            venue.tick(run.bars[k])
                components = copy.deepcopy(pristine)
                fresh = False
                run.life += 1
            finally:
                state.close()
    finally:
        venue.close()


@dataclass
class _Run:
    """What outlives each life of the engine within one run_backtest call:
    the data, the deaths still to come, and every Point reached."""

    bars: list[Bar]
    specs: dict[str, InstrumentSpec]
    contract_sizes: dict[str, Decimal]
    position_mode: PositionMode
    starting_balance: Decimal
    deaths: list[Death]
    at_point: Callable[[Point], None] | None
    life: int
    points: list[Point] = field(default_factory=list)
    feeds: list[tuple[int, int]] = field(default_factory=list)
    restart_states: list[dict[str, Any]] = field(default_factory=list)
    _counts: dict[tuple[str, int, int], int] = field(default_factory=dict)
    _instants: list[tuple[int, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # An INSTANT is every bar with the same close time (operator decision,
        # 2026-12-23): consecutive bars of the stream sharing a close time.
        start = 0
        for k in range(1, len(self.bars) + 1):
            if k == len(self.bars) or self.bars[k].ts_close != self.bars[start].ts_close:
                self._instants += [(start, k - 1)] * (k - start)
                start = k

    def instant_of(self, position: int) -> tuple[int, int]:
        """The first and last stream positions of `position`'s instant."""
        return self._instants[position]

    def point(self, name: str, bar_index: int) -> None:
        key = (name, bar_index, self.life)
        occurrence = self._counts.get(key, 0)
        self._counts[key] = occurrence + 1
        reached = Point(name, bar_index, occurrence, self.life)
        self.points.append(reached)
        if self.at_point is not None:
            self.at_point(reached)
        if self.deaths and self.deaths[0].at == reached:
            raise Killed(reached)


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


# --- values as records hold them ------------------------------------------------


def _target_dict(target: TargetPosition) -> dict[str, Any]:
    return asdict(target)


def _target_from(data: Mapping[str, Any]) -> TargetPosition:
    return TargetPosition(**data)


def _order_from(data: Mapping[str, Any]) -> Order:
    return Order(**{k: v for k, v in data.items() if k not in ("kind", "status")})


def _note_dict(note: SizingNote) -> dict[str, Any]:
    return asdict(note)


def _direction(target: TargetPosition) -> int:
    size = target.weight if target.weight is not None else target.quantity
    assert size is not None
    return 1 if size > 0 else -1


class _Engine:
    """One life of the engine (PC.4c): everything here is lost when it dies,
    and rebuilt by `restart` from the store alone -- never from the venue,
    whose positions and events it only reads, as a live engine would.

    Every state change is a record, written before anything that depends on
    it (spec §5.3 v3.15): `_write` appends it and then absorbs it, so the
    engine's own bookkeeping (intents, order statuses, watermark, cursor,
    notes, the ticket ledger) is always what the records say. The book and
    the stop accounts report their own changes to a buffer, which the next
    record carries as its effects."""

    def __init__(  # noqa: PLR0913, PLR0917 -- one argument per component
        self,
        run: _Run,
        venue: SimVenue,
        store: StateStore,
        strategy: Strategy,
        sizer: Sizer,
        costs: CostModel,
        features: Any,
    ) -> None:
        self._run, self._venue, self._store = run, venue, store
        self._strategy, self._sizer, self._costs, self._features = strategy, sizer, costs, features
        self._name = type(strategy).__name__
        self._mode = run.position_mode
        self._buffer: list[Mapping[str, Any]] = []
        self._book = PositionBook(venue.portfolio, self._mode, journal=self._buffer.append)
        self._accounts = StopAccounts(run.contract_sizes, journal=self._buffer.append)
        # The engine's own ticket ledger (item 5 of the design): only the fill
        # events it has applied, in cursor order. Just before an event it IS
        # the account as it stood before that event.
        self._ledger = Portfolio(
            starting_balance=Decimal(0),
            contract_sizes=run.contract_sizes,
            position_mode=self._mode,
        )
        self._applied: dict[str, TargetPosition] = {}
        self._intents: dict[str, dict[str, Any]] = {}  # in record order
        self._order_of: dict[str, tuple[str, Mapping[str, Any]]] = {}
        self._status: dict[str, str] = {}
        self._links: dict[str, str] = {}  # ticket -> client order id that opened it
        self._attempts: dict[str, Mapping[str, Any]] = {}  # without an outcome
        self._cursor = 0
        self._watermark = -1
        self._skipped: set[int] = set()
        self._restart_records = 0
        self._notes: list[SizingNote] = []
        self._sizer_notes: list[SizingNote] = []
        self._rejections: list[Rejection] = []
        self._latest_bar: dict[str, Bar] = {}
        # Each ticket's stop was set no earlier than this: the fill that
        # attached it, or the decision that moved it (the look-ahead check).
        self._stop_since: dict[str, datetime] = {}
        self._next = 0
        self._finishing: int | None = None

    # --- records --------------------------------------------------------------

    def _take(self) -> list[Mapping[str, Any]]:
        effects = list(self._buffer)
        self._buffer.clear()
        return effects

    def _write(self, record_type: str, data: Mapping[str, Any]) -> None:
        self._absorb(self._store.append(record_type, data), rebuild=False)

    def _absorb(self, record: Record, *, rebuild: bool) -> None:  # noqa: PLR0912, PLR0915 -- one branch per record type
        data = record.data
        for effect in data.get("effects", []):
            op = effect["op"]
            if op.startswith("book."):
                if rebuild:
                    self._book.apply_effect(effect)
            elif op.startswith("accounts."):
                if rebuild:
                    self._accounts.apply_effect(effect)
            elif op == "engine.applied":
                self._applied[effect["symbol"]] = _target_from(effect["target"])
            elif op == "intent.order_status":
                self._status[effect["client_order_id"]] = effect["status"]
            elif op == "engine.ticket_link":
                self._links[effect["ticket"]] = effect["client_order_id"]
            else:
                raise ValueError(f"record {record.seq}: unknown effect {op!r}")
        kind = record.type
        if kind == VENUE_EVENT:
            if data["cursor"] != self._cursor + 1:
                raise CorruptStoreError(
                    f"record {record.seq}: venue cursor {data['cursor']} after {self._cursor}"
                )
            self._cursor = data["cursor"]
            event = data["event"]
            if event["kind"] == "fill":
                fill = Fill(**event["fill"])
                self._ledger.apply_fill(fill)
                placed = self._order_of.get(fill.client_order_id)
                if fill.trigger == "order" and placed and placed[1]["stop_loss"] is not None:
                    self._stop_since[fill.ticket] = fill.ts
            else:
                self._rejections.append(Rejection(**event["rejection"]))
        elif kind == "stop_move_attempt":
            self._attempts[data["intent_id"]] = data
        elif kind == "intent":
            self._attempts.pop(data["intent_id"], None)
            self._intents[data["intent_id"]] = dict(data)
            for ticket, result in ((data["stop_move"] or {}).get("tickets") or {}).items():
                if result in ("moved", "restored"):
                    self._stop_since[ticket] = data["bar"]["ts_close"]
            for order in data["orders"]:
                self._order_of[order["client_order_id"]] = (data["intent_id"], order)
                self._status[order["client_order_id"]] = "unsent"
            self._notes += [SizingNote(**note) for note in data["notes"]]
            self._sizer_notes += [SizingNote(**note) for note in data["sizer_notes"]]
            if data["rejection"] is not None:
                self._rejections.append(Rejection(**data["rejection"]))
        elif kind == "order_sent":
            if self._status.get(data["client_order_id"]) == "unsent":
                self._status[data["client_order_id"]] = "sent"
        elif kind == "order_cancelled":
            self._status[data["client_order_id"]] = "cancelled"
        elif kind == "watermark":
            self._watermark = data["position"]
        elif kind == "bar_skipped":
            self._skipped.add(data["bar"]["position"])
        elif kind == "restart":
            self._restart_records = data["number"]
        else:
            raise ValueError(f"record {record.seq}: unknown record type {kind!r}")

    def _ref(self, position: int) -> dict[str, Any] | None:
        if position < 0:
            return None
        bar = self._run.bars[position]
        return {"symbol": bar.symbol, "ts_close": bar.ts_close, "position": position}

    def _point(self, name: str, bar_index: int) -> None:
        self._run.point(name, bar_index)

    # --- venue events ---------------------------------------------------------

    def _pending_attempt(self, symbol: str) -> Mapping[str, Any] | None:
        for attempt in self._attempts.values():
            if attempt["target"]["symbol"] == symbol:
                return attempt
        return None

    def _event_effects(
        self, event: Mapping[str, Any], previous: Mapping[str, Any] | None
    ) -> list[Mapping[str, Any]]:
        own: list[Mapping[str, Any]] = []
        if event["kind"] == "entry_rejected":
            rejection = Rejection(**event["rejection"])
            if rejection.client_order_id not in self._order_of:
                raise UnexplainedPositionError(
                    f"the venue rejected order {rejection.client_order_id}, which no saved "
                    "intent placed"
                )
            intent_id, _ = self._order_of[rejection.client_order_id]
            self._book.consume(
                _target_from(self._intents[intent_id]["target"]), by="rejected_entry"
            )
            own.append(
                {
                    "op": "intent.order_status",
                    "client_order_id": rejection.client_order_id,
                    "status": "rejected",
                }
            )
            return [*self._take(), *own]
        fill = Fill(**event["fill"])
        before = self._ledger.positions().get(fill.ticket)
        if fill.trigger == "order":
            if fill.client_order_id not in self._order_of:
                raise UnexplainedPositionError(
                    f"the venue filled order {fill.client_order_id} (ticket {fill.ticket}), "
                    "which no saved intent placed"
                )
            intent_id, order = self._order_of[fill.client_order_id]
            decided = self._intents[intent_id]["bar"]["ts_close"]
            if fill.ts < decided:
                raise LookAheadError(
                    f"order {fill.client_order_id} filled at {fill.ts.isoformat()}, a price from "
                    f"before its decision at {decided.isoformat()}"
                )
            held = {fill.ticket: before.quantity if before is not None else Decimal(0)}
            self._accounts.record_fills([fill], held)
            own.append(
                {
                    "op": "intent.order_status",
                    "client_order_id": fill.client_order_id,
                    "status": "filled",
                }
            )
            if order["kind"] == "open":
                own.append(
                    {
                        "op": "engine.ticket_link",
                        "ticket": fill.ticket,
                        "client_order_id": fill.client_order_id,
                    }
                )
            return [*self._take(), *own]
        if before is None or fill.ticket not in self._links:
            raise UnexplainedPositionError(
                f"the venue stopped ticket {fill.ticket}, which no saved intent opened"
            )
        since = self._stop_since.get(fill.ticket)
        if since is not None and fill.ts < since:
            raise LookAheadError(
                f"ticket {fill.ticket} stopped at {fill.ts.isoformat()}, a price from before its "
                f"stop was set at {since.isoformat()}"
            )
        attempt = self._pending_attempt(fill.symbol)
        if attempt is not None and fill.ticket in attempt["tickets"]:
            self._accounts.stops_moved([before])  # decision A: counts as moved
        self._accounts.record_stops([fill], {fill.ticket: before})
        first = not (
            previous is not None
            and previous["kind"] == "fill"
            and previous["fill"]["trigger"] == "stop_loss"
            and previous["fill"]["symbol"] == fill.symbol
            and previous["fill"]["ts"] == fill.ts
        )
        if first and fill.symbol in self._applied:
            if attempt is not None:  # decision A: the attempted target too
                self._book.record_rejected_stop(_target_from(attempt["target"]))
            self._book.consume(self._applied[fill.symbol], by="stop_out")
        return self._take()

    def _apply_new_events(self, name: str, bar_index: int) -> None:
        events = self._venue.events
        while self._cursor < len(events):
            event = events[self._cursor]
            previous = events[self._cursor - 1] if self._cursor else None
            effects = self._event_effects(event, previous)
            self._write(*venue_event(self._cursor + 1, event, effects))
            self._point(name, bar_index)

    # --- the loop ---------------------------------------------------------------

    def start(self) -> None:
        self._next = 0

    def _feed(self, position: int) -> None:
        self._run.feeds.append((self._run.life, position))
        bar = self._run.bars[position]
        self._latest_bar[bar.symbol] = bar
        self._features.update(bar)

    def run_bars(self) -> None:
        """Instant by instant (operator decision, 2026-12-23): the venue
        processes every bar of the instant; the engine then records all its
        events and feeds every bar to the features and the deciding bars; only
        then is each bar decided, in the stated order. A restart that finishes
        an instant starts at its first undecided bar."""
        run, venue = self._run, self._venue
        position = self._next
        while position < len(run.bars):
            first, last = run.instant_of(position)
            if self._finishing != position:
                for k in range(first, last + 1):
                    if venue.ticked <= k:
                        venue.tick(run.bars[k])
                        if k < last:  # between two bars of one instant, at the venue
                            self._point("venue_mid_instant", k)
                self._point("bar_start", first)
                self._apply_new_events("event_recorded", first)
                for k in range(first, last + 1):
                    self._feed(k)
            self._finishing = None
            for k in range(position, last + 1):
                self._decide_bar(k)
            position = last + 1

    def _decide_bar(self, j: int) -> None:
        bar = self._run.bars[j]
        snapshot = self._features.snapshot()
        targets = (
            self._strategy.on_bar(bar, snapshot, self._venue.portfolio)
            if j >= self._strategy.warmup_bars
            else []
        )
        for index, target in enumerate(targets):
            if _client_order_id(self._name, target.symbol, bar, index) in self._intents:
                continue  # saved before a death; its orders were resolved on restart
            sent = self._decide(
                j,
                index,
                target,
                attempt=None,
                names=("attempt_recorded", "stop_modified", "intent_recorded"),
            )
            for client_order_id in sent:
                self._send(client_order_id, j, ("order_submitted", "order_sent_recorded"))
        self._point("bar_decided", j)
        self._write("watermark", self._ref(j) or {})
        self._point("watermark_recorded", j)

    def _send(self, client_order_id: str, bar_index: int, names: tuple[str, str]) -> None:
        _, order = self._order_of[client_order_id]
        self._venue.submit(_order_from(order))
        self._point(names[0], bar_index)
        self._write("order_sent", {"client_order_id": client_order_id})
        self._point(names[1], bar_index)

    def _order_dicts(self, orders: Sequence[Order], committed: Decimal) -> list[dict[str, Any]]:
        """Each order as its intent record keeps it, with its kind: "open" or
        "close". Under netting, walked from held-plus-pending (a flip is two
        orders since v3.16, so no order is both)."""
        out, position = [], committed
        for order in orders:
            signed = order.quantity if order.side == "buy" else -order.quantity
            if self._mode == "hedging":
                opens = order.closes_ticket is None
            else:
                opens = position == 0 or (signed > 0) == (position > 0)
            out.append({**asdict(order), "kind": "open" if opens else "close", "status": "unsent"})
            position += signed
        return out

    def _decide(  # noqa: PLR0911, PLR0912, PLR0915 -- the decision table of §2.10, as the harness had it
        self,
        j: int,
        index: int,
        target: TargetPosition,
        *,
        attempt: Mapping[str, Any] | None,
        names: tuple[str, str, str],
    ) -> list[str]:
        """Decide one target and write its intent record (and, for a stop
        move, its attempt first). Returns the client order ids to send. With
        `attempt`, resumes a decision whose attempt was saved without an
        outcome, no newer bar having closed (restart)."""
        name_attempt, name_modify, name_intent = names
        bar = self._run.bars[j]
        venue, book = self._venue, self._book
        symbol = target.symbol
        intent_id = _client_order_id(self._name, symbol, bar, index)
        base = {
            "intent_id": intent_id,
            "bar": self._ref(j),
            "index": index,
            "target": _target_dict(target),
        }
        notes: list[dict[str, Any]] = []
        sizer_notes: list[dict[str, Any]] = []
        engine_effects: list[Mapping[str, Any]] = []

        def note(kind: NoteKind) -> None:
            notes.append(_note_dict(SizingNote(bar.ts_close, symbol, kind, Decimal(0), Decimal(0))))

        def applied() -> None:
            engine_effects.append(
                {"op": "engine.applied", "symbol": symbol, "target": _target_dict(target)}
            )

        def finish(
            outcome: str,
            orders: Sequence[Order] = (),
            committed: Decimal = Decimal(0),
            stop_move: Mapping[str, Any] | None = None,
            rejection: Rejection | None = None,
        ) -> list[str]:
            order_dicts = self._order_dicts(orders, committed)
            self._write(
                "intent",
                {
                    **base,
                    "outcome": outcome,
                    "notes": notes,
                    "sizer_notes": sizer_notes,
                    "stop_move": stop_move,
                    "rejection": asdict(rejection) if rejection is not None else None,
                    "orders": order_dicts,
                    "orders_skipped": False,
                    "effects": [*self._take(), *engine_effects],
                },
            )
            self._point(name_intent, j)
            return [order["client_order_id"] for order in order_dicts]

        if symbol not in self._latest_bar:
            # No close to size from yet. The target waits: targets are
            # restated every bar, so it is sized on its symbol's first bar.
            note("no_bar_yet")
            return finish("no_bar_yet")
        pending = venue.pending_orders()
        committed = _committed(venue.portfolio, pending, symbol)
        opening_pending = book.opening_pending(symbol, pending)
        kind = book.assess(target, committed, opening_pending=opening_pending)
        if kind == "consumed":
            by = book.consumed_by(symbol)
            note("entry_rejected" if by == "rejected_entry" else "stopped_out")
            return finish("consumed")
        if kind == "held":
            return finish("held")
        direction = _direction(target)
        same_side = committed != 0 and (committed > 0) == (direction > 0)
        moves = (
            same_side
            and target.stop_price is not None
            and target.stop_price != book.stop_in_force(symbol)
        )
        if attempt is not None and not moves:
            raise RuntimeError(f"{intent_id}: a saved stop-move attempt no longer moves a stop")
        stop_move = None
        if moves:
            # Decision 5: every open ticket's stop, at the decision -- saved as
            # an attempt first (operator decision 1, 2026-12-23).
            stop = target.stop_price
            old = book.stop_in_force(symbol)
            if attempt is None:
                tickets = [position.ticket for position in venue.portfolio.tickets(symbol)]
                self._write(
                    "stop_move_attempt", {**base, "stop": stop, "old_stop": old, "tickets": tickets}
                )
                self._point(name_attempt, j)
            else:
                tickets = list(attempt["tickets"])
            results: dict[str, str] = {}
            rejection = None
            for ticket in tickets:
                if rejection is not None:
                    results[ticket] = "not_sent"
                    continue
                held = venue.portfolio.positions().get(ticket)
                if attempt is not None and held is not None and held.stop_loss == stop:
                    results[ticket] = "moved"  # reached before the death
                    continue
                rejection = venue.modify_stop(ticket, stop)
                self._point(name_modify, j)
                results[ticket] = "rejected" if rejection is not None else "moved"
            stop_move = {"stop": stop, "old_stop": old, "tickets": results}
            if rejection is not None:
                note("stop_rejected")  # nothing ordered from this target
                book.record_rejected_stop(target)  # decision 3
                return finish("stop_rejected", stop_move=stop_move, rejection=rejection)
            self._accounts.stops_moved(venue.portfolio.tickets(symbol))
        if kind == "tighten":
            book.record_sizing(target)
            applied()
            return finish("tighten", stop_move=stop_move)
        loss = None
        if target.stop_price is not None:
            loss = self._costs.loss_per_lot_at_stop(
                "long" if direction > 0 else "short", self._latest_bar[symbol], target.stop_price
            )
            if loss is None:
                note("stop_beyond_entry")  # sized to zero, NOT consumed
                orders: list[Order] = []
                if committed != 0 and not same_side:
                    # Fix 1: a flip into a stop already reached closes what is
                    # held and opens nothing.
                    orders = book.plan(
                        symbol, Decimal(0), pending_orders=pending, intent_id=intent_id
                    )
                return finish("stop_beyond_entry", orders, committed, stop_move)
        context = SizingContext(
            bar=self._latest_bar[symbol],
            committed=committed,
            spec=self._run.specs.get(symbol),
            loss_per_lot_at_stop=loss,
        )
        seen = len(getattr(self._sizer, "notes", ()))
        sized = self._sizer.size(target, venue.portfolio, self._features.snapshot(), context)
        sizer_notes += [_note_dict(n) for n in list(getattr(self._sizer, "notes", ()))[seen:]]
        if kind == "reduce_only" and abs(sized) > abs(committed):
            sized = committed  # a widened or added stop never increases
        book.record_sizing(target)
        applied()
        # Only a risk-sized target (a weight with a stop) has a budget.
        budget = loss if target.weight is not None else None
        orders = book.plan(
            symbol,
            sized,
            pending_orders=pending,
            intent_id=intent_id,
            stop_loss=target.stop_price,
        )
        for order in orders:
            self._accounts.budget_for(order.client_order_id, budget)
        return finish("sized", orders, committed, stop_move)

    # --- the restart (spec §5.3 v3.15-v3.16) --------------------------------------

    def restart(self) -> None:
        for record in self._store.records():
            self._absorb(record, rebuild=True)
        if self._buffer:
            raise RuntimeError("rebuilding the store reported changes; it must report none")
        venue, bars = self._venue, self._run.bars
        newest = venue.ticked - 1
        for position in range(newest + 1):  # warm-up: features and deciding bars
            self._feed(position)
        # The first undecided bar, and whether a LATER INSTANT (a later close
        # time, not a later bar of the same instant) has closed since.
        after = self._watermark + 1
        newer = after <= newest and bars[newest].ts_close > bars[after].ts_close
        self._point("restart_opened", newest)
        self._write(
            "restart",
            {
                "number": self._restart_records + 1,
                "watermark": self._ref(self._watermark),
                "newest": self._ref(newest),
                "missed": self._missed(after, newest) if newer else None,
                "cursor_seen": len(venue.events),
            },
        )
        self._point("restart_recorded", newest)
        self._apply_new_events("restart_event_recorded", newest)
        self._check_explained()
        for attempt in list(self._attempts.values()):
            if newer:
                self._resolve_after_newer(attempt, newest)
            else:
                position = attempt["bar"]["position"]
                self._decide(
                    position,
                    attempt["index"],
                    _target_from(attempt["target"]),
                    attempt=attempt,
                    names=("", "restart_stop_modified", "restart_outcome_recorded"),
                )
        if newer:  # every undecided bar of the unfinished instant
            for k in range(after, self._run.instant_of(after)[1] + 1):
                if k not in self._skipped:
                    self._write("bar_skipped", {"bar": self._ref(k), "newest": self._ref(newest)})
                    self._point("restart_bar_skipped", newest)
        self._resolve_saved_orders(newest)
        self._check_stops()
        self._point("restart_done", newest)
        if after <= newest and not newer:
            self._next = self._finishing = after
        else:
            self._next = newest + 1

    def _missed(self, after: int, newest: int) -> dict[str, int] | None:
        """The bars closed while the engine was down beyond the unfinished
        instant (whose undecided bars are skipped, one record each): never
        decided, named here."""
        first = self._run.instant_of(after)[1] + 1
        return {"first": first, "last": newest} if first <= newest else None

    def _check_explained(self) -> None:
        """Spec §5.3 step 4: every ticket and every pending order at the
        venue must be explained by a saved intent; otherwise halt."""
        for position in self._venue.positions():
            if position.ticket not in self._links:
                raise UnexplainedPositionError(
                    f"the venue holds ticket {position.ticket} ({position.symbol}, "
                    f"{position.quantity} lots), which no saved intent opened"
                )
        for order in self._venue.pending_orders():
            if order.client_order_id not in self._order_of:
                raise UnexplainedPositionError(
                    f"the venue holds pending order {order.client_order_id}, which no saved "
                    "intent placed"
                )

    def _resolve_after_newer(self, attempt: Mapping[str, Any], newest: int) -> None:
        """Operator decisions A and B: an attempt without an outcome, after a
        newer bar. Tickets gone are recorded, never sent; the move is finished
        only where it tightens or adds a stop; a ticket already loosened is
        moved back to the old stop, and a refusal is recorded, then halts."""
        target = _target_from(attempt["target"])
        symbol, new, old = target.symbol, attempt["stop"], attempt["old_stop"]
        direction = _direction(target)
        tightens = old is None or (new > old if direction > 0 else new < old)
        venue = self._venue
        results: dict[str, str] = {}
        rejection = refused = None
        for ticket in attempt["tickets"]:
            held = venue.portfolio.positions().get(ticket)
            if held is None:
                results[ticket] = "gone"
            elif held.stop_loss == new:
                if tightens:
                    results[ticket] = "moved"
                    continue
                answer = venue.modify_stop(ticket, old)
                self._point("restart_stop_modified", newest)
                results[ticket] = "restore_refused" if answer is not None else "restored"
                refused = refused or answer
            elif tightens and rejection is None:
                rejection = venue.modify_stop(ticket, new)
                self._point("restart_stop_modified", newest)
                results[ticket] = "rejected" if rejection is not None else "moved"
            else:
                results[ticket] = "not_sent"
        bar = self._run.bars[attempt["bar"]["position"]]
        notes = []
        outcome = "orders_skipped"
        moved = [
            venue.portfolio.positions()[t] for t, result in results.items() if result == "moved"
        ]
        if refused is not None:
            outcome = "restore_refused"
        elif rejection is not None:
            outcome = "stop_rejected"
            rejected = SizingNote(bar.ts_close, symbol, "stop_rejected", Decimal(0), Decimal(0))
            notes.append(_note_dict(rejected))
            self._book.record_rejected_stop(target)
        elif tightens and moved:
            self._accounts.stops_moved(moved)
            self._book.record_stop_only(symbol, new)
        self._write(
            "intent",
            {
                "intent_id": attempt["intent_id"],
                "bar": attempt["bar"],
                "index": attempt["index"],
                "target": attempt["target"],
                "outcome": outcome,
                "notes": notes,
                "sizer_notes": [],
                "stop_move": {"stop": new, "old_stop": old, "tickets": results},
                "rejection": asdict(refused or rejection) if (refused or rejection) else None,
                "orders": [],
                "orders_skipped": True,
                "effects": self._take(),
            },
        )
        self._point("restart_outcome_recorded", newest)
        if refused is not None:
            raise StopRestoreRefusedError(
                f"{symbol}: a ticket moved to the looser stop {new} before the engine died "
                f"could not be moved back to {old}: {refused.reason}"
            )

    def _resolve_saved_orders(self, newest: int) -> None:
        """Each saved, unsent order, intents in record order and each intent's
        orders in plan order: a close is sent if its position still holds all
        its lots, cancelled if nothing is left, halts if only part is
        (decision D); an opening order is cancelled if a newer bar of its
        symbol has closed since the decision, its target then no longer
        counting as having sized the position; otherwise sent."""
        bars = self._run.bars
        for data in list(self._intents.values()):
            for order in data["orders"]:
                client_order_id = order["client_order_id"]
                if self._status.get(client_order_id) != "unsent":
                    continue
                if order["kind"] == "close":
                    action = saved_close_action(
                        _order_from(order), self._venue.portfolio.positions(), self._mode
                    )
                    if action == "nothing_to_close":
                        self._cancel(client_order_id, "nothing_to_close", newest)
                        continue
                else:
                    decided = data["bar"]["position"]
                    symbol, at = order["symbol"], bars[decided].ts_close
                    if any(
                        bars[k].symbol == symbol and bars[k].ts_close > at
                        for k in range(decided + 1, newest + 1)
                    ):
                        self._book.forget_sizing(symbol)
                        self._cancel(client_order_id, "newer_bar", newest)
                        continue
                self._send(
                    client_order_id,
                    newest,
                    ("restart_order_submitted", "restart_order_sent_recorded"),
                )

    def _cancel(self, client_order_id: str, reason: str, newest: int) -> None:
        self._write(
            "order_cancelled",
            {"client_order_id": client_order_id, "reason": reason, "effects": self._take()},
        )
        self._point("restart_order_cancelled", newest)

    def _check_stops(self) -> None:
        """Operator decision E: every venue ticket's stop equals the engine's
        stop in force for its symbol -- except a ticket a pending close will
        close in full, which keeps the stop it had until it is closed (a flip
        between its orders). Halts otherwise."""
        venue = self._venue
        pending = venue.pending_orders()
        checked: dict[str, tuple[str, Decimal | None]] = {}
        for position in venue.positions():
            closing = [
                order
                for order in pending
                if order.symbol == position.symbol
                and (order.side == "buy") != (position.quantity > 0)
                and (self._mode == "netting" or order.closes_ticket == position.ticket)
            ]
            if sum((order.quantity for order in closing), Decimal(0)) >= abs(position.quantity):
                continue
            checked[position.ticket] = (position.symbol, position.stop_loss)
        engine = {symbol: self._book.stop_in_force(symbol) for symbol, _ in checked.values()}
        self._run.restart_states.append(
            {"point": self._run.points[-1], "venue": checked, "engine": engine}
        )
        for ticket, (symbol, stop) in checked.items():
            if stop != engine[symbol]:
                raise StopMismatchError(
                    f"after the restart, ticket {ticket} ({symbol}) holds stop {stop} at the "
                    f"venue, but the engine's stop in force is {engine[symbol]}"
                )

    # --- the result -----------------------------------------------------------------

    def result(self) -> BacktestResult:
        bars, venue = self._run.bars, self._venue
        portfolio = venue.portfolio
        never_seen = sorted(
            {note.symbol for note in self._notes if note.kind == "no_bar_yet"}
            - set(self._latest_bar)
        )
        if never_seen:
            raise NoBarForTargetError(
                f"the strategy targeted {never_seen} but no bar for "
                f"{'it' if len(never_seen) == 1 else 'them'} arrived in the whole run, so "
                "those targets were never sized; the feed and the strategy disagree about "
                "the instruments"
            )
        fills = [Fill(**event["fill"]) for event in venue.events if event["kind"] == "fill"]
        orders = [_order_from(order) for data in self._intents.values() for order in data["orders"]]
        return BacktestResult(
            total_pnl=portfolio.equity - self._run.starting_balance,
            final_equity=portfolio.equity,
            realised_pnl=portfolio.realised_pnl,
            unrealised_pnl=portfolio.unrealised_pnl,
            financing_accrued=sum(
                (position.financing_accrued for position in portfolio.positions().values()),
                Decimal(0),
            ),
            orders=tuple(orders),
            fills=tuple(fills),
            unfilled_orders=tuple(venue.pending_orders()),
            bars_processed=len(bars),
            first_bar=bars[0],
            last_bar=bars[-1],
            sizing_notes=tuple(
                sorted([*self._notes, *self._sizer_notes], key=lambda note: note.ts)
            ),
            pnl_by_symbol={
                symbol: portfolio.realised_pnl_for(symbol) + portfolio.unrealised_pnl_for(symbol)
                for symbol in dict.fromkeys(fill.symbol for fill in fills)
            },
            stop_outs=tuple(self._accounts.stop_outs),
            rejections=tuple(self._rejections),
            final_positions=tuple(venue.positions()),
            engine_state={
                "book": self._book.export_state(),
                "accounts": self._accounts.export_state(),
                "applied": {s: _target_dict(t) for s, t in sorted(self._applied.items())},
                "watermark": self._watermark,
                "orders": dict(self._status),
            },
            points=tuple(self._run.points),
            venue_events=tuple(venue.events),
            restarts=self._run.life,
            records=tuple(self._store.records()),
            restart_states=tuple(self._run.restart_states),
            feeds=tuple(self._run.feeds),
        )


@dataclass(frozen=True)
class VenueTick:
    """What the simulated venue did on one bar, in its order (PC.4a). Since
    PC.4c it hands the engine no snapshot: the engine works out the
    positions before each fill and stop from its own ledger of the venue's
    numbered events."""

    bar: Bar
    fills: tuple[Fill, ...]
    rejections: tuple[Rejection, ...]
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

    PC.4c: it numbers what it did as EVENTS (entry rejections, then fills,
    then stop fills, per bar), which the engine reads after its cursor. With
    a JOURNAL it writes and syncs each input it is given -- a bar, an order,
    a stop move -- BEFORE it answers (operator decision F), so a new process
    can rebuild it (`reopen`), as a broker's server outlives a client. The
    engine never reads the journal.

    It reads nothing of the engine's. Stays in tests/ until the orchestrator
    is designed, like the rest of this harness.
    """

    def __init__(
        self,
        costs: CostModel,
        portfolio: Portfolio,
        broker: SimBroker,
        *,
        journal: FileStateStore | None = None,
    ) -> None:
        self._costs = costs
        self._portfolio = portfolio
        self._broker = broker
        self._journal = journal
        self._last_close: dict[str, datetime] = {}
        self.events: list[dict[str, Any]] = []
        self.ticked = 0  # bars of the stream ticked so far

    @classmethod
    def create(
        cls,
        costs: CostModel,
        *,
        starting_balance: Decimal,
        contract_sizes: Mapping[str, Decimal],
        position_mode: PositionMode,
        journal: Path | None = None,
    ) -> SimVenue:
        portfolio = Portfolio(
            starting_balance=starting_balance,
            contract_sizes=contract_sizes,
            position_mode=position_mode,
        )
        broker = SimBroker(cost_model=costs, portfolio=portfolio, position_mode=position_mode)
        store = (
            FileStateStore.create(journal, run_id="venue", manifest_hash=TEST_IDENTITY)
            if journal is not None
            else None
        )
        return cls(costs, portfolio, broker, journal=store)

    @classmethod
    def reopen(
        cls,
        journal: Path,
        costs: CostModel,
        *,
        starting_balance: Decimal,
        contract_sizes: Mapping[str, Decimal],
        position_mode: PositionMode,
    ) -> SimVenue:
        """The venue a killed process left, rebuilt from its own journal."""
        venue = cls.create(
            costs,
            starting_balance=starting_balance,
            contract_sizes=contract_sizes,
            position_mode=position_mode,
        )
        store = FileStateStore.open(journal, manifest_hash=TEST_IDENTITY)
        for record in store.records():
            data = record.data
            if record.type == "venue_tick":
                venue._tick(Bar(**data["bar"]))
            elif record.type in ("venue_submit", "venue_hand_submit"):
                venue._broker.submit(Order(**data["order"]))
            elif record.type in ("venue_modify", "venue_hand_modify"):
                venue._broker.modify_stop(data["ticket"], data["stop"])
            else:
                raise ValueError(f"venue journal record {record.seq}: {record.type!r}")
        venue._journal = store
        return venue

    @property
    def portfolio(self) -> Portfolio:
        return self._portfolio

    @property
    def broker(self) -> SimBroker:
        return self._broker

    def close(self) -> None:
        if self._journal is not None:
            self._journal.close()

    def _log(self, record_type: str, data: Mapping[str, Any]) -> None:
        if self._journal is not None:
            self._journal.append(record_type, data)

    def submit(self, order: Order) -> BrokerOrderRef:
        self._log("venue_submit", {"order": asdict(order)})
        return self._broker.submit(order)

    def modify_stop(self, ticket: str, stop: Decimal) -> Rejection | None:
        """Move one ticket's stop; the venue's refusal, or None if it moved."""
        self._log("venue_modify", {"ticket": ticket, "stop": stop})
        seen = len(self._broker.rejections())
        self._broker.modify_stop(ticket, stop)
        refused = self._broker.rejections()[seen:]
        return refused[0] if refused else None

    def submit_by_hand(self, order: Order) -> None:
        """An order the engine never sent, as a person at the terminal would
        place it (for the test that an unexplained ticket halts a restart)."""
        self._log("venue_hand_submit", {"order": asdict(order)})
        self._broker.submit(order)

    def modify_stop_by_hand(self, ticket: str, stop: Decimal) -> None:
        """A stop moved at the terminal, not by the engine (decision E's test)."""
        self._log("venue_hand_modify", {"ticket": ticket, "stop": stop})
        self._broker.modify_stop(ticket, stop)

    def pending_orders(self) -> list[Order]:
        return self._broker.pending_orders()

    def positions(self) -> list[Position]:
        return self._broker.positions()

    def tick(self, bar: Bar) -> VenueTick:
        # Refused before anything is changed or journalled (operator,
        # 2026-12-23): a bar processed twice once showed only as an IndexError.
        last = self._last_close.get(bar.symbol)
        if last is not None and bar.ts_close <= last:
            raise ValueError(
                f"the venue refuses {bar.symbol}'s bar closing {bar.ts_close.isoformat()}: "
                f"not later than the last {bar.symbol} bar it processed, closing "
                f"{last.isoformat()}"
            )
        self._log("venue_tick", {"bar": asdict(bar)})
        return self._tick(bar)

    def _tick(self, bar: Bar) -> VenueTick:
        portfolio, costs, broker = self._portfolio, self._costs, self._broker
        previous_close = self._last_close.get(bar.symbol)
        if previous_close is not None:
            _accrue_financing(portfolio, costs, bar.symbol, previous_close, bar.ts_open)
        seen = len(broker.rejections())
        fills = broker.fill_pending(bar)
        rejections = broker.rejections()[seen:]
        # The venue's own view, for its own rule (case 6); never handed out.
        open_now = {p.ticket: p for p in portfolio.tickets(bar.symbol)}
        stop_fills = broker.execute_stops(bar)
        if stop_fills:
            _refuse_a_rollover_inside(bar, costs, [open_now[f.ticket] for f in stop_fills])
        _accrue_financing(portfolio, costs, bar.symbol, bar.ts_open, bar.ts_close)
        self._last_close[bar.symbol] = bar.ts_close
        portfolio.mark(
            bar.symbol,
            ExitPrices(
                long_exit=costs.executable_price("sell", bar, bar.close),
                short_exit=costs.executable_price("buy", bar, bar.close),
            ),
        )
        self.events += [{"kind": "entry_rejected", "rejection": asdict(r)} for r in rejections]
        self.events += [{"kind": "fill", "fill": asdict(f)} for f in (*fills, *stop_fills)]
        self.ticked += 1
        return VenueTick(
            bar=bar,
            fills=tuple(fills),
            rejections=tuple(rejections),
            stop_fills=tuple(stop_fills),
        )


def _refuse_a_bad_stream(bars: Sequence[Bar]) -> None:
    """Refused before anything runs (operator, 2026-12-23): a close time
    earlier than the previous bar's, or one symbol twice in one instant (an
    instant is every bar with one close time). `merge_bars` orders by OPEN
    time, so bars of mixed lengths can come out in the wrong close order;
    refusing them is enough for now (orchestrator item: mixed lengths)."""
    current: datetime | None = None
    in_instant: set[str] = set()
    for bar in bars:
        if current is not None and bar.ts_close < current:
            raise ValueError(
                f"{bar.symbol} bar closing {bar.ts_close.isoformat()} comes after a bar "
                f"closing {current.isoformat()}: close times must never go back (bars of "
                "mixed lengths merged by open time?)"
            )
        if bar.ts_close != current:
            current, in_instant = bar.ts_close, set()
        if bar.symbol in in_instant:
            raise ValueError(
                f"{bar.symbol} appears twice in the instant closing {bar.ts_close.isoformat()}"
            )
        in_instant.add(bar.symbol)


def _venue_finishes_instant(venue: SimVenue, run: _Run) -> None:
    """The simulated venue processes the rest of the instant it is in, if it
    stopped between two of its bars (operator, 2026-12-23). Live, the engine
    cannot make the venue do this: phase 7, with the late-or-missing-bar rule."""
    while 0 < venue.ticked < len(run.bars) and run.instant_of(venue.ticked)[0] < venue.ticked:
        venue.tick(run.bars[venue.ticked])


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
