"""ScriptedTargets -- targets written out in advance, keyed by the bar being
processed (PC.4c; docs/state.md, "PC.4c -- the restart: design").

The restart tests kill the engine and start a new one from fresh copies of
its components, so a strategy must give the same answer for a bar however
many times, and in whatever life of the engine, it is asked (spec §2.4: a
pure function of its arguments). The existing test scripts count their calls
and would restart from zero; this one looks the bar up by (symbol, close
time) and holds nothing else (operator, 2026-12-22: strategies stay pure, no
hidden counters).

    script: (processed bar's symbol, its UTC close time) -> the targets, in
            order. A bar not in the script returns no target.

Refused: a naive or non-UTC close time; a key whose targets are not
`TargetPosition`s. The script is copied, so later edits by the caller do not
leak in.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from engine.core.portfolio import PortfolioView
from engine.core.types import Bar, TargetPosition, require_utc


class ScriptedTargets:
    def __init__(
        self,
        script: Mapping[tuple[str, datetime], Sequence[TargetPosition]],
        *,
        warmup_bars: int = 0,
    ) -> None:
        copied: dict[tuple[str, datetime], tuple[TargetPosition, ...]] = {}
        for (symbol, when), targets in script.items():
            if when.tzinfo is None:
                raise ValueError(
                    f"script[{symbol!r}]: close time {when!r} is naive; keys are UTC close times"
                )
            require_utc(f"script[{symbol!r}] close time (UTC)", when)
            for target in targets:
                if not isinstance(target, TargetPosition):
                    raise TypeError(
                        f"script[{symbol!r}, {when.isoformat()}]: {target!r} is not a "
                        "TargetPosition"
                    )
            copied[(symbol, when)] = tuple(targets)  # a copy: later edits do not leak in
        self._script = copied
        self._warmup_bars = warmup_bars

    def on_bar(
        self,
        bar: Bar,
        features: Mapping[str, Any],  # noqa: ARG002 -- a script needs none of these
        portfolio: PortfolioView,  # noqa: ARG002
    ) -> list[TargetPosition]:
        return list(self._script.get((bar.symbol, bar.ts_close), ()))

    @property
    def required_features(self) -> set[str]:
        return set()

    @property
    def warmup_bars(self) -> int:
        return self._warmup_bars
