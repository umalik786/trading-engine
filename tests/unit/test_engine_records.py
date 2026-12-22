"""Rebuilding the book and the stop accounts from records (spec §5.4, v3.14;
phase PC.4b).

The book and the stop accounts report every state change to a journal, as
an effect. A scenario drives them through every kind of change; each effect
becomes a record in a real file store. After EVERY record, the book and
accounts rebuilt from the records so far must equal the live ones as they
stood at that moment. Both modes. Not connected to the run loop.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from engine.core.portfolio import Portfolio, Position
from engine.core.positions import PositionBook
from engine.core.stop_accounts import StopAccounts
from engine.core.types import Fill, PositionMode, TargetPosition
from engine.persistence.records import (
    ENGINE_CHANGE,
    VENUE_EVENT,
    engine_change,
    rebuild,
    venue_event,
)
from engine.persistence.state_store import CorruptStoreError, FileStateStore, MemoryStateStore

GOLD, EUR = "XAUUSD", "EURUSD"
SIZES = {GOLD: Decimal(100), EUR: Decimal(100000)}
H = "ab" * 32
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
D = Decimal


def _target(symbol: str, *, weight=None, quantity=None, stop=None) -> TargetPosition:
    return TargetPosition(
        symbol=symbol,
        quantity=None if quantity is None else D(quantity),
        weight=None if weight is None else D(weight),
        stop_price=None if stop is None else D(stop),
        take_profit=None,
        reason="r",
        confidence=None,
    )


def _fill(  # noqa: PLR0913, PLR0917 -- one argument per Fill field a step varies
    lots: str, price: str, ticket: str, fees: str, k: int, cid: str
) -> Fill:
    return Fill(
        order_id=f"o{k}",
        client_order_id=cid,
        symbol=GOLD,
        quantity=D(lots),
        price=D(price),
        fees=D(fees),
        ts=T0 + timedelta(minutes=15 * k),
        ticket=ticket,
    )


def _position(ticket: str, lots: str, cost: str) -> Position:
    return Position(symbol=GOLD, ticket=ticket, quantity=D(lots), cost=D(cost), opened_at=T0)


def _scenario(mode: PositionMode):
    """Drive a live book and live accounts through every kind of change.

    Returns (seen, steps, portfolio): `seen` holds each reported effect with
    the live state right after it; `steps` holds, after each STEP of the
    scenario, how many effects had been reported and the live state -- so a
    step that changes state but reports nothing is caught too."""
    portfolio = Portfolio(starting_balance=D(0), contract_sizes=SIZES, position_mode=mode)
    seen: list[tuple[dict, dict, dict]] = []
    steps: list[tuple[str, int, dict, dict]] = []
    holder: dict = {}

    def journal(effect):
        seen.append(
            (dict(effect), holder["book"].export_state(), holder["accounts"].export_state())
        )

    book = PositionBook(portfolio, mode, journal=journal)
    accounts = StopAccounts(SIZES, journal=journal)
    holder.update(book=book, accounts=accounts)

    def step(name: str, action) -> None:
        action()
        steps.append((name, len(seen), book.export_state(), accounts.export_state()))

    t1, t2 = ("1", "2") if mode == "hedging" else (GOLD, GOLD)

    # The book: sizing, a rejected stop move, a stop-out consuming both
    # targets (decision 3), clearing by a changed stop, a quantity target, a
    # rejected entry, clearing by a FLAT target, a second symbol.
    step("sized", lambda: book.record_sizing(_target(GOLD, weight="1", stop="1990.00")))
    step(
        "stop move rejected",
        lambda: book.record_rejected_stop(_target(GOLD, weight="1", stop="2001.0")),
    )
    step(
        "stop-out",
        lambda: book.consume(_target(GOLD, weight="1", stop="1990.00"), by="stop_out"),
    )
    step(
        "cleared by a changed stop",
        lambda: book.assess(_target(GOLD, weight="1", stop="1985"), D(0), opening_pending=False),
    )
    step("quantity sized", lambda: book.record_sizing(_target(GOLD, quantity="0.50", stop="1985")))
    step(
        "entry rejected",
        lambda: book.consume(_target(GOLD, quantity="0.50", stop="1985"), by="rejected_entry"),
    )
    step(
        "cleared by a flat target",
        lambda: book.assess(_target(GOLD, weight="0"), D(0), opening_pending=False),
    )
    step("second symbol", lambda: book.record_sizing(_target(EUR, weight="-1", stop="1.10500")))

    # The accounts: budgets, openings with fees, a stop moved, a partial
    # close, a stop-out.
    step("budget", lambda: accounts.budget_for("c1", D("1047.00")))
    step("no budget", lambda: accounts.budget_for("c2", None))
    step(
        "opened 1",
        lambda: accounts.record_fills([_fill("0.30", "2000.35", t1, "1.05", 1, "c1")], {}),
    )
    step(
        "opened 2",
        lambda: accounts.record_fills(
            [_fill("0.20", "2001.00", t2, "0.70", 2, "c2")], {t1: D("0.30")}
        ),
    )
    step("stop moved", lambda: accounts.stops_moved([_position(t1, "0.30", "600.105")]))
    if mode == "hedging":
        held = {t1: D("0.30"), t2: D("0.20")}
        before = {t1: _position(t1, "0.20", "400.07"), t2: _position(t2, "0.20", "400.20")}
        stop_fills = [_fill("-0.20", "1989.95", t1, "0.70", 4, "s1")]
    else:
        held = {t1: D("0.50")}
        before = {t1: _position(t1, "0.40", "800.24")}
        stop_fills = [_fill("-0.40", "1989.95", t1, "1.40", 4, "s1")]
    step(
        "partial close",
        lambda: accounts.record_fills([_fill("-0.10", "2002.00", t1, "0.35", 3, "c3")], held),
    )
    step(
        "stopped",
        lambda: accounts.record_stops(
            [replace(f, trigger="stop_loss") for f in stop_fills], before
        ),
    )
    return seen, steps, portfolio


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_every_kind_of_change_is_journalled(mode: PositionMode) -> None:
    seen, _, _ = _scenario(mode)
    ops = {effect["op"] for effect, _, _ in seen}
    assert {"book.symbol", "accounts.order_budget", "accounts.ticket", "accounts.stop_out"} <= ops
    # the flat target's clearing (R15) is a change of its own
    clears = [
        effect
        for effect, _, _ in seen
        if effect["op"] == "book.symbol"
        and effect["symbol"] == GOLD
        and effect["state"] is not None
        and effect["state"].get("consumed") is None
        and effect["state"].get("rejected") == []
    ]
    assert clears


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_rebuilt_after_every_record_equals_the_live_state(
    mode: PositionMode, tmp_path: Path
) -> None:
    seen, _, portfolio = _scenario(mode)
    path = tmp_path / "s.jsonl"
    with FileStateStore.create(path, run_id="r", manifest_hash=H) as store:
        for effect, _, _ in seen:
            store.append(*engine_change([effect]))
    with FileStateStore.open(path, manifest_hash=H) as store:
        records = store.records()
    assert len(records) == len(seen)
    for k, (_, live_book, live_accounts) in enumerate(seen, start=1):
        book, accounts, _ = rebuild(
            records[:k], portfolio=portfolio, position_mode=mode, contract_sizes=SIZES
        )
        assert book.export_state() == live_book, f"book after record {k}"
        assert accounts.export_state() == live_accounts, f"accounts after record {k}"


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_exact_decimal_forms_survive_the_rebuild(mode: PositionMode) -> None:
    seen, _, portfolio = _scenario(mode)
    store = MemoryStateStore(run_id="r", manifest_hash=H)
    for effect, _, _ in seen:
        store.append(*engine_change([effect]))
    book, _, _ = rebuild(
        store.records(), portfolio=portfolio, position_mode=mode, contract_sizes=SIZES
    )
    assert str(book.export_state()[EUR]["stop"]) == "1.10500"


def test_effects_inside_a_venue_event_are_applied_too() -> None:
    portfolio = Portfolio(starting_balance=D(0), contract_sizes=SIZES, position_mode="hedging")
    effects: list = []
    book = PositionBook(portfolio, "hedging", journal=effects.append)
    book.record_sizing(_target(GOLD, weight="1", stop="1990"))
    store = MemoryStateStore(run_id="r", manifest_hash=H)
    store.append(*venue_event(1, {"kind": "fill", "ticket": "1"}, effects))
    (record,) = store.records()
    assert record.type == VENUE_EVENT
    assert record.data["cursor"] == 1
    rebuilt, _, _ = rebuild(
        [record], portfolio=portfolio, position_mode="hedging", contract_sizes=SIZES
    )
    assert rebuilt.export_state() == book.export_state()


def test_an_engine_change_record_names_its_type() -> None:
    record_type, data = engine_change([{"op": "book.symbol", "symbol": GOLD, "state": None}])
    assert record_type == ENGINE_CHANGE
    assert data == {"effects": [{"op": "book.symbol", "symbol": GOLD, "state": None}]}


def test_an_unknown_effect_is_refused() -> None:
    portfolio = Portfolio(starting_balance=D(0), contract_sizes=SIZES, position_mode="hedging")
    store = MemoryStateStore(run_id="r", manifest_hash=H)
    store.append(*engine_change([{"op": "book.unheard_of"}]))
    with pytest.raises(ValueError, match="unknown effect"):
        rebuild(store.records(), portfolio=portfolio, position_mode="hedging", contract_sizes=SIZES)


def test_without_a_journal_nothing_is_reported_and_nothing_changes() -> None:
    portfolio = Portfolio(starting_balance=D(0), contract_sizes=SIZES, position_mode="hedging")
    book = PositionBook(portfolio, "hedging")
    book.record_sizing(_target(GOLD, weight="1", stop="1990"))
    assert book.stop_in_force(GOLD) == D("1990")


@pytest.mark.parametrize("mode", ["hedging", "netting"])
def test_rebuilt_after_every_step_equals_the_live_state(mode: PositionMode, tmp_path: Path) -> None:
    """After EVERY step of the scenario -- not only when a change is reported
    -- the records so far rebuild the live state. A step that changed state
    but reported nothing fails here."""
    seen, steps, portfolio = _scenario(mode)
    path = tmp_path / "s.jsonl"
    with FileStateStore.create(path, run_id="r", manifest_hash=H) as store:
        for effect, _, _ in seen:
            store.append(*engine_change([effect]))
    with FileStateStore.open(path, manifest_hash=H) as store:
        records = store.records()
    for name, reported, live_book, live_accounts in steps:
        book, accounts, _ = rebuild(
            records[:reported], portfolio=portfolio, position_mode=mode, contract_sizes=SIZES
        )
        assert book.export_state() == live_book, f"book after step {name!r}"
        assert accounts.export_state() == live_accounts, f"accounts after step {name!r}"


def _venue_records(cursors: list[int]):
    store = MemoryStateStore(run_id="r", manifest_hash=H)
    for cursor in cursors:
        store.append(*venue_event(cursor, {"kind": "fill"}, []))
    return store.records()


def _rebuild(records):
    portfolio = Portfolio(starting_balance=D(0), contract_sizes=SIZES, position_mode="hedging")
    return rebuild(records, portfolio=portfolio, position_mode="hedging", contract_sizes=SIZES)


class TestVenueCursor:
    """Operator, 2026-12-22: each venue event's cursor is exactly one more
    than the last, starting at 1; anything else halts the rebuild."""

    def test_the_last_cursor_is_returned(self) -> None:
        assert _rebuild(_venue_records([1, 2, 3])).cursor == 3

    def test_no_venue_event_is_cursor_zero(self) -> None:
        assert _rebuild([]).cursor == 0

    @pytest.mark.parametrize(
        "cursors",
        [[2], [1, 1], [1, 3], [1, 2, 1]],
        ids=["not-starting-at-1", "repeat", "gap", "backwards"],
    )
    def test_a_cursor_out_of_step_halts(self, cursors: list[int]) -> None:
        with pytest.raises(CorruptStoreError, match="cursor"):
            _rebuild(_venue_records(cursors))
