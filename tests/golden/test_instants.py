"""Whole instants before decisions (operator decision, 2026-12-23; spec v3.17).

An INSTANT is every bar with the same close time. The venue processes every
bar of the instant; then the engine records all its events and updates all
features and latest bars; only then does the strategy decide, bar by bar, in
the stated symbol order. No order may fill at, and no stop may trigger from,
a price earlier than the decision that created it -- the engine halts if one
does (`LookAheadError`).

Before this, a bar was processed and decided before the next bar of its own
instant: a target for EURUSD decided on gold's bar filled at the open of
EURUSD's bar of the SAME instant, which had opened before the decision.

XAUUSD then EURUSD at each instant unless stated; zero costs and spread; bars
(open, high, low, close), a single price meaning all four. Both modes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import restart_scenario as sc
from harness import DEATH_POINTS, Death, LookAheadError, Point, merge_bars

from engine.core.types import Bar, PositionMode, TargetPosition
from engine.strategies.reference.scripted import ScriptedTargets

MODES = ["hedging", "netting"]
D = Decimal
GOLD, EUR = sc.GOLD, sc.EUR
W = sc.WIDTH


@pytest.fixture
def paths(tmp_path: Path) -> sc.StorePaths:
    return sc.StorePaths(tmp_path)


def _q(symbol: str, lots: str, stop: str | None = None, reason: str = "scripted") -> TargetPosition:
    return TargetPosition(
        symbol=symbol,
        quantity=D(lots),
        weight=None,
        stop_price=D(stop) if stop else None,
        take_profit=None,
        reason=reason,
        confidence=None,
    )


def _close(k: int) -> datetime:
    return sc.START + (k + 1) * W


def _pair(gold_rows: list[Any], eur_rows: list[Any], order: list[str] | None = None) -> list[Bar]:
    return merge_bars(
        {
            GOLD: [sc.bar(GOLD, k, row) for k, row in enumerate(gold_rows)],
            EUR: [sc.bar(EUR, k, row) for k, row in enumerate(eur_rows)],
        },
        order or [GOLD, EUR],
    )


# --- gold's bar decides EURUSD -------------------------------------------------------
#
# Gold's bar of instant 0 (processed first) decides EURUSD 1.00 lot. EURUSD's
# bar of instant 0 opened at 1.10000 -- before the decision; its next bar, of
# instant 1, opens at 1.10100. The order fills there.


@pytest.mark.parametrize("mode", MODES)
def test_golds_bar_decides_eurusd_and_it_fills_at_eurusds_next_open(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = _pair(["2000"] * 3, ["1.10000", "1.10100", "1.10200"])
    strategy = ScriptedTargets({(GOLD, _close(0)): [_q(EUR, "1.00")]})
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy)
    assert [(f.symbol, f.quantity, f.price, f.ts) for f in result.fills] == [
        (EUR, D("1.00"), D("1.10100"), sc.START + W)
    ], result.describe()
    assert not [n for n in result.sizing_notes if n.kind == "no_bar_yet"]


# --- a stop moved on gold's bar, EURUSD's earlier low -----------------------------------
#
# EURUSD long 1.00 with stop 1.09000 (decided on EURUSD's bar of instant 0,
# filled at instant 1). At instant 2 gold's bar moves the stop to 1.09500.
# EURUSD's bar of instant 2 -- already closed when the decision is made --
# reached 1.09400: that low is EARLIER than the move and must not trigger it.
# Instant 3 stays at 1.09800, above the new stop.


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_moved_on_golds_bar_is_not_triggered_by_eurusds_earlier_low(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = _pair(
        ["2000"] * 4,
        ["1.10000", "1.10000", ("1.10000", "1.10000", "1.09400", "1.09800"), "1.09800"],
    )
    strategy = ScriptedTargets(
        {
            (EUR, _close(0)): [_q(EUR, "1.00", "1.09000")],
            (GOLD, _close(2)): [_q(EUR, "1.00", "1.09500")],
        }
    )
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy)
    assert not [f for f in result.fills if f.trigger == "stop_loss"], result.describe()
    assert [(p.symbol, p.quantity, p.stop_loss) for p in result.final_positions] == [
        (EUR, D("1.00"), D("1.09500"))
    ]


# --- the stated symbol order does not change what happens -------------------------------


def _per_symbol(result) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    for fill in result.fills:
        out.setdefault(fill.symbol, []).append((fill.quantity, fill.price, fill.ts, fill.trigger))
    return out


@pytest.mark.parametrize("mode", MODES)
def test_reversing_the_symbol_order_gives_the_same_fills_equity_and_profit(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """The scenario with both targets decided on gold's bar. Gold first or
    EURUSD first, the fills per symbol, the final equity and the profit are
    the same (tickets may be numbered differently under hedging)."""
    gold_first = sc.run(mode, paths(), the_strategy=sc.two_per_bar())
    reversed_bars = merge_bars(
        {
            GOLD: [b for b in sc.bars() if b.symbol == GOLD],
            EUR: [b for b in sc.bars() if b.symbol == EUR],
        },
        [EUR, GOLD],
    )
    eur_first = sc.run(mode, paths(), the_bars=reversed_bars, the_strategy=sc.two_per_bar())
    assert _per_symbol(eur_first) == _per_symbol(gold_first)
    assert eur_first.final_equity == gold_first.final_equity
    assert eur_first.total_pnl == gold_first.total_pnl


# --- the first decision of an instant sees every symbol's latest close -------------------
#
# EURUSD long 1.00 from instant 1's open, 1.10000. At instant 2 EURUSD closes
# at 1.10200: +200.00. Gold's bar is decided first in that instant; the equity
# it sees must already hold EURUSD's instant-2 close: 100,200.


class _SeesEquity:
    """On EURUSD's bar of instant 0: buy 1.00. On every gold bar: a flat gold
    target whose reason is the equity the strategy was shown. Pure."""

    warmup_bars = 0
    required_features = frozenset()

    def on_bar(self, bar: Bar, features: Any, portfolio: Any) -> list[TargetPosition]:  # noqa: ARG002
        if bar.symbol == EUR:
            return [_q(EUR, "1.00")] if bar.ts_close == _close(0) else []
        return [_q(GOLD, "0", reason=f"equity={portfolio.equity}")]


@pytest.mark.parametrize("mode", MODES)
def test_the_first_decision_of_an_instant_sees_every_symbols_latest_close(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = _pair(
        ["2000"] * 4,
        ["1.10000", "1.10000", ("1.10000", "1.10200", "1.10000", "1.10200"), "1.10200"],
    )
    result = sc.run(mode, paths(), the_bars=bars, the_strategy=_SeesEquity())
    seen = {
        r.data["bar"]["position"]: D(r.data["target"]["reason"].split("=")[1])
        for r in sc.intents(result)
        if r.data["target"]["symbol"] == GOLD
    }
    assert seen[4] == D("100200"), seen  # gold's bar of instant 2


# --- the look-ahead check halts -------------------------------------------------------------
#
# Bars of different lengths: EURUSD hourly, gold 15 minutes. EURUSD's 10:00-11:00
# bar closes AFTER gold's 10:15-10:30 bar but opens BEFORE it. An order or a
# stop move decided on gold's bar at 10:30 would fill or trigger at 10:00 on
# EURUSD's next bar: a price from before the decision. The engine halts.


def _bar(symbol: str, start: datetime, minutes: int, row: Any) -> Bar:
    o, h, lo, c = (row,) * 4 if isinstance(row, str) else row
    return Bar(
        symbol=symbol,
        ts_open=start,
        ts_close=start + timedelta(minutes=minutes),
        open=D(o),
        high=D(h),
        low=D(lo),
        close=D(c),
        volume=D(1),
        is_final=True,
        spread=D(0),
    )


T9 = sc.START.replace(hour=9, minute=0)


@pytest.mark.parametrize("mode", MODES)
def test_an_order_filling_before_its_decision_halts(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = [
        _bar(EUR, T9, 60, "1.10000"),  # closes 10:00
        _bar(GOLD, T9 + timedelta(minutes=75), 15, "2000"),  # 10:15-10:30
        _bar(EUR, T9 + timedelta(minutes=60), 60, "1.10100"),  # 10:00-11:00
    ]
    strategy = ScriptedTargets({(GOLD, T9 + timedelta(minutes=90)): [_q(EUR, "1.00")]})
    with pytest.raises(LookAheadError, match="before"):
        sc.run(mode, paths(), the_bars=bars, the_strategy=strategy)


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_triggered_before_it_was_moved_halts(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    start = T9 - timedelta(hours=1)
    bars = [
        _bar(EUR, start, 60, "1.10000"),  # 08:00-09:00: decides the entry
        _bar(EUR, T9, 60, "1.10000"),  # 09:00-10:00: the entry fills
        _bar(GOLD, T9 + timedelta(minutes=75), 15, "2000"),  # 10:15-10:30: moves the stop
        _bar(EUR, T9 + timedelta(minutes=60), 60, ("1.10000", "1.10000", "1.09400", "1.09800")),
    ]
    strategy = ScriptedTargets(
        {
            (EUR, T9): [_q(EUR, "1.00", "1.09000")],
            (GOLD, T9 + timedelta(minutes=90)): [_q(EUR, "1.00", "1.09500")],
        }
    )
    with pytest.raises(LookAheadError, match="before"):
        sc.run(mode, paths(), the_bars=bars, the_strategy=strategy)


# --- killed inside an instant ------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_killed_between_two_symbols_decisions_finishes_or_skips_the_rest_of_the_instant(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Killed after gold's bar of instant 2 is decided, before EURUSD's. No
    downtime: the instant is finished (EURUSD's bar decided) and the run equals
    the uninterrupted one. One instant down: a later instant has closed, so
    EURUSD's undecided bar 5 is recorded as skipped -- and only it."""
    point = Point("watermark_recorded", 4, 0)
    base = sc.run(mode, paths())
    finished = sc.run(mode, paths(), deaths=[Death(point)])
    assert sc.comparable(finished) == sc.comparable(base)
    assert not sc.of(finished, "bar_skipped")
    skipped = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=1)])
    assert [r.data["bar"]["position"] for r in sc.of(skipped, "bar_skipped")] == [5]


@pytest.mark.slow
@pytest.mark.parametrize("downtime", [0, 1], ids=["no-downtime", "one-instant"])
@pytest.mark.parametrize("mode", MODES)
def test_killed_at_every_point_inside_every_instant(
    mode: PositionMode, downtime: int, paths: sc.StorePaths
) -> None:
    """The scenario with both targets decided on gold's bar, so an instant holds
    two decisions on one bar and none on the other: killed at every point of
    every instant -- between the two bars' decisions included."""
    base = sc.run(mode, paths(), the_strategy=sc.two_per_bar())
    expected = sc.comparable(base)
    bars = sc.bars()
    between = [
        p for p in sc.kill_points(base) if p.name == "watermark_recorded" and p.bar_index % 2 == 0
    ]
    assert len(between) == len(bars) // 2  # one between gold's and EURUSD's, every instant
    failures = []
    for point in sc.kill_points(base):
        try:
            result = sc.run(
                mode,
                paths(),
                the_strategy=sc.two_per_bar(),
                deaths=[Death(point, downtime_instants=downtime)],
            )
        except Exception as exc:
            failures.append((point, repr(exc)))
            continue
        if downtime == 0 and (differ := sc.diff(sc.comparable(result), expected)):
            failures.append((point, differ))
        if problems := sc.problems_after_downtime(result, bars, mode):
            failures.append((point, problems))
    assert {p.name for p in sc.kill_points(base)} == set(DEATH_POINTS)
    assert not failures, sc.report(failures)


# --- dying halfway through an instant (operator, 2026-12-23) ---------------------------
#
# Killed after the venue has processed gold's bar of an instant but before
# EURUSD's. On restart the simulated venue first finishes the instant it is
# in; every bar is then processed once, fed once per life, and decided,
# skipped or missed. Before the fix the restart never processed EURUSD's bar.


def _mid_instant_points(result) -> list[Point]:
    return [p for p in sc.kill_points(result) if p.name == "venue_mid_instant"]


@pytest.mark.parametrize("mode", MODES)
def test_killed_between_the_two_bars_of_every_instant_equals_the_uninterrupted_run(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    base = sc.run(mode, paths())
    points = _mid_instant_points(base)
    assert [p.bar_index for p in points] == list(range(0, 22, 2))  # gold's bar, every instant
    failures = []
    for point in points:
        result = sc.run(mode, paths(), deaths=[Death(point)])
        if differ := sc.diff(sc.comparable(result), sc.comparable(base)):
            failures.append((point, differ))
        if problems := sc.unaccounted(result) + sc.problems_after_restart(result):
            failures.append((point, problems))
    assert not failures, sc.report(failures)


@pytest.mark.parametrize("mode", MODES)
def test_killed_between_the_two_bars_with_one_instant_down_keeps_every_rule(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    base = sc.run(mode, paths())
    bars = sc.bars()
    assert _mid_instant_points(base), "the venue never stopped between two bars"
    failures = []
    for point in _mid_instant_points(base):
        result = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=1)])
        if problems := sc.unaccounted(result) + sc.problems_after_downtime(result, bars, mode):
            failures.append((point, problems))
        if result.venue_events and len(sc.of(result, "venue_event")) != len(result.venue_events):
            failures.append((point, "an event not recorded"))
    assert not failures, sc.report(failures)


@pytest.mark.parametrize("mode", MODES)
def test_the_previous_instant_also_unfinished_feeds_no_bar_twice_and_loses_none(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Killed between the two bars of instant I, restarted, then killed between
    the two bars of instant I + 1: no bar fed twice in one life, none
    unaccounted for, and the run equal to the uninterrupted one."""
    base = sc.run(mode, paths())
    assert len(_mid_instant_points(base)) > 2, "the venue never stopped between two bars"
    failures = []
    for first in _mid_instant_points(base)[:-1]:
        second = Point("venue_mid_instant", first.bar_index + 2, 0, 1)
        result = sc.run(mode, paths(), deaths=[Death(first), Death(second)])
        if result.restarts != 2:
            failures.append((first, f"{result.restarts} restarts"))
        if problems := sc.unaccounted(result):
            failures.append((first, problems))
        if differ := sc.diff(sc.comparable(result), sc.comparable(base)):
            failures.append((first, differ))
    assert not failures, sc.report(failures)


# --- bad bar streams are refused before anything runs ----------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_a_close_time_earlier_than_the_previous_bars_is_refused(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = [sc.bar(GOLD, 1, "2000"), sc.bar(EUR, 0, "1.10000")]
    with pytest.raises(ValueError, match="close"):
        sc.run(mode, paths(), the_bars=bars, the_strategy=ScriptedTargets({}))


@pytest.mark.parametrize("mode", MODES)
def test_one_symbol_twice_in_one_instant_is_refused(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    closing_together = [
        _bar(GOLD, T9 + timedelta(minutes=45), 15, "2000"),  # 09:45-10:00
        _bar(GOLD, T9, 60, "2000"),  # 09:00-10:00: the same close
    ]
    with pytest.raises(ValueError, match="twice"):
        sc.run(mode, paths(), the_bars=closing_together, the_strategy=ScriptedTargets({}))


@pytest.mark.parametrize("mode", MODES)
def test_mixed_bar_lengths_merged_by_open_time_are_refused(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """merge_bars orders by OPEN time: an hourly EURUSD bar opening at 10:00
    comes before a 15-minute gold bar opening at 10:15, though it closes later.
    Mixed lengths are refused for now (orchestrator item)."""
    bars = merge_bars(
        {
            GOLD: [_bar(GOLD, T9 + timedelta(minutes=75), 15, "2000")],
            EUR: [_bar(EUR, T9 + timedelta(minutes=60), 60, "1.10000")],
        },
        [GOLD, EUR],
    )
    with pytest.raises(ValueError, match="close"):
        sc.run(mode, paths(), the_bars=bars, the_strategy=ScriptedTargets({}))
