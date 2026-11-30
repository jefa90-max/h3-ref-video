"""Cooperative run-scoped pause/stop control for managed workbench workers.

Stdlib-only (plus h3ref.i18n); h3ref never imports workbench. Direct CLI runs
without H3_WORKBENCH_WORKER=1 and a matching H3_WORKBENCH_OPERATION_ID ignore
leftover control.json files so CLI usage is never trapped at exit 75.
"""
from contextlib import contextmanager
import contextvars
import json
import os
import sys
import time
from pathlib import Path
from typing import Callable

from .i18n import message, use_lang

EXIT_CODE_PAUSED = 75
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
