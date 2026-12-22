import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from engine.core.manifest import RunManifest, build_manifest, hash_config_file, identity_hash


def _init_git_repo(repo_root: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=repo_root, check=True, capture_output=True
    )


def _commit_all(repo_root: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_root, check=True, capture_output=True)


def _current_head(repo_root: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class TestManifest:
    def test_commit_hash_and_clean_tree(self, tmp_path: Path) -> None:
        _init_git_repo(tmp_path)
        (tmp_path / "tracked.txt").write_text("v1", encoding="utf-8")
        config_path = tmp_path / "config.yaml"
        config_path.write_text("profile: test\n", encoding="utf-8")
        # config.yaml is committed too -- otherwise it would be an untracked
        # file and the tree would read as dirty for the wrong reason.
        _commit_all(tmp_path, "initial commit")
        expected_hash = _current_head(tmp_path)

        manifest = build_manifest(
            repo_root=tmp_path,
            config_paths=[config_path],
            data_range_start=datetime(2020, 1, 1, tzinfo=UTC),
            data_range_end=datetime(2024, 1, 1, tzinfo=UTC),
            seed=42,
            strategy_repo=None,
        )

        assert manifest.commit_hash == expected_hash
        assert manifest.working_tree_dirty is False
        assert manifest.config_files == (("config.yaml", hash_config_file(config_path)),)
        assert manifest.seed == 42
        assert manifest.run_started_at.tzinfo is not None

    def test_dirty_tree_is_flagged(self, tmp_path: Path) -> None:
        _init_git_repo(tmp_path)
        tracked = tmp_path / "tracked.txt"
        tracked.write_text("v1", encoding="utf-8")
        _commit_all(tmp_path, "initial commit")
        clean_commit_hash = _current_head(tmp_path)

        # Modify a tracked file without committing -- the tree is now dirty,
        # but HEAD hasn't moved.
        tracked.write_text("v2", encoding="utf-8")

        config_path = tmp_path / "config.yaml"
        config_path.write_text("profile: test\n", encoding="utf-8")

        manifest = build_manifest(
            repo_root=tmp_path,
            config_paths=[config_path],
            data_range_start=datetime(2020, 1, 1, tzinfo=UTC),
            data_range_end=datetime(2024, 1, 1, tzinfo=UTC),
            seed=7,
            strategy_repo=None,
        )

        assert manifest.working_tree_dirty is True
        assert manifest.commit_hash == clean_commit_hash

    def test_naive_data_range_start_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            RunManifest(
                commit_hash="abc123",
                working_tree_dirty=False,
                config_files=(("config.yaml", "deadbeef"),),
                strategy_name="none",
                strategy_commit="none",
                strategy_dirty=False,
                data_range_start=datetime(2020, 1, 1),  # noqa: DTZ001 -- naivety is what's under test
                data_range_end=datetime(2024, 1, 1, tzinfo=UTC),
                seed=1,
                run_started_at=datetime.now(UTC),
            )


def _manifest(**changes) -> RunManifest:
    fields = {
        "commit_hash": "c" * 40,
        "working_tree_dirty": False,
        "config_files": (("costs.yaml", "f" * 64), ("venue.yaml", "1" * 64)),
        "strategy_name": "private",
        "strategy_commit": "a" * 40,
        "strategy_dirty": False,
        "data_range_start": datetime(2025, 1, 1, tzinfo=UTC),
        "data_range_end": datetime(2025, 2, 1, tzinfo=UTC),
        "seed": 7,
        "run_started_at": datetime(2026, 12, 22, 10, 0, tzinfo=UTC),
    }
    fields.update(changes)
    return RunManifest(**fields)


class TestIdentityHash:
    """The run's identity for the store header (PC.4b, spec §5.4): a resume
    under different code, config, data or seed halts. The start time is not
    part of it -- a resume starts later by definition."""

    def test_the_start_time_is_not_part_of_the_identity(self) -> None:
        later = _manifest(run_started_at=datetime(2026, 12, 23, 9, 0, tzinfo=UTC))
        assert identity_hash(_manifest()) == identity_hash(later)

    @pytest.mark.parametrize(
        "change",
        [
            {"commit_hash": "d" * 40},
            {"working_tree_dirty": True},
            {"config_files": (("costs.yaml", "e" * 64), ("venue.yaml", "1" * 64))},
            {"config_files": (("costs.yaml", "f" * 64),)},
            {
                "config_files": (
                    ("costs.yaml", "f" * 64),
                    ("venue.yaml", "1" * 64),
                    ("x.yaml", "2" * 64),
                )
            },
            {"config_files": (("other.yaml", "f" * 64), ("venue.yaml", "1" * 64))},
            {"strategy_commit": "b" * 40},
            {"strategy_dirty": True},
            {"strategy_name": "none", "strategy_commit": "none"},
            {"data_range_start": datetime(2025, 1, 2, tzinfo=UTC)},
            {"data_range_end": datetime(2025, 2, 2, tzinfo=UTC)},
            {"seed": 8},
        ],
        ids=[
            "commit",
            "dirty",
            "config-changed",
            "config-removed",
            "config-added",
            "config-renamed",
            "start",
            "end",
            "seed",
            "strategy-commit",
            "strategy-dirty",
            "no-strategy",
        ],
    )
    def test_every_identity_field_changes_it(self, change: dict) -> None:
        assert identity_hash(_manifest(**change)) != identity_hash(_manifest())

    def test_it_is_a_sha256_hex_digest(self) -> None:
        digest = identity_hash(_manifest())
        assert len(digest) == 64
        int(digest, 16)


class TestEveryConfigAndTheStrategy:
    """Operator, 2026-12-22: the identity covers EVERY config file the run
    uses, by name and content, and the private strategy package's commit and
    dirty flag -- an explicit "none" when there is no private strategy."""

    def _repo(self, root: Path) -> Path:
        root.mkdir()
        _init_git_repo(root)
        (root / "tracked.txt").write_text("v1", encoding="utf-8")
        _commit_all(root, "initial")
        return root

    def _build(self, repo: Path, configs: list[Path], strategy: Path | None) -> RunManifest:
        return build_manifest(
            repo_root=repo,
            config_paths=configs,
            data_range_start=datetime(2020, 1, 1, tzinfo=UTC),
            data_range_end=datetime(2024, 1, 1, tzinfo=UTC),
            seed=1,
            strategy_repo=strategy,
        )

    def test_every_config_file_is_recorded_by_name_and_content(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path / "engine")
        a, b = tmp_path / "venue.yaml", tmp_path / "costs.yaml"
        a.write_text("position_mode: hedging\n", encoding="utf-8")
        b.write_text("profile: x\n", encoding="utf-8")
        manifest = self._build(repo, [a, b], None)
        assert manifest.config_files == (
            ("costs.yaml", hash_config_file(b)),
            ("venue.yaml", hash_config_file(a)),
        )

    def test_two_config_files_with_one_name_are_refused(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path / "engine")
        (tmp_path / "x").mkdir()
        (tmp_path / "y").mkdir()
        first, second = tmp_path / "x" / "c.yaml", tmp_path / "y" / "c.yaml"
        first.write_text("a", encoding="utf-8")
        second.write_text("b", encoding="utf-8")
        with pytest.raises(ValueError, match=r"c.yaml"):
            self._build(repo, [first, second], None)

    def test_no_private_strategy_is_recorded_as_an_explicit_none(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path / "engine")
        manifest = self._build(repo, [], None)
        assert (manifest.strategy_name, manifest.strategy_commit, manifest.strategy_dirty) == (
            "none",
            "none",
            False,
        )

    def test_the_strategy_packages_commit_and_dirty_flag_are_recorded(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path / "engine")
        strategy = self._repo(tmp_path / "private")
        clean = self._build(repo, [], strategy)
        assert (clean.strategy_name, clean.strategy_commit, clean.strategy_dirty) == (
            "private",
            _current_head(strategy),
            False,
        )
        (strategy / "tracked.txt").write_text("v2", encoding="utf-8")
        assert self._build(repo, [], strategy).strategy_dirty is True
