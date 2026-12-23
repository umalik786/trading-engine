"""PC.4c (operator, 2026-12-23): every existing backtest also runs through the
restartable engine, with a FILE store, and must give exactly the figures it
gives today.

Every test in a golden module that uses `run_backtest` runs twice:
"as_before" (today's loop, unchanged) and "file_store" (the same call, with
`store="file"` and a fresh store path for each run). No expected value is
touched: the "file_store" copy asserts exactly what the original asserts.
Until PC.4c is built, every "file_store" copy that runs a backtest fails
with "not built yet"; copies of tests that never call `run_backtest` (the
`merge_bars` checks, say) pass in both.
"""

from __future__ import annotations

import itertools
from typing import Any

import harness
import pytest

WIRINGS = ("as_before", "file_store")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "run_backtest" in vars(metafunc.module) and "_wiring" in metafunc.fixturenames:
        metafunc.parametrize("_wiring", WIRINGS, indirect=True)


@pytest.fixture(autouse=True)
def _wiring(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    wiring = getattr(request, "param", "as_before")
    if wiring == "file_store":
        root = tmp_path_factory.mktemp("store")
        count = itertools.count(1)
        real = harness.run_backtest

        def through_a_file_store(*args: Any, **kwargs: Any) -> harness.BacktestResult:
            folder = root / f"run-{next(count)}"
            folder.mkdir()
            return real(*args, store="file", store_path=folder / "state.jsonl", **kwargs)

        monkeypatch.setattr(request.module, "run_backtest", through_a_file_store)
    return wiring
