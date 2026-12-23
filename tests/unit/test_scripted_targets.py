"""ScriptedTargets (PC.4c): targets keyed by the processed bar, a pure
strategy the restart tests can ask again after a kill."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from engine.core.types import Bar, TargetPosition
from engine.strategies.reference.scripted import ScriptedTargets

GOLD, EUR = "XAUUSD", "EURUSD"
T0 = datetime(2026, 1, 5, 10, 0, tzinfo=UTC)
W = timedelta(minutes=15)
D = Decimal


def _bar(symbol: str, k: int) -> Bar:
    return Bar(
        symbol=symbol,
        ts_open=T0 + k * W,
        ts_close=T0 + (k + 1) * W,
        open=D(1),
        high=D(1),
        low=D(1),
        close=D(1),
        volume=D(1),
        is_final=True,
        spread=D(0),
    )


def _target(symbol: str, lots: str) -> TargetPosition:
    return TargetPosition(
        symbol=symbol,
        quantity=D(lots),
        weight=None,
        stop_price=None,
        take_profit=None,
        reason="scripted",
        confidence=None,
    )


def test_a_bar_in_the_script_returns_its_targets_in_order() -> None:
    a, b = _target(GOLD, "0.30"), _target(EUR, "1.00")
    strategy = ScriptedTargets({(GOLD, T0 + W): [a, b]})
    assert strategy.on_bar(_bar(GOLD, 0), {}, None) == [a, b]


def test_a_bar_not_in_the_script_returns_nothing() -> None:
    strategy = ScriptedTargets({(GOLD, T0 + W): [_target(GOLD, "0.30")]})
    assert strategy.on_bar(_bar(GOLD, 1), {}, None) == []


def test_the_key_is_the_processed_bars_symbol_not_only_its_time() -> None:
    strategy = ScriptedTargets({(GOLD, T0 + W): [_target(GOLD, "0.30")]})
    assert strategy.on_bar(_bar(EUR, 0), {}, None) == []


def test_asked_again_it_answers_the_same() -> None:
    """Pure: a second call for the same bar, as after a restart, is not the
    'next' entry of a script."""
    target = _target(GOLD, "0.30")
    strategy = ScriptedTargets({(GOLD, T0 + W): [target]})
    first = strategy.on_bar(_bar(GOLD, 0), {}, None)
    assert strategy.on_bar(_bar(GOLD, 0), {}, None) == first == [target]


def test_later_edits_to_the_given_script_do_not_leak_in() -> None:
    script = {(GOLD, T0 + W): [_target(GOLD, "0.30")]}
    strategy = ScriptedTargets(script)
    script[(GOLD, T0 + W)].append(_target(GOLD, "0.50"))
    script[(GOLD, T0 + 2 * W)] = [_target(GOLD, "0.10")]
    assert strategy.on_bar(_bar(GOLD, 0), {}, None) == [_target(GOLD, "0.30")]
    assert strategy.on_bar(_bar(GOLD, 1), {}, None) == []


@pytest.mark.parametrize(
    "when",
    [
        datetime(2026, 1, 5, 10, 15),  # noqa: DTZ001 -- the naive one is the point
        datetime(2026, 1, 5, 14, 15, tzinfo=timezone(timedelta(hours=4))),
    ],
    ids=["naive", "not-utc"],
)
def test_a_close_time_that_is_not_utc_is_refused(when: datetime) -> None:
    with pytest.raises(ValueError, match="UTC"):
        ScriptedTargets({(GOLD, when): [_target(GOLD, "0.30")]})


def test_targets_must_be_target_positions() -> None:
    with pytest.raises(TypeError):
        ScriptedTargets({(GOLD, T0 + W): [("q", "0.30", None)]})  # type: ignore[list-item]


def test_warm_up_and_features_are_stated() -> None:
    strategy = ScriptedTargets({}, warmup_bars=3)
    assert strategy.warmup_bars == 3
    assert strategy.required_features == set()
