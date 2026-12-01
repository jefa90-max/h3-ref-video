"""Cooperative run-scoped pause/stop control for managed workbench workers.

Stdlib-only (plus h3ref.i18n); h3ref never imports workbench. Direct CLI runs
without H3_WORKBENCH_WORKER=1 and a matching H3_WORKBENCH_OPERATION_ID ignore
leftover control.json files so CLI usage is never trapped at exit 75.
"""
from contextlib import contextmanager
import contextvars
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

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
    r"|staging fallback"
    r"|节点.*(?:不可用|隔离)",
    re.I,
)


class LogAlertTracker:
    """Plain-text log classifier with Python traceback continuation inheritance."""

    def __init__(self, *, warn: int = 0, error: int = 0, seq: int | None = None):
        self._warn = int(warn)
        self._error = int(error)
        self._seq = int(warn + error) if seq is None else int(seq)
        self._in_traceback = False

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
            self._in_traceback = True
            self._error += 1
            self._seq += 1
            return "error"
        if self._in_traceback:
            if not stripped:
                self._in_traceback = False
                return "info"
            if raw.startswith((" ", "\t")) or stripped.startswith('File "'):
                return "error"
            self._in_traceback = False
            return "error"
        if not stripped or "JOB_PAUSED" in stripped:
            return "info"
        if _ERROR_LINE_RE.search(stripped):
            self._error += 1
            self._seq += 1
            return "error"
        if _WARN_LINE_RE.search(stripped):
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


def valid_revision(value) -> bool:
    return isinstance(value, str) and bool(REVISION_RE.fullmatch(value))


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a POSIX symlink or Windows NTFS junction/symlink."""
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    return bool(callable(is_junc) and is_junc())


def safe_inputs_child(out_dir: Path | str, name: str) -> Path | None:
    """Resolve a direct child of <out_dir>/inputs without traversal, symlinks, or NTFS junctions."""
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    root = Path(out_dir)
    inputs_dir = root / "inputs"
    if is_reparse_or_symlink(root) or is_reparse_or_symlink(inputs_dir):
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
    if is_reparse_or_symlink(root):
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
    inputs_dir, ctrl_path = _assert_safe_control_parent(job_dir)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = inputs_dir / f".control.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.flush()
        if is_reparse_or_symlink(ctrl_path):
            raise OSError(f"Refusing symlinked control file: {ctrl_path}")
        config.atomic_replace(tmp_path, ctrl_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return ctrl_path


def unlink_control_file(job_dir: Path | str) -> None:
    root = Path(job_dir)
    inputs_dir = root / "inputs"
    if is_reparse_or_symlink(root) or is_reparse_or_symlink(inputs_dir):
        return
    try:
        root_resolved = root.resolve()
        inputs_resolved = inputs_dir.resolve()
        if inputs_resolved != root_resolved / "inputs":
            return
        ctrl_path = inputs_dir / "control.json"
        if is_reparse_or_symlink(ctrl_path):
            return
        if ctrl_path.resolve().parent != inputs_resolved:
            return
    except OSError:
        return
    ctrl_path.unlink(missing_ok=True)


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
    path = control_file(job_dir)
    raw = None
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            raw = path.read_text(encoding="utf-8")
            last_exc = None
            break
        except FileNotFoundError:
            return False
        except PermissionError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(0.02)
                continue
        except OSError as exc:
            last_exc = exc
            break
    if last_exc is not None:
        sys.stderr.write(f"[WARN] unreadable control file {path}: {type(last_exc).__name__}\n")
        sys.stderr.flush()
        return False
    try:
        payload = json.loads(raw or "")
    except ValueError as exc:
        sys.stderr.write(f"[WARN] corrupt control file {path}: {type(exc).__name__}\n")
        sys.stderr.flush()
        return False
    if not isinstance(payload, dict):
        sys.stderr.write(f"[WARN] invalid control file {path}: TypeError\n")
        sys.stderr.flush()
        return False
    return (
        payload.get("operation_id") == expected_op
        and payload.get("action") in ("pause", "stop")
    )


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
