"""Safely convert quiescent paused/stopped Workbench job records before downgrading.

Acquires the Workbench single-instance lock throughout conversion, refuses to run if
any worker is active or if any film job holds an errorless task_pending frame that
older releases cannot recover, and converts paused/stopped records in
`.workbench/jobs/*.json` to `interrupted` without touching any `state.json` file.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from h3ref import config, control  # noqa: E402
from workbench.instance import single_instance  # noqa: E402
from workbench.jobs import (  # noqa: E402
    ACTIVE_STATUSES,
    _DEFAULT_WORKER_LOCKED,
    _acquire_posix_worker_lock,
    _pid_reused,
    _posix_group_alive,
    _probe_output_dir_state,
    _safe_read_json_dict,
    _safe_read_state_json_dict,
    probe_worker_lock,
    process_alive,
    worker_locked,
    write_json,
)


def _probe_dir_writable_safe(directory: Path) -> bool:
    """Verify directory is not symlinked and supports atomic create+unlink without modifying existing files."""
    if control._has_symlink_ancestor(directory) or control.is_reparse_or_symlink(directory):
        return False
    probe_name = f".downgrade-probe.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    if control._supports_posix_dir_fd_ops():
        dfd = -1
        fd = -1
        created = False
        try:
            dfd = control._open_safe_dir_fd(directory)
            fd = os.open(probe_name, flags, 0o600, dir_fd=dfd)
            created = True
            os.close(fd)
            fd = -1
            os.unlink(probe_name, dir_fd=dfd)
            created = False
            return True
        except OSError:
            return False
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if created and dfd >= 0:
                try:
                    os.unlink(probe_name, dir_fd=dfd)
                except OSError:
                    pass
            if dfd >= 0:
                try:
                    os.close(dfd)
                except OSError:
                    pass
    probe_path = directory / probe_name
    fd = -1
    created = False
    try:
        fd = os.open(os.fspath(probe_path), flags, 0o600)
        created = True
        os.close(fd)
        fd = -1
        os.unlink(os.fspath(probe_path))
        created = False
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                os.unlink(os.fspath(probe_path))
            except OSError:
                pass


def _safe_read_backup_text(
    path: Path,
    *,
    out_dir: Path | None = None,
    inputs_name: str | None = None,
) -> str:
    """Read UTF-8 backup text safely with O_NOFOLLOW|O_NONBLOCK, S_ISREG, and SAFE_JSON_MAX_BYTES."""
    max_bytes = control.SAFE_JSON_MAX_BYTES
    fd = -1
    if out_dir is not None and inputs_name is not None:
        fd = control.open_safe_inputs_file(out_dir, inputs_name)
    else:
        if (
            control._has_symlink_ancestor(path.parent)
            or control.is_reparse_or_symlink(path.parent)
            or control.is_reparse_or_symlink(path)
        ):
            raise OSError(f"Refusing symlinked backup target: {path}")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if control._supports_posix_dir_fd_ops():
            parent_dfd = control._open_safe_dir_fd(path.parent)
            try:
                fd = os.open(path.name, flags, dir_fd=parent_dfd)
            finally:
                try:
                    os.close(parent_dfd)
                except OSError:
                    pass
        else:
            fd = os.open(os.fspath(path), flags)
    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                raise OSError(f"Refusing non-regular or oversized backup file: {path}")
            raw = handle.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise OSError(f"Refusing oversized backup file: {path}")
        return raw.decode("utf-8")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _find_errorless_pending_frames(out_dir: Path) -> tuple[list[str], bool]:
    """Detect frames with accepted task_id + no error + no file (invisible to older frames.py:77)."""
    blockers: list[str] = []
    unreadable = False

    if control._has_symlink_ancestor(out_dir) or control.is_reparse_or_symlink(out_dir):
        return [], True

    state_path = control.safe_output_child(out_dir, "state.json")
    if state_path is None:
        state, state_bad = None, True
    else:
        state, state_bad = _safe_read_state_json_dict(state_path)
    if state_bad:
        unreadable = True
    elif state is not None:
        raw_frames = state.get("frames")
        if raw_frames is not None and not isinstance(raw_frames, dict):
            unreadable = True
        else:
            for key, rec in (raw_frames or {}).items():
                if not isinstance(rec, dict):
                    unreadable = True
                    continue
                if (
                    rec.get("task")
                    and not rec.get("task_failed")
                    and not rec.get("moderation_error")
                    and not rec.get("error")
                    and not rec.get("file")
                ):
                    blockers.append(f"state.json:frames.{key} (task={rec['task']})")

    fe_path = control.safe_inputs_child(out_dir, "frame-edit.json")
    if fe_path is None:
        frame_edit, fe_bad = None, True
    else:
        frame_edit, fe_bad = _safe_read_json_dict(fe_path)
    if fe_bad:
        unreadable = True
    elif frame_edit and not frame_edit.get("applied"):
        if (
            frame_edit.get("task")
            and not frame_edit.get("task_failed")
            and not frame_edit.get("moderation_error")
            and not frame_edit.get("error")
            and not frame_edit.get("downloaded")
        ):
            blockers.append(
                f"inputs/frame-edit.json:{frame_edit.get('key') or '?'} (task={frame_edit['task']})"
            )

    return blockers, unreadable


def prepare_downgrade(storage: Path, *, dry_run: bool = False) -> tuple[int, list[str], list[str]]:
    """Validate quiescence and convert paused/stopped records to interrupted.

    Returns (converted_count, converted_ids, blocker_messages).
    When blocker_messages is non-empty, ZERO files are modified.
    """
    storage = Path(storage).resolve()
    jobs_dir = storage / "jobs"
    with single_instance(storage):
        if control._has_symlink_ancestor(jobs_dir) or control.is_reparse_or_symlink(jobs_dir):
            return 0, [], [f"{jobs_dir}: symlinked or unsafe jobs metadata directory; inspect before downgrading"]
        try:
            jobs_st = os.stat(jobs_dir)
        except FileNotFoundError:
            return 0, [], []
        except OSError as exc:
            return 0, [], [f"{jobs_dir}: cannot inspect jobs metadata directory ({type(exc).__name__}: {exc})"]
        if not stat.S_ISDIR(jobs_st.st_mode):
            return 0, [], [f"{jobs_dir}: jobs metadata path is not a directory"]

        try:
            with os.scandir(jobs_dir) as it:
                json_paths = sorted(
                    (Path(entry.path) for entry in it if entry.name.endswith(".json")),
                    key=lambda p: p.name,
                )
        except OSError as exc:
            return 0, [], [f"{jobs_dir}: cannot list jobs metadata directory ({type(exc).__name__}: {exc})"]

        candidates: list[tuple[Path, dict, Path | None, tuple[Path, dict, bool] | None]] = []
        blockers: list[str] = []

        for path in json_paths:
            record, bad = _safe_read_json_dict(path)
            if bad or record is None:
                blockers.append(f"{path.name}: corrupt or unreadable job metadata")
                continue
            jid = str(record.get("id") or path.stem)
            status = record.get("status")
            out_raw = record.get("output_dir")
            if out_raw is not None and not isinstance(out_raw, str):
                blockers.append(f"job {jid}: invalid non-string output_dir in job metadata")
                continue
            out_dir = Path(out_raw) if out_raw else None

            if status in ACTIVE_STATUSES:
                blockers.append(
                    f"job {jid}: still active (status={status}); pause/stop and wait for settlement first"
                )
                continue
            if record.get("cleanup_failed"):
                blockers.append(
                    f"job {jid}: cleanup_failed=True; confirm orphan process exited before downgrading"
                )
                continue
            pid = record.get("pid")
            pid_reused = _pid_reused(pid, record.get("pid_identity"))
            out_state = _probe_output_dir_state(out_dir) if out_dir is not None else "missing"
            if out_dir is not None and out_state == "unreadable":
                blockers.append(
                    f"job {jid}: output_dir is unreadable or symlinked ({out_raw or ''}); inspect before downgrading"
                )
                continue
            had_posix_lock = bool(
                os.name != "nt"
                and out_dir
                and out_state == "dir"
                and (out_dir / "inputs" / "worker.lock").exists()
            )
            if out_dir and os.name != "nt":
                if worker_locked is not _DEFAULT_WORKER_LOCKED:
                    if worker_locked(str(out_dir)):
                        blockers.append(f"job {jid}: POSIX worker.lock is still held in {out_dir}")
                        continue
                else:
                    if out_state == "dir":
                        inputs_state = _probe_output_dir_state(out_dir / "inputs")
                        if inputs_state == "unreadable":
                            blockers.append(f"job {jid}: inputs directory is unreadable or symlinked in {out_dir}")
                            continue
                    lock_state = probe_worker_lock(str(out_dir))
                    if lock_state == "held":
                        blockers.append(f"job {jid}: POSIX worker.lock is still held in {out_dir}")
                        continue
                    if lock_state == "unreadable":
                        blockers.append(f"job {jid}: POSIX worker.lock is unreadable or unsafe in {out_dir}")
                        continue
            if os.name != "nt" and pid and not pid_reused and _posix_group_alive(pid):
                blockers.append(f"job {jid}: POSIX orphan worker process group pid={pid} is still alive")
                continue
            skip_posix_pid = os.name != "nt" and (status in ("interrupted", "stopped") or had_posix_lock)
            if not skip_posix_pid and not pid_reused and pid and pid != os.getpid() and process_alive(pid):
                blockers.append(f"job {jid}: worker pid={pid} is still alive")
                continue

            if record.get("kind") == "film":
                if out_state != "dir":
                    missing_flags = (
                        not record.get("demo")
                        and status != "succeeded"
                        and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
                    )
                    if (
                        status in ("paused", "stopped")
                        or record.get("has_unsettled_tasks")
                        or record.get("state_unreadable")
                        or missing_flags
                    ):
                        blockers.append(
                            f"job {jid}: output_dir is missing or offline ({out_raw or ''}); cannot verify pending frames before downgrading"
                        )
                        continue
                else:
                    frame_blockers, unreadable = _find_errorless_pending_frames(out_dir)
                    if unreadable:
                        blockers.append(
                            f"job {jid}: state.json or inputs/frame-edit.json is unreadable; inspect before downgrading"
                        )
                        continue
                    if frame_blockers:
                        blockers.append(
                            f"job {jid}: has errorless pending frame task(s) [{', '.join(frame_blockers)}] "
                            "that older releases cannot recover; resume with intent='retrieve_only' before downgrading"
                        )
                        continue
                    if not record.get("demo"):
                        safe_st = control.safe_output_child(out_dir, "state.json")
                        safe_fe = control.safe_inputs_child(out_dir, "frame-edit.json")
                        safe_se = control.safe_inputs_child(out_dir, "segment-edit.json")
                        legacy_untracked = (
                            status != "succeeded"
                            and ("has_unsettled_tasks" not in record or "state_unreadable" not in record)
                        )
                        check_ops = bool(
                            record.get("has_unsettled_tasks")
                            or record.get("state_unreadable")
                            or legacy_untracked
                        )
                        if (
                            check_ops
                            and (safe_st is None or not safe_st.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without state.json while record flags unsettled or unreadable state; inspect before downgrading"
                            )
                            continue
                        if (
                            check_ops
                            and record.get("operation") == "frame"
                            and (safe_fe is None or not safe_fe.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without inputs/frame-edit.json while record flags unsettled or unreadable frame state; inspect before downgrading"
                            )
                            continue
                        if (
                            check_ops
                            and record.get("operation") == "segment"
                            and (safe_se is None or not safe_se.exists())
                        ):
                            blockers.append(
                                f"job {jid}: output_dir exists ({out_dir}) without inputs/segment-edit.json while record flags unsettled or unreadable segment state; inspect before downgrading"
                            )
                            continue
                        if check_ops and safe_se is not None and safe_se.exists():
                            seg_edit, se_bad = _safe_read_json_dict(safe_se)
                            if se_bad:
                                blockers.append(
                                    f"job {jid}: inputs/segment-edit.json is unreadable; inspect before downgrading"
                                )
                                continue
                            if seg_edit and not seg_edit.get("applied"):
                                rev = seg_edit.get("revision")
                                staged_p = control.safe_staged_state_path(out_dir, rev)
                                if staged_p is None or not staged_p.exists():
                                    blockers.append(
                                        f"job {jid}: inputs/segment-{rev}/state.json is missing while record flags unsettled or unreadable segment state; inspect before downgrading"
                                    )
                                    continue

            restore_req: tuple[Path, dict, bool] | None = None
            if record.get("kind") == "film" and out_dir is not None and out_state == "dir":
                req_path = control.safe_inputs_child(out_dir, "request.json")
                if req_path is None:
                    blockers.append(
                        f"job {jid}: inputs/request.json is unsafe; inspect before downgrading"
                    )
                    continue
                req_doc, req_bad = _safe_read_json_dict(req_path)
                if req_bad:
                    blockers.append(
                        f"job {jid}: inputs/request.json is unreadable; inspect before downgrading"
                    )
                    continue
                if isinstance(req_doc, dict) and req_doc.get("_restore_operation") == "frame":
                    fe_path = control.safe_inputs_child(out_dir, "frame-edit.json")
                    if fe_path is None:
                        blockers.append(
                            f"job {jid}: inputs/frame-edit.json is unsafe; inspect before downgrading"
                        )
                        continue
                    fe_doc, fe_bad = _safe_read_json_dict(fe_path)
                    if fe_bad:
                        blockers.append(
                            f"job {jid}: inputs/frame-edit.json is unreadable; inspect before downgrading"
                        )
                        continue
                    restore_to_frame = bool(isinstance(fe_doc, dict) and fe_doc and not fe_doc.get("applied"))
                    restore_req = (req_path, req_doc, restore_to_frame)

            if status in ("paused", "stopped") or restore_req is not None:
                candidates.append((path, record, out_dir if out_state == "dir" else None, restore_req))

        if blockers:
            return 0, [], blockers

        # Preflight directory writability and POSIX worker.lock availability one candidate at a time
        # (O(1) peak FDs) before modifying any file on disk so read-only/symlinked dirs or held locks refuse cleanly.
        use_posix_lock = (
            not dry_run
            and os.name != "nt"
            and worker_locked is _DEFAULT_WORKER_LOCKED
        )
        if not dry_run and candidates:
            if not _probe_dir_writable_safe(jobs_dir):
                blockers.append(f"jobs directory is not writable or unsafe: {jobs_dir}")
                return 0, [], blockers
            checked_lock_dirs: set[str] = set()
            checked_write_dirs: set[str] = set()
            for path, record, out_dir, restore_req in candidates:
                jid = str(record.get("id") or path.stem)
                if out_dir is None:
                    if restore_req is not None:
                        blockers.append(f"job {jid}: output_dir is missing or unsafe for request.json restoration")
                    continue
                inputs_state = _probe_output_dir_state(out_dir / "inputs")
                if inputs_state == "unreadable":
                    blockers.append(f"job {jid}: inputs directory is unreadable or symlinked in {out_dir}")
                    continue
                if inputs_state != "dir":
                    if restore_req is not None:
                        blockers.append(f"job {jid}: inputs directory is missing or unsafe in {out_dir}")
                    continue
                try:
                    dir_key = os.path.normpath(os.path.abspath(os.fspath(out_dir.resolve())))
                except OSError:
                    dir_key = os.path.normpath(os.path.abspath(os.fspath(out_dir)))
                if use_posix_lock and dir_key not in checked_lock_dirs:
                    checked_lock_dirs.add(dir_key)
                    probe_handle = None
                    try:
                        probe_handle = _acquire_posix_worker_lock(out_dir)
                    except BlockingIOError:
                        blockers.append(f"job {jid}: POSIX worker.lock is still held in {out_dir}")
                    except OSError:
                        blockers.append(f"job {jid}: POSIX worker.lock is unreadable or unsafe in {out_dir}")
                    finally:
                        if probe_handle is not None:
                            try:
                                probe_handle.close()
                            except OSError:
                                pass
                if restore_req is not None and dir_key not in checked_write_dirs:
                    checked_write_dirs.add(dir_key)
                    if not _probe_dir_writable_safe(out_dir / "inputs"):
                        blockers.append(f"job {jid}: inputs directory is not writable in {out_dir}")
            if blockers:
                return 0, [], blockers

        def _rollback_written(written_jobs: list[tuple[str, list[tuple[Path, str]]]]) -> list[str]:
            unrolled: list[str] = []
            for r_jid, file_backups in reversed(written_jobs):
                failed_restore = False
                for b_path, b_text in reversed(file_backups):
                    try:
                        control.atomic_write_text_safe(b_path, b_text)
                    except OSError:
                        failed_restore = True
                if failed_restore:
                    unrolled.append(r_jid)
            unrolled.reverse()
            return unrolled

        converted_ids: list[str] = []
        written_jobs: list[tuple[str, list[tuple[Path, str]]]] = []
        for path, record, out_dir, restore_req in candidates:
            jid = str(record.get("id") or path.stem)
            updated = dict(record)
            if updated.get("status") in ("paused", "stopped"):
                updated["status"] = "interrupted"
            updated.pop("pid", None)
            if restore_req is not None and restore_req[2]:
                updated["operation"] = "frame"
            if not dry_run:
                lock_handle = None
                if out_dir is not None:
                    inputs_state = _probe_output_dir_state(out_dir / "inputs")
                    if inputs_state == "unreadable" or (restore_req is not None and inputs_state != "dir"):
                        blocker_msg = f"job {jid}: inputs directory is unreadable or unsafe in {out_dir}"
                        unrolled = _rollback_written(written_jobs)
                        err_list = [blocker_msg]
                        if unrolled:
                            err_list.append(f"rollback incomplete for job(s): {', '.join(unrolled)}")
                        return len(unrolled), unrolled, err_list
                    if use_posix_lock and inputs_state == "dir":
                        try:
                            lock_handle = _acquire_posix_worker_lock(out_dir)
                        except BlockingIOError:
                            blocker_msg = f"job {jid}: POSIX worker.lock is still held in {out_dir}"
                            unrolled = _rollback_written(written_jobs)
                            err_list = [blocker_msg]
                            if unrolled:
                                err_list.append(f"rollback incomplete for job(s): {', '.join(unrolled)}")
                            return len(unrolled), unrolled, err_list
                        except OSError:
                            blocker_msg = f"job {jid}: POSIX worker.lock is unreadable or unsafe in {out_dir}"
                            unrolled = _rollback_written(written_jobs)
                            err_list = [blocker_msg]
                            if unrolled:
                                err_list.append(f"rollback incomplete for job(s): {', '.join(unrolled)}")
                            return len(unrolled), unrolled, err_list
                job_backups: list[tuple[Path, str]] = []
                try:
                    # Read all backup texts safely BEFORE mutating any file for this candidate.
                    orig_rec_text = _safe_read_backup_text(path) if updated != record else None
                    orig_req_text = (
                        _safe_read_backup_text(restore_req[0], out_dir=out_dir, inputs_name="request.json")
                        if restore_req is not None
                        else None
                    )
                    if updated != record and orig_rec_text is not None:
                        write_json(path, updated)
                        job_backups.append((path, orig_rec_text))
                    if restore_req is not None and orig_req_text is not None:
                        req_path, req_doc, restore_to_frame = restore_req
                        restored = dict(req_doc)
                        if restore_to_frame:
                            restored["operation"] = "frame"
                        restored.pop("_restore_operation", None)
                        restored.pop("drain_only", None)
                        restored.pop("drain_no_assemble", None)
                        write_json(req_path, restored)
                        job_backups.append((req_path, orig_req_text))
                except BaseException:
                    # Roll back current job's partial writes while lock_handle is still held, then prior jobs.
                    for b_path, b_text in reversed(job_backups):
                        try:
                            control.atomic_write_text_safe(b_path, b_text)
                        except OSError:
                            pass
                    if written_jobs:
                        _rollback_written(written_jobs)
                    raise
                finally:
                    if lock_handle is not None:
                        try:
                            lock_handle.close()
                        except OSError:
                            pass
                if job_backups:
                    written_jobs.append((jid, job_backups))
            converted_ids.append(jid)
        return len(converted_ids), converted_ids, []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert quiescent paused/stopped Workbench job records to interrupted before downgrading."
    )
    parser.add_argument(
        "--storage",
        type=Path,
        default=config.ROOT / ".workbench",
        help="Path to the Workbench storage directory (default: <repo>/.workbench)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect jobs and report planned conversions without modifying any files.",
    )
    args = parser.parse_args(argv)
    try:
        count, ids, blockers = prepare_downgrade(args.storage, dry_run=args.dry_run)
    except SystemExit as exc:
        print(f"ERROR: Workbench appears to be running ({exc}). Stop Workbench before downgrading.", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ERROR: downgrade conversion failed ({exc}).", file=sys.stderr)
        return 1
    if blockers:
        print("Refused downgrade conversion; resolve the following items first:", file=sys.stderr)
        for item in blockers:
            print(f"  - {item}", file=sys.stderr)
        if count > 0 and ids:
            print(
                f"WARNING: partially converted {count} job record(s) before failure: {', '.join(ids)}",
                file=sys.stderr,
            )
        return 1
    action = "Would convert" if args.dry_run else "Converted"
    if count:
        print(f"{action} {count} job record(s) to status='interrupted': {', '.join(ids)}")
    else:
        print("No paused/stopped job records require conversion; storage is ready for downgrade.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
