"""Exclusive local run ownership. Stale takeovers must not unlink a new claim."""
from __future__ import annotations

import json
import os
import socket
import uuid
from pathlib import Path
from typing import Mapping

from localizer.infrastructure.atomic_io import AtomicIO

_OWNER_LOCK = "owner.lock"
_FALLBACK_PROCESS_TOKEN = f"nostart-{os.getpid()}-{uuid.uuid4().hex}"


def _process_start_time() -> str:
    try:
        import psutil  # type: ignore
        return str(psutil.Process(os.getpid()).create_time())
    except Exception:
        return _FALLBACK_PROCESS_TOKEN


def _read_owner(lock: Path) -> dict:
    try:
        raw = json.loads(AtomicIO.read_text(lock))
        if isinstance(raw, dict):
            return raw
    except (OSError, UnicodeError, json.JSONDecodeError):
        pass
    return {"unreadable": True}


def _owner_is_alive(owner: Mapping) -> bool:
    """Only take over a proven dead owner on this host. Unknown is busy."""
    pid = owner.get("pid")
    if owner.get("unreadable") or str(owner.get("host") or "") != socket.gethostname():
        return True
    if not isinstance(pid, int) or not 0 < pid < 2**32:
        return True
    if pid == os.getpid():
        return str(owner.get("process_start")) == _process_start_time()
    if os.name == "nt":
        # os.kill is not a liveness probe on Windows. Request only SYNCHRONIZE.
        import _winapi
        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)
        except OSError as exc:
            return exc.winerror != 87  # ERROR_INVALID_PARAMETER: no such process
        try:
            return _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        pass
    return True


def _take_over(lock: Path, expected: Mapping, payload: bytes) -> None:
    """Compare and replace through one locked descriptor, never unlink the old path."""
    try:
        with lock.open("r+b") as stream:
            fd = stream.fileno()
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = os.fstat(fd)
            if (current.st_nlink != 1 or not os.path.samestat(current, lock.lstat())
                    or json.load(stream) != expected):
                raise FileExistsError(lock)
            stream.seek(0)
            stream.write(payload)
            stream.truncate()
    except (OSError, ValueError) as exc:
        raise FileExistsError(f"run {lock.parent.name} 归属锁已改变或不可用") from exc


def _claim(lock: Path, now: str, is_alive) -> None:
    payload = json.dumps({
        "pid": os.getpid(), "process_start": _process_start_time(),
        "host": socket.gethostname(), "claimed_at": now,
    }).encode("utf-8")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        owner = _read_owner(lock)
        if is_alive(owner):
            raise FileExistsError(
                f"run {lock.parent.name} 已被另一个进程占用"
                f"（pid={owner.get('pid')} host={owner.get('host')}）。"
                f"两个进程同时跑同一个 run 会互相覆盖 checkpoint 和 TM。"
            )
        return _take_over(lock, owner, payload)
    try:
        try:
            if os.write(fd, payload) != len(payload):
                raise OSError("incomplete run owner snapshot")
        finally:
            os.close(fd)
    except OSError:
        lock.unlink(missing_ok=True)
        raise
