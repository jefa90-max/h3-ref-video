"""Keep one workbench service per repository, even when ports differ."""
from contextlib import contextmanager
import errno
import os
import stat
from pathlib import Path

from h3ref import control
from .i18n import message


def validate_instance_path(storage: Path) -> None:
    if control._has_symlink_ancestor(storage):
        raise OSError(f"Refusing symlinked or unsafe storage: {storage}")
    storage = control._normalize_platform_root_alias(storage)
    lock_path = storage / "server.lock"
    if control.is_reparse_or_symlink(storage) or control.is_reparse_or_symlink(lock_path):
        raise OSError(f"Refusing symlinked or unsafe server.lock path: {lock_path}")
    for path, valid_type in ((storage, stat.S_ISDIR), (lock_path, stat.S_ISREG)):
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not valid_type(mode):
            raise OSError(f"Refusing unexpected file type: {path}")


def _open_storage_dir(storage: Path, *, create: bool) -> int:
    try:
        return control._open_safe_dir_fd(storage)
    except FileNotFoundError:
        if not create:
            raise
    parent_fd = _open_storage_dir(storage.parent, create=True)
    try:
        try:
            os.mkdir(storage.name, dir_fd=parent_fd)
        except FileExistsError:
            pass
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        return os.open(storage.name, flags, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _open_lock_file(storage: Path, *, create: bool) -> int:
    lock_path = storage / "server.lock"
    flags = (
        getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    )
    if os.name != "nt" and control._supports_posix_dir_fd_ops():
        dir_fd = _open_storage_dir(storage, create=create)
    else:
        dir_fd = None
        if create:
            for directory in reversed((storage, *storage.parents)):
                if control._has_symlink_ancestor(directory):
                    raise OSError(f"Refusing symlinked or unsafe storage: {directory}")
                directory.mkdir(exist_ok=True)
                if control._has_symlink_ancestor(directory):
                    raise OSError(f"Refusing symlinked or unsafe storage: {directory}")
        validate_instance_path(storage)
    lock_name = lock_path.name if dir_fd is not None else os.fspath(lock_path)
    try:
        try:
            mode = os.lstat(lock_name, dir_fd=dir_fd).st_mode
        except FileNotFoundError:
            if not create:
                raise
        else:
            if not stat.S_ISREG(mode):
                raise OSError(f"Refusing non-regular server.lock: {lock_path}")
        if create:
            fd = os.open(lock_name, flags | os.O_RDWR | os.O_CREAT, 0o600, dir_fd=dir_fd)
        elif os.name == "nt":
            fd = os.open(lock_name, flags | os.O_RDONLY)
        else:
            try:
                fd = os.open(lock_name, flags | os.O_RDWR, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EROFS):
                    raise
                fd = os.open(lock_name, flags | os.O_RDONLY, dir_fd=dir_fd)
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (dir_fd is None and (
            control._has_symlink_ancestor(lock_path) or not os.path.samestat(st, os.lstat(lock_path))
        )):
            raise OSError(f"Refusing unsafe server.lock: {lock_path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def single_instance(storage, *, create: bool = True):
    storage = Path(storage)
    validate_instance_path(storage)
    storage = control._normalize_platform_root_alias(storage)
    try:
        fd = _open_lock_file(storage, create=create)
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit(message("instance")) from exc
        if os.name == "nt" and create and os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        yield
    finally:
        os.close(fd)
