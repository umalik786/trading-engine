"""The one way a run gets its store (operator decision, 2026-12-22; spec §5.4).

A store records which code wrote it -- the manifest's identity hash is in
its header, and a resume under a different identity halts. Uncommitted code
cannot be named by a commit, so starting or resuming a run with a FILE store
is refused when the engine or the private strategy package has uncommitted
changes. The MEMORY store is allowed: nothing is ever resumed from it.

Every run builds its store here, so the run loop cannot skip the check.
Low-level store tests may still create stores directly.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from engine.core.manifest import RunManifest, identity_hash
from engine.persistence.state_store import (
    REPO_ROOT,
    FileStateStore,
    MemoryStateStore,
    StateStore,
    StoreError,
)


class DirtyCodeError(StoreError):
    """A file store was asked for while the engine or the private strategy
    package had uncommitted changes."""


def store_for_run(  # noqa: PLR0913 -- one argument per choice a run makes
    manifest: RunManifest,
    *,
    run_id: str,
    kind: Literal["file", "memory"],
    path: Path | None = None,
    resume: bool = False,
    repo_root: Path | None = REPO_ROOT,
) -> StateStore:
    """The store for a run described by `manifest`: a new file store, a
    resumed one (`resume=True`), or a memory store."""
    manifest_hash = identity_hash(manifest)
    if kind == "memory":
        if resume:
            raise ValueError("a memory store cannot resume: nothing of it survives the process")
        return MemoryStateStore(run_id=run_id, manifest_hash=manifest_hash)
    dirty = [
        name
        for name, is_dirty in (
            ("the engine", manifest.working_tree_dirty),
            (f"the strategy package {manifest.strategy_name!r}", manifest.strategy_dirty),
        )
        if is_dirty
    ]
    if dirty:
        raise DirtyCodeError(
            f"{' and '.join(dirty)} {'has' if len(dirty) == 1 else 'have'} uncommitted changes; "
            "a file store must name the code that wrote it, so commit first (or use the "
            "memory store)"
        )
    if path is None:
        raise ValueError("a file store needs a path; there is no default")
    if resume:
        return FileStateStore.open(path, manifest_hash=manifest_hash, repo_root=repo_root)
    return FileStateStore.create(
        path, run_id=run_id, manifest_hash=manifest_hash, repo_root=repo_root
    )
