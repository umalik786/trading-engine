"""ScriptedTargets -- targets written out in advance, keyed by the bar being
processed. NOT BUILT (PC.4c; docs/state.md, "PC.4c -- the restart: design").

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
from engine.core.types import Bar, TargetPosition

NOT_BUILT = "PC.4c: ScriptedTargets is not built yet"


class ScriptedTargets:
    def __init__(
        self,
        script: Mapping[tuple[str, datetime], Sequence[TargetPosition]],
        *,
        warmup_bars: int = 0,
    ) -> None:
        raise NotImplementedError(NOT_BUILT)

    def on_bar(
        self,
        bar: Bar,
        features: Mapping[str, Any],
        portfolio: PortfolioView,
    ) -> list[TargetPosition]:
        raise NotImplementedError(NOT_BUILT)

    @property
    def required_features(self) -> set[str]:
        raise NotImplementedError(NOT_BUILT)

    @property
    def warmup_bars(self) -> int:
        raise NotImplementedError(NOT_BUILT)
