"""Tests for the persistent store (spec §5.4, v3.14; phase PC.4b).

Every test writes to pytest's temporary folders, never the repository or
C:\\trading\\runtime. The store is not connected to the run loop yet.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from engine.persistence import state_store
from engine.persistence.state_store import (
    FORMAT_NAME,
    FORMAT_VERSION,
    REPO_ROOT,
    CorruptStoreError,
    FileStateStore,
    Header,
    ManifestMismatchError,
    MemoryStateStore,
    StoreError,
    StoreFailedError,
    StoreLockedError,
    StorePathError,
    StoreWriteError,
    UnfinishedWriteError,
    UnknownVersionError,
    decode_header,
    decode_record,
    encode_header,
    encode_record,
)

H = "ab" * 32  # a manifest hash
D = Decimal
TS = datetime(2026, 1, 5, 10, 15, tzinfo=UTC)


def _create(path: Path) -> FileStateStore:
    return FileStateStore.create(path, run_id="run-1", manifest_hash=H)


def _open(path: Path) -> FileStateStore:
    return FileStateStore.open(path, manifest_hash=H)


def _small_store(path: Path) -> bytes:
    """A header and three records; returns the file's bytes."""
    with _create(path) as store:
        store.append("engine_change", {"effects": [{"op": "x", "v": D("1990.00")}]})
        store.append("engine_change", {"n": 2, "when": TS})
        store.append("venue_event", {"cursor": 1, "ok": True, "none": None})
    return path.read_bytes()


def _canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _signed_line(body: dict) -> bytes:
    """A line whose checksum is RIGHT for `body`, for building damaged files
    that only a check other than the checksum can catch."""
    digest = hashlib.sha256(_canonical(body)).hexdigest()
    return _canonical({**body, "sha256": digest}) + b"\n"


# --- values ------------------------------------------------------------------


class TestValues:
    @pytest.mark.parametrize(
        "text",
        ["0.1", "1E+2", "-0.00", "2000.35", "1E-28", "123456789012345678901234567890.123", "0"],
    )
    def test_a_decimal_keeps_its_exact_written_form(self, text: str) -> None:
        record = decode_record(encode_record(1, "t", {"v": D(text)}))
        assert isinstance(record.data["v"], Decimal)
        assert str(record.data["v"]) == text

    def test_a_utc_datetime_round_trips(self) -> None:
        assert decode_record(encode_record(1, "t", {"ts": TS})).data["ts"] == TS

    def test_plain_values_round_trip(self) -> None:
        data = {
            "s": "x",
            "i": 3,
            "b": False,
            "n": None,
            "l": [1, "a", None, [D("2")]],
            "d": {"k": 1},
        }
        assert decode_record(encode_record(1, "t", data)).data == data

    @pytest.mark.parametrize("value", [1.5, [0.1], {"k": 2.0}])
    def test_a_float_is_refused_anywhere(self, value: object) -> None:
        with pytest.raises(TypeError, match="float"):
            encode_record(1, "t", {"v": value})

    @pytest.mark.parametrize("text", ["NaN", "sNaN", "Infinity", "-Infinity"])
    def test_nan_and_infinity_are_refused(self, text: str) -> None:
        with pytest.raises(ValueError, match="finite"):
            encode_record(1, "t", {"v": D(text)})

    def test_a_naive_datetime_is_refused(self) -> None:
        with pytest.raises(ValueError, match="UTC"):
            encode_record(1, "t", {"v": datetime(2026, 1, 5)})  # noqa: DTZ001 -- naivety under test

    def test_a_non_utc_datetime_is_refused(self) -> None:
        with pytest.raises(ValueError, match="UTC"):
            encode_record(1, "t", {"v": datetime(2026, 1, 5, tzinfo=timezone(timedelta(hours=4)))})

    def test_a_key_starting_with_a_dollar_is_refused(self) -> None:
        with pytest.raises(ValueError, match=r"\$"):
            encode_record(1, "t", {"$dec": "1"})

    def test_an_unsupported_type_is_refused(self) -> None:
        with pytest.raises(TypeError, match="set"):
            encode_record(1, "t", {"v": {1, 2}})


# --- record and header lines --------------------------------------------------


class TestLines:
    def test_a_record_is_one_line_of_bytes_ending_in_lf(self) -> None:
        line = encode_record(7, "engine_change", {"v": D("1")})
        assert isinstance(line, bytes)
        assert line.endswith(b"\n")
        assert line.count(b"\n") == 1
        assert b"\r" not in line

    def test_a_record_carries_its_sequence_number_and_type(self) -> None:
        record = decode_record(encode_record(7, "engine_change", {"v": 1}))
        assert (record.seq, record.type) == (7, "engine_change")

    @pytest.mark.parametrize(
        ("old", "new"), [(b'"seq":7', b'"seq":8'), (b'"type":"a"', b'"type":"b"')]
    )
    def test_the_checksum_covers_the_sequence_number_and_the_type(
        self, old: bytes, new: bytes
    ) -> None:
        line = encode_record(7, "a", {"v": 1})
        assert old in line
        with pytest.raises(CorruptStoreError, match="checksum"):
            decode_record(line.replace(old, new))

    def test_the_checksum_covers_the_data(self) -> None:
        line = encode_record(7, "a", {"v": 1})
        with pytest.raises(CorruptStoreError, match="checksum"):
            decode_record(line.replace(b'"v":1', b'"v":2'))

    def test_a_record_not_in_canonical_form_is_refused(self) -> None:
        """Right checksum, extra spaces: still refused, so that no change to a
        byte can leave an equivalent record behind."""
        good = _signed_line({"data": {"v": 1}, "seq": 1, "type": "a"})
        spaced = good.replace(b",", b", ")
        with pytest.raises(CorruptStoreError, match="canonical"):
            decode_record(spaced)

    def test_the_header_round_trips_and_names_format_and_version(self) -> None:
        line = encode_header(Header(run_id="run-1", manifest_hash=H))
        header = decode_header(line)
        assert (header.run_id, header.manifest_hash, header.version) == ("run-1", H, FORMAT_VERSION)
        assert json.loads(line)["format"] == FORMAT_NAME

    def test_the_header_has_a_checksum(self) -> None:
        line = encode_header(Header(run_id="run-1", manifest_hash=H))
        with pytest.raises(CorruptStoreError, match="checksum"):
            decode_header(line.replace(b"run-1", b"run-2"))

    def test_an_unknown_version_halts(self) -> None:
        line = _signed_line(
            {"format": FORMAT_NAME, "manifest_hash": H, "run_id": "r", "version": 2}
        )
        with pytest.raises(UnknownVersionError):
            decode_header(line)

    def test_an_unknown_format_halts(self) -> None:
        line = _signed_line({"format": "other", "manifest_hash": H, "run_id": "r", "version": 1})
        with pytest.raises(UnknownVersionError):
            decode_header(line)


# --- the file store -------------------------------------------------------------


class TestFileStore:
    def test_records_load_back_as_written(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path) as store:
            records = store.records()
        assert [(r.seq, r.type) for r in records] == [
            (1, "engine_change"),
            (2, "engine_change"),
            (3, "venue_event"),
        ]
        assert records[1].data == {"n": 2, "when": TS}
        assert str(records[0].data["effects"][0]["v"]) == "1990.00"

    def test_appending_after_a_reopen_continues_the_sequence(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path) as store:
            assert store.append("engine_change", {"n": 4}).seq == 4

    def test_the_file_holds_bytes_with_lf_line_endings_only(self, tmp_path: Path) -> None:
        raw = _small_store(tmp_path / "s.jsonl")
        assert b"\r" not in raw
        assert raw.count(b"\n") == 4  # header + three records

    def test_earlier_bytes_are_never_rewritten(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        before = _small_store(path)
        with _open(path) as store:
            store.append("engine_change", {"n": 4})
        assert path.read_bytes().startswith(before)

    def test_a_new_run_refuses_an_existing_store(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with pytest.raises(StorePathError, match="exists"):
            _create(path)

    def test_resuming_a_missing_store_halts(self, tmp_path: Path) -> None:
        with pytest.raises(StorePathError, match="does not exist"):
            _open(tmp_path / "missing.jsonl")

    def test_a_different_manifest_halts(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with pytest.raises(ManifestMismatchError):
            FileStateStore.open(path, manifest_hash="cd" * 32)

    def test_an_empty_file_halts_as_an_unfinished_write(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        path.write_bytes(b"")
        with pytest.raises(UnfinishedWriteError):
            _open(path)

    def test_a_sequence_gap_halts(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        path.write_bytes(
            encode_header(Header(run_id="r", manifest_hash=H))
            + encode_record(1, "a", {})
            + encode_record(3, "a", {})
        )
        with pytest.raises(CorruptStoreError, match="sequence"):
            _open(path)


class TestEveryByte:
    """Operator, 2026-12-22: cut a small store at EVERY byte, and change EVERY
    byte one at a time."""

    def test_every_cut_halts_as_an_unfinished_write_or_ends_a_record(self, tmp_path: Path) -> None:
        source = tmp_path / "source.jsonl"
        raw = _small_store(source)
        ends = {i + 1 for i, byte in enumerate(raw) if byte == ord("\n")}
        header_end = min(ends)
        for cut in range(len(raw) + 1):
            path = tmp_path / f"cut-{cut}.jsonl"
            path.write_bytes(raw[:cut])
            if cut in ends:
                with _open(path) as store:
                    loaded = len(store.records())
                complete = sum(1 for end in ends if end <= cut) - 1
                assert loaded == complete, f"cut at {cut}"
                assert cut >= header_end
            else:
                with pytest.raises(UnfinishedWriteError, match="unfinished write"):
                    _open(path)

    def test_every_changed_byte_halts(self, tmp_path: Path) -> None:
        source = tmp_path / "source.jsonl"
        raw = _small_store(source)
        for i in range(len(raw)):
            changed = raw[:i] + bytes([raw[i] ^ 0x01]) + raw[i + 1 :]
            path = tmp_path / f"changed-{i}.jsonl"
            path.write_bytes(changed)
            with pytest.raises(StoreError):
                _open(path).close()


# --- one owner ------------------------------------------------------------------

_HOLD = """
import sys
from pathlib import Path
from engine.persistence.state_store import FileStateStore
store = FileStateStore.open(Path(sys.argv[1]), manifest_hash=sys.argv[2])
print("HOLDING", flush=True)
if sys.argv[3] == "crash":
    import os
    os._exit(3)
sys.stdin.read()
"""

_TRY = """
import sys
from pathlib import Path
from engine.persistence.state_store import FileStateStore, StoreLockedError
try:
    FileStateStore.open(Path(sys.argv[1]), manifest_hash=sys.argv[2], lock_wait=0.5).close()
except StoreLockedError:
    print("LOCKED", flush=True)
else:
    print("OPENED", flush=True)
"""


def _python(code: str, *args: str, **kwargs) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
        **kwargs,
    )


class TestOneOwner:
    def test_a_second_open_in_this_process_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path), pytest.raises(StoreLockedError):
            FileStateStore.open(path, manifest_hash=H, lock_wait=0.2)

    def test_a_second_process_is_refused_while_the_first_holds_it(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path):
            other = _python(_TRY, str(path), H)
            out, _ = other.communicate(timeout=60)
        assert out.strip() == "LOCKED"

    def test_the_lock_dies_with_a_killed_process(self, tmp_path: Path) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        holder = _python(_HOLD, str(path), H, "wait")
        try:
            assert holder.stdout.readline().strip() == "HOLDING"
            with pytest.raises(StoreLockedError):
                FileStateStore.open(path, manifest_hash=H, lock_wait=0.2)
        finally:
            holder.kill()
            holder.wait(timeout=60)
        _open(path).close()  # released by the operating system

    def test_a_process_that_crashes_without_closing_never_blocks_a_restart(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        crasher = _python(_HOLD, str(path), H, "crash")
        out, _ = crasher.communicate(timeout=60)
        assert out.strip() == "HOLDING"
        assert crasher.returncode == 3
        _open(path).close()


# --- failed writes ----------------------------------------------------------------


class TestFailedWrites:
    def test_a_failed_sync_raises_and_every_further_write_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path) as store:

            def disk_full(fd: int) -> None:  # noqa: ARG001 -- the signature os.fsync has
                raise OSError(28, "No space left on device")

            monkeypatch.setattr(state_store.os, "fsync", disk_full)
            with pytest.raises(StoreWriteError):
                store.append("engine_change", {"n": 4})
            monkeypatch.undo()
            with pytest.raises(StoreFailedError):
                store.append("engine_change", {"n": 5})

    def test_a_failed_write_raises_and_every_further_write_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path) as store:

            def broken(fd: int, data: bytes) -> int:  # noqa: ARG001 -- the signature os.write has
                raise OSError(5, "Input/output error")

            monkeypatch.setattr(state_store.os, "write", broken)
            with pytest.raises(StoreWriteError):
                store.append("engine_change", {"n": 4})
            monkeypatch.undo()
            with pytest.raises(StoreFailedError):
                store.append("engine_change", {"n": 5})

    def test_after_a_failed_sync_the_record_may_still_be_on_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Operator, 2026-12-22: the write succeeded and only the sync failed,
        so a reopened store can hold a record whose write was reported as
        failed. PC.4c treats an intent found this way as saved but not sent."""
        path = tmp_path / "s.jsonl"
        _small_store(path)
        with _open(path) as store:

            def sync_fails(fd: int) -> None:  # noqa: ARG001 -- the signature os.fsync has
                raise OSError(28, "No space left on device")

            monkeypatch.setattr(state_store.os, "fsync", sync_fails)
            with pytest.raises(StoreWriteError):
                store.append("engine_change", {"reported": "failed"})
            monkeypatch.undo()
        with _open(path) as reopened:
            assert reopened.records()[-1].data == {"reported": "failed"}

    def test_a_failed_create_closes_the_file_it_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "s.jsonl"
        opened: list[int] = []
        real_open = state_store.os.open

        def recording_open(name, flags, *args):
            fd = real_open(name, flags, *args)
            if Path(name) == path:
                opened.append(fd)
            return fd

        def sync_fails(fd: int) -> None:  # noqa: ARG001 -- the signature os.fsync has
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(state_store.os, "open", recording_open)
        monkeypatch.setattr(state_store.os, "fsync", sync_fails)
        with pytest.raises(StoreWriteError):
            _create(path)
        monkeypatch.undo()
        assert opened, "the store file was opened"
        for fd in opened:
            with pytest.raises(OSError, match=r"Bad file descriptor|handle is invalid"):
                state_store.os.fstat(fd)

    def test_a_short_write_counts_as_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "s.jsonl"
        _small_store(path)
        real_write = state_store.os.write
        with _open(path) as store:
            monkeypatch.setattr(state_store.os, "write", lambda fd, data: real_write(fd, data[:5]))
            with pytest.raises(StoreWriteError):
                store.append("engine_change", {"n": 4})
            monkeypatch.undo()
            with pytest.raises(StoreFailedError):
                store.append("engine_change", {"n": 5})


# --- where a store may live ---------------------------------------------------------


class TestPaths:
    def _repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "Repo"
        (repo / "state").mkdir(parents=True)
        return repo

    def test_a_path_inside_the_repository_is_refused(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        with pytest.raises(StorePathError, match="inside the repository"):
            FileStateStore.create(
                repo / "state" / "s.jsonl", run_id="r", manifest_hash=H, repo_root=repo
            )

    def test_dot_dot_is_resolved(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        (tmp_path / "outside").mkdir()
        sneaky = tmp_path / "outside" / ".." / "Repo" / "s.jsonl"
        with pytest.raises(StorePathError, match="inside the repository"):
            FileStateStore.create(sneaky, run_id="r", manifest_hash=H, repo_root=repo)

    @pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive paths are Windows")
    def test_upper_or_lower_case_is_resolved(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        other_case = Path(str(repo).swapcase()) / "s.jsonl"
        with pytest.raises(StorePathError, match="inside the repository"):
            FileStateStore.create(other_case, run_id="r", manifest_hash=H, repo_root=repo)

    def test_a_link_into_the_repository_is_resolved(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        link = tmp_path / "link"
        try:
            link.symlink_to(repo, target_is_directory=True)
        except OSError:
            pytest.skip("this account may not create symbolic links")
        with pytest.raises(StorePathError, match="inside the repository"):
            FileStateStore.create(link / "s.jsonl", run_id="r", manifest_hash=H, repo_root=repo)

    def test_a_path_outside_the_repository_is_accepted(self, tmp_path: Path) -> None:
        repo = self._repo(tmp_path)
        FileStateStore.create(
            tmp_path / "s.jsonl", run_id="r", manifest_hash=H, repo_root=repo
        ).close()

    def test_this_repository_is_the_one_guarded_by_default(self) -> None:
        assert REPO_ROOT is not None
        assert (REPO_ROOT / "CLAUDE.md").exists()
        with pytest.raises(StorePathError, match="inside the repository"):
            FileStateStore.create(REPO_ROOT / "never.jsonl", run_id="r", manifest_hash=H)
        assert not (REPO_ROOT / "never.jsonl").exists()


# --- the memory store refuses what the file store refuses ---------------------------


@pytest.fixture(params=["file", "memory"])
def store(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "file":
        opened = _create(tmp_path / "s.jsonl")
    else:
        opened = MemoryStateStore(run_id="run-1", manifest_hash=H)
    yield opened
    opened.close()


class TestBothStores:
    def test_records_round_trip(self, store) -> None:
        store.append("engine_change", {"v": D("-0.00"), "when": TS})
        (record,) = store.records()
        assert (record.seq, record.type, str(record.data["v"]), record.data["when"]) == (
            1,
            "engine_change",
            "-0.00",
            TS,
        )

    def test_the_header_is_kept(self, store) -> None:
        assert (store.header.run_id, store.header.manifest_hash) == ("run-1", H)

    @pytest.mark.parametrize(
        ("data", "error"),
        [
            ({"v": 1.5}, TypeError),
            ({"v": D("NaN")}, ValueError),
            ({"v": datetime(2026, 1, 5)}, ValueError),  # noqa: DTZ001 -- naivety under test
            ({"$v": 1}, ValueError),
        ],
        ids=["float", "nan", "naive", "dollar"],
    )
    def test_both_refuse_the_same_records(self, store, data: dict, error: type) -> None:
        with pytest.raises(error):
            store.append("engine_change", data)
        assert store.records() == []

    def test_a_bad_record_type_is_refused(self, store) -> None:
        with pytest.raises(ValueError, match="record type"):
            store.append("Not A Type", {})
