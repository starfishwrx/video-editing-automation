from __future__ import annotations

import json
import hashlib
import os
import shutil
import socket
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Union

from .proc_slots import _try_lock, _unlock

PathLike = Union[str, "os.PathLike[str]"]


class SkipUpdate(Exception):
    pass


def content_identity(path: PathLike) -> dict:
    target = Path(path).resolve()
    before = target.stat()
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    after = target.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("FILE_CHANGED_DURING_HASH")
    return {"path": str(target), "size": after.st_size, "mtime_ns": after.st_mtime_ns,
            "sha256": digest.hexdigest()}


def _lock_path(path: PathLike) -> Path:
    return Path(str(os.fspath(path)) + ".lock")


@contextmanager
def file_lock(path: PathLike, timeout: float = 30, *, poll: float = 0.05) -> Iterator[Path]:
    lock = _lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout))
    fd: Optional[int] = None
    while True:
        candidate = None
        try:
            candidate = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o666)
        except OSError:
            candidate = None
        if candidate is not None:
            if _try_lock(candidate):
                fd = candidate
                break
            os.close(candidate)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"file lock busy: {lock}")
        time.sleep(poll)
    try:
        yield lock
    finally:
        _unlock(fd)
        os.close(fd)


def _replace_with_retry(src: str, dst: Path, retries: int) -> None:
    for attempt in range(max(1, retries)):
        try:
            os.replace(src, str(dst))
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(min(0.05 * (2 ** attempt), 0.5))


def atomic_write_text(path: PathLike, text: str, encoding: str = "utf-8", *,
                      retries: int = 10, inplace_fallback: bool = False) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            _replace_with_retry(tmp, target, retries)
        except PermissionError:
            if not inplace_fallback:
                raise
            with open(target, "w", encoding=encoding) as handle:
                handle.write(text)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return target


def _read_json(path: Path, default: Any, attempts: int = 5) -> Any:
    for attempt in range(attempts):
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except FileNotFoundError:
            return json.loads(json.dumps(default if default is not None else {}))
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(0.1 * (attempt + 1))
            continue
        try:
            return json.loads(raw)
        except ValueError:
            if attempt >= attempts - 1:
                raise
            time.sleep(0.1 * (attempt + 1))
    return json.loads(json.dumps(default if default is not None else {}))


def locked_json_update(path: PathLike, mutate: Callable[[Any], Any], default: Any = None, *,
                       indent: Optional[int] = 2, ensure_ascii: bool = False,
                       timeout: float = 30, inplace_fallback: bool = True) -> Any:
    target = Path(path)
    with file_lock(target, timeout=timeout):
        data = _read_json(target, default)
        try:
            result = mutate(data)
        except SkipUpdate:
            return data
        if result is not None:
            data = result
        atomic_write_text(target, json.dumps(data, ensure_ascii=ensure_ascii, indent=indent),
                          inplace_fallback=inplace_fallback)
        return data


def _write_marker(directory: Path, marker: str, token: Optional[str]) -> dict:
    payload = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "token": token or uuid.uuid4().hex,
    }
    try:
        (directory / marker).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return payload


def reserve_exact_dir(root: PathLike, name: str, *, reserved_marker: str = ".reserved",
                      token: Optional[str] = None) -> Path:
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    target = base / name
    os.mkdir(target)
    _write_marker(target, reserved_marker, token)
    return target


def reserve_unique_dir(root: PathLike, base_name: str, *, start: int = 1,
                       pattern: str = "{base}-rev-{n}", reserved_marker: str = ".reserved",
                       token: Optional[str] = None, max_tries: int = 1000) -> Path:
    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    for n in range(int(start), int(start) + max_tries):
        target = base / pattern.format(base=base_name, n=n)
        try:
            os.mkdir(target)
        except FileExistsError:
            continue
        _write_marker(target, reserved_marker, token)
        return target
    raise FileExistsError(f"no free directory for {base_name} under {base}")


def read_reservation(directory: PathLike, reserved_marker: str = ".reserved") -> Optional[dict]:
    try:
        data = json.loads((Path(directory) / reserved_marker).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def release_reserved_dir(directory: PathLike, reserved_marker: str = ".reserved") -> bool:
    target = Path(directory)
    try:
        entries = [p.name for p in target.iterdir()]
    except OSError:
        return False
    if any(name != reserved_marker for name in entries):
        return False
    try:
        if reserved_marker in entries:
            (target / reserved_marker).unlink()
        target.rmdir()
        return True
    except OSError:
        return False


def _remove_tree(path: Path, budget: float) -> bool:
    deadline = time.monotonic() + max(0.0, budget)
    delay = 0.1
    while True:
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if time.monotonic() >= deadline:
                break
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2, 1.0)
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


@contextmanager
def private_temp_dir(prefix: str = "jy_", dir: Optional[PathLike] = None, *,
                     cleanup_timeout: float = 5.0) -> Iterator[Path]:
    if dir is not None:
        Path(dir).mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(dir) if dir is not None else None))
    try:
        yield path
    finally:
        try:
            _remove_tree(path, cleanup_timeout)
        except Exception:
            pass
