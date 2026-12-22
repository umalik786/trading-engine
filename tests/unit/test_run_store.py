"""The one way a run gets its store (operator decision, 2026-12-22; spec §5.4).

Starting or resuming a run with a FILE store is refused if the engine or the
private strategy package has uncommitted changes: a store records which code
wrote it, and uncommitted code cannot be named. The memory store is allowed.
Low-level store tests may still create stores directly; a run may not.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from engine.core.manifest import RunManifest, identity_hash
from engine.persistence.run_store import DirtyCodeError, store_for_run
from engine.persistence.state_store import FileStateStore, MemoryStateStore


def _manifest(*, engine_dirty: bool = False, strategy_dirty: bool = False) -> RunManifest:
    return RunManifest(
        commit_hash="c" * 40,
        working_tree_dirty=engine_dirty,
        config_files=(("venue.yaml", "1" * 64),),
        strategy_name="private",
        strategy_commit="a" * 40,
        strategy_dirty=strategy_dirty,
        data_range_start=datetime(2025, 1, 1, tzinfo=UTC),
        data_range_end=datetime(2025, 2, 1, tzinfo=UTC),
        seed=1,
        run_started_at=datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
    )


class TestFileStoreNeedsCommittedCode:
    @pytest.mark.parametrize(
        ("engine_dirty", "strategy_dirty", "named"),
        [(True, False, "engine"), (False, True, "strategy"), (True, True, "engine")],
    )
    def test_starting_with_uncommitted_code_is_refused(
        self, tmp_path: Path, engine_dirty: bool, strategy_dirty: bool, named: str
    ) -> None:
        manifest = _manifest(engine_dirty=engine_dirty, strategy_dirty=strategy_dirty)
        with pytest.raises(DirtyCodeError, match=named):
            store_for_run(manifest, run_id="r", kind="file", path=tmp_path / "s.jsonl")
        assert not (tmp_path / "s.jsonl").exists()

    def test_resuming_with_uncommitted_code_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        store_for_run(_manifest(), run_id="r", kind="file", path=path).close()
        with pytest.raises(DirtyCodeError, match="engine"):
            store_for_run(
                _manifest(engine_dirty=True), run_id="r", kind="file", path=path, resume=True
            )

    def test_committed_code_starts_a_file_store_named_by_the_manifest(self, tmp_path: Path) -> None:
        manifest = _manifest()
        store = store_for_run(manifest, run_id="r", kind="file", path=tmp_path / "s.jsonl")
        try:
            assert isinstance(store, FileStateStore)
            assert store.header.manifest_hash == identity_hash(manifest)
        finally:
            store.close()

    def test_committed_code_resumes_its_file_store(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        store_for_run(_manifest(), run_id="r", kind="file", path=path).close()
        store_for_run(_manifest(), run_id="r", kind="file", path=path, resume=True).close()

    def test_a_file_store_needs_a_path(self) -> None:
        with pytest.raises(ValueError, match="path"):
            store_for_run(_manifest(), run_id="r", kind="file")


class TestMemoryStoreIsAllowed:
    def test_uncommitted_code_may_use_the_memory_store(self) -> None:
        store = store_for_run(
            _manifest(engine_dirty=True, strategy_dirty=True), run_id="r", kind="memory"
        )
        assert isinstance(store, MemoryStateStore)
        assert store.header.manifest_hash == identity_hash(
            _manifest(engine_dirty=True, strategy_dirty=True)
        )

    def test_a_memory_store_cannot_be_resumed(self) -> None:
        with pytest.raises(ValueError, match="resume"):
            store_for_run(_manifest(), run_id="r", kind="memory", resume=True)
