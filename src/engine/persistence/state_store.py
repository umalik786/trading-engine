"""The engine's persistent store (spec §5.4, v3.14; phase PC.4b).

What the engine must remember itself, because the venue cannot give it back,
written as an append-only sequence of records. Two stores share one
interface and one encoding: the FILE store, which syncs every record to disk
before anything that depends on it may happen, and the MEMORY store, for
large batches of backtests where nothing is ever restarted. A record one
refuses, the other refuses.

THE FORMAT -- one record per line, as bytes
-------------------------------------------
Line 1, the header: format name, format version, run id, the run manifest's
identity hash, and a SHA-256 of all of those. Every later line: sequence
number (1, 2, 3...), record type, data, and a SHA-256 of the sequence
number, type AND data together -- so a record moved, renumbered or retyped
fails its check too.

Each line is canonical JSON (sorted keys, no spaces, ASCII only) followed
by LF, written as BYTES -- never text mode, which on Windows turns LF into
CRLF. On reading, a line must re-encode to exactly its own bytes, so no
change to any byte can leave an equivalent record behind.

Values: str, int, bool, None, lists, dicts with str keys, Decimal, and UTC
datetime. A Decimal is written as its exact text ({"$dec": "-0.00"}), so
1E+2 stays 1E+2 and -0.00 stays -0.00; NaN and infinity are refused. A
datetime must be UTC ({"$utc": "..."}). Floats are refused everywhere --
one float in the accounting path is enough to make a to-the-cent comparison
fail. Keys starting with "$" are reserved.

WHAT HALTS, loudly, and never starts from empty
-----------------------------------------------
A missing store on resume; an existing store on a new run; a path inside
the repository (after resolving "..", links and letter case); another
process holding the store; a header with an unknown format or version; a
different manifest; a line that does not parse, is not canonical, or fails
its checksum; a sequence number out of order. A file that ends part-way
through a line is an UNFINISHED WRITE -- it halts too, but says so, because
that is what a crash in the middle of a write leaves, and it is not damage.

One owner: the store is locked through the operating system (a lock file
beside it), which releases the lock when the process dies, so a crash never
blocks a restart. Windows releases a dead process's lock "at a time
determined by available system resources" -- not instantly -- so taking the
lock waits up to `lock_wait` seconds (default 5) before refusing.

If a write or a sync fails -- a full disk, say -- the
store raises and refuses every further write: nothing that depends on that
record may go ahead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

FORMAT_NAME = "engine-state"
FORMAT_VERSION = 1
LOCK_WAIT_SECONDS = 5.0  # see the module docstring: Windows releases late

# The repository this module lives in (src/engine/persistence/ -> repo root),
# when it is a checkout; a store may never be created inside it (§5.4).
_HERE = Path(__file__).resolve()
REPO_ROOT: Path | None = _HERE.parents[3] if (_HERE.parents[3] / ".git").exists() else None

_RECORD_TYPE = re.compile(r"^[a-z][a-z0-9_]*$")
_DEC, _UTC = "$dec", "$utc"


class StoreError(RuntimeError):
    """Base: the store refuses to go on. Never caught to start from empty."""


class UnfinishedWriteError(StoreError):
    """The file ends part-way through a record: a write that never finished."""


class CorruptStoreError(StoreError):
    """A complete record that does not check out: damaged, not unfinished."""


class UnknownVersionError(StoreError):
    """The header names a format or version this code does not read."""


class ManifestMismatchError(StoreError):
    """The store was written by another commit, config, data range or seed."""


class StoreLockedError(StoreError):
    """Another process (or handle) owns the store."""


class StorePathError(StoreError):
    """No path, a path inside the repository, a new run over an existing
    store, or a resume of a store that does not exist."""


class StoreWriteError(StoreError):
    """A write or sync failed; the store now refuses every further write."""


class StoreFailedError(StoreError):
    """A write was refused because an earlier write or sync failed."""


@dataclass(frozen=True)
class Header:
    run_id: str
    manifest_hash: str
    version: int = FORMAT_VERSION


@dataclass(frozen=True)
class Record:
    seq: int
    type: str
    data: Mapping[str, Any]


# --- values -------------------------------------------------------------------


def _to_json(value: Any, where: str) -> Any:
    """`value` as plain JSON, refusing anything that would not come back
    exactly as it went in."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        raise TypeError(f"{where}: a float ({value!r}) is refused; use Decimal")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{where}: {value} is not a finite Decimal")
        return {_DEC: str(value)}
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError(f"{where}: a datetime must be UTC, got {value!r}")
        return {_UTC: value.isoformat()}
    if isinstance(value, Mapping):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{where}: a key must be text, got {key!r}")
            if key.startswith("$"):
                raise ValueError(f"{where}: keys starting with '$' are reserved, got {key!r}")
            out[key] = _to_json(item, f"{where}.{key}")
        return out
    if isinstance(value, (list, tuple)):
        return [_to_json(item, f"{where}[{i}]") for i, item in enumerate(value)]
    raise TypeError(f"{where}: a {type(value).__name__} cannot be stored")


def _from_json(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {_DEC}:
            return Decimal(value[_DEC])
        if set(value) == {_UTC}:
            return datetime.fromisoformat(value[_UTC])
        return {key: _from_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_from_json(item) for item in value]
    return value


def _canonical(obj: Any) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _digest(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj)).hexdigest()


def _refuse_float(text: str) -> Any:
    raise CorruptStoreError(f"a float ({text}) in the store")


def _refuse_constant(text: str) -> Any:
    raise CorruptStoreError(f"{text} in the store")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise CorruptStoreError(f"key {key!r} appears twice")
        out[key] = value
    return out


def _parse(line: bytes, what: str) -> dict[str, Any]:
    """One line (without its LF) as a JSON object, in canonical form."""
    try:
        obj = json.loads(
            line.decode("ascii"),
            parse_float=_refuse_float,
            parse_constant=_refuse_constant,
            object_pairs_hook=_no_duplicates,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise CorruptStoreError(f"{what} does not parse: {exc}") from None
    if not isinstance(obj, dict):
        raise CorruptStoreError(f"{what} is not a JSON object")
    if _canonical(obj) != line:
        raise CorruptStoreError(f"{what} is not in canonical form")
    return obj


def _check_sum(obj: dict[str, Any], what: str) -> dict[str, Any]:
    claimed = obj.get("sha256")
    body = {key: value for key, value in obj.items() if key != "sha256"}
    if not isinstance(claimed, str) or claimed != _digest(body):
        raise CorruptStoreError(f"{what} fails its checksum")
    return body


# --- lines ---------------------------------------------------------------------


def encode_header(header: Header) -> bytes:
    body = {
        "format": FORMAT_NAME,
        "manifest_hash": header.manifest_hash,
        "run_id": header.run_id,
        "version": header.version,
    }
    return _canonical({**body, "sha256": _digest(body)}) + b"\n"


def decode_header(line: bytes) -> Header:
    """The header line, with or without its LF."""
    body = _check_sum(_parse(line.rstrip(b"\n"), "the header"), "the header")
    if set(body) != {"format", "manifest_hash", "run_id", "version"}:
        raise CorruptStoreError(f"the header has fields {sorted(body)}")
    if body["format"] != FORMAT_NAME or body["version"] != FORMAT_VERSION:
        raise UnknownVersionError(
            f"the store is format {body['format']!r} version {body['version']!r}; this code "
            f"reads {FORMAT_NAME!r} version {FORMAT_VERSION} only"
        )
    return Header(run_id=body["run_id"], manifest_hash=body["manifest_hash"], version=1)


def encode_record(seq: int, record_type: str, data: Mapping[str, Any]) -> bytes:
    if not _RECORD_TYPE.fullmatch(record_type):
        raise ValueError(f"record type {record_type!r} must be lower-case letters, digits, _")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        raise ValueError(f"a sequence number counts from 1, got {seq!r}")
    body = {"data": _to_json(data, "data"), "seq": seq, "type": record_type}
    return _canonical({**body, "sha256": _digest(body)}) + b"\n"


def decode_record(line: bytes) -> Record:
    """One record line, with or without its LF."""
    body = _check_sum(_parse(line.rstrip(b"\n"), "a record"), "a record")
    if set(body) != {"data", "seq", "type"} or not isinstance(body["data"], dict):
        raise CorruptStoreError(f"a record has fields {sorted(body)}")
    return Record(seq=body["seq"], type=body["type"], data=_from_json(body["data"]))


# --- the stores -------------------------------------------------------------------


class StateStore(Protocol):
    @property
    def header(self) -> Header: ...

    def append(self, record_type: str, data: Mapping[str, Any]) -> Record: ...

    def records(self) -> list[Record]: ...

    def close(self) -> None: ...


class _Records:
    """What both stores share: the encoding, the checks and the sequence."""

    def __init__(self, header: Header) -> None:
        self._header = header
        self._records: list[Record] = []

    @property
    def header(self) -> Header:
        return self._header

    def records(self) -> list[Record]:
        return list(self._records)

    def _encode_next(self, record_type: str, data: Mapping[str, Any]) -> tuple[bytes, Record]:
        line = encode_record(len(self._records) + 1, record_type, data)
        return line, decode_record(line)  # exactly what a reader would get back

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class MemoryStateStore(_Records):
    """Records in memory, encoded and checked exactly as the file store does,
    but never written to disk: for large batches of backtests. Never used
    where a restart is tested."""

    def __init__(self, *, run_id: str, manifest_hash: str) -> None:
        header = Header(run_id=run_id, manifest_hash=manifest_hash)
        decode_header(encode_header(header))
        super().__init__(header)

    def append(self, record_type: str, data: Mapping[str, Any]) -> Record:
        _, record = self._encode_next(record_type, data)
        self._records.append(record)
        return record

    def close(self) -> None:
        return None


class FileStateStore(_Records):
    """Records in an append-only file, each synced to disk before `append`
    returns. Create one for a new run, open one to resume."""

    def __init__(self, path: Path, fd: int, lock: _Lock, header: Header) -> None:
        super().__init__(header)
        self._path = path
        self._fd: int | None = fd
        self._lock = lock
        self._failed: str | None = None

    @classmethod
    def create(
        cls,
        path: Path,
        *,
        run_id: str,
        manifest_hash: str,
        repo_root: Path | None = REPO_ROOT,
        lock_wait: float = LOCK_WAIT_SECONDS,
    ) -> FileStateStore:
        path = _checked_path(path, repo_root)
        lock = _Lock.take(path, lock_wait)
        try:
            if path.exists():
                raise StorePathError(f"{path} exists: a new run never writes over a store")
            header = Header(run_id=run_id, manifest_hash=manifest_hash)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o644)
        except BaseException:
            lock.release()
            raise
        store = cls(path, fd, lock, header)
        try:
            store._write(encode_header(header))
        except BaseException:
            store.close()  # the file handle AND the lock (operator, 2026-12-22)
            raise
        return store

    @classmethod
    def open(
        cls,
        path: Path,
        *,
        manifest_hash: str,
        repo_root: Path | None = REPO_ROOT,
        lock_wait: float = LOCK_WAIT_SECONDS,
    ) -> FileStateStore:
        path = _checked_path(path, repo_root)
        lock = _Lock.take(path, lock_wait)
        try:
            if not path.exists():
                raise StorePathError(f"{path} does not exist: a resume needs its store")
            header, records = _load(path)
            if header.manifest_hash != manifest_hash:
                raise ManifestMismatchError(
                    f"{path} was written under manifest {header.manifest_hash}; this run is "
                    f"{manifest_hash} (another commit, config, data range or seed)"
                )
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | _BINARY)
            store = cls(path, fd, lock, header)
            store._records = records
            return store
        except BaseException:
            lock.release()
            raise

    def append(self, record_type: str, data: Mapping[str, Any]) -> Record:
        if self._failed is not None:
            raise StoreFailedError(
                f"{self._path}: an earlier write failed ({self._failed}); nothing more is "
                "written, and nothing that depends on it may go ahead"
            )
        line, record = self._encode_next(record_type, data)
        self._write(line)
        self._records.append(record)
        return record

    def _write(self, line: bytes) -> None:
        if self._fd is None:
            raise StoreFailedError(f"{self._path} is closed")
        try:
            written = os.write(self._fd, line)
            if written != len(line):
                raise OSError(f"wrote {written} of {len(line)} bytes")
            os.fsync(self._fd)
        except OSError as exc:
            self._failed = str(exc)
            raise StoreWriteError(
                f"{self._path}: a write or sync failed ({exc}); the store refuses every "
                "further write"
            ) from exc

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        self._lock.release()


_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no CRLF translation, ever


def _checked_path(path: Path, repo_root: Path | None) -> Path:
    if path is None:
        raise StorePathError("a store needs a path; there is no default")
    path = Path(path)
    if repo_root is not None:
        resolved = os.path.normcase(os.path.realpath(path))
        root = os.path.normcase(os.path.realpath(repo_root))
        if resolved == root or resolved.startswith(root.rstrip(os.sep) + os.sep):
            raise StorePathError(
                f"{path} is inside the repository ({repo_root}); stores live outside it, "
                "under the runtime folder"
            )
    return path


def _load(path: Path) -> tuple[Header, list[Record]]:
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        lines = raw.split(b"\n")
        where = "the header" if len(lines) == 1 else f"line {len(lines)}"
        raise UnfinishedWriteError(
            f"{path}: {where} has no end of line -- an unfinished write (the process "
            "stopped part-way through writing it), not a damaged record. Recovery is manual."
        )
    lines = raw.split(b"\n")[:-1]
    try:
        header = decode_header(lines[0])
    except StoreError as exc:
        raise type(exc)(f"{path}, line 1: {exc}") from None
    records = []
    for number, line in enumerate(lines[1:], start=2):
        try:
            record = decode_record(line)
        except StoreError as exc:
            raise type(exc)(f"{path}, line {number}: {exc}") from None
        if record.seq != number - 1:
            raise CorruptStoreError(
                f"{path}, line {number}: sequence number {record.seq}, expected {number - 1}"
            )
        records.append(record)
    return header, records


class _Lock:
    """An operating-system lock on a file beside the store. Released when the
    holder closes it -- or dies: the operating system drops the lock with
    the process, so a crash never blocks a restart."""

    def __init__(self, fd: int, path: Path) -> None:
        self._fd: int | None = fd
        self._path = path

    @classmethod
    def take(cls, store_path: Path, wait: float) -> _Lock:
        lock_path = store_path.with_name(store_path.name + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | _BINARY, 0o644)
        deadline = time.monotonic() + wait
        while True:
            try:
                _try_lock(fd)
                return cls(fd, lock_path)
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise StoreLockedError(
                        f"{store_path} is held by another process or handle (waited "
                        f"{wait} s); one owner at a time"
                    ) from None
                time.sleep(0.05)

    def release(self) -> None:
        if self._fd is None:
            return
        if sys.platform == "win32":
            os.lseek(self._fd, 0, os.SEEK_SET)
            msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
        os.close(self._fd)
        self._fd = None


def _try_lock(fd: int) -> None:
    """Lock `fd` without waiting; OSError if someone else holds it."""
    os.lseek(fd, 0, os.SEEK_SET)
    if sys.platform == "win32":
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
