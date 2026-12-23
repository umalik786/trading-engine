"""The restart: operator decisions A-F and the operator's further tests of
2026-12-23 (phase PC.4c; spec v3.16 §5.3; docs/state.md). Every whole run is
under both position modes, with a FILE store unless the test is about the
memory store.

Bars are (open, high, low, close); a single price means all four. Zero costs
unless stated.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import restart_scenario as sc
from harness import (
    Death,
    PartialCloseError,
    Point,
    SimVenue,
    StopMismatchError,
    StopRestoreRefusedError,
    merge_bars,
    saved_close_action,
)

from engine.core.portfolio import Position
from engine.core.types import Bar, Order, PositionMode, TargetPosition
from engine.costs.configured import ConfiguredCostModel
from engine.costs.profile import CostProfile
from engine.costs.zero import ZeroCostModel
from engine.features.technical import SimpleMovingAverage, TechnicalFeatureSet
from engine.persistence.state_store import FileStateStore
from engine.strategies.reference.scripted import ScriptedTargets

MODES = ["hedging", "netting"]
D = Decimal
GOLD, EUR = sc.GOLD, sc.EUR


@pytest.fixture
def paths(tmp_path: Path) -> sc.StorePaths:
    return sc.StorePaths(tmp_path)


def _gold(rows: list[Any], script: dict[int, tuple]) -> tuple[list[Bar], ScriptedTargets]:
    bars = merge_bars({GOLD: [sc.bar(GOLD, k, row) for k, row in enumerate(rows)]}, [GOLD])
    return bars, ScriptedTargets(sc.script(script, {}))


def _last_modify(mode: PositionMode) -> int:
    """The occurrence of stop_modified after the LAST ticket of two (hedging)
    or the only one (netting)."""
    return 1 if mode == "hedging" else 0


def _consumed_pairs(result, symbol: str) -> set[tuple]:
    state = result.engine_state["book"].get(symbol) or {}
    return {tuple(pair) for pair in (state.get("consumed") or {"pairs": []})["pairs"]}


# --- 1. decision A: an attempt without an outcome, and a stop-out while down ------
#
# Gold long 0.30 then 0.50 (hedging: tickets 1 and 2) with stop 1990. At bar 2's
# close the target tightens the stop to 1995 (a stop move, no orders). The
# engine dies after the attempt; bar 3 is downtime; bars 4 and 5 restate 1995
# and then 1990. Bar 3 reaches the new stop (low 1994) or the old one (low
# 1989). Decision A: the stop-out consumes BOTH targets, so neither restated
# target re-enters, the tickets are "gone", and the stop-out counts as moved.

TIGHTEN = {
    0: ("q", "0.30", "1990"),
    1: ("q", "0.50", "1990"),
    2: ("q", "0.50", "1995"),
    3: ("q", "0.50", "1995"),
    4: ("q", "0.50", "1995"),
    5: ("q", "0.50", "1990"),
}
NEW_STOP_HIT = ["2000", "2000", "2000", ("2000", "2000", "1994", "1996"), "1996", "1996"]
OLD_STOP_HIT = ["2000", "2000", "2000", ("2000", "2000", "1989", "1991"), "1991", "1991"]


@pytest.mark.parametrize("mode", MODES)
def test_a_the_new_stop_hit_while_down_consumes_both_targets(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars, strategy = _gold(NEW_STOP_HIT, TIGHTEN)
    death = Death(Point("stop_modified", 2, _last_modify(mode)), downtime_instants=1)
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy, deaths=[death])
    assert [(f.quantity, f.price, f.trigger) for f in result.fills if f.trigger == "stop_loss"]
    assert all(f.price == D("1995") for f in result.fills if f.trigger == "stop_loss")
    assert all(s.stop_moved for s in result.stop_outs), result.stop_outs
    assert _consumed_pairs(result, GOLD) == {(1, D("1990")), (1, D("1995"))}
    outcome = sc.intent_at(result, 2)
    assert set(outcome.data["stop_move"]["tickets"].values()) == {"gone"}
    assert outcome.data["orders_skipped"] is True
    assert [(n.kind, n.ts) for n in result.sizing_notes] == [
        ("stopped_out", bars[4].ts_close),
        ("stopped_out", bars[5].ts_close),
    ]
    assert result.final_positions == ()
    assert not sc.problems_after_restart(result)


@pytest.mark.parametrize("mode", MODES)
def test_a_the_old_stop_hit_while_down_consumes_both_targets(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars, strategy = _gold(OLD_STOP_HIT, TIGHTEN)
    death = Death(Point("attempt_recorded", 2, 0), downtime_instants=1)
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy, deaths=[death])
    assert all(f.price == D("1990") for f in result.fills if f.trigger == "stop_loss")
    assert len(result.stop_outs) == (2 if mode == "hedging" else 1)
    assert all(s.stop_moved for s in result.stop_outs), result.stop_outs
    assert _consumed_pairs(result, GOLD) == {(1, D("1990")), (1, D("1995"))}
    assert set(sc.intent_at(result, 2).data["stop_move"]["tickets"].values()) == {"gone"}
    assert [n.kind for n in result.sizing_notes] == ["stopped_out", "stopped_out"]
    assert result.final_positions == ()


@pytest.mark.parametrize("mode", MODES)
def test_a_and_b_some_tickets_moved_then_the_new_stop_hit(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Hedging: ticket 1 moved to 1995, ticket 2 still at 1990, then bar 3
    reaches 1995 only: ticket 1 is stopped (gone), and the tightening move is
    finished on ticket 2 (decision B), which is still held. Netting: the one
    position had moved, and is stopped."""
    bars, strategy = _gold(NEW_STOP_HIT, TIGHTEN)
    death = Death(Point("stop_modified", 2, 0), downtime_instants=1)
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy, deaths=[death])
    tickets = sc.intent_at(result, 2).data["stop_move"]["tickets"]
    assert _consumed_pairs(result, GOLD) == {(1, D("1990")), (1, D("1995"))}
    assert all(s.stop_moved for s in result.stop_outs)
    if mode == "hedging":
        assert tickets == {"1": "gone", "2": "moved"}
        assert [(p.ticket, p.quantity, p.stop_loss) for p in result.final_positions] == [
            ("2", D("0.20"), D("1995"))
        ]
    else:
        assert tickets == {GOLD: "gone"}
        assert result.final_positions == ()
    assert not [r for r in sc.intents(result) if r.data["bar"]["position"] > 2 and r.data["orders"]]
    assert not sc.problems_after_restart(result)


# --- 1. decision B: a loosening move after a newer bar --------------------------
#
# Long 0.30 then 0.50 (hedging: two tickets) with stop 1990; at bar 2's close the
# stop is WIDENED to 1980 (a quantity target: the stops move, the lots stay).
# Killed during that move with a bar of downtime: the loosening is never
# finished, a ticket already at 1980 is moved back to 1990.

LOOSEN = {
    0: ("q", "0.30", "1990"),
    1: ("q", "0.50", "1990"),
    2: ("q", "0.50", "1980"),
}
FLAT = ["2000"] * 5


@pytest.mark.parametrize("mode", MODES)
def test_b_a_loosening_move_after_a_newer_bar_is_undone_never_finished(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars, strategy = _gold(FLAT, LOOSEN)
    death = Death(Point("stop_modified", 2, 0), downtime_instants=1)
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy, deaths=[death])
    tickets = sc.intent_at(result, 2).data["stop_move"]["tickets"]
    if mode == "hedging":
        assert tickets == {"1": "restored", "2": "not_sent"}
    else:
        assert tickets == {GOLD: "restored"}
    (state,) = result.restart_states
    assert {stop for _, stop in state["venue"].values()} == {D("1990")}
    assert state["engine"][GOLD] == D("1990")
    assert {p.stop_loss for p in result.final_positions} == {D("1990")}
    assert result.engine_state["book"][GOLD]["stop"] == D("1990")


@pytest.mark.parametrize("mode", MODES)
def test_b_a_loosening_move_never_sent_stays_unsent(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars, strategy = _gold(FLAT, LOOSEN)
    death = Death(Point("attempt_recorded", 2, 0), downtime_instants=1)
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy, deaths=[death])
    assert set(sc.intent_at(result, 2).data["stop_move"]["tickets"].values()) == {"not_sent"}
    assert {p.stop_loss for p in result.final_positions} == {D("1990")}


@pytest.mark.parametrize("mode", MODES)
def test_b_a_refused_restore_is_recorded_and_halts(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Bar 3 closes at 1985: moving a ticket at 1980 back to 1990 would put the
    stop above the bid, and the venue refuses. (Hedging: ticket 2, still at
    1990, is stopped in that bar -- decision A.)"""
    bars, strategy = _gold(
        ["2000", "2000", "2000", ("2000", "2000", "1984", "1985"), "1985"], LOOSEN
    )
    path = paths()
    death = Death(Point("stop_modified", 2, 0), downtime_instants=1)
    with pytest.raises(StopRestoreRefusedError):
        sc.run(mode, path, the_bars=bars, the_strategy=strategy, deaths=[death])
    with FileStateStore.open(path, manifest_hash=sc.TEST_IDENTITY) as store:
        outcomes = [r.data for r in store.records() if r.type == "intent"]
    assert outcomes[-1]["outcome"] == "restore_refused"
    assert "restore_refused" in outcomes[-1]["stop_move"]["tickets"].values()


# --- D. a saved close that could close only part of its lots ----------------------


def _position(ticket: str, lots: str) -> Position:
    return Position(
        symbol=GOLD, ticket=ticket, quantity=D(lots), cost=D(lots) * 2000, opened_at=sc.START
    )


def _close(lots: str, ticket: str | None) -> Order:
    return Order(
        client_order_id="c:0",
        symbol=GOLD,
        side="sell",
        quantity=D(lots),
        order_type="market",
        limit_price=None,
        stop_price=None,
        intent_id="c",
        closes_ticket=ticket,
    )


class TestSavedCloseCheck:
    """Decision D. In the backtest a partial close cannot come from the
    venue's own behaviour (stops close whole tickets), so the restart's check
    is tested directly."""

    def test_hedging_all_lots_still_held_is_sent(self) -> None:
        assert (
            saved_close_action(_close("0.30", "1"), {"1": _position("1", "0.50")}, "hedging")
            == "send"
        )

    def test_hedging_a_ticket_gone_is_nothing_to_close(self) -> None:
        assert saved_close_action(_close("0.30", "1"), {}, "hedging") == "nothing_to_close"

    def test_hedging_part_of_the_lots_halts(self) -> None:
        with pytest.raises(PartialCloseError):
            saved_close_action(_close("0.30", "1"), {"1": _position("1", "0.20")}, "hedging")

    def test_netting_all_lots_still_held_is_sent(self) -> None:
        positions = {GOLD: _position(GOLD, "0.30")}
        assert saved_close_action(_close("0.30", None), positions, "netting") == "send"

    def test_netting_flat_is_nothing_to_close(self) -> None:
        assert saved_close_action(_close("0.30", None), {}, "netting") == "nothing_to_close"

    def test_netting_part_of_the_lots_halts(self) -> None:
        with pytest.raises(PartialCloseError):
            saved_close_action(_close("0.30", None), {GOLD: _position(GOLD, "0.10")}, "netting")


# --- E. venue stops must equal the engine's after a restart ----------------------


@pytest.mark.parametrize("mode", MODES)
def test_e_a_stop_changed_at_the_venue_while_down_halts(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    def by_hand(venue: Any) -> None:
        venue.modify_stop_by_hand("1" if mode == "hedging" else GOLD, D("1985"))

    path = paths()
    # Killed at the end of instant 3 (bar 7), no gold order pending, one instant
    # down. (Was bar 2, with downtime counted in bars: a whole instant down now
    # fills bar 2's gold order, whose stop overwrites the hand-moved one.)
    death = Death(Point("watermark_recorded", 7, 0), downtime_instants=1, during_downtime=by_hand)
    with pytest.raises(StopMismatchError):
        sc.run(mode, path, deaths=[death])
    with FileStateStore.open(path, manifest_hash=sc.TEST_IDENTITY) as store:
        records = store.records()
    (restart,) = [r for r in records if r.type == "restart"]
    assert {r.type for r in records if r.seq > restart.seq} <= {"venue_event"}


# --- F. the venue's journal is written before it answers --------------------------


def test_f_the_venue_journals_a_submit_before_answering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "venue.jsonl"
    costs = ZeroCostModel(contract_sizes=sc.SIZES)
    venue = SimVenue.create(
        costs,
        starting_balance=sc.BALANCE,
        contract_sizes=sc.SIZES,
        position_mode="hedging",
        journal=journal,
    )
    order = _close("0.30", None)

    def dies(_order: Order) -> None:
        raise RuntimeError("the venue died while answering")

    monkeypatch.setattr(venue.broker, "submit", dies)
    with pytest.raises(RuntimeError, match="while answering"):
        venue.submit(order)
    venue.close()
    reopened = SimVenue.reopen(
        journal,
        costs,
        starting_balance=sc.BALANCE,
        contract_sizes=sc.SIZES,
        position_mode="hedging",
    )
    assert [o.client_order_id for o in reopened.pending_orders()] == ["c:0"]
    reopened.close()


def _venue_state(venue: SimVenue, journal: Path) -> tuple[Any, ...]:
    return (
        venue.ticked,
        list(venue.events),
        [o.client_order_id for o in venue.pending_orders()],
        [(p.ticket, p.quantity) for p in venue.positions()],
        journal.read_bytes(),
    )


@pytest.mark.parametrize("mode", MODES)
def test_the_venue_refuses_a_bar_not_later_than_its_symbols_last_before_anything(
    mode: PositionMode, tmp_path: Path
) -> None:
    """Operator, 2026-12-23 (R25's first round): a bar processed twice showed
    only as an IndexError at the end of the data. The venue refuses a bar
    whose close time is not later than the last bar it processed for that
    symbol, before it changes or journals anything. Another symbol's bar at
    the same close is accepted."""
    journal = tmp_path / "venue.jsonl"
    venue = SimVenue.create(
        ZeroCostModel(contract_sizes=sc.SIZES),
        starting_balance=sc.BALANCE,
        contract_sizes=sc.SIZES,
        position_mode=mode,
        journal=journal,
    )
    gold = [sc.bar(GOLD, k, row) for k, row in enumerate(["2000", "2010"])]
    venue.tick(gold[0])
    venue.tick(sc.bar(EUR, 0, "1.1000"))  # the same close, another symbol: accepted
    venue.tick(gold[1])
    venue.submit(_close("0.30", None))  # a re-ticked bar would fill it at its open
    before = _venue_state(venue, journal)
    for again in (gold[1], gold[0]):  # the same close, then an earlier one
        with pytest.raises(ValueError, match="not later than"):
            venue.tick(again)
        assert _venue_state(venue, journal) == before
    venue.close()


# --- 2. two targets on one bar ------------------------------------------------------
#
# The scenario's targets, but BOTH returned on each gold bar, gold first: the
# EURUSD target is decided from EURUSD's previous bar (the per-symbol deciding
# bar), and at the first instant it has none yet ("no_bar_yet").


@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
def test_two_targets_on_one_bar_killed_at_every_point(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    base = sc.run(mode, paths(), the_strategy=sc.two_per_bar())
    second = [p for p in sc.kill_points(base) if p.name == "intent_recorded" and p.occurrence == 1]
    assert second, "no bar recorded two intents"
    expected = sc.comparable(base)
    bars = sc.bars()
    failures = []
    for point in sc.kill_points(base):
        for downtime in (0, 1):
            try:
                result = sc.run(
                    mode,
                    paths(),
                    the_strategy=sc.two_per_bar(),
                    deaths=[Death(point, downtime_instants=downtime)],
                )
            except Exception as exc:
                failures.append((point, downtime, repr(exc)))
                continue
            if downtime == 0 and (differ := sc.diff(sc.comparable(result), expected)):
                failures.append((point, downtime, differ))
            if problems := sc.problems_after_downtime(result, bars, mode):
                failures.append((point, downtime, problems))
    assert not failures, sc.report(failures)


# --- 3. the kill-everywhere scenario with costs on -----------------------------------
#
# Spread on every bar (gold 0.30, EURUSD 0.00010), fixed slippage (gold 0.05,
# EURUSD 0.00002), commission per lot per side (gold 3.50, EURUSD 3.00), and an
# overnight swap at two rollover instants (bar boundaries): gold -2.50, EURUSD
# -1.20 per open ticket opened before the instant.

ROLLOVERS = (sc.START + 5 * sc.WIDTH, sc.START + 9 * sc.WIDTH)


class _ScenarioCosts(ConfiguredCostModel):
    def __init__(self, swap: bool = True) -> None:
        profile = CostProfile.model_validate(
            {
                "profile": "restart-test",
                "price_basis": "bid",
                "financing": {
                    "instruments": {GOLD: {"shape": "disabled"}, EUR: {"shape": "disabled"}}
                },
                "instruments": {
                    GOLD: {
                        "commission": {"shape": "per_lot_per_side", "value": "3.50"},
                        "slippage": {"shape": "fixed", "value": "0.05"},
                        "fallback_spread": "0.30",
                    },
                    EUR: {
                        "commission": {"shape": "per_lot_per_side", "value": "3.00"},
                        "slippage": {"shape": "fixed", "value": "0.00002"},
                        "fallback_spread": "0.00010",
                    },
                },
            }
        )
        super().__init__(profile, sc.SPECS)
        self._swap = swap

    def financing(
        self, position: Position, window_start: datetime, window_end: datetime
    ) -> Decimal:
        if not self._swap:
            return D(0)
        charge = D("-2.50") if position.symbol == GOLD else D("-1.20")
        return sum(
            (
                charge
                for t in ROLLOVERS
                if window_start < t <= window_end and position.opened_at < t
            ),
            D(0),
        )


def _costed_bars() -> list[Bar]:
    return sc.bars(gold_spread="0.30", eur_spread="0.00010")


@pytest.mark.parametrize("mode", MODES)
def test_the_scenario_with_costs_reaches_fees_and_swap(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    with_swap = sc.run(mode, paths(), the_bars=_costed_bars(), cost_model=_ScenarioCosts())
    without = sc.run(mode, paths(), the_bars=_costed_bars(), cost_model=_ScenarioCosts(swap=False))
    assert all(f.fees > 0 for f in with_swap.fills)
    assert with_swap.final_equity != without.final_equity  # swap was charged
    assert Counter(s.symbol for s in with_swap.stop_outs) == Counter({GOLD: 1, EUR: 1})


@pytest.mark.slow
@pytest.mark.parametrize(
    "downtime", [0, 1, 3], ids=["no-downtime", "one-instant", "several-instants"]
)
@pytest.mark.parametrize("mode", MODES)
def test_the_scenario_with_costs_killed_at_every_point(
    mode: PositionMode, downtime: int, paths: sc.StorePaths
) -> None:
    bars = _costed_bars()
    base = sc.run(mode, paths(), the_bars=bars, cost_model=_ScenarioCosts())
    expected = sc.comparable(base)
    failures = []
    for point in sc.kill_points(base):
        try:
            result = sc.run(
                mode,
                paths(),
                the_bars=bars,
                cost_model=_ScenarioCosts(),
                deaths=[Death(point, downtime_instants=downtime)],
            )
        except Exception as exc:
            failures.append((point, repr(exc)))
            continue
        if downtime == 0 and (differ := sc.diff(sc.comparable(result), expected)):
            failures.append((point, differ))
        if problems := sc.problems_after_downtime(result, bars, mode):
            failures.append((point, problems))
    assert not failures, sc.report(failures)


# --- 4. a strategy reading a rolling feature ------------------------------------------
#
# Gold only, closes moving about 2000. The strategy is long 0.10 above the
# 3-bar moving average and short 0.10 below it (flat before it is ready), and
# writes the average it saw into the target's reason, so every decision's
# feature value is in its intent record.

SMA_CLOSES = [
    "2000",
    "2003",
    "2001",
    "2006",
    "2002",
    "1999",
    "2004",
    "2008",
    "2001",
    "1997",
    "2003",
    "2005",
]


class _AboveAverage:
    warmup_bars = 0
    required_features = frozenset({"sma_3"})

    def on_bar(self, bar: Bar, features: Any, portfolio: Any) -> list[TargetPosition]:  # noqa: ARG002
        sma = features["sma_3"]
        lots = "0" if sma is None else ("0.10" if bar.close > sma else "-0.10")
        return [
            TargetPosition(
                symbol=GOLD,
                quantity=D(lots),
                weight=None,
                stop_price=None,
                take_profit=None,
                reason=f"sma_3={sma}",
                confidence=None,
            )
        ]


def _sma_run(mode: PositionMode, path: Path, **kwargs: Any):
    bars = merge_bars({GOLD: [sc.bar(GOLD, k, c) for k, c in enumerate(SMA_CLOSES)]}, [GOLD])
    return bars, sc.run(
        mode,
        path,
        the_bars=bars,
        the_strategy=_AboveAverage(),
        features=TechnicalFeatureSet([SimpleMovingAverage(3)]),
        **kwargs,
    )


def _seen(result) -> dict[int, str]:
    return {r.data["bar"]["position"]: r.data["target"]["reason"] for r in sc.intents(result)}


@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
def test_a_rolling_feature_is_the_same_at_every_decision_after_a_restart(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    _, base = _sma_run(mode, paths())
    seen = _seen(base)
    assert len(set(seen.values())) > 5  # the average really moves
    failures = []
    for point in sc.kill_points(base):
        for downtime in (0, 1, 3):
            _, result = _sma_run(mode, paths(), deaths=[Death(point, downtime_instants=downtime)])
            got = _seen(result)
            wrong = {k: v for k, v in got.items() if seen.get(k) != v}
            if wrong:
                failures.append((point, downtime, wrong))
            if downtime == 0 and (differ := sc.diff(sc.comparable(result), sc.comparable(base))):
                failures.append((point, downtime, differ))
    assert not failures, sc.report(failures)


# --- 5. both modes agree on net lots and equity under the same death ----------------


def _shared_points(hedging, netting) -> list[Point]:
    """Points both modes share: same name, same bar, and that bar reaches the
    name the same number of times in both (an order count that differs by
    mode -- a hedging close per ticket -- makes "the second order" mean two
    different orders)."""

    def counts(result) -> Counter:
        return Counter((p.name, p.bar_index) for p in sc.kill_points(result))

    ch, cn = counts(hedging), counts(netting)
    return [
        p
        for p in sc.kill_points(hedging)
        if ch[(p.name, p.bar_index)] == cn.get((p.name, p.bar_index))
    ]


def _net(result) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for position in result.final_positions:
        out[position.symbol] = out.get(position.symbol, D(0)) + position.quantity
    return out


@pytest.mark.slow
@pytest.mark.parametrize(
    "downtime", [0, 1, 3], ids=["no-downtime", "one-instant", "several-instants"]
)
def test_both_modes_end_with_the_same_net_lots_and_equity(
    downtime: int, paths: sc.StorePaths
) -> None:
    hedging, netting = sc.run("hedging", paths()), sc.run("netting", paths())
    shared = _shared_points(hedging, netting)
    assert len(shared) > 22
    failures = []
    for point in shared:
        death = [Death(point, downtime_instants=downtime)]
        h, n = sc.run("hedging", paths(), deaths=death), sc.run("netting", paths(), deaths=death)
        if (_net(h), h.final_equity) != (_net(n), n.final_equity):
            failures.append((point, _net(h), h.final_equity, _net(n), n.final_equity))
    assert not failures, sc.report(failures)


# --- 7. the memory store ----------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_the_memory_store_gives_the_file_stores_results(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    on_file = sc.run(mode, paths())
    in_memory = sc.run(mode, None, store="memory")
    assert sc.comparable(in_memory) == sc.comparable(on_file)
    assert [(r.type, r.data) for r in in_memory.records] == [
        (r.type, r.data) for r in on_file.records
    ]


@pytest.mark.parametrize("mode", MODES)
def test_the_memory_store_refuses_deaths_and_resume(mode: PositionMode) -> None:
    with pytest.raises(ValueError, match="memory"):
        sc.run(mode, None, store="memory", deaths=[Death(Point("bar_start", 0))])
    with pytest.raises(ValueError, match="memory"):
        sc.run(mode, None, store="memory", resume=True)
