"""Run manifest. See docs/trading-engine-architecture.md P5 (§1) and §9.

Given the same data, config and seed, the engine must produce bit-identical
output, and every run records a manifest so a result can be traced back to
exactly the code and inputs that produced it. If the working tree is dirty,
the manifest says so explicitly -- a result recorded against a commit that
doesn't reflect the code that produced it is worse than no manifest at all.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from engine.core.types import require_utc


@dataclass(frozen=True)
class RunManifest:
    commit_hash: str
    working_tree_dirty: bool
    # EVERY config file the run uses, as (file name, SHA-256 of its content),
    # sorted by name (operator, 2026-12-22). Changing, adding, removing or
    # renaming one changes the run's identity.
    config_files: tuple[tuple[str, str], ...]
    # The private strategy package (CLAUDE.md: C:\trading\private): its name,
    # commit and whether it has uncommitted changes -- an explicit "none",
    # "none", False when no private strategy is used.
    strategy_name: str
    strategy_commit: str
    strategy_dirty: bool
    data_range_start: datetime
    data_range_end: datetime
    seed: int
    run_started_at: datetime  # UTC

    def __post_init__(self) -> None:
        require_utc("data_range_start", self.data_range_start)
        require_utc("data_range_end", self.data_range_end)
        require_utc("run_started_at", self.run_started_at)


def _git_commit_hash(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout.strip()


def _git_working_tree_dirty(repo_root: Path) -> bool:
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return bool(result.stdout.strip())


def hash_config_file(config_path: Path) -> str:
    return hashlib.sha256(config_path.read_bytes()).hexdigest()


def build_manifest(  # noqa: PLR0913 -- one argument per part of the run's identity
    repo_root: Path,
    config_paths: Sequence[Path],
    data_range_start: datetime,
    data_range_end: datetime,
    seed: int,
    *,
    strategy_repo: Path | None,
) -> RunManifest:
    """The run's manifest. `config_paths`: every config file the run uses.
    `strategy_repo`: the private strategy package's git checkout, or None --
    stated, never defaulted -- when no private strategy is used."""
    files: dict[str, str] = {}
    for path in config_paths:
        if path.name in files:
            raise ValueError(
                f"two config files are named {path.name!r}; the manifest names files by name, "
                "so each must be unique"
            )
        files[path.name] = hash_config_file(path)
    if strategy_repo is None:
        strategy = ("none", "none", False)
    else:
        strategy = (
            strategy_repo.name,
            _git_commit_hash(strategy_repo),
            _git_working_tree_dirty(strategy_repo),
        )
    return RunManifest(
        commit_hash=_git_commit_hash(repo_root),
        working_tree_dirty=_git_working_tree_dirty(repo_root),
        config_files=tuple(sorted(files.items())),
        strategy_name=strategy[0],
        strategy_commit=strategy[1],
        strategy_dirty=strategy[2],
        data_range_start=data_range_start,
        data_range_end=data_range_end,
        seed=seed,
        run_started_at=datetime.now(UTC),
    )


def identity_hash(manifest: RunManifest) -> str:
    """The run's identity for the store header (spec §5.4, PC.4b): commit,
    dirty flag, every config file by name and content, the private strategy
    package's name, commit and dirty flag, data range and seed -- not the
    start time, since a resume starts later by definition. A resume under
    another identity halts.

    NOTE (operator, 2026-12-22): the dirty flag says only THAT the working tree
    differs from the commit, not HOW. Two different uncommitted versions of
    the code on one commit give the same identity."""
    identity = {
        "commit_hash": manifest.commit_hash,
        "working_tree_dirty": manifest.working_tree_dirty,
        "config_files": [list(item) for item in manifest.config_files],
        "strategy_name": manifest.strategy_name,
        "strategy_commit": manifest.strategy_commit,
        "strategy_dirty": manifest.strategy_dirty,
        "data_range_start": manifest.data_range_start.isoformat(),
        "data_range_end": manifest.data_range_end.isoformat(),
        "seed": manifest.seed,
    }
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()
