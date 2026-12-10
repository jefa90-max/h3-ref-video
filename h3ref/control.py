"""Cooperative run-scoped pause/stop control for managed workbench workers.

Stdlib-only (plus h3ref.i18n); h3ref never imports workbench. Direct CLI runs
without H3_WORKBENCH_WORKER=1 and a matching H3_WORKBENCH_OPERATION_ID ignore
leftover control.json files so CLI usage is never trapped at exit 75.
"""
from contextlib import contextmanager
import contextvars
import errno
from heapq import merge
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

try:
    import msvcrt
except ImportError:
    msvcrt = None

from . import config
from .i18n import message, use_lang

EXIT_CODE_PAUSED = 75
_ERROR_LINE_RE = re.compile(
    r"(?:^|\s)\[(?:ERROR|ERR|FATAL)\]"
    r"|(?:^|\s)(?:ERROR|FATAL|CRITICAL):"
    r"|\b[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception):"
    r"|\bTERMINAL_FAILED\b"
    r"|\bSTAGING_PLAN_FAILED\b"
    r"|^\d{2}:\d{2}:\d{2}\s+(?:frame failed|failed)\b",
    re.I,
)
_WARN_LINE_RE = re.compile(
    r"(?:^|\s)\[(?:WARN|WARNING)\]"
    r"|(?:^|\s)(?:WARN|WARNING):"
    r"|\bSUBTITLES\b"
    r"|\bSTAGING_PLAN_NETWORK_FAILED\b"
    r"|staging fallback",
    re.I,
)


def _has_node_warning(text: str) -> bool:
    # The old regex wildcard stopped at LF, even when feed_line received multiple lines.
    for line in text.split("\n"):
        node = line.find("节点")
        if node >= 0 and (line.find("不可用", node + 2) >= 0 or line.find("隔离", node + 2) >= 0):
            return True
    return False


class LogAlertTracker:
    """Plain-text log classifier with Python traceback continuation inheritance."""

    def __init__(self, *, warn: int = 0, error: int = 0, seq: int | None = None, in_traceback: bool = False):
        self._warn = int(warn)
        self._error = int(error)
        self._seq = int(warn + error) if seq is None else int(seq)
        self.in_traceback = in_traceback

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def counts(self) -> dict[str, int]:
        return {"warn": self._warn, "error": self._error}

    def feed_line(self, line: str) -> str:
        raw = line.rstrip("\r\n")
        stripped = raw.strip()
        if stripped == "Traceback (most recent call last):":
            self.in_traceback = True
            self._error += 1
            self._seq += 1
            return "error"
        if self.in_traceback:
            if not stripped:
                self.in_traceback = False
                return "info"
            if raw.startswith((" ", "\t")) or stripped.startswith('File "'):
                return "error"
            self.in_traceback = False
            return "error"
        if not stripped or stripped.startswith("JOB_PAUSED:"):
            return "info"
        if _ERROR_LINE_RE.search(stripped):
            self._error += 1
            self._seq += 1
            return "error"
        if _WARN_LINE_RE.search(stripped) or _has_node_warning(stripped):
            self._warn += 1
            self._seq += 1
            return "warn"
        return "info"

    def feed_text(self, text: str) -> list[str]:
        return [self.feed_line(line) for line in text.splitlines()]
_ACTIVE_CHECKER: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "h3ref_active_pause_checker", default=None
)


class JobPaused(Exception):
    """Raised at safe worker admission boundaries when pause/stop is requested."""

    def __init__(
        self,
        detail: str = "Job paused before next submission",
        *,
        control_path: Path | None = None,
        operation_id: str | None = None,
        action: str = "pause",
    ):
        super().__init__(detail)
        self.control_path = Path(control_path) if control_path is not None else None
        self.operation_id = operation_id
        self.action = action


def control_file(job_dir: Path | str) -> Path:
    return Path(job_dir) / "inputs" / "control.json"


REVISION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def valid_reset_skipped_segments(request: dict, total: int | None = None) -> bool:
    skipped = request.get("reset_skipped_segments", [])
    return isinstance(skipped, list) and all(
        type(number) is int and number > 0 and (total is None or number <= total) for number in skipped
    )


def valid_revision(value) -> bool:
    return isinstance(value, str) and bool(REVISION_RE.fullmatch(value))


def is_reparse_or_symlink(path: Path | str) -> bool:
    """Return True if path is a POSIX symlink or Windows NTFS junction/symlink."""
    try:
        if isinstance(path, Path):
            if path.is_symlink():
                return True
        elif os.path.islink(path):
            return True
        is_junc = getattr(path, "is_junction", None)
        if callable(is_junc):
            return bool(is_junc())
        st = os.lstat(path)
    except OSError:
        return False
    return stat_is_reparse_or_symlink(st)


def stat_is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(getattr(st, "st_mode", 0)):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if attrs & reparse_flag:
        tag = getattr(st, "st_reparse_tag", 0)
        mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
        symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
        if tag in (mount_tag, symlink_tag):
            return True
    return False


_HOST_IS_DARWIN = sys.platform == "darwin"


def _normalize_platform_root_alias(path: Path) -> Path:
    """Map macOS top-level OS aliases (/var, /tmp, /etc -> /private/...) without resolving user symlinks."""
    path_cls = type(path) if isinstance(path, Path) else Path
    raw = os.path.normpath(os.path.abspath(os.fspath(path)))
    if _HOST_IS_DARWIN:
        for alias in ("/var", "/tmp", "/etc"):
            if raw == alias or raw.startswith(alias + "/"):
                try:
                    target = os.readlink(alias)
                except OSError:
                    continue
                if target in (f"private{alias}", f"/private{alias}"):
                    return path_cls("/private" + raw)
    return path_cls(raw)


def _has_symlink_ancestor(path: Path) -> bool:
    """Return True if path contains '..'/NUL or any component/ancestor is a symlink or NTFS junction."""
    path_cls = type(path) if isinstance(path, Path) else Path
    raw_str = os.fspath(path)
    if "\x00" in raw_str or ".." in path_cls(raw_str).parts:
        return True
    norm = _normalize_platform_root_alias(path)
    parts = norm.parts
    if not parts:
        return False
    cur = path_cls(parts[0])
    for part in parts[1:]:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            return True
    return False


def open_safe_posix_worker_lock(job_dir: Path | str, *, create: bool) -> int:
    """Open <job_dir>/inputs/worker.lock safely on POSIX without following symlinks or blocking on FIFOs.

    Raises FileNotFoundError when create=False and the lock does not exist,
    or OSError when any parent/leaf is a symlink/junction, escapes job_dir/inputs, or is non-regular.
    """
    root = Path(job_dir)
    if _has_symlink_ancestor(root):
        raise OSError(f"Refusing symlinked lock ancestor: {root}")
    inputs_dir = root / "inputs"
    if is_reparse_or_symlink(_normalize_platform_root_alias(root)) or is_reparse_or_symlink(inputs_dir):
        raise OSError(f"Refusing symlinked lock parent: {inputs_dir}")
    lock_path = inputs_dir / "worker.lock"
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if _supports_posix_dir_fd_ops():
        inputs_dfd = _open_safe_inputs_dir_fd(root, create_inputs=create)
        try:
            try:
                st_leaf = os.lstat("worker.lock", dir_fd=inputs_dfd)
                if stat.S_ISLNK(st_leaf.st_mode):
                    raise OSError(f"Refusing symlinked lock file: {lock_path}")
            except FileNotFoundError:
                if not create:
                    raise
            if create:
                fd = os.open("worker.lock", flags | os.O_RDWR | os.O_CREAT, 0o600, dir_fd=inputs_dfd)
            else:
                # Prefer O_RDWR so POSIX flock(LOCK_EX) succeeds on Linux NFS (which rejects LOCK_EX on O_RDONLY fds);
                # fall back to O_RDONLY only for read-only permissions/mounts.
                try:
                    fd = os.open("worker.lock", flags | os.O_RDWR, dir_fd=inputs_dfd)
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EROFS):
                        fd = os.open("worker.lock", flags | os.O_RDONLY, dir_fd=inputs_dfd)
                    else:
                        raise
        finally:
            try:
                os.close(inputs_dfd)
            except OSError:
                pass
    else:
        if create:
            inputs_dir.mkdir(parents=True, exist_ok=True)
            if is_reparse_or_symlink(inputs_dir):
                raise OSError(f"Refusing symlinked lock parent: {inputs_dir}")
        root_resolved = root.resolve()
        inputs_resolved = inputs_dir.resolve()
        if inputs_resolved != root_resolved / "inputs":
            raise OSError(f"Lock directory escapes job root: {inputs_dir}")
        if is_reparse_or_symlink(lock_path):
            raise OSError(f"Refusing symlinked lock file: {lock_path}")
        if create:
            fd = os.open(str(lock_path), flags | os.O_RDWR | os.O_CREAT, 0o600)
        else:
            try:
                fd = os.open(str(lock_path), flags | os.O_RDWR)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EROFS):
                    fd = os.open(str(lock_path), flags | os.O_RDONLY)
                else:
                    raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing non-regular lock file: {lock_path}")
        if st.st_nlink != 1:
            raise OSError(f"Refusing hardlinked lock file: {lock_path}")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fd


def verify_posix_worker_lock(job_dir: Path | str, fd: int) -> None:
    """After flock, confirm the descriptor still owns the named, singly linked inode."""
    inputs = Path(job_dir) / "inputs"
    lock_path = inputs / "worker.lock"
    acquired = os.fstat(fd)
    with _safe_child_location(inputs, lock_path.name) as (child, dfd):
        current = os.lstat(child, dir_fd=dfd)
    if acquired.st_nlink != 1 or current.st_nlink != 1 or not os.path.samestat(acquired, current):
        raise OSError(f"Worker lock was replaced: {lock_path}")


def acquire_windows_worker_lock(job_dir: Path | str, *, create: bool):
    """Hold the first byte of inputs/worker.lock until the returned handle closes."""
    lock_path = Path(job_dir) / "inputs" / "worker.lock"
    fd = open_safe_posix_worker_lock(job_dir, create=create)
    try:
        if msvcrt is None:
            raise OSError("Windows worker locking is unavailable")
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise BlockingIOError(exc.errno, str(exc), lock_path) from exc
            raise
        if _has_symlink_ancestor(lock_path) or not os.path.samestat(os.fstat(fd), os.lstat(lock_path)):
            raise OSError(f"Refusing unsafe worker lock: {lock_path}")
        if not create:
            try:
                return os.fdopen(fd, "r+b")
            except OSError:
                return os.fdopen(fd, "rb")
        return os.fdopen(fd, "r+b")
    except BaseException:
        os.close(fd)
        raise


def write_posix_worker_lock_meta(fd: int, payload: dict) -> None:
    """Store ownership metadata while holding the worker flock."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        if os.write(fd, raw) != len(raw):
            raise OSError("Incomplete worker lock metadata write")
        _fsync_fd(fd)
    except OSError:
        # Missing or incomplete metadata prevents descendant-only recovery.
        clear_posix_worker_lock_meta(fd)


def clear_posix_worker_lock_meta(fd: int) -> None:
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            os.ftruncate(fd, 0)
    except OSError:
        pass


def read_posix_worker_lock_meta(job_dir: Path | str) -> tuple[dict | None, tuple[int, int] | None]:
    try:
        fd = open_safe_posix_worker_lock(job_dir, create=False)
    except OSError:
        return None, None
    try:
        st = os.fstat(fd)
        identity = (st.st_dev, st.st_ino)
        if not 0 < st.st_size <= 4096:
            return None, identity
        raw = os.read(fd, 4097)
        if len(raw) > 4096:
            return None, identity
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            return None, identity
        return (payload if isinstance(payload, dict) else None), identity
    except OSError:
        return None, None
    finally:
        os.close(fd)


_DEFAULT_SAFE_JSON_MAX_BYTES = 10 * 1024 * 1024
SAFE_JSON_MAX_BYTES = _DEFAULT_SAFE_JSON_MAX_BYTES
SAFE_STATE_JSON_MAX_BYTES = 64 * 1024 * 1024


def effective_state_json_max_bytes() -> int:
    """Return the read budget for state.json (64 MiB default; honors explicit SAFE_JSON_MAX_BYTES overrides)."""
    if SAFE_JSON_MAX_BYTES != _DEFAULT_SAFE_JSON_MAX_BYTES:
        return SAFE_JSON_MAX_BYTES
    return SAFE_STATE_JSON_MAX_BYTES


def safe_read_state_json(path: Path | str, *, require_dict: bool = True):
    """Safely read a job state.json file using effective_state_json_max_bytes()."""
    return safe_read_json(path, max_bytes=effective_state_json_max_bytes(), require_dict=require_dict)


def safe_read_json(
    path: Path | str,
    *,
    max_bytes: int | None = None,
    require_dict: bool = True,
):
    """Safely read a regular JSON file without following symlinks/junctions or blocking on FIFOs.

    Returns (parsed_or_None_if_missing, unreadable_flag).
    """
    if max_bytes is None:
        max_bytes = SAFE_JSON_MAX_BYTES
    target = path if isinstance(path, Path) else Path(path)
    try:
        exists, raw_bytes = safe_read_child_bytes(target.parent, target.name, max_bytes=max_bytes)
        if not exists:
            return None, False
        parsed = json.loads(raw_bytes.decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None, True
    if require_dict and not isinstance(parsed, dict):
        return None, True
    return parsed, False


def safe_read_text_bounded(
    path: Path | str, *, max_bytes: int = 2 * 1024 * 1024, redactions: tuple[bytes, ...] = (),
) -> str:
    """Safely read a regular UTF-8 text file without following symlinks/junctions or blocking on FIFOs."""
    target = path if isinstance(path, Path) else Path(path)
    redactions = tuple(filter(None, redactions))
    fd = -1
    try:
        fd, _ = open_safe_regular_file(target.parent, target.name)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            overlap = max(map(len, redactions), default=0)
            if overlap > max_bytes:
                return ""
            raw_bytes = handle.read(max_bytes + overlap)
        if not redactions:
            return raw_bytes.decode("utf-8", errors="replace")

        def occurrences(secret):
            start = raw_bytes.find(secret)
            while start >= 0:
                yield start, start + len(secret)
                start = raw_bytes.find(secret, start + 1)

        pieces = bytearray()
        cursor = 0
        for start, end in merge(*(occurrences(secret) for secret in redactions)):
            if start > cursor or not pieces:
                if start >= max_bytes:
                    break
                pieces.extend(raw_bytes[cursor:start])
                pieces.extend(b"[REDACTED]")
            cursor = max(cursor, end)
        pieces.extend(raw_bytes[cursor:max_bytes])
        bounded = pieces[:max_bytes].decode("utf-8", errors="replace")
        return bounded.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    except OSError:
        return ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _valid_direct_child_name(name: str) -> bool:
    return (isinstance(name, str) and bool(name) and name not in (".", "..")
            and not any(char in name for char in ("/", "\\", "\x00"))
            and not (os.name == "nt" and ":" in name))


def safe_output_child(out_dir: Path | str, name: str) -> Path | None:
    """Resolve a direct child of <out_dir> without traversal, symlinks, or NTFS junctions."""
    if not _valid_direct_child_name(name):
        return None
    root = Path(out_dir)
    if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)):
        return None
    try:
        root_resolved = root.resolve()
        candidate = root / name
        if is_reparse_or_symlink(candidate):
            return None
        resolved = candidate.resolve()
        if resolved.parent != root_resolved:
            return None
    except OSError:
        return None
    return resolved


def _open_traversal_fd(part: str, *, dir_fd: int | None = None, readable: bool = False) -> int:
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    search = 0 if readable else getattr(os, "O_SEARCH", 0)
    try:
        return os.open(part, flags | search | os.O_RDONLY, dir_fd=dir_fd)
    except OSError as exc:
        path_only = 0 if readable else getattr(os, "O_PATH", 0)
        if exc.errno != errno.EACCES or not path_only:
            raise
        return os.open(part, flags | path_only, dir_fd=dir_fd)


def _open_safe_dir_fd(directory: Path | str, *, readable: bool = False) -> int:
    """Traverse every path component of directory with O_DIRECTORY|O_NOFOLLOW and return its dir_fd."""
    raw_dir = os.fspath(directory)
    if "\x00" in raw_dir or ".." in Path(raw_dir).parts:
        raise PermissionError("unsafe directory traversal")
    norm = _normalize_platform_root_alias(Path(raw_dir))
    parts = norm.parts
    if not parts:
        raise PermissionError("unsafe directory path")
    dfd = _open_traversal_fd(parts[0], readable=readable and len(parts) == 1)
    try:
        for index, part in enumerate(parts[1:], start=1):
            try:
                nxt = _open_traversal_fd(part, dir_fd=dfd, readable=readable and index == len(parts) - 1)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError(f"unsafe symlinked path component: {part}") from exc
                raise
            os.close(dfd)
            dfd = nxt
        out_fd = dfd
        dfd = -1
        return out_fd
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass


@contextmanager
def _safe_child_location(parent_dir: Path | str, name: str, *, allow_symlink: bool = False):
    if (
        not isinstance(name, str) or not name or name in (".", "..")
        or any(mark in name for mark in ("/", "\\", "\x00"))
        or (os.name == "nt" and ":" in name)
    ):
        raise OSError(f"Refusing unsafe child filename: {name!r}")
    if _supports_posix_dir_fd_ops():
        dfd = _open_safe_dir_fd(parent_dir)
        try:
            yield name, dfd
        finally:
            os.close(dfd)
        return
    parent = parent_dir if isinstance(parent_dir, Path) else Path(parent_dir)
    child = parent / name
    if _has_symlink_ancestor(parent) or (not allow_symlink and is_reparse_or_symlink(child)):
        raise OSError(f"Refusing symlink or reparse child: {child}")
    yield child, None


def open_safe_regular_file(root: Path | str, relative_path: Path | str, *, writable: bool = False) -> tuple[int, os.stat_result]:
    """Open a regular file beneath root. The caller owns the returned descriptor."""
    relative = Path(relative_path)
    if (
        relative.anchor or not relative.parts
        or any(part == ".." or "\\" in part or "\x00" in part for part in relative.parts)
        or (os.name == "nt" and any(":" in part for part in relative.parts))
    ):
        raise PermissionError(f"Unsafe relative file path: {relative}")
    flags = (
        (os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    )
    # _safe_child_location walks and pins the full parent path on POSIX.
    fd = -1
    try:
        with _safe_child_location(Path(root) / relative.parent, relative.name) as (child, dfd):
            fd = os.open(child, flags, dir_fd=dfd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing non-regular file: {child}")
            if dfd is None and (
                _has_symlink_ancestor(Path(child)) or not os.path.samestat(st, os.lstat(child))
            ):
                raise PermissionError(f"Unsafe file replacement: {child}")
        return fd, st
    except BaseException:
        if fd >= 0:
            os.close(fd)
        raise


def has_nonempty_regular_file(root: Path | str, relative_path: Path | str) -> bool:
    try:
        return require_nonempty_regular_file(root, relative_path)
    except OSError:
        return False


def require_nonempty_regular_file(root: Path | str, relative_path: Path | str) -> bool:
    """Distinguish absent or empty media from unsafe or unreadable media."""
    try:
        fd, info = open_safe_regular_file(root, relative_path)
    except FileNotFoundError:
        return False
    os.close(fd)
    return info.st_size > 0


def safe_read_child_bytes(parent_dir: Path | str, name: str, *, max_bytes: int) -> tuple[bool, bytes | None]:
    """Read a bounded regular file without following links or blocking on FIFOs."""
    flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    )
    try:
        with _safe_child_location(parent_dir, name) as (child, dfd):
            fd = os.open(child, flags, dir_fd=dfd)
    except FileNotFoundError:
        return False, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing non-regular child: {parent_dir}/{name}")
        if dfd is None and (
            _has_symlink_ancestor(child) or not os.path.samestat(st, os.lstat(child))
        ):
            raise PermissionError(f"Unsafe file replacement: {child}")
        if st.st_size > max_bytes:
            raise OSError(f"Child {parent_dir}/{name} exceeds {max_bytes} bytes")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise OSError(f"Child {parent_dir}/{name} exceeds {max_bytes} bytes")
        return True, raw
    finally:
        os.close(fd)


def safe_child_exists(parent_dir: Path | str, name: str) -> bool:
    """Check for a regular child without opening it."""
    try:
        with _safe_child_location(parent_dir, name) as (child, dfd):
            st = os.lstat(child, dir_fd=dfd)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing non-regular child: {parent_dir}/{name}")
    return True


def safe_unlink_child(parent_dir: Path | str, name: str, *, symlink_only: bool = False) -> None:
    try:
        with _safe_child_location(parent_dir, name, allow_symlink=symlink_only) as (child, dfd):
            mode = os.lstat(child, dir_fd=dfd).st_mode
            if symlink_only:
                if not stat.S_ISLNK(mode):
                    return
            elif not stat.S_ISREG(mode):
                raise OSError(f"Refusing to unlink non-regular child: {parent_dir}/{name}")
            os.unlink(child, dir_fd=dfd)
    except FileNotFoundError:
        return


def safe_list_children(directory: Path | str) -> list[str]:
    """List names in a directory opened without following links."""
    if _supports_posix_dir_fd_ops() and os.listdir in os.supports_fd:
        dfd = _open_safe_dir_fd(directory, readable=True)
        try:
            return os.listdir(dfd)
        finally:
            os.close(dfd)
    if _has_symlink_ancestor(Path(directory)):
        raise OSError(f"Refusing symlink or reparse directory: {directory}")
    return os.listdir(directory)


def safe_mkdir_child(parent_dir: Path | str, name: str) -> None:
    with _safe_child_location(parent_dir, name) as (child, dfd):
        try:
            os.mkdir(child, dir_fd=dfd)
        except FileExistsError:
            st = os.lstat(child, dir_fd=dfd)
            if not stat.S_ISDIR(st.st_mode) or stat_is_reparse_or_symlink(st):
                raise


def atomic_write_text_safe(path: Path | str, text: str) -> None:
    """Atomically write UTF-8 text."""
    atomic_write_bytes_safe(path, text.encode("utf-8"))


def atomic_write_bytes_safe(path: Path | str, raw_bytes: bytes) -> None:
    """Atomically write bytes via a unique O_CREAT|O_EXCL|O_NOFOLLOW sibling temp file."""
    def write_bytes(handle):
        handle.write(raw_bytes)
        handle.flush()
        _fsync_fd(handle.fileno())

    _atomic_write_safe(path, write_bytes)


def atomic_copy_regular_file(source_root: Path | str, source_path: Path | str, target: Path | str) -> None:
    """Stream a confined regular file into a new sibling of target, then replace target atomically."""
    source_fd, source_stat = open_safe_regular_file(source_root, source_path)
    try:
        with os.fdopen(source_fd, "rb", closefd=False) as source:
            def copy_to(handle):
                shutil.copyfileobj(source, handle, length=256 * 1024)
                handle.flush()

            # Artifact URLs include mtime and size, including during backup visibility.
            _atomic_write_safe(
                target, copy_to, timestamps=(source_stat.st_atime_ns, source_stat.st_mtime_ns), durable=True,
            )
    finally:
        os.close(source_fd)


def move_regular_file(source: Path, target: Path) -> None:
    """Atomically move a confined regular file on the same filesystem."""
    with _safe_child_location(source.parent, source.name) as (src, src_dfd):
        with _safe_child_location(target.parent, target.name) as (dst, dst_dfd):
            if not stat.S_ISREG(os.lstat(src, dir_fd=src_dfd).st_mode):
                raise OSError(f"Refusing non-regular move source: {source}")
            try:
                target_mode = os.lstat(dst, dir_fd=dst_dfd).st_mode
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(target_mode):
                    raise OSError(f"Refusing non-regular move target: {target}")
            if src_dfd is not None and dst_dfd is not None and (_POSIX_DIR_FD_CAPABLE or _POSIX_RENAME_AT_CAPABLE):
                _replace_at(src, dst, src_dfd, dst_dfd=dst_dfd)
            else:
                config.atomic_replace(Path(source), Path(target))


def publish_staged_regular_file(source: Path, target: Path) -> None:
    """Publish a completed file from a private staging directory."""
    if _supports_posix_dir_fd_ops() and (_POSIX_DIR_FD_CAPABLE or _POSIX_RENAME_AT_CAPABLE):
        src_dfd = _open_safe_dir_fd(source.parent)
        try:
            dst_dfd = _open_safe_dir_fd(target.parent, readable=True)
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(source.name, flags, dir_fd=src_dfd)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise OSError(f"Refusing non-regular staged file: {source}")
                    _fsync_fd(fd)
                    if not os.path.samestat(st, os.lstat(source.name, dir_fd=src_dfd)):
                        raise OSError(f"Staged file changed: {source}")
                    try:
                        dst_stat = os.lstat(target.name, dir_fd=dst_dfd)
                    except FileNotFoundError:
                        dst_stat = None
                    if dst_stat is not None and not stat.S_ISREG(dst_stat.st_mode):
                        raise OSError(f"Refusing non-regular write target: {target}")
                    try:
                        _replace_at(source.name, target.name, src_dfd, dst_dfd=dst_dfd)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                    else:
                        _fsync_dir_fd(dst_dfd)
                        return
                finally:
                    os.close(fd)
            finally:
                os.close(dst_dfd)
        finally:
            os.close(src_dfd)
    atomic_copy_regular_file(source.parent, source.name, target)


def _atomic_write_safe(
    path: Path | str, write, *, timestamps: tuple[int, int] | None = None, durable: bool = False,
) -> None:
    path_cls = type(path) if isinstance(path, Path) else Path
    target_str = os.fspath(path)
    if "\x00" in target_str or ".." in path_cls(target_str).parts:
        raise OSError(f"Refusing unsafe write target: {target_str}")
    parent_str = os.path.dirname(target_str) or "."
    base_name = os.path.basename(target_str)
    if base_name in ("", ".", "..") or (os.name == "nt" and ":" in base_name):
        raise OSError(f"Refusing invalid write target: {target_str}")
    if (
        _has_symlink_ancestor(path_cls(parent_str))
        or is_reparse_or_symlink(_normalize_platform_root_alias(path_cls(parent_str)))
        or is_reparse_or_symlink(path_cls(target_str))
    ):
        raise OSError(f"Refusing symlink or reparse write target: {target_str}")
    tmp_name = f".{base_name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if _supports_posix_dir_fd_ops() and (_POSIX_DIR_FD_CAPABLE or _POSIX_RENAME_AT_CAPABLE):
        parent_dfd = _open_safe_dir_fd(parent_str, readable=durable)
        fd = -1
        created_tmp = False
        try:
            try:
                st = os.lstat(base_name, dir_fd=parent_dfd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Refusing non-regular write target: {target_str}")
            except FileNotFoundError:
                pass
            fd = os.open(tmp_name, flags, 0o600, dir_fd=parent_dfd)
            created_tmp = True
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                write(handle)
                if timestamps is not None and os.utime in os.supports_fd:
                    os.utime(handle.fileno(), ns=timestamps)
                if durable:
                    handle.flush()
                    _fsync_fd(handle.fileno())
            try:
                st = os.lstat(base_name, dir_fd=parent_dfd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Refusing non-regular write target: {target_str}")
            except FileNotFoundError:
                pass
            _replace_at(tmp_name, base_name, parent_dfd)
            created_tmp = False
            if durable:
                _fsync_dir_fd(parent_dfd)
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if created_tmp:
                try:
                    os.unlink(tmp_name, dir_fd=parent_dfd)
                except OSError:
                    pass
            raise
        finally:
            try:
                os.close(parent_dfd)
            except OSError:
                pass
        return
    tmp_str = os.path.join(parent_str, tmp_name)
    fd = -1
    created_tmp = False
    try:
        fd = os.open(tmp_str, flags, 0o600)
        created_tmp = True
        temp_stat = os.fstat(fd)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            write(handle)
            if durable:
                handle.flush()
                _fsync_fd(handle.fileno())
        if (_has_symlink_ancestor(path_cls(target_str)) or is_reparse_or_symlink(path_cls(tmp_str))
                or not os.path.samestat(temp_stat, os.lstat(tmp_str))):
            raise OSError(f"Unsafe path replacement: {target_str}")
        if timestamps is not None:
            if os.utime in os.supports_follow_symlinks:
                os.utime(tmp_str, ns=timestamps, follow_symlinks=False)
            else:
                os.utime(tmp_str, ns=timestamps)
        try:
            st = os.lstat(target_str)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing non-regular write target: {target_str}")
        except FileNotFoundError:
            pass
        config.atomic_replace(path_cls(tmp_str), path_cls(target_str))
        created_tmp = False
        if durable:
            fsync_directory(path_cls(parent_str))
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if created_tmp and not _has_symlink_ancestor(path_cls(tmp_str)):
            try:
                os.unlink(tmp_str)
            except OSError:
                pass
        raise


def atomic_write_json_safe(path: Path | str, value) -> None:
    """Atomically write indented JSON using atomic_write_text_safe."""
    atomic_write_text_safe(path, json.dumps(value, ensure_ascii=False, indent=2))


def safe_inputs_child(out_dir: Path | str, name: str) -> Path | None:
    """Resolve a direct child of <out_dir>/inputs without traversal, symlinks, or NTFS junctions."""
    if not _valid_direct_child_name(name):
        return None
    root = Path(out_dir)
    inputs_dir = root / "inputs"
    if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)) or is_reparse_or_symlink(inputs_dir):
        return None
    try:
        root_resolved = root.resolve()
        inputs_resolved = inputs_dir.resolve()
        if inputs_resolved != root_resolved / "inputs":
            return None
        candidate = inputs_dir / name
        if is_reparse_or_symlink(candidate):
            return None
        resolved = candidate.resolve()
        if resolved.parent != inputs_resolved:
            return None
    except OSError:
        return None
    return resolved


_DIR_FD_SUPPORTS = getattr(os, "supports_dir_fd", set())


def _supports_lstat_dir_fd() -> bool:
    if os.lstat in _DIR_FD_SUPPORTS:
        return True
    if os.stat not in _DIR_FD_SUPPORTS:
        return False
    try:
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.lstat(".", dir_fd=fd)
            return True
        finally:
            os.close(fd)
    except (OSError, TypeError, NotImplementedError):
        return False


_POSIX_TRAVERSAL_CAPABLE = bool(
    os.open in _DIR_FD_SUPPORTS
    and os.unlink in _DIR_FD_SUPPORTS
    and os.mkdir in _DIR_FD_SUPPORTS
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and _supports_lstat_dir_fd()
)
_POSIX_DIR_FD_CAPABLE = _POSIX_TRAVERSAL_CAPABLE and os.replace in _DIR_FD_SUPPORTS
_POSIX_RENAME_AT_CAPABLE = _POSIX_TRAVERSAL_CAPABLE and os.rename in _DIR_FD_SUPPORTS


def _replace_at(source: str, destination: str, dfd: int, *, dst_dfd: int | None = None) -> None:
    # CPython can register renameat only under os.rename. POSIX rename replaces a regular destination atomically.
    replace = os.replace if _POSIX_DIR_FD_CAPABLE else os.rename
    replace(source, destination, src_dir_fd=dfd, dst_dir_fd=dfd if dst_dfd is None else dst_dfd)


def _fsync_fd(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP), errno.EROFS):
            raise


def _fsync_dir_fd(dfd: int) -> None:
    _fsync_fd(dfd)


def fsync_directory(directory: Path | str) -> None:
    if not _supports_posix_dir_fd_ops():
        return
    dfd = _open_safe_dir_fd(directory, readable=True)
    try:
        _fsync_dir_fd(dfd)
    finally:
        os.close(dfd)


def _supports_posix_dir_fd_ops() -> bool:
    return os.name != "nt" and _POSIX_TRAVERSAL_CAPABLE


def _open_safe_inputs_dir_fd(out_dir: Path | str, *, create_inputs: bool = False) -> int:
    """Traverse every path component of <out_dir>/inputs with O_DIRECTORY|O_NOFOLLOW and return its dir_fd."""
    raw_root = os.fspath(out_dir)
    if "\x00" in raw_root or ".." in Path(raw_root).parts:
        raise PermissionError("unsafe output_dir traversal")
    root = Path(raw_root)
    if is_reparse_or_symlink(_normalize_platform_root_alias(root)) or is_reparse_or_symlink(root / "inputs"):
        raise PermissionError(f"unsafe symlink or junction under {root}")
    norm = _normalize_platform_root_alias(root)
    parts = norm.parts
    if not parts:
        raise PermissionError("unsafe output_dir")
    dfd = _open_traversal_fd(parts[0])
    try:
        for part in (*parts[1:], "inputs"):
            try:
                nxt = _open_traversal_fd(part, dir_fd=dfd)
            except FileNotFoundError:
                if not create_inputs:
                    raise
                try:
                    os.mkdir(part, dir_fd=dfd)
                except FileExistsError:
                    pass
                try:
                    nxt = _open_traversal_fd(part, dir_fd=dfd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PermissionError(f"unsafe symlinked path component: {part}") from exc
                    raise
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError(f"unsafe symlinked path component: {part}") from exc
                raise
            os.close(dfd)
            dfd = nxt
        out_fd = dfd
        dfd = -1
        return out_fd
    finally:
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass


def open_safe_inputs_file(out_dir: Path | str, name: str) -> int:
    """Open <out_dir>/inputs/<name> read-only by traversing every directory component with O_NOFOLLOW.

    Raises FileNotFoundError if any component or leaf does not exist,
    or PermissionError / OSError if any ancestor, inputs/, or leaf is a symlink/junction/non-directory.
    """
    if not _valid_direct_child_name(name):
        raise PermissionError("unsafe inputs filename")
    raw_root = os.fspath(out_dir)
    if "\x00" in raw_root or ".." in Path(raw_root).parts:
        raise PermissionError("unsafe output_dir traversal")
    root = Path(raw_root)
    if (
        os.name != "nt"
        and os.open in getattr(os, "supports_dir_fd", set())
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    ):
        file_flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0)
        )
        dfd = _open_safe_inputs_dir_fd(root, create_inputs=False)
        try:
            try:
                return os.open(name, file_flags, dir_fd=dfd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise PermissionError(f"unsafe symlinked leaf: {name}") from exc
                raise
        finally:
            try:
                os.close(dfd)
            except OSError:
                pass
    req_path = safe_inputs_child(root, name)
    if req_path is None:
        raise PermissionError("unsafe inputs path")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(str(req_path), flags)
    try:
        if _has_symlink_ancestor(req_path) or not os.path.samestat(os.fstat(fd), os.lstat(req_path)):
            raise PermissionError(f"Unsafe file replacement: {req_path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def safe_staged_dir(out_dir: Path | str, revision) -> Path | None:
    """Resolve <out_dir>/inputs/segment-<revision> safely."""
    if not valid_revision(revision):
        return None
    return safe_inputs_child(out_dir, f"segment-{revision}")


def safe_staged_state_path(out_dir: Path | str, revision) -> Path | None:
    """Resolve <out_dir>/inputs/segment-<revision>/state.json without traversal, symlinks, or junctions."""
    staged_dir = safe_staged_dir(out_dir, revision)
    if staged_dir is None:
        return None
    state_path = staged_dir / "state.json"
    try:
        if is_reparse_or_symlink(state_path):
            return None
        resolved = state_path.resolve()
        if resolved.parent != staged_dir:
            return None
    except OSError:
        return None
    return resolved


def _assert_safe_control_parent(job_dir: Path | str) -> tuple[Path, Path]:
    root = Path(job_dir)
    if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)):
        raise OSError(f"Refusing symlinked job directory: {root}")
    root_resolved = root.resolve()
    inputs_dir = root / "inputs"
    if is_reparse_or_symlink(inputs_dir):
        raise OSError(f"Refusing symlinked control directory: {inputs_dir}")
    inputs_dir.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(inputs_dir):
        raise OSError(f"Refusing symlinked control directory: {inputs_dir}")
    inputs_resolved = inputs_dir.resolve()
    if inputs_resolved != root_resolved / "inputs":
        raise OSError(f"Control directory escapes job root: {inputs_dir}")
    ctrl_path = inputs_dir / "control.json"
    if is_reparse_or_symlink(ctrl_path):
        raise OSError(f"Refusing symlinked control file: {ctrl_path}")
    return inputs_dir, ctrl_path


def write_control_file(job_dir: Path | str, payload: dict) -> Path:
    """Atomically write inputs/control.json without following symlinks or fixed .tmp paths."""
    raw_bytes = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    if _supports_posix_dir_fd_ops() and (_POSIX_DIR_FD_CAPABLE or _POSIX_RENAME_AT_CAPABLE):
        root = Path(job_dir)
        if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)):
            raise OSError(f"Refusing symlinked job directory: {root}")
        ctrl_path = root / "inputs" / "control.json"
        inputs_dfd = _open_safe_inputs_dir_fd(root, create_inputs=True)
        tmp_name = f".control.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        fd = -1
        created_tmp = False
        try:
            try:
                st = os.lstat("control.json", dir_fd=inputs_dfd)
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(f"Refusing symlinked control file: {ctrl_path}")
            except FileNotFoundError:
                pass
            fd = os.open(tmp_name, flags, 0o600, dir_fd=inputs_dfd)
            created_tmp = True
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(raw_bytes)
                handle.flush()
            try:
                st = os.lstat("control.json", dir_fd=inputs_dfd)
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(f"Refusing symlinked control file: {ctrl_path}")
            except FileNotFoundError:
                pass
            _replace_at(tmp_name, "control.json", inputs_dfd)
            created_tmp = False
        except BaseException:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if created_tmp:
                try:
                    os.unlink(tmp_name, dir_fd=inputs_dfd)
                except OSError:
                    pass
            raise
        finally:
            try:
                os.close(inputs_dfd)
            except OSError:
                pass
        return ctrl_path

    inputs_dir, ctrl_path = _assert_safe_control_parent(job_dir)
    tmp_path = inputs_dir / f".control.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = os.open(str(tmp_path), flags, 0o600)
    temp_stat = None
    try:
        temp_stat = os.fstat(fd)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(raw_bytes)
            handle.flush()
        if (_has_symlink_ancestor(ctrl_path) or is_reparse_or_symlink(tmp_path)
                or not os.path.samestat(temp_stat, os.lstat(tmp_path))):
            raise PermissionError(f"Unsafe control file replacement: {ctrl_path}")
        try:
            target_stat = os.lstat(ctrl_path)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(target_stat.st_mode) or stat_is_reparse_or_symlink(target_stat):
                raise PermissionError(f"Refusing unsafe control file: {ctrl_path}")
        config.atomic_replace(tmp_path, ctrl_path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if temp_stat is not None and not _has_symlink_ancestor(tmp_path) and os.path.samestat(temp_stat, os.lstat(tmp_path)):
                tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return ctrl_path


def unlink_control_file(job_dir: Path | str) -> None:
    root = Path(job_dir)
    if _supports_posix_dir_fd_ops():
        if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)):
            return
        try:
            inputs_dfd = _open_safe_inputs_dir_fd(root, create_inputs=False)
        except OSError:
            return
        try:
            try:
                st = os.lstat("control.json", dir_fd=inputs_dfd)
            except FileNotFoundError:
                return
            if not stat.S_ISREG(st.st_mode):
                return
            try:
                os.unlink("control.json", dir_fd=inputs_dfd)
            except FileNotFoundError:
                return
        except OSError:
            return
        finally:
            try:
                os.close(inputs_dfd)
            except OSError:
                pass
        return

    inputs_dir = root / "inputs"
    if _has_symlink_ancestor(root) or is_reparse_or_symlink(_normalize_platform_root_alias(root)) or is_reparse_or_symlink(inputs_dir):
        return
    try:
        root_resolved = root.resolve()
        inputs_resolved = inputs_dir.resolve()
        if inputs_resolved != root_resolved / "inputs":
            return
        ctrl_path = inputs_dir / "control.json"
        if is_reparse_or_symlink(ctrl_path):
            return
        if ctrl_path.resolve().parent != inputs_resolved or not stat.S_ISREG(ctrl_path.lstat().st_mode):
            return
        ctrl_path.unlink(missing_ok=True)
    except OSError:
        return


def active_pause_checker() -> Callable[[], bool] | None:
    return _ACTIVE_CHECKER.get()


@contextmanager
def admission_scope(checker: Callable[[], bool] | None):
    if checker is None:
        yield
        return
    token = _ACTIVE_CHECKER.set(checker)
    try:
        yield
    finally:
        _ACTIVE_CHECKER.reset(token)


_PAUSE_LATCH_LOCK = threading.Lock()
_PAUSE_LATCH: set[tuple[str, str]] = set()


def should_pause(
    job_dir: Path | str | None = None,
    should_pause_cb: Callable[[], bool] | None = None,
) -> bool:
    """Return True when cooperative pause/stop is requested for this run."""
    if should_pause_cb is not None:
        return bool(should_pause_cb())
    if job_dir is None:
        checker = _ACTIVE_CHECKER.get()
        return bool(checker()) if checker is not None else False
    if os.environ.get("H3_WORKBENCH_WORKER") != "1":
        return False
    expected_op = (os.environ.get("H3_WORKBENCH_OPERATION_ID") or "").strip()
    if not expected_op:
        return False
    latch_entry = (os.path.normcase(str(_normalize_platform_root_alias(Path(job_dir)).absolute())), expected_op)
    with _PAUSE_LATCH_LOCK:
        if latch_entry in _PAUSE_LATCH:
            return True
    path = control_file(job_dir)
    max_control_bytes = 64 * 1024
    raw_bytes = None
    last_exc: OSError | None = None
    retry_delays = (0.02, 0.04, 0.06, 0.08)
    for attempt in range(len(retry_delays) + 1):
        fd = -1
        try:
            fd = open_safe_inputs_file(job_dir, "control.json")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                st = os.fstat(handle.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(errno.EINVAL, "control file is not a regular file")
                if st.st_size > max_control_bytes:
                    raise OSError("control file exceeds size limit")
                chunk = handle.read(max_control_bytes + 1)
                if len(chunk) > max_control_bytes:
                    raise OSError("control file exceeds size limit")
                raw_bytes = chunk
            last_exc = None
            break
        except FileNotFoundError:
            with _PAUSE_LATCH_LOCK:
                return latch_entry in _PAUSE_LATCH
        except PermissionError as exc:
            last_exc = exc
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
        except OSError as exc:
            last_exc = exc
            break
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if last_exc is not None:
        unsafe = (
            last_exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.EINVAL, errno.ENXIO)
            or (isinstance(last_exc, PermissionError) and last_exc.errno is None)
        )
        warning = "unsafe" if unsafe else "unreadable"
        sys.stderr.write(f"[WARN] {warning} control file {path}: {type(last_exc).__name__}\n")
        sys.stderr.flush()
        return True
    try:
        raw = (raw_bytes or b"").decode("utf-8-sig")
        payload = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        sys.stderr.write(f"[WARN] corrupt control file {path}: {type(exc).__name__}\n")
        sys.stderr.flush()
        return True
    if not isinstance(payload, dict):
        sys.stderr.write(f"[WARN] invalid control file {path}: TypeError\n")
        sys.stderr.flush()
        return True
    with _PAUSE_LATCH_LOCK:
        if payload.get("operation_id") == expected_op and payload.get("action") in ("pause", "stop"):
            _PAUSE_LATCH.add(latch_entry)
        return latch_entry in _PAUSE_LATCH


def make_pause_checker(
    job_dir: Path | str | None = None,
    should_pause_cb: Callable[[], bool] | None = None,
) -> Callable[[], bool] | None:
    """Return a pause predicate only when an explicit callback or managed worker env is active."""
    if should_pause_cb is not None:
        return should_pause_cb
    if (
        job_dir is not None
        and os.environ.get("H3_WORKBENCH_WORKER") == "1"
        and (os.environ.get("H3_WORKBENCH_OPERATION_ID") or "").strip()
    ):
        target = Path(job_dir)
        return lambda: should_pause(target)
    return None


def check_pause(
    job_dir: Path | str | None = None,
    *,
    should_pause: Callable[[], bool] | None = None,
) -> None:
    """Raise JobPaused if pause/stop is active via callback, scope, or run-scoped control.json."""
    checker = should_pause if should_pause is not None else _ACTIVE_CHECKER.get()
    if checker is not None:
        if checker():
            raise JobPaused(
                control_path=control_file(job_dir) if job_dir is not None else None,
                operation_id=(os.environ.get("H3_WORKBENCH_OPERATION_ID") or "").strip() or None,
            )
        return
    if job_dir is not None and globals()["should_pause"](job_dir):
        raise JobPaused(
            control_path=control_file(job_dir),
            operation_id=(os.environ.get("H3_WORKBENCH_OPERATION_ID") or "").strip() or None,
        )


def sleep_interruptible(
    seconds: float,
    *,
    should_pause: Callable[[], bool] | None = None,
    step: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Sleep in bounded slices checking pause between slices; plain sleep when no checker is active."""
    checker = should_pause if should_pause is not None else _ACTIVE_CHECKER.get()
    if checker is None:
        sleep(seconds)
        return
    remaining = max(0.0, float(seconds))
    slice_step = max(0.05, float(step))
    while remaining > 0.0:
        check_pause(should_pause=checker)
        chunk = min(slice_step, remaining)
        sleep(chunk)
        remaining -= chunk
    check_pause(should_pause=checker)


def emit_paused_diagnostic(
    exc: JobPaused,
    *,
    job_dir: Path | str | None = None,
    lang: str | None = None,
) -> None:
    """Write localized pause notice + machine-readable JOB_PAUSED diagnostic strictly to stderr."""
    ctrl_path = exc.control_path or (control_file(job_dir) if job_dir is not None else None)
    op_id = exc.operation_id or (os.environ.get("H3_WORKBENCH_OPERATION_ID") or "").strip() or "unknown"
    with use_lang(lang):
        notice = message("job_paused_exit")
    line = (
        f"JOB_PAUSED: {notice} "
        f"control_file={ctrl_path or 'callback'} "
        f"operation_id={op_id} "
        f"side_effects=partial "
        f"recovery=POST /api/jobs/<id>/resume "
        f"doc=docs/workbench.md#job-control-errors\n"
    )
    sys.stderr.write(line)
    sys.stderr.flush()


_VALID_WORKER_OPERATIONS = (
    "pipeline",
    "frames",
    "frame",
    "segment",
    "assemble",
    "rewrite_segment",
    "rewrite_prompts",
)


def load_worker_request(request_path: Path | str, *, env: dict[str, str] | None = None) -> dict:
    """Safely load a worker's inputs/request.json and validate/pin identity and control fields.

    Uses safe_read_json (refusing symlinks, FIFOs, and oversized/corrupt JSON) and enforces
    authoritative H3_WORKBENCH_OUTPUT_DIR / H3_WORKBENCH_KIND / H3_WORKBENCH_DEMO /
    H3_WORKBENCH_OPERATION / H3_DRAIN_ONLY / H3_WORKBENCH_DRAIN_NO_ASSEMBLE when present,
    as well as the directory implied by <out_dir>/inputs/request.json.
    """
    raw_arg = os.fspath(request_path)
    if not isinstance(raw_arg, str) or not raw_arg.strip() or "\x00" in raw_arg or ".." in Path(raw_arg).parts:
        raise ValueError("Unsafe worker request.json path")
    req_path = Path(raw_arg)
    if _has_symlink_ancestor(req_path) or is_reparse_or_symlink(req_path):
        raise ValueError("Refusing symlinked worker request.json path")
    raw, bad = safe_read_json(req_path, require_dict=True)
    if bad or raw is None:
        raise ValueError("Unreadable or unsafe worker request.json")

    def _norm(p: Path | str) -> str:
        return os.path.normcase(os.path.normpath(os.fspath(_normalize_platform_root_alias(Path(p)))))

    env_map = os.environ if env is None else env
    env_out = str(env_map.get("H3_WORKBENCH_OUTPUT_DIR") or "").strip()
    if env_out:
        if "\x00" in env_out or ".." in Path(env_out).parts:
            raise ValueError("Unsafe H3_WORKBENCH_OUTPUT_DIR for worker request.json")
        expected_req = Path(env_out) / "inputs" / "request.json"
        if _norm(req_path) != _norm(expected_req):
            raise ValueError("Worker request.json path does not match H3_WORKBENCH_OUTPUT_DIR")
        expected_out = env_out
    elif req_path.parent.name == "inputs":
        expected_out = str(req_path.parent.parent)
    else:
        expected_out = None

    if expected_out is not None:
        if "output_dir" in raw:
            req_out = raw.get("output_dir")
            if not isinstance(req_out, str) or not req_out.strip() or "\x00" in req_out or ".." in Path(req_out).parts:
                raise ValueError("Invalid output_dir in worker request.json")
            if _norm(req_out) != _norm(expected_out):
                raise ValueError("Worker request.json output_dir does not match job directory")
        raw = dict(raw)
        raw["output_dir"] = expected_out

    env_kind = str(env_map.get("H3_WORKBENCH_KIND") or "").strip()
    if env_kind:
        if "kind" in raw and (not isinstance(raw.get("kind"), str) or raw.get("kind") != env_kind):
            raise ValueError("Worker request.json kind does not match H3_WORKBENCH_KIND")
        raw = dict(raw)
        raw["kind"] = env_kind

    for name in ("H3_WORKBENCH_DEMO", "H3_DRAIN_ONLY", "H3_WORKBENCH_DRAIN_NO_ASSEMBLE"):
        if str(env_map.get(name) or "").strip() not in ("", "0", "1"):
            raise ValueError(f"Invalid {name} for worker request.json")
    env_demo = str(env_map.get("H3_WORKBENCH_DEMO") or "").strip()
    if env_demo in ("0", "1"):
        expected_demo = env_demo == "1"
        if "demo" in raw and (not isinstance(raw.get("demo"), bool) or raw.get("demo") is not expected_demo):
            raise ValueError("Worker request.json demo does not match H3_WORKBENCH_DEMO")
        raw = dict(raw)
        raw["demo"] = expected_demo

    env_op = str(env_map.get("H3_WORKBENCH_OPERATION") or "").strip()
    if env_op:
        if env_op not in _VALID_WORKER_OPERATIONS:
            raise ValueError("Invalid H3_WORKBENCH_OPERATION for worker request.json")
        effective_kind = env_kind or (raw.get("kind") if isinstance(raw.get("kind"), str) else "")
        if effective_kind == "one" and env_op != "pipeline":
            raise ValueError("Worker request.json operation must be pipeline for kind=one")
        if "operation" in raw:
            if not isinstance(raw.get("operation"), str) or raw.get("operation") != env_op:
                raise ValueError("Worker request.json operation does not match H3_WORKBENCH_OPERATION")
        elif env_op != "pipeline":
            raise ValueError("Worker request.json missing operation for H3_WORKBENCH_OPERATION")
        raw = dict(raw)
        raw["operation"] = env_op

    for name, field in (("H3_DRAIN_ONLY", "drain_only"),
                        ("H3_WORKBENCH_DRAIN_NO_ASSEMBLE", "drain_no_assemble")):
        value = str(env_map.get(name) or "").strip()
        if (value == "1" and raw.get(field) is not True
                or value == "0" and field in raw and raw[field] is not False):
            raise ValueError(f"Worker request.json {field} does not match {name}")

    return raw
