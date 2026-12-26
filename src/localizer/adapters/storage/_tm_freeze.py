"""Copy database bytes without opening live SQLite files in the reader process on POSIX."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


class SnapshotError(Exception):
    """Stable diagnostic, without the database path or driver error text."""


def _stamp(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SnapshotError("store_unreadable")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(path: Path, target=None):
    digest = sha256()
    with path.open("rb") as source:
        for data in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(data)
            if target is not None:
                target.write(data)
    return digest.digest()


def _freeze(path: Path, copy: Path):
    # Even mode=ro can create or modify -shm. Copy the DB and WAL, never the
    # transient shared-memory index. Reject a moving pair or a rollback journal.
    files = (path, Path(str(path) + "-wal"), Path(str(path) + "-journal"))
    before = [_stamp(file) for file in files]
    if not before[0]:
        raise SnapshotError("store_missing")
    if before[0][2] == 0:
        raise SnapshotError("store_unreadable")
    if before[2] and before[2][2]:
        raise SnapshotError("snapshot_unstable")
    pairs = [(path, copy)]
    if before[1] and before[1][2]:
        pairs.append((files[1], Path(str(copy) + "-wal")))
    hashes = []
    try:
        for original, target in pairs:
            with target.open("xb") as stream:
                hashes.append(_read(original, stream))
        if (hashes != [_read(original) for original, _ in pairs]
                or before != [_stamp(file) for file in files]):
            raise SnapshotError("snapshot_unstable")
    except FileNotFoundError as exc:
        raise SnapshotError("snapshot_unstable") from exc
    return len(pairs) == 2


def freeze(path: Path, copy: Path) -> bool:
    if os.name != "posix":
        return _freeze(path, copy)
    # Closing *any* handle to the DB can release this process's POSIX record
    # locks, even locks owned by another thread's SQLite connection. Run the
    # same byte-copy routine in a fresh interpreter with no application imports.
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", __file__],
        input=json.dumps([str(path), str(copy)]).encode("ascii"),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
    )
    if result.returncode or result.stdout not in (b"wal", b"db"):
        if result.stdout in (b"store_missing", b"snapshot_unstable"):
            raise SnapshotError(result.stdout.decode("ascii"))
        raise SnapshotError("store_unreadable")
    return result.stdout == b"wal"


if __name__ == "__main__":
    source_file, private_file = json.load(sys.stdin)
    try:
        has_wal = _freeze(Path(source_file), Path(private_file))
    except SnapshotError as error:
        sys.stdout.write(str(error))
    else:
        sys.stdout.write("wal" if has_wal else "db")
