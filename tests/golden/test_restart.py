"""The restart (phase PC.4c; spec v3.15 §5.3; docs/state.md, "PC.4c -- the
restart: design"). WRITTEN BEFORE THE BUILD: every test here fails until it
is built.

The scenario is in restart_scenario.py: XAUUSD and EURUSD, an entry, an
increase, a stop move on two tickets with an increase, a rejected stop move,
a partial close, a flip, stop-outs on both symbols, a decision-B rejection,
and the consumed-target notes. Every whole run is under both position modes,
with a FILE store.

How a death works: the engine raises `Killed` at a named Point; the store is
closed as a dead process leaves it; the venue goes through the downtime bars
alone; a new engine, from fresh copies of the strategy, sizer and cost model,
restarts from the store. "One bar of downtime" is the next bar in the
processing order, which in this scenario is always the OTHER symbol's bar.

Nothing here is the operator's property test (tests/properties/, PC.5).
"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import restart_scenario as sc
from harness import (
    DEATH_POINTS,
    RESTART_STEPS,
    Death,
    Point,
    UnexplainedPositionError,
    merge_bars,
)

from engine.core.types import Order, PositionMode
from engine.persistence.state_store import FileStateStore
from engine.strategies.reference.scripted import ScriptedTargets

MODES = ["hedging", "netting"]
D = Decimal
GOLD, EUR = sc.GOLD, sc.EUR
BARS = 22  # eleven instants, two symbols


@pytest.fixture
def paths(tmp_path: Path) -> sc.StorePaths:
    return sc.StorePaths(tmp_path)


# --- helpers (shared, in restart_scenario.py) ----------------------------------

_of = sc.of
_intents = sc.intents
_intent_at = sc.intent_at
_consumed_by = sc.consumed_by
_kill_points = sc.kill_points
_diff = sc.diff
_report = sc.report
_order_kinds = sc.order_kinds
_problems_after_downtime = sc.problems_after_downtime


# --- the scenario itself ----------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_the_scenario_reaches_every_case(mode: PositionMode, paths: sc.StorePaths) -> None:
    """The fixture can show each case: if one stops happening, this fails
    before any restart test silently stops testing it."""
    result = sc.run(mode, paths())
    assert [n.kind for n in result.sizing_notes] == [
        "stop_rejected",
        "stopped_out",
        "stopped_out",
        "stopped_out",
        "entry_rejected",
    ], result.describe()
    assert [r.kind for r in result.rejections] == ["stop_change_beyond_price", "entry_stop_reached"]
    assert [(s.symbol, s.stop_moved, s.budget is not None) for s in result.stop_outs] == [
        (GOLD, False, False),
        (EUR, True, True),
    ]
    flip = [o for o in result.orders if "@2026-01-05T11:30:00+00:00:XAUUSD" in o.client_order_id]
    assert len(flip) == (3 if mode == "hedging" else 2)
    partial = [o for o in result.orders if "@2026-01-05T11:15:00+00:00:XAUUSD" in o.client_order_id]
    assert len(partial) == (2 if mode == "hedging" else 1)
    moved = [o for o in result.orders if "@2026-01-05T10:45:00+00:00:XAUUSD" in o.client_order_id]
    assert [(o.side, o.quantity, o.stop_loss) for o in moved] == [("buy", D("0.10"), D("1995"))]
    assert [(p.symbol, p.quantity, p.stop_loss) for p in result.final_positions] == [
        (EUR, D("-1.10"), D("1.10500"))
    ]
    assert result.final_equity == D("99300.0000000")  # as today's loop gives it


@pytest.mark.parametrize("mode", MODES)
def test_every_death_point_and_every_bar_is_reached(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    result = sc.run(mode, paths())
    assert {p.name for p in result.points} == set(DEATH_POINTS)
    assert {p.bar_index for p in result.points} == set(range(BARS))
    assert result.restarts == 0


# --- 1-3. the order of records, and which record holds what ---------------------


@pytest.mark.parametrize("mode", MODES)
def test_the_records_of_every_bar_follow_the_design_order(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    result = sc.run(mode, paths())
    groups, current = [], []
    for record in result.records:
        current.append(record.type)
        if record.type == "watermark":
            groups.append(current)
            current = []
    assert current == [], "records after the last watermark"
    assert len(groups) == BARS
    shape = re.compile(r"(venue_event )*((stop_move_attempt )?intent (order_sent )*)*watermark")
    for position, group in enumerate(groups):
        assert shape.fullmatch(" ".join(group)), f"bar {position}: {group}"
    # Gold at t2: the t1 increase fills; a stop move with an increase.
    assert groups[4] == ["venue_event", "stop_move_attempt", "intent", "order_sent", "watermark"]
    assert [r.data["position"] for r in _of(result, "watermark")] == list(range(BARS))


@pytest.mark.parametrize("mode", MODES)
def test_each_kind_of_state_is_in_the_record_the_design_names(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    result = sc.run(mode, paths())
    records = result.records
    # Every venue event once, cursor 1..N.
    events = _of(result, "venue_event")
    assert [r.data["cursor"] for r in events] == list(range(1, len(events) + 1))
    # Orders: unsent in their intent record; one order_sent each, after it.
    seen_at = {}
    for record in records:
        if record.type == "intent":
            for order in record.data["orders"]:
                assert order["status"] == "unsent"
                seen_at[order["client_order_id"]] = record.seq
    sent = Counter(r.data["client_order_id"] for r in _of(result, "order_sent"))
    assert set(sent) == set(seen_at)
    assert set(sent.values()) == {1}
    for record in _of(result, "order_sent"):
        assert record.seq > seen_at[record.data["client_order_id"]]
    # Fills: status and the ticket link in the fill's own venue_event.
    for record in events:
        event = record.data["event"]
        if event["kind"] != "fill" or event["fill"]["trigger"] != "order":
            continue
        cid = event["fill"]["client_order_id"]
        ops = {(e["op"], e.get("client_order_id"), e.get("status")) for e in record.data["effects"]}
        assert ("intent.order_status", cid, "filled") in ops, record
        if _order_kinds(result)[cid]["kind"] == "open":
            links = [e for e in record.data["effects"] if e["op"] == "engine.ticket_link"]
            assert [(e["ticket"], e["client_order_id"]) for e in links] == [
                (event["fill"]["ticket"], cid)
            ]
    # Decision B: rejected and consumed in the rejection's venue_event.
    (rejection,) = [r for r in events if r.data["event"]["kind"] == "entry_rejected"]
    effects = rejection.data["effects"]
    assert any(e["op"] == "intent.order_status" and e["status"] == "rejected" for e in effects)
    assert any(e["op"] == "book.symbol" and _consumed_by(e) == "rejected_entry" for e in effects)
    # A stop-out's consumption: in the symbol's FIRST stop fill of the bar.
    stops = [
        r
        for r in events
        if r.data["event"]["kind"] == "fill" and r.data["event"]["fill"]["trigger"] == "stop_loss"
    ]
    for record in stops:
        consumed = [
            e for e in record.data["effects"]
            if e["op"] == "book.symbol" and _consumed_by(e) == "stop_out"
        ]  # fmt: skip
        assert len(consumed) == 1, record
    # The rejected stop move: in gold t3's intent record, not in any event.
    rejected = _intent_at(result, 6)
    # Operator, 2026-12-23: the venue refuses ticket 1; nothing is sent after a
    # refusal (PC.3), so hedging's tickets 3 and 4 (t2's increase) are "not_sent".
    assert rejected.data["stop_move"]["tickets"] == (
        {"1": "rejected", "3": "not_sent", "4": "not_sent"}
        if mode == "hedging"
        else {GOLD: "rejected"}
    )
    assert [n["kind"] for n in rejected.data["notes"]] == ["stop_rejected"]
    assert rejected.data["orders"] == []
    assert all(r.data["event"]["kind"] in ("fill", "entry_rejected") for r in events)
    # Notes of consumed targets: in their intent records.
    notes = [n["kind"] for r in _intents(result) for n in r.data["notes"]]
    assert Counter(notes) == Counter({"stop_rejected": 1, "stopped_out": 3, "entry_rejected": 1})
    # The target last applied: an engine.applied effect in the intent record.
    entry = _intent_at(result, 0)
    assert [e["symbol"] for e in entry.data["effects"] if e["op"] == "engine.applied"] == [GOLD]
    # Every target has one intent record: 2 symbols x 10 scripted instants.
    assert len(_intents(result)) == 20
    assert not _of(result, "bar_skipped")
    assert not _of(result, "restart")


# --- 4. killed at every bar and every point, no downtime -------------------------


@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
def test_killed_at_every_point_without_downtime_equals_the_uninterrupted_run(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    base = sc.run(mode, paths())
    expected = sc.comparable(base)
    failures = []
    for point in _kill_points(base):
        result = sc.run(mode, paths(), deaths=[Death(point)])
        if result.restarts != 1:
            failures.append((point, f"{result.restarts} restarts"))
        elif differ := _diff(sc.comparable(result), expected):
            failures.append((point, differ))
        elif problems := sc.problems_after_restart(result):
            failures.append((point, problems))
    assert len(_kill_points(base)) > BARS
    assert not failures, _report(failures)


# --- the same with downtime ----------------------------------------------------------


@pytest.mark.slow
@pytest.mark.parametrize("downtime", [1, 3], ids=["one-instant", "several-instants"])
@pytest.mark.parametrize("mode", MODES)
def test_killed_at_every_point_with_downtime_keeps_every_rule(
    mode: PositionMode, downtime: int, paths: sc.StorePaths
) -> None:
    base = sc.run(mode, paths())
    bars = sc.bars()
    failures = []
    seen: Counter[str] = Counter()
    for point in _kill_points(base):
        try:
            result = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=downtime)])
        except Exception as exc:
            failures.append((point, repr(exc)))
            continue
        if problems := _problems_after_downtime(result, bars, mode):
            failures.append((point, problems))
        seen.update(f"cancelled:{r.data['reason']}" for r in _of(result, "order_cancelled"))
        seen.update("bar_skipped" for _ in _of(result, "bar_skipped"))
        seen.update("orders_skipped" for r in _intents(result) if r.data["orders_skipped"])
    assert not failures, _report(failures)
    # The loop really exercises the restart's rules.
    assert seen["bar_skipped"] > 0
    assert seen["orders_skipped"] > 0
    if downtime > 1:  # several instants: an unsent opening order is always late
        assert seen["cancelled:newer_bar"] > 0


# --- killed again during the restart, at every restart step ---------------------------


@pytest.mark.slow
@pytest.mark.parametrize("downtime", [0, 3], ids=["no-downtime", "several-instants"])
@pytest.mark.parametrize("mode", MODES)
def test_killed_again_at_every_restart_step_ends_as_one_restart_would(
    mode: PositionMode, downtime: int, paths: sc.StorePaths
) -> None:
    """Dying during a restart, with no further downtime, must end exactly as
    the single restart does (and, with no downtime at all, as the
    uninterrupted run)."""
    base = sc.run(mode, paths())
    failures, steps_seen = [], set()
    for point in _kill_points(base):
        first = Death(point, downtime_instants=downtime)
        once = sc.run(mode, paths(), deaths=[first])
        expected = sc.comparable(base if downtime == 0 else once)
        steps = [q for q in once.points if q.name in RESTART_STEPS and q.restart == 1]
        steps_seen.update(q.name for q in steps)
        for step in steps:
            result = sc.run(mode, paths(), deaths=[first, Death(step)])
            if result.restarts != 2:
                failures.append((point, step, f"{result.restarts} restarts"))
            elif differ := _diff(sc.comparable(result), expected):
                failures.append((point, step, differ))
    assert not failures, _report(failures)
    if downtime:
        assert steps_seen == set(RESTART_STEPS)


@pytest.mark.slow
@pytest.mark.parametrize("mode", MODES)
def test_killed_twice_in_the_main_loop_equals_the_uninterrupted_run(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Die at a point, restart, then die at the same kind of point in a later
    bar, and restart again."""
    base = sc.run(mode, paths())
    expected = sc.comparable(base)
    failures, pairs = [], 0
    for point in _kill_points(base):
        once = sc.run(mode, paths(), deaths=[Death(point)])
        later = [
            q for q in once.points
            if q.restart == 1 and q.name == point.name and q.bar_index > point.bar_index
        ]  # fmt: skip
        if not later:
            continue
        pairs += 1
        result = sc.run(mode, paths(), deaths=[Death(point), Death(later[0])])
        if differ := _diff(sc.comparable(result), expected):
            failures.append((point, later[0], differ))
    assert pairs > BARS
    assert not failures, _report(failures)


# --- named cases ---------------------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_an_intent_of_several_orders_is_resent_unchanged_after_its_first(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """The PC.1 note (operator, 2026-11-25): the flip at gold t5 is planned as
    several orders; killed after the first is sent, the rest are sent as saved
    -- ids, lots, tickets -- never re-planned. The whole comparable result,
    engine state included, equals the uninterrupted run (operator,
    2026-12-23: without it, a replayed cursor under netting went unseen)."""
    base = sc.run(mode, paths())
    result = sc.run(mode, paths(), deaths=[Death(Point("order_sent_recorded", 10, 0))])
    assert result.orders == base.orders
    assert sc.comparable(result) == sc.comparable(base)
    flip = _intent_at(result, 10)
    ids = [o["client_order_id"] for o in flip.data["orders"]]
    assert len(ids) == (3 if mode == "hedging" else 2)
    assert len([r for r in _intents(result) if r.data["intent_id"] == flip.data["intent_id"]]) == 1
    sent = Counter(r.data["client_order_id"] for r in _of(result, "order_sent"))
    assert all(sent[cid] == 1 for cid in ids)
    (restart,) = _of(result, "restart")
    after = [r.data["client_order_id"] for r in _of(result, "order_sent") if r.seq > restart.seq]
    assert after[: len(ids) - 1] == ids[1:]


# A small gold-only fixture: long 0.50 with a stop at 1990; then reduced to
# 0.20. The bar after the reduction is decided reaches the stop (low 1989).
# Uninterrupted: the close of 0.30 fills at that bar's open, the 0.20 left is
# stopped. Killed before the close is sent, with that bar as downtime: the
# whole 0.50 is stopped while down, and the saved close has nothing left to
# close -- sent anyway, netting would open a SHORT of 0.30, and hedging would
# name a ticket that is gone.

CLOSE_ROWS = ["2000", "2000", ("2000", "2000", "1989", "1990"), "1990"]
CLOSE_SCRIPT = {0: ("q", "0.50", "1990"), 1: ("q", "0.20", "1990")}


@pytest.mark.parametrize("mode", MODES)
def test_a_saved_close_whose_position_was_stopped_while_down_is_cancelled(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = merge_bars({GOLD: [sc.bar(GOLD, k, row) for k, row in enumerate(CLOSE_ROWS)]}, [GOLD])
    strategy = ScriptedTargets(sc.script(CLOSE_SCRIPT, {}))
    whole = sc.run(mode, paths(), the_bars=bars, the_strategy=strategy)
    assert [(f.quantity, f.trigger) for f in whole.fills] == [
        (D("0.50"), "order"),
        (D("-0.30"), "order"),
        (D("-0.20"), "stop_loss"),
    ], "the fixture no longer closes 0.30 before the stop"
    result = sc.run(
        mode,
        paths(),
        the_bars=bars,
        the_strategy=strategy,
        deaths=[Death(Point("intent_recorded", 1, 0), downtime_instants=1)],
    )
    close = _intent_at(result, 1).data["orders"]
    assert [o["kind"] for o in close] == ["close"]
    (cancelled,) = _of(result, "order_cancelled")
    assert cancelled.data["client_order_id"] == close[0]["client_order_id"]
    assert cancelled.data["reason"] == "nothing_to_close"
    assert [(f.quantity, f.trigger) for f in result.fills] == [
        (D("0.50"), "order"),
        (D("-0.50"), "stop_loss"),
    ]
    assert result.final_positions == ()
    assert result.engine_state["orders"][close[0]["client_order_id"]] == "cancelled"


# Gold only, weights without a stop, EquitySizer, equity 100000 at 2000: weight
# 0.5 is 0.25 lots, weight 1 is 0.50. Killed after the increase (weight 1) is
# saved but before it is sent, with one bar of downtime: the increase is
# cancelled (a newer gold bar closed), and the target no longer counts as
# having sized the position -- so when weight 1 is restated, it is sized
# again and the 0.25 bought. Were it still counted, the identical target
# would be HELD at 0.25 for ever.

CANCEL_ROWS = ["2000"] * 6
CANCEL_SCRIPT = {
    0: ("w", "0.5", None),
    1: ("w", "1", None),
    3: ("w", "1", None),
    4: ("w", "1", None),
}


@pytest.mark.parametrize("mode", MODES)
def test_an_old_opening_order_is_cancelled_and_its_target_sized_again(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    bars = merge_bars({GOLD: [sc.bar(GOLD, k, row) for k, row in enumerate(CANCEL_ROWS)]}, [GOLD])
    result = sc.run(
        mode,
        paths(),
        the_bars=bars,
        the_strategy=ScriptedTargets(sc.script(CANCEL_SCRIPT, {})),
        deaths=[Death(Point("intent_recorded", 1, 0), downtime_instants=1)],
    )
    increase = _intent_at(result, 1).data["orders"]
    (cancelled,) = _of(result, "order_cancelled")
    assert (cancelled.data["client_order_id"], cancelled.data["reason"]) == (
        increase[0]["client_order_id"],
        "newer_bar",
    )
    (skipped,) = _of(result, "bar_skipped")
    assert skipped.data["bar"]["position"] == 1
    assert [(f.quantity, f.ts) for f in result.fills] == [
        (D("0.25"), bars[1].ts_open),
        (D("0.25"), bars[4].ts_open),
    ]
    assert sum(p.quantity for p in result.final_positions) == D("0.50")


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_move_attempt_without_an_outcome_plans_orders_only_without_a_newer_bar(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Operator decision 1: killed after gold t2's attempt, before any stop is
    sent. No downtime: the stops are moved and the 0.10 increase planned and
    sent, as uninterrupted. One instant of downtime (instant 3 closes, a newer
    bar): the stops are moved, the outcome recorded, the increase skipped."""
    point = Point("attempt_recorded", 4, 0)
    base = sc.run(mode, paths())
    finished = sc.run(mode, paths(), deaths=[Death(point)])
    assert sc.comparable(finished) == sc.comparable(base)
    assert _intent_at(finished, 4).data["orders_skipped"] is False

    skipped = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=1)])
    outcome = _intent_at(skipped, 4)
    assert outcome.data["orders_skipped"] is True
    assert outcome.data["orders"] == []
    assert set(outcome.data["stop_move"]["tickets"].values()) == {"moved"}
    assert not [o for o in skipped.orders if o.intent_id == outcome.data["intent_id"]]
    # Instants (operator, 2026-12-23): every undecided bar of instant 2 is
    # skipped -- gold's bar 4 and EURUSD's bar 5 (was [4], one bar down).
    assert [r.data["bar"]["position"] for r in _of(skipped, "bar_skipped")] == [4, 5]


@pytest.mark.parametrize("mode", MODES)
def test_a_stop_move_that_reached_only_some_tickets_is_completed(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Killed after the first ticket's stop moved (hedging: ticket 1 of two;
    netting: the only one). The restart reads the stops and moves the rest."""
    point = Point("stop_modified", 4, 0)
    base = sc.run(mode, paths())
    result = sc.run(mode, paths(), deaths=[Death(point)])
    assert sc.comparable(result) == sc.comparable(base)
    tickets = _intent_at(result, 4).data["stop_move"]["tickets"]
    assert tickets == ({"1": "moved", "3": "moved"} if mode == "hedging" else {GOLD: "moved"})

    later = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=1)])
    assert _intent_at(later, 4).data["stop_move"]["tickets"] == tickets


@pytest.mark.parametrize("mode", MODES)
def test_a_bar_died_in_is_finished_without_a_newer_bar_and_skipped_with_one(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    """Killed after gold t4's partial close is saved, before it is sent."""
    point = Point("intent_recorded", 8, 0)
    finished = sc.run(mode, paths(), deaths=[Death(point)])
    assert not _of(finished, "bar_skipped")

    # One INSTANT down (operator, 2026-12-23): instant 5 (bars 10, 11) closes.
    # Every undecided bar of instant 4 is skipped -- gold's 8 and EURUSD's 9 --
    # and the saved closes are sent after the restart, so they fill at gold's
    # next bar, 12. (Was: one record (8, newest 9), fills at bar 10, when
    # downtime counted bars.)
    skipped = sc.run(mode, paths(), deaths=[Death(point, downtime_instants=1)])
    records = _of(skipped, "bar_skipped")
    assert [(r.data["bar"]["position"], r.data["newest"]["position"]) for r in records] == [
        (8, 11),
        (9, 11),
    ]
    closes = [o["client_order_id"] for o in _intent_at(skipped, 8).data["orders"]]
    fills = {f.client_order_id: f.ts for f in skipped.fills}
    bars = sc.bars()
    assert [fills[cid] for cid in closes] == [bars[12].ts_open] * len(closes)


@pytest.mark.parametrize("mode", MODES)
def test_bars_missed_while_down_are_never_decided(mode: PositionMode, paths: sc.StorePaths) -> None:
    """Killed after bar 3's watermark (the end of instant 1), two instants down
    (bars 4-7): every bar of instant 2 is recorded as skipped (was bar 4 only,
    when downtime counted bars), instant 3 is named by the restart record, and
    none is decided."""
    result = sc.run(
        mode, paths(), deaths=[Death(Point("watermark_recorded", 3, 0), downtime_instants=2)]
    )
    assert not [r for r in _intents(result) if 4 <= r.data["bar"]["position"] <= 7]
    assert [r.data["bar"]["position"] for r in _of(result, "bar_skipped")] == [4, 5]
    (restart,) = _of(result, "restart")
    assert restart.data["newest"]["position"] == 7


@pytest.mark.parametrize("mode", MODES)
def test_an_unexplained_ticket_at_the_venue_halts_before_anything_is_sent(
    mode: PositionMode, paths: sc.StorePaths
) -> None:
    def by_hand(venue: Any) -> None:
        venue.submit_by_hand(
            Order(
                client_order_id="by-hand-1",
                symbol=GOLD,
                side="buy",
                quantity=D("0.10"),
                order_type="market",
                limit_price=None,
                stop_price=None,
                intent_id="by-hand",
            )
        )

    path = paths()
    # Down over instant 2 (bars 4 and 5); the hand order fills at gold's bar 4.
    death = Death(Point("intent_recorded", 2, 0), downtime_instants=1, during_downtime=by_hand)
    with pytest.raises(UnexplainedPositionError, match="by-hand-1"):
        sc.run(mode, path, deaths=[death])
    with FileStateStore.open(path, manifest_hash=sc.TEST_IDENTITY) as store:
        records = store.records()
    (restart,) = [r for r in records if r.type == "restart"]
    after = {r.type for r in records if r.seq > restart.seq}
    assert after <= {"venue_event"}, f"written after the restart before halting: {after}"


# --- one real process, really killed --------------------------------------------------

CHILD = Path(__file__).with_name("restart_child.py")


def _first_line(process: subprocess.Popen, timeout: float) -> str:
    line: list[str] = []
    reader = threading.Thread(target=lambda: line.append(process.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return line[0] if line else ""


@pytest.mark.parametrize(
    "stop_at",
    [
        "intent_recorded:10:0",
        "stop_modified:4:0",
        "order_submitted:10:0",
        # Between gold's and EURUSD's bars of an instant, at two places (operator,
        # 2026-12-23). Bar 4 (instant 2): positions are open, so a restart that
        # reads them from the wrong place is seen (R10); EURUSD's bar there
        # changes nothing, so a lost bar is not. Bar 12 (instant 6): EURUSD's bar
        # stops its long, so a lost bar is seen; nothing is open at the restart,
        # so R10 is not. Each sees what the other cannot.
        "venue_mid_instant:4:0",
        "venue_mid_instant:12:0",
    ],
)
@pytest.mark.parametrize("mode", MODES)
def test_a_real_process_killed_resumes_to_the_uninterrupted_result(
    mode: PositionMode, stop_at: str, tmp_path: Path
) -> None:
    expected = sc.comparable_text(sc.run(mode, sc.StorePaths(tmp_path / "base")()))
    folder = tmp_path / "proc"
    folder.mkdir()
    common = [
        sys.executable, str(CHILD), "--mode", mode, "--store", str(folder / "state.jsonl"),
        "--venue-journal", str(folder / "venue.jsonl"), "--out", str(folder / "out.json"),
    ]  # fmt: skip
    first = subprocess.Popen(
        [*common, "--stop-at", stop_at],
        cwd=CHILD.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = _first_line(first, timeout=120)
        reached = line.strip() == f"REACHED {stop_at}"
    finally:
        first.kill()  # TerminateProcess on Windows: nothing in the child tidies up
        _, errors = first.communicate(timeout=60)
    assert reached, f"the child never reached {stop_at}: {line!r}\n{errors}"
    assert first.returncode != 0
    second = subprocess.run(
        [*common, "--resume"],
        cwd=CHILD.parent,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    assert (folder / "out.json").read_text(encoding="utf-8") == expected
